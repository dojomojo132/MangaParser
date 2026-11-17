"""seimanga.me (сеть Grouple, зеркала 1.seimanga.me, 2.seimanga.me, …).

Тайтл: https://1.seimanga.me/<slug>
Глава: https://1.seimanga.me/<slug>/vol<том>/<глава>
Список глав — таблица #chapters-list на странице тайтла (data-vol, data-num = номер×10, href /volN/N).
Страницы главы: rm_h.readerInit(info, [[сервер, запасной, путь?t=&u=&h=, ширина, высота, запаснойURL], …], …).
Путь с ?t=&h= — ловушка (ответ 300 на чужую картинку). Сайт сам отрезает query у one-way.work,
картинка = сервер + путь без query, заголовок Referer обязателен.
Предупреждение 18+ снимается ?mtr=true. Если после этого вместо читалки страница входа —
AuthRequired, cookie из auth/seimanga.me.json (подойдёт и auth/<зеркало>.json).
"""
from __future__ import annotations

import html as _html
import re
from urllib.parse import urlparse

from .. import auth
from .base import (Adapter, AuthRequired, ChapterMeta, HttpError, NeedChapter, NotManga, PageRef, PaidChapter,
                   SourceError, http_text, in_spec, normalize_url, num, parse_spec, reading_by_pages, reading_for,
                   slugify)

DOMAIN = "seimanga.me"
AUTH_HINT = ("Войдите на seimanga (например https://1.seimanga.me) в браузере. F12 → Сеть → обновите страницу "
             "тайтла → первый запрос документа → Заголовки запроса → строка Cookie → «Копировать значение».")
CHAPTER_RX = re.compile(r"^/(?P<slug>[^/]+)/vol(?P<vol>\d+(?:\.\d+)?)/(?P<ch>\d+(?:\.\d+)?)/?$")
TITLE_RX = re.compile(r"^/(?P<slug>[^/]+)/?$")
RESERVED = {"list", "search", "internal", "page", "about", "rss", "api", "forum", "catalog", "login", "register",
            "tags", "genre", "person", "user", "sitemap"}
PIC_RX = re.compile(
    r"\['((?:\\'|[^'])*)','((?:\\'|[^'])*)',\"((?:\\\"|[^\"])*)\",(\d+),(\d+),\s*'((?:\\'|[^'])*)'\]")
ROW_RX = re.compile(
    r'<tr class="([^"]*\bitem-row\b[^"]*)" data-id="(\d+)" data-vol="([^"]*)" data-num="([^"]*)">([\s\S]*?)</tr>',
    re.I)
LOGIN_RX = re.compile(r"Если вам больше 18|save-mature|mtr-message|войдите|авторизуйтесь|необходимо авторизоваться", re.I)
PAID_RX = re.compile(r"купить\s+глав|доступн[ао]\s+подписчик|глава\s+платн|только\s+по\s+подписке", re.I)


def _clean(s: str) -> str:
    return _html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s or ""))).strip()


def _unesc(s: str) -> str:
    return (s or "").replace("\\'", "'").replace('\\"', '"').replace("\\/", "/").replace("\\\\", "\\")


def _same(a, b) -> bool:
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return str(a) == str(b)


def _cookie(host: str) -> str:
    """Cookie залогиненной сессии: сначала зеркало из ссылки, затем seimanga.me. Значения не печатать."""
    hosts = []
    h = (host or "").lower()
    if h.startswith("www."):
        h = h[4:]
    if h:
        hosts.append(h)
    if DOMAIN not in hosts:
        hosts.append(DOMAIN)
    parts, seen = [], set()
    for d in hosts:
        raw = auth.header_cookie((auth.load(d).get("cookie") or ""))
        for n, v in auth.cookie_pairs(raw).items():
            if n and n not in seen:
                seen.add(n)
                parts.append(f"{n}={v}")
    return "; ".join(parts)


def _need_login(had_cookie: bool, origin: str):
    if had_cookie:
        auth.mark_invalid(DOMAIN)
        raise AuthRequired("seimanga: сохранённый вход не открыл главу — сессия протухла или cookie не те",
                           DOMAIN, "cookie", "expired", AUTH_HINT, origin + "/")
    raise AuthRequired("seimanga: чтобы открыть главу, нужен вход на сайт",
                       DOMAIN, "cookie", "login", AUTH_HINT, origin + "/")


