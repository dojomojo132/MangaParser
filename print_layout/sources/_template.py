"""ШАБЛОН адаптера. Скопируйте в sources/<site>.py (имя без «_» в начале) — он зарегистрируется сам.

Проверка:
  python -m print_layout.run <ссылка> --probe --json     # метаданные и первые URL, без скачивания
  python -m print_layout.run <ссылка> --no-build         # только скачать в downloads/<folder>/
  python -m print_layout.run <ссылка>                    # скачать и собрать A4
"""
from __future__ import annotations

import re
from urllib.parse import urljoin, urlparse

from .base import Adapter, ChapterMeta, NotManga, PageRef, SourceError, http_text, slugify


class ExampleSite(Adapter):
    name = "example"                 # короткое имя для логов/JSON
    domains = ()                     # ("example.com",) — ПУСТОЙ кортеж = адаптер не регистрируется

    def parse_url(self, url):
        """Разбор ссылки для панели: при вставке ссылки на главу панель ставит title_url в поле ссылки и
        заполняет «Том»/«Глава». Ваншот/галерея: title_url=None, kind="oneshot" — поля не трогаются.
        Без скачивания; допустим один лёгкий запрос к API (как у honey-manga)."""
        m = re.match(r"^/manga/(?P<slug>[^/]+)(?:/(?P<ch>\d+))?", urlparse(url).path)
        if not m:
            return {"title_url": None, "volume": None, "chapter": None, "kind": "unknown"}
        return {"title_url": f"https://example.com/manga/{m['slug']}", "volume": None, "chapter": m["ch"],
                "kind": "chapter" if m["ch"] else "title"}

    def title_info(self, url):
        """Карточка тайтла для «+ проект»: название, ссылка на тайтл, обложка, автор, число глав/томов.
        Сеть разрешена (страница тайтла / API), страницы глав не качаются. Обложку панель скачивает сама
        (с poster_headers) в print_out/projects/<id>/poster.jpg. adult=True — обложка может быть откровенной."""
        p = self.parse_url(url)
        page = http_text(p["title_url"] or url)
        t = re.search(r'<meta property="og:title" content="([^"]+)"', page)
        img = re.search(r'<meta property="og:image" content="([^"]+)"', page)
        return {"title": t.group(1) if t else "", "title_url": p["title_url"] or url,
                "poster_url": img.group(1) if img else None, "poster_headers": {"Referer": "https://example.com/"},
                "author": None, "chapters": None, "volumes": None, "kind": p["kind"], "adult": False, "extra": {}}

    def resolve(self, url, chapter=None, volume=None):
        """Ссылка -> список глав (обычно одна). chapter/volume — поля «Глава»/«Том» (--chapter/--volume):
        для ссылки на тайтл обязательны, для ссылки на главу перекрывают то, что в ссылке."""
        m = re.match(r"^/manga/(?P<slug>[^/]+)/(?P<ch>\d+)", urlparse(url).path)
        if not m:
            raise SourceError("example: нужна ссылка вида https://example.com/manga/<slug>/<глава>")
        return [ChapterMeta(site=self.name, url=url,
                            folder=f"{slugify(m['slug'])}-{m['ch']}",   # папка downloads/<slug>-<часть>
                            title="", reading="ltr", pause_s=0.5)]

    def list_pages(self, meta):
        """-> PageRef по порядку (index с 1). headers — Referer/Cookie, если сайт их требует."""
        html = http_text(meta.url)
        srcs = re.findall(r'<img[^>]+data-src="([^"]+)"', html)
        if not srcs:
            raise SourceError("example: не нашёл страниц")
        return [PageRef(i, urljoin(meta.url, s), {"Referer": meta.url}) for i, s in enumerate(srcs, 1)]

    # необязательно: новая ссылка после 403/404 (подписи/токены протухли)
    # def refresh(self, meta, page, status):
    #     return None
