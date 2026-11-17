"""manga.in.ua (DLE, укр.): за Cloudflare, но без капчи — обычные запросы проходят.

Тайтл: /mangas/<жанр>/<news_id>-<slug>.html (или короткая /<news_id>-.html — сайт сам редиректит на полную).
Список глав: POST /engine/ajax/controller.php?mod=load_chapters {action=show, news_id, news_category,
this_link, user_hash} — user_hash = site_login_hash со страницы, нужна та же сессия (PHPSESSID).
Ответ — HTML: div.ltcitems[manga-tom][manga-chappter][translate] > a[href=/chapters/<id>-….html].
Глава: /chapters/<chapter_id>-<slug>.html; saveChapterInfo(<news_id>, <том>, <глава>) на странице;
картинки: GET controller.php?mod=load_chapters_image {news_id=<chapter_id>, action=show, user_hash}
-> <img data-src="https://manga.in.ua/uploads/posts/…webp">.

ВАЖНО: AJAX-ответы (список глав и картинок) сайт отдаёт пустыми для некоторых сетей (из дата-центра в США
было пусто, с домашнего ПК — всё есть). Пустой ответ -> понятная SourceError.
Вход для обычных глав не нужен; если сохранён auth/manga.in.ua.json (cookie) — подставляется в запросы.
"""
from __future__ import annotations

import html as _html
import re
import threading
import time
from urllib.parse import urlencode, urljoin, urlparse

from .. import auth
from .base import (UA, Adapter, AuthRequired, ChapterMeta, NeedChapter, PageRef, SourceError, in_spec, num,
                   parse_spec, reading_for, slugify)

DOMAIN = "manga.in.ua"
BASE = "https://manga.in.ua"
AJAX = BASE + "/engine/ajax/controller.php"
AUTH_HINT = ("Войдите на manga.in.ua в браузере, F12 → Network (Мережа) → F5 → первый запрос document → "
             "Request Headers → строка Cookie → «Копировать значение» (нужны dle_user_id и dle_password).")
LOGIN_RX = re.compile(r"(?:лише|тільки|только)\s+(?:для\s+)?(?:зареєстрован|авторизован|зарегистрирован)|"
                      r"увійдіть,?\s+щоб|необхідно\s+(?:увійти|авторизуватися)", re.I)
TITLE_RX = re.compile(r"^/(?:mangas/[^/]+/)?(\d+)-[^/]*\.html$")
CHAPTER_RX = re.compile(r"^/chapters/(\d+)-([^/]*)\.html$")
MIN_GAP = 0.8                     # с между запросами к сайту (иначе быстро ловим HTTP 429)
_RATE = {"last": 0.0}
_RATE_LOCK = threading.Lock()
_RATE_LOCAL = threading.local()


def _throttle() -> None:
    """В спокойном режиме пауза общая на процесс. В быстром — своя у каждого потока, иначе 2 главы не ускоряют."""
    from .. import pace
    if pace.mode_for(DOMAIN) == "calm":
        with _RATE_LOCK:
            wait = _RATE["last"] + MIN_GAP - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            _RATE["last"] = time.monotonic()
        return
    last = getattr(_RATE_LOCAL, "last", 0.0)
    wait = last + MIN_GAP - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    _RATE_LOCAL.last = time.monotonic()


def _clean(s: str) -> str:
    return _html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s or ""))).strip()