def _get(url: str, referer: str) -> tuple[str, bool]:
    host = urlparse(url).hostname or ""
    ck = _cookie(host)
    headers = {"Referer": referer, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
               "Accept-Language": "ru,en;q=0.8"}
    if ck:
        headers["Cookie"] = ck
    try:
        return http_text(url, headers, timeout=45), bool(ck)
    except HttpError as e:
        if e.status == 404:
            raise SourceError(f"seimanga: страница не найдена (404): {url.split('?', 1)[0]}") from None
        if e.status in (401, 403):
            _need_login(bool(ck), f"https://{host}")
        raise SourceError(f"seimanga: HTTP {e.status}") from None
    except OSError as e:
        raise SourceError(f"seimanga: {e}") from None


def _check_slug(slug: str) -> None:
    low = slug.lower()
    if low in RESERVED or low.endswith((".html", ".js", ".css", ".json", ".xml", ".ico", ".png", ".jpg", ".txt")):
        raise SourceError("seimanga: это не ссылка на тайтл. Нужна https://1.seimanga.me/<slug> или /<slug>/vol<том>/<глава>")


def _parse(url: str) -> tuple[str, str, str | None, str | None]:
    """-> (origin, slug, volume|None, chapter|None)."""
    url = normalize_url(url)
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if not host or not (host == DOMAIN or host.endswith("." + DOMAIN)):
        raise SourceError("seimanga: ожидается ссылка на seimanga.me")
    origin = f"https://{host}"
    path = p.path or "/"
    m = CHAPTER_RX.match(path)
    if m:
        _check_slug(m.group("slug"))
        return origin, m.group("slug"), num(m.group("vol")), num(m.group("ch"))
    m = TITLE_RX.match(path)
    if not m:
        raise SourceError("seimanga: нужна ссылка на тайтл https://1.seimanga.me/<slug> или главу /<slug>/vol<том>/<глава>")
    _check_slug(m.group("slug"))
    return origin, m.group("slug"), None, None


def _attr(tag: str, name: str) -> str:
    m = re.search(rf'\b{name}="([^"]*)"', tag or "")
    return _html.unescape(m.group(1)).strip() if m else ""


def _detail(html: str, label: str) -> str:
    m = re.search(rf'cr-info-details-item__title">\s*{label}\s*</div>\s*'
                  rf'<div class="cr-info-details-item__content">([\s\S]*?)</div>', html)
    return _clean(m.group(1)) if m else ""


def _chapters(html: str, origin: str, slug: str) -> tuple[str, str, list[dict]]:
    """-> (data-type, title_id, chapters по возрастанию тома и номера)."""
    start = html.find('id="chapters-list"')
    if start < 0:
        raise SourceError(f"seimanga: на странице «{slug}» нет списка глав")
    tag = html[start:html.find(">", start)]
    dtype = (_attr(tag, "data-type") or "").strip()
    tid = _attr(tag, "data-id")
    table_at = html.find("<table", start)
    table_end = html.find("</table>", table_at if table_at >= 0 else start)
    table = html[table_at:table_end] if table_at >= 0 and table_end >= 0 else ""
    found = {}
    for _cls, cid, vol, raw_num, body in ROW_RX.findall(table):
        a = re.search(r'<a[^>]*href="([^"]+)"[^>]*>([\s\S]*?)</a>', body)
        if not a:
            continue
        href = _html.unescape(a.group(1)).split("#", 1)[0]
        cm = re.search(r"/vol(\d+(?:\.\d+)?)/(\d+(?:\.\d+)?)", href)
        if cm:
            volume, chapter = num(cm.group(1)), num(cm.group(2))
        else:
            try:
                volume, chapter = num(vol), num(float(raw_num) / 10)
            except ValueError:
                continue
        team = _attr(re.search(r"<a\b[^>]*>", body).group(0) if re.search(r"<a\b[^>]*>", body) else "", "title")
        team = re.sub(r"\s*переводчик\s*$", "", team, flags=re.I).strip()
        found[cid] = {"id": cid, "volume": volume, "chapter": chapter, "title": _clean(a.group(2)),
                      "team": team, "paid": bool(PAID_RX.search(body)),
                      "url": f"{origin}/{slug}/vol{volume}/{chapter}"}
    chapters = sorted(found.values(), key=lambda c: (float(c["volume"]), float(c["chapter"]), int(c["id"])))
    return dtype, tid, chapters


