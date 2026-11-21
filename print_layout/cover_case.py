"""Обложка на двух листах под переплётный картон (политурка).

Лист 1 — лицевая сторона и корешок, лист 2 — оборот. На стыке клапан склейки.
Старый режим «одним листом» живёт в cover_sheet и здесь не меняется.

Координаты развёртки: x слева направо по итоговому формату (рез), y сверху вниз.
Ноль — угол реза, не вылет. Вылет лежит снаружи (отрицательные координаты).
"""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

SHEET_SIZES = {"A4": (210.0, 297.0), "A3": (297.0, 420.0), "A5": (148.0, 210.0)}

DEFAULTS = {
    "sheet": "A4",
    "board_mm": 2.0,
    "hinge_mm": 7.0,
    "turn_mm": 15.0,
    "flap_mm": 10.0,
    "bleed_mm": 3.0,
    "printer_margin_mm": 5.0,
    "kant_mm": 3.0,
    "flap_style": "overlap",
    "split": "front_spine",
    "corner_gap_mm": 2.0,
}

# Светлая полоса клапана, если не нахлёст картинки. Тёплая, чтобы её было видно на белом поле.
FLAP_STRIP = (236, 232, 220)
FLAP_TINT = (255, 236, 170)

_NUM_RANGE = {
    "case_board_mm": (0.5, 6.0),
    "case_hinge_mm": (0.0, 20.0),
    "case_turn_mm": (0.0, 40.0),
    "case_flap_mm": (0.0, 30.0),
    "case_bleed_mm": (0.0, 10.0),
    "case_margin_mm": (0.0, 25.0),
    "case_kant_mm": (0.0, 15.0),
}

ROLE_RU = {
    "front_spine": "лицо + корешок",
    "back": "оборот",
    "front": "лицо",
    "back_spine": "оборот + корешок",
}
GLUE_RU = {
    "front_spine": "клеить под оборот",
    "front": "клеить под лист с корешком",
    "back": "этот край на клапан листа 1",
    "back_spine": "этот край на клапан листа 1",
}

# Сплошная — рез и срез угла. Длинный пунктир — сгиб корешка.
# Короткий пунктир — загиб. Точки — край картона у шарнира. Синий пунктир — клапан.
STYLES = {
    "cut": {"dash": None, "width_mm": 0.15, "color": (0, 0, 0)},
    "spine_fold": {"dash": (1.8, 1.1), "width_mm": 0.15, "color": (0, 0, 0)},
    "turn_fold": {"dash": (3.2, 1.5), "width_mm": 0.15, "color": (45, 45, 45)},
    "board": {"dash": (0.45, 0.9), "width_mm": 0.15, "color": (20, 20, 20)},
    "flap": {"dash": (1.2, 0.8), "width_mm": 0.25, "color": (180, 90, 20)},
    "corner": {"dash": None, "width_mm": 0.2, "color": (0, 0, 0)},
    "seam": {"dash": (2.4, 0.8, 0.4, 0.8), "width_mm": 0.15, "color": (25, 70, 140)},
    "trim": {"dash": None, "width_mm": 0.15, "color": (90, 90, 90)},
}


class Scale:
    """Миллиметры в пиксели. Половинки округляются вверх, не банковским round."""

    def __init__(self, dpi: float):
        self.dpi = float(dpi)

    def __call__(self, mm: float) -> int:
        return int(math.floor(float(mm) * self.dpi / 25.4 + 0.5))


def _fmt(v: float) -> str:
    s = f"{float(v):.1f}"
    return s[:-2] if s.endswith(".0") else s


def _font(px: int):
    px = max(1, int(px))
    for p in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "C:/Windows/Fonts/arial.ttf",
        "C:/Windows/Fonts/segoeui.ttf",
    ):
        try:
            return ImageFont.truetype(p, px)
        except OSError:
            continue
    return ImageFont.load_default()


def clean_setting(key: str, value):
    """Проверка одного поля панели. Пустое число — «брать дефолт» (None)."""
    if key == "cover_mode":
        v = str(value or "whole")
        if v not in ("whole", "case"):
            raise ValueError("режим обложки: целиком (whole) или два листа (case)")
        return v
    if key == "case_sheet":
        v = str(value or "A4")
        if v not in SHEET_SIZES:
            raise ValueError("формат листа: A4, A3 или A5")
        return v
    if key == "case_flap":
        v = str(value or "overlap")
        if v not in ("overlap", "strip"):
            raise ValueError("клапан: нахлёст изображения (overlap) или светлая полоса (strip)")
        return v
    if key == "case_split":
        v = str(value or "front_spine")
        if v not in ("front_spine", "back_spine"):
            raise ValueError("корешок: с лицом (front_spine) или на листе оборота (back_spine)")
        return v
    if key in _NUM_RANGE:
        if value in (None, ""):
            return None
        v = round(float(value), 2)
        lo, hi = _NUM_RANGE[key]
        if not lo <= v <= hi:
            raise ValueError(f"{key}: {lo:g}..{hi:g} мм")
        return v
    raise ValueError(key)