class Session:
    """Запросы с общим CookieJar (user_hash привязан к PHPSESSID). Сохранённые cookie (если есть) — из auth."""

    def __init__(self):
        import http.cookiejar
        import urllib.request
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.cookie = auth.header_cookie(auth.load(DOMAIN).get("cookie") or "")
        self.had = bool(self.cookie)
        for n, v in auth.cookie_pairs(self.cookie).items():
            self.jar.set_cookie(http.cookiejar.Cookie(0, n, v, None, False, ".manga.in.ua", True, True, "/", True,
                                                      False, None, True, None, None, {}))

    def get(self, url, data: dict | None = None, headers: dict | None = None, timeout: float = 45):
        """-> (код, текст, итоговый url). 4xx/5xx — не исключение. 429/503 — пауза (Retry-After) и повтор."""
        for attempt in range(5):
            code, txt, fin, retry_after = self._get(url, data, headers, timeout)
            if code == 429:
                from .. import pace
                pace.observe_http(DOMAIN, 429, txt)
            if code not in (429, 503) or attempt == 4:
                return code, txt, fin
            time.sleep(min(60.0, retry_after or 4.0 * 2 ** attempt))
        return code, txt, fin

    def _get(self, url, data, headers, timeout):
        import urllib.error
        import urllib.request
        h = {"User-Agent": UA, "Accept-Language": "uk-UA,uk;q=0.9,ru;q=0.6,en;q=0.5",
             "Accept": "text/html,application/xhtml+xml,*/*;q=0.8", "Referer": BASE + "/"}
        h.update(headers or {})
        body = None
        if data is not None:
            body = urlencode(data).encode()
            h.setdefault("Content-Type", "application/x-www-form-urlencoded; charset=UTF-8")
        req = urllib.request.Request(url, data=body, headers=h, method="POST" if body is not None else "GET")
        _throttle()
        try:
            with self.opener.open(req, timeout=timeout) as r:
                return r.status, r.read().decode("utf-8", "replace"), r.url, 0.0
        except urllib.error.HTTPError as e:
            try:
                txt = e.read(200000).decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                txt = ""
            try:
                ra = float(e.headers.get("Retry-After") or 0)
            except (TypeError, ValueError):
                ra = 0.0
            return e.code, txt, url, ra
        except Exception as e:  # noqa: BLE001
            raise SourceError(f"manga.in.ua: сеть ({type(e).__name__}: {e})") from None

    def page(self, url, what="страница"):
        code, txt, fin = self.get(url)
        if code == 404:
            raise SourceError(f"manga.in.ua: {what} не найдена (404) — проверьте ссылку")
        if code in (401, 403) and re.search(r"cloudflare|cf-chl|challenge", txt, re.I):
            raise SourceError(f"manga.in.ua: Cloudflare не пустил запрос (HTTP {code}) — попробуйте позже/из другой сети")
        if code == 429:
            raise SourceError(f"manga.in.ua: сайт ограничил частоту запросов (HTTP 429, {what}) — подождите минуту и повторите")
        if code >= 400:
            raise SourceError(f"manga.in.ua: HTTP {code} ({what})")
        return txt, fin

    def ajax(self, params: dict, referer: str, post: bool):
        h = {"X-Requested-With": "XMLHttpRequest", "Referer": referer, "Origin": BASE,
             "Accept": "text/html, */*; q=0.01"}
        if post:
            code, txt, _ = self.get(f"{AJAX}?mod={params.pop('mod')}", params, h)
        else:
            code, txt, _ = self.get(f"{AJAX}?{urlencode(params)}", None, h)
        if code >= 400:
            raise SourceError(f"manga.in.ua: HTTP {code} от AJAX ({params.get('action')})")
        return txt.strip()


def _hash(page: str) -> str:
    m = re.search(r"site_login_hash\s*=\s*'([0-9a-f]+)'", page)
    if not m:
        raise SourceError("manga.in.ua: на странице нет site_login_hash (сайт поменялся?)")
    return m.group(1)


def _need_login(msg: str, sess: Session) -> AuthRequired:
    if sess.had:
        auth.mark_invalid(DOMAIN)
    return AuthRequired(msg + (" Сохранённые cookie не подошли." if sess.had else ""), DOMAIN, "cookie",
                        "expired" if sess.had else "login", AUTH_HINT, BASE + "/index.php?do=register")


def _title_page(news_id: str, sess: Session | None = None) -> tuple[str, str, Session]:
    s = sess or Session()
    page, fin = s.page(f"{BASE}/{news_id}-.html", "страница тайтла")
    if 'id="linkstocomics"' not in page:
        if LOGIN_RX.search(_clean(page)):
            raise _need_login("manga.in.ua: тайтл виден только вошедшим.", s)
        raise SourceError("manga.in.ua: это не страница манґи (нет списка розділів)")
    return page, fin, s


def _title_fields(page: str) -> dict:
    fields = {}
    for sub, desc in re.findall(r'<div class="item__full-sidebar--sub">(.*?)</div>\s*'
                                r'<span class="item__full-sidebar--description">(.*?)</span>\s*</div>', page, re.S):
        fields.setdefault(_clean(sub).rstrip(":"), _clean(desc))
    name = re.search(r'<span class="UAname">(.*?)</span>', page, re.S) or re.search(r"<h1[^>]*>(.*?)</h1>", page, re.S)
    poster = re.search(r'class="item__full-sidebar--poster"[^>]*>\s*<figure>\s*<img[^>]*src="([^"]+)"', page, re.S) or \
        re.search(r'<meta property="og:image" content="([^"]+)"', page)
    alt = [_clean(x) for x in re.findall(r'<span class="(?:ENGname|ORGname|JPname)[^"]*">(.*?)</span>', page, re.S)]
    return {"title": _clean(name.group(1)) if name else "", "fields": fields,
            "poster": urljoin(BASE, _html.unescape(poster.group(1))) if poster else None, "alt": [a for a in alt if a]}


