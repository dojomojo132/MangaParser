"""Нормализация размера страниц: этап между обработкой страницы и раскладкой листа.

Зачем. Исходные страницы немного отличаются по пропорциям. Раньше страница вписывалась в ячейку по центру
или масштабировалась, из-за этого фактические ширина и высота гуляли от листа к листу, а поля слева/справа
и сверху/снизу были разными. Двустороннюю печать по такой геометрии не откалибровать.

Что гарантирует этап (для листов «две страницы на A4»):

1. Центр. Середина между страницами = геометрический центр листа (линия реза / сгиба).
2. Поля. Левое = правое, верхнее = нижнее, в пикселях. Все четыре равны, если страницы сборки
   не уже формата больше чем на ``spine_white_max_mm`` (см. ``trim_box``).
3. Формат. Один обрезной формат (ширина x высота) на все листы сборки, лицо и оборот.
4. Подгонка. Страница масштабируется по высоте формата. Если она шире формата, лишнее снимается
   с белого поля у корешка (сторона, обращённая к центру листа). Не хватило белого - сжатие по ширине
   не больше ``max_squeeze``. Не хватило и его - страница уменьшается целиком (остаётся внутри формата,
   контент не режется). Если страница уже формата, белое остаётся у корешка, наружный край - на линии реза.

Модуль не зависит от layout/pipeline: чистая геометрия в пикселях и работа с PIL.Image.
"""
from __future__ import annotations

import json
import math
import statistics
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

INNER_PAD_MM = 0.3        # сколько белого оставлять у корешка, когда поле подрезается
MAX_SQUEEZE = 1.02        # допустимое сжатие по ширине (2%), если белого у корешка не хватило
SPINE_WHITE_MAX_MM = 3.0  # страницы уже формата не больше чем на столько: формат максимальный, поля все равны
CONTENT_DARK = 225        # пиксель темнее - контент (как в layout.content_cols)
CONTENT_COLS = 0.003      # столбец - контент, если тёмных пикселей в нём не меньше 0,3% высоты

DEFAULTS = {"on": True, "inner_pad_mm": INNER_PAD_MM, "max_squeeze": MAX_SQUEEZE,
            "spine_white_max_mm": SPINE_WHITE_MAX_MM}

# 0 .. CONTENT_DARK-1 → 255, дальше 0. Без переменной цикла: в Python 3.12+ она
# попадает в область модуля и затеняет локальное имя v в settings().
_DARK_LUT = [255] * CONTENT_DARK + [0] * (256 - CONTENT_DARK)


def settings(raw=None) -> dict:
    """Настройки этапа из произвольного значения (None | bool | dict) с границами.

    None - по умолчанию (включено). bool - только выключатель. dict - ключи DEFAULTS."""
    out = dict(DEFAULTS)
    if isinstance(raw, bool):
        out["on"] = raw
        return out
    if not isinstance(raw, dict):
        return out
    if raw.get("on") is not None:
        v = raw["on"]
        out["on"] = v.strip().lower() not in ("0", "false", "no", "off", "") if isinstance(v, str) else bool(v)
    for key, lo, hi in (("inner_pad_mm", 0.0, 5.0), ("max_squeeze", 1.0, 1.2), ("spine_white_max_mm", 0.0, 30.0)):
        try:
            if raw.get(key) is not None:
                out[key] = max(lo, min(hi, float(raw[key])))
        except (TypeError, ValueError):
            pass
    return out


def config_settings(config_path: Path | None = None) -> dict:
    """config.json -> layout.normalize (true | false | {on, inner_pad_mm, max_squeeze, spine_white_max_mm})."""
    path = config_path or (Path(__file__).parent / "config.json")
    try:
        raw = (json.loads(path.read_text(encoding="utf-8-sig")).get("layout") or {}).get("normalize")
    except Exception:  # noqa: BLE001
        raw = None
    return settings(raw)