def opts_from_settings(st: dict | None) -> dict:
    """Поля .cover_settings.json → аргументы geometry. Пустые — дефолты."""
    st = st or {}

    def num(key, default):
        v = st.get(key)
        if v in (None, ""):
            return default
        return float(v)

    sheet = st.get("case_sheet") or "A4"
    if sheet not in SHEET_SIZES:
        sheet = "A4"
    flap = st.get("case_flap") or "overlap"
    if flap not in ("overlap", "strip"):
        flap = "overlap"
    split = st.get("case_split") or "front_spine"
    if split not in ("front_spine", "back_spine"):
        split = "front_spine"
    return {
        "sheet": sheet,
        "board_mm": num("case_board_mm", DEFAULTS["board_mm"]),
        "hinge_mm": num("case_hinge_mm", DEFAULTS["hinge_mm"]),
        "turn_mm": num("case_turn_mm", DEFAULTS["turn_mm"]),
        "flap_mm": num("case_flap_mm", DEFAULTS["flap_mm"]),
        "bleed_mm": num("case_bleed_mm", DEFAULTS["bleed_mm"]),
        "printer_margin_mm": num("case_margin_mm", DEFAULTS["printer_margin_mm"]),
        "kant_mm": num("case_kant_mm", DEFAULTS["kant_mm"]),
        "flap_style": flap,
        "split": split,
        "corner_gap_mm": DEFAULTS["corner_gap_mm"],
    }


def _segments(front_w, back_w, spine, hinge, turn, rtl):
    if rtl:
        parts = [
            ("turn_front", turn), ("board_front", front_w), ("hinge_front", hinge), ("spine", spine),
            ("hinge_back", hinge), ("board_back", back_w), ("turn_back", turn),
        ]
    else:
        parts = [
            ("turn_back", turn), ("board_back", back_w), ("hinge_back", hinge), ("spine", spine),
            ("hinge_front", hinge), ("board_front", front_w), ("turn_front", turn),
        ]
    x = 0.0
    out = []
    for name, w in parts:
        out.append({"name": name, "x0": x, "x1": x + w, "w": w})
        x += w
    return out


def _split_x(segments, split, rtl):
    by = {s["name"]: s for s in segments}
    if split == "front_spine":
        # граница корешка и шарнира оборота: корешок остаётся с лицом
        return by["spine"]["x1"] if rtl else by["spine"]["x0"]
    # корешок уезжает на лист оборота: стык у корешкового края лицевой крышки
    return by["board_front"]["x1"] if rtl else by["board_front"]["x0"]


def _choose_orientation(sheet, piece_widths, piece_h, margin):
    short, long = SHEET_SIZES[sheet]
    options = []
    for orient, sw, sh in (("portrait", short, long), ("landscape", long, short)):
        pw, ph = sw - 2 * margin, sh - 2 * margin
        width_over = max(0.0, max(piece_widths) - pw)
        height_over = max(0.0, piece_h - ph)
        options.append({
            "orientation": orient, "w": sw, "h": sh,
            "printable_w": pw, "printable_h": ph,
            "width_over": width_over, "height_over": height_over,
            "fits": width_over <= 0.05 and height_over <= 0.05,
        })
    fitting = [o for o in options if o["fits"]]
    if fitting:
        portrait = [o for o in fitting if o["orientation"] == "portrait"]
        return portrait[0] if portrait else fitting[0]
    height_ok = [o for o in options if o["height_over"] <= 0.05]
    if height_ok:
        return min(height_ok, key=lambda o: o["width_over"])
    return min(options, key=lambda o: (o["height_over"], o["width_over"]))


def _legend_lines(spec, g):
    bf, bb = g["board"]["front_w"], g["board"]["back_w"]
    if abs(bf - bb) < 0.05:
        boards = f"{bf:.0f}×{g['board']['h']:.0f}"
    else:
        boards = f"лицо {bf:.0f} / оборот {bb:.0f} × {g['board']['h']:.0f}"
    return [
        f"Лист {spec['n']}/2 · {ROLE_RU[spec['role']]}",
        "сплошная — рез (итоговый формат)",
        "длинный пунктир — сгиб корешка",
        "короткий пунктир — загиб за картон",
        "точки — край крышки и шарнир",
        f"клапан склейки — {GLUE_RU[spec['role']]}",
        "крест — метка совмещения листов",
        (f"крышка {boards} мм, корешок {g['spine_mm']:.1f} мм, "
         f"картон {g['board_thick_mm']:.0f} мм, кант {g['kant_mm']:.0f}"),
    ]


