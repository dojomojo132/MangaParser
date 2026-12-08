# -*- coding: utf-8 -*-
"""Коллаж: следующий номер страницы и лист без заметных дыр фона."""
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from print_layout import collage
from print_layout.layout import CODE_VER_FILES


BG = (233, 230, 225)
ASPECTS = (0.45, 0.7, 1.0, 1.35, 1.8, 0.55, 2.1, 0.85, 1.15)


def _touch(path: Path, size=(8, 8)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (10, 20, 30)).save(path)


def _pics(n, folder: Path):
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for i in range(n):
        aspect = ASPECTS[i % len(ASPECTS)]
        h = 80
        w = max(16, int(round(h * aspect)))
        im = Image.new("RGB", (w, h), ((40 + i * 25) % 256, (80 + i * 40) % 256, (160 + i * 15) % 256))
        # не цвет фона: иначе дыру не отличить от картинки
        if im.getpixel((0, 0)) == BG:
            im.putpixel((0, 0), (0, 0, 0))
        p = folder / ("%03d.png" % (i + 1))
        im.save(p)
        paths.append(str(p))
    return paths


def _bg_components(im, bg=BG):
    w, h = im.size
    px = im.load()
    seen = bytearray(w * h)

    def idx(x, y):
        return y * w + x

    comps = []
    for y in range(h):
        for x in range(w):
            i = idx(x, y)
            if seen[i] or px[x, y] != bg:
                continue
            stack = [(x, y)]
            seen[i] = 1
            pts = []
            touch_left = False
            while stack:
                cx, cy = stack.pop()
                pts.append((cx, cy))
                if cx == 0:
                    touch_left = True
                for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
                    if 0 <= nx < w and 0 <= ny < h:
                        j = idx(nx, ny)
                        if not seen[j] and px[nx, ny] == bg:
                            seen[j] = 1
                            stack.append((nx, ny))
            comps.append((len(pts), touch_left))
    return comps


