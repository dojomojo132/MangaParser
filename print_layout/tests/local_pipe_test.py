"""Домашний конвейер: множитель, ключ кеша, порядок шагов, пауза и пакетный ncnn.

    python print_layout/tests/local_pipe_test.py
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import numpy as np
from PIL import Image

from print_layout import pipeline
from print_layout.pipe_fast import RunControl


def _page(path: Path, w: int = 48, h: int = 72, seed: int = 1) -> None:
    rng = np.random.default_rng(seed)
    arr = rng.integers(0, 256, (h, w, 3), dtype=np.uint8)
    arr[8:12, :] = 0
    arr[:, 4:6] = 255
    Image.fromarray(arr, "RGB").save(path)


def _pix(path: Path):
    with Image.open(path) as im:
        g = im.convert("L")
        return g.size, g.tobytes()


def _resize(src: Path, scale: int) -> Image.Image:
    with Image.open(src) as im:
        im.load()
        return im.resize((max(1, im.width * scale), max(1, im.height * scale)), Image.NEAREST)


def _runner_factory(calls, hook=None):
    def runner(inputs, cfg, tile, on_ready, cancelled):
        if cancelled and cancelled():
            raise RuntimeError("отменено")
        calls.append({"n": len(inputs), "scale": int(cfg["scale"]), "model": cfg["model"], "tile": tile})
        if hook:
            hook(inputs, cfg, calls)
        for i, src in enumerate(inputs):
            on_ready(i, _resize(src, int(cfg["scale"])))
        return {"backend": "local", "tile": tile, "wall_s": 0.01}
    return runner


def _hook(src, dst, cfg, tile):
    _resize(src, int(cfg["scale"])).save(dst)
    return {"wall_s": 0.01, "tile": tile, "backend": "local", "stderr": ""}


class Live:
    def __init__(self, root: Path):
        self.root = root
        self.old = os.environ.get("MANGAPARSER_PIPELINE_CACHE")
        os.environ["MANGAPARSER_PIPELINE_CACHE"] = str(root / "cache")

    def close(self):
        if self.old is None:
            os.environ.pop("MANGAPARSER_PIPELINE_CACHE", None)
        else:
            os.environ["MANGAPARSER_PIPELINE_CACHE"] = self.old

    def cfg(self, scale=4, chunk=None):
        data = {
            "pipeline": {
                "backend": "local",
                "active_preset": "samsung-laser",
                "upscale_scale": scale,
                "presets": {},
            },
            "upscale": {"backend": "local"},
        }
        preset_id = "samsung-laser"
        if chunk is not None:
            custom = pipeline.get_preset(data, "samsung-laser")
            for st in custom["steps"]:
                if st["id"] == "upscale":
                    st["params"]["chunk"] = chunk
            data["pipeline"]["presets"] = {"t-fast": custom}
            data["pipeline"]["active_preset"] = "t-fast"
            preset_id = "t-fast"
        return data, preset_id


class ScaleAndCacheTests(unittest.TestCase):
    def test_scale_choice_changes_model_and_cache_key(self):
        preset = {"split_spreads": True, "steps": pipeline.samsung_steps()}
        base = pipeline.page_steps_fp(preset, None)
        same = pipeline.page_steps_fp(preset, {"pipeline": {}, "upscale": {"backend": "local", "exe": r"D:\other.exe"}})
        x4 = pipeline.page_steps_fp(preset, {"pipeline": {"upscale_scale": 4}})
        x2 = pipeline.page_steps_fp(preset, {"pipeline": {"upscale_scale": 2}})
        x1 = pipeline.page_steps_fp(preset, {"pipeline": {"upscale_scale": 1}})
        cloud = pipeline.page_steps_fp(preset, {"upscale": {"backend": "cloud"}})
        cloud_scale = pipeline.page_steps_fp(preset, {"upscale": {"backend": "cloud"}, "pipeline": {"upscale_scale": 2}})
        self.assertEqual(base, same)
        self.assertEqual(base, x4)
        self.assertNotEqual(x2, x4)
        self.assertNotEqual(x1, x4)
        self.assertNotEqual(x1, x2)
        self.assertEqual(cloud, cloud_scale)
        self.assertNotEqual(cloud, x2)
        local = pipeline.resolve_upscale_cfg(
            {"model": "realesr-animevideov3-x4", "scale": 4},
            {"pipeline": {"upscale_scale": 2}, "upscale": {"backend": "local"}},
        )
        self.assertEqual(local["scale"], 2)
        self.assertEqual(local["model"], "realesr-animevideov3-x2")
        self.assertFalse(local.get("skip_engine"))
        off = pipeline.resolve_upscale_cfg(
            {"model": "realesr-animevideov3-x4", "scale": 4},
            {"pipeline": {"upscale_scale": 1}},
        )
        self.assertTrue(off.get("skip_engine"))
        self.assertEqual(off["scale"], 1)
        cloud_cfg = pipeline.resolve_upscale_cfg(
            {"model": "realesr-animevideov3-x4", "scale": 4},
            {"pipeline": {"upscale_scale": 2}, "upscale": {"backend": "cloud"}},
        )
        self.assertEqual(cloud_cfg["backend"], "cloud")
        self.assertEqual(cloud_cfg["model"], "realesr-animevideov3")
        self.assertEqual(cloud_cfg["scale"], 4)

    def test_enabled_stage_labels_follow_scale(self):
        cfg = {"pipeline": {"upscale_scale": 4}}
        preset = pipeline.get_preset(cfg, "samsung-laser")
        labels = [s["label"] for s in pipeline.enabled_stages(preset, cfg)]
        self.assertEqual(labels, ["1. Сглаживание", "2. Апскейл", "3. Кривая"])
        cfg["pipeline"]["upscale_scale"] = 1
        labels = [s["label"] for s in pipeline.enabled_stages(preset, cfg)]
        self.assertEqual(labels, ["1. Сглаживание", "2. Кривая"])

    def test_save_scale_writes_only_pipeline_key(self):
        tmp = Path(tempfile.mkdtemp())
        cfgp = tmp / "config.json"
        cfgp.write_text(json.dumps({"keep": 1, "upscale": {"model": "realesr-animevideov3-x2"}, "pipeline": {"backend": "local"}}), encoding="utf-8")
        old = pipeline.CFG_PATH
        pipeline.CFG_PATH = cfgp
        try:
            got = pipeline.save_upscale_scale(2)
            self.assertEqual(got["upscale_scale"], 2)
            data = json.loads(cfgp.read_text(encoding="utf-8"))
            self.assertEqual(data["keep"], 1)
            self.assertEqual(data["upscale"]["model"], "realesr-animevideov3-x2")
            self.assertEqual(data["pipeline"]["backend"], "local")
            self.assertEqual(data["pipeline"]["upscale_scale"], 2)
            with self.assertRaises(ValueError):
                pipeline.save_upscale_scale(3)
            data = json.loads(cfgp.read_text(encoding="utf-8"))
            self.assertEqual(data["pipeline"]["upscale_scale"], 2)
        finally:
            pipeline.CFG_PATH = old
            shutil.rmtree(tmp)


class LocalRunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.live = Live(self.tmp)
        self.src = self.tmp / "ch"
        self.src.mkdir()

    def tearDown(self):
        self.live.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, names, **kw):
        files = []
        for i, name in enumerate(names):
            p = self.src / name
            if not p.exists():
                wh = kw.pop("size", (48, 72))
                _page(p, wh[0], wh[1], seed=i + 1)
            files.append(p)
        cfg, preset = self.live.cfg(kw.pop("scale", 4), kw.pop("chunk", None))
        calls = kw.pop("calls", [])
        runner = kw.pop("runner", None) or _runner_factory(calls, kw.pop("hook", None))
        prog = kw.pop("prog", None)
        recs = pipeline.process_files(
            files, chapter="ch", preset=preset, live_config=cfg, from_scratch=kw.pop("from_scratch", False),
            batch_runner=runner, log=lambda *a: None, progress=prog, **kw,
        )
        return recs, calls

    def test_fast_path_matches_per_page_engine(self):
        _page(self.src / "a.png", 40, 64, seed=3)
        _page(self.src / "wide.png", 80, 40, seed=4)
        cfg, preset = self.live.cfg(4)
        os.environ["MANGAPARSER_PIPELINE_CACHE"] = str(self.tmp / "cache-a")
        one = pipeline.process_files(
            [self.src / "a.png", self.src / "wide.png"], chapter="ch", preset=preset,
            live_config=cfg, from_scratch=True, engine_hook=_hook, log=lambda *a: None,
        )
        os.environ["MANGAPARSER_PIPELINE_CACHE"] = str(self.tmp / "cache-b")
        calls = []
        two = pipeline.process_files(
            [self.src / "a.png", self.src / "wide.png"], chapter="ch", preset=preset,
            live_config=cfg, from_scratch=True, batch_runner=_runner_factory(calls), log=lambda *a: None,
        )
        self.assertEqual([r["side"] for r in one], [r["side"] for r in two])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["n"], 3)  # страница + две половины разворота
        self.assertEqual(calls[0]["scale"], 4)
        self.assertEqual(calls[0]["model"], "realesr-animevideov3-x4")
        for a, b in zip(one, two):
            self.assertEqual(_pix(Path(a["final_path"])), _pix(Path(b["final_path"])))
            self.assertEqual(_pix(Path(a["upscale_path"])), _pix(Path(b["upscale_path"])))

    def test_scale_two_is_what_the_engine_sees_and_cache_separates_it(self):
        calls = []
        recs, _ = self._run(["p.png"], scale=2, calls=calls, from_scratch=True)
        self.assertEqual(calls[0]["scale"], 2)
        self.assertEqual(calls[0]["model"], "realesr-animevideov3-x2")
        self.assertEqual(recs[0]["final_size"][0], 48 * 2)
        again, calls2 = self._run(["p.png"], scale=2, calls=[])
        self.assertEqual(calls2, [])
        self.assertEqual(again[0]["cache"]["index"], "hit")
        _recs4, calls4 = self._run(["p.png"], scale=4, calls=[])
        self.assertEqual(len(calls4), 1)
        self.assertEqual(calls4[0]["scale"], 4)

    def test_scale_one_skips_engine_but_keeps_dpi_rule(self):
        calls = []
        recs, _ = self._run(["p.png"], scale=1, calls=calls)
        self.assertEqual(calls, [])
        self.assertFalse(recs[0]["need_upscale"])
        self.assertEqual(recs[0]["final_size"], recs[0]["in_size"])
        real = pipeline.page_sheet_dpi
        pipeline.page_sheet_dpi = lambda w, h, dpi=600: 500
        try:
            calls2 = []
            recs2, _ = self._run(["q.png"], scale=4, calls=calls2, from_scratch=True)
        finally:
            pipeline.page_sheet_dpi = real
        self.assertEqual(calls2, [])
        self.assertEqual(recs2[0]["cache"]["upscale"], "skip")
        self.assertGreaterEqual(recs2[0]["sheet_dpi"], recs2[0]["min_dpi"])

    def test_step_order_and_overlap(self):
        order = []
        real_ds = pipeline.descreen_pil_scaled
        real_curve = pipeline.apply_curve_b

        def ds(im, params=None):
            order.append("descreen")
            return real_ds(im, params=params)

        def curve(im, **kw):
            order.append("curve")
            return real_curve(im, **kw)

        pipeline.descreen_pil_scaled = ds
        pipeline.apply_curve_b = curve
        try:
            def runner(inputs, cfg, tile, on_ready, cancelled):
                self.assertGreaterEqual(len(inputs), 2)
                order.append("upscale")
                for i, src in enumerate(inputs):
                    on_ready(i, _resize(src, int(cfg["scale"])))
                    if i == 0:
                        t0 = time.time()
                        while time.time() - t0 < 3 and order.count("curve") < 1:
                            time.sleep(0.02)
                        self.assertGreaterEqual(order.count("curve"), 1)
                return {"backend": "local", "tile": tile, "wall_s": 0.01}
            self._run(["a.png", "b.png"], runner=runner, from_scratch=True)
        finally:
            pipeline.descreen_pil_scaled = real_ds
            pipeline.apply_curve_b = real_curve
        self.assertLess(order.index("descreen"), order.index("upscale"))
        self.assertLess(order.index("upscale"), order.index("curve"))

    def test_pause_resume_and_stop_continue_from_cache(self):
        calls = []
        state = {"pause": False, "cancel": False}
        ctrl = RunControl(lambda: state["cancel"], lambda: state["pause"])

        def runner(inputs, cfg, tile, on_ready, cancelled):
            calls.append(len(inputs))
            for i, src in enumerate(inputs):
                on_ready(i, _resize(src, int(cfg["scale"])))
            if len(calls) == 1:
                state["pause"] = True
            return {"backend": "local", "tile": tile, "wall_s": 0.01}

        cfg, preset = self.live.cfg(4, chunk=1)
        _page(self.src / "a.png", seed=1)
        _page(self.src / "b.png", seed=2)
        box = {}

        def work():
            try:
                box["recs"] = pipeline.process_files(
                    [self.src / "a.png", self.src / "b.png"], chapter="ch", preset=preset,
                    live_config=cfg, batch_runner=runner, control=ctrl, log=lambda *a: None,
                )
            except Exception as e:
                box["err"] = e

        thr = threading.Thread(target=work)
        thr.start()
        t0 = time.time()
        while len(calls) < 1 and time.time() - t0 < 5:
            time.sleep(0.02)
        time.sleep(0.35)
        self.assertEqual(calls, [1])
        state["pause"] = False
        ctrl.wake()
        thr.join(5)
        self.assertFalse(thr.is_alive())
        self.assertNotIn("err", box)
        self.assertEqual(calls, [1, 1])
        self.assertEqual(len(box["recs"]), 2)

        state["cancel"] = False
        calls.clear()
        # стоп после первой страницы другой главы-папки: тот же кеш, те же файлы с нуля не нужны
        state["cancel"] = True
        # уже обе готовы — повтор не зовёт движок
        recs, calls3 = self._run(["a.png", "b.png"], chunk=1, calls=[])
        self.assertEqual(calls3, [])
        self.assertTrue(all((r.get("cache") or {}).get("index") == "hit" for r in recs))

    def test_stop_keeps_finished_page(self):
        calls = []
        state = {"cancel": False}
        ctrl = RunControl(lambda: state["cancel"], lambda: False)

        def runner(inputs, cfg, tile, on_ready, cancelled):
            calls.append(1)
            for i, src in enumerate(inputs):
                on_ready(i, _resize(src, int(cfg["scale"])))
            state["cancel"] = True
            return {"backend": "local", "tile": tile, "wall_s": 0.01}

        cfg, preset = self.live.cfg(2, chunk=1)
        _page(self.src / "a.png", seed=7)
        _page(self.src / "b.png", seed=8)
        with self.assertRaises(RuntimeError) as ctx:
            pipeline.process_files(
                [self.src / "a.png", self.src / "b.png"], chapter="ch", preset=preset,
                live_config=cfg, batch_runner=runner, control=ctrl, log=lambda *a: None,
            )
        self.assertIn("отменено", str(ctx.exception))
        self.assertEqual(calls, [1])
        calls2 = []
        state["cancel"] = False
        recs = pipeline.process_files(
            [self.src / "a.png", self.src / "b.png"], chapter="ch", preset=preset,
            live_config=cfg, batch_runner=_runner_factory(calls2), control=RunControl(lambda: False, lambda: False),
            log=lambda *a: None,
        )
        self.assertEqual(len(calls2), 1)
        self.assertEqual(calls2[0]["n"], 1)
        self.assertEqual(calls2[0]["scale"], 2)
        hits = [r for r in recs if (r.get("cache") or {}).get("index") == "hit"]
        self.assertEqual(len(hits), 1)
        self.assertTrue(all(Path(r["final_path"]).is_file() for r in recs))

    def _assert_stop_result(self, exc, ready: int, total: int, names: list[str]):
        self.assertIn("отменено", str(exc))
        records = getattr(exc, "records", None)
        self.assertIsNotNone(records, "стоп выбросил отмену без списка записанных страниц")
        self.assertEqual(exc.done, ready)
        self.assertEqual(exc.total, total)
        self.assertEqual([Path(r["src"]).name for r in records], names)
        self.assertTrue(all(Path(r["final_path"]).is_file() for r in records))
        from print_layout.pipe_fast import stopped_summary
        res = stopped_summary(records, exc.done, exc.total, from_scratch=False)
        self.assertTrue(res["ok"])
        self.assertTrue(res["stopped"])
        self.assertNotIn("error", res)
        self.assertEqual(res["pages"], ready)
        self.assertEqual(res["total"], total)
        self.assertEqual([Path(r["src"]).name for r in res["items"]], names)
        self.assertEqual(
            res["message"],
            f"остановлено: готово {ready} из {total}, остальное — по «Продолжить»",
        )
        return res

    def test_stop_result_reports_written_pages(self):
        """Стоп посреди домашней обработки: итог — уже записанные страницы, не pages:0."""
        calls = []
        state = {"cancel": False}
        ctrl = RunControl(lambda: state["cancel"], lambda: False)

        def runner(inputs, cfg, tile, on_ready, cancelled):
            if calls:
                state["cancel"] = True
                raise RuntimeError("отменено")
            calls.append(len(inputs))
            for i, src in enumerate(inputs):
                on_ready(i, _resize(src, int(cfg["scale"])))
            return {"backend": "local", "tile": tile, "wall_s": 0.01}

        cfg, preset = self.live.cfg(2, chunk=1)
        for i, name in enumerate(("a.png", "b.png", "c.png")):
            _page(self.src / name, seed=11 + i)
        with self.assertRaises(RuntimeError) as ctx:
            pipeline.process_files(
                [self.src / "a.png", self.src / "b.png", self.src / "c.png"],
                chapter="ch", preset=preset, live_config=cfg, batch_runner=runner,
                control=ctrl, log=lambda *a: None,
            )
        res = self._assert_stop_result(ctx.exception, 1, 3, ["a.png"])
        from print_layout import server
        from print_layout.pipe_fast import PipeStopped
        saved_jobs, saved_proc = dict(server.JOBS), dict(server.PROCESS_JOBS)
        real_pages, real_pf, real_ps = server.proc_pages, pipeline.process_files, pipeline.pages_status
        files = [self.src / n for n in ("a.png", "b.png", "c.png")]

        def raise_stop(*_a, **_k):
            raise PipeStopped(ctx.exception.records, ctx.exception.done, ctx.exception.total)

        server.JOBS.clear()
        server.PROCESS_JOBS.clear()
        server.proc_pages = lambda name: (name, files)
        pipeline.pages_status = lambda files, **_k: {"ok": True, "total": len(list(files)), "done": 0}
        pipeline.process_files = raise_stop
        try:
            started = server.proc_start(["ch"])
            jid = started["job"]
            t1 = time.time()
            job = server.JOBS[jid]
            while job.get("state") != "done" and time.time() - t1 < 5:
                time.sleep(0.02)
                job = server.JOBS[jid]
            got = job.get("result") or {}
            self.assertEqual(got.get("pages"), 1)
            self.assertEqual(got.get("total"), 3)
            self.assertEqual([Path(r["src"]).name for r in got.get("items") or []], ["a.png"])
            self.assertNotIn("error", got)
            self.assertEqual(got.get("message"), res["message"])
            self.assertTrue(got.get("ok"))
            shown = [j for j in server.progress_payload()["jobs"] if j.get("id") == jid]
            self.assertEqual(len(shown), 1)
            self.assertEqual(shown[0]["result"]["pages"], 1)
            self.assertEqual(Path(shown[0]["result"]["items"][0]["src"]).name, "a.png")
            self.assertIn("готово 1 из 3", shown[0]["result"]["message"])
            json.dumps(shown[0]["result"])
            st = server.proc_status(["ch"])["items"]["ch"]
            self.assertTrue(st.get("stopped"))
            self.assertEqual(st.get("message"), res["message"])
            self.assertNotIn("error", st)
        finally:
            pipeline.process_files = real_pf
            pipeline.pages_status = real_ps
            server.proc_pages = real_pages
            server.JOBS.clear()
            server.JOBS.update(saved_jobs)
            server.PROCESS_JOBS.clear()
            server.PROCESS_JOBS.update(saved_proc)

    def test_pause_then_stop_result_reports_written_pages(self):
        """Пауза, затем стоп: в итоге только страницы, которые уже записаны."""
        calls = []
        state = {"pause": False, "cancel": False}
        ctrl = RunControl(lambda: state["cancel"], lambda: state["pause"])

        def runner(inputs, cfg, tile, on_ready, cancelled):
            calls.append(len(inputs))
            for i, src in enumerate(inputs):
                on_ready(i, _resize(src, int(cfg["scale"])))
            if len(calls) == 1:
                state["pause"] = True
            return {"backend": "local", "tile": tile, "wall_s": 0.01}

        cfg, preset = self.live.cfg(2, chunk=1)
        _page(self.src / "a.png", seed=21)
        _page(self.src / "b.png", seed=22)
        box = {}

        def work():
            try:
                pipeline.process_files(
                    [self.src / "a.png", self.src / "b.png"], chapter="ch", preset=preset,
                    live_config=cfg, batch_runner=runner, control=ctrl, log=lambda *a: None,
                )
            except Exception as e:
                box["err"] = e

        thr = threading.Thread(target=work)
        thr.start()
        t0 = time.time()
        while len(calls) < 1 and time.time() - t0 < 5:
            time.sleep(0.02)
        time.sleep(0.35)
        self.assertEqual(calls, [1])
        state["cancel"] = True
        state["pause"] = False
        ctrl.wake()
        thr.join(5)
        self.assertFalse(thr.is_alive())
        self._assert_stop_result(box["err"], 1, 2, ["a.png"])

    def test_stage_board_reaches_done(self):
        class Prog:
            def __init__(self):
                self.rows = []
                self.calls = []

            def __call__(self, stage, done, total):
                self.calls.append((stage, done, total))

            def stages(self, rows):
                self.rows.append(rows)

        prog = Prog()
        self._run(["a.png", "b.png"], prog=prog, from_scratch=True)
        self.assertTrue(prog.calls)
        self.assertEqual(prog.calls[0][0], "pipeline")
        self.assertEqual(prog.calls[-1][1], 2)
        last = prog.rows[-1]
        self.assertEqual([r["label"] for r in last], ["1. Сглаживание", "2. Апскейл", "3. Кривая"])
        self.assertTrue(all(r["state"] == "done" and r["done"] == 2 and r["total"] == 2 for r in last))
        self.assertTrue(any(r["state"] == "wait" for r in prog.rows[0]))


class BatchEngineTests(unittest.TestCase):
    def test_one_process_for_the_folder(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            exe = tmp / "realesrgan-ncnn-vulkan.exe"
            models = tmp / "models"
            models.mkdir()
            exe.write_bytes(b"")
            (models / "realesr-animevideov3-x2.param").write_bytes(b"")
            (models / "realesr-animevideov3-x2.bin").write_bytes(b"")
            inputs = []
            for i in range(3):
                p = tmp / f"{i}.png"
                Image.new("RGB", (8, 10), (i * 20, i * 20, i * 20)).save(p)
                inputs.append(p)
            cmds = []

            class Proc:
                def __init__(self, cmd, **_kw):
                    self.cmd = cmd
                    self.returncode = None
                    cmds.append(cmd)

                def poll(self):
                    if self.returncode is None:
                        out = Path(self.cmd[self.cmd.index("-o") + 1])
                        inn = Path(self.cmd[self.cmd.index("-i") + 1])
                        scale = int(self.cmd[self.cmd.index("-s") + 1])
                        for src in inn.glob("*.png"):
                            im = Image.open(src).resize((8 * scale, 10 * scale), Image.NEAREST)
                            im.save(out / src.name)
                        self.returncode = 0
                    return self.returncode

                def terminate(self):
                    self.returncode = -15

                def kill(self):
                    self.returncode = -9

                def wait(self, timeout=None):
                    return self.returncode

            old = pipeline.subprocess.Popen
            pipeline.subprocess.Popen = Proc
            ready = []
            try:
                info = pipeline.run_engine_batch(
                    inputs,
                    {"exe": str(exe), "models": str(models), "model": "realesr-animevideov3-x2",
                     "scale": 2, "backend": "local"},
                    0,
                    on_ready=lambda i, im: ready.append((i, im.size)),
                )
            finally:
                pipeline.subprocess.Popen = old
            self.assertEqual(len(cmds), 1)
            cmd = cmds[0]
            self.assertEqual(cmd[cmd.index("-s") + 1], "2")
            self.assertEqual(cmd[cmd.index("-n") + 1], "realesr-animevideov3-x2")
            self.assertEqual(sorted(i for i, _sz in ready), [0, 1, 2])
            self.assertTrue(all(sz == (16, 20) for _i, sz in ready))
            self.assertEqual(info["count"], 3)
            self.assertEqual(info["backend"], "local")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
