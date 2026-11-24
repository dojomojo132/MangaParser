"""HentaiLib: битый AVIF с img2h не сохраняется, глава помечается неполной.

Сеть не вызывается: картинки синтетические, HTTP подменён.
"""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from PIL import Image

from print_layout.sources.base import ChapterMeta, HttpError, PageRef
from print_layout.sources.download import (
    IMAGE_EXT, IncompletePage, download_chapter, fetch_page, page_reject_reason, stored_page_unusable,
)

ACCEPT = "image/webp,image/jpeg,image/*;q=0.8"


def _png(paint) -> bytes:
    im = Image.new("RGB", (90, 60), (180, 180, 180))
    paint(im)
    bio = io.BytesIO()
    im.save(bio, format="PNG")
    return bio.getvalue()


def _good() -> bytes:
    return _png(lambda im: None)


def _black_right() -> bytes:
    def paint(im):
        px = im.load()
        for x in range(60, 90):
            for y in range(60):
                px[x, y] = (0, 0, 0)
    return _png(paint)


def _black_bottom() -> bytes:
    def paint(im):
        px = im.load()
        for x in range(90):
            for y in range(40, 60):
                px[x, y] = (0, 0, 0)
    return _png(paint)


def _all_black() -> bytes:
    return _png(lambda im: im.paste((0, 0, 0), (0, 0, 90, 60)))


def _page(index, url, fallback=()):
    return PageRef(index, url, {"Accept": ACCEPT}, fallback_urls=list(fallback), ext="jpg")


class DetectorTests(unittest.TestCase):
    def test_right_third_and_bottom_strip_are_broken(self):
        page = _page(1, "https://img2h.hentaicdn.org/a.jpg")
        self.assertEqual(page_reject_reason(_black_right(), "image/png", page, page.url), "правая треть чёрная")
        self.assertEqual(page_reject_reason(_black_bottom(), "image/png", page, page.url), "нижняя полоса чёрная")

    def test_dark_page_and_normal_page_stay(self):
        page = _page(1, "https://img3h.hentaicdn.org/a.jpg")
        self.assertIsNone(page_reject_reason(_all_black(), "image/png", page, page.url))
        self.assertIsNone(page_reject_reason(_good(), "image/jpeg", page, page.url))

    def test_decode_failure_and_unexpected_avif(self):
        page = _page(2, "https://img2h.hentaicdn.org/b.jpg")
        self.assertIn("не декодируется", page_reject_reason(b"this is not an image", "image/jpeg", page, page.url))
        self.assertEqual(page_reject_reason(_good(), "image/avif", page, page.url), "пришёл AVIF")
        avif = _page(2, "https://cdn.example/b.avif", )
        avif.ext = "avif"
        self.assertIsNone(page_reject_reason(_good(), "image/png", avif, "https://cdn.example/b.avif"))

    def test_real_avif_bytes_are_rejected_for_jpg_page(self):
        page = _page(3, "https://img2h.hentaicdn.org/c.jpg")
        bio = io.BytesIO()
        try:
            Image.new("RGB", (32, 24), (200, 180, 160)).save(bio, format="AVIF")
        except Exception as e:  # noqa: BLE001 — без кодера AVIF проверяем хотя бы заголовок
            self.skipTest(f"AVIF encoder недоступен: {e}")
        data = bio.getvalue()
        self.assertIn(b"ftyp", data[:32])
        self.assertEqual(page_reject_reason(data, "image/jpeg", page, page.url), "пришёл AVIF")