@dataclass(frozen=True)
class Box:
    """Общий обрезной формат страницы на листе (px при dpi). Одинаков для всех листов сборки."""
    sheet_w: int
    sheet_h: int
    dpi: int
    half_gap: int   # от центра листа до внутренней кромки страницы
    margin_x: int   # левое = правое поле
    margin_y: int   # верхнее = нижнее поле
    page_w: int
    page_h: int

    @property
    def center(self) -> int:
        return self.sheet_w // 2

    @property
    def x_left(self) -> int:
        return self.center - self.half_gap - self.page_w

    @property
    def x_right(self) -> int:
        return self.center + self.half_gap

    @property
    def y(self) -> int:
        return self.margin_y

    @property
    def equal_margins(self) -> bool:
        return self.margin_x == self.margin_y

    def rect(self, slot: str) -> tuple[int, int, int, int]:
        x = self.x_right if slot == "right" else self.x_left
        return x, self.y, x + self.page_w, self.y + self.page_h

    def scaled(self, k: int) -> "Box":
        """Тот же формат при dpi * k (300 -> 600): все размеры кратны, геометрия совпадает точно."""
        return Box(self.sheet_w * k, self.sheet_h * k, self.dpi * k, self.half_gap * k,
                   self.margin_x * k, self.margin_y * k, self.page_w * k, self.page_h * k)

    def to_dict(self) -> dict:
        mm = lambda v: round(v * 25.4 / self.dpi, 2)  # noqa: E731
        return {"dpi": self.dpi, "page_px": [self.page_w, self.page_h], "page_mm": [mm(self.page_w), mm(self.page_h)],
                "margins_mm": {"left": mm(self.margin_x), "right": mm(self.sheet_w - self.x_right - self.page_w),
                               "top": mm(self.margin_y), "bottom": mm(self.sheet_h - self.margin_y - self.page_h)},
                "center_gap_mm": mm(2 * self.half_gap), "equal_margins": self.equal_margins}


def trim_box(sheet_w: int, sheet_h: int, half_gap: int, min_margin: int, ratio: float | None = None,
             spine_white_max: int = 0, dpi: int = 300) -> Box:
    """Обрезной формат для пары страниц на листе.

    min_margin - наименьшее допустимое поле (самое большое из четырёх требуемых: непечатаемая зона, метки, подписи).
    Максимальный формат: все четыре поля = min_margin. ratio - типовое отношение ширина/высота страниц сборки.
    Если страницы уже максимального формата больше чем на spine_white_max, формат сужается до ширины страницы:
    верх/низ остаются min_margin, боковые поля шире, но равны между собой (иначе у корешка была бы широкая белая полоса).
    """
    if sheet_w % 2:
        raise ValueError(f"ширина листа {sheet_w} px нечётная: центр листа не попадает на границу пикселей")
    m = int(min_margin)
    pw = sheet_w // 2 - int(half_gap) - m
    ph = sheet_h - 2 * m
    if pw <= 0 or ph <= 0:
        raise ValueError(f"формат не помещается: лист {sheet_w}x{sheet_h}, поле {m}, полузазор {half_gap}")
    mx = m
    if ratio and ratio > 0:
        natural = int(round(ph * ratio))
        if 0 < natural < pw - int(spine_white_max):
            pw = natural
            mx = sheet_w // 2 - int(half_gap) - pw
    return Box(sheet_w, sheet_h, dpi, int(half_gap), mx, m, pw, ph)


def std_ratio(sizes) -> float | None:
    """Типовое отношение ширина/высота книжных страниц (медиана). sizes: [(w, h), ...]."""
    rs = [w / h for w, h in sizes if 0 < w <= h]
    return round(statistics.median(rs), 5) if rs else None


def white_cols(im: Image.Image) -> tuple[int, int]:
    """(левое, правое) белое поле картинки в px: до первого/последнего столбца с контентом. Пустая -> (0, 0)."""
    g = im.convert("L").point(_DARK_LUT)
    col = list(g.resize((im.width, 1), Image.BOX).getdata())
    need = max(1, int(CONTENT_COLS * 255 + 0.5))
    idx = [i for i, c in enumerate(col) if c >= need]
    if not idx:
        return 0, 0
    return idx[0], im.width - 1 - idx[-1]


