"""mangabuff.ru — порт lib/reader.ts + lib/download.ts из MangaParser на Python.

Та же папка (downloads/<slug>-<том>-<глава>), те же селекторы ридера (.reader__item/.reader-item/.reader__pages img,
data-src, иначе src), Referer = ссылка главы. Cookie берутся из session.txt проекта, если он есть
(его создаёт веб-интерфейс MangaParser `npm run dev` при скачивании); содержимое никуда не выводится.
"""
from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

from .. import auth
from .base import (Adapter, AuthRequired, ChapterMeta, HttpError, NeedChapter, PageRef, SourceError, http_text,
                   in_spec, parse_spec, reading_for)

PROJECT = Path(__file__).resolve().parents[2]
CLOSED = re.compile(r"глава\s+закрыта|закрытая\s+глава|войдите,\s+чтобы|необходима\s+авторизация|"
                    r"доступна\s+только\s+после\s+входа", re.I)
READER_CLASSES = {"reader__item", "reader-item", "reader__pages"}
VOID = {"img", "br", "hr", "input", "meta", "link", "source", "area", "base", "col", "embed", "param", "track", "wbr"}


def folder_name(url: str) -> str:
    parts = [unquote(p) for p in urlparse(url).path.split("/") if p]
    idx = next((i for i, p in enumerate(parts) if p.lower() == "manga"), -1)
    rest = parts[idx + 1:] if idx >= 0 else parts
    safe = re.sub(r"[^a-zA-Z0-9._-]+", "-", "-".join(rest)).strip("-")[:120]
    return safe or "chapter"


DOMAIN = "mangabuff.ru"
AUTH_HINT = ("Войдите на mangabuff.ru в браузере (с галочкой «Запомнить меня»), F12 → «Мережа» (Network) → F5 → "
             "первый запрос типа document → «Заголовки запиту» (Request Headers — запроса, не ответа) → строка Cookie → "
             "ПКМ → «Копировать значение». В строке должен быть remember_web_… — с ним вход не протухает "
             "(mangabuff_session и XSRF-TOKEN живут ~6 ч, их панель обновляет сама). Можно вставить и строки set-cookie "
             "из заголовков ответа — лишнее (expires, path…) отбросится.")


def read_cookie() -> str | None:
    """Cookie: сначала print_layout/auth/mangabuff.ru.json, затем session.txt проекта (веб-интерфейс MangaParser)."""
    c = auth.header_cookie(auth.load(DOMAIN).get("cookie") or "")
    if c:
        return c
    f = PROJECT / "session.txt"
    if not f.is_file():
        return None
    c = auth.header_cookie(auth.clean_cookie(f.read_text(encoding="utf-8", errors="replace")))
    return c or None


def _logged_in(page: str) -> bool:
    """Вошедший пользователь: в шапке есть выход (у гостя — только кнопка входа)."""
    return "logout" in page