class FetchFallbackTests(unittest.TestCase):
    def test_broken_or_avif_falls_through_to_next_server(self):
        from print_layout.sources import download as dl
        good = _good()
        seen = []

        def fake(url, headers=None, timeout=90, limit=None):
            seen.append(url)
            if "img2h" in url:
                return _black_right(), "image/jpeg"
            return good, "image/jpeg"

        real = dl.http_get
        dl.http_get = fake
        try:
            page = _page(4, "https://img2h.hentaicdn.org/p.jpg", ["https://img3h.hentaicdn.org/p.jpg"])
            data, ext = fetch_page(object(), ChapterMeta("hentailib", "https://hentailib.me/x", "ch"), page,
                                    log=lambda *_: None)
        finally:
            dl.http_get = real
        self.assertEqual(data, good)
        self.assertEqual(ext, "jpg")
        self.assertEqual(seen, ["https://img2h.hentaicdn.org/p.jpg", "https://img3h.hentaicdn.org/p.jpg"])

    def test_avif_response_then_jpeg(self):
        from print_layout.sources import download as dl
        good = _good()

        def fake(url, headers=None, timeout=90, limit=None):
            if url.endswith("/a.jpg") and "img2h" in url:
                return b"\x00\x00\x00\x18ftypavif", "image/avif"
            return good, "image/jpeg"

        real = dl.http_get
        dl.http_get = fake
        try:
            page = _page(1, "https://img2h.hentaicdn.org/a.jpg", ["https://img3h.hentaicdn.org/a.jpg"])
            data, _ext = fetch_page(object(), ChapterMeta("hentailib", "https://hentailib.me/x", "ch"), page,
                                     log=lambda *_: None)
        finally:
            dl.http_get = real
        self.assertEqual(data, good)

    def test_every_server_broken_raises_without_retries(self):
        from print_layout.sources import download as dl
        calls = {"n": 0}

        def fake(url, headers=None, timeout=90, limit=None):
            calls["n"] += 1
            return _black_bottom(), "image/png"

        real = dl.http_get
        dl.http_get = fake
        try:
            page = _page(8, "https://img2h.hentaicdn.org/z.jpg", ["https://img3h.hentaicdn.org/z.jpg"])
            with self.assertRaises(IncompletePage) as ctx:
                fetch_page(object(), ChapterMeta("hentailib", "https://hentailib.me/x", "ch"), page,
                           retries=4, log=lambda *_: None)
        finally:
            dl.http_get = real
        self.assertIn("не целая ни с одного сервера", str(ctx.exception))
        self.assertIn("Файл не сохранён", str(ctx.exception))
        self.assertEqual(calls["n"], 2)  # оба адреса один раз, без 4 повторов


class _Adapter:
    name = "hentailib"

    def __init__(self, pages):
        self._pages = pages

    def list_pages(self, meta):
        return self._pages

    def refresh(self, meta, page, status):
        return None


