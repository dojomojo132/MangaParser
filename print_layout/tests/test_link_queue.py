# -*- coding: utf-8 -*-
"""Очередь ссылок: добавление, дедуп, удаление, обработка через подменённый разбор проекта."""
import tempfile
import unittest
from pathlib import Path

from print_layout import link_queue as lq


class LinkQueueTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "link_queue.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_add_dedupe_remove(self):
        a = lq.add_url(self.path, "https://example.com/manga/one")
        self.assertFalse(a["deduped"])
        self.assertEqual(a["item"]["status"], "queued")
        again = lq.add_url(self.path, "http://www.example.com/manga/one/")
        self.assertTrue(again["deduped"])
        self.assertEqual(len(lq.list_items(self.path)["items"]), 1)
        b = lq.add_url(self.path, "https://example.com/manga/two")
        self.assertEqual(len(lq.list_items(self.path)["items"]), 2)
        left = lq.remove_item(self.path, b["item"]["id"])
        self.assertEqual([x["url"] for x in left["items"]], ["https://example.com/manga/one"])
        with self.assertRaises(ValueError):
            lq.add_url(self.path, "   ")
        with self.assertRaises(ValueError):
            lq.remove_item(self.path, "nope")

    def test_error_is_requeued_not_duplicated(self):
        first = lq.add_url(self.path, "https://example.com/bad")
        lq._finish(self.path, first["item"]["id"], status="error", error="сайт недоступен")
        again = lq.add_url(self.path, "https://example.com/bad")
        self.assertTrue(again["deduped"])
        self.assertTrue(again["requeued"])
        self.assertEqual(lq.list_items(self.path)["items"][0]["status"], "queued")
        self.assertEqual(len(lq.list_items(self.path)["items"]), 1)

    def test_process_dispatches_in_order_and_marks(self):
        lq.add_url(self.path, "https://example.com/a")
        lq.add_url(self.path, "https://example.com/b")
        lq.add_url(self.path, "https://example.com/c")
        calls = []

        def create(url):
            calls.append(url)
            if url.endswith("/b"):
                return {"ok": False, "error": "auth_required", "message": "нужен вход"}
            if url.endswith("/c"):
                raise RuntimeError("сеть")
            return {"ok": True, "id": "p-a", "title": "Тайтл А"}

        out = lq.process_pending(self.path, create)
        self.assertEqual(calls, ["https://example.com/a", "https://example.com/b", "https://example.com/c"])
        self.assertEqual(out["processed"], 3)
        items = {x["url"]: x for x in lq.list_items(self.path)["items"]}
        self.assertEqual(items["https://example.com/a"]["status"], "done")
        self.assertEqual(items["https://example.com/a"]["title"], "Тайтл А")
        self.assertEqual(items["https://example.com/a"]["project_id"], "p-a")
        self.assertEqual(items["https://example.com/b"]["status"], "error")
        self.assertIn("вход", items["https://example.com/b"]["error"])
        self.assertEqual(items["https://example.com/c"]["status"], "error")
        self.assertIn("сеть", items["https://example.com/c"]["error"])

    def test_process_skips_done_and_records_existing_project(self):
        done = lq.add_url(self.path, "https://example.com/old")
        lq._finish(self.path, done["item"]["id"], status="done", title="Старый", project_id="old")
        lq.add_url(self.path, "https://example.com/new")
        calls = []

        def create(url):
            calls.append(url)
            return {"ok": True, "exists": True, "id": "p-new", "title": "Уже есть"}

        lq.process_pending(self.path, create)
        self.assertEqual(calls, ["https://example.com/new"])
        items = lq.list_items(self.path)["items"]
        fresh = next(x for x in items if x["url"].endswith("/new"))
        self.assertEqual(fresh["status"], "done")
        self.assertTrue(fresh["exists"])
        self.assertEqual(fresh["project_id"], "p-new")

    def test_running_cannot_be_removed_and_requeues_after_crash(self):
        item = lq.add_url(self.path, "https://example.com/run")["item"]
        lq._claim(self.path)
        with self.assertRaises(ValueError):
            lq.remove_item(self.path, item["id"])
        lq.requeue_running(self.path)
        self.assertEqual(lq.list_items(self.path)["items"][0]["status"], "queued")

    def test_server_job_calls_new_project_pipeline(self):
        import print_layout.server as srv
        from print_layout import link_queue as lq
        calls = []

        def fake_create(url, title="", key=""):
            calls.append(url)
            return {"ok": True, "id": "p-z", "title": "Зет", "exists": False}

        captured = {}

        def fake_run(job, fn):
            captured["job"] = job
            captured["fn"] = fn

        old_run, old_create, old_state = srv.run_job, srv.create_project_from_url, srv.CFG.get("state")
        srv.run_job = fake_run
        srv.create_project_from_url = fake_create
        srv.CFG["state"] = Path(self.tmp.name)
        jid = None
        try:
            lq.add_url(self.path, "https://example.com/z")
            out = srv.link_queue_start()
            jid = out["job"]
            self.assertFalse(out.get("already"))
            self.assertEqual(captured["job"]["kind"], "linkqueue")
            self.assertTrue(captured["job"].get("nolock"))
            result = captured["fn"]()
            self.assertEqual(calls, ["https://example.com/z"])
            self.assertEqual(result["processed"], 1)
            item = lq.list_items(self.path)["items"][0]
            self.assertEqual(item["status"], "done")
            self.assertEqual(item["title"], "Зет")
        finally:
            srv.run_job, srv.create_project_from_url = old_run, old_create
            srv.CFG["state"] = old_state
            if jid:
                srv.JOBS.pop(jid, None)

    def test_extension_origin_only_localhost_add(self):
        self.assertTrue(lq.extension_may_add("moz-extension://abcd-1234", "127.0.0.1:43125"))
        self.assertTrue(lq.extension_may_add("moz-extension://abcd-1234", "localhost:43125"))
        self.assertFalse(lq.extension_may_add("moz-extension://abcd-1234", "example.com"))
        self.assertFalse(lq.extension_may_add("https://example.com", "127.0.0.1:43125"))
        self.assertFalse(lq.extension_may_add("chrome-extension://abcd", "127.0.0.1:43125"))
        self.assertFalse(lq.extension_may_add("", "127.0.0.1"))


if __name__ == "__main__":
    unittest.main()
