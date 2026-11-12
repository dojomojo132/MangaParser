"""hitomi.la: galleries/<id>.js + gg.js (домен CDN — константа CDN_DOMAIN), Referer обязателен, webp."""
from __future__ import annotations

import json
import re
import time
from urllib.parse import unquote, urlparse

from .base import (Adapter, ChapterMeta, HttpError, PageRef, SourceError, http_text, reading_by_pages, reading_for,
                   slugify)

CDN_DOMAIN = "gold-usergeneratedcontent.net"   # раньше ltn.hitomi.la; поменяется — правим тут
REFERER = "https://hitomi.la/"
GG_TTL_S = 30 * 60


class Hitomi(Adapter):
    name = "hitomi"
    domains = ("hitomi.la",)

    def __init__(self):
        self._gg = None
        self._gg_at = 0.0

    def _gallery_id(self, url: str) -> str:
        path = unquote(urlparse(url).path)
        m = re.search(r"-(\d+)\.html$", path) or re.search(r"/(?:galleries|reader)/(\d+)\.html$", path) \
            or re.search(r"(\d+)\.html$", path)
        if not m:
            raise SourceError("Не вижу id галереи hitomi в ссылке (нужно …-<id>.html)")
        return m.group(1)

    def parse_url(self, url):
        # ваншот/галерея: тома и главы нет — поля панели не заполняются
        return {"title_url": None, "volume": None, "chapter": None, "kind": "oneshot"}

    def resolve(self, url, chapter=None, volume=None):
        gid = self._gallery_id(url)
        try:
            js = http_text(f"https://ltn.{CDN_DOMAIN}/galleries/{gid}.js", {"Referer": REFERER})
        except HttpError as e:
            raise SourceError(f"hitomi: галерея {gid} не найдена (HTTP {e.status})") from None
        info = json.loads(js.split("=", 1)[1])
        if info.get("blocked"):
            raise SourceError(f"hitomi: галерея {gid} заблокирована")
        # имя папки — по названию галереи и id (не по ссылке), чтобы разные ссылки на одну галерею
        # попадали в одну папку и не качались повторно
        name = slugify(info.get("title") or "", 40) or "hitomi"
        # направление: hitomi его не отдаёт. type doujinshi/manga -> rtl (перевод сохраняет японский порядок),
        # artistcg/gamecg/imageset -> ltr; тег webtoon -> vertical; затем уточняем по размерам страниц (есть в files)
        tags = " ".join(str(t.get("tag") or "") for t in info.get("tags") or [] if isinstance(t, dict))
        reading = reading_for("webtoon" if re.search(r"\bwebtoon\b", tags, re.I) else info.get("type"))
        reading, why = reading_by_pages(reading, [(f.get("width"), f.get("height")) for f in info.get("files") or []])
        meta = ChapterMeta(site=self.name, url=url, folder=f"{name}-{gid}", title=info.get("title") or "",
                           reading=reading, pause_s=1.0,
                           extra={"id": gid, "files": info.get("files", []), "language": info.get("language"),
                                  "type": info.get("type")},
                           series=info.get("title") or "", volume=None, number=None,
                           kind=info.get("type") or "gallery", source_id=f"hitomi:{gid}")
        if why:
            meta.warnings.append(why)
        return [meta]

    def title_info(self, url):
        gid = self._gallery_id(url)
        info = json.loads(http_text(f"https://ltn.{CDN_DOMAIN}/galleries/{gid}.js", {"Referer": REFERER}).split("=", 1)[1])
        files = info.get("files") or []
        poster = None
        if files:  # обложка галереи = первая страница
            try:
                poster = self._url(files[0]["hash"])
            except Exception:  # noqa: BLE001
                poster = None
        return {"title": info.get("title") or "", "title_url": url, "poster_url": poster,
                "poster_headers": {"Referer": f"https://hitomi.la/reader/{gid}.html"},
                "author": ", ".join(a.get("artist", "") for a in info.get("artists") or []) or None,
                "chapters": 1, "volumes": None, "kind": "oneshot", "adult": True,
                "extra": {"type": info.get("type") or "", "language": info.get("language") or "", "pages": len(files),
                          "circle": ", ".join(g.get("group", "") for g in info.get("groups") or [])}}

    def _load_gg(self, force=False):
        if force or not self._gg or time.time() - self._gg_at > GG_TTL_S:
            js = http_text(f"https://ltn.{CDN_DOMAIN}/gg.js", {"Referer": REFERER})
            cases = {int(x) for x in re.findall(r"case (\d+):", js)}
            default = int(re.search(r"var o = (\d+)", js).group(1))
            hit = re.search(r"o = (\d+); break", js)
            b = re.search(r"b: '(\d+)/?'", js).group(1)
            self._gg = (cases, default, int(hit.group(1)) if hit else default, b)
            self._gg_at = time.time()
        return self._gg

    def _url(self, h: str, ext="webp"):
        cases, default, hit, b = self._load_gg()
        inum = int(h[-1] + h[-3:-1], 16)
        sub = 1 + (hit if inum in cases else default)
        return f"https://{ext[0]}{sub}.{CDN_DOMAIN}/{b}/{inum}/{h}.{ext}"

    def list_pages(self, meta):
        self._load_gg(force=True)
        hdr = {"Referer": f"https://hitomi.la/reader/{meta.extra['id']}.html"}
        pages = []
        for i, f in enumerate(meta.extra["files"], 1):
            pages.append(PageRef(i, self._url(f["hash"]), dict(hdr), ext="webp",
                                 width=f.get("width"), height=f.get("height")))
        return pages

    def refresh(self, meta, page, status):
        if status in (403, 404):  # gg.js сменился (раз в час) — перечитать
            self._load_gg(force=True)
            h = meta.extra["files"][page.index - 1]["hash"]
            page.url = self._url(h)
            return page
        return None

    def cover_info(self, source):
        gid = self._gallery_id(source.get("url", ""))
        info = json.loads(http_text(f"https://ltn.{CDN_DOMAIN}/galleries/{gid}.js", {"Referer": REFERER}).split("=", 1)[1])
        lang = {"ukrainian": "uk", "russian": "ru"}.get(info.get("language") or "", "en")
        return {"language": lang, "series": info.get("title") or "",
                "authors": ", ".join(a.get("artist", "") for a in info.get("artists") or []),
                # groups на hitomi — кружок/студия автора (circle), а не переводчики; переводчика hitomi не отдаёт
                "circle": ", ".join(g.get("group", "") for g in info.get("groups") or []),
                "type": info.get("type") or ""}
