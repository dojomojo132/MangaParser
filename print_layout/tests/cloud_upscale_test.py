"""Облачный апскейл: переключатель не трогает локальный ncnn, Modal подменяется двойником.

    python print_layout/tests/cloud_upscale_test.py
    python -m unittest print_layout.tests.cloud_upscale_test

В сеть и в Modal не ходит. Токены не читает.
"""
from __future__ import annotations

import hashlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

from print_layout import cloud_upscale as cloud  # noqa: E402
from print_layout import pipeline  # noqa: E402
from print_layout import upscale  # noqa: E402


def _png(w: int, h: int, color: int = 180) -> bytes:
    im = Image.new("L", (w, h), color)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


class FakeFn:
    """Двойник modal.Function: remote и starmap, без сети."""

    def __init__(self, scale: int = 2, bad: set | None = None, wrong_size: set | None = None):
        self.scale = scale
        self.bad = bad or set()
        self.wrong_size = wrong_size or set()
        self.batches: list[list] = []

    def _rec(self, image_bytes: bytes, model: str, filename: str):
        if filename in self.bad:
            raise RuntimeError("fail MODAL_TOKEN_SECRET=supersecretvalue page")
        im = Image.open(io.BytesIO(image_bytes))
        w, h = im.size
        sc = self.scale
        ow, oh = (w + 1, h + 1) if filename in self.wrong_size else (w * sc, h * sc)
        png = _png(ow, oh, 20)
        return {
            "png": png, "scale": sc, "src_size": [w, h], "out_size": [ow, oh],
            "seconds": 0.2, "model": model, "filename": filename, "gpu": "L4",
        }

    def remote(self, image_bytes, model, filename, *rest):
        self.batches.append([(image_bytes, model, filename, *rest)])
        return self._rec(image_bytes, model, filename)

    def starmap(self, args, return_exceptions=True):
        self.batches.append(list(args))
        out = []
        for item in args:
            image_bytes, model, filename = item[:3]
            try:
                out.append(self._rec(image_bytes, model, filename))
            except Exception as e:
                if return_exceptions:
                    out.append(e)
                else:
                    raise
        return out


class CanonicalTest(unittest.TestCase):
    def test_aliases_and_native_scale(self):
        self.assertEqual(cloud.canonical_model("MangaJaNai-2x"), ("MangaJaNai-2x", 2))
        self.assertEqual(cloud.canonical_model("eula"), ("4x_eula_digimanga_bw_v1", 4))
        self.assertEqual(cloud.canonical_model("realesr-animevideov3-x4"), ("realesr-animevideov3", 4))
        self.assertEqual(cloud.canonical_model("mangascale"), ("2x-MangaScaleV3", 2))

    def test_x2_anime_is_not_the_4x_cloud_model(self):
        with self.assertRaises(ValueError):
            cloud.canonical_model("realesr-animevideov3-x2")
        with self.assertRaises(ValueError):
            cloud.canonical_model("realesrgan-x4plus")

    def test_secret_is_stripped(self):
        text = cloud.public_error(RuntimeError("MODAL_TOKEN_SECRET=supersecretvalue boom"))
        self.assertNotIn("supersecretvalue", text)
        self.assertIn("MODAL_TOKEN_SECRET", text)