def _parse_title(html: str, origin: str, slug: str) -> dict:
    name_m = re.search(r'<h1 class="cr-hero-names__main[^"]*"[^>]*>\s*([^<]+)', html)
    title = _clean(name_m.group(1)) if name_m else slug
    cat_m = re.search(r'href="/list/category/[^"]+"[^>]*>([^<]+)</a>', html)
    category = _clean(cat_m.group(1)) if cat_m else ""
    dtype, tid, chapters = _chapters(html, origin, slug)
    kind = category or dtype
    if re.search(r"ранобэ|новелл|novel|\bкниг", kind, re.I) or dtype.upper() in {"BOOK", "NOVEL", "RANOBE"}:
        raise NotManga(f"seimanga: «{title}» — {kind or dtype}, не манга")
    poster_tag = re.search(r"<img[^>]*cr-hero-poster__img[^>]*>", html)
    poster = ""
    adult = False
    if poster_tag:
        tag = poster_tag.group(0)
        poster = _attr(tag, "src") or _attr(tag, "data-src")
        adult = 'data-ui-view-blur="dangerous"' in tag
    persons = []
    seen = set()
    for role, person in re.findall(
            r'cr-main-person-item__role[^"]*"[^>]*>\s*([^<]+?)\s*</div>[\s\S]{0,500}?'
            r'cr-main-person-item__name[^"]*"[^>]*>\s*<a[^>]*>([^<]+)</a>', html):
        role, person = _clean(role), _clean(person)
        if person and (role, person) not in seen:
            seen.add((role, person))
            persons.append((role, person))
    authors = []
    for role, person in persons:
        if person not in authors and re.search(r"автор|художник", role, re.I):
            authors.append(person)
    if not authors:
        authors = list(dict.fromkeys(person for _r, person in persons))
    genres = list(dict.fromkeys(_clean(g) for g in re.findall(
        r'href="/list/genre/[^"]+"[^>]*>\s*<span>([^<]+)</span>', html) if _clean(g)))
    if not adult and any(re.search(r"эротик|хентай|яой|юри", g, re.I) for g in genres):
        adult = True
    alt_block = re.search(r'class="cr-hero-names__alt[\s\S]*?</h3>', html)
    alts = []
    if alt_block:
        for s in re.findall(r"<span>([^<]*)</span>", alt_block.group(0)):
            s = _clean(s)
            if s and s != "/":
                alts.append(s)
    year_m = re.search(r'href="/list/year/(\d+)"', html)
    desc_m = re.search(r'<meta itemprop="description" content="([^"]*)"', html)
    teams = list(dict.fromkeys(_clean(t) for t in re.findall(
        r'class="cr-team-item__name[^"]*"[^>]*>\s*([^<]+)', html) if _clean(t)))
    return {"title": title, "origin": origin, "slug": slug, "title_id": tid, "category": category,
            "data_type": dtype, "chapters": chapters, "poster": poster or None, "adult": adult,
            "authors": ", ".join(authors), "genres": genres, "alts": alts,
            "year": year_m.group(1) if year_m else None,
            "description": _html.unescape(desc_m.group(1)) if desc_m else "",
            "status": _detail(html, "Выпуск"), "translation": _detail(html, "Перевод"),
            "teams": teams, "base": slugify(slug, 60) or f"seimanga-{tid or slug}"}


def _title_page(origin: str, slug: str) -> str:
    html, _had = _get(f"{origin}/{slug}", origin + "/")
    return html


