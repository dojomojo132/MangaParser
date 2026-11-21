"""Геометрия обложки на двух листах под переплётный картон.

    python print_layout/tests/test_cover_case.py
    python -m unittest print_layout.tests.test_cover_case

Ничего не печатает: размеры зон, положение меток, стыковка листов в исходную развёртку.
"""
from __future__ import annotations

import math
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

from print_layout import cover_case as C  # noqa: E402


def seg(g, name):
    return next(s for s in g["segments"] if s["name"] == name)


def sheet(g, n):
    return next(s for s in g["sheets"] if s["n"] == n)


class GeometryTests(unittest.TestCase):
    def test_defaults_and_zone_sizes(self):
        g = C.geometry(140, 140, 200, 8)
        self.assertEqual(g["sheet"], "A4")
        self.assertEqual(g["flap_style"], "overlap")
        self.assertEqual(g["split"], "front_spine")
        self.assertAlmostEqual(g["hinge_mm"], 7)
        self.assertAlmostEqual(g["turn_mm"], 15)
        self.assertAlmostEqual(g["flap_mm"], 10)
        self.assertAlmostEqual(g["bleed_mm"], 3)
        self.assertAlmostEqual(g["kant_mm"], 3)
        self.assertAlmostEqual(g["board_thick_mm"], 2)
        self.assertAlmostEqual(g["printer_margin_mm"], 5)
        self.assertAlmostEqual(g["board"]["front_w"], 143)  # блок + кант с переднего обреза
        self.assertAlmostEqual(g["board"]["back_w"], 143)
        self.assertAlmostEqual(g["board"]["h"], 206)  # блок + кант сверху и снизу
        self.assertAlmostEqual(g["cut"]["w"], 338)
        self.assertAlmostEqual(g["cut"]["h"], 236)
        self.assertAlmostEqual(sum(s["w"] for s in g["segments"]), g["cut"]["w"])
        # картон внутри загибов: две крышки, два шарнира, корешок
        inner = g["board"]["back_w"] + g["hinge_mm"] + g["spine_mm"] + g["hinge_mm"] + g["board"]["front_w"]
        self.assertAlmostEqual(inner, g["cut"]["w"] - 2 * g["turn_mm"])
        self.assertAlmostEqual(g["board"]["h"], g["cut"]["h"] - 2 * g["turn_mm"])
        order = [s["name"] for s in g["segments"]]
        self.assertEqual(order, [
            "turn_back", "board_back", "hinge_back", "spine", "hinge_front", "board_front", "turn_front"])
        self.assertAlmostEqual(seg(g, "spine")["w"], 8)
        self.assertAlmostEqual(seg(g, "hinge_back")["w"], 7)
        self.assertAlmostEqual(seg(g, "turn_front")["w"], 15)
        self.assertEqual(g["sheet_format"]["orientation"], "portrait")
        self.assertEqual(g["warnings"], [])

    def test_split_front_spine_overlap_is_the_flap(self):
        g = C.geometry(140, 140, 200, 8)
        s1, s2 = sheet(g, 1), sheet(g, 2)
        self.assertEqual(s1["role"], "front_spine")
        self.assertEqual(s2["role"], "back")
        self.assertAlmostEqual(min(s1["x0"], s2["x0"]), 0)
        self.assertAlmostEqual(max(s1["x1"], s2["x1"]), g["cut"]["w"])
        ov0, ov1 = max(s1["x0"], s2["x0"]), min(s1["x1"], s2["x1"])
        self.assertAlmostEqual(ov1 - ov0, g["flap_mm"])
        self.assertEqual(g["overlap"], {"x0": ov0, "x1": ov1})
        # стык — граница корешка и шарнира оборота; клапан уходит на оборот
        self.assertAlmostEqual(ov1, seg(g, "spine")["x0"])
        self.assertLess(ov0, seg(g, "hinge_back")["x1"])
        # корешок целиком на листе 1, вне зоны нахлёста
        self.assertGreaterEqual(seg(g, "spine")["x0"], ov1 - 1e-6)
        self.assertLessEqual(seg(g, "spine")["x1"], s1["x1"] + 1e-6)

    def test_rtl_front_is_on_the_left_sheet(self):
        g = C.geometry(140, 140, 200, 8, rtl=True)
        self.assertEqual(g["segments"][0]["name"], "turn_front")
        s1 = sheet(g, 1)
        self.assertAlmostEqual(s1["x0"], 0)
        self.assertEqual(s1["role"], "front_spine")
        self.assertGreater(sheet(g, 2)["x0"], 0)
        ov = g["overlap"]
        self.assertAlmostEqual(ov["x1"] - ov["x0"], 10)
        self.assertAlmostEqual(ov["x0"], seg(g, "spine")["x1"])

    def test_asymmetric_boards(self):
        g = C.geometry(120, 150, 180, 6, kant_mm=4)
        self.assertAlmostEqual(g["board"]["front_w"], 124)
        self.assertAlmostEqual(g["board"]["back_w"], 154)
        self.assertAlmostEqual(g["board"]["h"], 188)
        self.assertAlmostEqual(sum(s["w"] for s in g["segments"]), g["cut"]["w"])

    def test_marks_positions_and_styles(self):
        g = C.geometry(140, 140, 200, 8)
        spine = seg(g, "spine")
        self.assertEqual(g["marks"]["spine_folds"], [spine["x0"], spine["x1"]])
        self.assertEqual(g["marks"]["turn_folds"]["h"], [g["turn_mm"], g["cut"]["h"] - g["turn_mm"]])
        self.assertEqual(g["marks"]["turn_folds"]["v"], [g["turn_mm"], g["cut"]["w"] - g["turn_mm"]])
        boards = {b["name"]: b for b in g["marks"]["boards"]}
        self.assertAlmostEqual(boards["front"]["x1"] - boards["front"]["x0"], g["board"]["front_w"])
        self.assertAlmostEqual(boards["back"]["y1"] - boards["back"]["y0"], g["board"]["h"])
        self.assertAlmostEqual(boards["spine"]["x0"], spine["x0"])
        # зазор шарнира между крышкой и корешком
        self.assertAlmostEqual(boards["spine"]["x0"] - boards["back"]["x1"], g["hinge_mm"])
        self.assertAlmostEqual(boards["front"]["x0"] - boards["spine"]["x1"], g["hinge_mm"])
        d = g["turn_mm"] - g["corner_gap_mm"] * math.sqrt(2)
        tl = next(c for c in g["marks"]["corners"] if c["corner"] == "tl")
        self.assertAlmostEqual(tl["x0"], 0)
        self.assertAlmostEqual(tl["y0"], d)
        self.assertAlmostEqual(tl["x1"], d)
        self.assertAlmostEqual(tl["y1"], 0)
        br = next(c for c in g["marks"]["corners"] if c["corner"] == "br")
        self.assertAlmostEqual(br["x0"], g["cut"]["w"] - d)
        self.assertAlmostEqual(br["y1"], g["cut"]["h"])
        styles = g["marks"]["styles"]
        self.assertIsNone(styles["cut"]["dash"])
        self.assertIsNone(styles["corner"]["dash"])
        self.assertNotEqual(styles["spine_fold"]["dash"], styles["turn_fold"]["dash"])
        self.assertNotEqual(styles["spine_fold"]["dash"], styles["board"]["dash"])
        self.assertTrue(styles["board"]["dash"][0] < styles["board"]["dash"][1])  # точки
        regs = g["marks"]["registration"]
        self.assertGreaterEqual(len(regs), 2)
        cx = (g["overlap"]["x0"] + g["overlap"]["x1"]) / 2
        for r in regs:
            self.assertAlmostEqual(r["x"], cx)
            for s in g["sheets"]:
                self.assertGreaterEqual(r["x"], s["x0"] - 1e-6)
                self.assertLessEqual(r["x"], s["x1"] + 1e-6)
        ys = sorted(r["y"] for r in regs if 0 <= r["y"] <= g["cut"]["h"])
        self.assertAlmostEqual(ys[0], g["turn_mm"] / 2)
        self.assertAlmostEqual(ys[-1], g["cut"]["h"] - g["turn_mm"] / 2)

    def test_width_warning_suggests_spine_on_the_other_sheet(self):
        g = C.geometry(140, 140, 200, 40)
        w = next(x for x in g["warnings"] if x["code"] == "width")
        self.assertEqual(w["suggest"], "back_spine")
        self.assertAlmostEqual(w["need_mm"], 221)
        self.assertAlmostEqual(w["have_mm"], 200)
        self.assertIn("221", w["text"])
        self.assertIn("200", w["text"])
        self.assertIn("корешок", w["text"].lower())

    def test_spine_on_back_sheet(self):
        g = C.geometry(140, 140, 200, 40, split="back_spine")
        s1, s2 = sheet(g, 1), sheet(g, 2)
        self.assertEqual(s1["role"], "front")
        self.assertEqual(s2["role"], "back_spine")
        spine = seg(g, "spine")
        self.assertLessEqual(spine["x1"], s2["x1"] + 1e-6)
        self.assertGreaterEqual(spine["x0"], s2["x0"] - 1e-6)
        # лицо вне нахлёста не содержит корешок
        self.assertGreaterEqual(seg(g, "board_front")["x0"], g["overlap"]["x1"] - 1e-6)
        self.assertAlmostEqual(g["overlap"]["x1"] - g["overlap"]["x0"], 10)
        # при таком корешке оборот+корешок тоже шире печатаемой ширины A4 — предупреждение с цифрами
        w = next(x for x in g["warnings"] if x["code"] == "width")
        self.assertAlmostEqual(w["need_mm"], 218)
        self.assertAlmostEqual(w["have_mm"], 200)
        self.assertIn("218", w["text"])

    def test_height_warning_with_numbers(self):
        g = C.geometry(140, 140, 270, 8)
        # крышка 276, загибы 30, вылет 6 → 312 мм против печатаемых 287
        w = next(x for x in g["warnings"] if x["code"] == "height")
        self.assertAlmostEqual(w["need_mm"], 312)
        self.assertAlmostEqual(w["have_mm"], 287)
        self.assertIn("312", w["text"])
        self.assertIn("287", w["text"])

    def test_legend_sits_in_the_sheet_margin(self):
        g = C.geometry(140, 140, 200, 8)
        for s in g["sheets"]:
            leg = s["legend_mm"]
            self.assertGreaterEqual(leg["y"], s["place_y"] + s["piece_h"] - 0.05)
            self.assertLessEqual(leg["y"] + leg["h"], g["sheet_format"]["h"] - g["printer_margin_mm"] + 0.2)
            self.assertIn("Лист", s["legend"][0])
            blob = " ".join(s["legend"])
            for word in ("рез", "сгиб", "загиб", "клапан", "совмещ"):
                self.assertIn(word, blob)


