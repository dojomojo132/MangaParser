"""Нормализация размера страниц: один формат на все листы, симметричные поля, центр листа.

    python print_layout/tests/normalize_test.py
    python -m unittest print_layout.tests.normalize_test

Ничего не печатает и не ходит в сеть: синтетические страницы во временной папке.
"""
from __future__ import annotations

import itertools
import shutil
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from PIL import Image, ImageDraw  # noqa: E402

from print_layout import layout as L  # noqa: E402
from print_layout import normalize as N  # noqa: E402
from print_layout import pipeline  # noqa: E402

QUIET = lambda *a, **k: None  # noqa: E731
ON = N.settings(None)
OFF = N.settings(False)


def page(size, left=0, right=0, fill=60, mode="RGB"):
    """Страница: тёмный контент, слева и справа белые поля заданной ширины (px)."""
    w, h = size
    white, ink = (255, fill) if mode == "L" else ((255, 255, 255), (fill, fill, fill))
    im = Image.new(mode, size, white)
    ImageDraw.Draw(im).rectangle([left, 0, w - 1 - right, h - 1], fill=ink)
    return im


def dark_cols(im):
    """(первый, последний) тёмный столбец картинки."""
    wl, wr = N.white_cols(im)
    return wl, im.width - 1 - wr


class TrimBoxTest(unittest.TestCase):
    def test_all_four_margins_equal_and_centered(self):
        b = N.trim_box(3508, 2480, 59, 82)
        self.assertEqual((b.margin_x, b.margin_y), (82, 82))
        self.assertTrue(b.equal_margins)
        self.assertEqual(b.x_left, 82)                                  # левое поле
        self.assertEqual(b.sheet_w - b.x_right - b.page_w, 82)          # правое поле
        self.assertEqual(b.sheet_h - b.y - b.page_h, 82)                # нижнее поле
        self.assertEqual(b.x_left + b.page_w + b.x_right, b.sheet_w)    # середина зазора = центр листа
        self.assertEqual(N.check_uniform([(1, [b.rect("left"), b.rect("right")])], 3508, 2480), [])

    def test_slightly_narrow_pages_keep_equal_margins(self):
        full = N.trim_box(3508, 2480, 24, 82)
        ratio = (full.page_w - 30) / full.page_h                        # уже формата на 2,5 мм
        b = N.trim_box(3508, 2480, 24, 82, ratio=ratio, spine_white_max=L.mm(3.0))
        self.assertEqual((b.page_w, b.page_h), (full.page_w, full.page_h))
        self.assertTrue(b.equal_margins)

    def test_narrow_pages_narrow_the_box_symmetrically(self):
        b = N.trim_box(3508, 2480, 24, 82, ratio=0.637, spine_white_max=L.mm(3.0))
        self.assertEqual(b.page_w, round(b.page_h * 0.637))
        self.assertEqual(b.margin_y, 82)
        self.assertGreater(b.margin_x, 82)
        self.assertEqual(b.x_left, b.sheet_w - b.x_right - b.page_w)    # левое = правое
        self.assertEqual(b.x_left + b.page_w + b.x_right, b.sheet_w)

    def test_wide_pages_do_not_widen_the_box(self):
        b = N.trim_box(3508, 2480, 59, 82, ratio=0.75)
        self.assertEqual(b, N.trim_box(3508, 2480, 59, 82))

    def test_600_dpi_is_exact_double(self):
        self.assertEqual(N.trim_box(3508, 2480, 59, 82).scaled(2), N.trim_box(7016, 4960, 118, 164, dpi=600))

    def test_odd_sheet_or_no_room_is_an_error(self):
        with self.assertRaises(ValueError):
            N.trim_box(3507, 2480, 59, 82)
        with self.assertRaises(ValueError):
            N.trim_box(3508, 2480, 59, 1300)