def _pic_url(server: str, path: str) -> str:
    path = _unesc(path).split("?", 1)[0]
    if path.startswith("http://") or path.startswith("https://"):
        url = path
    else:
        url = server.rstrip("/") + "/" + path.lstrip("/")
    if "one-way.work" in url:
        url = url.split("?", 1)[0]
    return url


def _pics(html: str) -> list[dict]:
    out = []
    for server, alt, path, w, h, extra in PIC_RX.findall(html):
        server, alt, extra = _unesc(server), _unesc(alt), _unesc(extra)
        url = _pic_url(server, path)
        fallback = []
        if alt.startswith("http"):
            fb = _pic_url(alt, path)
            if fb != url:
                fallback.append(fb)
        if extra:
            fb = extra if extra.startswith("http") else _pic_url(server, extra)
            if "one-way.work" in fb:
                fb = fb.split("?", 1)[0]
            if fb and fb != url and fb not in fallback:
                fallback.append(fb)
        out.append({"url": url, "fallback": fallback, "width": int(w), "height": int(h)})
    return out


def _chapter_pages(origin: str, slug: str, volume: str, chapter: str) -> tuple[list[dict], str]:
    page_url = f"{origin}/{slug}/vol{volume}/{chapter}?mtr=true"
    html, had = _get(page_url, f"{origin}/{slug}")
    pics = _pics(html) if "rm_h.readerInit" in html else []
    if pics:
        return pics, page_url
    if "rm_h.readerInit" in html:
        raise SourceError("seimanga: читалка открылась, но список страниц не разобран")
    if PAID_RX.search(html):
        raise PaidChapter("seimanga: глава платная — нужен аккаунт, у которого она открыта",
                          DOMAIN, "cookie", AUTH_HINT, origin + "/")
    if had or LOGIN_RX.search(html):
        _need_login(had, origin)
    raise SourceError("seimanga: не нашёл страниц главы")


