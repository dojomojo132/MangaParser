"""Кеш списка страниц, ответа библиотеки и миниатюр.

Кеш обязан совпадать с прямым чтением и сбрасываться, когда в папку главы
добавили страницу или появилась новая глава. Повторный ответ /api/chapters
на тех же файлах совпадает; rev не делает полную сверку.

    python -m unittest print_layout.tests.library_cache_test
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

from print_layout import fscache, library, server  # noqa: E402
from print_layout import layout as L  # noqa: E402


def _jpeg(path: Path, color=(20, 40, 60)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (24, 32), color).save(path, "JPEG", quality=85)


def _bump(path: Path) -> None:
    """Сдвинуть mtime вперёд: на грубой шкале времени запись может не отличиться от кеша."""
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))


class PageCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mp-pages-"))
        self.root = self.tmp / "downloads"
        self.root.mkdir()
        self.ch = self.root / "ch-a"
        self.ch.mkdir()
        (self.ch / "001.jpg").write_bytes(b"a")
        (self.ch / "010.jpg").write_bytes(b"b")
        (self.ch / "002.jpg").write_bytes(b"c")
        (self.ch / "note.txt").write_bytes(b"no")
        (self.ch / "sub").mkdir()
        L.clear_page_cache()

    def tearDown(self):
        L.clear_page_cache()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_order_ignores_non_images(self):
        self.assertEqual([p.name for p in L.list_pages(self.ch)], ["001.jpg", "002.jpg", "010.jpg"])

    def test_second_listing_does_not_stat_each_file(self):
        self.assertEqual(len(L.list_pages(self.ch)), 3)
        stats = {"n": 0}
        scans = {"n": 0}
        real_file = Path.is_file
        real_scan = L.os.scandir

        def wrap_file(this, *a, **k):
            stats["n"] += 1
            return real_file(this, *a, **k)

        def wrap_scan(*a, **k):
            scans["n"] += 1
            return real_scan(*a, **k)

        with mock.patch.object(Path, "is_file", wrap_file), mock.patch.object(L.os, "scandir", wrap_scan):
            again = [p.name for p in L.list_pages(self.ch)]
        self.assertEqual(again, ["001.jpg", "002.jpg", "010.jpg"])
        self.assertEqual(stats["n"], 0)
        self.assertEqual(scans["n"], 0)

    def test_new_page_invalidates_cache(self):
        self.assertEqual([p.name for p in L.list_pages(self.ch)], ["001.jpg", "002.jpg", "010.jpg"])
        (self.ch / "003.png").write_bytes(b"d")
        _bump(self.ch)
        self.assertEqual([p.name for p in L.list_pages(self.ch)], ["001.jpg", "002.jpg", "003.png", "010.jpg"])

    def test_excluded_still_filtered(self):
        L.set_excluded(self.ch, ["002.jpg"])
        _bump(self.ch)
        self.assertEqual([p.name for p in L.list_pages(self.ch)], ["001.jpg", "010.jpg"])
        self.assertEqual([p.name for p in L.list_pages(self.ch, include_excluded=True)],
                         ["001.jpg", "002.jpg", "010.jpg"])

    def test_new_chapter_appears(self):
        self.assertEqual([p.name for p in L.list_chapters(self.root)], ["ch-a"])
        (self.root / "empty").mkdir()
        b = self.root / "ch-b"
        b.mkdir()
        (b / "1.png").write_bytes(b"z")
        _bump(self.root)
        self.assertEqual([p.name for p in L.list_chapters(self.root)], ["ch-a", "ch-b"])


class JsonCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mp-json-"))
        fscache.clear()

    def tearDown(self):
        fscache.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_reread_sees_new_mtime(self):
        p = self.tmp / "manifest.json"
        p.write_text('{"sheets": 1}', encoding="utf-8")
        self.assertEqual(fscache.read_json(p), {"sheets": 1})
        p.write_text('{"sheets": 4}', encoding="utf-8")
        _bump(p)
        self.assertEqual(fscache.read_json(p), {"sheets": 4})

    def test_missing_is_none(self):
        self.assertIsNone(fscache.read_json(self.tmp / "nope.json"))


class LibraryPayloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mp-lib-"))
        self.inp = self.tmp / "downloads"
        self.out = self.tmp / "print_out" / "a4"
        self.inp.mkdir(parents=True)
        self.out.mkdir(parents=True)
        self._cfg = dict(server.CFG)
        server.CFG["input"] = self.inp
        server.CFG["out"] = self.out
        server.CFG["force_dry"] = True
        L.clear_page_cache()
        fscache.clear()
        self.a = self._chapter("alpha-1", "Alpha", "1")
        self.b = self._chapter("alpha-2", "Alpha", "2")

    def tearDown(self):
        server.CFG.clear()
        server.CFG.update(self._cfg)
        server._BG_SYNC.update(running=False, seen=None)
        L.clear_page_cache()
        fscache.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _chapter(self, name, series, number) -> Path:
        d = self.inp / name
        d.mkdir()
        for i, color in enumerate(((10, 10, 10), (20, 20, 20), (30, 30, 30)), 1):
            _jpeg(d / f"{i:03d}.jpg", color)
        (d / ".source.json").write_text(json.dumps({
            "site": "demo", "series": series, "title": series, "chapter": number,
            "volume": "1", "kind": "chapter", "url": "", "reading": "ltr",
            "downloaded_at": "2024-01-01 00:00:00",
        }), encoding="utf-8")
        (d / ".print_session.json").write_text(
            json.dumps({"active": None, "history": [{"status": "complete", "sides_total": 2, "summary": {"sent": 2}}]}),
            encoding="utf-8")
        od = self.out / name
        od.mkdir()
        (od / "manifest.json").write_text(json.dumps({
            "sheets": 2, "built_at": "2024-01-02 00:00:00", "problems": [], "warnings": [],
            "options": {"rtl": False, "reading": "ltr"}, "pdf": "c.pdf", "sheet_list": [],
            "imposition": "normal",
        }), encoding="utf-8")
        (od / "prints.json").write_text(json.dumps([{"at": "2024-01-03", "sheets": [1]}]), encoding="utf-8")
        return d

    def _pages(self, payload, name):
        for p in payload["tree"]:
            for v in p["volumes"]:
                for c in v["chapters"]:
                    if c["name"] == name:
                        return c["pages"]
            for c in p["chapters"]:
                if c["name"] == name:
                    return c["pages"]
        return None

    def test_two_payloads_match_and_flat_chapters_removed(self):
        # главы ещё не в library.json — сначала сверка, потом склейка
        server.chapters_payload()
        library.make_bundle(self.out, [self.a.name, self.b.name], title="Склейка")
        first = server.chapters_payload()
        second = server.chapters_payload()
        self.assertEqual(json.dumps(first, sort_keys=True, ensure_ascii=False),
                         json.dumps(second, sort_keys=True, ensure_ascii=False))
        self.assertNotIn("chapters", first)
        self.assertEqual(self._pages(first, self.a.name), 3)
        bundles = [b for p in first["tree"] for b in p["bundles"]]
        self.assertEqual(len(bundles), 1)
        self.assertEqual(bundles[0]["pages"], 6)
        self.assertIn("?v=", bundles[0]["thumb"])

    def test_new_page_and_chapter_show_up(self):
        server.chapters_payload()
        before = server.chapters_payload()
        (self.a / "004.jpg").write_bytes(b"z")
        _bump(self.a)
        mid = server.chapters_payload()
        self.assertEqual(self._pages(mid, self.a.name), self._pages(before, self.a.name) + 1)
        self._chapter("beta-1", "Beta", "1")
        _bump(self.inp)
        after = server.chapters_payload()
        names = [c["name"] for p in after["tree"] for v in p["volumes"] for c in v["chapters"]]
        names += [c["name"] for p in after["tree"] for c in p["chapters"]]
        self.assertIn("beta-1", names)
        self.assertEqual(len(after["tree"]), 2)

    def test_rev_stable_then_changes_without_sync(self):
        server.chapters_payload()
        with mock.patch.object(library, "sync", side_effect=AssertionError("sync")):
            a = library.cheap_rev(self.inp, self.out)
            b = library.cheap_rev(self.inp, self.out)
        self.assertEqual(a, b)
        (self.a / "009.jpg").write_bytes(b"q")
        _bump(self.a)
        c = library.cheap_rev(self.inp, self.out)
        self.assertNotEqual(a, c)

    def test_background_sync_once_per_rev(self):
        calls = []

        def fake_sync(*a, **k):
            calls.append(1)
            return {"chapters": {}}

        server._BG_SYNC.update(running=False, seen=None, thread=None)
        with mock.patch.object(library, "sync", fake_sync):
            server.schedule_library_sync("rev-a")
            th = server._BG_SYNC.get("thread")
            self.assertIsNotNone(th)
            th.join(2)
            seen = server._BG_SYNC.get("seen")
            server.schedule_library_sync(seen)
        self.assertEqual(calls, [1])


class ThumbTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mp-thumb-"))
        self.inp = self.tmp / "downloads"
        self.out = self.tmp / "print_out" / "a4"
        self.ch = self.inp / "ch"
        self.ch.mkdir(parents=True)
        self.out.mkdir(parents=True)
        _jpeg(self.ch / "001.jpg", (200, 10, 10))
        _jpeg(self.ch / "002.jpg", (10, 10, 10))
        self._cfg = dict(server.CFG)
        server.CFG["input"] = self.inp
        server.CFG["out"] = self.out
        L.clear_page_cache()
        self._up = L.upscale.UP_ROOT
        L.upscale.UP_ROOT = None

    def tearDown(self):
        server.CFG.clear()
        server.CFG.update(self._cfg)
        L.upscale.UP_ROOT = self._up
        L.clear_page_cache()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_ready_thumb_skips_page_walk_and_regenerates_when_page_changes(self):
        first = server.thumb_path(self.ch)
        self.assertIsNotNone(first)
        old = first.read_bytes()
        calls = {"n": 0}
        real = server.list_pages

        def wrap(*a, **k):
            calls["n"] += 1
            return real(*a, **k)

        with mock.patch.object(server, "list_pages", wrap):
            again = server.thumb_path(self.ch)
        self.assertEqual(calls["n"], 0)
        self.assertEqual(again.read_bytes(), old)

        _jpeg(self.ch / "001.jpg", (10, 10, 220))
        _bump(self.ch / "001.jpg")
        fresh = server.thumb_path(self.ch)
        self.assertNotEqual(fresh.read_bytes(), old)

    def test_thumb_headers_long_cache_and_etag(self):
        t = server.thumb_path(self.ch)
        h = server.H.__new__(server.H)
        h.headers = {}
        h.wfile = __import__("io").BytesIO()
        sent = []
        h.send_response = lambda code, *a, **k: sent.append(("code", code))
        h.send_header = lambda k, v: sent.append((k, v))
        h.end_headers = lambda: sent.append(("end", None))
        h._send_thumb(t)
        headers = {k: v for k, v in sent if k not in ("code", "end")}
        self.assertIn("max-age=604800", headers["Cache-Control"])
        self.assertIn("ETag", headers)
        self.assertIn("Last-Modified", headers)
        etag = headers["ETag"]
        sent.clear()
        h.headers = {"If-None-Match": etag}
        h.wfile = __import__("io").BytesIO()
        h._send_thumb(t)
        self.assertIn(("code", 304), sent)
        self.assertEqual(h.wfile.getvalue(), b"")


class FrontTests(unittest.TestCase):
    def test_library_reloads_only_on_rev_and_skips_hidden_tab(self):
        html = (ROOT / "print_layout" / "static" / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("loadList().catch(()=>{})},30000)", html)
        poll = html[html.index("async function pollLib"):html.index("async function pollLib") + 500]
        self.assertIn("document.hidden", poll)
        self.assertIn("/api/library/rev", poll)
        self.assertIn("r.rev!==libRev", poll.replace(" ", ""))


if __name__ == "__main__":
    unittest.main()
