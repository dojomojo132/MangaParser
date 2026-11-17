"""Режимы скорости скачивания по сайтам.

python -m unittest print_layout.pace_test
"""
from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

from print_layout.sources.base import ChapterMeta, HttpError, PageRef
from print_layout.sources.download import download_chapter, fetch_page


class Store:
    def __init__(self):
        self.data = {"site_pace": {}, "site_pace_notes": {}}
        self.saves = 0

    def bind(self):
        from print_layout import pace
        pace.bind_settings(lambda: self.data, self._save)

    def _save(self):
        self.saves += 1


class PaceStoreTest(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.store.bind()

    def tearDown(self):
        from print_layout import pace
        pace.bind_settings(None, None)

    def test_unknown_site_is_calm(self):
        from print_layout import pace
        self.assertEqual(pace.mode_for("mangabuff"), "calm")
        self.assertEqual(pace.chapter_slots("mangabuff"), 1)
        self.assertEqual(pace.page_slots("mangabuff"), 1)

    def test_pages_and_chapters_change_slots(self):
        from print_layout import pace
        self.store.data["site_pace"]["hitomi.la"] = "pages"
        self.assertEqual(pace.mode_for("hitomi"), "pages")
        self.assertEqual(pace.page_slots("hitomi"), 3)
        self.assertEqual(pace.chapter_slots("hitomi"), 1)
        self.store.data["site_pace"]["hitomi.la"] = "chapters"
        self.assertEqual(pace.chapter_slots("Hitomi"), 2)
        self.assertEqual(pace.page_slots("hitomi.la"), 1)

    def test_account_site_cannot_speed_up(self):
        from print_layout import pace
        self.store.data["site_pace"]["mangabuff.ru"] = "pages"
        self.assertTrue(pace.account_site("mangabuff"))
        self.assertFalse(pace.account_site("hitomi.la"))
        self.assertEqual(pace.mode_for("mangabuff"), "calm")
        self.assertEqual(pace.page_slots("mangabuff.ru"), 1)
        self.assertEqual(pace.chapter_slots("mangabuff"), 1)

    def test_rate_block_demotes_and_remembers_mode(self):
        from print_layout import pace
        self.store.data["site_pace"]["manga.in.ua"] = "pages"
        pace.note_blocked("manga.in.ua", 429)
        self.assertEqual(pace.mode_for("manga.in.ua"), "calm")
        note = self.store.data["site_pace_notes"]["manga.in.ua"]
        self.assertEqual(note["status"], 429)
        self.assertEqual(note["mode"], "pages")
        self.assertIn("3 страницы", note["message"])
        self.assertGreaterEqual(self.store.saves, 1)
        pace.note_blocked("manga.in.ua", 429)
        self.assertEqual(self.store.data["site_pace_notes"]["manga.in.ua"]["mode"], "pages")

    def test_login_403_is_not_a_block(self):
        from print_layout import pace
        self.assertFalse(pace.is_rate_block(401, b""))
        self.assertFalse(pace.is_rate_block(403, b"login required"))
        self.assertTrue(pace.is_rate_block(429, b""))
        self.assertTrue(pace.is_rate_block(403, b"DDoS-Guard: restricted access"))
        self.store.data["site_pace"]["hitomi.la"] = "chapters"
        pace.observe_http("hitomi", 403, b"forbidden")
        self.assertEqual(pace.mode_for("hitomi"), "chapters")
        pace.observe_http("hitomi", 403, "geoblocked by ddos-guard".encode())
        self.assertEqual(pace.mode_for("hitomi"), "calm")
        self.assertEqual(self.store.data["site_pace_notes"]["hitomi.la"]["mode"], "chapters")

    def test_queue_settings_keep_known_modes_only(self):
        from print_layout import tasks
        from print_layout import pace
        with tempfile.TemporaryDirectory() as td:
            q = tasks.Queue(Path(td) / "queue.json", {}, {})
            pace.bind_queue(q)
            with self.assertRaises(ValueError):
                q.settings({"site_pace": {"hitomi.la": "chapters", "zenko.online": "nope"}})
            self.assertNotIn("hitomi.la", q.data["settings"].get("site_pace") or {})
            saved = q.settings({"site_pace": {
                "hitomi.la": "chapters", "not-a-site.example": "pages", "mangabuff.ru": "pages",
            }})
            self.assertEqual(saved["site_pace"]["hitomi.la"], "chapters")
            self.assertEqual(saved["site_pace"]["mangabuff.ru"], "calm")
            self.assertNotIn("not-a-site.example", saved["site_pace"])
            pace.note_blocked("hitomi", 429)
            self.assertEqual(pace.mode_for("hitomi"), "calm")
            cleared = q.settings({"concurrency": 2, "site_pace": {"hitomi.la": "pages"}})
            self.assertEqual(cleared["concurrency"], 2)
            self.assertEqual(cleared["site_pace"]["hitomi.la"], "pages")
            self.assertNotIn("hitomi.la", cleared.get("site_pace_notes") or {})


class RunLimitedTest(unittest.TestCase):
    def test_two_slots_overlap_and_finish_all(self):
        from print_layout import pace
        inflight = {"n": 0, "peak": 0}
        lock = threading.Lock()
        seen = []

        def work(item):
            with lock:
                inflight["n"] += 1
                inflight["peak"] = max(inflight["peak"], inflight["n"])
            time.sleep(0.15)
            with lock:
                inflight["n"] -= 1
                seen.append(item)

        pace.run_limited([1, 2, 3, 4], work, 2)
        self.assertEqual(sorted(seen), [1, 2, 3, 4])
        self.assertEqual(inflight["peak"], 2)

    def test_stop_propagates(self):
        from print_layout import pace

        class Stop(BaseException):
            pass

        def work(item):
            if item == 1:
                raise Stop()
            time.sleep(0.2)

        with self.assertRaises(Stop):
            pace.run_limited([1, 2, 3], work, 2)


class DownloadPaceTest(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.store.bind()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        from print_layout import pace
        pace.bind_settings(None, None)
        self.tmp.cleanup()

    def _meta(self, pause=0.0):
        return ChapterMeta(site="hitomi", url="https://hitomi.la/reader/1.html",
                           folder="demo-1-1", pause_s=pause)

    def _adapter(self, n=4):
        class A:
            name = "hitomi"

            def list_pages(self, meta):
                return [PageRef(i, f"https://cdn.example/{i}.jpg") for i in range(1, n + 1)]

            def refresh(self, meta, page, status):
                return None

        return A()

    def test_pages_mode_runs_three_at_once(self):
        from print_layout.sources import download as dl
        self.store.data["site_pace"]["hitomi.la"] = "pages"
        inflight = {"n": 0, "peak": 0}
        lock = threading.Lock()
        real = dl.fetch_page

        def slow(adapter, meta, page, retries=4, log=print):
            with lock:
                inflight["n"] += 1
                inflight["peak"] = max(inflight["peak"], inflight["n"])
            time.sleep(0.2)
            with lock:
                inflight["n"] -= 1
            return b"img", "jpg"

        dl.fetch_page = slow
        try:
            res = download_chapter(self._adapter(), self._meta(0.4), self.root, log=lambda *_: None)
        finally:
            dl.fetch_page = real
        self.assertEqual(res["downloaded"], 4)
        self.assertEqual(inflight["peak"], 3)

    def test_calm_stays_one_page_at_a_time(self):
        from print_layout.sources import download as dl
        inflight = {"n": 0, "peak": 0}
        lock = threading.Lock()

        def slow(adapter, meta, page, retries=4, log=print):
            with lock:
                inflight["n"] += 1
                inflight["peak"] = max(inflight["peak"], inflight["n"])
            time.sleep(0.05)
            with lock:
                inflight["n"] -= 1
            return b"img", "jpg"

        real = dl.fetch_page
        dl.fetch_page = slow
        try:
            download_chapter(self._adapter(3), self._meta(0.0), self.root, log=lambda *_: None)
        finally:
            dl.fetch_page = real
        self.assertEqual(inflight["peak"], 1)

    def test_fetch_429_demotes_site(self):
        from print_layout.sources import download as dl
        from print_layout import pace
        self.store.data["site_pace"]["hitomi.la"] = "pages"
        meta = self._meta()
        page = PageRef(1, "https://hitomi.la/x.jpg")

        def boom(url, headers=None, timeout=90):
            raise HttpError(429, url, b"too many")

        real = dl.http_get
        dl.http_get = boom
        try:
            with self.assertRaises(Exception):
                fetch_page(self._adapter(), meta, page, retries=0, log=lambda *_: None)
        finally:
            dl.http_get = real
        self.assertEqual(pace.mode_for("hitomi"), "calm")
        self.assertEqual(self.store.data["site_pace_notes"]["hitomi.la"]["mode"], "pages")


if __name__ == "__main__":
    unittest.main()