class MBSession:
    """Запросы к mangabuff с сохранёнными cookie (auth/mangabuff.ru.json, иначе session.txt) и CookieJar:
    свежие значения из Set-Cookie (mangabuff_session/XSRF-TOKEN живут ~6 ч, Laravel обновляет их по
    remember_web_*) пишутся обратно в хранилище — вход не протухает. Значения не логируются."""

    def __init__(self):
        import http.cookiejar
        import urllib.request
        self.cookie = read_cookie() or ""
        self.had = bool(self.cookie)
        self.initial = auth.cookie_pairs(self.cookie)
        self.jar = http.cookiejar.CookieJar()
        for n, v in self.initial.items():
            self.jar.set_cookie(http.cookiejar.Cookie(0, n, v, None, False, ".mangabuff.ru", True, True, "/", True,
                                                      False, None, True, None, None, {}))
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def request(self, url, data: bytes | None = None, headers: dict | None = None, timeout: float = 60):
        """-> (HTTP-код, текст, итоговый url). 4xx/5xx не исключение — решает вызывающий."""
        import urllib.error
        import urllib.request
        from .base import UA
        h = {"User-Agent": UA, "Accept-Language": "ru-RU,ru;q=0.9", "Referer": "https://mangabuff.ru/",
             "Accept": "text/html,application/xhtml+xml"}
        h.update(headers or {})
        req = urllib.request.Request(url, data=data, headers=h, method="POST" if data is not None else "GET")
        try:
            with self.opener.open(req, timeout=timeout) as r:
                return r.status, r.read().decode("utf-8", "replace"), r.url
        except urllib.error.HTTPError as e:
            try:
                body = e.read(300000).decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                body = ""
            return e.code, body, url
        except Exception as e:  # noqa: BLE001
            raise SourceError(f"mangabuff: сеть ({type(e).__name__}: {e})") from None
        finally:
            self.persist()

    def persist(self) -> None:
        if not self.had:
            return
        now = {c.name: c.value for c in self.jar if c.domain.lstrip(".").endswith("mangabuff.ru") and c.value}
        upd = {n: v for n, v in now.items() if self.initial.get(n) != v}
        if upd:
            try:
                if auth.merge_cookie(DOMAIN, upd, base_cookie=self.cookie):
                    self.initial.update(upd)
            except Exception:  # noqa: BLE001 — хранилище не должно ломать скачивание
                pass


def need_login(msg: str, sess: "MBSession") -> AuthRequired:
    if sess.had and auth.load(DOMAIN).get("cookie"):
        auth.mark_invalid(DOMAIN)
    return AuthRequired(msg + (" Сохранённые cookie сайт не принял (протухли или неполные)." if sess.had else ""),
                        DOMAIN, "cookie", "expired" if sess.had else "login", AUTH_HINT, "https://mangabuff.ru/login")


def title_page(slug: str, sess: "MBSession | None" = None) -> tuple[str, "MBSession"]:
    """Страница тайтла с входом. 404/401/403/419 или редирект на вход без входа -> AuthRequired (тайтлы 18+ и
    др. сайт отдаёт только вошедшим); 404 и с входом -> ссылки нет."""
    s = sess or MBSession()
    code, page, fin = s.request(f"https://mangabuff.ru/manga/{slug}", timeout=40)
    logged = _logged_in(page)
    if code == 403 and re.search(r"geoblocked|ddos-guard|restricted access", page, re.I):
        raise SourceError("mangabuff: сайт закрыт для этой сети (403, геоблок/DDoS-Guard)")
    if code in (401, 403, 404, 419) and not logged and s.had:
        # страница ошибки у mangabuff без шапки — вошли ли мы, смотрим по главной
        _c, root, _f = s.request("https://mangabuff.ru/", timeout=30)
        logged = _logged_in(root)
    if "/login" in urlparse(fin).path or (code in (401, 403, 404, 419) and not logged):
        raise need_login(f"mangabuff: без входа сайт не отдаёт тайтл «{slug}» (HTTP {code}) — тайтлы 18+ и "
                         "некоторые другие видны только вошедшим.", s)
    if code == 404:
        raise SourceError(f"mangabuff: тайтла «{slug}» нет (404 и с входом) — проверьте ссылку")
    if code >= 400:
        raise SourceError(f"mangabuff: HTTP {code} на странице тайтла")
    return page, s


