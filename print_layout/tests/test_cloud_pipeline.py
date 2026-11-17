"""Юнит-тесты клиента облачного конвейера. Сеть и Modal не вызываются."""
from __future__ import annotations

import io
import json
import os
import re
import sys
import tempfile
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


def _png(color=(30, 30, 30), size=(8, 12)) -> bytes:
    bio = io.BytesIO()
    Image.new("RGB", size, color).save(bio, format="PNG")
    return bio.getvalue()


class FakeHttp:
    def __init__(self, png: bytes, *, mode: str = "ok", spread: bool = False):
        self.png = png
        self.mode = mode
        self.spread = spread
        self.calls = []
        self.jobs = {}

    def __call__(self, method, url, headers, data, timeout):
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
            if job["polls"] < 2:
                return 200, json.dumps({
                    "status": "running", "sources_done": min(1, total), "total": total, "finals_ready": 0,
                }).encode()
            return 200, json.dumps({
                "status": "done", "sources_done": total, "total": total, "finals_ready": total,
            }).encode()
        m = re.fullmatch(r"/v1/jobs/(\w+)/finals/(.+)", path)
        if m:
            name = m.group(2)
            if self.spread and not (name.endswith("_L.png") or name.endswith("_R.png")):
                return 404, b'{"detail":"file not ready"}'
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
        pdfs = list((Path(os.environ["MANGAPARSER_PIPELINE_CACHE"]) / "cloud").glob("*/chapter.pdf"))
        self.assertTrue(pdfs and pdfs[0].read_bytes().startswith(b"%PDF"))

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


if __name__ == "__main__":
    unittest.main()
