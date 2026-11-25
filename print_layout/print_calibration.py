"""Калибровка листа перед печатью: сдвиг по X и масштаб по Y с якорем.

Числа профиля заданы в пикселях при 600 dpi. Если у листа другой dpi, сдвиг и якорь
масштабируются, доля масштаба по Y остаётся той же. Профиль «none» картинку не меняет.
Порядок оборотов, спулер и драйвер здесь не трогаются.
"""
from __future__ import annotations

import math

REF_DPI = 600
NONE = "none"
DEFAULT_NAME = "ML-2015 80g"

# Лицо: +21 px вправо, Y: s=277/281 от якоря y=236. Оборот: +3 px, тот же Y. Масштаба по X нет.
_ML2015_SIDE_Y = {"y_scale_num": 277, "y_scale_den": 281, "y_anchor_px": 236}
BUILTIN: dict[str, dict] = {
    NONE: {"label": "Без поправки"},
    DEFAULT_NAME: {
        "label": "ML-2015, бумага 80 г",
        "dpi": REF_DPI,
        "front": {"x_px": 21, **_ML2015_SIDE_Y},
        "back": {"x_px": 3, **_ML2015_SIDE_Y},
    },
}


def _num(v, name: str) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"калибровка: {name} должно быть числом")
    if not math.isfinite(f):
        raise ValueError(f"калибровка: {name} должно быть конечным числом")
    return f


