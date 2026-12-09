# -*- coding: utf-8 -*-
"""Кеш списка библиотеки: сборка без обхода страниц, сброс, запасной путь."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from print_layout import library, library_index, server
from print_layout import layout as L


def _jpeg(path: Path, size=(80, 120), color=(20, 40, 90)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, "JPEG", quality=85)


class LibraryIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mp-lidx-"))
        self.inp = self.tmp / "downloads"
        self.out = self.tmp / "print_out" / "a4"
        self.cache = self.tmp / "cache"
        self.inp.mkdir(parents=True)
        self.out.mkdir(parents=True)
        self._cfg = dict(server.CFG)
        self._env = os.environ.get("MANGAPARSER_CACHE")
        os.environ["MANGAPARSER_CACHE"] = str(self.cache)
        server.CFG["input"] = self.inp
        server.CFG["out"] = self.out
        server.CFG["force_dry"] = True
        self._chapter("alpha-1", "Alpha", "1")
        library.sync(self.inp, self.out)
        L.clear_page_cache()

    def tearDown(self):
        server.CFG.clear()
        server.CFG.update(self._cfg)
        if self._env is None:
            os.environ.pop("MANGAPARSER_CACHE", None)
        else:
            os.environ["MANGAPARSER_CACHE"] = self._env
        L.clear_page_cache()

    def _chapter(self, name, series, number):
        d = self.inp / name
        d.mkdir()
        _jpeg(d / "001.jpg")
        _jpeg(d / "002.jpg", color=(30, 30, 30))
        (d / ".source.json").write_text(json.dumps({
            "site": "demo", "series": series, "title": series, "chapter": number,
            "volume": "1", "kind": "chapter", "url": "", "reading": "ltr",
            "downloaded_at": "2024-01-01 00:00:00",
        }), encoding="utf-8")
        return d

    def test_build_does_not_scan_pages_and_second_read_is_cached(self):
        calls = {"n": 0}
        real = L.list_pages

        def wrap(*a, **k):
            calls["n"] += 1
            return real(*a, **k)

        with mock.patch.object(L, "list_pages", wrap):
            first = library_index.serve(schedule=False)
            second = library_index.serve(schedule=False)
        self.assertEqual(calls["n"], 0)
        self.assertTrue(first.get("library_cache"))
        self.assertEqual(first["tree"][0]["title"], "Alpha")
        self.assertEqual(first["tree"][0]["count"], 1)
        self.assertEqual(json.dumps(first, sort_keys=True), json.dumps(second, sort_keys=True))
        self.assertTrue((self.cache / "library_index.json").is_file())

    def test_dirty_keeps_stale_payload_until_refresh(self):
        first = library_index.serve(schedule=False)
        pid = first["tree"][0]["id"]
        library.rename(self.out, "project", pid, "Новое имя", None)
        library_index.mark_dirty(self.cache)
        stale = library_index.serve(schedule=False)
        self.assertEqual(stale["tree"][0]["title"], "Alpha")
        self.assertTrue(library_index.refresh_if_needed())
        fresh = library_index.serve(schedule=False)
        self.assertEqual(fresh["tree"][0]["title"], "Новое имя")

    def test_corrupt_index_is_rebuilt(self):
        library_index.serve(schedule=False)
        (self.cache / "library_index.json").write_text("{", encoding="utf-8")
        again = library_index.serve(schedule=False)
        self.assertEqual(again["tree"][0]["title"], "Alpha")
        self.assertTrue(again.get("library_cache"))

    def test_fallback_when_build_fails(self):
        self.cache.mkdir(parents=True, exist_ok=True)
        (self.cache / "library_index.json").write_text("[]", encoding="utf-8")
        with mock.patch.object(library_index, "build_light", side_effect=RuntimeError("кеш")):
            payload = library_index.serve(schedule=False)
        self.assertIn("tree", payload)
        self.assertFalse(payload.get("library_cache"))
        self.assertEqual(library_index._pages_of(payload), 2)

    def test_poster_thumb_is_small_and_reused(self):
        lib = library.load(self.out)
        pid = next(iter(lib["projects"]))
        src = library.poster_path(self.out, pid)
        _jpeg(src, (800, 1000), (200, 20, 20))
        opened = {"n": 0}
        real_open = Image.open

        def wrap_open(*a, **k):
            opened["n"] += 1
            return real_open(*a, **k)

        with mock.patch.object(Image, "open", wrap_open):
            first = library_index.poster_file(pid, self.out, self.cache)
            second = library_index.poster_file(pid, self.out, self.cache)
        self.assertIsNotNone(first)
        self.assertEqual(first, second)
        self.assertEqual(opened["n"], 1)
        with Image.open(first) as im:
            self.assertLessEqual(max(im.size), 300)
            self.assertGreater(max(im.size), 0)

    def test_cover_change_rebuilds_thumb_url(self):
        library_index.serve(schedule=False)
        lib = library.load(self.out)
        pid = next(iter(lib["projects"]))
        _jpeg(library.poster_path(self.out, pid), (400, 500), (9, 9, 9))
        self.assertTrue(library_index.refresh_if_needed())
        fresh = library_index.serve(schedule=False)
        self.assertIn("/lcache/poster/", fresh["tree"][0]["thumb"])
        self.assertFalse(library_index.refresh_if_needed())

    def test_open_title_reads_pages(self):
        detail = library_index.title_detail(next(iter(library.load(self.out)["projects"])))
        chapters = detail["project"]["chapters"] + [c for v in detail["project"]["volumes"] for c in v["chapters"]]
        self.assertEqual(sum(c.get("pages") or 0 for c in chapters), 2)


# helper used by the fallback assertion
def _pages_of(payload):
    n = 0
    for p in payload["tree"]:
        for v in p["volumes"]:
            n += sum(c.get("pages") or 0 for c in v["chapters"])
        n += sum(c.get("pages") or 0 for c in p["chapters"])
    return n


library_index._pages_of = _pages_of


if __name__ == "__main__":
    unittest.main()
