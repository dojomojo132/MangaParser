"""hentaiukr.com: /(manga|korean|ecchi)/<id>_slug/ -> reader.html -> 'src': '...'. Регистрации нет."""
from __future__ import annotations

import html
import re
from urllib.parse import urljoin, urlparse

from .base import Adapter, ChapterMeta, NotManga, PageRef, SourceError, http_text, reading_for, slugify

SECTIONS = ("manga", "korean", "ecchi")
NOT_MANGA = ("eroge", "video", "hanime")
# направление по разделу (тип тайтла на сайте): /manga/ «Манґа» -> rtl, /korean/ «Веб» (вебтуны) -> vertical,
# /maliopys/ «Мальопис» (комиксы) -> ltr; /ecchi/ — японское -> rtl
SECTION_TYPE = {"manga": "Манґа", "korean": "вебтун", "ecchi": "Манґа", "maliopys": "Мальопис"}


class HentaiUkr(Adapter):
    name = "hentaiukr"
    domains = ("hentaiukr.com",)

    def parse_url(self, url):
        # ваншот/галерея: тома и главы нет — поля панели не заполняются
        return {"title_url": None, "volume": None, "chapter": None, "kind": "oneshot"}

    def resolve(self, url, chapter=None, volume=None):
        path = urlparse(url).path
        m = re.match(r"^/([a-z]+)/(\d+)_([^/]+)/?", path)
        if not m:
            raise SourceError("hentaiukr: нужна ссылка вида https://hentaiukr.com/manga/<id>_<назва>/")
        section, tid, slug = m.groups()
        if section in NOT_MANGA:
            raise NotManga(f"hentaiukr: раздел /{section}/ — это не манга (игра/видео), печатать нечего.")
        if section not in SECTIONS:
            raise SourceError(f"hentaiukr: неизвестный раздел /{section}/")
        base = f"https://hentaiukr.com/{section}/{tid}_{slug}/"
        title = ""
        try:
            page = http_text(base)
            t = re.search(r'id="name-ukr"[^>]*>([^<]+)<', page) or \
                re.search(r'<meta property="og:title" content="([^"]+)"', page)
            title = html.unescape(t.group(1).strip()) if t else ""
        except Exception:
            pass
        meta = ChapterMeta(site=self.name, url=url, folder=f"{slugify(slug.replace('_', '-'), 50)}-{tid}",
                           title=title, reading=reading_for(SECTION_TYPE.get(section)), pause_s=0.4,
                           extra={"base": base, "section": section},
                           series=title, volume=None, number=(re.search(r"_(\d+)$", slug) or [None, None])[1],
                           kind="chapter" if re.search(r"_(\d+)$", slug) else "oneshot", source_id=f"hentaiukr:{tid}")
        if section == "korean":
            meta.warnings.append("раздел /korean/ — вебтун (узкие полосы)")
        return [meta]

    def title_info(self, url):
        m = re.match(r"^/([a-z]+)/(\d+)_([^/]+)/?", urlparse(url).path)
        if not m:
            raise SourceError("hentaiukr: нужна ссылка вида https://hentaiukr.com/manga/<id>_<назва>/")
        base = f"https://hentaiukr.com/{m.group(1)}/{m.group(2)}_{m.group(3)}/"
        page = http_text(base, timeout=20)

        def field(id_):
            f = re.search(rf'id="{id_}"[^>]*>(.*?)</div>', page, re.S)
            if not f:
                return ""
            t = re.sub(r"<b>.*?</b>", "", f.group(1), flags=re.S)
            return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", t))).strip(" :")
        og = re.search(r'<meta property="og:image" content="([^"]+)"', page)
        pages = None
        try:
            pages = len(re.findall(r"""['"]src['"]\s*:\s*['"]([^'"]+)['"]""", http_text(urljoin(base, "reader.html"))))
        except Exception:  # noqa: BLE001
            pass
        return {"title": field("name-ukr") or html.unescape((re.search(r'<meta property="og:title" content="([^"]+)"', page) or [None, ""])[1]),
                "title_url": base, "poster_url": urljoin(base, og.group(1)) if og else None,
                "poster_headers": {"Referer": base}, "author": field("author") or None, "chapters": 1, "volumes": None,
                "kind": "oneshot", "adult": True,
                "extra": {"team": field("team"), "year": field("year"), "pages": pages, "section": m.group(1)}}

    def list_pages(self, meta):
        reader = urljoin(meta.extra["base"], "reader.html")
        page = http_text(reader)
        srcs = re.findall(r"""['"]src['"]\s*:\s*['"]([^'"]+)['"]""", page)
        if not srcs:
            raise SourceError("hentaiukr: в reader.html не нашёл список страниц (сайт поменял ридер?)")
        return [PageRef(i, urljoin(meta.extra["base"], s)) for i, s in enumerate(srcs, 1)]

    def cover_info(self, source):
        url = source.get("url", "")
        m = re.match(r"^/([a-z]+)/(\d+)_([^/]+)/?", urlparse(url).path)
        info = {"language": "uk"}
        if not m:
            return info
        page = http_text(f"https://hentaiukr.com/{m.group(1)}/{m.group(2)}_{m.group(3)}/", timeout=15)

        def field(id_):
            f = re.search(rf'id="{id_}"[^>]*>(.*?)</div>', page, re.S)
            if not f:
                return ""
            t = re.sub(r"<b>.*?</b>", "", f.group(1), flags=re.S)
            return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", t))).strip(" :")
        series = field("name-ukr")
        part = re.search(r"_(\d+)$", m.group(3))
        info.update(series=series or source.get("title", ""), authors=field("author"), team=field("team"))
        if part:
            info["chapter"] = part.group(1)
        return info
