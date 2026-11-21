"""Печать обложки: один A4 альбомный = задняя | корешок | лицевая. Ничего не печатает, только рисует PNG.

Настройки главы: <папка главы>/.cover_settings.json; дефолты: config.json layout.cover.*.
Ширина корешка компенсируется внешними полями слева/справа; если картинка не помещается по высоте,
обе панели ужимаются пропорционально (без искажения). t398: panel_w_mm=140, panel_fit=stretch."""
from __future__ import annotations

import json
import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageOps

from .layout import DPI, SHEET_H, SHEET_W, _font, mm

COVER_FILE = ".cover_settings.json"
THICK_DEFAULT = {"80": 0.10, "90": 0.11, "100": 0.12, "120": 0.15, "160": 0.20}
DEFAULTS = {"gsm": 80, "margin_mm": 5.0, "fold_marks": True, "thickness_mm": THICK_DEFAULT, "spine_text_min_mm": 2.0,
            "spine_font_min_mm": 1.1, "glue_mm": 5.0, "side_extra_mm": 1.0, "side_extra_h_mm": 0.0, "spine_inset_min_mm": 6.0, "panel_w_mm": 140.0, "panel_front_w_mm": 140.0, "panel_back_w_mm": 140.0, "panel_h_mm": 0.0, "panel_fit": "band", "band_style": "hatch", "band_color": "spine", "band_divider": False,
            "case_face_folds": False,
            "rtl_front": "left"}  # t328 (31.10): LTR - оборот слева, лицо справа; RTL - лицо СЛЕВА, оборот справа (корешок посередине); "right" - старое поведение t281
SLOTS = ("front", "spine", "back")


def cfg_defaults() -> dict:
    d = dict(DEFAULTS)
    try:
        c = (json.loads((Path(__file__).parent / "config.json").read_text(encoding="utf-8-sig")).get("layout") or {}).get("cover") or {}
        d.update({k: v for k, v in c.items() if k in DEFAULTS})
    except Exception:
        pass
    d["thickness_mm"] = {str(k): float(v) for k, v in (d.get("thickness_mm") or THICK_DEFAULT).items()}
    return d


def _num(st, dfl, key, default):
    v = (st or {}).get(key)
    if v in (None, ""):
        v = (dfl or {}).get(key, default)
    if v in (None, ""):
        v = default
    try:
        return float(v)
    except (TypeError, ValueError):
        return float(default)


def apply_panel_geom(pg, st=None, dfl=None):
    """t398: height = page + side_extra_h_mm.
    Widths: panel_front_w_mm / panel_back_w_mm (default 140 each).
    0 on a side = that side follows page width + side_extra_mm.
    Legacy panel_w_mm is used only when a side-specific value is empty."""
    st, dfl = st or {}, dfl or cfg_defaults()
    ew, eh = _num(st, dfl, "side_extra_mm", 1.0), _num(st, dfl, "side_extra_h_mm", 0.0)
    fit = str((st.get("panel_fit") if st.get("panel_fit") not in (None, "") else dfl.get("panel_fit")) or "band").lower()
    if fit == "stretch":
        fit = "band"  # t402: stretch abandoned; saved stretch → band
    if fit not in ("band", "crop"):
        fit = "band"

    def _side_mm(key):
        raw = st.get(key)
        if raw in (None, ""):
            # fall back to shared panel_w_mm, then default 140
            raw = st.get("panel_w_mm")
        if raw in (None, ""):
            raw = dfl.get(key)
        if raw in (None, ""):
            raw = dfl.get("panel_w_mm", 140.0)
        try:
            return float(raw)
        except (TypeError, ValueError):
            return 140.0

    front_t = _side_mm("panel_front_w_mm")
    back_t = _side_mm("panel_back_w_mm")
    h_px = None
    page_w_px = None
    if pg:
        h_px = round(pg["h_px"] + eh * DPI / 25.4)
        page_w_px = round(pg["w_px"] + ew * DPI / 25.4)

    def _wpx(target):
        if target > 0:
            return int(target * DPI / 25.4), "set", target  # floor: px rounding must stay on A4
        if page_w_px:
            return int(page_w_px), "page+side_extra", 0
        return None, "none", 0

    fw_px, fsrc, fset = _wpx(front_t)
    bw_px, bsrc, bset = _wpx(back_t)
    out = {
        "extra_mm": [ew, eh],
        "panel_fit": fit,
        "band_style": (str(st.get("band_style") or dfl.get("band_style") or "hatch").lower()),
        "band_color": (str(st.get("band_color") or dfl.get("band_color") or "spine").lower()),
        "band_divider": bool(st["band_divider"] if "band_divider" in st else dfl.get("band_divider", False)),
        "front_w_px": fw_px,
        "back_w_px": bw_px,
        "h_px": h_px,
        "w_px": fw_px,  # legacy alias (front) for older callers
        "panel_front_w_mm_setting": fset,
        "panel_back_w_mm_setting": bset,
        "panel_w_source": {"front": fsrc, "back": bsrc},
        "side_mm": [
            round(fw_px * 25.4 / DPI, 2) if fw_px else None,
            round((h_px or 0) * 25.4 / DPI, 2) if h_px else None,
        ],
        "front_mm": round(fw_px * 25.4 / DPI, 2) if fw_px else None,
        "back_mm": round(bw_px * 25.4 / DPI, 2) if bw_px else None,
    }
    if pg:
        out = {**pg, **out}
    return out