def normalize_page(im: Image.Image, box_w: int, box_h: int, inner: str, *, white: tuple[int, int] | None = None,
                   outer_shift: int = 0, inner_pad: int = 0, max_squeeze: float = MAX_SQUEEZE,
                   resample=Image.LANCZOS) -> tuple[Image.Image, dict]:
    """Привести страницу к формату box_w x box_h. Возвращает (ячейка ровно box_w x box_h, отчёт).

    inner - сторона страницы, обращённая к центру листа: "left" | "right".
    white - (левое, правое) белое поле исходника, px; None - измерить.
    outer_shift - сдвиг наружу, px формата: > 0 срезает столько с наружного края (белое поле уходит под рез),
    < 0 добавляет белое снаружи. inner_pad - сколько белого оставить у корешка при подрезке, px формата.

    Отчёт (px формата): mode fit|crop|squeeze|reduce|contain, scale (доля высоты формата), squeeze (сжатие по ширине),
    crop_in_px, spine_white_px, cut_out_px (сколько контента ушло за линию реза из-за outer_shift), image_rect.
    contain - альбомная страница (разворот): вписана целиком по центру формата.
    """
    if inner not in ("left", "right"):
        raise ValueError("inner: left | right")
    if im.mode not in ("L", "RGB"):
        im = im.convert("RGB")
    w, h = im.size
    if w > h:  # разворот в половине листа: по высоте не подогнать - вписываем целиком по центру, ничего не режем
        sc = min(box_w / w, box_h / h)
        out_w, out_h = max(1, min(box_w, int(round(w * sc)))), max(1, min(box_h, int(round(h * sc))))
        cell = Image.new(im.mode, (box_w, box_h), 255 if im.mode == "L" else (255, 255, 255))
        x, y = (box_w - out_w) // 2, (box_h - out_h) // 2
        cell.paste(im.resize((out_w, out_h), resample), (x, y))
        return cell, {"mode": "contain", "scale": round(out_h / box_h, 4), "squeeze": 1.0, "crop_in_px": 0,
                      "spine_white_px": 0, "shift_px": 0, "cut_out_px": 0, "image_rect": (x, y, x + out_w, y + out_h)}
    wl, wr = white if white is not None else white_cols(im)
    w_in, w_out = (wr, wl) if inner == "right" else (wl, wr)
    s = box_h / h                               # масштаб по высоте: все страницы одной высоты
    shift = max(-float(w), min(float(w - 1), outer_shift / s))  # в px исходника
    cut = max(0.0, shift)                       # срезаем снаружи
    pad_out = max(0.0, -shift)                  # добавляем белое снаружи
    vis = w - cut + pad_out                     # ширина, которую надо разместить, px исходника
    need = box_w / s                            # ширина исходника, ровно заполняющая формат
    crop_in, sx, sy, mode = 0.0, s, s, "fit"
    over = vis - need
    if over * s > 0.5:
        can = max(0.0, min(w_in - inner_pad / s, w - cut - 1))
        crop_in = min(over, can)
        mode = "crop"
        if (over - crop_in) * s > 0.5:          # белого у корешка не хватило
            sx = box_w / (vis - crop_in)
            if s / sx <= max_squeeze + 1e-9:
                mode = "squeeze"
            else:
                sy, mode = sx * max_squeeze, "reduce"
    x0, x1 = (cut, w - crop_in) if inner == "right" else (crop_in, w - cut)
    pad_px = int(round(pad_out * sx))
    out_w = max(1, int(round((x1 - x0) * sx)))
    if mode != "fit":
        out_w = box_w - pad_px                  # страница шире формата: заполняет ширину ровно
    out_w = max(1, min(out_w, box_w - pad_px))
    out_h = box_h if sy == s else max(1, min(box_h, int(round(h * sy))))
    part = im.resize((out_w, out_h), resample, box=(x0, 0, x1, h))
    cell = Image.new(im.mode, (box_w, box_h), 255 if im.mode == "L" else (255, 255, 255))
    x = pad_px if inner == "right" else box_w - pad_px - out_w   # наружный край страницы - на линии реза
    y = (box_h - out_h) // 2
    cell.paste(part, (x, y))
    report = {
        "mode": mode,
        "scale": round(out_h / box_h, 4),
        "squeeze": round(sy / sx, 4),
        "crop_in_px": int(round(crop_in * sx)),
        "spine_white_px": box_w - pad_px - out_w,
        "shift_px": int(outer_shift),
        "cut_out_px": max(0, int(round((cut - w_out) * sx))) if cut > 0 else 0,
        "image_rect": (x, y, x + out_w, y + out_h),
    }
    return cell, report


def center_frame(im: Image.Image, box_w: int, box_h: int, keep_px: int,
                 resample=Image.LANCZOS) -> tuple[Image.Image, dict]:
    """Белая рамка с обеих сторон: срезать боковое белое, оставить keep_px, поставить по центру ячейки.

    Масштаб не выше подгонки по высоте. Столбцы и строки с рисунком не режутся.
    side_white_px — (слева, справа) от содержимого до краёв ячейки."""
    if im.mode not in ("L", "RGB"):
        im = im.convert("RGB")
    w, h = im.size
    wl, wr = white_cols(im)
    s = box_h / h if h else 1.0
    keep_src = (keep_px / s) if s else 0.0
    x0 = max(0, min(wl, int(math.floor(wl - keep_src))))
    x1 = min(w, max(w - wr, int(math.ceil((w - wr) + keep_src))))
    if x1 <= x0:
        x0, x1 = 0, w
    crop_w = x1 - x0
    sx = s if crop_w * s <= box_w + 0.5 else (box_w / crop_w)
    out_w = max(1, min(box_w, int(round(crop_w * sx))))
    out_h = max(1, min(box_h, int(round(h * sx))))
    part = im.resize((out_w, out_h), resample, box=(x0, 0, x1, h))
    cell = Image.new(im.mode, (box_w, box_h), 255 if im.mode == "L" else (255, 255, 255))
    x = (box_w - out_w) // 2
    y = (box_h - out_h) // 2
    cell.paste(part, (x, y))
    scale_x = out_w / crop_w if crop_w else 1.0
    content_left = x + (wl - x0) * scale_x
    content_right = x + ((w - wr) - x0) * scale_x
    left_white = max(0, int(round(content_left)))
    right_white = max(0, int(round(box_w - content_right)))
    return cell, {
        "mode": "center",
        "scale": round(out_h / box_h, 4) if box_h else 1.0,
        "squeeze": 1.0,
        "crop_in_px": 0,
        "spine_white_px": 0,
        "shift_px": 0,
        "cut_out_px": 0,
        "image_rect": (x, y, x + out_w, y + out_h),
        "side_white_px": (left_white, right_white),
        "centered": True,
    }


