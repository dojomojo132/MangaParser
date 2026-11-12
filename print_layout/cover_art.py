"""Выбор выразительного кадра для обложки (без ИИ): панели по промежуткам, оценка, аккуратный кроп.

Эвристика:
1. Страница в оттенках серого, уменьшенная до ~360 px по ширине.
2. Панели: рекурсивный XY-разрез по промежуткам — строкам/столбцам, почти целиком белым (>97% светлых)
   или почти целиком чёрным (для глав с чёрными полями между кадрами).
3. Кандидаты: панели ≥12% площади страницы. Оценка = площадь^0.6 × контраст × детальность ×
   (1 − доля пузырей текста)². Пузырь — замкнутая белая область 0,3–20% панели, плотно заполняющая
   свою рамку (эллипс/прямоугольник), с тёмными «дырками» букв внутри.
4. Кроп под нужные пропорции: перебор окон 100/88/76% от максимального, со сдвигом; окно оценивается по
   детальности минус штраф за пузыри; небольшой бонус верхней половине (лица обычно выше).
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter

WORK_W = 360


@dataclass
class ArtChoice:
    page: Path
    box: tuple[int, int, int, int]      # кроп в пикселях исходной страницы
    panel: tuple[int, int, int, int]    # выбранная панель (исходные пиксели)
    score: float
    reason: str


def _gray_small(path: Path):
    im = Image.open(path)
    im.load()
    src_size = im.size
    g = im.convert("L")
    s = WORK_W / g.width
    g = g.resize((WORK_W, max(1, round(g.height * s))), Image.BILINEAR)
    return np.asarray(g, dtype=np.float32), s, src_size


def _gutters(a: np.ndarray, axis: int, lo: int, hi: int, frac=0.97, min_run=2):
    """Список интервалов-содержимого между промежутками вдоль оси (0 — строки, 1 — столбцы)."""
    light = (a > 225).mean(axis=1 - axis)
    dark = (a < 30).mean(axis=1 - axis)
    gut = (light >= frac) | (dark >= frac)
    segs, start = [], None
    for i in range(lo, hi):
        if not gut[i]:
            if start is None:
                start = i
        else:
            if start is not None:
                segs.append((start, i)); start = None
    if start is not None:
        segs.append((start, hi))
    # склеить сегменты, разделённые слишком короткими промежутками
    merged = []
    for s_ in segs:
        if merged and s_[0] - merged[-1][1] < min_run:
            merged[-1] = (merged[-1][0], s_[1])
        else:
            merged.append(s_)
    return [m for m in merged if m[1] - m[0] >= 6]


def find_panels(a: np.ndarray, depth=0, box=None, out=None, relaxed=False):
    h, w = a.shape
    box = box or (0, 0, w, h)
    out = [] if out is None else out
    x0, y0, x1, y1 = box
    sub = a[y0:y1, x0:x1]
    rows = _gutters(sub, 0, 0, sub.shape[0])
    if len(rows) > 1 and depth < 4:
        for r0, r1 in rows:
            find_panels(a, depth + 1, (x0, y0 + r0, x1, y0 + r1), out, relaxed)
        return out
    cols = _gutters(sub, 1, 0, sub.shape[1])
    if len(cols) > 1 and depth < 4:
        for c0, c1 in cols:
            find_panels(a, depth + 1, (x0 + c0, y0, x0 + c1, y1), out, relaxed)
        return out
    # персонаж/оружие «вылезает» за рамку и перекрывает промежуток: второй проход с мягким порогом,
    # но только если получаются крупные куски (≥ 20% стороны), чтобы не резать белый фон внутри кадра
    if depth < 4 and not relaxed:
        for axis, n in ((0, sub.shape[0]), (1, sub.shape[1])):
            segs = _gutters(sub, axis, 0, n, frac=0.88, min_run=1)
            if len(segs) > 1 and all(b - a_ >= 0.2 * n for a_, b in segs):
                for c0, c1 in segs:
                    nb = (x0, y0 + c0, x1, y0 + c1) if axis == 0 else (x0 + c0, y0, x0 + c1, y1)
                    find_panels(a, depth + 1, nb, out, relaxed=True)
                return out
    # обрезать края-промежутки у одиночной панели
    if rows and cols:
        box = (x0 + cols[0][0], y0 + rows[0][0], x0 + cols[-1][1], y0 + rows[-1][1])
    out.append(box)
    return out


def _components(mask: np.ndarray, step: int = 1):
    """Связные области mask (4-связность): список (count, y0, x0, y1, x1, label) и карта меток."""
    h, w = mask.shape
    lab = np.zeros((h, w), dtype=np.int32)
    comps, cur = [], 0
    for y in range(0, h, step):
        row = mask[y]
        for x in range(0, w, step):
            if not row[x] or lab[y, x]:
                continue
            cur += 1
            q = deque([(y, x)])
            lab[y, x] = cur
            n, y0, x0, y1, x1 = 0, y, x, y, x
            while q:
                cy, cx = q.popleft()
                n += 1
                if cy < y0: y0 = cy
                if cy > y1: y1 = cy
                if cx < x0: x0 = cx
                if cx > x1: x1 = cx
                for ny, nx in ((cy + 1, cx), (cy - 1, cx), (cy, cx + 1), (cy, cx - 1)):
                    if 0 <= ny < h and 0 <= nx < w and mask[ny, nx] and not lab[ny, nx]:
                        lab[ny, nx] = cur
                        q.append((ny, nx))
            comps.append((n, y0, x0, y1 + 1, x1 + 1, cur))
    return comps, lab


def panels_by_ink(a: np.ndarray):
    """Панели как связные области «не белого» (рамки панелей связывают содержимое)."""
    h, w = a.shape
    ink = a < 215
    # закрыть дырочки в 1 px, чтобы пунктир рамки не рвал панель
    ink = ink | np.roll(ink, 1, 0) | np.roll(ink, 1, 1)
    comps, _ = _components(ink, step=2)
    out = []
    for n, y0, x0, y1, x1, _l in comps:
        if (x1 - x0) * (y1 - y0) >= 0.08 * w * h and n >= 0.03 * w * h:
            out.append((x0, y0, x1, y1))
    return out


def text_mask(a: np.ndarray, page: Path | None = None, with_letters: bool = False):
    """Маска надписей: ряды «буквоподобных» тёмных пятен на светлом фоне (заголовки, титры, пузыри).
    Считается на версии страницы 2× крупнее рабочей, результат — в размере a."""
    out_h, out_w = a.shape
    if page is not None:
        big = Image.open(page).convert("L")
        big = big.resize((out_w * 2, out_h * 2), Image.BILINEAR)
        a = np.asarray(big, dtype=np.float32)
    h, w = a.shape
    sc = w / out_w
    dark = a < 120
    comps, _ = _components(dark)
    letters = np.zeros((h, w), dtype=np.float32)
    ii = _integral(a)
    for n, y0, x0, y1, x1, _l in comps:
        bh, bw = y1 - y0, x1 - x0
        if not (3 * sc <= bh <= 15 * sc and 1 <= bw <= 16 * sc):
            continue
        if n < 4 or n > 0.85 * bh * bw:
            continue
        # фон вокруг светлый
        py0, px0, py1, px1 = max(0, y0 - 3), max(0, x0 - 3), min(h, y1 + 3), min(w, x1 + 3)
        if _box_mean(ii, px0, py0, px1, py1) < 170:
            continue
        letters[y0:y1, x0:x1] = 1.0
    # плотность «букв» в окне ~ 14×10 px; строка текста даёт ≥ 0.18
    k = _integral(letters)
    r_y, r_x = int(5 * sc), int(9 * sc)
    ys = np.clip(np.arange(h)[:, None] + np.array([-r_y, r_y + 1])[None, :], 0, h)
    xs = np.clip(np.arange(w)[:, None] + np.array([-r_x, r_x + 1])[None, :], 0, w)
    Y0, Y1 = ys[:, 0][:, None], ys[:, 1][:, None]
    X0, X1 = xs[:, 0][None, :], xs[:, 1][None, :]
    dens = (k[Y1, X1] - k[Y0, X1] - k[Y1, X0] + k[Y0, X0]) / ((Y1 - Y0) * (X1 - X0))
    m = dens > 0.18
    # строка текста — длинный горизонтальный ряд букв: короткие куски (штриховка, блики) убрать
    keep = np.zeros_like(m)
    for y in range(h):
        row = m[y]
        if not row.any():
            continue
        d = np.diff(np.concatenate(([0], row.astype(np.int8), [0])))
        st, en = np.where(d == 1)[0], np.where(d == -1)[0]
        for a0, a1 in zip(st, en):
            if a1 - a0 >= 24 * sc:
                keep[y, a0:a1] = True
    m = keep
    # расширить на межстрочные промежутки
    m = m | np.roll(m, int(3 * sc), 0) | np.roll(m, -int(3 * sc), 0)
    if sc != 1:
        m = np.asarray(Image.fromarray(m.astype(np.uint8) * 255).resize((out_w, out_h), Image.BILINEAR)) > 60
    if with_letters:
        lt = np.asarray(Image.fromarray((letters * 255).astype(np.uint8)).resize((out_w, out_h), Image.BILINEAR),
                        dtype=np.float32) / 255
        return m, lt
    return m


def bubble_mask(a: np.ndarray, letters: np.ndarray | None = None) -> np.ndarray:
    """Маска «пузырей/плашек с текстом» (True), простая разметка связных белых областей (BFS)."""
    h, w = a.shape
    white = a > 232
    lab = np.zeros((h, w), dtype=np.int32)
    mask = np.zeros((h, w), dtype=bool)
    total = h * w
    cur = 0
    for y in range(0, h, 2):
        for x in range(0, w, 2):
            if not white[y, x] or lab[y, x]:
                continue
            cur += 1
            q = deque([(y, x)])
            lab[y, x] = cur
            pts_y, pts_x = [], []
            touches = False
            while q:
                cy, cx = q.popleft()
                pts_y.append(cy); pts_x.append(cx)
                if cy in (0, h - 1) or cx in (0, w - 1):
                    touches = True
                for ny, nx in ((cy + 1, cx), (cy - 1, cx), (cy, cx + 1), (cy, cx - 1)):
                    if 0 <= ny < h and 0 <= nx < w and white[ny, nx] and not lab[ny, nx]:
                        lab[ny, nx] = cur
                        q.append((ny, nx))
            n = len(pts_y)
            if n < total * 0.002 or n > total * 0.25:
                continue
            ys, xs = np.array(pts_y), np.array(pts_x)
            by0, by1, bx0, bx1 = ys.min(), ys.max() + 1, xs.min(), xs.max() + 1
            bbox = (by1 - by0) * (bx1 - bx0)
            fill = n / bbox
            holes = (~white[by0:by1, bx0:bx1]).mean()
            # в пузыре должны быть буквы; белые складки одежды, чашки и блики без букв — не пузырь
            if letters is not None and letters[by0:by1, bx0:bx1].mean() < 0.035:
                continue
            # пузырь: компактная белая область с «буквами» внутри
            if fill > 0.55 and 0.03 < holes < 0.40 and (by1 - by0) > 6 and (bx1 - bx0) > 6:
                mask[by0:by1, bx0:bx1] |= lab[by0:by1, bx0:bx1] == cur
                # буквы внутри тоже считаем пузырём
                mask[by0:by1, bx0:bx1] |= ~white[by0:by1, bx0:bx1] & (lab[by0:by1, bx0:bx1] == 0)
            elif touches and fill > 0.8 and holes > 0.03:
                mask[by0:by1, bx0:bx1] |= lab[by0:by1, bx0:bx1] == cur
    return mask


def _detail(a: np.ndarray) -> np.ndarray:
    gy = np.abs(np.diff(a, axis=0, prepend=a[:1]))
    gx = np.abs(np.diff(a, axis=1, prepend=a[:, :1]))
    return gx + gy


def _panel_score(a, det, bub, box, page_area):
    x0, y0, x1, y1 = box
    p = a[y0:y1, x0:x1]
    area = (x1 - x0) * (y1 - y0) / page_area
    contrast = float(p.std()) / 64.0
    detail = float(det[y0:y1, x0:x1].mean()) / 20.0
    bub_frac = float(bub[y0:y1, x0:x1].mean())
    white = float((p > 235).mean())
    return (area ** 0.6) * contrast * min(detail, 2.0) * (1 - bub_frac) ** 2 * (1 - 0.5 * max(0, white - 0.45)), bub_frac


def best_crop(a, det, bub, panel, aspect):
    """Окно с пропорцией aspect (w/h) внутри панели (или чуть шире, если панель уже нужного)."""
    x0, y0, x1, y1 = panel
    pw, ph = x1 - x0, y1 - y0
    H, W = a.shape
    if pw / ph > aspect:
        cw, ch = ph * aspect, ph
    else:
        cw, ch = pw, pw / aspect
    best, best_s = None, -1e9
    for scale in (1.0, 0.88, 0.76):
        w_, h_ = cw * scale, ch * scale
        for fy in np.linspace(0, 1, 7):
            for fx in np.linspace(0, 1, 7):
                bx0 = x0 + (pw - w_) * fx
                by0 = y0 + (ph - h_) * fy
                ix0, iy0, ix1, iy1 = int(bx0), int(by0), int(bx0 + w_), int(by0 + h_)
                if ix1 - ix0 < 8 or iy1 - iy0 < 8:
                    continue
                d = float(det[iy0:iy1, ix0:ix1].mean())
                b = float(bub[iy0:iy1, ix0:ix1].mean())
                # детальность — с пониженным весом краёв окна (то, что в центре, важнее)
                s = d * (1 - b) ** 3 - 6.0 * b
                s *= 1 + 0.10 * (1 - fy) + 0.06 * scale   # чуть выше и крупнее — лучше
                if s > best_s:
                    best_s, best = s, (ix0, iy0, ix1, iy1)
    return best, best_s


def _integral(x):
    return np.pad(x.astype(np.float64), ((1, 0), (1, 0))).cumsum(0).cumsum(1)


def _box_mean(ii, x0, y0, x1, y1):
    return (ii[y1, x1] - ii[y0, x1] - ii[y1, x0] + ii[y0, x0]) / max(1, (x1 - x0) * (y1 - y0))


def _gutter_runs(frac_light, frac_dark, thr=0.82):
    """Сколько полос-промежутков (≥2 подряд) внутри окна (без краевых 7%)."""
    n = len(frac_light)
    m = max(1, int(n * 0.07))
    g = (frac_light[m:n - m] >= thr) | (frac_dark[m:n - m] >= thr)
    runs, cur = 0, 0
    for v in g:
        cur = cur + 1 if v else 0
        if cur == 2:
            runs += 1
    return runs


def content_box(a: np.ndarray) -> tuple[int, int, int, int]:
    """Обрезать однотонные поля страницы (чёрная/белая кромка скана)."""
    h, w = a.shape

    def flat(v):
        return v.std() < 10 and (v.mean() < 45 or v.mean() > 228)
    x0, x1, y0, y1 = 0, w, 0, h
    while x0 < w // 4 and flat(a[:, x0]):
        x0 += 1
    while x1 > w * 3 // 4 and flat(a[:, x1 - 1]):
        x1 -= 1
    while y0 < h // 4 and flat(a[y0, :]):
        y0 += 1
    while y1 > h * 3 // 4 and flat(a[y1 - 1, :]):
        y1 -= 1
    pad = 2 if (x0 or y0 or x1 < w or y1 < h) else 0
    return (min(x0 + pad, w // 4), min(y0 + pad, h // 4), max(x1 - pad, w * 3 // 4), max(y1 - pad, h * 3 // 4))


def choose_art(pages: list[Path], aspect: float, page_index: int | None = None, search: int = 4,
               min_src_w: int = 0, region: tuple | None = None) -> ArtChoice:
    """Окно с пропорцией aspect (w/h) по самым выразительным местам первых страниц.

    page_index — 1-based номер страницы (из --cover-page) или None = искать в первых search.
    min_src_w — минимальная ширина окна в пикселях исходника (чтобы не растягивать сильнее ~2×).
    region — (x0, y0, x1, y1) в пикселях исходника страницы page_index: искать окно только в этой области
    (ручной выбор кадра, --cover-crop); окно сохраняет пропорцию, ничего не растягивается.
    """
    if region and not page_index:
        page_index = 1
    cand_pages = [pages[page_index - 1]] if page_index else pages[:search]
    best = None
    for pi, p in enumerate(cand_pages):
        try:
            a, s, src = _gray_small(p)
        except Exception:
            continue
        h, w = a.shape
        if not page_index and (h > 3 * w or w > h * 1.05):   # вебтун-кадр или разворот
            continue
        det = _detail(a)
        tm, lt = text_mask(a, p, with_letters=True)
        bub = bubble_mask(a, lt) | tm
        light, dark = a > 225, a < 30
        ii_det, ii_bub, ii_c = _integral(det), _integral(bub), _integral(a)
        ii_c2 = _integral(a * a)
        cs_l_x, cs_d_x = np.pad(light, ((0, 0), (1, 0))).cumsum(1), np.pad(dark, ((0, 0), (1, 0))).cumsum(1)
        cs_l_y, cs_d_y = np.pad(light, ((1, 0), (0, 0))).cumsum(0), np.pad(dark, ((1, 0), (0, 0))).cumsum(0)
        if w / h > aspect:
            pmw, pmh = h * aspect, h
        else:
            pmw, pmh = w, w / aspect
        min_w = min_src_w * s
        cb = content_box(a)
        regions = [(cb, 1.0)]
        for rb in find_panels(a) + panels_by_ink(a):
            rw, rh = rb[2] - rb[0], rb[3] - rb[1]
            if rw * rh >= 0.15 * w * h and rw * rh < 0.9 * w * h and rw >= 0.35 * w:
                regions.append((rb, 1.2))     # кадр целиком внутри панели — аккуратнее
        if region:
            rx = [int(round(v * s)) for v in region]
            rx = (max(0, rx[0]), max(0, rx[1]), min(w, rx[2]), min(h, rx[3]))
            if rx[2] - rx[0] < 10 or rx[3] - rx[1] < 10:
                raise ValueError(f"--cover-crop {region}: область вне страницы {src[0]}×{src[1]}")
            regions = [(rx, 1.0)]
            min_w = 0
        for (rx0, ry0, rx1, ry1), bonus in regions:
            rw, rh = rx1 - rx0, ry1 - ry0
            if rw / rh > aspect:
                mw, mh = rh * aspect, rh
            else:
                mw, mh = rw, rw / aspect
            for scale in (1.0, 0.86, 0.73, 0.62):
                ww, hh = mw * scale, mh * scale
                if ww < min_w and not (scale == 1.0 and bonus == 1.0):
                    continue
                rel = (ww * hh) / (pmw * pmh)
                for fy in np.linspace(0, 1, 9):
                    for fx in np.linspace(0, 1, 9):
                        x0, y0 = int(rx0 + (rw - ww) * fx), int(ry0 + (rh - hh) * fy)
                        x1, y1 = int(x0 + ww), int(y0 + hh)
                        if x1 - x0 < 10 or y1 - y0 < 10:
                            continue
                        d = _box_mean(ii_det, x0, y0, x1, y1)
                        b = _box_mean(ii_bub, x0, y0, x1, y1)
                        mu = _box_mean(ii_c, x0, y0, x1, y1)
                        sd = max(0.0, _box_mean(ii_c2, x0, y0, x1, y1) - mu * mu) ** 0.5
                        wl = (cs_l_x[y0:y1, x1] - cs_l_x[y0:y1, x0]) / (x1 - x0)
                        wd = (cs_d_x[y0:y1, x1] - cs_d_x[y0:y1, x0]) / (x1 - x0)
                        hl = (cs_l_y[y1, x0:x1] - cs_l_y[y0, x0:x1]) / (y1 - y0)
                        hd = (cs_d_y[y1, x0:x1] - cs_d_y[y0, x0:x1]) / (y1 - y0)
                        gut = _gutter_runs(wl, wd) + _gutter_runs(hl, hd)
                        sc = bonus * (rel ** 0.75) * (min(d, 40) / 20) * (sd / 64) * (1 - b) ** 8
                        sc *= 0.4 ** gut                # окно через промежуток между панелями = «каша»
                        if y0 < 0.09 * h:               # верх/низ страницы — заголовок главы и титры
                            sc *= 0.78
                        if y1 > 0.91 * h:
                            sc *= 0.78
                        sc *= 1 + 0.12 * (1 - fy)       # чуть выше лучше (лица, головы)
                        sc *= 1.0 - 0.06 * pi           # ранние страницы немного предпочтительнее
                        if best is None or sc > best[0]:
                            k = 1 / s
                            box = (int(x0 * k), int(y0 * k), min(src[0], int(x1 * k)), min(src[1], int(y1 * k)))
                            best = (sc, ArtChoice(p, box, tuple(int(v * k) for v in (rx0, ry0, rx1, ry1)),
                                                  round(sc, 3), f"{p.name}: {'область --cover-crop' if region else 'панель' if bonus > 1 else 'страница'}, "
                                                  f"окно {scale:.0%}, текст {b:.0%}, промежутков {gut}"))
    if best is None:
        p = pages[(page_index or 1) - 1]
        with Image.open(p) as im:
            W, H = im.size
        if W / H > aspect:
            cw = int(H * aspect); box = ((W - cw) // 2, 0, (W - cw) // 2 + cw, H)
        else:
            ch = int(W / aspect); box = (0, 0, W, ch)
        return ArtChoice(p, box, (0, 0, W, H), 0.0, f"{p.name}: целиком (подходящего окна нет)")
    return best[1]