class NextFreePageTest(unittest.TestCase):
    def test_deleted_width_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as td:
            ch = Path(td)
            _touch(ch / "001.png")
            _touch(ch / "002.png")
            _touch(ch / "003.png")
            _touch(ch / "_deleted" / "010.png")
            (ch / "_deleted" / ".deleted.json").write_text(
                '{"items":[{"name":"010.png","stored":"010.png"}]}', encoding="utf-8")
            dest = collage.next_free_page(ch)
            self.assertEqual(dest.name, "011.png")
            self.assertEqual(dest.parent, ch)
            self.assertFalse(dest.exists())
            _touch(dest)
            nxt = collage.next_free_page(ch)
            self.assertEqual(nxt.name, "012.png")
            self.assertNotEqual(nxt, dest)

    def test_split_halves_and_json_occupy_number(self):
        with tempfile.TemporaryDirectory() as td:
            ch = Path(td)
            for i in range(1, 10):
                _touch(ch / ("%03d.png" % i))
            _touch(ch / "_deleted" / "_split_parts" / "010-1.png")
            _touch(ch / "_deleted" / "_split_parts" / "010-2.png")
            (ch / "_deleted" / ".deleted.json").write_text(
                '{"items":[{"name":"010.png","stored":"010.png"}]}', encoding="utf-8")
            self.assertEqual(collage.next_free_page(ch).name, "011.png")

    def test_gap_number_is_not_reused(self):
        """002.png уже есть — следующим берётся номер после максимума, 002 не перезаписывается."""
        with tempfile.TemporaryDirectory() as td:
            ch = Path(td)
            _touch(ch / "001.png")
            _touch(ch / "002.png")
            _touch(ch / "_deleted" / "004.png")
            dest = collage.next_free_page(ch)
            self.assertEqual(dest.name, "005.png")
            self.assertTrue((ch / "002.png").is_file())
            self.assertFalse(dest.exists())

    def test_extension_follows_live_page(self):
        with tempfile.TemporaryDirectory() as td:
            ch = Path(td)
            _touch(ch / "001.jpg")
            _touch(ch / "008.jpg")
            self.assertEqual(collage.next_free_page(ch).name, "009.jpg")

    def test_no_pages(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                collage.next_free_page(Path(td))


class RenderTest(unittest.TestCase):
    def test_output_size(self):
        with tempfile.TemporaryDirectory() as td:
            paths = _pics(3, Path(td))
            im, meta = collage.run_collage(paths, 240, 360, seed=3, border=4, angle=8,
                                            order="name", bg=BG, shadow=False)
            self.assertEqual(im.size, (240, 360))
            self.assertEqual(meta["n"], 3)
            self.assertEqual(meta["width"], 240)
            self.assertEqual(meta["height"], 360)

    def test_left_midpoint_stays_on_edge(self):
        im = Image.new("RGB", (40, 90), (20, 40, 180))
        it = collage.Item("tall.png", im)
        W, H = 480, 700
        it.slot = (0.0, 180.0, 240.0, 520.0)
        it.base_fw, it.base_fh = 200.0, 420.0
        it.boost = 1.0
        it.fw, it.fh = 210.0, 440.0
        it.angle = 12.0
        it.angle_max = 12.0
        it.cx, it.cy = 130.0, 350.0
        collage.clamp_overflow(it, W, H)
        lx, rx, ty, by = collage._side_mids(it)
        self.assertLessEqual(lx, 1.0)
        x0, y0, x1, y1 = collage.poly_bounds(it.corners())
        self.assertGreaterEqual(x0, -collage.MAX_OUT * W - 1.5)
        self.assertLessEqual(x1, W * (1 + collage.MAX_OUT) + 1.5)
        self.assertGreaterEqual(y0, -collage.MAX_OUT * H - 1.5)
        self.assertLessEqual(y1, H * (1 + collage.MAX_OUT) + 1.5)
        self.assertLess(abs(it.angle), 12.0 + 1e-6)

    def test_no_noticeable_background_gaps(self):
        """Несколько seed и 2..9 картинок разных пропорций: нет крупной дыры, особенно слева."""
        W, H = 420, 612
        area = W * H
        seeds = (1, 5, 11)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for n in range(2, 10):
                paths = _pics(n, root / str(n))
                for seed in seeds:
                    im, _meta = collage.run_collage(
                        paths, W, H, seed=seed, border=6, angle=12, order="random", bg=BG, shadow=False)
                    self.assertEqual(im.size, (W, H), "n=%s seed=%s" % (n, seed))
                    comps = _bg_components(im)
                    left_col = max(1, int(round(W * 0.05)))
                    px = im.load()
                    left_bg = 0
                    for y in range(H):
                        for x in range(left_col):
                            if px[x, y] == BG:
                                left_bg += 1
                    for size, touch_left in comps:
                        if touch_left:
                            self.assertLess(
                                size / area, 0.002,
                                "полоска у левого края: n=%s seed=%s пикселей=%s" % (n, seed, size))
                        self.assertLess(
                            size / area, 0.004,
                            "дыра фона: n=%s seed=%s пикселей=%s" % (n, seed, size))
                    self.assertLess(
                        left_bg / area, 0.004,
                        "левые 5%% листа — фон: n=%s seed=%s пикселей=%s" % (n, seed, left_bg))


class CodeVerTest(unittest.TestCase):
    def test_collage_not_in_code_ver(self):
        self.assertNotIn("collage.py", CODE_VER_FILES)
        self.assertNotIn("server.py", CODE_VER_FILES)
        self.assertIn("layout.py", CODE_VER_FILES)


class SaveFormatTest(unittest.TestCase):
    """«Сохранить»: временный файл *.part, формат задаётся явно по расширению страницы."""

    def _save(self, ext):
        from unittest import mock
        from print_layout import server
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ch = root / "in" / "ch1"
            _touch(ch / ("001" + ext))
            job = root / "job.png"
            Image.new("RGB", (40, 60), (200, 30, 30)).save(job)
            token = "t-" + ext.strip(".")
            with server._COLLAGE_LOCK:
                server._COLLAGE_JOBS[token] = {"path": str(job), "bundle": "b1", "dpi": 300}
            try:
                lib = {"bundles": {"b1": {"chapters": ["ch1"]}}}
                with mock.patch.object(server.library, "load", return_value=lib), \
                        mock.patch.dict(server.CFG, {"out": str(root / "out"), "input": str(root / "in")}):
                    res = server.collage_save({"token": token})
            finally:
                with server._COLLAGE_LOCK:
                    server._COLLAGE_JOBS.pop(token, None)
            dest = Path(res["path"])
            self.assertEqual(dest.name, "002" + ext)
            self.assertTrue(dest.is_file())
            self.assertFalse(dest.with_name(dest.name + ".part").exists())
            with Image.open(dest) as im:
                return im.format

    def test_jpg(self):
        self.assertEqual(self._save(".jpg"), "JPEG")

    def test_webp(self):
        self.assertEqual(self._save(".webp"), "WEBP")

    def test_png(self):
        self.assertEqual(self._save(".png"), "PNG")
if __name__ == "__main__":
    unittest.main()