class NormalizePageTest(unittest.TestCase):
    BW, BH = 600, 900   # формат 2:3; страница 1500 px высотой -> масштаб 0,6

    def norm(self, im, inner="right", **kw):
        cell, rep = N.normalize_page(im, self.BW, self.BH, inner, **kw)
        self.assertEqual(cell.size, (self.BW, self.BH))
        x0, y0, x1, y1 = rep["image_rect"]
        self.assertTrue(0 <= x0 < x1 <= self.BW and 0 <= y0 < y1 <= self.BH, "страница вышла за формат")
        return cell, rep

    def test_exact_ratio_fills_the_box(self):
        cell, rep = self.norm(page((1000, 1500)))
        self.assertEqual((rep["mode"], rep["scale"], rep["spine_white_px"]), ("fit", 1.0, 0))
        self.assertEqual(dark_cols(cell), (0, self.BW - 1))

    def test_wide_page_loses_inner_white_only(self):
        for inner in ("right", "left"):
            im = page((1100, 1500), left=50, right=200) if inner == "right" else page((1100, 1500), left=200, right=50)
            cell, rep = self.norm(im, inner)
            self.assertEqual((rep["mode"], rep["scale"], rep["squeeze"]), ("crop", 1.0, 1.0), inner)
            self.assertEqual(rep["crop_in_px"], 60)                     # 100 px исходника * 0,6
            first, last = dark_cols(cell)
            if inner == "right":   # наружное поле слева не тронуто (50 * 0,6 = 30), у корешка осталось 200 - 100 = 100 -> 60
                self.assertAlmostEqual(first, 30, delta=1)
                self.assertAlmostEqual(self.BW - 1 - last, 60, delta=1)
            else:
                self.assertAlmostEqual(self.BW - 1 - last, 30, delta=1)
                self.assertAlmostEqual(first, 60, delta=1)

    def test_inner_pad_is_kept(self):
        # у корешка 40 px белого, оставить надо 12 px формата = 20 px исходника -> срезать можно только 20
        # остаток (10 px из 1010, 1%) добирается сжатием
        cell, rep = self.norm(page((1030, 1500), left=0, right=40), inner_pad=12)
        self.assertEqual((rep["mode"], rep["scale"], rep["crop_in_px"]), ("squeeze", 1.0, 12))
        first, last = dark_cols(cell)
        self.assertGreaterEqual(self.BW - 1 - last, 11)                 # белое у корешка не исчезло

    def test_bleed_page_slightly_wide_is_squeezed_within_limit(self):
        cell, rep = self.norm(page((1015, 1500)))                       # на 1,5% шире, белого нет
        self.assertEqual((rep["mode"], rep["scale"]), ("squeeze", 1.0))
        self.assertLessEqual(rep["squeeze"], 1.02)
        self.assertEqual(dark_cols(cell), (0, self.BW - 1))
        self.assertLess(cell.convert("L").getextrema()[1], 255)          # формат заполнен целиком, белых полос нет

    def test_bleed_page_too_wide_is_reduced_not_cropped(self):
        cell, rep = self.norm(page((1200, 1500)))                       # на 20% шире, белого нет
        self.assertEqual(rep["mode"], "reduce")
        self.assertLess(rep["scale"], 1.0)
        self.assertLessEqual(rep["squeeze"], 1.02 + 1e-6)
        x0, y0, x1, y1 = rep["image_rect"]
        self.assertEqual((x0, x1), (0, self.BW))                        # по ширине - ровно формат
        self.assertAlmostEqual(y0, self.BH - y1, delta=1)               # по высоте - по центру (остаток может быть нечётным)
        self.assertEqual(dark_cols(cell), (0, self.BW - 1))             # контент не срезан

    def test_squeeze_off_reduces_immediately(self):
        cell, rep = self.norm(page((1015, 1500)), max_squeeze=1.0)
        self.assertEqual((rep["mode"], rep["squeeze"]), ("reduce", 1.0))
        self.assertLess(rep["scale"], 1.0)

    def test_narrow_page_outer_edge_on_trim_line_white_at_spine(self):
        for inner in ("right", "left"):
            cell, rep = self.norm(page((900, 1500)), inner)
            self.assertEqual((rep["mode"], rep["scale"], rep["spine_white_px"]), ("fit", 1.0, 60), inner)
            first, last = dark_cols(cell)
            self.assertEqual((first, last), (0, 539) if inner == "right" else (60, 599), inner)

    def test_outer_shift_moves_white_under_the_cut(self):
        cell, rep = self.norm(page((1000, 1500), left=100, right=0), outer_shift=54)   # 100 * 0,6 = 60 белого, срезать 54
        self.assertEqual(rep["cut_out_px"], 0)
        self.assertAlmostEqual(dark_cols(cell)[0], 6, delta=1)
        cell, rep = self.norm(page((1000, 1500), left=100, right=0), outer_shift=90)   # больше белого поля
        self.assertAlmostEqual(rep["cut_out_px"], 30, delta=1)
        cell, rep = self.norm(page((1000, 1500)), outer_shift=-30)                      # добавить белое снаружи
        self.assertAlmostEqual(dark_cols(cell)[0], 30, delta=1)

    def test_landscape_spread_is_contained_centered_untouched(self):
        for inner in ("right", "left"):
            cell, rep = self.norm(page((2000, 1000), left=0, right=300), inner)
            self.assertEqual((rep["mode"], rep["crop_in_px"], rep["squeeze"]), ("contain", 0, 1.0), inner)
            x0, y0, x1, y1 = rep["image_rect"]
            self.assertEqual((x0, x1), (0, self.BW))
            self.assertAlmostEqual(y0, self.BH - y1, delta=1)
            self.assertAlmostEqual(dark_cols(cell)[1], round(1700 * 0.3) - 1, delta=1)   # белое поле разворота не срезано

    def test_modes(self):
        cell, _ = self.norm(page((1000, 1500), mode="L"))
        self.assertEqual(cell.mode, "L")
        cell, _ = self.norm(page((1000, 1500)).convert("RGBA"))
        self.assertEqual(cell.mode, "RGB")

    def test_summary(self):
        reps = []
        for name, im in (("a", page((1000, 1500))), ("b", page((1100, 1500), right=200)), ("c", page((1200, 1500)))):
            reps.append({"page": name, **self.norm(im)[1]})
        s = N.summarize(reps, 300)
        self.assertEqual((s["pages"], s["cropped"], s["reduced"]), (3, 1, 1))
        self.assertEqual(s["reduced_pages"][0]["page"], "c")
        self.assertIn("уменьшено целиком 1", N.summary_text(s))
        self.assertIsNone(N.summary_text(N.summarize(reps[:1], 300)))


