#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
collage.py — «накиданный» коллаж: картинки раскладываются на один лист,
как фотографии, разбросанные по столу (разные углы, частичное наложение,
белая рамка, мягкая тень).

Вызов из панели — функции layout / Masks / best_order_min_core / render
(и run_collage). CLI остаётся рабочим:

    python collage.py --input D:\\screens --out D:\\screens\\collage.png
    python collage.py --input D:\\screens --out D:\\screens\\collage2.png --seed 5 --order name
"""
import argparse
import json
import math
import os
import random
import re
import sys
import itertools
from pathlib import Path

try:
    from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps
except ImportError:
    sys.exit("Не найден Pillow. Установите: python -m pip install pillow")

# Размер печатной страницы склейки С-85: 1585x2316 px, 300 dpi
DEFAULT_W = 1585
DEFAULT_H = 2316
DEFAULT_DPI = 300

EXTS = (".png", ".jpg", ".jpeg", ".webp")
# Страницы главы (как layout.IMAGE_EXT), в том числе avif — для номера следующего файла.
PAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".avif"}
MAX_OUT = 0.03            # допустимый выход за лист (доля стороны листа)
SCALE_LO, SCALE_HI = 1.10, 1.30   # масштаб относительно «вписано в ячейку»
SCALE_MAX_OPT = 1.32      # относительно размера после boost
FIT_BOOST_MAX = 1.0       # без доп. увеличения (пропорции сохраняются, пустоты закрывает fill_gaps)

_LEAD_NUM = re.compile(r"^(\d+)")


# ---------------------------------------------------------------- утилиты
def parse_color(s):
    s = s.strip().lstrip("#")
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    if len(s) != 6:
        raise argparse.ArgumentTypeError("цвет задаётся как #rrggbb")
    try:
        return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        raise argparse.ArgumentTypeError("цвет задаётся как #rrggbb")


def color_rgb(s):
    """Тот же разбор цвета, но ValueError — для панели, не для argparse."""
    try:
        return parse_color(s if isinstance(s, str) else str(s))
    except argparse.ArgumentTypeError as e:
        raise ValueError(str(e))


def onoff(s):
    v = s.strip().lower()
    if v in ("on", "1", "true", "yes", "да", "вкл"):
        return True
    if v in ("off", "0", "false", "no", "нет", "выкл"):
        return False
    raise argparse.ArgumentTypeError("нужно on или off")


def natural_key(name):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def list_images(folder):
    files = []
    for n in os.listdir(folder):
        p = os.path.join(folder, n)
        if os.path.isfile(p) and os.path.splitext(n)[1].lower() in EXTS:
            files.append(p)
    files.sort(key=lambda p: natural_key(os.path.basename(p)))
    return files


def free_path(path):
    """Если файл существует — имя рядом: name_2.png, name_3.png ..."""
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    i = 2
    while os.path.exists("%s_%d%s" % (stem, i, ext)):
        i += 1
    return "%s_%d%s" % (stem, i, ext)


def _page_number(name):
    """Ведущие цифры имени: 001.png → (1, 3), 010-1.png → (10, 3). Без номера — None."""
    stem = os.path.splitext(os.path.basename(str(name)))[0]
    m = _LEAD_NUM.match(stem)
    if not m:
        return None
    return int(m.group(1)), len(m.group(1))


def _iter_images(folder, recurse):
    folder = Path(folder)
    if not folder.is_dir():
        return []
    if recurse:
        found = [p for p in folder.rglob("*") if p.is_file() and p.suffix.lower() in PAGE_EXT]
    else:
        found = [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in PAGE_EXT]
    return found


def next_free_page(chapter) -> Path:
    """Следующий свободный файл страницы в корне главы.

    Номер — на 1 больше максимального занятого. Заняты номера живых страниц
    и всего, что лежит в _deleted (включая _split_parts и имена из .deleted.json).
    Ширина номера и расширение — как у живой страницы с наибольшим номером
    (если живых номеров нет — как у удалённой). Существующий файл не перезаписывается.
    """
    chapter = Path(chapter)
    if not chapter.is_dir():
        raise ValueError("нет папки главы: %s" % chapter)
    live = _iter_images(chapter, False)
    deleted_root = chapter / "_deleted"
    deleted = _iter_images(deleted_root, True)
    extra_names = []
    jf = deleted_root / ".deleted.json"
    if jf.is_file():
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        for x in (data.get("items") or []):
            if not isinstance(x, dict):
                continue
            if x.get("name"):
                extra_names.append(str(x["name"]))
            if x.get("stored"):
                extra_names.append(str(x["stored"]))
    occupied = set()
    live_fmt = []
    del_fmt = []
    for p in live:
        num = _page_number(p.name)
        if not num:
            continue
        occupied.add(num[0])
        live_fmt.append((num[0], num[1], p.suffix.lower()))
    for p in deleted:
        num = _page_number(p.name)
        if not num:
            continue
        occupied.add(num[0])
        del_fmt.append((num[0], num[1], p.suffix.lower()))
    for nm in extra_names:
        num = _page_number(nm)
        if not num:
            continue
        occupied.add(num[0])
        ext = os.path.splitext(nm)[1].lower() or ".png"
        del_fmt.append((num[0], num[1], ext))
    if live_fmt:
        _n, width, ext = max(live_fmt, key=lambda t: t[0])
    elif del_fmt:
        _n, width, ext = max(del_fmt, key=lambda t: t[0])
    else:
        raise ValueError("в главе нет страниц, с которых можно взять формат имени")
    if ext not in PAGE_EXT:
        ext = ".png"
    n = (max(occupied) + 1) if occupied else 1
    while n <= 99999:
        width_n = max(width, len(str(n)))
        dest = chapter / ("%0*d%s" % (width_n, n, ext))
        if n not in occupied and not dest.exists():
            return dest
        occupied.add(n)
        n += 1
    raise ValueError("нет свободного номера страницы в %s" % chapter)


# ---------------------------------------------------------------- геометрия
def rect_corners(cx, cy, w, h, ang_deg):
    """Углы прямоугольника w×h, повёрнутого как в PIL rotate(+ang) — против часовой."""
    a = math.radians(ang_deg)
    c, s = math.cos(a), math.sin(a)
    return [(cx + dx * c + dy * s, cy - dx * s + dy * c)
            for dx, dy in ((-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2))]


def poly_bounds(pts):
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return min(xs), min(ys), max(xs), max(ys)


def clip_poly_rect(poly, x0, y0, x1, y1):
    """Обрезка выпуклого многоугольника прямоугольником (Сазерленд — Ходжман)."""
    def clip(pts, inside, intersect):
        out = []
        if not pts:
            return out
        prev = pts[-1]
        for cur in pts:
            if inside(cur):
                if not inside(prev):
                    out.append(intersect(prev, cur))
                out.append(cur)
            elif inside(prev):
                out.append(intersect(prev, cur))
            prev = cur
        return out

    def ix(p, q, x):
        if q[0] == p[0]:
            return (x, p[1])
        t = (x - p[0]) / (q[0] - p[0])
        return (x, p[1] + t * (q[1] - p[1]))

    def iy(p, q, y):
        if q[1] == p[1]:
            return (p[0], y)
        t = (y - p[1]) / (q[1] - p[1])
        return (p[0] + t * (q[0] - p[0]), y)

    pts = list(poly)
    pts = clip(pts, lambda p: p[0] >= x0, lambda p, q: ix(p, q, x0))
    pts = clip(pts, lambda p: p[0] <= x1, lambda p, q: ix(p, q, x1))
    pts = clip(pts, lambda p: p[1] >= y0, lambda p, q: iy(p, q, y0))
    pts = clip(pts, lambda p: p[1] <= y1, lambda p, q: iy(p, q, y1))
    return pts


def poly_area(pts):
    if len(pts) < 3:
        return 0.0
    a = 0.0
    for i in range(len(pts)):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % len(pts)]
        a += x1 * y2 - x2 * y1
    return abs(a) / 2


def item_inside_fraction(it, W, H):
    """Доля площади картинки, попавшая на лист (1.0 — целиком на листе)."""
    own = it.fw * it.fh
    if own <= 0:
        return 1.0
    return poly_area(clip_poly_rect(it.corners(), 0, 0, W, H)) / own


def cnt(mask_l):
    """Число ненулевых пикселей в маске L (0/255)."""
    return mask_l.histogram()[255]


class Item:
    def __init__(self, path, img):
        self.path = path
        self.img = img
        self.aspect = img.width / float(img.height or 1)
        self.angle = 0.0
        self.cx = 0.0
        self.cy = 0.0
        self.fw = 0.0        # ширина с рамкой, до поворота
        self.fh = 0.0        # высота с рамкой, до поворота
        self.base_fw = 1.0   # размер «вписано в ячейку» (с рамкой)
        self.base_fh = 1.0
        self.slot = (0, 0, 1, 1)
        self.angle_max = 12.0
        self.boost = 1.0

    @property
    def rel_scale(self):
        return self.fw / self.base_fw if self.base_fw else 1.0

    def corners(self):
        return rect_corners(self.cx, self.cy, self.fw, self.fh, self.angle)

    def snapshot(self):
        return (self.cx, self.cy, self.fw, self.fh)

    def restore(self, s):
        self.cx, self.cy, self.fw, self.fh = s


def build_items(paths):
    items = []
    for p in paths:
        try:
            im = Image.open(p)
            im = ImageOps.exif_transpose(im)
            im.load()
            if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                im = im.convert("RGBA")
            else:
                im = im.convert("RGB")
        except Exception as e:
            print("Пропущено (не читается): %s — %s" % (p, e))
            continue
        items.append(Item(p, im))
    return items


# ---------------------------------------------------------------- сетка
def compositions(n, parts, max_part):
    if parts == 1:
        if 1 <= n <= max_part:
            yield (n,)
        return
    for first in range(1, min(max_part, n - parts + 1) + 1):
        for rest in compositions(n - first, parts - 1, max_part):
            yield (first,) + rest


def make_slots(counts, W, H):
    R = len(counts)
    row_h = H / float(R)
    slots = []
    for r, c in enumerate(counts):
        for j in range(c):
            slots.append((j * W / float(c), r * row_h, (j + 1) * W / float(c), (r + 1) * row_h))
    return slots


def contain_size(aspect, slot, border):
    """Размер картинки с рамкой, при котором сама картинка (без рамки) вписана в ячейку."""
    x0, y0, x1, y1 = slot
    cw, ch = max(1.0, x1 - x0 - 2 * border), max(1.0, y1 - y0 - 2 * border)
    w = cw
    h = w / aspect if aspect else ch
    if h > ch:
        h = ch
        w = h * aspect
    return w + 2 * border, h + 2 * border


def best_assignment(items, slots, border):
    """Распределить картинки по ячейкам (порядок чтения: сверху вниз, слева направо),
    максимизируя сумму log(площади вписанной картинки). Точный DP по подмножествам при n<=14,
    иначе — жадно с улучшениями."""
    n = len(items)
    gain = [[0.0] * n for _ in range(n)]
    for si, s in enumerate(slots):
        for ii, it in enumerate(items):
            fw, fh = contain_size(it.aspect, s, border)
            gain[si][ii] = math.log(max(1.0, (fw - 2 * border) * (fh - 2 * border)))
    if n <= 14:
        size = 1 << n
        NEG = float("-inf")
        dp = [NEG] * size
        par = [None] * size
        dp[0] = 0.0
        for mask in range(size):
            if dp[mask] == NEG:
                continue
            si = bin(mask).count("1")
            if si >= n:
                continue
            for ii in range(n):
                if mask & (1 << ii):
                    continue
                nm = mask | (1 << ii)
                v = dp[mask] + gain[si][ii]
                if v > dp[nm]:
                    dp[nm] = v
                    par[nm] = (mask, ii)
        mask = size - 1
        order = [0] * n
        while mask:
            pm, ii = par[mask]
            si = bin(pm).count("1")
            order[si] = ii
            mask = pm
        return order, dp[size - 1]
    order = []
    used = set()
    for si in range(n):
        best = max((ii for ii in range(n) if ii not in used), key=lambda ii: gain[si][ii])
        used.add(best)
        order.append(best)
    return order, sum(gain[si][ii] for si, ii in enumerate(order))


def choose_layout(items, W, H, rng, border):
    n = len(items)
    if n == 1:
        return [(0.0, [1], items[:])]
    cands = []
    for R in range(1, n + 1):
        max_part = max(2, int(math.ceil(n / float(R))) + 2)
        for counts in compositions(n, R, max_part):
            slots = make_slots(counts, W, H)
            order, g = best_assignment(items, slots, border)
            logs = []
            for si, ii in enumerate(order):
                fw, fh = contain_size(items[ii].aspect, slots[si], border)
                logs.append(math.log(max(1.0, (fw - 2 * border) * (fh - 2 * border))))
            mean = sum(logs) / n
            std = math.sqrt(sum((x - mean) ** 2 for x in logs) / n)
            score = mean - 0.5 * std - 0.04 * (max(counts) - min(counts))
            cands.append((score, counts, order))
    cands.sort(key=lambda t: -t[0])
    uniq = []
    seen = set()
    for s, counts, order in cands:
        key = tuple(counts)
        if key in seen:
            continue
        seen.add(key)
        uniq.append((s, list(counts), [items[i] for i in order]))
    return uniq


# ---------------------------------------------------------------- оценка раскладки
class Masks:
    """Уменьшенные растровые маски: вся картинка и её центральная часть."""

    def __init__(self, items, W, H, ds_target=170, core=0.42):
        self.W, self.H = W, H
        self.ds = max(1, int(round(max(W, H) / float(ds_target))))
        self.w = max(1, W // self.ds)
        self.h = max(1, H // self.ds)
        m = max(1, int(round(0.03 * min(self.w, self.h))))
        e = Image.new("L", (self.w, self.h), 0)
        d = ImageDraw.Draw(e)
        d.rectangle([0, 0, self.w - 1, m - 1], fill=255)
        d.rectangle([0, self.h - m, self.w - 1, self.h - 1], fill=255)
        d.rectangle([0, 0, m - 1, self.h - 1], fill=255)
        d.rectangle([self.w - m, 0, self.w - 1, self.h - 1], fill=255)
        self.edge = e
        self.edge_total = max(1, cnt(e))
        self.core = core
        self.full = {}
        self.corem = {}
        for it in items:
            self.update(it)

    def _poly(self, pts):
        m = Image.new("L", (self.w, self.h), 0)
        ImageDraw.Draw(m).polygon([(x / self.ds, y / self.ds) for x, y in pts], fill=255)
        return m

    def update(self, it):
        self.full[id(it)] = self._poly(it.corners())
        self.corem[id(it)] = self._poly(
            rect_corners(it.cx, it.cy, it.fw * self.core, it.fh * self.core, it.angle))

    def background(self, items):
        u = Image.new("L", (self.w, self.h), 0)
        for it in items:
            u = ImageChops.lighter(u, self.full[id(it)])
        total = self.w * self.h
        bg = (u.size[0] * u.size[1] - cnt(u)) / float(total)
        eb = cnt(ImageChops.darker(ImageChops.invert(u), self.edge)) / float(self.edge_total)
        return bg, eb

    def core_cover_matrix(self, items):
        """cov[i][j] — доля центра картинки i, накрытая картинкой j (i != j)."""
        n = len(items)
        cov = [[0.0] * n for _ in range(n)]
        areas = [max(1, cnt(self.corem[id(it)])) for it in items]
        for i in range(n):
            for j in range(n):
                if i == j:
                    continue
                inter = ImageChops.darker(self.corem[id(items[i])], self.full[id(items[j])])
                cov[i][j] = cnt(inter) / float(areas[i])
        return cov


def _side_mids(it):
    """Середины левой, правой, верхней и нижней сторон (координаты листа)."""
    a = math.radians(it.angle)
    c = math.cos(a)
    lx = it.cx - (it.fw / 2.0) * c
    rx = it.cx + (it.fw / 2.0) * c
    ty = it.cy - (it.fh / 2.0) * c
    by = it.cy + (it.fh / 2.0) * c
    return lx, rx, ty, by


def _slot_touch(it, W, H):
    x0, y0, x1, y1 = it.slot
    return (x0 <= 1.0, x1 >= W - 1.0, y0 <= 1.0, y1 >= H - 1.0)


def _scale_to_overflow_box(it, W, H):
    x0, y0, x1, y1 = poly_bounds(it.corners())
    bw, bh = max(1e-6, x1 - x0), max(1e-6, y1 - y0)
    lim_w = W * (1 + 2 * MAX_OUT)
    lim_h = H * (1 + 2 * MAX_OUT)
    s = min(1.0, lim_w / bw, lim_h / bh)
    if s < 1.0:
        it.fw *= s
        it.fh *= s
    return s


def _shift_inside(it, W, H):
    x0, y0, x1, y1 = poly_bounds(it.corners())
    dx = dy = 0.0
    if x0 < -MAX_OUT * W:
        dx = -MAX_OUT * W - x0
    if x1 + dx > W * (1 + MAX_OUT):
        dx = W * (1 + MAX_OUT) - x1
    if y0 < -MAX_OUT * H:
        dy = -MAX_OUT * H - y0
    if y1 + dy > H * (1 + MAX_OUT):
        dy = H * (1 + MAX_OUT) - y1
    it.cx += dx
    it.cy += dy


def tuck_edges(it, W, H):
    """Закрыть кромку листа серединой стороны, а не углом повёрнутой карточки.

    Полоска фона слева посередине получается так. У повёрнутого прямоугольника
    угол торчит дальше середины стороны на (fh/2)·sin(угла). clamp_overflow
    сдвигает карточку, пока этот угол не окажется в пределах 3 % листа, и
    середина левой стороны остаётся внутри — узкая вертикальная дыра.
    fill_gaps её часто не закрывает: масштаб упёрт в SCALE_MAX_OPT, а
    cheap_cost штрафует перекрытие центра сильнее, чем тонкую дыру у кромки.
    На уменьшенной маске (~170 px) такая полоска ещё и тоньше порога связной
    области. Здесь для ячейки у края листа угол уменьшается, пока выступ
    влезает в 3 %, и середина стороны доводится до края. Сдвиг к дыре внутри
    листа не отменяется. Правило 3 % не ослабляется.
    """
    touch_l, touch_r, touch_t, touch_b = _slot_touch(it, W, H)
    if not (touch_l or touch_r or touch_t or touch_b):
        return
    # Запас на растр поворота, чтобы угол не вылез за 3 %, когда середина уже за краем.
    pad = 4.0
    for _ in range(6):
        s = abs(math.sin(math.radians(it.angle)))
        over = 0.0
        if touch_l or touch_r:
            over = max(over, (it.fh / 2.0) * s - max(0.0, MAX_OUT * W - pad))
        if touch_t or touch_b:
            over = max(over, (it.fw / 2.0) * s - max(0.0, MAX_OUT * H - pad))
        if over <= 0.5:
            break
        it.angle *= 0.72
    lx, rx, ty, by = _side_mids(it)
    if touch_l and touch_r:
        it.cx += ((-pad - lx) + (W + pad - rx)) / 2.0
    elif touch_l and lx > -pad:
        it.cx -= lx + pad
    elif touch_r and rx < W + pad:
        it.cx += (W + pad) - rx
    lx, rx, ty, by = _side_mids(it)
    if touch_t and touch_b:
        it.cy += ((-pad - ty) + (H + pad - by)) / 2.0
    elif touch_t and ty > -pad:
        it.cy -= ty + pad
    elif touch_b and by < H + pad:
        it.cy += (H + pad) - by


def clamp_overflow(it, W, H):
    """Картинка (её повёрнутый прямоугольник) не выходит за лист больше чем на MAX_OUT.

    После обычного масштаба и сдвига ячейка у края ещё подтягивается серединой
    стороны (tuck_edges): иначе слева посередине остаётся полоска фона.
    """
    _scale_to_overflow_box(it, W, H)
    _shift_inside(it, W, H)
    tuck_edges(it, W, H)
    for _ in range(4):
        x0, y0, x1, y1 = poly_bounds(it.corners())
        if (x0 >= -MAX_OUT * W - 0.5 and x1 <= W * (1 + MAX_OUT) + 0.5
                and y0 >= -MAX_OUT * H - 0.5 and y1 <= H * (1 + MAX_OUT) + 0.5):
            return
        it.angle *= 0.75
        _scale_to_overflow_box(it, W, H)
        tuck_edges(it, W, H)
    # Угол уже почти нулевой, а прямоугольник всё ещё шире листа — только тогда
    # сдвигаем внутрь. Повторный сдвиг после tuck снова открыл бы середину стороны.
    _shift_inside(it, W, H)


# ---------------------------------------------------------------- раскладка
def place_initial(ordered, counts, W, H, rng, border, angle_max):
    slots = make_slots(counts, W, H)
    out = []
    for it, s in zip(ordered, slots):
        it.slot = s
        it.base_fw, base_fh = contain_size(it.aspect, s, border)
        it.base_fh = base_fh
        f = rng.uniform(SCALE_LO, SCALE_HI)
        it.boost = 1.0
        it.fw = it.base_fw * f
        it.fh = base_fh * f
        if angle_max <= 0:
            it.angle = 0.0
        else:
            it.angle = rng.choice((-1, 1)) * rng.uniform(0.35 * angle_max, angle_max)
        it.angle_max = angle_max
        x0, y0, x1, y1 = s
        it.cx = (x0 + x1) / 2 + rng.uniform(-0.03, 0.03) * (x1 - x0)
        it.cy = (y0 + y1) / 2 + rng.uniform(-0.03, 0.03) * (y1 - y0)
        clamp_overflow(it, W, H)
        out.append(it)
    return out


def layout_score(items, W, H, order_mode):
    masks = Masks(items, W, H)
    _, minc, _ = best_order_min_core(masks, items, order_mode, random.Random(0))
    bg, eb = masks.background(items)
    corners = sheet_corners_covered(items, W, H)
    return -(6.0 * bg + 4.0 * eb) - 3.0 * max(0.0, 0.85 - minc) - 0.08 * (4 - corners)


def layout(items, W, H, rng, border, angle_max, order_mode="random", grid_candidates=3):
    cands = choose_layout(items, W, H, rng, border)
    head = cands[:grid_candidates]
    if len(cands) > grid_candidates and rng.random() < 0.5:
        head = head[:-1] + [rng.choice(cands[grid_candidates:grid_candidates + 3])]
    best = None
    for gi, (_, counts, ordered) in enumerate(head):
        trial = [copy_item(it) for it in ordered]
        sub = random.Random(rng.randrange(1 << 30))
        place_initial(trial, counts, W, H, sub, border, angle_max)
        optimize(trial, W, H, sub, order_mode, restarts=1)
        sc = layout_score(trial, W, H, order_mode)
        if best is None or sc > best[0]:
            best = (sc, counts, trial)
    _, counts, trial = best
    items[:] = trial
    return counts


def copy_item(it):
    return Item(it.path, it.img)


def sheet_corners_covered(items, W, H):
    """Сколько углов листа накрыто какой-нибудь картинкой (с небольшим отступом внутрь)."""
    eps_x, eps_y = 0.004 * W, 0.004 * H
    pts = [(eps_x, eps_y), (W - eps_x, eps_y), (eps_x, H - eps_y), (W - eps_x, H - eps_y)]
    n = 0
    for p in pts:
        for it in items:
            if point_in_poly(p, it.corners()):
                n += 1
                break
    return n


def point_in_poly(p, poly):
    x, y = p
    inside = False
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if (y1 > y) != (y2 > y):
            xin = (x2 - x1) * (y - y1) / (y2 - y1) + x1
            if x < xin:
                inside = not inside
    return inside


def state_of(items):
    return [(it.cx, it.cy, it.fw, it.fh, it.angle) for it in items]


def restore_state(items, st):
    for it, s in zip(items, st):
        it.cx, it.cy, it.fw, it.fh, it.angle = s


def order_scores(masks, items, orders):
    """Для каждого порядка наложения (снизу вверх) — видимая доля центра каждой картинки."""
    res = []
    for order in orders:
        top = Image.new("L", (masks.w, masks.h), 0)
        for pos, idx in enumerate(order, start=1):
            top.paste(pos, (0, 0), masks.full[id(items[idx])])
        vis = []
        for pos, idx in enumerate(order, start=1):
            cm = masks.corem[id(items[idx])]
            cc = cnt(cm)
            if cc == 0:
                vis.append(1.0)
                continue
            t = ImageChops.multiply(top, cm)
            vis.append(t.histogram()[pos] / float(cc))
        res.append(vis)
    return res


def candidate_orders(items, mode, rng, tries=3000):
    n = len(items)
    if mode == "name":
        idx = sorted(range(n), key=lambda i: natural_key(os.path.basename(items[i].path)))
        return [idx]
    if n <= 7:
        return [list(p) for p in itertools.permutations(range(n))]
    out = []
    base = list(range(n))
    for _ in range(tries):
        p = base[:]
        rng.shuffle(p)
        out.append(p)
    return out


def choose_order(masks, items, mode, rng):
    orders = candidate_orders(items, mode, rng)
    scores = order_scores(masks, items, orders)
    ranked = []
    for o, v in zip(orders, scores):
        key = (round(min(v), 3), round(sum(v), 3))
        ranked.append((key, o))
    ranked.sort(key=lambda t: t[0], reverse=True)
    top = ranked[0][0][0]
    good = [o for k, o in ranked if k[0] >= top - 0.02]
    return rng.choice(good), ranked[0][0][0]


def best_order_min_core(masks, items, order_mode, rng, tries=200):
    """Лучший достижимый минимум видимого центра по допустимым порядкам наложения."""
    orders = candidate_orders(items, order_mode, rng, tries)
    scores = order_scores(masks, items, orders)
    best_i = max(range(len(orders)), key=lambda k: (round(min(scores[k]), 3), round(sum(scores[k]), 3)))
    top = min(scores[best_i])
    good = [orders[k] for k in range(len(orders)) if min(scores[k]) >= top - 0.02]
    return rng.choice(good), top, scores[best_i]


def cheap_cost(items, masks, W, H):
    """Быстрая оценка без перебора порядков: фон, края, углы и «взаимные» перекрытия центров."""
    bg, eb = masks.background(items)
    cov = masks.core_cover_matrix(items)
    n = len(items)
    cpen = 0.0
    for i in range(n):
        worst = 0.0
        for j in range(n):
            if i == j:
                continue
            if cov[i][j] > 0.02 and cov[j][i] > 0.02:
                worst += min(cov[i][j], cov[j][i])
        if worst > 0.1:
            cpen += (worst - 0.1) * 3.0
    corners = sheet_corners_covered(items, W, H)
    return 5.0 * bg + 3.0 * eb + cpen + 0.12 * (4 - corners)


def descend(items, masks, W, H):
    best = cheap_cost(items, masks, W, H)
    step = 0.05
    for _ in range(40):
        improved = False
        for it in items:
            x0, y0, x1, y1 = it.slot
            cw, ch = x1 - x0, y1 - y0
            sx, sy = step * cw, step * ch
            trials = [(dx * sx, dy * sy, 1.0, 0.0) for dx, dy in
                      ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (-1, -1), (1, -1), (-1, 1))]
            trials += [(0, 0, 1.04, 0.0), (0, 0, 0.97, 0.0), (0, 0, 1.0, 2.0), (0, 0, 1.0, -2.0)]
            for dx, dy, sc, da in trials:
                snap = (it.cx, it.cy, it.fw, it.fh, it.angle)
                old_rel = it.rel_scale
                it.cx += dx
                it.cy += dy
                if sc != 1.0:
                    new_rel = old_rel * sc
                    if new_rel > SCALE_MAX_OPT * it.boost or new_rel < SCALE_LO * 0.9 * it.boost:
                        it.cx, it.cy, it.fw, it.fh, it.angle = snap
                        continue
                    it.fw *= sc
                    it.fh *= sc
                if da:
                    na = it.angle + da
                    if abs(na) > it.angle_max + 1e-6 or abs(na) < 0.3 * it.angle_max:
                        it.cx, it.cy, it.fw, it.fh, it.angle = snap
                        continue
                    it.angle = na
                clamp_overflow(it, W, H)
                masks.update(it)
                c = cheap_cost(items, masks, W, H)
                if c < best - 1e-6:
                    best = c
                    improved = True
                else:
                    it.cx, it.cy, it.fw, it.fh, it.angle = snap
                    masks.update(it)
        if not improved:
            step *= 0.5
            if step < 0.008:
                break
    return best


def background_mask(masks, items):
    u = Image.new("L", (masks.w, masks.h), 0)
    for it in items:
        u = ImageChops.lighter(u, masks.full[id(it)])
    return ImageChops.invert(u)


def components(mask, min_px=1):
    """Связные области фона (по сетке уменьшенного растра)."""
    w, h = mask.size
    data = mask.load()
    seen = [[False] * w for _ in range(h)]
    comps = []
    for y in range(h):
        for x in range(w):
            if data[x, y] and not seen[y][x]:
                stack = [(x, y)]
                seen[y][x] = True
                pts = []
                while stack:
                    cx, cy = stack.pop()
                    pts.append((cx, cy))
                    for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
                        if 0 <= nx < w and 0 <= ny < h and data[nx, ny] and not seen[ny][nx]:
                            seen[ny][nx] = True
                            stack.append((nx, ny))
                if len(pts) >= min_px:
                    comps.append(pts)
    comps.sort(key=len, reverse=True)
    return comps


def _touches_border(pts, w, h):
    return any(x <= 1 or y <= 1 or x >= w - 2 or y >= h - 2 for x, y in pts)


def fill_gaps(items, masks, W, H, max_iter=25):
    """Закрыть оставшиеся пустоты: подвинуть/увеличить ближайшую картинку в сторону пустоты.

    Дыра у кромки принимается, даже если cheap_cost против: штраф за перекрытие
    центра раньше оставлял полоску фона. min_px=1 — узкая полоска на маске не теряется.
    """
    for _ in range(max_iter):
        bgm = background_mask(masks, items)
        comps = components(bgm, min_px=1)
        if not comps:
            return
        base = cheap_cost(items, masks, W, H)
        bg_px = cnt(bgm)
        moved = False
        for pts in comps[:4]:
            touch = _touches_border(pts, masks.w, masks.h)
            # Крупная дыра в середине: cheap_cost её не закрывает (штраф за центры
            # больше выигрыша по фону), поэтому такое уменьшение фона принимаем отдельно.
            real = len(pts) * masks.ds * masks.ds
            cover = touch or real >= 0.0008 * W * H
            gx = (sum(p[0] for p in pts) / len(pts) + 0.5) * masks.ds
            gy = (sum(p[1] for p in pts) / len(pts) + 0.5) * masks.ds
            near = sorted(items, key=lambda it: (it.cx - gx) ** 2 + (it.cy - gy) ** 2)[:4]
            for it in near:
                vx, vy = gx - it.cx, gy - it.cy
                norm = math.hypot(vx, vy) or 1.0
                vx, vy = vx / norm, vy / norm
                x0, y0, x1, y1 = it.slot
                step = 0.04 * math.hypot(x1 - x0, y1 - y0)
                trials = [(vx * step, vy * step, 1.0), (vx * step * 2, vy * step * 2, 1.0),
                          (0, 0, 1.04), (vx * step, vy * step, 1.04), (0, 0, 1.08)]
                if cover:
                    trials += [(vx * step * 4, vy * step * 4, 1.0),
                               ((gx - it.cx) * 0.45, (gy - it.cy) * 0.45, 1.0),
                               (vx * step * 2, vy * step * 2, 1.18),
                               (0, 0, 1.22)]
                for dx, dy, sc in trials:
                    snap = (it.cx, it.cy, it.fw, it.fh, it.angle)
                    if sc != 1.0 and not cover:
                        new_rel = it.rel_scale * sc
                        if new_rel > SCALE_MAX_OPT * it.boost or new_rel < SCALE_LO * 0.9 * it.boost:
                            continue
                    it.cx += dx
                    it.cy += dy
                    it.fw *= sc
                    it.fh *= sc
                    clamp_overflow(it, W, H)
                    masks.update(it)
                    c = cheap_cost(items, masks, W, H)
                    new_bg = cnt(background_mask(masks, items))
                    if c < base - 1e-6 or (cover and new_bg < bg_px):
                        base = c
                        bg_px = new_bg
                        moved = True
                        break
                    it.cx, it.cy, it.fw, it.fh, it.angle = snap
                    masks.update(it)
                if moved:
                    break
            if moved:
                break
        if not moved:
            return


def close_background(items, masks, W, H, max_iter=24, min_frac=0.00035):
    """Добить пустоты, если fill_gaps остановился на штрафе cheap_cost.

    Принимается любой сдвиг, который уменьшает число пикселей фона — и у края,
    и в дыре посередине. Выход за лист по-прежнему режет clamp_overflow (3 %).
    """
    for _ in range(max_iter):
        bgm = background_mask(masks, items)
        bg_n = cnt(bgm)
        if bg_n * masks.ds * masks.ds < min_frac * W * H:
            return
        comps = components(bgm, min_px=1)
        if not comps:
            return
        comps.sort(key=lambda pts: (not _touches_border(pts, masks.w, masks.h), -len(pts)))
        moved = False
        for pts in comps[:5]:
            real = len(pts) * masks.ds * masks.ds
            if real < 6 and not _touches_border(pts, masks.w, masks.h):
                continue
            gx = (sum(p[0] for p in pts) / len(pts) + 0.5) * masks.ds
            gy = (sum(p[1] for p in pts) / len(pts) + 0.5) * masks.ds
            near = sorted(items, key=lambda it: (it.cx - gx) ** 2 + (it.cy - gy) ** 2)[:4]
            for it in near:
                vx, vy = gx - it.cx, gy - it.cy
                norm = math.hypot(vx, vy) or 1.0
                vx, vy = vx / norm, vy / norm
                step = 0.06 * min(W, H)
                trials = [((gx - it.cx) * 0.55, (gy - it.cy) * 0.55, 1.0, 0.0),
                          (vx * step, vy * step, 1.12, 0.0),
                          (vx * step * 0.4, vy * step * 0.4, 1.22, 0.0),
                          (0.0, 0.0, 1.28, 0.0)]
                if abs(it.angle) > 1.0:
                    trials.append((vx * step * 0.5, vy * step * 0.5, 1.08,
                                   -math.copysign(min(4.0, abs(it.angle) * 0.5), it.angle)))
                for dx, dy, sc, da in trials:
                    snap = (it.cx, it.cy, it.fw, it.fh, it.angle)
                    it.cx += dx
                    it.cy += dy
                    it.fw *= sc
                    it.fh *= sc
                    it.angle += da
                    clamp_overflow(it, W, H)
                    masks.update(it)
                    nb = cnt(background_mask(masks, items))
                    if nb < bg_n:
                        bg_n = nb
                        moved = True
                        break
                    it.cx, it.cy, it.fw, it.fh, it.angle = snap
                    masks.update(it)
                if moved:
                    break
            if moved:
                break
        if not moved:
            return


def optimize(items, W, H, rng, order_mode="random", restarts=2):
    base_state = state_of(items)
    best = None
    for r in range(restarts):
        restore_state(items, base_state)
        if r > 0:
            for it in items:
                x0, y0, x1, y1 = it.slot
                it.cx += rng.uniform(-0.06, 0.06) * (x1 - x0)
                it.cy += rng.uniform(-0.06, 0.06) * (y1 - y0)
                if it.angle_max > 0:
                    it.angle = rng.choice((-1, 1)) * rng.uniform(0.35 * it.angle_max, it.angle_max)
                clamp_overflow(it, W, H)
        masks = Masks(items, W, H)
        descend(items, masks, W, H)
        fill_gaps(items, masks, W, H)
        close_background(items, masks, W, H)
        # Грубая маска (~170 px) не видит щель в 10–20 px: на листе она уже заметна.
        # Второй проход — сетка около 3 px, чтобы добить и левую полоску, и шов между карточками.
        fine = Masks(items, W, H, ds_target=min(max(W, H), 720))
        close_background(items, fine, W, H, max_iter=16, min_frac=0.00002)
        _, minc, _ = best_order_min_core(masks, items, order_mode, random.Random(0))
        bg, eb = masks.background(items)
        score = -(5.0 * bg + 3.0 * eb) - 4.0 * max(0.0, 0.85 - minc)
        if best is None or score > best[0]:
            best = (score, state_of(items))
    restore_state(items, best[1])


# ---------------------------------------------------------------- отрисовка
def make_framed(it, border):
    b = int(round(border))
    iw = max(1, int(round(it.fw)) - 2 * b)
    ih = max(1, int(round(it.fh)) - 2 * b)
    im = it.img.resize((iw, ih), Image.LANCZOS)
    framed = Image.new("RGBA", (iw + 2 * b, ih + 2 * b), (255, 255, 255, 255))
    if im.mode == "RGBA":
        framed.paste(im, (b, b), im)
    else:
        framed.paste(im, (b, b))
    if abs(it.angle) > 0.01:
        framed = framed.rotate(it.angle, resample=Image.BICUBIC, expand=True)
    return framed


def make_shadow(framed, blur, opacity):
    alpha = framed.split()[3]
    pad = int(blur * 3) + 2
    big = Image.new("RGBA", (framed.width + 2 * pad, framed.height + 2 * pad), (0, 0, 0, 0))
    dark = Image.new("RGBA", framed.size, (0, 0, 0, int(255 * opacity)))
    big.paste(dark, (pad, pad), alpha)
    return big.filter(ImageFilter.GaussianBlur(blur)), pad


def paste_rgba(canvas, im, x, y):
    W, H = canvas.size
    sx0, sy0 = max(0, -x), max(0, -y)
    sx1, sy1 = min(im.width, W - x), min(im.height, H - y)
    if sx1 <= sx0 or sy1 <= sy0:
        return
    canvas.alpha_composite(im.crop((sx0, sy0, sx1, sy1)), (x + sx0, y + sy0))


def render(order, W, H, bg, border, shadow):
    canvas = Image.new("RGBA", (W, H), tuple(bg) + (255,))
    blur = max(2.0, W * 0.010)
    off = max(2.0, W * 0.005)
    for it in order:
        framed = make_framed(it, border)
        px = int(round(it.cx - framed.width / 2))
        py = int(round(it.cy - framed.height / 2))
        if shadow:
            sh, pad = make_shadow(framed, blur, 0.40)
            paste_rgba(canvas, sh, px - pad + int(round(off)), py - pad + int(round(off * 1.3)))
        paste_rgba(canvas, framed, px, py)
    return canvas.convert("RGB")


def run_collage(paths, width, height, seed, border=None, angle=12.0, order="random",
                bg=None, shadow=True):
    """Собрать лист. paths — файлы в нужном порядке. Возвращает (RGB-картинку, сведения)."""
    if bg is None:
        bg = (0xE9, 0xE6, 0xE1)
    W, H = int(width), int(height)
    if W < 50 or H < 50:
        raise ValueError("Слишком маленький лист")
    if border is None:
        border = round(W * 0.015)
    border = float(border)
    if order not in ("random", "name"):
        raise ValueError("порядок: random или name")
    rng = random.Random(int(seed))
    items = build_items(list(paths))
    if not items:
        raise ValueError("Ни одна картинка не прочиталась")
    counts = layout(items, W, H, rng, border, abs(float(angle)), order)
    masks = Masks(items, W, H)
    idx_order, minc, _vis = best_order_min_core(masks, items, order, rng)
    image = render([items[i] for i in idx_order], W, H, tuple(bg), border, bool(shadow))
    return image, {"counts": list(counts), "seed": int(seed), "width": image.width,
                   "height": image.height, "min_core": minc, "n": len(items)}


# ---------------------------------------------------------------- main
def main(argv=None):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    ap = argparse.ArgumentParser(
        description="Коллаж «накиданные фото» из картинок папки на один лист.")
    ap.add_argument("--input", required=True, help="папка с картинками (png/jpg/webp)")
    ap.add_argument("--out", required=True, help="выходной файл (.png по умолчанию)")
    ap.add_argument("--width", type=int, default=DEFAULT_W,
                    help="ширина листа, px (по умолчанию %d — страница С-85)" % DEFAULT_W)
    ap.add_argument("--height", type=int, default=DEFAULT_H,
                    help="высота листа, px (по умолчанию %d — страница С-85)" % DEFAULT_H)
    ap.add_argument("--bg", type=parse_color, default=parse_color("#e9e6e1"),
                    help="цвет фона, по умолчанию #e9e6e1")
    ap.add_argument("--angle", type=float, default=12.0,
                    help="максимальный угол поворота, град (по умолчанию 12)")
    ap.add_argument("--seed", type=int, default=None, help="зерно случайности (повторяемый результат)")
    ap.add_argument("--border", type=float, default=None,
                    help="белая рамка, px (по умолчанию ~1.5%% ширины листа)")
    ap.add_argument("--shadow", type=onoff, default=True, help="тень: on/off (по умолчанию on)")
    ap.add_argument("--order", choices=["random", "name"], default="random",
                    help="порядок наложения: random (по умолчанию) или name (по имени файла)")
    ap.add_argument("--dpi", type=int, default=DEFAULT_DPI, help="DPI в метаданных файла (по умолчанию 300)")
    ap.add_argument("--overwrite", action="store_true", help="разрешить перезапись существующего --out")
    args = ap.parse_args(argv)

    if not os.path.isdir(args.input):
        sys.exit("Нет папки: %s" % args.input)
    if args.width < 50 or args.height < 50:
        sys.exit("Слишком маленький лист")
    seed = args.seed if args.seed is not None else random.randrange(1, 10 ** 9)
    paths = list_images(args.input)
    if not paths:
        sys.exit("В папке нет картинок png/jpg/webp: %s" % args.input)
    try:
        out, meta = run_collage(paths, args.width, args.height, seed, args.border,
                                abs(args.angle), args.order, args.bg, args.shadow)
    except ValueError as e:
        sys.exit(str(e))

    out_path = args.out
    if not os.path.splitext(out_path)[1]:
        out_path += ".png"
    d = os.path.dirname(os.path.abspath(out_path))
    os.makedirs(d, exist_ok=True)
    if os.path.exists(out_path) and not args.overwrite:
        new_path = free_path(out_path)
        print("Файл уже есть, не перезаписываю: %s -> сохраняю как %s" % (out_path, new_path))
        out_path = new_path
    ext = os.path.splitext(out_path)[1].lower()
    if ext in (".jpg", ".jpeg"):
        out.save(out_path, quality=95, dpi=(args.dpi, args.dpi))
    elif ext == ".webp":
        out.save(out_path, quality=95)
    else:
        out.save(out_path, dpi=(args.dpi, args.dpi))

    print("Картинок: %d, сетка по строкам: %s, seed: %s" % (
        meta["n"], "+".join(map(str, meta["counts"])), seed))
    print("Размер: %dx%d px, %d dpi" % (out.width, out.height, args.dpi))
    print("Файл: %s" % os.path.abspath(out_path))


if __name__ == "__main__":
    main()