def thickness(gsm, defaults: dict | None = None) -> float:
    t = (defaults or cfg_defaults())["thickness_mm"]
    g = str(int(gsm))
    if g in t:
        return t[g]
    ks = sorted(int(k) for k in t)  # между значениями — линейно
    gi = int(gsm)
    lo = max([k for k in ks if k <= gi] or [ks[0]]); hi = min([k for k in ks if k >= gi] or [ks[-1]])
    return t[str(lo)] if lo == hi else t[str(lo)] + (t[str(hi)] - t[str(lo)]) * (gi - lo) / (hi - lo)


def spine_rec(leaves: int, gsm, defaults: dict | None = None) -> float:
    return round(max(0, leaves) * thickness(gsm, defaults), 2)


SPINE_FONT = Path(__file__).parent / "fonts" / "RussoOne-Regular.ttf"


def _spine_font(px: int):
    from PIL import ImageFont
    try:
        return ImageFont.truetype(str(SPINE_FONT), px)
    except OSError:
        return _font(px)


def gen_spine_art(w: int, h: int, seed: str = "") -> Image.Image:
    """Сгенерированная длинная узкая ч/б вставка: полутон-волна + штрихи «скорости» (детерминированно по seed)."""
    import random
    import zlib
    r = random.Random(zlib.crc32(seed.encode("utf-8")))
    w, h = max(4, w), max(4, h)
    im = Image.new("L", (w, h), 255)
    d = ImageDraw.Draw(im)
    for _ in range(max(6, h // max(3, w // 3))):
        y = r.uniform(-w, h)
        d.line([(0, y), (w, y + r.uniform(0.3, 1.2) * w)], fill=0, width=max(1, int(w * r.uniform(0.02, 0.07))))
    step = max(4, w // 6)
    ph0 = r.uniform(0, math.pi * 2)
    for yy in range(0, h, step):
        t = 0.5 + 0.5 * math.sin(yy / h * math.pi * 4 + ph0)
        for xx in range(0, w, step):
            rr = step * 0.5 * t * (0.6 + 0.4 * abs(math.sin(xx / w * math.pi)))
            cx, cy = xx + step / 2, yy + step / 2
            if rr > 0.6:
                d.ellipse([cx - rr, cy - rr, cx + rr, cy + rr], fill=0)
    cw = max(2, w // 2)  # «эмблема» в середине - белый ромб с чёрной обводкой
    cy = h // 2
    d.polygon([(w / 2, cy - cw), (w / 2 + cw * 0.8, cy), (w / 2, cy + cw), (w / 2 - cw * 0.8, cy)], fill=255, outline=0, width=max(1, w // 20))
    return im.convert("RGB")


def _spine_fit(text: str, S: int, avail: int, fmin: int):
    """Подбор кегля: одна строка с автоуменьшением; если выходит мельче читаемого (1.8 мм) - 2 строки (по « · » или по словам),
    берём вариант с бОльшим кеглем. -> (lines, fpx) или (None, 0), если не влезает даже на минимуме."""
    def fits(lines, fpx):
        font = _spine_font(fpx)
        cell = (S - 2) // len(lines)
        for t in lines:
            tb = font.getbbox(t)
            if tb[2] - tb[0] > avail or tb[3] - tb[1] > cell:
                return False
        return True
    cands = [[text]]
    parts = [p.strip() for p in text.split(" · ") if p.strip()]
    for k in range(1, len(parts)):
        cands.append([" · ".join(parts[:k]), " · ".join(parts[k:])])
    words = text.split()
    if len(words) > 1:
        k = min(range(1, len(words)), key=lambda k: abs(len(" ".join(words[:k])) - len(" ".join(words[k:]))))
        cands.append([" ".join(words[:k]), " ".join(words[k:])])
    ok_px = max(fmin, mm(1.8))
    best = (None, 0)
    for lines in cands:
        n = len(lines)
        fpx = max(1, int(S * 0.9) if n == 1 else int((S - 2) / n * 1.3))
        while fpx >= fmin and not fits(lines, fpx):
            fpx -= 1
        if fpx >= fmin and fpx > best[1]:
            best = (lines, fpx)
        if n == 1 and fpx >= ok_px:
            break  # одной строки хватает с читаемым кеглем - двухстрочные не нужны
    return best


def _strip_aspect_ok(w: int, h: int, S: int, ph: int) -> bool:
    return abs(math.log((w / h) / (S / ph))) < 0.35


def _safe_art(im: Image.Image, w: int, h: int, dim: float = 1.0) -> Image.Image:
    """t330: фон/вставка корешка из арта БЕЗ текста: арт сжимается до нескольких цветовых пятен и плавно растягивается
    (градиент по палитре арта) - надписи, логотипы и иероглифы исходной обложки читаться не могут."""
    from PIL import ImageEnhance
    w, h = max(1, int(w)), max(1, int(h))
    small = im.convert("RGB").resize((3, 24), Image.BOX)
    out = small.resize((w, h), Image.BICUBIC)
    return ImageEnhance.Brightness(out).enhance(dim) if dim != 1.0 else out


def spine_design(S: int, ph: int, text: str, inset=None, dark: bool = True, font_min_mm: float = 1.1,
                 inset_min_mm: float = 6.0, seed: str = "", bg_art: Image.Image | None = None,
                 text_span_mm: float | None = None, text_origin_mm: float = 0.0):
    """Корешок «по умолчанию»: полоса на всю длину, текст вдоль (повёрнут, читается сверху вниз), ВЕСЬ текст целиком (автоуменьшение
    кегля, при нехватке - 2 строки); на широком корешке - ещё узкая вставка сверху (inset: Path | 'gen' | None).
    text_span_mm: если задана, длина надписи (с отступами) считается от верхнего края блока (text_origin_mm от верха полосы)
    и не выходит за эту высоту. Кегль уменьшается, чтобы влезть. Картинка корешка и её размер не меняются.
    Пусто / 0 — прежняя раскладка: надпись по центру всей полосы.
    Загруженная длинная полоса (высота/ширина >= 6) - это готовый корешок, а не вставка: подходит по пропорциям - ставится на всю
    длину (без нашего текста), не подходит - не используется (раньше её центр обрезался в вставку: «…ів · Т…»). -> (RGB S×ph, meta)."""
    bg, fg = ((22, 22, 22), (255, 255, 255)) if dark else ((255, 255, 255), (0, 0, 0))
    def _base():
        return _safe_art(bg_art, S, ph, 0.45) if bg_art is not None else Image.new("RGB", (max(1, S), ph), bg)
    if bg_art is not None:
        fg = (255, 255, 255)
    band = _base()
    meta = {"style": "design", "dark": dark, "bg": "art-blur" if bg_art is not None else ("dark" if dark else "white"), "text": False, "inset": False, "font_px": 0, "font_mm": 0.0,
            "text_requested": bool((text or "").strip()), "lines": 0, "warn": None}
    if inset not in (None, "gen"):
        try:
            with Image.open(inset) as _im:
                iw0, ih0 = _im.size
            if ih0 / max(1, iw0) >= 6:  # длинная полоса = готовый корешок
                if _strip_aspect_ok(iw0, ih0, S, ph):  # t330: готовая полоса - только палитра фоном (её надписи не переносим), подпись наша
                    bg_art = Image.open(inset).convert("RGB")
                    band = _base()
                    fg = (255, 255, 255)
                    meta.update(bg="art-blur", inset_kind="strip")
                    inset = None
                else:
                    meta["warn"] = (f"Загруженная полоса корешка {iw0}×{ih0} не подходит по пропорциям к корешку "
                                    f"{S}×{ph} px ({S * 25.4 / DPI:.1f} мм) - не используется, текст рисуется из поля «Текст корешка»")
                    inset = None
        except OSError:
            inset = None
    pad = max(1, round(S * 0.12))
    y_text0 = 0
    if inset is not None and S >= mm(inset_min_mm):
        iw = S - 2 * pad
        ih = min(round(ph * 0.3), iw * 7)
        art = gen_spine_art(iw, ih, seed) if inset == "gen" else _safe_art(_fit_cover(Image.open(inset), iw, ih), iw, ih)  # t330: без читаемого текста
        band.paste(art, (pad, pad * 2))
        ImageDraw.Draw(band).rectangle([pad - 1, pad * 2 - 1, pad + iw, pad * 2 + ih], outline=fg, width=max(1, S // 40))
        y_text0 = pad * 2 + ih + pad
        meta.update(inset=True, inset_kind="gen" if inset == "gen" else "file")
    text = (text or "").strip()
    try:
        span_mm = float(text_span_mm) if text_span_mm not in (None, "") else 0.0
    except (TypeError, ValueError):
        span_mm = 0.0
    span_on = span_mm > 0
    if text:
        pad = mm(3)
        if span_on:
            origin = max(0, mm(float(text_origin_mm or 0)))
            y_lo = max(y_text0, origin + pad)
            y_hi = min(ph - pad, origin + mm(span_mm) - pad)
            avail = max(mm(4), y_hi - y_lo)
        else:
            y_lo, y_hi = y_text0, ph
            avail = ph - y_text0 - 2 * pad
        lines, fpx = _spine_fit(text, S, avail, mm(font_min_mm))
        if lines is None and y_text0:  # с вставкой текст не влез - вставку убираем, текст важнее
            band = _base(); y_text0 = 0
            meta.update(inset=False, inset_kind=None)
            if span_on:
                y_lo = max(0, mm(float(text_origin_mm or 0)) + pad)
                y_hi = min(ph - pad, mm(float(text_origin_mm or 0)) + mm(span_mm) - pad)
                avail = max(mm(4), y_hi - y_lo)
            else:
                y_lo, y_hi = 0, ph
                avail = ph - 2 * pad
            lines, fpx = _spine_fit(text, S, avail, mm(font_min_mm))
            if lines:
                meta["warn"] = "Текст корешка длинный: вставка убрана, чтобы он поместился"
        if lines:
            font = _spine_font(fpx)
            n = len(lines)
            cell = (S - 2) // n
            placed = []
            for k, t in enumerate(lines):  # 1-я строка правее (текст повёрнут по часовой), 2-я левее
                tb = font.getbbox(t)
                tw, th = tb[2] - tb[0], tb[3] - tb[1]
                lay = Image.new("RGBA", (tw + 4, th + 4), (0, 0, 0, 0))
                ImageDraw.Draw(lay).text((2 - tb[0], 2 - tb[1]), t, font=font, fill=fg)
                lay = lay.rotate(-90, expand=True)
                if span_on:
                    yc = y_lo  # от верхнего края блока, не по центру всей полосы
                    if yc + lay.height > y_hi:
                        yc = max(y_lo, y_hi - lay.height)
                else:
                    yc = y_text0 + (ph - y_text0 - lay.height) // 2
                cx = (S - lay.width) // 2 if n == 1 else 1 + (n - 1 - k) * cell + (cell - lay.width) // 2
                band.paste(lay, (cx, yc), lay)
                placed.append((yc, yc + lay.height))
            meta.update(text=True, font_px=fpx, font_mm=round(fpx * 25.4 / DPI, 2), lines=n,
                        text_y0=min(a for a, _b in placed), text_y1=max(b for _a, b in placed),
                        text_span_mm=span_mm if span_on else None)
        else:
            meta["warn"] = (meta.get("warn") or "") + ("; " if meta.get("warn") else "") + \
                f"Текст корешка не помещается даже самым мелким шрифтом ({font_min_mm} мм): сократите текст или увеличьте толщину"
    return band, meta


def _fit_cover(im: Image.Image, w: int, h: int) -> Image.Image:
    """Заполнить w×h без искажения (обрезка по центру)."""
    return ImageOps.fit(im.convert("RGB"), (max(1, w), max(1, h)), Image.LANCZOS, centering=(0.5, 0.5))


def _mm_px(mm_v: float) -> int:
    return max(1, int(round(float(mm_v) * DPI / 25.4)))


def _mix_rgb(c1, c2, t: float):
    return tuple(int(round(c1[i] + (c2[i] - c1[i]) * t)) for i in range(3))


def _band_tones(color, solid: bool = False):
    """Print-friendly tones for a mono laser: light ground, mid-gray motif (not a dark block)."""
    if not color:
        color = (128, 128, 128)
    color = tuple(int(max(0, min(255, v))) for v in color[:3])
    if solid:
        return color, color
    bg = _mix_rgb(color, (255, 255, 255), 0.90)
    fg = _mix_rgb(color, (145, 145, 145), 0.50)
    lum = lambda c: 0.3 * c[0] + 0.59 * c[1] + 0.11 * c[2]
    if lum(bg) - lum(fg) < 35:
        bg, fg = (248, 248, 248), (140, 140, 140)
    if lum(fg) < 110:
        fg = (130, 130, 130)
    return bg, fg


def _median_rgb(im: Image.Image, step: int | None = None):
    import statistics
    w, h = im.size
    if w < 1 or h < 1:
        return (200, 200, 200)
    step = step or max(1, min(w, h) // 80)
    pix = []
    for y in range(0, h, step):
        for x in range(0, w, step):
            p = im.getpixel((x, y))
            pix.append(p if isinstance(p, tuple) else (p, p, p))
    if not pix:
        return (200, 200, 200)
    return tuple(int(statistics.median(p[i] for p in pix)) for i in range(3))


def _edge_median(im: Image.Image, spine_on_left: bool, cols: int = 3):
    import statistics
    w, h = im.size
    if w < 1 or h < 1:
        return (200, 200, 200)
    xs = range(0, min(cols, w)) if spine_on_left else range(max(0, w - cols), w)
    ys = range(0, h, max(1, h // 400))
    pix = []
    for x in xs:
        for y in ys:
            p = im.getpixel((x, y))
            pix.append(p if isinstance(p, tuple) else (p, p, p))
    if not pix:
        return (200, 200, 200)
    return tuple(int(statistics.median(p[i] for p in pix)) for i in range(3))


def _draw_hatch(d, w, h, fg, lw, period):
    step = max(lw + 1, int(round(period * math.sqrt(2))))
    for c in range(-h - step, w + h + step, step):
        d.line([(c, 0), (c - h, h)], fill=fg, width=lw)


def _draw_pinstripe(d, w, h, fg, lw, period):
    x = max(lw, period // 2)
    while x < w:
        d.line([(x, 0), (x, h - 1)], fill=fg, width=lw)
        x += period


def _draw_dots(d, w, h, fg, radius, period):
    r = max(1, int(radius))
    y, row = period // 2, 0
    while y < h:
        x = (period // 2) + ((period // 2) if row % 2 else 0)
        while x < w:
            d.ellipse([x - r, y - r, x + r, y + r], fill=fg)
            x += period
        y += period
        row += 1


def _draw_chevron(d, w, h, fg, lw, period):
    px = py = max(lw * 4, int(period))
    x0 = 0
    while x0 < w + px:
        y = 0
        mid = x0 + px // 2
        while y < h + py:
            d.line([(x0, y), (mid, y + py // 2)], fill=fg, width=lw)
            d.line([(mid, y + py // 2), (x0, y + py)], fill=fg, width=lw)
            y += py
        x0 += px


BAND_STYLES = ("hatch", "pinstripe", "dots", "chevron", "solid")
BAND_COLORS = ("spine", "edge", "white")


def render_band(w: int, h: int, style: str, color) -> Image.Image:
    """t402: decorative band, motif size in mm (DPI-aware), not stretched to the band width."""
    w, h = max(1, int(w)), max(1, int(h))
    style = style if style in BAND_STYLES else "hatch"
    bg, fg = _band_tones(color, solid=(style == "solid"))
    im = Image.new("RGB", (w, h), bg)
    if style == "solid":
        return im
    d = ImageDraw.Draw(im)
    lw = _mm_px(0.25)
    if style == "pinstripe":
        _draw_pinstripe(d, w, h, fg, lw, _mm_px(1.8))
    elif style == "dots":
        _draw_dots(d, w, h, fg, max(1, _mm_px(0.28)), _mm_px(2.0))
    elif style == "chevron":
        _draw_chevron(d, w, h, fg, lw, _mm_px(3.0))
    else:
        _draw_hatch(d, w, h, fg, lw, _mm_px(2.0))
    return im


def _place_panel(im: Image.Image, w: int, h: int, spine_on_left: bool = True,
                 band_style: str = "hatch", band_color_mode: str = "spine",
                 spine_color=None, divider: bool = False):
    """t402: scale uniformly to panel height (no stretch). Image flush to the outer edge
    (fore-edge); gap on the spine side is a decorative band. If the image is wider, crop
    the spine side. -> (panel image, meta)."""
    w, h = max(1, int(w)), max(1, int(h))
    src = im.convert("RGB")
    sw, sh = src.size
    scale = h / max(1, sh)
    nw = max(1, int(round(sw * scale)))
    scaled = src.resize((nw, h), Image.LANCZOS)
    style = band_style if band_style in BAND_STYLES else "hatch"
    mode_color = band_color_mode if band_color_mode in BAND_COLORS else "spine"
    meta = {"fit": "band", "src_px": [sw, sh], "scaled_px": [nw, h], "dst_px": [w, h],
            "distort_pct": 0.0, "band_style": style, "band_color_mode": mode_color,
            "band_px": 0, "band_mm": 0.0, "crop_px": 0, "mode": "exact",
            "spine_on_left": bool(spine_on_left)}
    out = Image.new("RGB", (w, h), (255, 255, 255))
    if nw < w:
        band_w = w - nw
        if mode_color == "white":
            col = (255, 255, 255)
        elif mode_color == "edge" or (mode_color == "spine" and spine_color is None):
            col = _edge_median(scaled, spine_on_left)
            meta["band_color_mode"] = "edge" if spine_color is None and mode_color == "spine" else mode_color
        else:
            col = spine_color
        band = render_band(band_w, h, style, col)
        if spine_on_left:
            out.paste(band, (0, 0))
            out.paste(scaled, (band_w, 0))
            div_x = band_w
        else:
            out.paste(scaled, (0, 0))
            out.paste(band, (nw, 0))
            div_x = nw
        if divider and 0 < div_x < w:
            ImageDraw.Draw(out).line([(div_x, 0), (div_x, h - 1)], fill=(170, 170, 170), width=max(1, _mm_px(0.12)))
        meta.update(mode="band", band_px=band_w, band_mm=round(band_w * 25.4 / DPI, 2), band_rgb=list(col))
    elif nw > w:
        if spine_on_left:
            cropped = scaled.crop((nw - w, 0, nw, h))  # keep outer (right)
        else:
            cropped = scaled.crop((0, 0, w, h))  # keep outer (left)
        out.paste(cropped, (0, 0))
        meta.update(mode="crop-spine", crop_px=nw - w, crop_mm=round((nw - w) * 25.4 / DPI, 2))
    else:
        out.paste(scaled, (0, 0))
        meta["mode"] = "exact"
    return out, meta


def _place_cover(im: Image.Image, w: int, h: int, fit: str = "band", **kwargs):
    """Back-compat wrapper. t402 default is band (no stretch)."""
    if fit == "stretch":
        src = im.convert("RGB")
        return src.resize((max(1, int(w)), max(1, int(h))), Image.LANCZOS), {
            "fit": "stretch", "src_px": list(src.size), "dst_px": [max(1, int(w)), max(1, int(h))],
            "distort_pct": 0.0, "mode": "stretch"}
    if fit == "crop":
        return _fit_cover(im, w, h), {"fit": "crop", "dst_px": [max(1, int(w)), max(1, int(h))],
                                      "distort_pct": 0.0, "mode": "crop"}
    return _place_panel(im, w, h, **kwargs)




def _tick(d, x0, y0, x1, y1, w, fill=(0, 0, 0)):
    d.line([x0, y0, x1, y1], fill=fill, width=w)


def render_cover(front: Path | None, spine: Path | None, back: Path | None, spine_mm: float, title: str = "",
                 number: str = "", margin_mm: float = 5.0, fold_marks: bool = True, rtl: bool = False,
                 spine_text_min_mm: float | None = None, spine_style: str = "design", spine_inset=None,
                 spine_dark: bool = True, page_h_px: int | None = None, page_w_px: int | None = None, spine_text: str | None = None,
                 panel_fit: str = "band", page_front_w_px: int | None = None, page_back_w_px: int | None = None,
                 band_style: str = "hatch", band_color: str = "spine", band_divider: bool = False,
                 text_span_mm: float | None = None):
    """-> (PIL.Image A4 альбомный 300 dpi, info с геометрией в мм)."""
    W, H = SHEET_W, SHEET_H
    S = max(0, round(spine_mm * DPI / 25.4))
    m = mm(margin_mm)
    fim = Image.open(front) if front else None
    ratio = (fim.height / fim.width) if fim else 2 ** 0.5  # высота/ширина лицевой
    pw = (W - 2 * m - S) // 2          # корешок «съедает» внешние поля слева/справа
    ph = round(pw * ratio)
    # t398: independent face/back widths (defaults 140+140). Legacy page_w_px applies to both if sides omitted.
    pwf = int(page_front_w_px) if page_front_w_px else (int(page_w_px) if page_w_px else None)
    pwb = int(page_back_w_px) if page_back_w_px else (int(page_w_px) if page_w_px else None)
    if pwf or pwb or page_h_px:
        if page_h_px:
            ph = int(page_h_px)
        elif pwf:
            ph = round(pwf * ratio)
        else:
            ph = round((pwb or pw) * ratio)
        if pwf is None:
            pwf = round(ph / ratio) if not page_w_px else int(page_w_px)
        if pwb is None:
            pwb = pwf
        if ph > H:
            raise ValueError(f"page {ph * 25.4 / DPI:.1f} mm taller than A4")
        wrap = pwf + pwb + S
        if wrap > W:
            overflow = wrap - W
            if overflow <= 2:
                # 1-2 px rounding: shave 1 px from the wider side first
                if pwf >= pwb:
                    pwf -= overflow
                else:
                    pwb -= overflow
                wrap = pwf + pwb + S
            if wrap > W:
                raise ValueError(
                    f"обложка {wrap * 25.4 / DPI:.1f} мм не влезает в A4 по ширине (297 мм): "
                    f"лицо {pwf * 25.4 / DPI:.1f} + корешок {spine_mm:.1f} + оборот {pwb * 25.4 / DPI:.1f} мм")
        pw = pwf  # placement below uses pwf/pwb; pw kept for fold-mark fallback
    elif ph > H - 2 * m:                 # не влезло по высоте — ужимаем обе панели пропорционально
        ph = H - 2 * m
        pw = round(ph / ratio)
    if "pwf" not in dir() or pwf is None:
        pwf = pwb = pw
    if "pwb" not in dir() or pwb is None:
        pwb = pwf
    if min(pwf, pwb) < mm(20):
        raise ValueError("корешок слишком широкий для A4 или сторона уже 20 мм")
    wrap_w = pwf + pwb + S
    if wrap_w > W:
        raise ValueError(
            f"обложка {wrap_w * 25.4 / DPI:.1f} мм не влезает в A4 по ширине (297 мм): "
            f"лицо {pwf * 25.4 / DPI:.1f} + корешок {spine_mm:.1f} + оборот {pwb * 25.4 / DPI:.1f} мм")
    x0 = (W - wrap_w) // 2
    y0 = (H - ph) // 2
    sheet = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(sheet)
    # LTR: back | spine | front; RTL (front_left): front | spine | back
    # sx = left of spine, fx = right of spine
    # t328 (правило Виталия 31.10, отменяет t281): развёртка снаружи. LTR (корешок слева у лицевой): оборот | корешок | ЛИЦО.
    # RTL (корешок справа у лицевой, как у манги): ЛИЦО | корешок | оборот. Корешок, сгибы, метки реза и клей строятся от
    # sx/fx/x0 и симметричны; текст корешка читается сверху вниз при любом направлении (ISO 6357), поэтому не зависит от порядка.
    # Настройка layout.cover.rtl_front = "right" возвращает прежний порядок (лицо справа) для RTL.
    front_left = bool(rtl) and str(cfg_defaults().get("rtl_front") or "left").lower() == "left"
    if front_left:
        pfx, sx, pbx = x0, x0 + pwf, x0 + pwf + S
        fx = pbx
    else:
        pbx, sx, pfx = x0, x0 + pwb, x0 + pwb + S
        fx = pfx
    if spine_text_min_mm is None:
        spine_text_min_mm = float(cfg_defaults().get("spine_text_min_mm", 2.0))
    # t402: build spine first so the band can take its colour, then place side panels
    # (image flush to the fore-edge, decorative band on the spine side).
    spine_meta = {"style": spine_style}
    spine_im = None
    if S > 0:  # t330: корешок ВСЕГДА «дизайн»: только наша подпись; арт (слот «front») - лишь размытый цветовой фон без текста
        dfl = cfg_defaults()
        txt = " · ".join(t for t in (title.strip(), (("гл. " + number.strip()) if number.strip() else "")) if t)
        txt = spine_text if spine_text is not None else txt
        spine_im, spine_meta = spine_design(S, ph, txt, spine_inset, spine_dark, float(dfl.get("spine_font_min_mm", 1.1)),
                                        float(dfl.get("spine_inset_min_mm", 6.0)), seed=title + number,
                                        bg_art=(fim if spine_style == "front" else None),
                                        text_span_mm=text_span_mm, text_origin_mm=0)
        if spine_style == "front":
            spine_meta["style"] = "front"  # слот «по лицевой»: фон = палитра лицевой, текст арта не переносится
    spine_col = _median_rgb(spine_im) if spine_im is not None else None
    bstyle = band_style if band_style in BAND_STYLES else "hatch"
    bcolor = band_color if band_color in BAND_COLORS else "spine"
    place_meta = {}
    # LTR: back (spine on right) | spine | front (spine on left)
    # RTL front_left: front (spine on right) | spine | back (spine on left)
    if back:
        bim, bmeta = _place_panel(Image.open(back), pwb, ph, spine_on_left=bool(front_left),
                                  band_style=bstyle, band_color_mode=bcolor,
                                  spine_color=spine_col, divider=bool(band_divider))
        sheet.paste(bim, (pbx, y0))
        place_meta["back"] = bmeta
    if fim:
        fim2, fmeta = _place_panel(fim, pwf, ph, spine_on_left=not bool(front_left),
                                   band_style=bstyle, band_color_mode=bcolor,
                                   spine_color=spine_col, divider=bool(band_divider))
        sheet.paste(fim2, (pfx, y0))
        place_meta["front"] = fmeta
    if spine_im is not None:
        sheet.paste(spine_im, (sx, y0))
    elif S > 0:
        dark = False
        if spine:
            si = Image.open(spine).convert("RGB")
            sc = ph / si.height
            si = si.resize((max(S, round(si.width * sc)), ph), Image.LANCZOS)
            cx = si.width // 2
            strip = si.crop((cx - S // 2, 0, cx - S // 2 + S, ph))
            sheet.paste(strip, (sx, y0))
            g = ImageOps.grayscale(strip).resize((1, 1)).getpixel((0, 0))
            dark = g < 128
        txt = " · ".join(t for t in (title.strip(), (("гл. " + number.strip()) if number.strip() else "")) if t)
        txt = spine_text if spine_text is not None else txt
        if txt and S >= mm(spine_text_min_mm):
            fpx = max(10, min(int(S * 0.62), 90))
            font = _font(fpx)
            tb = font.getbbox(txt)
            tw, th = tb[2] - tb[0], tb[3] - tb[1]
            limit = (mm(float(text_span_mm)) - mm(6)) if text_span_mm else (ph - mm(10))
            while tw > max(mm(4), limit) and fpx > 10:
                fpx -= 2; font = _font(fpx); tb = font.getbbox(txt); tw, th = tb[2] - tb[0], tb[3] - tb[1]
            lay = Image.new("RGBA", (tw + 8, th + 8), (0, 0, 0, 0))
            ImageDraw.Draw(lay).text((4 - tb[0], 4 - tb[1]), txt, font=font, fill=(255, 255, 255) if dark else (0, 0, 0),
                                     stroke_width=max(1, fpx // 18), stroke_fill=(0, 0, 0) if dark else (255, 255, 255))
            lay = lay.rotate(-90, expand=True)  # читается сверху вниз (как на корешке)
            if text_span_mm:
                span_px = mm(float(text_span_mm))
                ty = y0 + mm(3)
                if ty + lay.height > y0 + span_px - mm(3):
                    ty = max(y0 + mm(3), y0 + span_px - mm(3) - lay.height)
            else:
                ty = y0 + (ph - lay.height) // 2
            sheet.paste(lay, (sx + (S - lay.width) // 2, ty), lay)
    # тонкая рамка по контуру обложки (под обрез)
    w1 = max(1, mm(0.15))
    d.rectangle([x0 - 1, y0 - 1, x0 + wrap_w, y0 + ph], outline=(170, 170, 170), width=w1)
    if fold_marks:
        L, off, w = mm(4), mm(1), max(2, mm(0.2))
        for x in ([sx, fx] if S > 0 else [sx]):  # метки сгиба корешка: сверху и снизу, вне картинки
            _tick(d, x, y0 - off - L, x, y0 - off, w)
            _tick(d, x, y0 + ph + off, x, y0 + ph + off + L, w)
        for x in (x0, x0 + wrap_w):  # метки обреза по внешним углам
            for y in (y0, y0 + ph):
                _tick(d, x, (y - off - L) if y == y0 else (y + off), x, (y - off) if y == y0 else (y + off + L), w, (90, 90, 90))
        for y in (y0, y0 + ph):
            for x, sgn in ((x0, -1), (x0 + wrap_w, 1)):
                _tick(d, x + sgn * off, y, x + sgn * (off + L), y, w, (90, 90, 90))
    if text_span_mm:
        # пометка подрезки снизу: только на краю листа, не на картинке и не на корешке
        y_trim = y0 + mm(float(text_span_mm))
        if y0 + mm(4) < y_trim < y0 + ph - mm(1):
            tick = mm(2.5)
            _tick(d, mm(0.4), y_trim, mm(0.4) + tick, y_trim, max(1, mm(0.15)), (90, 90, 90))
            _tick(d, W - mm(0.4) - tick, y_trim, W - mm(0.4), y_trim, max(1, mm(0.15)), (90, 90, 90))
    px = lambda v: round(v * 25.4 / DPI, 2)
    info = {"spine_mm": px(S), "panel_mm": [px(pwf), px(ph)], "panel_front_mm": px(pwf), "panel_back_mm": px(pwb), "outer_mm": {"left": px(x0), "right": px(W - x0 - wrap_w),
            "top": px(y0), "bottom": px(H - y0 - ph)}, "spine_x_px": [sx, fx], "sheet_px": [W, H], "ratio": round(ratio, 4),
            "rtl": bool(rtl), "front_side": "left" if front_left else "right", "order": (["front", "spine", "back"] if front_left else ["back", "spine", "front"]), "rect_px": [x0, y0, x0 + wrap_w, y0 + ph], "spine_text_min_mm": spine_text_min_mm, "spine": spine_meta, "panel_fit": "band", "band_style": (band_style if band_style in BAND_STYLES else "hatch"), "band_color": (band_color if band_color in BAND_COLORS else "spine"), "band_divider": bool(band_divider), "band_mm": {"front": (place_meta.get("front") or {}).get("band_mm", 0), "back": (place_meta.get("back") or {}).get("band_mm", 0)}, "place": place_meta, "wrap_mm": px(wrap_w), "fits_a4": wrap_w <= W}
    return sheet, info


def _dash(d, a, b, color, w, on, off):
    (xa, ya), (xb, yb) = a, b
    L = max(abs(xb - xa), abs(yb - ya))
    t = 0
    while t < L:
        e = min(L, t + on)
        d.line([(xa + (xb - xa) * t / L, ya + (yb - ya) * t / L), (xa + (xb - xa) * e / L, ya + (yb - ya) * e / L)], fill=color, width=w)
        t += on + off


def render_inner_marks(outer: dict, glue_mm: float = 5.0):
    """Внутренняя сторона «Разметка»: зеркально внешней - 2 линии сгиба по корешку, зоны клея (glue_mm от сгиба наружу),
    контур реза сторон, подписи. Тонкие светло-серые линии."""
    Wd, H = outer["sheet_px"]
    x0, y0, x1, y1 = outer["rect_px"]
    sx, fx = outer["spine_x_px"]
    M = lambda x: Wd - x
    mx0, mx1, f1, f2 = M(x1), M(x0), M(fx), M(sx)  # f1 < f2 - сгибы на обороте
    sheet = Image.new("RGB", (Wd, H), "white")
    d = ImageDraw.Draw(sheet)
    g = mm(glue_mm)
    grey, light, fill = (150, 150, 150), (185, 185, 185), (238, 238, 238)
    w = max(1, mm(0.15))
    for za, zb in ((f1 - g, f1), (f2, f2 + g)):  # зоны клея: лёгкая заливка + штриховка
        d.rectangle([za, y0, zb, y1], fill=fill)
        for yy in range(y0 - (zb - za), y1, mm(4)):
            d.line([(za, yy + (zb - za)), (zb, yy)], fill=(215, 215, 215), width=1)
        d.rectangle([za - 2, 0, zb + 2, y0 - 1], fill="white"); d.rectangle([za - 2, y1 + 1, zb + 2, H], fill="white")  # штриховка не выходит за рез
        for xx in (za if za < f1 else zb,):
            _dash(d, (xx, y0), (xx, y1), light, w, mm(2), mm(1.5))
    d.rectangle([mx0, y0, mx1, y1], outline=light, width=w)  # контур реза сторон
    for x in (f1, f2):  # сгибы
        _dash(d, (x, y0), (x, y1), grey, max(w, mm(0.2)), mm(5), mm(2))
    fnt = _font(max(12, mm(2.2)))
    def lab(txt, cx, cy, rot=90):
        tb = fnt.getbbox(txt)
        im = Image.new("RGBA", (tb[2] - tb[0] + 6, tb[3] - tb[1] + 6), (0, 0, 0, 0))
        ImageDraw.Draw(im).text((3 - tb[0], 3 - tb[1]), txt, font=fnt, fill=(140, 140, 140, 255))
        im = im.rotate(rot, expand=True)
        sheet.paste(im, (int(cx - im.width / 2), int(cy - im.height / 2)), im)
    for yy in (y0 + (y1 - y0) // 4, y0 + 3 * (y1 - y0) // 4):
        lab("клей", f1 - g / 2, yy)
        lab("клей", f2 + g / 2, yy)
        lab("сгиб", f1 - mm(1.6), yy + mm(14))
        lab("сгиб", f2 + mm(1.6), yy + mm(14))
    lab("рез", mx0 + mm(2), y0 + mm(8), 90)
    lab("рез", mx1 - mm(2), y0 + mm(8), 90)
    return sheet, {"rect_px": [mx0, y0, mx1, y1], "mirrored": True, "blank": False, "marks": True,
                   "fold_px": [f1, f2], "glue_mm": glue_mm}


def render_inner(outer: dict, inner: Path | None):
    """Оборот листа обложки (внутренняя сторона). Зеркален по горизонтали относительно внешней:
    при перевороте листа область x0..x1 оказывается на W-x1..W-x0. inner=None - белая (не печатается)."""
    W, H = outer["sheet_px"]
    x0, y0, x1, y1 = outer["rect_px"]
    mx0, mx1 = W - x1, W - x0
    sheet = Image.new("RGB", (W, H), "white")
    if inner:
        sheet.paste(_fit_cover(Image.open(inner), mx1 - mx0, y1 - y0), (mx0, y0))
    return sheet, {"rect_px": [mx0, y0, mx1, y1], "mirrored": True, "blank": inner is None}
