"""Юнит-тесты клиента облачного конвейера. Сеть и Modal не вызываются."""
from __future__ import annotations

import io
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from PIL import Image

from print_layout import cloud_pipeline, pipeline
from print_layout.sources.download import save_page_urls
from print_layout.sources.base import PageRef

TOKEN = "unit-test-token-value"


def _png(color=30, size=(8, 12)) -> bytes:
    if isinstance(color, tuple):
        color = color[0]
    bio = io.BytesIO()
    Image.new("L", size, int(color)).save(bio, format="PNG")
    return bio.getvalue()


class FakeHttp:
    def __init__(self, png: bytes, *, mode: str = "ok", spread: bool = False):
        self.png = png
        self.mode = mode
        self.spread = spread
        self.calls = []
        self.jobs = {}
        self.bad_left: set[str] = set()
        self.statuses: list[str] = []
        self._lock = threading.Lock()

    def __call__(self, method, url, headers, data, timeout):
        with self._lock:
            return self._handle(method, url, headers, data, timeout)

    def _handle(self, method, url, headers, data, timeout):
        self.calls.append({"method": method, "url": url, "headers": dict(headers or {}), "data": data})
        path = urllib.parse.urlparse(url).path
        if self.mode == "down":
            raise urllib.error.URLError("timed out")
        if path == "/health":
            return 200, json.dumps({"ok": True, "presets": ["samsung-laser", "gray-600", "off"]}).encode()
        if path == "/v1/jobs" and method == "POST":
            if self.mode == "http401":
                return 401, b'{"detail":"unauthorized"}'
            if self.mode == "leak":
                return 500, json.dumps({"detail": "bad " + TOKEN}).encode()
            kind, stems = self._parse(data, headers)
            jid = "j" + str(len(self.jobs) + 1)
            self.jobs[jid] = {"kind": kind, "stems": stems, "polls": 0}
            return 202, json.dumps({"job_id": jid, "status": "queued", "total": len(stems), "sources": stems}).encode()
        m = re.fullmatch(r"/v1/jobs/(\w+)", path)
        if m and method == "GET":
            job = self.jobs[m.group(1)]
            job["polls"] += 1
            total = max(1, len(job["stems"]))
            failed = self.mode == "fail" or (self.mode == "url-then-file" and job["kind"] == "json")
            if failed:
                return 200, json.dumps({
                    "status": "failed", "finals_ready": 0, "sources_done": 0, "total": total,
                    "errors": [{"error": "fetch failed"}],
                }).encode()
            if self.mode == "trickle" and job["polls"] <= total:
                ready = job["stems"][:job["polls"]]
                status = "done" if len(ready) >= total else "running"
                self.statuses.append(status)
                return 200, json.dumps({
                    "status": status, "sources_done": len(ready), "total": total,
                    "finals_ready": len(ready), "final_pages": ready,
                }).encode()
            if job["polls"] < 2:
                return 200, json.dumps({
                    "status": "running", "sources_done": min(1, total), "total": total, "finals_ready": 0,
                    "final_pages": [],
                }).encode()
            return 200, json.dumps({
                "status": "done", "sources_done": total, "total": total, "finals_ready": total,
                "final_pages": job["stems"],
            }).encode()
        m = re.fullmatch(r"/v1/jobs/(\w+)/finals/(.+)", path)
        if m:
            name = m.group(2)
            if self.spread and not (name.endswith("_L.png") or name.endswith("_R.png")):
                return 404, b'{"detail":"file not ready"}'
            if self.mode == "flake" and name not in self.bad_left:
                self.bad_left.add(name)
                return 200, b"\x89PNG\r\n\x1a\n" + b"not-a-png"
            if name.endswith(".png"):
                return 200, self.png
            return 404, b"{}"
        if path.endswith("/pdf"):
            return 200, b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"
        return 404, b'{"detail":"no"}'

    @staticmethod
    def _parse(data, headers):
        raw = data or b""
        ctype = (headers or {}).get("Content-Type") or ""
        if "application/json" in ctype or raw.lstrip().startswith(b"{"):
            obj = json.loads(raw.decode("utf-8"))
            stems = [Path(str(u).split("?", 1)[0]).stem for u in obj.get("urls") or []]
            return "json", stems
        names = re.findall(br'filename="([^"]+)"', raw)
        return "multi", [Path(n.decode("utf-8")).stem for n in names]

    def posts(self):
        return [c for c in self.calls if c["method"] == "POST"]