def report_mm(report: dict, dpi: int) -> dict:
    """Отчёт страницы в миллиметрах - для manifest.json."""
    mm = lambda v: round(v * 25.4 / dpi, 2)  # noqa: E731
    return {"mode": report["mode"], "scale": report["scale"], "squeeze": report["squeeze"],
            "crop_in_mm": mm(report["crop_in_px"]), "spine_white_mm": mm(report["spine_white_px"])}


def summarize(reports: list[dict], dpi: int) -> dict:
    """Итог по сборке. reports: отчёты normalize_page с ключом "page" (имя страницы)."""
    mm = lambda v: round(v * 25.4 / dpi, 2)  # noqa: E731
    by = {"fit": [], "crop": [], "squeeze": [], "reduce": [], "contain": []}
    for r in reports:
        by.setdefault(r["mode"], []).append(r)
    cropped = [r for r in reports if r["crop_in_px"] > 0]
    return {
        "pages": len(reports),
        "spreads": len(by["contain"]),
        "cropped": len(cropped),
        "max_crop_mm": mm(max((r["crop_in_px"] for r in cropped), default=0)),
        "squeezed": len(by["squeeze"]),
        "max_squeeze": max((r["squeeze"] for r in by["squeeze"] + by["reduce"]), default=1.0),
        "reduced": len(by["reduce"]),
        "reduced_pages": [{"page": r.get("page"), "scale": r["scale"]} for r in by["reduce"]],
        "max_spine_white_mm": mm(max((r["spine_white_px"] for r in reports), default=0)),
    }


def summary_text(summ: dict) -> str | None:
    """Одна строка в предупреждения сборки; None, если этап ничего не менял."""
    if not (summ["cropped"] or summ["squeezed"] or summ["reduced"]):
        return None
    bits = []
    if summ["cropped"]:
        bits.append(f"белое поле у корешка подрезано у {summ['cropped']} стр. (до {summ['max_crop_mm']:.1f} мм)")
    if summ["squeezed"]:
        bits.append(f"сжато по ширине {summ['squeezed']} стр. (до {(summ['max_squeeze'] - 1) * 100:.1f}%)")
    if summ["reduced"]:
        names = ", ".join(f"{r['page']} ({r['scale'] * 100:.0f}%)" for r in summ["reduced_pages"][:8])
        more = f" и ещё {summ['reduced'] - 8}" if summ["reduced"] > 8 else ""
        bits.append(f"уменьшено целиком {summ['reduced']} стр. - шире формата, белого у корешка нет: {names}{more}")
    return "нормализация страниц: " + "; ".join(bits)


def check_uniform(sheets, sheet_w: int, sheet_h: int) -> list[str]:
    """Проверка результата по готовым прямоугольникам страниц. sheets: [(номер листа, [(x0, y0, x1, y1), ...]), ...].

    Листы с одной широкой страницей (разворот на весь лист) не проверяются. Допуск - 0 px."""
    errs, sizes = [], {}
    for idx, rects in sheets:
        rs = sorted((tuple(r) for r in rects), key=lambda r: r[0])
        rs = [r for r in rs if r[2] - r[0] < sheet_w // 2]
        if not rs:
            continue
        for r in rs:
            sizes.setdefault((r[2] - r[0], r[3] - r[1]), []).append(idx)
            if r[1] != sheet_h - r[3]:
                errs.append(f"лист {idx}: верхнее поле {r[1]} px != нижнее {sheet_h - r[3]} px")
        if len(rs) == 2:
            a, b = rs
            if a[0] != sheet_w - b[2]:
                errs.append(f"лист {idx}: левое поле {a[0]} px != правое {sheet_w - b[2]} px")
            if a[2] + b[0] != sheet_w:
                errs.append(f"лист {idx}: середина между страницами смещена от центра листа на {(a[2] + b[0] - sheet_w) / 2:+.1f} px")
    if len(sizes) > 1:
        main = max(sizes, key=lambda k: len(sizes[k]))
        for size, idxs in sizes.items():
            if size != main:
                errs.append(f"листы {sorted(set(idxs))[:10]}: страница {size[0]}x{size[1]} px, а формат сборки {main[0]}x{main[1]} px")
    return errs