def _side(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("сторона калибровки — объект с x_px и масштабом по Y")
    x = _num(raw.get("x_px", 0), "сдвиг по X")
    if "y_scale_num" in raw or "y_scale_den" in raw:
        num = _num(raw.get("y_scale_num"), "числитель масштаба по Y")
        den = _num(raw.get("y_scale_den"), "знаменатель масштаба по Y")
    elif isinstance(raw.get("y_scale"), (list, tuple)) and len(raw["y_scale"]) == 2:
        num = _num(raw["y_scale"][0], "числитель масштаба по Y")
        den = _num(raw["y_scale"][1], "знаменатель масштаба по Y")
    else:
        raise ValueError("масштаб по Y: y_scale_num и y_scale_den")
    if den == 0:
        raise ValueError("знаменатель масштаба по Y не может быть 0")
    y0 = _num(raw.get("y_anchor_px", 0), "якорь по Y")
    scale = num / den
    if abs(x) > 4000 or abs(y0) > 20000 or not 0.5 <= abs(scale) <= 2:
        raise ValueError("числа калибровки вне допустимого диапазона")
    return {"x_px": x, "y_scale_num": num, "y_scale_den": den, "y_anchor_px": y0}


def _profile(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("профиль калибровки — объект")
    dpi = _num(raw.get("dpi", REF_DPI), "dpi профиля")
    if not 72 <= dpi <= 2400:
        raise ValueError("dpi профиля калибровки: 72…2400")
    label = str(raw.get("label") or "").strip()[:80]
    return {"label": label, "dpi": dpi, "front": _side(raw.get("front") or {}), "back": _side(raw.get("back") or {})}


def normalize_profiles(raw) -> dict:
    """Пользовательские профили поверх встроенных. «none» числами не заменяется."""
    if raw in (None, "", {}):
        return {}
    if not isinstance(raw, dict):
        raise ValueError("профили калибровки — объект имя → параметры")
    if len(raw) > 8:
        raise ValueError("не больше 8 своих профилей калибровки")
    out = {}
    for name, prof in raw.items():
        name = str(name or "").strip()
        if not name or name == NONE:
            raise ValueError("профиль «none» нельзя задать числами")
        if len(name) > 80:
            raise ValueError("имя профиля длиннее 80 символов")
        out[name] = _profile(prof)
    return out


def profiles(extra: dict | None = None) -> dict:
    merged = {k: dict(v) for k, v in BUILTIN.items()}
    if extra:
        for name, prof in extra.items():
            if name and name != NONE and isinstance(prof, dict):
                merged[str(name)] = prof
    return merged


def catalog(extra: dict | None = None) -> list[dict]:
    """Список для панели и /api/print/settings."""
    out = []
    for name, prof in profiles(extra).items():
        item = {"name": name, "label": prof.get("label") or name}
        if name != NONE:
            item.update(dpi=prof.get("dpi"), front=prof.get("front"), back=prof.get("back"))
        out.append(item)
    return out


def known_names(extra: dict | None = None) -> set[str]:
    return set(profiles(extra))


def normalize_name(name, extra: dict | None = None) -> str:
    if name in (None, ""):
        return NONE
    name = str(name).strip()
    if name not in known_names(extra):
        opts = ", ".join(sorted(known_names(extra)))
        raise ValueError(f"нет профиля калибровки «{name}». Доступны: {opts}")
    return name


def selected_name(st: dict | None = None) -> str:
    """Имя из print.calibration. Пустое — без поправки. Ключа нет — профиль по умолчанию."""
    if st is None:
        from .duplex import settings
        st = settings()
    if "calibration" not in st or st.get("calibration") in (None, ""):
        return DEFAULT_NAME if "calibration" not in st else NONE
    return str(st.get("calibration")).strip()


def resolve(name: str | None = None, extra: dict | None = None) -> tuple[str, dict | None]:
    """Имя и параметры. Для «none» параметры None — поправку не применять."""
    if name is None:
        from .duplex import settings
        st = settings()
        extra = st.get("calibration_profiles") if isinstance(st.get("calibration_profiles"), dict) else extra
        name = selected_name(st)
    name = normalize_name(name, extra)
    if name == NONE:
        return NONE, None
    prof = profiles(extra).get(name)
    if not prof or "front" not in prof:
        raise ValueError(f"нет профиля калибровки «{name}»")
    return name, prof


def image_dpi(im) -> float:
    """dpi листа: из PNG, иначе по длинной стороне A4 (297 мм)."""
    info = getattr(im, "info", None) or {}
    dpi = info.get("dpi")
    if isinstance(dpi, (tuple, list)) and dpi and dpi[0]:
        d = float(dpi[0])
        if d > 1:
            return d
    if isinstance(dpi, (int, float)) and float(dpi) > 1:
        return float(dpi)
    long_px = max(im.size) if im.size else 0
    if long_px <= 0:
        return float(REF_DPI)
    return long_px * 25.4 / 297.0


def _scaled(side: dict, profile_dpi: float, sheet_dpi: float) -> tuple[float, float, float]:
    """(сдвиг X, якорь Y, масштаб Y) в пикселях этого листа."""
    k = float(sheet_dpi) / float(profile_dpi or REF_DPI)
    x = float(side["x_px"]) * k
    y0 = float(side["y_anchor_px"]) * k
    s = float(side["y_scale_num"]) / float(side["y_scale_den"])
    return x, y0, s


def affine(side: str, *, profile: str | None = None, dpi: float = REF_DPI, extra: dict | None = None) -> tuple | None:
    """Коэффициенты PIL AFFINE или None, если поправки нет.

    output (x, y) берётся из (x - shift, y/s + y0 - y0/s):
    y_out = y0 + (y_in - y0) * s, x_out = x_in + shift. Масштаба по X нет.
    """
    _name, prof = resolve(profile, extra)
    if not prof:
        return None
    if side not in ("front", "back"):
        raise ValueError("сторона калибровки: front или back")
    x, y0, s = _scaled(prof[side], float(prof.get("dpi") or REF_DPI), float(dpi))
    if abs(x) < 1e-9 and abs(s - 1.0) < 1e-12:
        return None
    return (1.0, 0.0, -x, 0.0, 1.0 / s, y0 - y0 / s)


def describe(back: bool = False) -> dict:
    """Краткая пометка в план печати. Картинку не открывает."""
    name, prof = resolve(None, None)
    side = "back" if back else "front"
    rec = {"profile": name, "side": side, "applied": bool(prof)}
    if prof and side in prof:
        rec["dpi"] = prof.get("dpi")
        rec["x_px"] = prof[side].get("x_px")
        rec["y_anchor_px"] = prof[side].get("y_anchor_px")
        rec["y_scale"] = [prof[side].get("y_scale_num"), prof[side].get("y_scale_den")]
    return rec


def apply_sheet(im, side: str, *, profile: str | None = None, dpi: float | None = None, extra: dict | None = None):
    """Поправка листа в его собственных пикселях. Файл на диске не меняется.

    side: front (сторона 1) или back (сторона 2). Белая заливка 255, ближайший сосед.
    """
    from PIL import Image

    sheet_dpi = float(dpi if dpi is not None else image_dpi(im))
    coeffs = affine(side, profile=profile, dpi=sheet_dpi, extra=extra)
    if coeffs is None:
        return im
    src = im
    if src.mode == "1":
        src = src.convert("L")
    if src.mode == "L":
        fill = 255
    elif src.mode == "RGB":
        fill = (255, 255, 255)
    elif src.mode == "RGBA":
        fill = (255, 255, 255, 255)
    else:
        src = src.convert("RGB")
        fill = (255, 255, 255)
    return src.transform(src.size, Image.AFFINE, coeffs, Image.NEAREST, fillcolor=fill)
