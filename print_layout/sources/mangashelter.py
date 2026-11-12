"""mangashelter.com (Сховище Манґи, укр.): Django-сайт за Cloudflare (curl/urllib проходят без капчи).

Тайтл: /manga/<slug>/ — карточка (h1.manga-title, обложка og:image, автор, переклад, «Сторінок», «Розділів»).
Ридер: /manga/read/<slug> (#manga-data: data-type manga|manhwa|comic, data-series).
Страницы: JSON GET /api/manga-pages/<slug>/?offset=N&limit=50 -> {"items":[{"page_number","image"}],
"total_pages_count","next_offset"}; картинки на s3.mangashelter.com (webp, Referer не нужен, но шлём).

Серии: каждая глава — отдельный «тайтл» со своим slug (<корень>, <корень>-1, <корень>-2 …); на странице
любой главы есть ul.chapters-list со всеми главами («N розділ», активная — class="chapter active").
Поэтому: ваншот (/manga/<slug>/ без списка глав) качается сразу; /manga/read/<slug> или страница НЕ первой
главы серии — это глава; страница первой главы серии (корень) — тайтл: нужна --chapter (иначе NeedChapter).
Регистрация для чтения не нужна (вход есть только для оценок/избранного).
"""
from __future__ import annotations

import html as _html
import json
import re
from urllib.parse import quote, urlparse

from .base import (Adapter, AuthRequired, ChapterMeta, HttpError, NeedChapter, PageRef, SourceError, http_text,
                   in_spec, num, parse_spec, reading_for, slugify)

DOMAIN = "mangashelter.com"
BASE = "https://mangashelter.com"
HDR = {"Referer": BASE + "/", "Accept-Language": "uk,ru;q=0.8,en;q=0.6"}
_SLUG = r"[^/?#]+"


def _clean(s: str) -> str:
    return _html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s or ""))).strip()


def _get(url: str, accept: str = "text/html", timeout: float = 40) -> str:
    try:
        return http_text(url, dict(HDR, Accept=accept), timeout=timeout)
    except HttpError as e:
        if e.status == 404:
            raise SourceError(f"mangashelter: нет такой страницы (404): {url}") from None
        if e.status in (401, 403) and b"cloudflare" in (e.body or b"").lower() and b"login" not in (e.body or b"").lower():
            raise SourceError(f"mangashelter: Cloudflare не пустил запрос (HTTP {e.status}) — попробуйте позже "
                              "или из другой сети") from None
        if e.status in (401, 403):
            raise AuthRequired(f"mangashelter: сайт не отдаёт страницу без входа (HTTP {e.status})", DOMAIN, "cookie",
                               "login", "Войдите на mangashelter.com, F12 → Network → F5 → первый запрос document → "
                               "Request Headers → Cookie → скопируйте значение.", BASE + "/account/login/") from None
        raise SourceError(f"mangashelter: HTTP {e.status}: {url}") from None


def _slug_of(url: str) -> tuple[str, bool]:
    """-> (slug, это ссылка на ридер /manga/read/<slug>)."""
    path = urlparse(url).path
    m = re.match(rf"^/manga/read/({_SLUG})/?$", path)
    if m:
        return m.group(1), True
    m = re.match(rf"^/manga/({_SLUG})/?$", path)
    if m and m.group(1) != "read":
        return m.group(1), False
    raise SourceError("mangashelter: нужна ссылка вида https://mangashelter.com/manga/<назва>/ "
                      "или https://mangashelter.com/manga/read/<назва>")