class DownloadSkipTests(unittest.TestCase):
    def _run(self, pages, fake, slots=1):
        from print_layout import pace
        from print_layout.sources import download as dl
        lines = []
        real_get, real_slots = dl.http_get, pace.page_slots
        dl.http_get = fake
        pace.page_slots = lambda site: slots
        try:
            with tempfile.TemporaryDirectory() as tmp:
                meta = ChapterMeta("hentailib", "https://hentailib.me/ru/1--x/read/v1/c3", "demo-1-3", title="гл. 3")
                res = download_chapter(_Adapter(pages), meta, Path(tmp), log=lines.append)
                folder = Path(res["folder"])
                files = sorted(p.name for p in folder.iterdir())
                miss = json.loads((folder / ".missing_pages.json").read_text(encoding="utf-8")) if (folder / ".missing_pages.json").is_file() else None
                src = json.loads((folder / ".source.json").read_text(encoding="utf-8"))
                return res, files, miss, lines, meta, src
        finally:
            dl.http_get = real_get
            pace.page_slots = real_slots

    def test_skipped_page_is_recorded_and_not_saved(self):
        good = _good()
        pages = [
            _page(1, "https://img2h.hentaicdn.org/1.jpg", ["https://img3h.hentaicdn.org/1.jpg"]),
            _page(2, "https://img2h.hentaicdn.org/2.jpg", ["https://img3h.hentaicdn.org/2.jpg"]),
        ]

        def fake(url, headers=None, timeout=90, limit=None):
            if "/1.jpg" in url:
                return _black_right(), "image/jpeg"
            return good, "image/jpeg"

        res, files, miss, lines, meta, src = self._run(pages, fake)
        self.assertEqual(res["missing"], [1])
        self.assertTrue(res["incomplete"])
        self.assertIn("002.jpg", files)
        self.assertNotIn("001.jpg", files)
        self.assertNotIn("001.png", files)
        self.assertEqual(miss["missing"], [1])
        self.assertTrue(miss["incomplete"])
        self.assertEqual(miss["total"], 2)
        text = "\n".join(lines)
        self.assertIn("глава скачана не полностью", text)
        self.assertIn("пропущены страницы 1", text)
        self.assertTrue(any("не полностью" in w for w in meta.warnings))
        self.assertEqual(src["missing_pages"], [1])

    def test_parallel_path_records_the_same_list(self):
        pages = [_page(i, f"https://img2h.hentaicdn.org/{i}.jpg", [f"https://img3h.hentaicdn.org/{i}.jpg"]) for i in (1, 2, 3)]

        def fake(url, headers=None, timeout=90, limit=None):
            if "/2.jpg" in url:
                return b"\x00\x00ftypavif", "image/avif"
            return _good(), "image/png"

        res, files, miss, lines, _meta, _src = self._run(pages, fake, slots=3)
        self.assertEqual(res["downloaded"], 2)
        self.assertEqual(res["missing"], [2])
        self.assertEqual(miss["missing"], [2])
        self.assertTrue(any(n.startswith("001.") for n in files))
        self.assertFalse(any(n.startswith("002.") for n in files))
        self.assertIn("пропущены страницы 2", "\n".join(lines))

    def test_broken_file_on_disk_is_replaced_or_removed(self):
        from print_layout.sources import download as dl
        good = _good()
        page = _page(1, "https://img3h.hentaicdn.org/1.jpg")

        def fake(url, headers=None, timeout=90, limit=None):
            return good, "image/png"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "demo-1-3"
            folder.mkdir()
            bad = folder / "001.jpg"
            bad.write_bytes(_black_right())
            self.assertTrue(stored_page_unusable(bad, page))
            real = dl.http_get
            dl.http_get = fake
            try:
                res = download_chapter(_Adapter([page]), ChapterMeta("hentailib", "https://hentailib.me/x", "demo-1-3"),
                                        root, log=lambda *_: None)
            finally:
                dl.http_get = real
            self.assertEqual(res["missing"], [])
            self.assertFalse((folder / ".missing_pages.json").is_file())
            saved = next(folder.glob("001.*"))
            self.assertIn(saved.suffix.lower().lstrip("."), IMAGE_EXT)
            self.assertFalse(stored_page_unusable(saved, page))