def _listing(news_id: str, page: str, fin: str, sess: Session) -> list[dict]:
    cat = re.search(r'id="linkstocomics"[^>]*data-news_category="(\d+)"', page)
    link = re.search(r'id="linkstocomics"[^>]*data-this_link="([^"]*)"', page)
    body = sess.ajax({"mod": "load_chapters", "action": "show", "news_id": news_id,
                      "news_category": cat.group(1) if cat else "1",
                      "this_link": link.group(1) if link and cat and cat.group(1) == "54" else "",
                      "user_hash": _hash(page)}, fin, post=True)
    if body == "hash":
        raise SourceError("manga.in.ua: сайт сказал «сессия закончилась» (hash) — повторите")
    if not body or body in ("empty", "error"):
        raise SourceError("manga.in.ua: сайт вернул пустой список розділів (бывает для некоторых сетей/VPN — "
                          "запустите с домашнего ПК)")
    seen, out = set(), []
    for attrs, href, text in re.findall(r'<div class="ltcitems"([^>]*)>.*?<a href="([^"]+)"[^>]*>(.*?)</a>', body, re.S):
        vol = (re.search(r'manga-tom="([^"]*)"', attrs) or [None, ""])[1].strip()
        ch = (re.search(r'manga-chappter="([^"]*)"', attrs) or [None, ""])[1].strip()
        tr = _html.unescape((re.search(r'translate="([^"]*)"', attrs) or [None, ""])[1]).strip()
        m = CHAPTER_RX.match(urlparse(href).path)
        if not m or not ch:
            continue
        key = (vol, ch)
        name = _clean(text)
        out.append({"volume": num(vol) if vol else None, "chapter": num(ch), "url": urljoin(BASE, href),
                    "title": re.sub(r"^Том\s*[\d.]+\.\s*Розділ\s*[\d.]+\s*-?\s*", "", name), "paid": False,
                    "chapter_id": m.group(1), "team": tr if tr != "не вказано" else "", "dup": key in seen})
        seen.add(key)
    if not out:
        raise SourceError("manga.in.ua: в ответе нет ни одной ссылки на розділ (сайт поменял разметку?)")
    out.sort(key=lambda c: (float(c["chapter"]) if re.fullmatch(r"\d+(?:\.\d+)?", c["chapter"]) else 1e9,
                            float(c["volume"] or 0)))
    return out


def _chapter_info(url: str, sess: Session) -> dict:
    page, fin = sess.page(url, "страница розділу")
    m = re.search(r"saveChapterInfo\(\s*(\d+)\s*,\s*['\"]?([\d.]+)?['\"]?\s*,\s*['\"]?([\d.]+)['\"]?\s*\)", page)
    t = re.search(r"Том:\s*([\d.]+)\.\s*Розділ:\s*([\d.]+)", page)
    nid = m.group(1) if m else (re.search(r'<a href="/(\d+)-\.html"', page) or [None, None])[1]
    vol = (m.group(2) if m and m.group(2) else (t.group(1) if t else None))
    ch = m.group(3) if m else (t.group(2) if t else None)
    cid = re.search(r'id="comics"[^>]*data-news_id="?(\d+)', page)
    tr = re.search(r"<b>Переклад:</b>\s*([^<]+)", page)
    return {"page": page, "final": fin, "news_id": nid, "volume": num(vol) if vol else None,
            "chapter": num(ch) if ch else None, "chapter_id": cid.group(1) if cid else None,
            "team": _clean(tr.group(1)) if tr else ""}