def _info(slug: str) -> dict:
    """Карточка тайтла/главы со страницы /manga/<slug>/."""
    page = _get(f"{BASE}/manga/{quote(slug)}/")

    def field(label):
        m = re.search(rf"<strong>\s*{label}:?\s*</strong>(.*?)</p>", page, re.S)
        return _clean(m.group(1)) if m else ""
    title = _clean((re.search(r'<h1[^>]*class="manga-title"[^>]*>(.*?)</h1>', page, re.S) or [None, ""])[1])
    if not title:
        og = re.search(r'<meta property="og:title" content="([^"]+)"', page)
        title = _html.unescape(og.group(1)).split(" - читати")[0].strip() if og else slug
    poster = re.search(r'<meta property="og:image" content="([^"]+)"', page) or \
        re.search(r'class="preview-image">\s*<img src="([^"]+)"', page)
    chapters = []
    lst = re.search(r'<ul class="chapters-list">(.*?)</ul>', page, re.S)
    if lst:
        for href, cls, body in re.findall(r'<a href="/manga/([^"/]+)/"\s*class="(chapter[^"]*)"[^>]*>(.*?)</a>',
                                          lst.group(1), re.S):
            n = re.search(r"(\d+(?:[.,]\d+)?)\s*розділ", _clean(body), re.I)
            name = re.search(r'class="chapter-name">\s*—?\s*(.*?)</span>', body, re.S)
            chapters.append({"slug": href, "chapter": num(n.group(1).replace(",", ".")) if n else str(len(chapters) + 1),
                             "title": _clean(name.group(1)) if name else "", "active": "active" in cls.split(),
                             "volume": None, "paid": False, "url": f"{BASE}/manga/read/{href}"})
    pages = re.search(r"<strong>\s*Сторінок:\s*</strong>\s*<span[^>]*>(\d+)</span>", page)
    genres = [_clean(g) for g in re.findall(r'itemprop="genre"[^>]*>(.*?)</a>', page, re.S)]
    return {"slug": slug, "title": title, "poster": _html.unescape(poster.group(1)) if poster else None,
            "author": field("Автор") or None, "team": field("Переклад"), "pages": int(pages.group(1)) if pages else None,
            "status": field("Статус перекладу"), "chapters_label": field("Розділів"), "genres": genres,
            "chapters": chapters}


def _root(info: dict) -> str:
    return info["chapters"][0]["slug"] if info["chapters"] else info["slug"]


def _active(info: dict) -> dict | None:
    return next((c for c in info["chapters"] if c["active"] or c["slug"] == info["slug"]), None)


