"""Раскладка «максимум A4» (поля/склейка как в боевом layout), вывод 300 или 600 dpi."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

Image.MAX_IMAGE_PIXELS = None

LAYOUT_DPI = 300
SHEET0_W, SHEET0_H = 3508, 2480
LABEL_STRIP0 = 38
MP220_UNPRINTABLE_MM = {"left": 2.96, "top": 3.39, "right": 5.04, "bottom": 3.39}
GLUE_MM = 5.0
MAX_A4_MARGIN_MM = 3.0
SAFETY_MM = 0.3
MARKS_NEED_MM = 0.25
MARK_LEN_MM = 2.2
MARK_OFFSET_MM = 0.8
MARK_PX0 = 2
THROUGH_GRAY = 140
GLUE_EDGE_GRAY = 70
INK = 0
CAPTION_SHIFT_MM = 9.0
EDGE_CLEAR_MM = 0.4


def mm0(v: float) -> int:
    return int(round(v * LAYOUT_DPI / 25.4))


def layout_at_300(glue_mm: float | None = None, margin_mm: float | None = None) -> dict:
    """Поля и склейка. None — как раньше (3 мм и 5 мм). Число из панели подставляется как есть."""
    u = MP220_UNPRINTABLE_MM
    margin = MAX_A4_MARGIN_MM if margin_mm is None else float(margin_mm)
    glue = GLUE_MM if glue_mm is None else float(glue_mm)
    out = [
        mm0(max(margin, u[k] + SAFETY_MM + MARKS_NEED_MM + 0.05))
        for k in ("left", "right", "top", "bottom")
    ]
    for i, k in ((2, "top"), (3, "bottom")):
        out[i] = max(out[i], mm0(u[k] + SAFETY_MM) + LABEL_STRIP0)
    ml, mr, mt, mb = out
    ch = SHEET0_H - mt - mb
    gc, gg = SHEET0_W // 2, mm0(max(0.0, glue))
    cw = min(gc - gg - ml, SHEET0_W - mr - gc - gg)
    clip = (
        mm0(u["left"] + SAFETY_MM),
        mm0(u["top"] + SAFETY_MM),
        SHEET0_W - mm0(u["right"] + SAFETY_MM),
        SHEET0_H - mm0(u["bottom"] + SAFETY_MM),
    )
    return dict(ml=ml, mr=mr, mt=mt, mb=mb, cw=cw, ch=ch, gc=gc, gg=gg, clip=clip)


L300 = layout_at_300()


@dataclass(frozen=True)
class Geom:
    dpi: int
    scale: int
    sheet_w: int
    sheet_h: int
    ml: int
    mr: int
    mt: int
    mb: int
    cw: int
    ch: int
    gc: int
    gg: int
    clip: tuple[int, int, int, int]
    w_mark: int
    x_left: int
    x_right: int
    y_page: int
    cw_mm: float
    ch_mm: float

    def mm(self, v: float) -> int:
        return mm0(v) * self.scale

    def px_mm(self, v: float) -> float:
        return v * 25.4 / self.dpi


def geometry(dpi: int = 600, glue_mm: float | None = None, margin_mm: float | None = None) -> Geom:
    if dpi % LAYOUT_DPI != 0:
        raise ValueError(f"dpi должен быть кратен {LAYOUT_DPI}, получено {dpi}")
    sc = dpi // LAYOUT_DPI
    base = L300 if glue_mm is None and margin_mm is None else layout_at_300(glue_mm, margin_mm)
    clip = tuple(v * sc for v in base["clip"])
    cw, ch = base["cw"] * sc, base["ch"] * sc
    gc, gg = base["gc"] * sc, base["gg"] * sc
    return Geom(
        dpi=dpi,
        scale=sc,
        sheet_w=SHEET0_W * sc,
        sheet_h=SHEET0_H * sc,
        ml=base["ml"] * sc,
        mr=base["mr"] * sc,
        mt=base["mt"] * sc,
        mb=base["mb"] * sc,
        cw=cw,
        ch=ch,
        gc=gc,
        gg=gg,
        clip=clip,  # type: ignore[arg-type]
        w_mark=MARK_PX0 * sc,
        x_left=gc - gg - cw,
        x_right=gc + gg,
        y_page=base["mt"] * sc,
        cw_mm=base["cw"] / LAYOUT_DPI * 25.4,
        ch_mm=base["ch"] / LAYOUT_DPI * 25.4,
    )


def page_sheet_dpi(w: int, h: int, dpi: int = 600) -> float:
    """Фактический dpi страницы в ячейке при вписывании без растяжки."""
    g = geometry(dpi)
    sc = min(g.cw / max(w, 1), g.ch / max(h, 1))
    if sc <= 0:
        return 0.0
    return dpi / sc


def is_spread(w: int, h: int) -> bool:
    return w > h


def split_spread(im: Image.Image) -> tuple[Image.Image, Image.Image]:
    mid = im.width // 2
    return im.crop((0, 0, mid, im.height)), im.crop((mid, 0, im.width, im.height))


def fit_to_cell(im: Image.Image, g: Geom | None = None, stretch_max: float = 1.0) -> Image.Image:
    """Lanczos в ячейку. stretch_max=1.0 — строго вписать (дефолт t447 §12.4)."""
    g = g or geometry(600)
    if im.mode not in ("L", "RGB"):
        im = im.convert("L")
    sx, sy = g.cw / im.width, g.ch / im.height
    ratio = max(sx, sy) / max(min(sx, sy), 1e-9)
    if stretch_max and stretch_max > 1.0 and ratio <= stretch_max:
        return im.resize((g.cw, g.ch), Image.Resampling.LANCZOS)
    sc = min(sx, sy)
    fit = im.resize(
        (max(1, round(im.width * sc)), max(1, round(im.height * sc))),
        Image.Resampling.LANCZOS,
    )
    mode, bg = ("L", 255) if fit.mode == "L" else ("RGB", (255, 255, 255))
    cell = Image.new(mode, (g.cw, g.ch), bg)
    cell.paste(fit, ((g.cw - fit.width) // 2, (g.ch - fit.height) // 2))
    return cell


def src_to_cell_xy(
    x: int, y: int, s: int, src_w: int, src_h: int, scale: int = 4,
    g: Geom | None = None, stretch_max: float = 1.0,
) -> tuple[int, int, int, int]:
    g = g or geometry(600)
    up_w, up_h = src_w * scale, src_h * scale
    sx, sy = g.cw / up_w, g.ch / up_h
    ratio = max(sx, sy) / max(min(sx, sy), 1e-9)
    if stretch_max and stretch_max > 1.0 and ratio <= stretch_max:
        scx, scy, ox, oy = sx, sy, 0, 0
    else:
        sc = min(sx, sy)
        scx = scy = sc
        ox = (g.cw - round(up_w * sc)) // 2
        oy = (g.ch - round(up_h * sc)) // 2
    cx = ox + int(round(x * scale * scx))
    cy = oy + int(round(y * scale * scy))
    cw = max(1, int(round(s * scale * scx)))
    ch = max(1, int(round(s * scale * scy)))
    cx = max(0, min(cx, g.cw - 1))
    cy = max(0, min(cy, g.ch - 1))
    cw = min(cw, g.cw - cx)
    ch = min(ch, g.ch - cy)
    return cx, cy, cw, ch


def _font(bold: bool, pt: float, dpi: int) -> ImageFont.ImageFont:
    px = max(1, int(round(pt * dpi / 72.0)))
    names = (
        ["DejaVuSans-Bold.ttf", "arialbd.ttf", "segoeuib.ttf", "calibrib.ttf"]
        if bold
        else ["DejaVuSans.ttf", "arial.ttf", "segoeui.ttf", "calibri.ttf"]
    )
    roots = [
        Path("/usr/share/fonts/truetype/dejavu"),
        Path(r"C:\Windows\Fonts"),
        Path("/usr/share/fonts/truetype/liberation"),
    ]
    for root in roots:
        for name in names:
            p = root / name
            if p.is_file():
                return ImageFont.truetype(str(p), size=px)
    return ImageFont.load_default()


def _dash_line(d, g: Geom, axis, band, lo, hi, w, avoid, fill=THROUGH_GRAY, dash_mm=2.0, per_mm=3.0):
    iv = [(lo, hi)]
    for (x0, y0, x1, y1) in avoid:
        if axis == "v":
            if not (band < x1 and x0 < band + w):
                continue
            a, b = y0, y1
        else:
            if not (band < y1 and y0 < band + w):
                continue
            a, b = x0, x1
        nxt = []
        for (s, e) in iv:
            if b <= s or a >= e:
                nxt.append((s, e))
                continue
            if s < a:
                nxt.append((s, a))
            if b < e:
                nxt.append((b, e))
        iv = nxt
    dash, per = g.mm(dash_mm), g.mm(per_mm)
    for s, e in iv:
        if e - s < g.mm(1.0):
            continue
        k = s - s % per
        while k < e:
            a, b = max(k, s), min(k + dash, e)
            if b > a:
                box = (band, a, band + w, b) if axis == "v" else (a, band, b, band + w)
                d.rectangle([box[0], box[1], box[2] - 1, box[3] - 1], fill=fill)
            k += per


def _through_lines(d, g: Geom, rects, skip_v=()):
    cx0, cy0, cx1, cy1 = g.clip
    w = g.w_mark
    seen: set[tuple] = set()
    for (x0, y0, x1, y1) in rects:
        for bx in (x0 - w, x1):
            if bx not in skip_v and ("v", bx) not in seen and cx0 <= bx and bx + w <= cx1:
                seen.add(("v", bx))
                _dash_line(d, g, "v", bx, cy0, cy1, w, rects)
        for by in (y0 - w, y1):
            if ("h", by) not in seen and cy0 <= by and by + w <= cy1:
                seen.add(("h", by))
                _dash_line(d, g, "h", by, cx0, cx1, w, rects)


def _corner_ticks(d, g: Geom, rects):
    off, ln = g.mm(MARK_OFFSET_MM), g.mm(MARK_LEN_MM)
    gap = 2 * g.gg
    inner_ln = max(g.mm(0.6), min(ln, gap // 2 - off - g.mm(0.3)))
    cx0, cy0, cx1, cy1 = g.clip
    w = g.w_mark

    def line(x0, y0, x1, y1):
        box = (min(x0, x1), min(y0, y1), max(x0, x1) + 1, max(y0, y1) + 1)
        box = (max(box[0], cx0), max(box[1], cy0), min(box[2], cx1), min(box[3], cy1))
        if box[2] <= box[0] or box[3] <= box[1] or max(box[2] - box[0], box[3] - box[1]) < g.mm(0.6):
            return
        d.rectangle([box[0], box[1], box[2] - 1, box[3] - 1], fill=INK)

    for (x0, y0, x1, y1) in rects:
        L, T, R, B = x0, y0, x1 - 1, y1 - 1
        left_inner = any(r[2] <= x0 and x0 - r[2] <= gap + 2 for r in rects if r != (x0, y0, x1, y1))
        right_inner = any(r[0] >= x1 and r[0] - x1 <= gap + 2 for r in rects if r != (x0, y0, x1, y1))
        hl_left = inner_ln if left_inner else ln
        hl_right = inner_ln if right_inner else ln
        for cx, side in ((L, -1), (R, 1)):
            vx0 = cx if side < 0 else cx - w + 1
            line(vx0, T - off - ln, vx0 + w - 1, T - off - 1)
            line(vx0, B + off + 1, vx0 + w - 1, B + off + ln)
        for cy, side in ((T, -1), (B, 1)):
            hy0 = cy if side < 0 else cy - w + 1
            line(L - off - hl_left, hy0, L - off - 1, hy0 + w - 1)
            line(R + off + 1, hy0, R + off + hl_right, hy0 + w - 1)


# t450: те же шаги меток прокола, что в боевом layout (config layout.stitch_marks_mm).
STITCH_MARKS_MM_DEFAULT = (20.0, 30.0, 30.0)
STITCH_HOLE_R_MM = 0.9
STITCH_INK = 60  # <127 → чёрный после порога


def stitch_mark_ys_px(top: int, bot: int, g: Geom, steps=None) -> list[int]:
    steps = list(steps) if steps else list(STITCH_MARKS_MM_DEFAULT)
    offs, acc = [], 0.0
    for s_ in steps:
        acc += float(s_)
        offs.append(acc)
    mid = (top + bot) / 2
    t = [top + g.mm(o) for o in offs]
    b = [bot - g.mm(o) for o in offs]
    return sorted(set([y for y in t if y < mid - g.mm(2.5)] + [y for y in b if y > mid + g.mm(2.5)]))


def draw_stitch_holes(d, g: Geom, rects, cx: int | None = None, steps=None) -> list[tuple[float, float]]:
    """Точки прокола на линии сгиба. Рисуются в L/RGB до порога (1-бит: ink 60 → чёрный)."""
    if not rects:
        return []
    top, bot = min(r[1] for r in rects), max(r[3] for r in rects)
    ys = stitch_mark_ys_px(top, bot, g, steps)
    if cx is None:
        if len(rects) >= 2:
            rs = sorted(rects, key=lambda r: r[0])
            cx = (rs[0][2] + rs[1][0]) // 2
        else:
            cx = g.gc
    r = g.mm(STITCH_HOLE_R_MM)
    pts = []
    for y in ys:
        d.ellipse([cx - r, y - r, cx + r, y + r], fill=STITCH_INK)
        pts.append((float(cx), float(y)))
    return pts


def render_deco(g: Geom, labels: list[tuple[int, int, int, int, str]], title: str,
                stitch_holes: bool = False, stitch_marks_mm=None,
                edge_trim: bool = True, fold_line: bool = True) -> Image.Image:
    """Метки и подписи, L 8 бит. Дальше режутся порогом, в ячейки не входят.
    t450: stitch_holes=True — точки прокола на сгибе (для saddle / явного запроса).
    edge_trim=False убирает краевые метки реза. fold_line=False убирает пунктир по центру."""
    rgb = Image.new("RGB", (g.sheet_w, g.sheet_h), (255, 255, 255))
    dr = ImageDraw.Draw(rgb)
    rects = [(x, y, x + w, y + h) for (x, y, w, h, _t) in labels]
    skip_v = (g.gc - g.gg, g.gc + g.gg - g.w_mark)
    if edge_trim:
        _through_lines(dr, g, rects, skip_v=skip_v)
        _corner_ticks(dr, g, rects)
    if fold_line:
        _dash_line(dr, g, "v", g.gc - g.w_mark // 2, g.clip[1], g.clip[3], g.w_mark, rects, fill=THROUGH_GRAY)
    if stitch_holes:
        # t450: как в saddle — только пунктир сгиба + точки, без боковых пунктиров зоны склейки
        draw_stitch_holes(dr, g, rects, cx=g.gc, steps=stitch_marks_mm)
    else:
        for fx in (g.gc - g.gg, g.gc + g.gg - g.w_mark):
            _dash_line(dr, g, "v", fx, g.clip[1], g.clip[3], g.w_mark, rects, fill=GLUE_EDGE_GRAY, dash_mm=0.4, per_mm=1.2)
    sheet = rgb.convert("L")
    d = ImageDraw.Draw(sheet)
    f_title = _font(True, 6.4, g.dpi)
    f_page = _font(False, 5.8, g.dpi)
    if labels:
        left = rects[0]
        xl = max(g.clip[0], left[0] + g.mm(CAPTION_SHIFT_MM))
        y0, y1 = g.clip[1], left[1] - g.w_mark - g.mm(EDGE_CLEAR_MM)
        tb1 = d.textbbox((0, 0), title, font=f_title)
        h1 = tb1[3] - tb1[1]
        ty = y0 + max(0, (y1 - y0 - h1) // 2)
        if ty + h1 > y1:
            ty = y1 - h1
        d.text((xl - tb1[0], ty - tb1[1]), title, fill=40, font=f_title)
    for (x, y, w, h, name) in labels:
        tb = d.textbbox((0, 0), name, font=f_page)
        tw, th = tb[2] - tb[0], tb[3] - tb[1]
        tx = x + w // 2 - tw // 2
        by0 = y + h + g.w_mark + g.mm(EDGE_CLEAR_MM)
        by1 = g.clip[3]
        tyb = by0 + max(0, (by1 - by0 - th) // 2)
        d.text((tx - tb[0], tyb - tb[1]), name, fill=90, font=f_page)
    return sheet