def geometry(block_front_mm, block_back_mm, block_h_mm, spine_mm, *,
             rtl=False, sheet="A4", board_mm=2.0, hinge_mm=7.0, turn_mm=15.0,
             flap_mm=10.0, bleed_mm=3.0, printer_margin_mm=5.0, kant_mm=3.0,
             flap_style="overlap", split="front_spine", corner_gap_mm=2.0) -> dict:
    """Развёртка в миллиметрах: зоны, метки, два листа, предупреждения. Без картинок."""
    if sheet not in SHEET_SIZES:
        sheet = "A4"
    if flap_style not in ("overlap", "strip"):
        flap_style = "overlap"
    if split not in ("front_spine", "back_spine"):
        split = "front_spine"
    front_w = max(1.0, float(block_front_mm)) + float(kant_mm)
    back_w = max(1.0, float(block_back_mm)) + float(kant_mm)
    board_h = max(1.0, float(block_h_mm)) + 2 * float(kant_mm)
    spine = max(0.0, float(spine_mm))
    hinge, turn = max(0.0, float(hinge_mm)), max(0.0, float(turn_mm))
    flap, bleed = max(0.0, float(flap_mm)), max(0.0, float(bleed_mm))
    margin = max(0.0, float(printer_margin_mm))
    gap = max(0.0, float(corner_gap_mm))

    segments = _segments(front_w, back_w, spine, hinge, turn, bool(rtl))
    cut_w = segments[-1]["x1"]
    cut_h = turn + board_h + turn
    split_x = _split_x(segments, split, bool(rtl))
    warnings = []
    if rtl:
        room = cut_w - split_x
        flap_eff = min(flap, room)
        s1_span, s2_span = (0.0, split_x + flap_eff), (split_x, cut_w)
    else:
        room = split_x
        flap_eff = min(flap, room)
        s1_span, s2_span = (split_x - flap_eff, cut_w), (0.0, split_x)
    if flap_eff + 1e-6 < flap:
        warnings.append({
            "code": "flap", "need_mm": round(flap, 1), "have_mm": round(flap_eff, 1),
            "text": f"Клапан урезан до {_fmt(flap_eff)} мм: до края оборота меньше запрошенных {_fmt(flap)} мм.",
        })
    role1 = "front_spine" if split == "front_spine" else "front"
    role2 = "back" if split == "front_spine" else "back_spine"
    ov0 = max(s1_span[0], s2_span[0])
    ov1 = min(s1_span[1], s2_span[1])
    piece_h = cut_h + 2 * bleed
    raw = [
        {"n": 1, "role": role1, "x0": s1_span[0], "x1": s1_span[1]},
        {"n": 2, "role": role2, "x0": s2_span[0], "x1": s2_span[1]},
    ]
    for s in raw:
        s["piece_w"] = (s["x1"] - s["x0"]) + 2 * bleed
        s["piece_h"] = piece_h
    orient = _choose_orientation(sheet, [s["piece_w"] for s in raw], piece_h, margin)
    pw, ph = orient["printable_w"], orient["printable_h"]

    def _width_text(spec, need, have):
        if spec["role"] == "front_spine":
            return (
                f"Лицо + корешок не влезают по ширине: нужно {_fmt(need)} мм, "
                f"на листе печатается {_fmt(have)} мм "
                f"({sheet} {orient['orientation']}, поля принтера {_fmt(margin)} мм). "
                f"Поставьте корешок на лист с оборотом."
            )
        who = "Оборот + корешок" if spec["role"] == "back_spine" else "Лист"
        return (
            f"{who} не влезает по ширине: нужно {_fmt(need)} мм, "
            f"на листе печатается {_fmt(have)} мм "
            f"({sheet}, поля принтера {_fmt(margin)} мм)."
        )

    for spec in raw:
        if spec["piece_w"] > pw + 0.05:
            warnings.append({
                "code": "width",
                "need_mm": round(spec["piece_w"], 1),
                "have_mm": round(pw, 1),
                "sheet": spec["n"],
                "suggest": "back_spine" if spec["role"] == "front_spine" else None,
                "text": _width_text(spec, spec["piece_w"], pw),
            })
    if piece_h > ph + 0.05:
        warnings.append({
            "code": "height",
            "need_mm": round(piece_h, 1),
            "have_mm": round(ph, 1),
            "text": (
                f"С загибами не влезает по высоте: нужно {_fmt(piece_h)} мм, "
                f"печатаемая высота {_fmt(ph)} мм "
                f"(лист {_fmt(orient['h'])} мм, поля {_fmt(margin)}+{_fmt(margin)} мм)."
            ),
        })

    by = {s["name"]: s for s in segments}
    y_board0, y_board1 = turn, turn + board_h
    boards = []
    for name, key in (("back", "board_back"), ("front", "board_front"), ("spine", "spine")):
        s = by[key]
        boards.append({"name": name, "x0": s["x0"], "x1": s["x1"], "y0": y_board0, "y1": y_board1})
    d = turn - gap * math.sqrt(2)
    if d < turn * 0.25:
        d = turn * 0.5
    corners = [
        {"corner": "tl", "x0": 0.0, "y0": d, "x1": d, "y1": 0.0},
        {"corner": "tr", "x0": cut_w - d, "y0": 0.0, "x1": cut_w, "y1": d},
        {"corner": "bl", "x0": 0.0, "y0": cut_h - d, "x1": d, "y1": cut_h},
        {"corner": "br", "x0": cut_w - d, "y0": cut_h - d, "x1": cut_w, "y1": cut_h},
    ]
    cx = (ov0 + ov1) / 2
    registration = [
        {"x": cx, "y": turn / 2, "id": "top"},
        {"x": cx, "y": cut_h - turn / 2, "id": "bottom"},
        {"x": cx, "y": -bleed / 2, "id": "bleed_top"},
        {"x": cx, "y": cut_h + bleed / 2, "id": "bleed_bottom"},
    ]
    # шарнирная сторона крышки — та, что смотрит на корешок (не передний обрез)
    hinge_edges = []
    if abs(by["board_back"]["x1"] - by["hinge_back"]["x0"]) < 1e-6:
        hinge_edges.append(by["board_back"]["x1"])
    else:
        hinge_edges.append(by["board_back"]["x0"])
    if abs(by["board_front"]["x0"] - by["hinge_front"]["x1"]) < 1e-6:
        hinge_edges.append(by["board_front"]["x0"])
    else:
        hinge_edges.append(by["board_front"]["x1"])

    line_h = 3.5
    sheets = []
    for spec in raw:
        place_y = margin
        slack = pw - spec["piece_w"]
        place_x = margin + (slack / 2 if slack > 0 else 0)
        sheets.append({**spec, "place_x": place_x, "place_y": place_y, "_slack_h": ph - piece_h})
    # g ещё не собран — легенда считается после, ей нужен словарь. Собираем каркас и дополняем.
    g = {
        "sheet": sheet,
        "rtl": bool(rtl),
        "split": split,
        "flap_style": flap_style,
        "block_mm": {"front": float(block_front_mm), "back": float(block_back_mm), "h": float(block_h_mm)},
        "board": {"front_w": front_w, "back_w": back_w, "h": board_h},
        "board_thick_mm": float(board_mm),
        "kant_mm": float(kant_mm),
        "hinge_mm": hinge,
        "turn_mm": turn,
        "flap_mm": flap_eff,
        "flap_requested_mm": flap,
        "bleed_mm": bleed,
        "printer_margin_mm": margin,
        "corner_gap_mm": gap,
        "spine_mm": spine,
        "cut": {"w": cut_w, "h": cut_h},
        "segments": segments,
        "overlap": {"x0": ov0, "x1": ov1},
        "sheet_format": {
            "name": sheet, "w": orient["w"], "h": orient["h"],
            "orientation": orient["orientation"],
            "printable_w": pw, "printable_h": ph,
        },
        "warnings": warnings,
        "marks": {
            "cut": {"x0": 0.0, "y0": 0.0, "x1": cut_w, "y1": cut_h},
            "spine_folds": [by["spine"]["x0"], by["spine"]["x1"]],
            "turn_folds": {"h": [turn, cut_h - turn], "v": [turn, cut_w - turn]},
            "boards": boards,
            "hinge_edges": hinge_edges,
            "corners": corners,
            "registration": registration,
            "styles": STYLES,
            "flap": {"x0": ov0, "x1": ov1, "y0": 0.0, "y1": cut_h},
        },
    }
    for spec in sheets:
        lines = _legend_lines(spec, g)
        need = len(lines) * line_h + 2
        gap_below = spec.pop("_slack_h")
        if gap_below >= need + 1:
            leg = {
                "x": spec["place_x"],
                "y": spec["place_y"] + spec["piece_h"] + 1.2,
                "w": max(40.0, min(spec["piece_w"], pw)),
                "h": need,
            }
        else:
            leg = {
                "x": spec["place_x"] + bleed + 1,
                "y": spec["place_y"] + bleed + 0.6,
                "w": max(30.0, spec["piece_w"] - 2 * bleed - 2),
                "h": max(8.0, min(turn - 1, need)),
            }
        spec["legend"] = lines
        spec["legend_mm"] = leg
        spec["label"] = lines[0]
    g["sheets"] = sheets
    return g


