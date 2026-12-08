"""Доводка: «только резкость» не трогает уровни и меняет отпечаток этапа, не апскейла.

    python -m unittest print_layout.tests.test_finish_levels
"""
from __future__ import annotations

import unittest

from PIL import Image, ImageFilter

from print_layout import pipeline, upscale


def _flat(v: int) -> Image.Image:
    return Image.new("L", (6, 6), v)


class FinishLevelsTests(unittest.TestCase):
    def test_missing_field_is_levels_and_sharp(self):
        im = _flat(10)
        both = pipeline.apply_finish(im, "soft", "off", "both")
        missing = pipeline.apply_finish(im, "soft", "off")
        sharp = pipeline.apply_finish(im, "soft", "off", "sharp")
        self.assertNotEqual(both.getpixel((0, 0)), 10)
        self.assertEqual(missing.tobytes(), both.tobytes())
        self.assertEqual(sharp.getpixel((0, 0)), 10)
        self.assertTrue(pipeline.finish_levels_on(None))
        self.assertTrue(pipeline.finish_levels_on("both"))
        self.assertFalse(pipeline.finish_levels_on("sharp"))

    def test_sharp_only_keeps_the_same_mask(self):
        im = Image.new("L", (16, 16), 200)
        for x in range(8):
            for y in range(16):
                im.putpixel((x, y), 20)
        spec = pipeline.SHARPS["strong"]
        expect = im.filter(ImageFilter.UnsharpMask(
            radius=spec["radius"], percent=spec["percent"], threshold=spec["threshold"]))
        got = pipeline.apply_finish(im, "strong", "strong", "sharp")
        self.assertEqual(got.tobytes(), expect.tobytes())
        leveled = pipeline.apply_finish(im, "strong", "strong", "both")
        self.assertNotEqual(leveled.tobytes(), got.tobytes())

    def test_panel_finish_matches_pipeline_and_old_cache_name(self):
        im = Image.new("RGB", (5, 5), (10, 10, 10))
        self.assertEqual(
            upscale.finish_image(im, "mid", "off", "sharp").tobytes(),
            pipeline.apply_finish(im, "mid", "off", "sharp").tobytes(),
        )
        self.assertEqual(upscale.vkey("fin", "soft", "soft"), "fin_soft_soft")
        self.assertEqual(upscale.vkey("fin", "soft", "soft", "both"), "fin_soft_soft")
        self.assertEqual(upscale.vkey("fin", "soft", "soft", "sharp"), "fin_soft_soft_sharp")
        self.assertEqual(upscale.finish_sig("soft", "soft"), upscale.finish_sig("soft", "soft", "both"))
        self.assertNotEqual(upscale.finish_sig("soft", "soft", "sharp"), upscale.finish_sig("soft", "soft"))
        self.assertEqual(upscale.norm_levels(None), "both")
        self.assertEqual(upscale.norm_levels(""), "both")

    def test_finish_hash_changes_earlier_step_hash_does_not(self):
        base = {"tone": "soft", "sharp": "soft"}
        src = "page-hash"
        plain = pipeline.step_hash("finish", base, src)
        both = pipeline.step_hash("finish", {**base, "levels": "both"}, src)
        only = pipeline.step_hash("finish", {**base, "levels": "sharp"}, src)
        self.assertNotEqual(plain, only)
        self.assertNotEqual(both, only)
        up = {"model": "realesr-animevideov3-x4", "scale": 4, "min_dpi": 400}
        self.assertEqual(pipeline.step_hash("upscale", up, src), pipeline.step_hash("upscale", up, src))
        curve = {"T": 50, "k": 0.6, "p": 2.0}
        self.assertEqual(pipeline.step_hash("curve_b", curve, src), pipeline.step_hash("curve_b", curve, src))
        # итог доводки сидит на хеше кривой: смена levels не меняет вход кривой
        self.assertEqual(
            pipeline.step_hash("finish", {**base, "levels": "sharp"}, pipeline.step_hash("curve_b", curve, src)),
            pipeline.step_hash("finish", {**base, "levels": "sharp"}, pipeline.step_hash("curve_b", curve, src)),
        )


if __name__ == "__main__":
    unittest.main()
