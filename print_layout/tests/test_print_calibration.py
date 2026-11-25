"""Калибровка листа ML-2015: сдвиг по X и масштаб по Y с якорем.

    python -m unittest print_layout.tests.test_print_calibration
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from print_layout import duplex, fscache, print_calibration as cal, site_requests


def _marks(im: Image.Image, value: int) -> list[tuple[int, int]]:
    w, h = im.size
    return [(x, y) for y in range(h) for x in range(w) if im.getpixel((x, y)) == value]


class AffineTests(unittest.TestCase):
    def test_front_and_back_match_formula_at_600(self):
        s = 277 / 281
        y0 = 236
        front = cal.affine("front", profile=cal.DEFAULT_NAME, dpi=600)
        back = cal.affine("back", profile=cal.DEFAULT_NAME, dpi=600)
        self.assertEqual(front[:4], (1.0, 0.0, -21.0, 0.0))
        self.assertAlmostEqual(front[4], 1 / s)
        self.assertAlmostEqual(front[5], y0 - y0 / s)
        self.assertEqual(back[2], -3.0)
        self.assertAlmostEqual(back[4], front[4])
        self.assertAlmostEqual(back[5], front[5])

    def test_other_dpi_scales_shift_and_anchor_not_ratio(self):
        s = 277 / 281
        y0 = 236 * 300 / 600
        front = cal.affine("front", profile=cal.DEFAULT_NAME, dpi=300)
        self.assertAlmostEqual(front[2], -21 * 0.5)
        self.assertAlmostEqual(front[4], 1 / s)
        self.assertAlmostEqual(front[5], y0 - y0 / s)

    def test_none_has_no_affine(self):
        self.assertIsNone(cal.affine("front", profile="none", dpi=600))
        self.assertIsNone(cal.affine("back", profile="none", dpi=600))


class MarkTests(unittest.TestCase):
    def _sheet(self) -> tuple[Image.Image, list[tuple[int, int]]]:
        im = Image.new("L", (160, 500), 255)
        marks = [(30, 100), (40, 236), (50, 10), (60, 350)]
        for i, (x, y) in enumerate(marks):
            im.putpixel((x, y), 20 + i)
        return im, marks

    def _check(self, out: Image.Image, marks, shift: float, dpi: float = 600):
        s = 277 / 281
        y0 = 236 * dpi / 600
        shift = shift * dpi / 600
        for i, (x, y) in enumerate(marks):
            hits = _marks(out, 20 + i)
            self.assertEqual(len(hits), 1, hits)
            fx = x + shift
            fy = y0 + (y - y0) * s
            self.assertEqual(hits[0], (int(round(fx)), int(round(fy))))

    def test_front_and_back_marks_follow_formula(self):
        im, marks = self._sheet()
        front = cal.apply_sheet(im, "front", profile=cal.DEFAULT_NAME, dpi=600)
        back = cal.apply_sheet(im, "back", profile=cal.DEFAULT_NAME, dpi=600)
        self._check(front, marks, 21)
        self._check(back, marks, 3)
        # якорь не сдвигается по Y ни на лице, ни на обороте
        self.assertEqual(_marks(front, 21), [(40 + 21, 236)])
        self.assertEqual(_marks(back, 21), [(40 + 3, 236)])

    def test_none_leaves_pixels(self):
        im, _marks_xy = self._sheet()
        out = cal.apply_sheet(im, "front", profile="none", dpi=600)
        self.assertIs(out, im)
        self.assertEqual(out.tobytes(), im.tobytes())

    def test_fill_is_white_where_source_leaves_the_frame(self):
        im = Image.new("L", (30, 40), 0)
        out = cal.apply_sheet(im, "front", profile=cal.DEFAULT_NAME, dpi=600)
        # сдвиг +21: левые 21 колонки за краем листа — белые, остальное ещё чёрное
        self.assertTrue(all(out.getpixel((x, y)) == 255 for y in range(out.height) for x in range(21)))
        self.assertTrue(any(out.getpixel((x, y)) == 0 for y in range(out.height) for x in range(21, out.width)))


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Path(self.tmp.name) / "config.json"
        self.cfg.write_text(json.dumps({
            "print": {"quality": "high", "mono": True, "offset_mm": {"x": 1.0, "y": 0.0}, "back_order": "reverse",
                      "note": "не стирать"},
            "pipeline": {"backend": "local"},
        }, ensure_ascii=False), encoding="utf-8")
        self.old = site_requests.CONFIG
        site_requests.CONFIG = self.cfg
        fscache.clear()

    def tearDown(self):
        site_requests.CONFIG = self.old
        fscache.clear()
        self.tmp.cleanup()

    def _disk(self) -> dict:
        fscache.invalidate(self.cfg)
        return json.loads(self.cfg.read_text(encoding="utf-8-sig"))

    def test_default_name_and_none_roundtrip(self):
        self.assertEqual(cal.selected_name(duplex.settings()), cal.DEFAULT_NAME)
        duplex.save_settings({"calibration": "none"})
        disk = self._disk()
        self.assertEqual(disk["print"]["calibration"], "none")
        self.assertEqual(disk["print"]["offset_mm"], {"x": 1.0, "y": 0.0})
        self.assertEqual(disk["print"]["back_order"], "reverse")
        self.assertEqual(disk["print"]["note"], "не стирать")
        self.assertEqual(disk["pipeline"]["backend"], "local")
        im = Image.new("L", (8, 8), 10)
        self.assertIs(cal.apply_sheet(im, "back"), im)
        duplex.save_settings({"quality": "standard"})
        self.assertEqual(self._disk()["print"]["calibration"], "none")
        duplex.save_settings({"calibration": cal.DEFAULT_NAME})
        self.assertEqual(duplex.settings()["calibration"], cal.DEFAULT_NAME)
        with self.assertRaises(ValueError):
            duplex.save_settings({"calibration": "нет такого"})


if __name__ == "__main__":
    unittest.main()