class SeiManga(Adapter):
    name = "seimanga"
    domains = (DOMAIN,)
    needs_account = True

    def parse_url(self, url):
        try:
            origin, slug, vol, ch = _parse(url)
        except SourceError:
            return {"title_url": None, "volume": None, "chapter": None, "kind": "unknown"}
        return {"title_url": f"{origin}/{slug}", "volume": vol, "chapter": ch,
                "kind": "chapter" if ch else "title"}

    def title_info(self, url):
        origin, slug, _v, _c = _parse(url)
        info = _parse_title(_title_page(origin, slug), origin, slug)
        chs = info["chapters"]
        return {"title": info["title"], "title_url": f"{origin}/{slug}",
                "poster_url": info["poster"], "poster_headers": {"Referer": origin + "/"},
                "author": info["authors"] or None,
                "chapters": len(chs), "volumes": len({c["volume"] for c in chs}) or None,
                "kind": "title", "adult": info["adult"],
                "extra": {"original": info["alts"], "category": info["category"] or info["data_type"],
                          "genres": info["genres"], "year": info["year"], "status": info["status"],
                          "translation": info["translation"], "teams": info["teams"],
                          "description": info["description"]}}

    def _meta(self, info: dict, c: dict) -> ChapterMeta:
        kind = info["category"] or info["data_type"]
        reading = reading_for(kind)
        label = c["title"] or f"Том {c['volume']} глава {c['chapter']}"
        meta = ChapterMeta(site=self.name, url=c["url"], folder=f"{info['base']}-{c['volume']}-{c['chapter']}",
                           title=f"{info['title']} — {label}", reading=reading, pause_s=0.35,
                           extra={"origin": info["origin"], "slug": info["slug"], "title_id": info["title_id"],
                                  "chapter_id": c["id"], "team": c.get("team") or "", "category": kind},
                           series=info["title"], volume=c["volume"], number=c["chapter"], kind="chapter",
                           source_id=f"seimanga:{c['id']}")
        if meta.reading == "vertical":
            meta.warnings.append(f"тип {kind} — обычно вертикальный (вебтун)")
        return meta

    def resolve(self, url, chapter=None, volume=None):
        origin, slug, vol, ch = _parse(url)
        info = _parse_title(_title_page(origin, slug), origin, slug)
        chs = info["chapters"]
        if not chs:
            raise SourceError(f"seimanga: у «{info['title']}» нет глав")
        listing = [{k: c[k] for k in ("volume", "chapter", "title", "paid", "url")} for c in chs]
        if ch and chapter in (None, "") and volume in (None, ""):
            sel = [c for c in chs if _same(c["volume"], vol) and _same(c["chapter"], ch)]
            if not sel:
                raise NeedChapter(f"seimanga: глава том {vol} №{ch} не найдена в «{info['title']}» "
                                  f"({len(chs)} глав).", listing)
        elif chapter in (None, "") and volume in (None, ""):
            raise NeedChapter(f"Это тайтл «{info['title']}» ({len(chs)} глав). Укажите главу: ссылку на главу "
                              "или --chapter N (допустимо 1-3) / --volume N.", listing)
        else:
            cr = parse_spec(chapter) if chapter not in (None, "") else None
            vr = parse_spec(volume) if volume not in (None, "") else None
            sel = [c for c in chs if (cr is None or in_spec(c["chapter"], cr)) and (vr is None or in_spec(c["volume"] or 0, vr))]
            if not sel:
                raise NeedChapter(f"seimanga: глава {chapter or ''} {('том ' + str(volume)) if volume else ''} "
                                  f"не найдена в «{info['title']}» ({len(chs)} глав).", listing)
        return [self._meta(info, c) for c in sel]

    def list_pages(self, meta):
        ex = meta.extra
        pics, page_url = _chapter_pages(ex["origin"], ex["slug"], meta.volume, meta.number)
        meta.reading, why = reading_by_pages(meta.reading, [(p["width"], p["height"]) for p in pics])
        if why:
            meta.warnings.append(why)
        host = urlparse(ex["origin"]).hostname or ""
        ck = _cookie(host)
        headers = {"Referer": page_url, "Accept": "image/avif,image/webp,image/*,*/*;q=0.8"}
        if ck:
            headers["Cookie"] = ck
        return [PageRef(i, p["url"], dict(headers), fallback_urls=p["fallback"],
                        width=p["width"], height=p["height"]) for i, p in enumerate(pics, 1)]

    def refresh(self, meta, page, status):
        if status not in (403, 404):
            return None
        pics, page_url = _chapter_pages(meta.extra["origin"], meta.extra["slug"], meta.volume, meta.number)
        if page.index < 1 or page.index > len(pics):
            return None
        p = pics[page.index - 1]
        if p["url"] == page.url and p["fallback"] == list(page.fallback_urls):
            return None
        host = urlparse(meta.extra["origin"]).hostname or ""
        ck = _cookie(host)
        headers = {"Referer": page_url, "Accept": "image/avif,image/webp,image/*,*/*;q=0.8"}
        if ck:
            headers["Cookie"] = ck
        return PageRef(page.index, p["url"], headers, fallback_urls=p["fallback"],
                       width=p["width"], height=p["height"])

    def check_auth(self):
        ck = _cookie("1." + DOMAIN)
        if not ck:
            return {"ok": False, "message": "cookie не сохранены"}
        try:
            html, _had = _get(f"https://1.{DOMAIN}/", f"https://1.{DOMAIN}/")
        except SourceError as e:
            return {"ok": False, "message": str(e)[:180]}
        ok = bool(re.search(r"current_user_id\s*=\s*['\"]?\d+", html))
        return {"ok": ok, "message": "вход принят" if ok else "сайт не видит аккаунт — обновите cookie"}

    def cover_info(self, source):
        res = {"language": "ru", "series": source.get("series") or ""}
        if source.get("volume"):
            res["volume"] = source["volume"]
        if source.get("number"):
            res["chapter"] = source["number"]
        extra = source.get("extra") or {}
        if extra.get("team"):
            res["team"] = extra["team"]
        origin, slug = extra.get("origin"), extra.get("slug")
        if not origin or not slug:
            return res
        try:
            info = _parse_title(_title_page(origin, slug), origin, slug)
        except SourceError:
            return res
        res["series"] = info["title"]
        if info["authors"]:
            res["authors"] = info["authors"]
        if not res.get("team") and info["teams"]:
            res["team"] = ", ".join(info["teams"])
        return res