class _ReaderImgs(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack, self.depth, self.urls = [], 0, []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        inside = bool(READER_CLASSES & set((a.get("class") or "").split()))
        if tag == "img" and (self.depth or inside):
            for key in ("data-src", "src"):
                v = (a.get(key) or "").strip()
                if v and not v.startswith(("data:", "blob:")):
                    self.urls.append(v)
                    break
        if tag in VOID:
            return
        self.stack.append((tag, inside))
        if inside:
            self.depth += 1

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                for _, ins in self.stack[i:]:
                    if ins:
                        self.depth -= 1
                del self.stack[i:]
                return


_TYPES: dict = {}   # slug -> тип со страницы тайтла («Манга», «Манхва», «Маньхуа» …), кэш на процесс


def manga_type(page: str) -> str:
    """Тип тайтла: первая ссылка .manga__middle-link на /types/<тип> (текст «Манга», «Манхва» …)."""
    m = re.search(r'<a[^>]*href="[^"]*/types/([a-z0-9_-]+)"[^>]*class="manga__middle-link"[^>]*>([^<]+)<', page)
    if m:
        return m.group(2).strip() or m.group(1)
    m = re.search(r'class="manga__middle-link"[^>]*>([^<]+)<', page)
    return m.group(1).strip() if m else ""


def _mb_host(host) -> bool:
    host = (host or "").lower()
    return host == "mangabuff.ru" or host.endswith(".mangabuff.ru")


class MangaBuff(Adapter):
    name = "mangabuff"
    domains = ("mangabuff.ru",)
    needs_account = True

    @staticmethod
    def _parts(url):
        """-> (slug, том, глава) из /manga/<slug>[/<том>/<глава>]."""
        u = urlparse(url)
        if not u.path.startswith("/manga/"):
            raise SourceError("Нужна ссылка вида https://mangabuff.ru/manga/название[/том/глава]")
        parts = [unquote(p) for p in u.path.split("/") if p]
        slug = parts[1] if len(parts) > 1 else ""
        if not slug:
            raise SourceError("mangabuff: в ссылке нет названия тайтла (/manga/<название>)")
        vol = parts[2] if len(parts) >= 4 else None
        ch = parts[3] if len(parts) >= 4 else None
        return slug, vol, ch

    def parse_url(self, url):
        slug, vol, ch = self._parts(url)
        return {"title_url": f"https://mangabuff.ru/manga/{slug}", "volume": vol, "chapter": ch,
                "kind": "chapter" if ch else "title"}

    def _listing(self, slug, full: bool = True, page: str | None = None, sess: "MBSession | None" = None):
        """Все главы тайтла. Страница тайтла отдаёт ~100 последних + первую; остальные сайт догружает
        POST /chapters/load {manga_id} (Laravel: CSRF-токен из <meta> и cookie той же сессии). С входом."""
        import json as _json
        from urllib.parse import urlencode
        if page is None or sess is None:
            page, sess = title_page(slug, sess)
        rx = rf"/manga/{re.escape(slug)}/(\d+(?:\.\d+)?)/(\d+(?:\.\d+)?)"
        seen = dict.fromkeys(re.findall(rx, page))
        self._last_listing_full = True
        if full and "load-chapters-trigger" in page:
            csrf = re.search(r'<meta name="csrf-token" content="([^"]+)"', page)
            mid = re.search(r'class="manga[^"]*"[^>]*data-id="(\d+)"', page) or re.search(r'data-manga-id="(\d+)"', page)
            try:
                if not (csrf and mid):
                    raise SourceError("нет csrf/manga_id на странице")
                code, body, _ = sess.request("https://mangabuff.ru/chapters/load", urlencode({"manga_id": mid.group(1)}).encode(), {
                    "X-CSRF-TOKEN": csrf.group(1), "X-Requested-With": "XMLHttpRequest",
                    "Accept": "application/json, text/javascript, */*; q=0.01",
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                    "Origin": "https://mangabuff.ru", "Referer": f"https://mangabuff.ru/manga/{slug}"})
                if code >= 400:
                    raise SourceError(f"HTTP {code}")
                try:
                    content = _json.loads(body).get("content", "")
                except ValueError:
                    content = body
                for x in re.findall(rx, content):
                    seen.setdefault(x)
            except Exception:  # noqa: BLE001 — без полного списка работаем с тем, что видно
                self._last_listing_full = False
        items = sorted(seen, key=lambda x: (float(x[1]), float(x[0])))
        return [{"volume": v, "chapter": c, "title": "", "paid": False,
                 "url": f"https://mangabuff.ru/manga/{slug}/{v}/{c}"} for v, c in items]

    def check_auth(self) -> dict:
        """Принимает ли сайт сохранённый вход (значения не выводятся). Обновлённые cookie сохраняются."""
        s = MBSession()
        if not s.had:
            return {"ok": False, "message": "cookie не сохранены"}
        code, page, _ = s.request("https://mangabuff.ru/", timeout=30)
        ok = code < 400 and _logged_in(page)
        st = auth.status(DOMAIN)
        msg = ("вход работает" if ok else "не принято: сайт видит гостя (cookie протухли или неполные)") + \
              ("" if st.get("has_remember") else "; в строке нет remember_web_… — вход протухнет через ~6 ч без использования")
        auth.set_check(DOMAIN, ok, msg)
        return {"ok": ok, "message": msg, "has_remember": st.get("has_remember")}

    def title_info(self, url):
        import html as _html
        slug, _v, _c = self._parts(url)
        page, sess = title_page(slug)

        def text(rx):
            m = re.search(rx, page, re.S)
            return _html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", m.group(1)))).strip() if m else ""
        title = text(r'<h1[^>]*class="manga__name"[^>]*>(.*?)</h1>') or text(r"<h1[^>]*>(.*?)</h1>")
        poster = re.search(r'<meta property="og:image" content="([^"]+)"', page) or \
            re.search(r'class="manga__img"[^>]*>\s*<img src="([^"]+)"', page)
        alt = [_html.unescape(x).strip() for x in re.findall(r'<span[^>]*>([^<]+)</span>',
               (re.search(r'class="manga__name-alt"[^>]*>(.*?)</div>', page, re.S) or [None, ""])[1])][:4]
        mid = re.findall(r'class="manga__middle-link"[^>]*>([^<]+)<', page)
        author = None  # mangabuff автора на странице тайтла не показывает
        listing = self._listing(slug, page=page, sess=sess)
        vols = {c["volume"] for c in listing}
        poster_url = poster.group(1) if poster else None
        if poster_url and poster_url.startswith("/"):
            poster_url = "https://mangabuff.ru" + poster_url
        return {"title": title or slug.replace("-", " ").title(), "title_url": f"https://mangabuff.ru/manga/{slug}",
                "poster_url": poster_url, "poster_headers": {"Referer": "https://mangabuff.ru/"},
                "author": author, "chapters": len(listing), "volumes": len(vols) or None, "kind": "title",
                "adult": False, "extra": {"type": mid[0].strip() if mid else "", "year": mid[1].strip() if len(mid) > 1 else "",
                                          "status": mid[2].strip() if len(mid) > 2 else "", "alt_titles": alt,
                                          "listing_full": getattr(self, "_last_listing_full", True)}}

    def _type(self, slug, page: str | None = None, sess: "MBSession | None" = None):
        """-> (тип, предупреждение | None). Страница тайтла уже есть — берём с неё, иначе один запрос (с кэшем)."""
        if page:
            _TYPES[slug] = manga_type(page)
        if slug not in _TYPES:
            try:
                _TYPES[slug] = manga_type(title_page(slug, sess)[0])
            except Exception as e:  # noqa: BLE001 — тип не критичен, глава качается и без него
                return "", f"тип тайтла не узнал ({type(e).__name__}) — reading по умолчанию ltr"
        return _TYPES[slug], None

    def _meta(self, slug, vol, ch, typ: str = "", warn: str | None = None):
        url = f"https://mangabuff.ru/manga/{slug}/{vol}/{ch}"
        meta = ChapterMeta(site=self.name, url=url, folder=folder_name(url), pause_s=0.4,
                           reading=reading_for(typ), extra={"type": typ},
                           series=slug.replace("-", " ").title(), volume=vol, number=ch, kind="chapter",
                           source_id=f"mangabuff:{slug}/{vol}/{ch}")
        if warn:
            meta.warnings.append(warn)
        if meta.reading == "vertical":
            meta.warnings.append(f"тип «{typ}» — возможен вебтун")
        return meta

    def resolve(self, url, chapter=None, volume=None):
        slug, uvol, uch = self._parts(url)
        ch = str(chapter).strip() if chapter not in (None, "") else (uch if volume in (None, "") else None)
        vol = str(volume).strip() if volume not in (None, "") else (uvol if not chapter or chapter == uch else None)
        num_rx = r"\d+(?:\.\d+)?"
        if ch and vol and re.fullmatch(num_rx, ch) and re.fullmatch(num_rx, vol):
            return [self._meta(slug, vol, ch, *self._type(slug))]   # ссылка известна; запрос — только за типом
        page, sess = title_page(slug)
        listing = self._listing(slug, page=page, sess=sess)
        typ, warn = self._type(slug, page)
        if not ch and not vol:
            raise NeedChapter(f"Это тайтл «{slug}» ({len(listing)} глав). Укажите том и/или главу: "
                              "поля «Том»/«Глава» или --volume N --chapter N.", listing)
        cr = parse_spec(ch) if ch else None
        vr = parse_spec(vol) if vol else None
        sel = [c for c in listing if (cr is None or in_spec(c["chapter"], cr)) and (vr is None or in_spec(c["volume"], vr))]
        if not sel:
            what = (f"глав {ch}" if ch else "глав") + (f" в томе {vol}" if vol else "")
            raise NeedChapter(f"mangabuff: {what} нет в списке тайтла ({len(listing)} глав"
                              f"{'' if getattr(self, '_last_listing_full', True) else ', список неполный'}).", listing)
        return [self._meta(slug, c["volume"], c["chapter"], typ, warn) for c in sel]

    def _headers(self, meta, with_cookie):
        h = {"Referer": meta.url, "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8"}
        c = read_cookie() if with_cookie else None
        if c:
            h["Cookie"] = c
        return h

    def list_pages(self, meta):
        sess = MBSession()
        code, page, fin = sess.request(meta.url, headers={"Referer": meta.url})
        if code == 403 and re.search(r"geoblocked|ddos-guard|restricted access", page, re.I):
            raise SourceError("mangabuff: сайт закрыт для этой сети (403, геоблок/DDoS-Guard)")
        logged = _logged_in(page)
        if code in (401, 403, 404, 419) and not logged and sess.had:
            logged = _logged_in(sess.request("https://mangabuff.ru/", timeout=30)[1])
        if "/login" in urlparse(fin).path or (code in (401, 403, 404, 419) and not logged):
            raise need_login(f"mangabuff: без входа сайт не отдаёт главу (HTTP {code}).", sess)
        if code >= 400:
            raise SourceError(f"mangabuff: HTTP {code} на странице главы" + (" (и с входом — ссылки нет)" if code == 404 else ""))
        p = _ReaderImgs()
        p.feed(page)
        seen, urls = set(), []
        for raw in p.urls:
            absu = urljoin(meta.url, raw)
            if absu.startswith("http") and absu not in seen:
                seen.add(absu)
                urls.append(absu)
        if not urls:
            if CLOSED.search(re.sub(r"\s+", " ", page)):
                had = bool(read_cookie())
                if had and auth.load(DOMAIN).get("cookie"):
                    auth.mark_invalid(DOMAIN)
                raise AuthRequired("mangabuff: глава закрыта — нужен вход" + (" (сохранённые cookie не подошли или "
                                   "протухли)" if had else ""), DOMAIN, "cookie", "expired" if had else "login",
                                   AUTH_HINT, "https://mangabuff.ru/login")
            raise SourceError("mangabuff: на странице не нашёл картинок ридера")
        ih = {"Referer": meta.url, "Accept": "image/avif,image/webp,image/*,*/*;q=0.8"}
        cookie_h = self._headers(meta, True)
        return [PageRef(i, u, dict(ih, **({"Cookie": cookie_h["Cookie"]} if "Cookie" in cookie_h and
                                           _mb_host(urlparse(u).hostname) else {})))
                for i, u in enumerate(urls, 1)]

    def cover_info(self, source):
        import html as _html
        parts = [p for p in urlparse(source.get("url", "")).path.split("/") if p]
        info = {"language": "ru"}
        if len(parts) >= 2 and parts[0] == "manga":
            if len(parts) >= 4:
                info.update(volume=parts[2], chapter=parts[3])
            page, _s = title_page(parts[1])
            m = re.search(r"<h1[^>]*>(.*?)</h1>", page, re.S)
            if m:
                info["series"] = _html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip()
        return info