class MangaInUa(Adapter):
    name = "manga.in.ua"
    domains = ("manga.in.ua",)

    @staticmethod
    def _kind(url):
        path = urlparse(url).path
        m = CHAPTER_RX.match(path)
        if m:
            return "chapter", m.group(1)
        m = TITLE_RX.match(path)
        if m:
            return "title", m.group(1)
        raise SourceError("manga.in.ua: нужна ссылка на тайтл https://manga.in.ua/mangas/<жанр>/<id>-<назва>.html "
                          "или на розділ https://manga.in.ua/chapters/<id>-<назва>.html")

    def parse_url(self, url):
        kind, xid = self._kind(url)
        if kind == "title":
            return {"title_url": url.split("?", 1)[0].split("#", 1)[0], "volume": None, "chapter": None, "kind": "title"}
        ci = _chapter_info(url, Session())  # один запрос: id тайтла, том, розділ
        slug = CHAPTER_RX.match(urlparse(url).path).group(2)
        vol, ch = ci["volume"], ci["chapter"]
        if not ch:
            m = re.search(r"tom-(\d+)-rozdil-(\d+(?:-\d+)?)$", slug)
            vol, ch = (m.group(1), m.group(2).replace("-", ".")) if m else (vol, ch)
        return {"title_url": f"{BASE}/{ci['news_id']}-.html" if ci["news_id"] else None,
                "volume": vol, "chapter": ch, "kind": "chapter"}

    def title_info(self, url):
        kind, xid = self._kind(url)
        sess = Session()
        if kind == "chapter":
            xid = _chapter_info(url, sess)["news_id"]
            if not xid:
                raise SourceError("manga.in.ua: на странице розділу не нашёл ссылку на тайтл")
        page, fin, sess = _title_page(xid, sess)
        info = _title_fields(page)
        f = info["fields"]
        try:
            lst = _listing(xid, page, fin, sess)
        except SourceError:
            lst = None
        uniq = {(c["volume"], c["chapter"]) for c in lst or []}
        return {"title": info["title"], "title_url": fin, "poster_url": info["poster"],
                "poster_headers": {"Referer": BASE + "/"},
                "author": f.get("Автор") or f.get("Автори") or f.get("Художник") or None,
                "chapters": len(uniq) if lst else (int(re.match(r"\d+", f.get("Розділи", "")).group(0))
                                                    if re.match(r"\d+", f.get("Розділи", "")) else None),
                "volumes": len({c["volume"] for c in lst or [] if c["volume"]}) or None, "kind": "title",
                "adult": "18" in f.get("Віковий рейтинг", ""),
                "extra": {"type": f.get("Тип", ""), "year": f.get("Рік", ""), "status": f.get("Статус", ""),
                          "translation_status": f.get("Статус перекладу", ""), "team": f.get("Переклад", ""),
                          "genres": f.get("Жанри", ""), "age": f.get("Віковий рейтинг", ""), "alt_titles": info["alt"],
                          "listing_full": lst is not None}}

    def _meta(self, series: str, typ: str, c: dict) -> ChapterMeta:
        vol, ch = c.get("volume"), c["chapter"]
        base = slugify(series, 40) or f"manga-in-ua-{c.get('news_id') or ''}".strip("-")
        meta = ChapterMeta(site=self.name, url=c["url"], folder=f"{base}-{vol or 0}-{ch}",
                           title=f"{series} — том {vol}, розділ {ch}" if vol else f"{series} — розділ {ch}",
                           reading=reading_for(typ),
                           pause_s=0.8, extra={"chapter_id": c.get("chapter_id"), "news_id": c.get("news_id"),
                                               "type": typ, "team": c.get("team", "")},
                           series=series, volume=vol, number=ch, kind="chapter",
                           source_id=f"manga.in.ua:{c.get('chapter_id')}")
        if meta.reading == "vertical":
            meta.warnings.append(f"тип «{typ}» — возможен вебтун")
        return meta

    def resolve(self, url, chapter=None, volume=None):
        kind, xid = self._kind(url)
        sess = Session()
        if kind == "chapter" and chapter in (None, "") and volume in (None, ""):
            ci = _chapter_info(url, sess)
            if not ci["news_id"]:
                raise SourceError("manga.in.ua: на странице розділу не нашёл id тайтла")
            page, _fin, sess = _title_page(ci["news_id"], sess)
            info = _title_fields(page)
            c = {"volume": ci["volume"], "chapter": ci["chapter"] or "0", "url": url, "news_id": ci["news_id"],
                 "chapter_id": CHAPTER_RX.match(urlparse(url).path).group(1), "team": ci["team"]}
            return [self._meta(info["title"], info["fields"].get("Тип", ""), c)]
        if kind == "chapter":
            xid = _chapter_info(url, sess)["news_id"]
            if not xid:
                raise SourceError("manga.in.ua: на странице розділу не нашёл id тайтла")
        page, fin, sess = _title_page(xid, sess)
        info = _title_fields(page)
        listing = _listing(xid, page, fin, sess)
        for c in listing:
            c["news_id"] = xid
        pub = [{k: c[k] for k in ("volume", "chapter", "title", "paid", "url")} for c in listing if not c["dup"]]
        if chapter in (None, "") and volume in (None, ""):
            raise NeedChapter(f"Это тайтл «{info['title']}» ({len(pub)} розділів, томов "
                              f"{len({c['volume'] for c in pub if c['volume']})}). Укажите главу и/или том: "
                              "поля «Глава»/«Том» или --chapter N (диапазон 1-3) / --volume N.", pub)
        cr = parse_spec(chapter) if chapter not in (None, "") else None
        vr = parse_spec(volume) if volume not in (None, "") else None
        sel = [c for c in listing if not c["dup"] and (cr is None or in_spec(c["chapter"], cr))
               and (vr is None or in_spec(c["volume"], vr))]
        if not sel:
            what = (f"розділів {chapter}" if chapter else "розділів") + (f" в томе {volume}" if volume else "")
            raise NeedChapter(f"manga.in.ua: {what} нет в «{info['title']}» ({len(pub)} розділів).", pub)
        metas = [self._meta(info["title"], info["fields"].get("Тип", ""), c) for c in sel]
        dups = [c for c in listing if c["dup"] and any((c["volume"], c["chapter"]) == (s["volume"], s["chapter"]) for s in sel)]
        if dups:
            metas[0].warnings.append(f"есть альтернативные переводы для {len(dups)} розділ(ів) — взят первый в списке")
        return metas

    def list_pages(self, meta):
        sess = Session()
        ci = _chapter_info(meta.url, sess)
        page = ci["page"]
        if not ci["chapter_id"]:
            if LOGIN_RX.search(_clean(page)):
                raise _need_login("manga.in.ua: розділ доступний лише після входу.", sess)
            raise SourceError("manga.in.ua: на странице розділу нет блока с картинками (#comics)")
        body = ""
        for _ in range(2):
            body = sess.ajax({"mod": "load_chapters_image", "news_id": ci["chapter_id"], "action": "show",
                              "user_hash": _hash(page)}, ci["final"], post=False)
            if body != "hash":
                break
            ci = _chapter_info(meta.url, sess)
            page = ci["page"]
        if body == "hash":
            raise SourceError("manga.in.ua: сайт дважды ответил «сессия закончилась» (hash)")
        srcs = re.findall(r'<img[^>]+data-src="([^"]+)"', body) or re.findall(r'<img[^>]+src="([^"]+)"', body)
        srcs = [urljoin(BASE, _html.unescape(s)) for s in srcs if not s.startswith("data:")]
        if not srcs:
            if LOGIN_RX.search(_clean(body)):
                raise _need_login("manga.in.ua: розділ доступний лише після входу.", sess)
            raise SourceError("manga.in.ua: сайт вернул пустой список картинок (бывает для некоторых сетей/VPN — "
                              "запустите с домашнего ПК)")
        seen, out = set(), []
        for s in srcs:
            if s in seen:
                continue
            seen.add(s)
            ext = s.split("?", 1)[0].rsplit(".", 1)[-1].lower()
            out.append(PageRef(len(out) + 1, s, {"Referer": meta.url, "Accept": "image/avif,image/webp,image/*,*/*;q=0.8"},
                               ext=ext if ext in ("webp", "jpg", "jpeg", "png", "gif", "avif") else None))
        return out

    def cover_info(self, source):
        res = {"language": "uk"}
        if source.get("volume"):
            res["volume"] = source["volume"]
        if source.get("chapter"):
            res["chapter"] = source["chapter"]
        try:
            sess = Session()
            ci = _chapter_info(source.get("url", ""), sess)
            res.update(volume=ci["volume"] or res.get("volume"), chapter=ci["chapter"] or res.get("chapter"))
            if ci["team"]:
                res["team"] = ci["team"]
            if ci["news_id"]:
                page, _f, _s = _title_page(ci["news_id"], sess)
                info = _title_fields(page)
                res["series"] = info["title"]
                a = info["fields"].get("Автор") or info["fields"].get("Автори")
                if a:
                    res["authors"] = a
                res.setdefault("team", info["fields"].get("Переклад", ""))
        except SourceError:
            res.setdefault("series", source.get("series", ""))
        return res