class DirectoryTest(unittest.TestCase):
    def test_starmap_writes_exact_scale_and_skips_one_bad_page(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            src, dst = tmp / "in", tmp / "out"
            src.mkdir()
            (src / "00000.png").write_bytes(_png(8, 10))
            (src / "00001.png").write_bytes(_png(6, 6))
            fake = FakeFn(scale=2, bad={"00001.png"})
            info = cloud.upscale_directory(src, dst, "MangaJaNai-2x", caller=fake)
            self.assertEqual(info["ok"], 1)
            self.assertEqual(info["failed"], 1)
            self.assertTrue((dst / "00000.png").is_file())
            self.assertFalse((dst / "00001.png").exists())
            with Image.open(dst / "00000.png") as im:
                self.assertEqual(im.size, (16, 20))
            self.assertNotIn("supersecretvalue", " ".join(info["errors"]))
            self.assertEqual(len(fake.batches[0][0]), 3)  # tile сервера, локальный авто-тайл не передаём
        finally:
            shutil.rmtree(tmp)

    def test_explicit_tile_is_positional(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            src = tmp / "in"
            src.mkdir()
            (src / "a.png").write_bytes(_png(4, 4))
            fake = FakeFn(scale=2)
            cloud.upscale_directory(src, tmp / "out", "MangaJaNai-2x", tile=128, caller=fake)
            self.assertEqual(fake.batches[0][0][3], 128)
        finally:
            shutil.rmtree(tmp)

    def test_wrong_size_is_not_written(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            src = tmp / "in"
            src.mkdir()
            (src / "a.png").write_bytes(_png(5, 5))
            info = cloud.upscale_directory(src, tmp / "out", "MangaJaNai-2x",
                                           caller=FakeFn(scale=2, wrong_size={"a.png"}))
            self.assertEqual(info["ok"], 0)
            self.assertEqual(info["failed"], 1)
            self.assertFalse((tmp / "out" / "a.png").exists())
        finally:
            shutil.rmtree(tmp)


class SwitchTest(unittest.TestCase):
    def test_local_fingerprint_unchanged(self):
        c = {"model": "realesr-animevideov3-x2", "factor": 1.5, "min_dpi": 400, "quality": 95}
        old = f"{c['model']}|{c['factor']}|400|95|{upscale.NATIVE_SCALE}"
        expect = hashlib.sha1(old.encode("utf-8")).hexdigest()[:8]
        self.assertEqual(upscale.cfg_fp(c, "up15"), expect)
        self.assertEqual(upscale.cfg_fp({**c, "backend": "local", "cloud_model": "MangaJaNai-2x"}, "up15"), expect)
        self.assertNotEqual(upscale.cfg_fp({**c, "backend": "cloud", "cloud_model": "MangaJaNai-2x"}, "up15"), expect)

    def test_local_page_hash_unchanged(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            p = tmp / "a.png"
            p.write_bytes(_png(3, 3))
            c = {"model": "m", "factor": 1.5, "min_dpi": 400, "quality": 95}
            h = hashlib.sha1()
            h.update(f"{c['model']}|{c['factor']}|400|95|{upscale.NATIVE_SCALE}|".encode("utf-8"))
            h.update(p.read_bytes())
            self.assertEqual(upscale.page_hash(p, c, "up15"), h.hexdigest())
            self.assertEqual(upscale.page_hash(p, {**c, "backend": "local"}, "up15"), h.hexdigest())
            self.assertNotEqual(upscale.page_hash(p, {**c, "backend": "cloud"}, "up15"), h.hexdigest())
        finally:
            shutil.rmtree(tmp)

    def test_engine_problem_cloud_does_not_ask_for_local_exe(self):
        c = dict(upscale.DEFAULTS)
        c["exe"] = r"Z:\no\such\realesrgan.exe"
        c["backend"] = "local"
        self.assertIn("не найден движок", upscale.engine_problem(c) or "")
        c["backend"] = "cloud"
        c["cloud_model"] = "MangaJaNai-2x"
        msg = upscale.engine_problem(c) or ""
        self.assertNotIn("не найден движок", msg)
        self.assertNotRegex(msg, r"[A-Za-z0-9_\-]{24,}")  # имена переменных можно, значения токенов нельзя

    def test_chapter_engine_uses_starmap_not_the_auto_tile(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            src, dst = tmp / "in", tmp / "out"
            src.mkdir()
            (src / "00000.png").write_bytes(_png(9, 7))
            fake = FakeFn(scale=2)
            c = {"backend": "cloud", "cloud_model": "MangaJaNai-2x", "tile": 0, "_cloud_fn": fake}
            upscale._run_engine(c, src, dst, lambda *_: None, lambda: False, lambda *_: None, tile=400)
            with Image.open(dst / "00000.png") as im:
                self.assertEqual(im.size, (18, 14))
            self.assertEqual(len(fake.batches[0][0]), 3)
        finally:
            shutil.rmtree(tmp)

    def test_pipeline_cloud_does_not_need_exe(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            src, dst = tmp / "in.png", tmp / "out.png"
            src.write_bytes(_png(5, 8))
            fake = FakeFn(scale=4)
            info = pipeline.run_engine(
                src, dst,
                {"backend": "cloud", "model": "realesr-animevideov3-x4", "scale": 4, "tile": 0,
                 "_cloud_fn": fake},
                tile=400,
            )
            self.assertEqual(info["backend"], "cloud")
            self.assertEqual(info["model"], "realesr-animevideov3")
            self.assertEqual(info["scale"], 4)
            with Image.open(dst) as im:
                self.assertEqual(im.size, (20, 32))
            self.assertEqual(len(fake.batches[0][0]), 3)
            with self.assertRaises(FileNotFoundError):
                pipeline.run_engine(src, dst, {"exe": r"Z:\missing.exe", "models": r"Z:\m",
                                               "model": "realesr-animevideov3-x4", "scale": 4}, 0)
        finally:
            shutil.rmtree(tmp)

    def test_resolve_keeps_local_model_and_maps_cloud(self):
        local = pipeline.resolve_upscale_cfg(
            {"model": "realesr-animevideov3-x4", "scale": 4},
            {"upscale": {"backend": "cloud", "cloud_model": "MangaJaNai-2x"}},
        )
        # пустой backend шага наследует панель; модель шага мапится, панельная cloud_model её не затирает
        self.assertEqual(local["backend"], "cloud")
        self.assertEqual(local["model"], "realesr-animevideov3")
        self.assertEqual(local["scale"], 4)
        forced = pipeline.resolve_upscale_cfg(
            {"model": "realesr-animevideov3-x4", "scale": 4, "backend": "local"},
            {"upscale": {"backend": "cloud"}},
        )
        self.assertEqual(forced["backend"], "local")
        self.assertEqual(forced["model"], "realesr-animevideov3-x4")
        self.assertEqual(forced["scale"], 4)
        picked = pipeline.resolve_upscale_cfg(
            {"model": "realesrgan-x4plus", "scale": 4, "cloud_model": "eula"},
            {"upscale": {"backend": "cloud"}},
        )
        self.assertEqual(picked["model"], "4x_eula_digimanga_bw_v1")
        self.assertEqual(picked["scale"], 4)
        with self.assertRaises(ValueError):
            pipeline.resolve_upscale_cfg(
                {"model": "realesr-animevideov3-x2", "scale": 2},
                {"upscale": {"backend": "cloud"}},
            )

    def test_pipeline_fingerprint_stable_until_cloud(self):
        preset = {"split_spreads": True, "steps": pipeline.samsung_steps()}
        a = pipeline.page_steps_fp(preset, None)
        b = pipeline.page_steps_fp(preset, {"upscale": {"backend": "local", "exe": r"D:\other.exe"}})
        c = pipeline.page_steps_fp(preset, {"upscale": {"backend": "cloud"}})
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)

    def test_cloud_pool_follows_the_switch(self):
        cfg = {"upscale": {"backend": "local"}, "pipeline": {"active_preset": "samsung-laser", "presets": {}}}
        self.assertFalse(pipeline._cloud_pool(cfg, "samsung-laser"))
        cfg["upscale"]["backend"] = "cloud"
        self.assertTrue(pipeline._cloud_pool(cfg, "samsung-laser"))

    def test_save_settings_roundtrip_does_not_touch_the_real_config(self):
        tmp = Path(tempfile.mkdtemp())
        cfgp = tmp / "config.json"
        cfgp.write_text(json.dumps({"keep": 1}), encoding="utf-8")
        orig = upscale._cfg_path
        upscale._cfg_path = lambda: cfgp
        upscale._CFG_CACHE.clear()
        try:
            got = upscale.save_settings({"backend": "modal", "cloud_model": "eula"})
            self.assertEqual(got["backend"], "cloud")
            self.assertEqual(got["cloud_model"], "4x_eula_digimanga_bw_v1")
            self.assertEqual(got["model"], upscale.DEFAULTS["model"])
            data = json.loads(cfgp.read_text(encoding="utf-8"))
            self.assertEqual(data["keep"], 1)
            self.assertEqual(data["upscale"]["backend"], "cloud")
            with self.assertRaises(ValueError):
                upscale.save_settings({"backend": "nope"})
            data = json.loads(cfgp.read_text(encoding="utf-8"))
            self.assertEqual(data["upscale"]["backend"], "cloud")
            back = upscale.save_settings({"backend": "local"})
            self.assertEqual(back["backend"], "local")
        finally:
            upscale._cfg_path = orig
            upscale._CFG_CACHE.clear()
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