class CloudPipelineTests(unittest.TestCase):
    def setUp(self):
        self._token = os.environ.pop("MANGA_PIPELINE_TOKEN", None)
        self._token_file = os.environ.pop("MANGA_PIPELINE_TOKEN_FILE", None)
        self._cache = os.environ.get("MANGAPARSER_PIPELINE_CACHE")
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["MANGAPARSER_PIPELINE_CACHE"] = str(Path(self.tmp.name) / "cache")
        self.root = Path(self.tmp.name)
        self.png = _png()
        self.logs = []

    def tearDown(self):
        if self._token is None:
            os.environ.pop("MANGA_PIPELINE_TOKEN", None)
        else:
            os.environ["MANGA_PIPELINE_TOKEN"] = self._token
        if self._token_file is None:
            os.environ.pop("MANGA_PIPELINE_TOKEN_FILE", None)
        else:
            os.environ["MANGA_PIPELINE_TOKEN_FILE"] = self._token_file
        if self._cache is None:
            os.environ.pop("MANGAPARSER_PIPELINE_CACHE", None)
        else:
            os.environ["MANGAPARSER_PIPELINE_CACHE"] = self._cache
        self.tmp.cleanup()

    def _chapter(self, name="ch"):
        folder = self.root / name
        folder.mkdir()
        (folder / "001.png").write_bytes(self.png)
        return folder

    def _run(self, files, *, chapter="ch", preset="samsung-laser", http=None, token=TOKEN, **kw):
        live = kw.pop("live_config", None) or {
            "pipeline": {"backend": "cloud", "active_preset": preset, "presets": pipeline.builtin_presets()},
        }
        return cloud_pipeline.run_cloud(
            files, chapter=chapter, preset=preset, token=token, http=http, sleep=lambda _s: None, timeout=30,
            log=self.logs.append, live_config=live, **kw,
        )

    def test_token_env_beats_file_and_is_not_logged(self):
        path = self.root / "tok"
        path.write_text("# comment\nfrom-file\n", encoding="utf-8")
        os.environ["MANGA_PIPELINE_TOKEN_FILE"] = str(path)
        self.assertEqual(cloud_pipeline.load_token(), "from-file")
        os.environ["MANGA_PIPELINE_TOKEN"] = "from-env"
        self.assertEqual(cloud_pipeline.load_token(), "from-env")
        self.assertNotIn("from-file", cloud_pipeline.redact("see from-file", "from-file"))
        self.assertNotIn("from-env", cloud_pipeline.redact("Bearer from-env", "from-env"))

    def test_missing_token_offers_local_without_network(self):
        folder = self._chapter()

        def boom(*_a, **_k):
            raise AssertionError("сеть")

        with self.assertRaises(cloud_pipeline.CloudPipelineError) as caught:
            self._run([folder / "001.png"], token="", http=boom)
        self.assertTrue(caught.exception.offer_local)
        self.assertIn("дома", str(caught.exception))
        self.assertNotIn(TOKEN, str(caught.exception))

    def test_unreachable_and_unauthorized(self):
        folder = self._chapter()
        down = FakeHttp(self.png, mode="down")
        with self.assertRaises(cloud_pipeline.CloudPipelineError) as caught:
            self._run([folder / "001.png"], http=down)
        self.assertTrue(caught.exception.offer_local)
        self.assertIn("не ответило", str(caught.exception))
        denied = FakeHttp(self.png, mode="http401")
        with self.assertRaises(cloud_pipeline.CloudPipelineError) as caught:
            self._run([folder / "001.png"], http=denied)
        self.assertIn("401", str(caught.exception))
        self.assertEqual(len(denied.posts()), 1)

    def test_error_body_does_not_leak_token(self):
        folder = self._chapter()
        http = FakeHttp(self.png, mode="leak")
        with self.assertRaises(cloud_pipeline.CloudPipelineError) as caught:
            self._run([folder / "001.png"], http=http)
        self.assertNotIn(TOKEN, str(caught.exception))
        self.assertNotIn(TOKEN, "\n".join(self.logs))
        for call in http.calls:
            if call["url"].endswith("/health"):
                self.assertNotIn("Authorization", call["headers"])
            else:
                self.assertEqual(call["headers"].get("Authorization"), "Bearer " + TOKEN)

    def test_uploads_file_bytes_unchanged_and_caches(self):
        folder = self._chapter()
        http = FakeHttp(self.png)
        progress = []
        recs = self._run([folder / "001.png"], http=http, progress=lambda s, d, t: progress.append((s, d, t)))
        self.assertEqual(len(http.posts()), 1)
        body = http.posts()[0]["data"]
        self.assertIn(self.png, body)
        self.assertIn(b'samsung-laser', body)
        self.assertEqual(len(recs), 1)
        self.assertTrue(Path(recs[0]["final_path"]).is_file())
        self.assertEqual(recs[0]["engine"]["backend"], "cloud")
        self.assertTrue(any(p[0] == "cloud" and p[1] >= 1 for p in progress))
        posts = len(http.posts())
        again = self._run([folder / "001.png"], http=http, token="")
        self.assertEqual(len(http.posts()), posts)
        self.assertEqual(again[0]["cache"]["index"], "hit")
        self._run([folder / "001.png"], http=http, from_scratch=True)
        self.assertEqual(len(http.posts()), posts + 1)
        body = http.posts()[0]["data"]
        self.assertIn(b"skip_assemble", body)
        self.assertFalse(any(c["url"].rstrip("/").endswith("/pdf") for c in http.calls))
        pdfs = list((Path(os.environ["MANGAPARSER_PIPELINE_CACHE"]) / "cloud").glob("*/chapter.pdf"))
        self.assertFalse(pdfs)

    def test_prefers_page_urls(self):
        folder = self._chapter()
        (folder / ".page_urls.json").write_text(json.dumps({
            "001.png": {"url": "https://cdn.example/pages/p001.jpg?sig=1", "fallback_urls": ["https://cdn.example/alt/p001.jpg"]},
        }), encoding="utf-8")
        http = FakeHttp(self.png)
        self._run([folder / "001.png"], http=http)
        body = http.posts()[0]["data"]
        text = body.decode("utf-8")
        self.assertIn("https://cdn.example/pages/p001.jpg?sig=1", text)
        self.assertNotIn(self.png, body)
        self.assertEqual(http.jobs["j1"]["kind"], "json")
        self.assertEqual(http.jobs["j1"]["stems"], ["p001"])

    def test_url_failure_retries_with_files(self):
        folder = self._chapter()
        (folder / ".page_urls.json").write_text(json.dumps({"001.png": "https://cdn.example/p001.jpg"}), encoding="utf-8")
        http = FakeHttp(self.png, mode="url-then-file")
        recs = self._run([folder / "001.png"], http=http)
        self.assertEqual(len(http.posts()), 2)
        self.assertEqual(http.jobs["j1"]["kind"], "json")
        self.assertEqual(http.jobs["j2"]["kind"], "multi")
        self.assertIn(self.png, http.posts()[1]["data"])
        self.assertEqual(len(recs), 1)
        self.assertTrue(any("отправляю файлы" in line for line in self.logs))

    def test_custom_preset_becomes_overrides_without_local_paths(self):
        folder = self._chapter()
        live = {"pipeline": {"backend": "cloud", "active_preset": "my-soft", "presets": {
            "my-soft": {
                "label": "мой", "split_spreads": False,
                "steps": [
                    {"id": "descreen", "on": False, "params": {"scale_ref_h": 1000}},
                    {"id": "upscale", "on": True, "params": {"model": "realesr-animevideov3-x4", "scale": 4, "tile": 0,
                                                            "exe": r"D:\secret\realesrgan-ncnn-vulkan.exe"}},
                    {"id": "curve_b", "on": True, "params": {"T": 40, "k": 0.5, "p": 2}},
                ],
            },
        }}}
        http = FakeHttp(self.png)
        self._run([folder / "001.png"], http=http, preset="my-soft", live_config=live)
        text = http.posts()[0]["data"].decode("utf-8", errors="replace")
        self.assertIn("samsung-laser", text)
        self.assertIn("40", text)
        self.assertIn("split_spreads", text)
        self.assertNotIn("vulkan.exe", text)
        self.assertNotIn("secret", text)

    def test_page_override_is_a_separate_job(self):
        folder = self._chapter()
        (folder / "002.png").write_bytes(_png((200, 200, 200)))
        cache = pipeline.default_cache()
        cache.set_page_preset("ch/002.png", "gray-600")
        http = FakeHttp(self.png)
        recs = self._run([folder / "001.png", folder / "002.png"], http=http, chapter="ch")
        self.assertEqual(len(recs), 2)
        self.assertEqual(len(http.posts()), 2)
        presets = [p["data"].decode("utf-8", errors="replace") for p in http.posts()]
        self.assertTrue(any("samsung-laser" in p for p in presets))
        self.assertTrue(any("gray-600" in p for p in presets))

    def test_spread_finals_and_duplicate_names(self):
        folder = self._chapter()
        other = self.root / "other"
        other.mkdir()
        (other / "001.png").write_bytes(_png((9, 9, 9), (6, 6)))
        http = FakeHttp(self.png, spread=True)
        recs = self._run([folder / "001.png", other / "001.png"], http=http, chapter="bundle")
        sides = sorted((r.get("side") or "") for r in recs if Path(r["src"]).parent == folder)
        self.assertEqual(sides, ["L", "R"])
        names = re.findall(br'filename="([^"]+)"', http.posts()[0]["data"])
        self.assertEqual(len(names), 2)
        self.assertEqual(len(set(names)), 2)

    def test_parallel_default_is_two_and_does_not_touch_backend(self):
        self.assertEqual(cloud_pipeline.cloud_parallel({"pipeline": {}}), 2)
        self.assertEqual(cloud_pipeline.cloud_parallel({"pipeline": {"backend": "local"}}), 2)
        self.assertEqual(cloud_pipeline.cloud_parallel({"pipeline": {"cloud_parallel": 9}}), 8)
        self.assertEqual(cloud_pipeline.cloud_parallel({"pipeline": {"cloud_parallel": 0}}), 1)
        self.assertEqual(pipeline.backend_name({"pipeline": {}}), "local")

    def test_next_chapter_is_submitted_while_the_first_still_runs(self):
        a = self._chapter("a")
        b = self._chapter("b")
        (b / "001.png").write_bytes(self.png)
        state = {"posts": 0}
        release = threading.Event()
        lock = threading.Lock()

        def http(method, url, headers, data, timeout):
            path = urllib.parse.urlparse(url).path
            if path == "/health":
                return 200, json.dumps({"ok": True, "presets": ["samsung-laser"]}).encode()
            if path == "/v1/jobs" and method == "POST":
                with lock:
                    state["posts"] += 1
                    n = state["posts"]
                    if n >= 2:
                        release.set()
                return 202, json.dumps({"job_id": f"j{n}", "status": "queued", "total": 1}).encode()
            m = re.fullmatch(r"/v1/jobs/(j\d+)", path)
            if m and method == "GET":
                if m.group(1) == "j1":
                    release.wait(3)
                return 200, json.dumps({
                    "status": "done", "sources_done": 1, "total": 1, "finals_ready": 1,
                    "final_pages": ["001"],
                }).encode()
            if path.endswith(".png"):
                return 200, self.png
            return 404, b"{}"

        errors = []

        def run(folder, chapter):
            try:
                self._run([folder / "001.png"], chapter=chapter, http=http)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [
            threading.Thread(target=run, args=(a, "a")),
            threading.Thread(target=run, args=(b, "b")),
        ]
        for th in threads:
            th.start()
        for th in threads:
            th.join(5)
        self.assertFalse(any(th.is_alive() for th in threads))
        self.assertEqual(errors, [])
        self.assertGreaterEqual(state["posts"], 2)

    def test_chapter_pool_starts_the_next_before_the_current_finishes(self):
        started = []
        inflight = {"n": 0, "max": 0}
        lock = threading.Lock()
        release = [threading.Event() for _ in range(3)]

        def run_one(i):
            with lock:
                started.append(i)
                inflight["n"] += 1
                inflight["max"] = max(inflight["max"], inflight["n"])
            release[i].wait(3)
            with lock:
                inflight["n"] -= 1
            return i

        holder = threading.Thread(target=lambda: cloud_pipeline.run_cloud_chapters(3, 2, run_one))
        holder.start()
        t0 = time.time()
        while len(started) < 2 and time.time() - t0 < 2:
            time.sleep(0.02)
        time.sleep(0.1)
        self.assertEqual(sorted(started), [0, 1])
        self.assertEqual(inflight["max"], 2)
        release[0].set()
        t0 = time.time()
        while 2 not in started and time.time() - t0 < 2:
            time.sleep(0.02)
        self.assertIn(2, started)
        release[1].set()
        release[2].set()
        holder.join(3)
        self.assertFalse(holder.is_alive())

    def test_chapter_pool_does_not_start_the_rest_after_cancel(self):
        flag = {"stop": False}
        started = []

        def run_one(i):
            started.append(i)
            if i == 0:
                flag["stop"] = True
            time.sleep(0.05)
            return i

        with self.assertRaises(RuntimeError) as caught:
            cloud_pipeline.run_cloud_chapters(4, 1, run_one, cancelled=lambda: flag["stop"])
        self.assertIn("отменено", str(caught.exception))
        self.assertEqual(started, [0])

    def test_cancel_and_local_backend_do_not_call_cloud(self):
        folder = self._chapter()
        http = FakeHttp(self.png)
        with self.assertRaises(RuntimeError):
            self._run([folder / "001.png"], http=http, cancelled=lambda: True)
        self.assertEqual(http.posts(), [])

        def boom(*_a, **_k):
            raise AssertionError("локальный путь не должен звать облако")

        old = cloud_pipeline.default_http
        cloud_pipeline.default_http = boom
        try:
            recs = pipeline.process_files(
                [folder / "001.png"], chapter="ch", preset="off",
                live_config={"pipeline": {"backend": "local", "active_preset": "off"}},
            )
        finally:
            cloud_pipeline.default_http = old
        self.assertEqual(len(recs), 1)
        self.assertTrue(Path(recs[0]["final_path"]).is_file())

    def test_backend_roundtrip_does_not_touch_other_config_keys(self):
        cfgp = self.root / "config.json"
        cfgp.write_text(json.dumps({"bot_webhook_url": "http://example.invalid/hook", "layout": {"margin_mm": 8},
                                    "pipeline": {"active_preset": "samsung-laser", "presets": {}}}, ensure_ascii=False),
                        encoding="utf-8")
        real = Path(pipeline.__file__).resolve().parent / "config.json"
        before = real.stat().st_mtime_ns if real.is_file() else None
        old = pipeline.CFG_PATH
        pipeline.CFG_PATH = cfgp
        try:
            self.assertEqual(pipeline.backend_name(), "local")
            pipeline.save_backend("cloud")
            pipeline.save_active_preset("gray-600")
            data = json.loads(cfgp.read_text(encoding="utf-8"))
            self.assertEqual(data["bot_webhook_url"], "http://example.invalid/hook")
            self.assertEqual(data["layout"]["margin_mm"], 8)
            self.assertEqual(data["pipeline"]["backend"], "cloud")
            self.assertEqual(data["pipeline"]["active_preset"], "gray-600")
            state = pipeline.api_state()
            self.assertEqual(state["backend"], "cloud")
            self.assertTrue(set(state["cloud"]) <= {"configured", "base"})
            self.assertNotIn(TOKEN, json.dumps(state))
        finally:
            pipeline.CFG_PATH = old
        after = real.stat().st_mtime_ns if real.is_file() else None
        self.assertEqual(before, after)

    def test_save_page_urls_only_http(self):
        folder = self.root / "dl"
        folder.mkdir()
        (folder / "001.jpg").write_bytes(b"jpg")
        n = save_page_urls(folder, [
            PageRef(1, "https://cdn.example/a.jpg", fallback_urls=["https://cdn.example/b.jpg"]),
            PageRef(2, "javascript:alert(1)"),
        ])
        self.assertEqual(n, 1)
        saved = json.loads((folder / ".page_urls.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["001.jpg"]["url"], "https://cdn.example/a.jpg")
        self.assertNotIn("002.jpg", saved)
        self.assertEqual(cloud_pipeline.urls_for_page(folder / "001.jpg"), ["https://cdn.example/a.jpg", "https://cdn.example/b.jpg"])

    def test_downloads_finals_while_gpu_runs_and_retries_a_torn_png(self):
        folder = self._chapter()
        (folder / "002.png").write_bytes(_png(40, (9, 14)))
        http = FakeHttp(self.png, mode="trickle")
        recs = self._run([folder / "001.png", folder / "002.png"], http=http)
        self.assertEqual(len(recs), 2)
        self.assertIn("running", http.statuses)
        self.assertTrue(all(r["final_mode"] == "L" for r in recs))
        gets = [c["url"] for c in http.calls if c["method"] == "GET" and "/finals/" in c["url"]]
        self.assertTrue(gets)
        self.assertFalse(any(u.rstrip("/").endswith("/pdf") for u in (c["url"] for c in http.calls)))
        text = http.posts()[0]["data"].decode("utf-8", errors="replace")
        self.assertIn("skip_assemble", text)
        flake = FakeHttp(_png(90), mode="flake")
        folder2 = self.root / "ch2"
        folder2.mkdir()
        (folder2 / "001.png").write_bytes(_png(90, (10, 16)))
        recs = self._run([folder2 / "001.png"], http=flake, chapter="ch2")
        self.assertEqual(len(recs), 1)
        final_gets = [c for c in flake.calls if "/finals/" in c["url"]]
        self.assertGreaterEqual(len(final_gets), 2)


class ServicePolicyTests(unittest.TestCase):
    def test_old_client_still_assembles(self):
        from print_layout.cloud_service import JobState, assemble_wanted, gpu_function_options, max_containers
        self.assertTrue(assemble_wanted({"preset": "samsung-laser"}))
        self.assertTrue(assemble_wanted({"overrides": {"pdf": {"on": False}}}))
        self.assertFalse(assemble_wanted({"skip_assemble": True}))
        self.assertFalse(assemble_wanted({"skip_assemble": "true"}))
        self.assertFalse(assemble_wanted({"overrides": {"pdf": {"on": False}, "layout": {"on": False}}}))
        job = JobState(2, assemble_wanted({"skip_assemble": True}))
        self.assertEqual(job.on_gpu_page_done("001")["release_gpu"], True)
        self.assertEqual(job.status, "running")
        self.assertEqual(job.pdf_paths, [])
        job.on_gpu_page_done("002")
        self.assertEqual(job.status, "done")
        self.assertEqual(job.snapshot()["finals_ready"], 2)
        self.assertEqual(job.on_assemble_finished(["chapter.pdf"])["status"], "done")
        self.assertEqual(job.pdf_paths, [])
        classic = JobState(1, True)
        classic.on_gpu_page_done("001")
        self.assertEqual(classic.status, "assembling")
        classic.on_assemble_finished(["page_pdfs/001.pdf", "chapter.pdf"])
        self.assertEqual(classic.status, "done")
        self.assertEqual(max_containers(), 8)
        self.assertEqual(max_containers(99), 10)
        self.assertEqual(gpu_function_options(4)["scaledown_window"], 2)
        self.assertEqual(gpu_function_options(4)["max_containers"], 4)


if __name__ == "__main__":
    unittest.main()