class SheetTest(unittest.TestCase):
    """layout.render_sheet: страницы разных пропорций -> один формат, симметрия, центр."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="mp_norm_"))
        specs = {  # имя: (размер, белое слева, белое справа)
            "p66.png": ((845, 1280), 0, 0), "p70.png": ((896, 1280), 40, 40), "p703.png": ((900, 1280), 0, 0),
            "p72.png": ((922, 1280), 60, 60), "p75.png": ((960, 1280), 0, 0), "p71w.png": ((910, 1280), 90, 90),
        }
        cls.pages = []
        for name, (size, l_, r_) in specs.items():
            p = cls.tmp / name
            page(size, l_, r_).save(p)
            cls.pages.append(p)
        cls.spread = cls.tmp / "spread.png"
        page((1800, 1280)).save(cls.spread)
        cls.ratio = L.std_ratio_of(cls.pages)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def sheets(self, opts, **kw):
        out = []
        pairs = [self.pages[i:i + 2] for i in range(0, len(self.pages), 2)]
        for i, grp in enumerate(pairs, 1):
            out.append(L.render_sheet("c", grp, i, len(pairs), opts, norm=ON, norm_ratio=self.ratio, **kw))
        return out

    def test_every_layout_is_uniform(self):
        n = 0
        for size, imp, rtl, kw in itertools.product(("max_a4", "standard"), ("normal", "cut", "saddle"), (False, True),
                                                    ({}, {"rot180": True}, {"back_mirror": True})):
            opts = L.apply_size(L.Options(size=size, imposition=imp, rtl=rtl), QUIET)
            res = self.sheets(opts, **kw)
            rects = [(i, info["page_rects_px"]) for i, (_sh, info) in enumerate(res, 1)]
            tag = (size, imp, rtl, tuple(kw))
            self.assertEqual(N.check_uniform(rects, L.SHEET_W, L.SHEET_H), [], tag)
            sizes = {(r[2] - r[0], r[3] - r[1]) for _i, rs in rects for r in rs}
            self.assertEqual(len(sizes), 1, tag)
            for _sh, info in res:
                self.assertEqual(info["fold_off_mm"], 0.0, tag)
                self.assertEqual(info["outer_mm"]["left"], info["outer_mm"]["right"], tag)
                self.assertEqual(L.check_sheet(info, opts), [], tag)
            n += 1
        self.assertEqual(n, 36)

    def test_max_a4_has_four_equal_margins(self):
        for imp in ("normal", "cut", "saddle"):
            opts = L.apply_size(L.Options(size="max_a4", imposition=imp), QUIET)
            _sh, info = self.sheets(opts)[0]
            m = info["norm_box"]["margins_mm"]
            self.assertEqual(len({m["left"], m["right"], m["top"], m["bottom"]}), 1, (imp, m))
            self.assertTrue(info["norm_box"]["equal_margins"])
            a, b = sorted(info["page_rects_px"])
            self.assertEqual(a[0], a[1])                                 # левое поле = верхнее, px
            self.assertEqual(a[0], L.SHEET_W - b[2])
            self.assertEqual(a[1], L.SHEET_H - a[3])

    def test_page_outer_edge_sits_on_trim_line(self):
        opts = L.apply_size(L.Options(size="max_a4"), QUIET)
        bleed = [self.pages[0], self.pages[4]]                           # 0,66 (уже формата) и 0,75 (шире), обе на вылет
        sh, info = L.render_sheet("c", bleed, 1, 1, opts, norm=ON, norm_ratio=self.ratio)
        a, b = sorted(info["page_rects_px"])
        left, right = sh.crop(a), sh.crop(b)
        self.assertEqual(dark_cols(left)[0], 0)                          # левая страница: наружный (левый) край на резе
        self.assertGreater(left.width - 1 - dark_cols(left)[1], L.mm(3))  # белое осталось у корешка
        self.assertEqual(dark_cols(right)[1], right.width - 1)           # правая: наружный (правый) край на резе
        modes = {r["page"]: r["mode"] for r in info["norm_reports"]}
        self.assertEqual(modes, {"p66.png": "fit", "p75.png": "reduce"})

    def test_inner_white_is_used_instead_of_scaling(self):
        opts = L.apply_size(L.Options(size="max_a4"), QUIET)
        wide = [self.pages[3], self.pages[5]]                            # шире формата, но с белыми полями
        _sh, info = L.render_sheet("c", wide, 1, 1, opts, norm=ON, norm_ratio=self.ratio)
        for r in info["norm_reports"]:
            self.assertEqual((r["mode"], r["scale"], r["squeeze"]), ("crop", 1.0, 1.0), r["page"])
            self.assertGreater(r["crop_in_px"], 0)

    def test_lone_page_and_spread_in_pair_use_the_same_box(self):
        opts = L.apply_size(L.Options(size="max_a4", imposition="saddle"), QUIET)
        _sh, ref = self.sheets(opts)[0]
        want = {(r[2] - r[0], r[3] - r[1]) for r in ref["page_rects_px"]}
        for rtl in (False, True):
            o = replace(opts, rtl=rtl)
            _sh, lone = L.render_sheet("c", [self.pages[1]], 1, 1, o, norm=ON, norm_ratio=self.ratio)
            r = lone["page_rects_px"][0]
            self.assertEqual({(r[2] - r[0], r[3] - r[1])}, want)
            self.assertIn(r[0], (ref["page_rects_px"][0][0], ref["page_rects_px"][1][0]))
        _sh, mixed = L.render_sheet("c", [self.spread, self.pages[1]], 1, 1, opts, norm=ON, norm_ratio=self.ratio)
        self.assertEqual({(r[2] - r[0], r[3] - r[1]) for r in mixed["page_rects_px"]}, want)
        self.assertEqual(sorted(mixed["page_rects_px"]), sorted(ref["page_rects_px"]))

    def test_spread_alone_and_book_are_untouched(self):
        opts = L.apply_size(L.Options(size="max_a4"), QUIET)
        _sh, info = L.render_sheet("c", [self.spread], 1, 1, opts, norm=ON)
        self.assertNotIn("norm_box", info)
        self.assertEqual(len(info["page_rects_px"]), 1)

    def test_switch_off_keeps_old_layout(self):
        opts = L.apply_size(L.Options(size="max_a4"), QUIET)
        _sh, info = L.render_sheet("c", self.pages[:2], 1, 1, opts, norm=OFF)
        self.assertNotIn("norm_box", info)
        a, b = sorted(info["page_rects_px"])
        self.assertNotEqual(a[0], a[1])                                  # прежние поля: бок 5,67 мм, верх 6,94 мм


class BuildTest(unittest.TestCase):
    """Сборка целиком на старом пути (конвейер выключен): итог и проверка в manifest."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mp_normb_"))
        self.real_active = pipeline.is_active
        pipeline.is_active = lambda cfg=None: False
        self.src = self.tmp / "ch"
        self.src.mkdir()
        for i, (w, wl, wr) in enumerate(((845, 0, 0), (896, 40, 40), (900, 0, 0), (922, 60, 60), (960, 0, 0), (910, 90, 90),
                                         (900, 30, 30)), 1):
            page((w, 1280), wl, wr).save(self.src / f"{i:03d}.png")

    def tearDown(self):
        pipeline.is_active = self.real_active
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_manifest_reports_uniform_format(self):
        for imp in ("normal", "cut", "saddle"):
            man = L.build_chapter(self.src, self.tmp / "out", L.Options(size="max_a4", imposition=imp, signature_sheets=2,
                                                                        cover_online=False), log=QUIET, name=f"b-{imp}")
            nm = man["normalize"]
            self.assertTrue(nm["uniform"], imp)
            self.assertEqual([p for p in man["problems"] if "нормализация" in p], [], imp)
            self.assertTrue(nm["equal_margins"], imp)
            self.assertEqual(nm["sheets"], man["sheets"], imp)
            sizes = {(r[2] - r[0], r[3] - r[1]) for s in man["sheet_list"] for r in s["page_rects_px"]}
            self.assertEqual(sizes, {tuple(nm["page_px"])}, imp)
            self.assertEqual(nm["reduced"], 1, imp)                      # только 960x1280 на вылет
            self.assertTrue(any(w.startswith("нормализация страниц") for w in man["warnings"]), imp)
            self.assertTrue(all("normalize" in s for s in man["sheet_list"]), imp)