class MangaShelter(Adapter):
    name = "mangashelter"
    domains = ("mangashelter.com",)

    def parse_url(self, url):
        slug, is_read = _slug_of(url)
        info = _info(slug)  # один лёгкий запрос: ваншот это или серия
        if not info["chapters"]:
            return {"title_url": None, "volume": None, "chapter": None, "kind": "oneshot"}
        root = _root(info)
        cur = _active(info)
        if slug == root and not is_read:
            return {"title_url": f"{BASE}/manga/{root}/", "volume": None, "chapter": None, "kind": "title"}
        return {"title_url": f"{BASE}/manga/{root}/", "volume": None, "chapter": cur["chapter"] if cur else None,
                "kind": "chapter"}

    def title_info(self, url):
        slug, _r = _slug_of(url)
        info = _info(slug)
        series = bool(info["chapters"])
        root = _root(info)
        return {"title": info["title"], "title_url": f"{BASE}/manga/{root}/",
                "poster_url": info["poster"], "poster_headers": dict(HDR),
                "author": info["author"], "chapters": len(info["chapters"]) if series else 1, "volumes": None,
                "kind": "title" if series else "oneshot", "adult": True,
                "extra": {"team": info["team"], "status": info["status"], "pages": info["pages"],
                          "genres": info["genres"], "chapters_label": info["chapters_label"]}}

    def _reader_type(self, slug: str) -> str:
        try:
            page = _get(f"{BASE}/manga/read/{quote(slug)}", timeout=30)
            m = re.search(r'id="manga-data"[^>]*data-type="([^"]*)"', page, re.S)
            return m.group(1) if m else ""
        except SourceError:
            return ""

    def _meta(self, info: dict, ch: dict | None, typ: str) -> ChapterMeta:
        slug = ch["slug"] if ch else info["slug"]
        root = _root(info)
        if ch:
            folder = f"{slugify(root, 50) or 'mangashelter'}-{ch['chapter']}"
            title = f"{info['title']} — розділ {ch['chapter']}"
        else:
            folder = slugify(slug, 60) or "mangashelter"
            title = info["title"]
        meta = ChapterMeta(site=self.name, url=f"{BASE}/manga/read/{slug}", folder=folder, title=title,
                           reading=reading_for(typ), pause_s=0.3,
                           extra={"slug": slug, "root": root, "type": typ, "pages": info.get("pages") if not ch else None},
                           series=info["title"], volume=None, number=ch["chapter"] if ch else None,
                           kind="chapter" if ch else "oneshot", source_id=f"mangashelter:{slug}")
        if meta.reading == "vertical":
            meta.warnings.append(f"тип {typ} — возможен вебтун (узкие длинные полосы)")
        return meta

    def resolve(self, url, chapter=None, volume=None):
        slug, is_read = _slug_of(url)
        info = _info(slug)
        if not info["chapters"]:            # ваншот: одна «глава», том/глава не нужны
            if chapter not in (None, "") and str(chapter).strip() not in ("1",):
                raise NeedChapter(f"mangashelter: «{info['title']}» — ваншот, глав кроме 1 нет.",
                                  [{"volume": None, "chapter": "1", "title": info["title"], "paid": False,
                                    "url": f"{BASE}/manga/read/{slug}"}])
            return [self._meta(info, None, self._reader_type(slug))]
        listing = [{k: c[k] for k in ("volume", "chapter", "title", "paid", "url")} for c in info["chapters"]]
        root = _root(info)
        if chapter in (None, ""):
            if slug == root and not is_read:
                raise NeedChapter(f"Это тайтл «{info['title']}» ({len(listing)} глав). Укажите главу: "
                                  "поле «Глава» или --chapter N (диапазон 1-3).", listing)
            cur = _active(info) or {"slug": slug, "chapter": "1"}
            sel = [cur]
        else:
            ranges = parse_spec(chapter)
            sel = [c for c in info["chapters"] if in_spec(c["chapter"], ranges)]
            if not sel:
                raise NeedChapter(f"mangashelter: глав {chapter} нет в «{info['title']}» ({len(listing)} глав).",
                                  listing)
        typ = self._reader_type(sel[0]["slug"])
        return [self._meta(info, c, typ) for c in sel]

    def list_pages(self, meta):
        slug = meta.extra["slug"]
        items, offset, total = [], 0, None
        for _ in range(100):
            raw = _get(f"{BASE}/api/manga-pages/{quote(slug)}/?offset={offset}&limit=50", "application/json")
            try:
                d = json.loads(raw)
            except ValueError:
                raise SourceError("mangashelter: API страниц вернул не JSON (Cloudflare/сайт поменялся?)") from None
            got = [x for x in d.get("items") or [] if isinstance(x, dict) and x.get("image")]
            items += got
            total = int(d.get("total_pages_count") or 0)
            nxt = int(d.get("next_offset") or (offset + len(got)))
            if not got or len(items) >= total or nxt <= offset:
                break
            offset = nxt
        if not items:
            raise SourceError("mangashelter: у главы нет страниц (API вернул пусто)")
        items.sort(key=lambda x: int(x.get("page_number") or 0))
        if total and len(items) < total:
            meta.warnings.append(f"API отдал {len(items)} из {total} страниц")
        out = []
        for i, it in enumerate(items, 1):
            u = it["image"]
            if u.startswith("/"):
                u = BASE + u
            ext = u.split("?", 1)[0].rsplit(".", 1)[-1].lower()
            out.append(PageRef(i, u, {"Referer": BASE + "/", "Accept": "image/avif,image/webp,image/*,*/*;q=0.8"},
                               ext=ext if ext in ("webp", "jpg", "jpeg", "png", "gif", "avif") else None))
        return out

    def cover_info(self, source):
        slug = (source.get("extra") or {}).get("slug")
        if not slug:
            try:
                slug, _r = _slug_of(source.get("url", ""))
            except SourceError:
                return {"language": "uk"}
        info = _info(slug)
        cur = _active(info)
        res = {"language": "uk", "series": info["title"], "authors": info["author"] or "", "team": info["team"]}
        if info["chapters"] and cur:
            res["chapter"] = cur["chapter"]
        return res