class RenderTests(unittest.TestCase):
    DPI = 25.4  # 1 px = 1 мм, границы зон целые

    def _panels(self, g):
        sc = C.Scale(self.DPI)
        fw, fh = sc(g["board"]["front_w"]), sc(g["board"]["h"])
        bw = sc(g["board"]["back_w"])
        sw = max(1, sc(g["spine_mm"]))
        front = Image.new("RGB", (fw, fh), (220, 30, 30))
        back = Image.new("RGB", (bw, fh), (30, 60, 200))
        spine = Image.new("RGB", (sw, fh), (20, 20, 20))
        return front, back, spine

    def test_overlap_stitch_rebuilds_the_spread(self):
        g = C.geometry(140, 140, 200, 8)
        front, back, spine = self._panels(g)
        out = C.render(front, back, spine, g, dpi=self.DPI, marks=False)
        joined = C.stitch(out["artwork"], g, self.DPI)
        spread = out["spread"]
        self.assertEqual(joined.size, spread.size)
        self.assertEqual(joined.tobytes(), spread.tobytes())

    def test_strip_flap_is_light_and_stitch_ignores_it(self):
        g = C.geometry(140, 140, 200, 8, flap_style="strip")
        front, back, spine = self._panels(g)
        out = C.render(front, back, spine, g, dpi=self.DPI, marks=False)
        joined = C.stitch(out["artwork"], g, self.DPI)
        self.assertEqual(joined.tobytes(), out["spread"].tobytes())
        sc = C.Scale(self.DPI)
        # на листе с клапаном зона нахлёста — светлая полоса, не картинка оборота
        flap_sheet = out["artwork"][0]
        px = flap_sheet.load()
        s1 = sheet(g, 1)
        # середина нахлёста в координатах листа
        x_mm = (g["overlap"]["x0"] + g["overlap"]["x1"]) / 2
        y_mm = g["cut"]["h"] / 2
        sx, sy = C.sheet_px(s1, g, x_mm, y_mm, self.DPI)
        self.assertEqual(px[sx, sy], C.FLAP_STRIP)
        # на листе оборота там же — цвет оборота
        s2 = sheet(g, 2)
        sx2, sy2 = C.sheet_px(s2, g, x_mm, y_mm, self.DPI)
        self.assertEqual(out["artwork"][1].getpixel((sx2, sy2)), (30, 60, 200))
        self.assertGreater(sc(1), 0)

    def test_marks_land_on_the_fold_and_registration(self):
        g = C.geometry(140, 140, 200, 8)
        front, back, spine = self._panels(g)
        out = C.render(front, back, spine, g, dpi=self.DPI, marks=True, face_folds=True)
        s1 = sheet(g, 1)
        im = out["sheets"][0]
        px = im.load()
        # загиб проходит по красному лицу: без метки пиксель красный, с меткой — тёмный
        front_b = next(b for b in g["marks"]["boards"] if b["name"] == "front")
        y = g["turn_mm"]
        dark = total = 0
        x = int(front_b["x0"]) + 2
        while x < int(front_b["x1"]) - 2:
            total += 1
            sx, sy = C.sheet_px(s1, g, x, y, self.DPI)
            if px[sx, sy][0] < 80:
                dark += 1
            x += 1
        self.assertGreater(dark, total * 0.3)
        reg = next(r for r in g["marks"]["registration"] if abs(r["y"] - g["turn_mm"] / 2) < 1e-6)
        for art, spec in zip(out["sheets"], g["sheets"]):
            sx, sy = C.sheet_px(spec, g, reg["x"], reg["y"], self.DPI)
            p = art.getpixel((sx, sy))
            self.assertLess(p[0], 50)
            self.assertLess(p[1], 50)
        # центр лицевой крышки не закрашен меткой
        front_b = next(b for b in g["marks"]["boards"] if b["name"] == "front")
        cx = (front_b["x0"] + front_b["x1"]) / 2
        cy = (front_b["y0"] + front_b["y1"]) / 2
        sx, sy = C.sheet_px(s1, g, cx, cy, self.DPI)
        self.assertEqual(im.getpixel((sx, sy)), (220, 30, 30))

    def test_face_folds_off_keeps_spine_and_clears_the_board(self):
        g = C.geometry(140, 140, 200, 8)
        front, back, spine = self._panels(g)
        out = C.render(front, back, spine, g, dpi=self.DPI, marks=True)
        s1 = sheet(g, 1)
        im = out["sheets"][0]
        front_b = next(b for b in g["marks"]["boards"] if b["name"] == "front")
        y = g["turn_mm"]
        dark = 0
        x = int(front_b["x0"]) + 2
        while x < int(front_b["x1"]) - 2:
            sx, sy = C.sheet_px(s1, g, x, y, self.DPI)
            if im.getpixel((sx, sy))[0] < 80:
                dark += 1
            x += 1
        self.assertEqual(dark, 0)
        # пунктир корешка остаётся
        spine_x = g["marks"]["spine_folds"][0]
        if s1["x0"] - 0.05 <= spine_x <= s1["x1"] + 0.05:
            hits = 0
            yy = g["turn_mm"] + 2
            while yy < g["cut"]["h"] - g["turn_mm"] - 2:
                sx, sy = C.sheet_px(s1, g, spine_x, yy, self.DPI)
                if im.getpixel((sx, sy))[0] < 40:
                    hits += 1
                yy += 1
            self.assertGreater(hits, 3)

    def test_pdf_two_pages_match_sheet(self):
        g = C.geometry(100, 100, 140, 6)
        front, back, spine = self._panels(g)
        out = C.render(front, back, spine, g, dpi=self.DPI, marks=True)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "case.pdf"
            C.write_pdf(path, out["sheets"], g)
            raw = path.read_bytes()
        # «/Type /Pages» содержит подстроку «/Type /Page», поэтому считаем с пробелом и MediaBox
        self.assertEqual(raw.count(b"/Type /Page "), 2)
        self.assertEqual(raw.count(b"/MediaBox [0 0 595.2756 841.8898]"), 2)

    def test_guide_image(self):
        g = C.geometry(140, 140, 200, 8)
        im = C.assembly_diagram(g)
        self.assertGreater(im.size[0], 600)
        self.assertGreater(im.size[1], 400)
        self.assertEqual(im.mode, "RGB")


class SettingsTests(unittest.TestCase):
    def test_clean_rejects_bad_values(self):
        self.assertEqual(C.clean_setting("cover_mode", "case"), "case")
        self.assertEqual(C.clean_setting("case_flap", "strip"), "strip")
        self.assertEqual(C.clean_setting("case_sheet", "A3"), "A3")
        self.assertIsNone(C.clean_setting("case_hinge_mm", ""))
        self.assertAlmostEqual(C.clean_setting("case_hinge_mm", 6.5), 6.5)
        with self.assertRaises(ValueError):
            C.clean_setting("cover_mode", "both")
        with self.assertRaises(ValueError):
            C.clean_setting("case_hinge_mm", 40)
        with self.assertRaises(ValueError):
            C.clean_setting("case_turn_mm", -1)
        opts = C.opts_from_settings({"case_kant_mm": 4, "case_split": "back_spine", "cover_mode": "case"})
        self.assertEqual(opts["kant_mm"], 4)
        self.assertEqual(opts["split"], "back_spine")
        self.assertEqual(opts["sheet"], "A4")
        self.assertEqual(opts["flap_style"], "overlap")


if __name__ == "__main__":
    unittest.main()