class PipelineSheetTest(unittest.TestCase):
    """Конвейер 600 dpi: шаг «нормализация» в пресете."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mp_normp_"))
        self.recs = []
        for name, (w, wl, wr) in (("a", (2740, 0, 0)), ("b", (2900, 200, 200)), ("c", (2800, 0, 0))):
            p = self.tmp / f"{name}.png"
            page((w, 4000), wl, wr, mode="L").save(p)
            self.recs.append({"final_path": str(p), "final_size": [w, 4000], "page_id": name})

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_step_is_in_builtin_presets_and_catalog(self):
        for name, preset in pipeline.builtin_presets().items():
            ids = [s["id"] for s in preset["steps"]]
            self.assertIn("normalize", ids, name)
            self.assertLess(ids.index("normalize"), ids.index("layout"), name)
            self.assertTrue(pipeline.norm_settings(preset)["on"], name)
        self.assertIn("normalize", [c["id"] for c in pipeline.catalog_public()])
        clean = pipeline.validate_preset(pipeline.builtin_presets()["samsung-laser"])
        self.assertEqual(pipeline.norm_settings(clean), N.settings(None))
        legacy = {"steps": [{"id": "layout", "on": True, "params": {"dpi": 600}}]}   # пресет, сохранённый до этапа
        self.assertTrue(pipeline.norm_settings(legacy)["on"])

    def test_bundle_label_with_slash_stays_a_filename(self):
        preset = pipeline.get_preset({}, "gray-600")
        info = pipeline.render_sheet_pages(
            self.recs[:1], preset=preset, title="t", labels=["гл.1/001.png"],
            out_dir=self.tmp / "slash", stem="sb_sheet01",
        )
        self.assertEqual(info["cells"][0]["label"], "гл.1/001.png")
        cell = self.tmp / "slash" / "sb_sheet01_cell_0_гл.1_001.png"
        self.assertTrue(cell.is_file(), cell)
        self.assertFalse((self.tmp / "slash" / "sb_sheet01_cell_0_гл.1").is_dir())

    def test_sheets_share_one_symmetric_format(self):
        preset = pipeline.get_preset({}, "gray-600")
        box = pipeline.build_box(self.recs, preset)
        self.assertTrue(box.equal_margins)
        rects = []
        for i, grp in enumerate((self.recs[:2], self.recs[2:]), 1):
            info = pipeline.render_sheet_pages(grp, preset=preset, title="t", out_dir=self.tmp / "o", stem=f"s{i}", box=box)
            rects.append((i, [(c["x"], c["y"], c["x"] + c["w"], c["y"] + c["h"]) for c in info["cells"]]))
            self.assertEqual({(c["w"], c["h"]) for c in info["cells"]}, {(box.page_w, box.page_h)})
        self.assertEqual(N.check_uniform(rects, box.sheet_w, box.sheet_h), [])
        self.assertEqual(rects[0][1][0][0], rects[0][1][0][1])           # левое поле = верхнее
        # тот же формат, что на старом пути при 300 dpi (max_a4, склейка 5 мм), ровно вдвое
        opts = L.apply_size(L.Options(size="max_a4"), QUIET)
        ps = []
        for name in ("x", "y"):
            p = self.tmp / f"{name}.png"
            page((900, 1280)).save(p)
            ps.append(p)
        _sh, info300 = L.render_sheet("c", ps, 1, 1, opts, norm=ON)
        self.assertEqual([tuple(v * 2 for v in r) for r in sorted(info300["page_rects_px"])], sorted(rects[0][1]))

    def test_step_off_keeps_old_cells(self):
        preset = pipeline.get_preset({}, "gray-600")
        for st in preset["steps"]:
            if st["id"] == "normalize":
                st["on"] = False
        self.assertIsNone(pipeline.build_box(self.recs, preset))
        info = pipeline.render_sheet_pages(self.recs[:2], preset=preset, title="t", out_dir=self.tmp / "o", stem="s")
        g = pipeline.geometry(600)
        self.assertEqual({(c["w"], c["h"]) for c in info["cells"]}, {(g.cw, g.ch)})
        self.assertNotIn("norm_box", info)


if __name__ == "__main__":
    unittest.main(verbosity=2)