def sheet_px(spec, g, x_mm, y_mm, dpi) -> tuple[int, int]:
    """Пиксель листа, в который попадает точка развёртки (x, y) в мм."""
    sc = dpi if isinstance(dpi, Scale) else Scale(dpi)
    sx = sc(spec["place_x"]) + sc(x_mm + g["bleed_mm"]) - sc(spec["x0"])
    sy = sc(spec["place_y"]) + sc(y_mm + g["bleed_mm"])
    return sx, sy


def _spread_array(front, back, spine, g, sc: Scale):
    bleed = g["bleed_mm"]
    cut_w, cut_h = g["cut"]["w"], g["cut"]["h"]
    arr = np.full((sc(cut_h + 2 * bleed), sc(cut_w + 2 * bleed), 3), 255, np.uint8)

    def X(mm):
        return sc(mm + bleed)

    def Y(mm):
        return sc(mm + bleed)

    by = {s["name"]: s for s in g["segments"]}
    y0, y1 = g["turn_mm"], g["turn_mm"] + g["board"]["h"]

    def paste(im, x0, x1, fill):
        xa, xb = X(x0), X(x1)
        ya, yb = Y(y0), Y(y1)
        if xb <= xa or yb <= ya:
            return
        if im is None:
            arr[ya:yb, xa:xb] = fill
            return
        src = im.convert("RGB")
        if src.size != (xb - xa, yb - ya):
            src = src.resize((xb - xa, yb - ya), Image.Resampling.LANCZOS)
        arr[ya:yb, xa:xb] = np.asarray(src)

    paste(back, by["board_back"]["x0"], by["board_back"]["x1"], (214, 214, 214))
    paste(front, by["board_front"]["x0"], by["board_front"]["x1"], (214, 214, 214))
    if g["spine_mm"] > 0:
        paste(spine, by["spine"]["x0"], by["spine"]["x1"], (32, 32, 32))

    def copy_col(src_x, xa, xb):
        if xb <= xa or not (0 <= src_x < arr.shape[1]):
            return
        arr[Y(y0):Y(y1), xa:xb] = arr[Y(y0):Y(y1), src_x:src_x + 1]

    for hinge, board in (("hinge_back", "board_back"), ("hinge_front", "board_front")):
        h, b = by[hinge], by[board]
        if abs(b["x1"] - h["x0"]) < 1e-6:
            copy_col(X(b["x1"]) - 1, X(h["x0"]), X(h["x1"]))
        else:
            copy_col(X(b["x0"]), X(h["x0"]), X(h["x1"]))
    for turn_name, board_name in (("turn_back", "board_back"), ("turn_front", "board_front")):
        t, b = by[turn_name], by[board_name]
        if abs(b["x0"] - t["x1"]) < 1e-6:
            copy_col(X(b["x0"]), X(t["x0"]), X(t["x1"]))
        else:
            copy_col(X(b["x1"]) - 1, X(t["x0"]), X(t["x1"]))

    top = arr[Y(y0):Y(y0) + 1, X(0):X(cut_w)].copy()
    if Y(y0) > Y(0):
        arr[Y(0):Y(y0), X(0):X(cut_w)] = top
    bot_i = Y(y1) - 1
    bot = arr[bot_i:bot_i + 1, X(0):X(cut_w)].copy()
    if Y(cut_h) > Y(y1):
        arr[Y(y1):Y(cut_h), X(0):X(cut_w)] = bot

    edge = arr[Y(0):Y(0) + 1, X(0):X(cut_w)].copy()
    if Y(0) > 0:
        arr[0:Y(0), X(0):X(cut_w)] = edge
    edge = arr[Y(cut_h) - 1:Y(cut_h), X(0):X(cut_w)].copy()
    if Y(cut_h) < arr.shape[0]:
        arr[Y(cut_h):, X(0):X(cut_w)] = edge
    col = arr[:, X(0):X(0) + 1].copy()
    if X(0) > 0:
        arr[:, 0:X(0)] = col
    col = arr[:, X(cut_w) - 1:X(cut_w)].copy()
    if X(cut_w) < arr.shape[1]:
        arr[:, X(cut_w):] = col
    return arr