class ServerOrderTests(unittest.TestCase):
    def test_hentailib_prefers_img3h_and_drops_avif_from_accept(self):
        from print_layout.sources import mangalib as ml
        from print_layout.sources.hentailib import HentaiLib
        lib = HentaiLib()
        probes = []

        def fake_get(url, headers=None, timeout=60, limit=80 * 1024 * 1024):
            probes.append((url, dict(headers or {})))
            if "img2h" in url:
                return b"\x00\x00\x00\x18ftypavifxxxx", "image/avif"
            return b"\xff\xd8\xff", "image/jpeg"

        real_get, real_servers = ml.http_get, ml._servers
        ml.http_get = fake_get
        ml._servers = lambda cfg: ["https://img2h.hentaicdn.org", "https://img3h.hentaicdn.org"]
        try:
            lib._chapter = lambda meta: {"pages": [
                {"url": "manga/demo/001.jpg", "slug": 1, "width": 800, "height": 1200},
            ]}
            meta = ChapterMeta("hentailib", "https://hentailib.me/ru/1--demo/read/v1/c3", "demo-1-3")
            pages = lib.list_pages(meta)
        finally:
            ml.http_get, ml._servers = real_get, real_servers
        self.assertTrue(pages[0].url.startswith("https://img3h.hentaicdn.org/"))
        self.assertTrue(pages[0].fallback_urls[0].startswith("https://img2h.hentaicdn.org/"))
        self.assertEqual(pages[0].headers["Accept"], ACCEPT)
        self.assertNotIn("avif", pages[0].headers["Accept"])
        self.assertTrue(probes)
        self.assertEqual(probes[0][1].get("Accept"), ACCEPT)
        self.assertFalse(any("ужатые" in w for w in meta.warnings))

    def test_img3h_stays_first_even_when_img2h_looks_like_jpeg(self):
        from print_layout.sources import mangalib as ml
        from print_layout.sources.hentailib import HentaiLib
        lib = HentaiLib()

        def fake_get(url, headers=None, timeout=60, limit=80 * 1024 * 1024):
            return b"\xff\xd8\xff", "image/jpeg"

        real_get, real_servers = ml.http_get, ml._servers
        ml.http_get = fake_get
        ml._servers = lambda cfg: ["https://img2h.hentaicdn.org", "https://img3h.hentaicdn.org"]
        try:
            lib._chapter = lambda meta: {"pages": [{"url": "manga/demo/001.jpg", "slug": 1}]}
            pages = lib.list_pages(ChapterMeta("hentailib", "https://hentailib.me/x", "ch"))
        finally:
            ml.http_get, ml._servers = real_get, real_servers
        self.assertIn("img3h", pages[0].url)
        self.assertIn("img2h", pages[0].fallback_urls[0])

    def test_distinct_compress_server_still_warns(self):
        from print_layout.sources.mangalib import MangaLib
        from print_layout.sources import mangalib as ml
        lib = MangaLib()

        def fake_get(url, headers=None, timeout=60, limit=80 * 1024 * 1024):
            if "img2.imglib" in url or "mixlib" in url:
                raise HttpError(404, url, b"")
            return b"\xff\xd8\xff", "image/jpeg"

        real_get, real_servers = ml.http_get, ml._servers
        ml.http_get = fake_get
        ml._servers = lambda cfg: ["https://img2.imglib.info", "https://img3.cdnlibs.org"]
        try:
            lib._chapter = lambda meta: {"pages": [{"url": "manga/demo/001.jpg", "slug": 1}]}
            meta = ChapterMeta("mangalib", "https://mangalib.me/ru/1--x/read/v1/c1", "ch")
            pages = lib.list_pages(meta)
        finally:
            ml.http_get, ml._servers = real_get, real_servers
        self.assertTrue(pages[0].url.startswith("https://img3.cdnlibs.org/"))
        self.assertTrue(any("ужатые" in w for w in meta.warnings))


class PanelTests(unittest.TestCase):
    def test_chapter_info_marks_incomplete_with_numbers(self):
        from print_layout import server
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chapter = root / "in" / "demo-1-3"
            chapter.mkdir(parents=True)
            Image.new("RGB", (20, 30), (20, 20, 20)).save(chapter / "002.png")
            (chapter / ".missing_pages.json").write_text(json.dumps({
                "incomplete": True, "missing": [1, 5], "total": 6,
                "note": "глава скачана не полностью",
            }), encoding="utf-8")
            old_in, old_out = server.CFG["input"], server.CFG["out"]
            server.CFG["input"] = root / "in"
            server.CFG["out"] = root / "out"
            (root / "out").mkdir()
            try:
                info = server.chapter_info(chapter, full=False)
            finally:
                server.CFG["input"], server.CFG["out"] = old_in, old_out
        self.assertTrue(info["incomplete"])
        self.assertEqual(info["missing_pages"], [1, 5])
        self.assertTrue(any("пропущены страницы 1, 5" in w for w in info["warnings"]))
        self.assertEqual(info["status"], "downloaded")


if __name__ == "__main__":
    unittest.main()