def _place_on_sheet(arr, spec, g, sc: Scale):
    fmt = g["sheet_format"]
    sheet = np.full((sc(fmt["h"]), sc(fmt["w"]), 3), 255, np.uint8)
    src_x0 = sc(spec["x0"])
    src_x1 = sc(spec["x1"] + 2 * g["bleed_mm"])
    src_y1 = sc(g["cut"]["h"] + 2 * g["bleed_mm"])
    crop = arr[0:src_y1, src_x0:src_x1]
    px0, py0 = sc(spec["place_x"]), sc(spec["place_y"])
    if px0 < 0:
        crop = crop[:, -px0:]
        px0 = 0
    if py0 < 0:
        crop = crop[-py0:, :]
        py0 = 0
    max_h = sheet.shape[0] - py0
    max_w = sheet.shape[1] - px0
    if max_h > 0 and max_w > 0 and crop.size:
        crop = crop[:max_h, :max_w]
        sheet[py0:py0 + crop.shape[0], px0:px0 + crop.shape[1]] = crop
    return sheet


def _paint_strip(sheet, spec, g, sc: Scale):
    ov = g["overlap"]
    x0, _ = sheet_px(spec, g, ov["x0"], 0, sc)
    x1, _ = sheet_px(spec, g, ov["x1"], 0, sc)
    _, y0 = sheet_px(spec, g, ov["x0"], 0, sc)
    _, y1 = sheet_px(spec, g, ov["x0"], g["cut"]["h"], sc)
    if x1 < x0:
        x0, x1 = x1, x0
    if y1 < y0:
        y0, y1 = y1, y0
    x0, x1 = max(0, x0), min(sheet.shape[1], x1)
    y0, y1 = max(0, y0), min(sheet.shape[0], y1)
    if x1 > x0 and y1 > y0:
        sheet[y0:y1, x0:x1] = FLAP_STRIP


def _draw_marks(im: Image.Image, spec, g, sc: Scale, face_folds: bool = False) -> Image.Image:
    arr = np.array(im)
    ov = g["overlap"]
    # лёгкая заливка зоны клапана поверх картинки — саму картинку в artwork не трогаем
    if ov["x1"] > ov["x0"] + 0.2:
        inset = 0.4
        x0, _ = sheet_px(spec, g, ov["x0"] + inset, 0, sc)
        x1, _ = sheet_px(spec, g, ov["x1"] - inset, 0, sc)
        _, y0 = sheet_px(spec, g, ov["x0"], 0, sc)
        _, y1 = sheet_px(spec, g, ov["x0"], g["cut"]["h"], sc)
        x0, x1 = sorted((max(0, x0), min(arr.shape[1], x1)))
        y0, y1 = sorted((max(0, y0), min(arr.shape[0], y1)))
        if x1 > x0 and y1 > y0 and g["flap_style"] != "strip" and spec["n"] == 1:
            sub = arr[y0:y1, x0:x1].astype(np.uint16)
            tint = np.array(FLAP_TINT, dtype=np.uint16)
            arr[y0:y1, x0:x1] = ((sub * 5 + tint) // 6).astype(np.uint8)

    h, w = arr.shape[:2]

    def put(x, y, color):
        if 0 <= x < w and 0 <= y < h:
            arr[y, x] = color

    def stroke(points, style):
        color = style["color"]
        width = max(1, sc(style["width_mm"]))
        rad = (width - 1) // 2
        dash = style["dash"]
        if dash:
            pattern = [max(1, sc(v)) for v in dash]
        else:
            pattern = None
        # ломаная из одного отрезка или списка пар уже в пикселях листа
        for (x0, y0), (x1, y1) in points:
            _bresenham(put, x0, y0, x1, y1, color, rad, pattern)

    def seg_line(xa, ya, xb, yb, key):
        p0 = sheet_px(spec, g, xa, ya, sc)
        p1 = sheet_px(spec, g, xb, yb, sc)
        stroke([(p0, p1)], STYLES[key])

    def covers_x(x):
        return spec["x0"] - 0.05 <= x <= spec["x1"] + 0.05

    # рез: три внешних края итогового формата. Стык — не рез.
    xa, xb = max(spec["x0"], 0.0), min(spec["x1"], g["cut"]["w"])
    if xb > xa:
        seg_line(xa, 0, xb, 0, "cut")
        seg_line(xa, g["cut"]["h"], xb, g["cut"]["h"], "cut")
    if spec["x0"] <= 0.05:
        seg_line(0, 0, 0, g["cut"]["h"], "cut")
    if spec["x1"] >= g["cut"]["w"] - 0.05:
        seg_line(g["cut"]["w"], 0, g["cut"]["w"], g["cut"]["h"], "cut")
    # загиб. По умолчанию не на лицевой крышке: короткие засечки только в зоне загиба
    # (бумага, которая уходит за картон). face_folds — прежние линии по всей крышке.
    turn = g["turn_mm"]
    cut_w, cut_h = g["cut"]["w"], g["cut"]["h"]
    side_turn = [(0.0, turn), (cut_w - turn, cut_w)]
    head_turn = [(0.0, turn), (cut_h - turn, cut_h)]

    def seg_span(xa, ya, xb, yb, key, spans, along):
        if along == "x":
            y = ya
            x0, x1 = sorted((xa, xb))
            for a, b in spans:
                lo, hi = max(x0, min(a, b)), min(x1, max(a, b))
                if hi > lo + 0.05:
                    seg_line(lo, y, hi, y, key)
        else:
            x = xa
            y0, y1 = sorted((ya, yb))
            if not covers_x(x):
                return
            for a, b in spans:
                lo, hi = max(y0, min(a, b)), min(y1, max(a, b))
                if hi > lo + 0.05:
                    seg_line(x, lo, x, hi, key)

    if face_folds:
        seg_line(spec["x0"], turn, spec["x1"], turn, "turn_fold")
        seg_line(spec["x0"], cut_h - turn, spec["x1"], cut_h - turn, "turn_fold")
        for x in g["marks"]["turn_folds"]["v"]:
            if covers_x(x):
                seg_line(x, 0, x, cut_h, "turn_fold")
    else:
        tick = min(4.0, turn)
        short_x = [(0.0, tick), (cut_w - tick, cut_w)]
        seg_span(spec["x0"], turn, spec["x1"], turn, "turn_fold", short_x, "x")
        seg_span(spec["x0"], cut_h - turn, spec["x1"], cut_h - turn, "turn_fold", short_x, "x")
        for x in g["marks"]["turn_folds"]["v"]:
            seg_span(x, 0, x, cut_h, "turn_fold", head_turn, "y")
    # сгибы корешка — всегда на всю высоту, и при выключенном пунктире на лице
    for x in g["marks"]["spine_folds"]:
        if covers_x(x) and g["spine_mm"] > 0:
            seg_line(x, 0, x, cut_h, "spine_fold")
    # край крышки со стороны шарнира (точки). На лице — только если включён пунктир.
    for x in g["marks"]["hinge_edges"]:
        if not covers_x(x):
            continue
        if face_folds:
            seg_line(x, turn, x, cut_h - turn, "board")
        else:
            tick = min(4.0, turn)
            seg_span(x, turn - tick, x, turn - 0.4, "board", head_turn, "y")
            seg_span(x, cut_h - turn + 0.4, x, cut_h - turn + tick, "board", head_turn, "y")
    trim_y = g.get("trim_y_mm")
    if trim_y:
        try:
            ty = float(trim_y)
        except (TypeError, ValueError):
            ty = 0.0
        if 0.5 < ty < cut_h - 0.5:
            tick = min(4.0, turn)
            seg_span(0.0, ty, cut_w, ty, "trim", [(0.0, tick), (cut_w - tick, cut_w)], "x")
    # клапан
    if ov["x1"] > ov["x0"]:
        seg_line(ov["x0"], 0, ov["x1"], 0, "flap")
        seg_line(ov["x0"], g["cut"]["h"], ov["x1"], g["cut"]["h"], "flap")
        seg_line(ov["x0"], 0, ov["x0"], g["cut"]["h"], "flap")
        seg_line(ov["x1"], 0, ov["x1"], g["cut"]["h"], "flap")
    # срезы углов — только у внешнего угла этого листа
    for c in g["marks"]["corners"]:
        outer_x = 0.0 if c["corner"] in ("tl", "bl") else g["cut"]["w"]
        if covers_x(outer_x):
            seg_line(c["x0"], c["y0"], c["x1"], c["y1"], "corner")
    # метки совмещения
    arm = max(2, sc(3.2))
    for r in g["marks"]["registration"]:
        if not covers_x(r["x"]):
            continue
        sx, sy = sheet_px(spec, g, r["x"], r["y"], sc)
        for i in range(-arm, arm + 1):
            put(sx + i, sy, (0, 0, 0))
            put(sx, sy + i, (0, 0, 0))
        ring = max(2, sc(2.2))
        _circle(put, sx, sy, ring, (0, 0, 0))

    out = Image.fromarray(arr)
    _draw_legend(out, spec, g, sc)
    return out


def _bresenham(put, x0, y0, x1, y1, color, rad, pattern):
    dx, dy = abs(x1 - x0), abs(y1 - y0)
    sx, sy = (1 if x0 < x1 else -1), (1 if y0 < y1 else -1)
    err = dx - dy
    x, y = x0, y0
    step = 0
    phase = _dash_phase(pattern) if pattern else None
    while True:
        draw = True
        if phase is not None:
            draw = phase(step)
        if draw:
            for ox in range(-rad, rad + 1):
                for oy in range(-rad, rad + 1):
                    put(x + ox, y + oy, color)
        if x == x1 and y == y1:
            break
        e2 = 2 * err
        if e2 > -dy:
            err -= dy
            x += sx
        if e2 < dx:
            err += dx
            y += sy
        step += 1


def _dash_phase(pattern):
    runs = [max(1, int(v)) for v in pattern]
    total = sum(runs)

    def on(step):
        i = step % total
        acc = 0
        painting = True
        for run in runs:
            acc += run
            if i < acc:
                return painting
            painting = not painting
        return True

    return on


def _circle(put, cx, cy, r, color):
    x, y, err = r, 0, 1 - r
    while x >= y:
        for px, py in ((cx + x, cy + y), (cx + y, cy + x), (cx - y, cy + x), (cx - x, cy + y),
                       (cx - x, cy - y), (cx - y, cy - x), (cx + y, cy - x), (cx + x, cy - y)):
            put(px, py, color)
        y += 1
        if err < 0:
            err += 2 * y + 1
        else:
            x -= 1
            err += 2 * (y - x) + 1


def _draw_legend(im: Image.Image, spec, g, sc: Scale):
    box = spec["legend_mm"]
    x, y = sc(box["x"]), sc(box["y"])
    fnt = _font(max(1, sc(2.35)))
    lh = max(1, sc(3.5))
    d = ImageDraw.Draw(im)
    ink = (35, 35, 35)
    for i, line in enumerate(spec["legend"]):
        d.text((x, y + i * lh), line, font=fnt, fill=ink)


def render(front, back, spine, geom: dict, dpi: float = 300, marks: bool = True, face_folds: bool = False) -> dict:
    """Два листа и исходная развёртка. artwork — до меток (для проверки стыковки)."""
    sc = Scale(dpi)
    arr = _spread_array(front, back, spine, geom, sc)
    bleed = geom["bleed_mm"]
    spread = Image.fromarray(arr[sc(bleed):sc(bleed) + sc(geom["cut"]["h"]),
                                 sc(bleed):sc(bleed) + sc(geom["cut"]["w"])].copy())
    arts = []
    for spec in geom["sheets"]:
        sheet = _place_on_sheet(arr, spec, geom, sc)
        if geom["flap_style"] == "strip" and spec["n"] == 1:
            _paint_strip(sheet, spec, geom, sc)
        arts.append(Image.fromarray(sheet))
    finals = []
    for spec, art in zip(geom["sheets"], arts):
        finals.append(_draw_marks(art, spec, geom, sc, face_folds=face_folds) if marks else art.copy())
    return {"sheets": finals, "artwork": arts, "spread": spread, "dpi": float(dpi)}


def stitch(artwork, geom: dict, dpi: float) -> Image.Image:
    """Сложить два листа по координатам развёртки.

    В нахлёсте побеждает лист без клапана-полосы (лист 2): при нахлёсте картинки
    пиксели совпадают, при светлой полосе полоса уходит под картинку оборота.
    """
    sc = Scale(dpi)
    canvas = np.full((sc(geom["cut"]["h"]), sc(geom["cut"]["w"]), 3), 255, np.uint8)
    for art, spec in zip(artwork, geom["sheets"]):
        src = np.asarray(art)
        x0, x1 = spec["x0"], spec["x1"]
        sx0 = sc(spec["place_x"]) + sc(x0 + geom["bleed_mm"]) - sc(spec["x0"])
        sx1 = sc(spec["place_x"]) + sc(x1 + geom["bleed_mm"]) - sc(spec["x0"])
        sy0 = sc(spec["place_y"]) + sc(geom["bleed_mm"])
        sy1 = sc(spec["place_y"]) + sc(geom["cut"]["h"] + geom["bleed_mm"])
        crop = src[sy0:sy1, sx0:sx1]
        dx = sc(x0)
        canvas[:, dx:dx + crop.shape[1]] = crop
    return Image.fromarray(canvas)


def write_pdf(path, sheets, geom: dict) -> None:
    from .pdf import write_pdf as _write
    fmt = geom["sheet_format"]
    _write(Path(path), list(sheets), page_w_mm=fmt["w"], page_h_mm=fmt["h"],
           title="Обложка на картоне, 2 листа")


def prepare_panels(front, back, geom: dict, dpi: float, *, spine_text="", spine_dark=True,
                   spine_inset=None, spine_font_min_mm=1.1, spine_inset_min_mm=6.0, seed="",
                   band_style="hatch", band_color="spine", band_divider=False, rtl=False,
                   bg_art=None, text_span_mm=None, text_origin_mm=0.0):
    """Собрать лицо, оборот и корешок в размер крышек. Тот же бортик и корешок, что у обычной обложки."""
    from .cover_sheet import _median_rgb, _place_panel, spine_design
    sc = Scale(dpi)
    bh = max(1, sc(geom["board"]["h"]))
    fw = max(1, sc(geom["board"]["front_w"]))
    bw = max(1, sc(geom["board"]["back_w"]))
    sw = max(1, sc(geom["spine_mm"])) if geom["spine_mm"] > 0 else 0
    meta = {}
    spine_im = None
    if sw:
        spine_im, meta = spine_design(
            sw, bh, spine_text or "", spine_inset, bool(spine_dark),
            float(spine_font_min_mm), float(spine_inset_min_mm), seed=seed or "", bg_art=bg_art,
            text_span_mm=text_span_mm, text_origin_mm=text_origin_mm)
    spine_col = _median_rgb(spine_im) if spine_im is not None else None
    # LTR: корешок слева у лица и справа у оборота. RTL — наоборот.
    front_im = back_im = None
    if front is not None:
        front_im, _ = _place_panel(front, fw, bh, spine_on_left=not rtl, band_style=band_style,
                                   band_color_mode=band_color, spine_color=spine_col, divider=bool(band_divider))
    if back is not None:
        back_im, _ = _place_panel(back, bw, bh, spine_on_left=bool(rtl), band_style=band_style,
                                  band_color_mode=band_color, spine_color=spine_col, divider=bool(band_divider))
    return front_im, back_im, spine_im, meta


def assembly_diagram(geom: dict) -> Image.Image:
    """Схема: как склеить два листа и обклеить ими переплётный картон. Для человека, не для принтера."""
    W, H = 1500, 1120
    im = Image.new("RGB", (W, H), (250, 248, 242))
    d = ImageDraw.Draw(im)
    title_f = _font(34)
    head_f = _font(22)
    body_f = _font(18)
    small_f = _font(15)
    ink, mute = (28, 28, 28), (80, 80, 80)
    d.text((36, 24), "Обложка на двух листах под переплётный картон", font=title_f, fill=ink)
    d.text((36, 68), "Сначала склейка листов, потом оклейка картона. Метки на отпечатках — те же, что в легенде листа.",
           font=body_f, fill=mute)

    # --- мини-развёртка двумя кусками ---
    cut_w = geom["cut"]["w"] or 1
    scale = 620 / cut_w
    top = 130
    bh = 150

    def zx(mm):
        return int(round(mm * scale))

    def piece(spec, origin_x, caption):
        x0, x1 = spec["x0"], spec["x1"]
        pw = zx(x1 - x0)
        box = (origin_x, top, origin_x + pw, top + bh)
        d.rectangle(box, fill=(255, 255, 255), outline=(20, 20, 20), width=2)
        by = {s["name"]: s for s in geom["segments"]}
        colors = {
            "turn_back": (236, 228, 210), "turn_front": (236, 228, 210),
            "board_back": (70, 100, 170), "board_front": (176, 64, 64),
            "hinge_back": (214, 214, 214), "hinge_front": (214, 214, 214),
            "spine": (35, 35, 35),
        }
        for name, seg in by.items():
            a, b = max(seg["x0"], x0), min(seg["x1"], x1)
            if b <= a:
                continue
            d.rectangle((origin_x + zx(a - x0), top, origin_x + zx(b - x0), top + bh), fill=colors[name])
        ov = geom["overlap"]
        a, b = max(ov["x0"], x0), min(ov["x1"], x1)
        if b > a and spec["n"] == 1:
            fx0, fx1 = origin_x + zx(a - x0), origin_x + zx(b - x0)
            d.rectangle((fx0, top, fx1, top + bh), outline=(180, 90, 20), width=3)
            d.text((fx0, top - 18), "клапан", font=small_f, fill=(150, 70, 10))
        d.text((origin_x, top + bh + 8), caption, font=head_f, fill=ink)
        return origin_x + pw

    s1, s2 = geom["sheets"]
    # лист с оборотом рисуем слева, если он реально левый
    left, right = (s2, s1) if s2["x0"] <= s1["x0"] else (s1, s2)
    cap = lambda s: f"Лист {s['n']} · {ROLE_RU[s['role']]}"
    end = piece(left, 36, cap(left))
    piece(right, end + 28, cap(right))
    d.text((36, top + bh + 42),
           "Оранжевая обводка — клапан. Совместите кресты: клапан листа 1 под край листа 2, картинка должна сойтись.",
           font=body_f, fill=mute)

    # --- картон ---
    d.text((36, 400), "2. Картон вырезать отдельно и наклеить на уже склеенную обложку", font=head_f, fill=ink)
    yk = 450
    hk = 120
    gap = max(8, zx(geom["hinge_mm"]))
    spine_w = max(6, zx(geom["spine_mm"]))
    back_w = zx(geom["board"]["back_w"])
    front_w = zx(geom["board"]["front_w"])
    x = 36
    d.rectangle((x, yk, x + back_w, yk + hk), fill=(214, 196, 160), outline=(90, 70, 40), width=2)
    d.text((x + 8, yk + hk / 2 - 10), "крышка оборота", font=small_f, fill=(60, 40, 20))
    x += back_w
    d.rectangle((x, yk, x + gap, yk + hk), outline=(160, 80, 40))
    d.text((x + 2, yk - 18), "шарнир", font=small_f, fill=(140, 70, 30))
    x += gap
    d.rectangle((x, yk, x + spine_w, yk + hk), fill=(120, 100, 70), outline=(60, 40, 20), width=2)
    x += spine_w
    d.rectangle((x, yk, x + gap, yk + hk), outline=(160, 80, 40))
    x += gap
    d.rectangle((x, yk, x + front_w, yk + hk), fill=(214, 196, 160), outline=(90, 70, 40), width=2)
    d.text((x + 8, yk + hk / 2 - 10), "крышка лица", font=small_f, fill=(60, 40, 20))
    bf, bb, bh_mm = geom["board"]["front_w"], geom["board"]["back_w"], geom["board"]["h"]
    d.text((36, yk + hk + 12),
           (f"Крышки {bf:.0f}×{bh_mm:.0f} и {bb:.0f}×{bh_mm:.0f} мм "
            f"(блок + кант {geom['kant_mm']:.0f} мм). Корешок {geom['spine_mm']:.1f}×{bh_mm:.0f} мм. "
            f"Зазор шарнира {geom['hinge_mm']:.0f} мм. Картон {geom['board_thick_mm']:.0f} мм."),
           font=body_f, fill=ink)

    # --- шаги ---
    steps = [
        "1. Напечатать оба листа. Вырезать каждый по сплошной линии (рез). Углы срезать по диагонали — так загибы не толстеют в углах.",
        "2. Склеить листы. Клапан (нахлёст картинки или светлая полоса) клеится под соседний лист. Кресты меток совмещения должны лечь друг на друга.",
        "3. Вырезать два картона крышек и полоску корешка. Разложить их на изнанке обложки: крышка в свою зону, между крышкой и корешком — пустой шарнир.",
        "4. Приклеить картон. Загнуть поля по короткому пунктиру на изнанку. Сгиб корешка (длинный пунктир) остаётся сгибом книги: к крышке его не приклеивают.",
    ]
    y = 660

    def wrap(text, font, width):
        lines, cur = [], ""
        for word in text.split():
            trial = (cur + " " + word).strip()
            if d.textlength(trial, font=font) <= width:
                cur = trial
            else:
                if cur:
                    lines.append(cur)
                cur = word
        if cur:
            lines.append(cur)
        return lines

    for line in steps:
        for part in wrap(line, body_f, W - 72):
            d.text((36, y), part, font=body_f, fill=ink)
            y += 26
        y += 6
    for part in wrap("Сплошная — рез. Длинный пунктир — сгиб корешка. Короткий пунктир — загиб за картон. Точки — край крышки у шарнира. Крест — совместить листы.",
                     small_f, W - 72):
        d.text((36, y), part, font=small_f, fill=mute)
        y += 22
    return im
