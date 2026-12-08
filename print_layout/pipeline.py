"""Конвейер страниц: пресеты, кеш по хешу шага, разворот после descreen до 4×, пересчёт страницы."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable

import numpy as np
from PIL import Image, ImageFilter

Image.MAX_IMAGE_PIXELS = None

from . import jsonstore, normalize
from .descreen import descreen_pil_scaled, flatten_rgb, scale_s
from .dither import apply_dither
from .pipe_layout import (
    fit_to_cell,
    geometry,
    is_spread,
    page_sheet_dpi,
    render_deco,
    split_spread,
)
from .pdf import encode_gray1, encode_gray8, jpeg_image_obj, write_images_pdf as write_pdf

HERE = Path(__file__).resolve().parent
CFG_PATH = HERE / 'config.json'

TONES = {
    "soft": {"black": 3, "white": 246, "gamma": 1.12},
    "mid": {"black": 8, "white": 245, "gamma": 1.06},
    "strong": {"black": 14, "white": 244, "gamma": 1.0},
}
SHARPS = {
    "off": None,
    "soft": {"radius": 1.0, "percent": 30, "threshold": 3},
    "mid": {"radius": 1.0, "percent": 45, "threshold": 3},
    "strong": {"radius": 1.0, "percent": 60, "threshold": 3},
}

UPSCALE_DEFAULTS = {
    "exe": r"D:\Tools\upscale\resrgan\realesrgan-ncnn-vulkan.exe",
    "models": r"D:\Tools\upscale\resrgan\models",
    "model": "realesr-animevideov3-x4",
    "scale": 4,
    "tile": 0,
    "min_dpi": 400,
    "chunk": 8,
}

# Множитель домашнего «Обработать». 4 — как в пресете Samsung, кеш прежний.
# 2 — модель с суффиксом -x2. 1 — апскейл не запускается. В ключ кеша входит.
UPSCALE_SCALE_CHOICES = (1, 2, 4)
DEFAULT_UPSCALE_SCALE = 4
_MODEL_SCALE_SUFFIX = re.compile(r"-x[234]$", re.I)

DESCREEN_DEFAULTS = {
    "scale_ref_h": 1280,
    "edge_at_native": True,
    "pre_blur_sigma": 1.8,
    "edge_thresh": 50,
    "edge_dilate": 1,
    "ink_keep": 30,
    "tone_blur_sigma": 2.0,
    "tone_box": 5,
    "mask_blur_sigma": 1.5,
    "texture_ksize": 5,
    "std_thresh": 6.0,
    "mild_strength": 0.85,
    "tex_strength_floor": 0.55,
    "mean_lo": 18,
    "mean_hi": 245,
}

CURVE_B_DEFAULTS = {"T": 50, "k": 0.60, "p": 2.0}
FINISH_DEFAULTS = {"tone": "soft", "sharp": "soft"}
LAYOUT_DEFAULTS = {"dpi": 600, "resample": "lanczos", "stretch_max": 1.0}
# Нормализация размера страниц (normalize.py): один обрезной формат на все листы, поля симметричны, центр = центр листа.
NORMALIZE_DEFAULTS = {"inner_pad_mm": 0.3, "max_squeeze": 1.02, "spine_white_max_mm": 3.0}
DITHER_DEFAULTS = {"mode": "jarvis", "threshold": 127}
PDF_DEFAULTS = {"color": "gray", "bpc": 1, "filter": "flate", "dpi": 600, "quality": 92}

# Порядок page-шагов (до раскладки). finish — старая доводка, по умолчанию выкл.
PAGE_STEPS = ("descreen", "upscale", "curve_b", "finish")
STAGE_BLOB = {"descreen": "descreen", "upscale": "upscale", "curve_b": "curve_b", "finish": "final"}
STAGE_SHORT = {
    "descreen": "Сглаживание",
    "upscale": "Апскейл",
    "curve_b": "Кривая",
    "finish": "Доводка",
}


def _step(id: str, on: bool, params: dict) -> dict:
    return {"id": id, "on": on, "params": params}


def samsung_steps() -> list[dict]:
    return [
        _step("descreen", True, dict(DESCREEN_DEFAULTS)),
        _step("upscale", True, dict(UPSCALE_DEFAULTS)),
        _step("curve_b", True, dict(CURVE_B_DEFAULTS)),
        _step("finish", False, dict(FINISH_DEFAULTS)),
        _step("normalize", True, dict(NORMALIZE_DEFAULTS)),
        _step("layout", True, dict(LAYOUT_DEFAULTS)),
        _step("dither", True, dict(DITHER_DEFAULTS)),
        _step("pdf", True, dict(PDF_DEFAULTS)),
    ]


def builtin_presets() -> dict:
    samsung = {
        "label": "Samsung лазер",
        "note": "калибровка ML-2015: descreen → 4× animevideov3 → кривая B → A4 600 dpi → Jarvis 1-бит",
        "steps": samsung_steps(),
        "print": {"quality": "high", "mono": True, "send": "pdf"},
        "split_spreads": True,
    }
    gray = deepcopy(samsung)
    gray["label"] = "серый 600"
    gray["note"] = "те же page-шаги, без Jarvis: серый 8 бит @600 Flate (сравнение с драйвером)"
    for st in gray["steps"]:
        if st["id"] == "dither":
            st["params"] = {"mode": "gray", "threshold": 127}
        if st["id"] == "pdf":
            st["params"] = {"color": "gray", "bpc": 8, "filter": "flate", "dpi": 600, "quality": 92}
    off_steps = [
        _step("descreen", False, dict(DESCREEN_DEFAULTS)),
        _step("upscale", False, dict(UPSCALE_DEFAULTS)),
        _step("curve_b", False, dict(CURVE_B_DEFAULTS)),
        _step("finish", False, dict(FINISH_DEFAULTS)),
        _step("normalize", True, dict(NORMALIZE_DEFAULTS)),
        _step("layout", True, {"dpi": 300, "resample": "lanczos", "stretch_max": 1.0}),
        _step("dither", False, {"mode": "gray", "threshold": 127}),
        _step("pdf", True, {"color": "rgb", "bpc": 8, "filter": "jpeg", "quality": 92, "dpi": 300}),
    ]
    off = {
        "label": "без обработки",
        "note": "контрольный пресет: как сейчас без descreen/апскейла, PDF JPEG 300 dpi",
        "steps": off_steps,
        "print": {"quality": "high", "mono": True, "send": "png"},
        "split_spreads": False,
    }
    return {"samsung-laser": samsung, "gray-600": gray, "off": off}


def load_wip_config(path: Path | None = None) -> dict:
    path = path or (HERE / "config.json")
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception:
            data = {}
        if "pipeline" in data:
            return data
    return {"pipeline": {"active_preset": None, "presets": builtin_presets(), "page_overrides": {}}}


# Встроенные id никогда не перекрываются пользовательскими ключами в config.
BUILTIN_IDS = frozenset(("samsung-laser", "gray-600", "off"))


def merge_presets(cfg: dict) -> dict:
    built = builtin_presets()
    pipe = (cfg or {}).get("pipeline") or {}
    user = pipe.get("presets") or {}
    out = dict(built)
    if isinstance(user, dict):
        for k, v in user.items():
            if k in BUILTIN_IDS:
                continue  # встроенный нельзя подменить записью в config
            if isinstance(v, dict):
                out[k] = v
    return out


def get_preset(cfg: dict, name: str) -> dict:
    presets = merge_presets(cfg)
    if name not in presets:
        raise KeyError(f"нет пресета {name!r}, есть: {', '.join(presets)}")
    return deepcopy(presets[name])


def step_by_id(preset: dict, sid: str) -> dict | None:
    for st in preset.get("steps") or []:
        if st.get("id") == sid:
            return st
    return None


def step_on(preset: dict, sid: str) -> bool:
    st = step_by_id(preset, sid)
    return bool(st and st.get("on"))


def step_params(preset: dict, sid: str) -> dict:
    st = step_by_id(preset, sid) or {}
    return dict(st.get("params") or {})


def norm_settings(preset: dict) -> dict:
    """Настройки шага «нормализация» пресета. В пресете без этого шага (сохранён раньше) он включён с умолчаниями."""
    st = step_by_id(preset, "normalize")
    if st is None:
        return normalize.settings(None)
    return normalize.settings({**(st.get("params") or {}), "on": bool(st.get("on"))})


def sheet_box(g, norm: dict, ratio: float | None = None):
    """Общий обрезной формат страницы для геометрии листа g: поле = наибольшее из четырёх требуемых, центр = центр листа."""
    return normalize.trim_box(g.sheet_w, g.sheet_h, g.gg, max(g.ml, g.mr, g.mt, g.mb), ratio=ratio,
                              spine_white_max=g.mm(norm["spine_white_max_mm"]), dpi=g.dpi)


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)


def sha1_bytes(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def sha1_file(path: Path) -> str:
    h = hashlib.sha1()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def step_hash(step_id: str, params: dict, input_hash: str) -> str:
    return sha1_bytes(f"{step_id}|{canonical(params)}|{input_hash}".encode("utf-8"))


def auto_tile(w: int, h: int, tile: int = 0) -> int:
    try:
        t = int(tile or 0)
    except (TypeError, ValueError):
        t = 0
    if t > 0:
        return t
    px = max(0, int(w) * int(h))
    side = max(int(w), int(h))
    if px >= 8_000_000 or side >= 3000:
        return 200
    if px >= 1_500_000 or side >= 1600:
        return 400
    return 0


def to_L(im: Image.Image) -> Image.Image:
    return flatten_rgb(im).convert("L")


def apply_curve_b(im: Image.Image, T: float = 50.0, k: float = 0.60, p: float = 2.0) -> Image.Image:
    """Кривая B по каналу L (апскейлер может чуть ломать R=G=B)."""
    arr = np.asarray(to_L(im), dtype=np.float32)
    residual = np.maximum(0.0, 1.0 - arr / max(float(T), 1e-6))
    out = np.clip(arr * (1.0 - float(k) * residual ** float(p)) + 0.5, 0, 255).astype(np.uint8)
    return Image.fromarray(out, "L")


def tone_lut(tone: str) -> list[int]:
    t = TONES[tone if tone in TONES else "soft"]
    lo, hi, g = float(t["black"]), float(t["white"]), float(t["gamma"])
    lut = []
    for v in range(256):
        x = min(1.0, max(0.0, (v - lo) / (hi - lo)))
        lut.append(int(round(255.0 * (x ** (1.0 / g)))))
    return lut


def finish_levels_on(levels) -> bool:
    """Нет поля или both — уровни и резкость. sharp — только резкость, те же параметры маски."""
    s = str(levels or "").strip().lower()
    return s not in ("sharp", "sharp_only", "only_sharp")


def apply_finish(im: Image.Image, tone: str = "soft", sharp: str = "soft", levels: str = "both") -> Image.Image:
    g = to_L(im)
    if finish_levels_on(levels):
        g = g.point(tone_lut(tone))
    s = SHARPS.get(sharp, SHARPS["soft"])
    if s:
        g = g.filter(ImageFilter.UnsharpMask(radius=s["radius"], percent=s["percent"], threshold=s["threshold"]))
    return g


def norm_upscale_scale(value, default: int = DEFAULT_UPSCALE_SCALE) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return n if n in UPSCALE_SCALE_CHOICES else default


def upscale_scale_of(cfg: dict | None) -> int:
    """Множитель из pipeline.upscale_scale. Нет ключа — ×4, как раньше у пресета."""
    pipe = ((cfg or {}).get("pipeline") or {})
    if "upscale_scale" not in pipe or pipe.get("upscale_scale") in (None, ""):
        return DEFAULT_UPSCALE_SCALE
    return norm_upscale_scale(pipe.get("upscale_scale"))


def model_for_scale(model: str, scale: int) -> str:
    """realesr-animevideov3-x4 и ×2 → realesr-animevideov3-x2. Без суффикса -xN имя не трогаем."""
    model = str(model or "")
    if scale not in (2, 3, 4) or not model:
        return model
    if _MODEL_SCALE_SUFFIX.search(model):
        return _MODEL_SCALE_SUFFIX.sub(f"-x{int(scale)}", model)
    return model


def apply_local_scale(cfg: dict, scale: int) -> dict:
    """Подменить модель и -s локального шага. Облако не трогаем."""
    if str(cfg.get("backend") or "local").strip().lower() in ("cloud", "modal"):
        return cfg
    out = dict(cfg)
    scale = norm_upscale_scale(scale)
    out["scale_choice"] = scale
    if scale <= 1:
        out["scale"] = 1
        out["skip_engine"] = True
        return out
    out["skip_engine"] = False
    out["scale"] = scale
    out["model"] = model_for_scale(out.get("model") or "", scale)
    return out


def upscale_needed(enabled: bool, sheet_dpi: float, up_cfg: dict) -> bool:
    """Апскейл нужен, только если шаг включён, множитель > 1 и dpi листа ниже порога."""
    if not enabled:
        return False
    if up_cfg.get("skip_engine") or int(up_cfg.get("scale") or 1) <= 1:
        return False
    try:
        min_dpi = int(up_cfg.get("min_dpi") or 400)
    except (TypeError, ValueError):
        min_dpi = 400
    return float(sheet_dpi) < float(min_dpi)


def resolve_upscale_cfg(params: dict, live_config: dict | None = None) -> dict:
    """Собрать настройки шага апскейла. backend пустой — взять из панели (config.upscale).

    Облако не подменяет локальные exe/модели, пока способ не cloud. Модель шага
    мапится на имя сервиса (animevideov3-x4 → realesr-animevideov3). Поле cloud_model
    шага задаёт модель явно, если локального имени в облаке нет.
    """
    c = dict(UPSCALE_DEFAULTS)
    live_u = (live_config or {}).get("upscale") or {}
    if live_config:
        for k in ("exe", "models"):
            if live_u.get(k):
                c[k] = live_u[k]
        if params.get("exe") is None and live_u.get("exe"):
            c["exe"] = live_u["exe"]
        if params.get("models") is None and live_u.get("models"):
            c["models"] = live_u["models"]
    c.update({k: v for k, v in params.items() if v is not None})
    c["model"] = c.get("model") or UPSCALE_DEFAULTS["model"]
    c["scale"] = int(c.get("scale") or 4)
    raw_backend = params.get("backend")
    if raw_backend in (None, ""):
        raw_backend = live_u.get("backend") or "local"
    c["backend"] = "cloud" if str(raw_backend).strip().lower() in ("cloud", "modal") else "local"
    if c["backend"] == "cloud":
        from .cloud_upscale import canonical_model
        explicit = params.get("cloud_model")
        if explicit in (None, ""):
            explicit = c.get("model")
        model, scale = canonical_model(explicit)
        c["cloud_model"] = model
        c["model"] = model
        c["scale"] = scale
    elif live_config is not None:
        # Домашний множитель. Облачный шаг и вызов без live_config (явный cfg движка) не меняются.
        c = apply_local_scale(c, upscale_scale_of(live_config))
    return c


def read_live_config_readonly(repo: Path | None = None) -> dict | None:
    """Только чтение боевого config.json, без записи."""
    candidates = []
    if repo:
        candidates.append(Path(repo) / "print_layout" / "config.json")
    candidates.append(HERE.parent.parent / "print_layout" / "config.json")  # unlikely
    for p in candidates:
        if p.is_file():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except OSError:
                return None
    return None


def _webp_supported() -> bool:
    try:
        from PIL import features
        return bool(features.check("webp"))
    except Exception:
        return False


def _save_gray_blob(im: Image.Image, path: Path, suffix: str, compress: int = 6) -> None:
    """Пишет серый 8 бит. По умолчанию PNG L (c6): на 5600×7960 ~22 МиБ за ~2 с.

    WebP lossless чуть меньше (~17 МиБ), но 20 с/стр даже на method=1 — для главы из сотен
    страниц это неприемлемо. Чтение .webp всё равно поддерживается, если файл уже есть.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if im.mode != "L":
        im = im.convert("L")
    suf = (suffix or "").lower()
    if suf == ".webp":
        im.save(path, format="WEBP", lossless=True, quality=100, method=1)
    else:
        im.save(path, format="PNG", compress_level=int(compress), optimize=False)


def _unlink_quietly(*paths: Path) -> None:
    for p in paths:
        if not p:
            continue
        try:
            if Path(p).is_file():
                Path(p).unlink()
        except OSError:
            pass


class PipelineCache:
    """Кеш: 4× и итог (page-шаги) по sha1 цепочки. Промежуточный descreen не храним.

    t459: 4×/итог — серый 8 бит (WebP lossless, иначе PNG L). Временные *_in.png/*_up.png
    удаляются сразу после шага. Старые RGB PNG не конвертируем и не удаляем сами.
    """
    # не WebP по умолчанию: см. _save_gray_blob (слишком медленно на 4× A4)
    BLOB_EXT = ".png"
    _WRITE = threading.Lock()  # одинаковый хеш из двух глав не должен делить один .part

    def __init__(self, root: Path, state_path: Path | None = None):
        self.root = Path(root)
        self.blobs = self.root / "blobs"
        self.pages = self.root / "pages"
        self.state_path = Path(state_path or (self.root / "state.json"))
        self.blobs.mkdir(parents=True, exist_ok=True)
        self.pages.mkdir(parents=True, exist_ok=True)

    def load_state(self) -> dict:
        if not self.state_path.is_file():
            self._state_blocked = False
            return {"active_preset": None, "page_overrides": {}}
        data, _warn, blocked = jsonstore.read_resilient(self.state_path)
        self._state_blocked = blocked
        if not isinstance(data, dict):
            return {"active_preset": None, "page_overrides": {}}
        data.setdefault("active_preset", None)
        data.setdefault("page_overrides", {})
        return data

    def save_state(self, st: dict) -> None:
        if getattr(self, "_state_blocked", False):
            return
        jsonstore.write_json(self.state_path, st, backups=True)

    def get_page_preset(self, page_key: str, default: str) -> str:
        st = self.load_state()
        return (st.get("page_overrides") or {}).get(page_key) or default

    def set_page_preset(self, page_key: str, preset: str | None) -> dict:
        st = self.load_state()
        ov = dict(st.get("page_overrides") or {})
        if preset in (None, "", "null"):
            ov.pop(page_key, None)
        elif preset in ("off", "legacy", "none", "as-now"):
            ov[page_key] = "off"  # явно старый путь для этой страницы
        else:
            ov[page_key] = preset
        st["page_overrides"] = ov
        self.save_state(st)
        return st

    def blob_path(self, kind: str, h: str) -> Path:
        d = self.blobs / kind
        d.mkdir(parents=True, exist_ok=True)
        # t459: WebP lossless или PNG; старый RGB .png с тем же хешем тоже находится
        for ext in (".webp", ".png"):
            cand = d / f"{h}{ext}"
            if cand.is_file():
                return cand
        return d / f"{h}{PipelineCache.BLOB_EXT}"

    def has_blob(self, kind: str, h: str) -> bool:
        return self.blob_path(kind, h).is_file()

    def write_blob(self, kind: str, h: str, im: Image.Image, compress: int = 6, overwrite: bool = False) -> Path:
        """Страничный кеш (4× и итог) — серый 8 бит, WebP lossless или PNG L.

        Уже лежащий файл с тем же хешем не перезаписываем (живой кеш не трогаем).
        """
        dest = self.blob_path(kind, h)
        if dest.is_file() and not overwrite:  # t468: overwrite=True — «Переобработать» (пересчёт с нуля)
            return dest
        if im.mode != "L":
            im = to_L(im)
        tmp = dest.with_name(f"{dest.name}.{time.time_ns()}.{threading.get_ident()}.part")
        try:
            _save_gray_blob(im, tmp, dest.suffix, compress=compress)
            with self._WRITE:
                if dest.is_file() and not overwrite:
                    return dest
                os.replace(tmp, dest)
        finally:
            _unlink_quietly(tmp)
        return dest

    def page_manifest_path(self, chapter: str, page_id: str) -> Path:
        d = self.pages / chapter
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{page_id}.json"

    # --- t468: индекс «исходник + page-шаги пресета -> готовые записи» (не зависит от имени главы/тома) ---
    def index_path(self, key: str) -> Path:
        return self.root / "index" / key[:2] / f"{key}.json"

    def read_index(self, key: str) -> list | None:
        p = self.index_path(key)
        if not p.is_file():
            return None
        try:
            recs = json.loads(p.read_text(encoding="utf-8")).get("records") or []
        except Exception:
            return None
        if not recs:
            return None
        for r in recs:  # итог должен лежать в кеше (после «Очистить кеш» индекс недействителен)
            fp = r.get("final_path")
            if not fp or not Path(fp).is_file():
                return None
        return recs

    def write_index(self, key: str, records: list, **meta) -> None:
        with self._WRITE:
            self._write_index_locked(key, records, **meta)

    def _write_index_locked(self, key: str, records: list, **meta) -> None:
        p = self.index_path(key)
        owners: set[str] = set()
        if p.is_file():
            try:
                old = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError, UnicodeError):
                jsonstore.keep_broken(p)
                old = None
            if isinstance(old, dict):
                owners.update(str(x) for x in (old.get("chapters") or []) if x)
                for rec in old.get("records") or []:
                    if isinstance(rec, dict) and rec.get("chapter"):
                        owners.add(str(rec["chapter"]))
        for rec in records:
            if isinstance(rec, dict) and rec.get("chapter"):
                owners.add(str(rec["chapter"]))
        payload = {**meta, "at": time.strftime("%Y-%m-%d %H:%M:%S"), "chapters": sorted(owners), "records": records}
        jsonstore.atomic_write_text(p, json.dumps(payload, ensure_ascii=False, default=str) + "\n")

    def index_owners(self, key: str) -> set[str] | None:
        """Главы, которым принадлежит запись индекса. None — старый файл без списка (считаем общим)."""
        p = self.index_path(key)
        if not p.is_file():
            return set()
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return set()
        if not isinstance(data, dict) or "chapters" not in data:
            return None
        return {str(x) for x in (data.get("chapters") or []) if x}

    def clear_page_blobs_only_manifest(self, chapter: str, page_id: str) -> None:
        p = self.page_manifest_path(chapter, page_id)
        if p.is_file():
            p.unlink()


def run_engine(
    src: Path,
    dst: Path,
    cfg: dict,
    tile: int,
    log: Callable[[str], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    timeout: float = 900,
) -> dict:
    if str(cfg.get("backend") or "local").strip().lower() in ("cloud", "modal"):
        return _run_cloud_engine(src, dst, cfg, log=log, cancelled=cancelled)
    exe, models, model, scale = cfg["exe"], cfg["models"], cfg["model"], int(cfg["scale"])
    if not Path(exe).is_file():
        raise FileNotFoundError(f"не найден движок: {exe}")
    if not (Path(models) / f"{model}.param").is_file():
        raise FileNotFoundError(f"не найдена модель: {models}/{model}.param")
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [str(exe), "-i", str(src), "-o", str(dst), "-n", str(model), "-s", str(scale),
           "-m", str(models), "-f", "png"]
    if tile and int(tile) > 0:
        cmd += ["-t", str(int(tile))]
    if log:
        log("engine: " + " ".join(cmd))
    from .upscale import ENGINE_LOCK
    with ENGINE_LOCK:
        return _run_engine_locked(cmd, dst, cancelled, timeout, int(tile))


def _run_engine_locked(cmd, dst: Path, cancelled, timeout: float, tile: int) -> dict:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    errf = dst.parent / (dst.name + ".engine.log")
    t0 = time.perf_counter()
    with open(errf, "wb") as ef:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=ef, creationflags=flags)
        try:
            while proc.poll() is None:
                if cancelled and cancelled():
                    proc.terminate()
                    raise RuntimeError("отменено")
                if time.perf_counter() - t0 > timeout:
                    proc.terminate()
                    raise RuntimeError("движок завис (>15 мин)")
                time.sleep(0.3)
        finally:
            if proc.poll() is None:
                proc.kill()
    wall = time.perf_counter() - t0
    stderr = ""
    try:
        stderr = errf.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    if proc.returncode != 0:
        tail = " | ".join(stderr.strip().splitlines()[-4:])
        raise RuntimeError(f"движок код {proc.returncode}: {tail}")
    return {"wall_s": wall, "tile": int(tile), "cmd": cmd, "stderr": stderr,
            "returncode": proc.returncode, "backend": "local"}


def _emit_batch_ready(out_dir: Path, names: list[str], ready: set, on_ready) -> None:
    """Отдать уже дописанные PNG. Неполный файл PIL не читает — подождём следующий опрос."""
    for i, name in enumerate(names):
        if i in ready:
            continue
        path = out_dir / name
        if not path.is_file():
            continue
        try:
            with Image.open(path) as im:
                im.load()
                frame = im.copy()
        except Exception:
            continue
        if frame.mode != "L":
            frame = to_L(frame)
        ready.add(i)
        if on_ready:
            on_ready(i, frame)


def _run_batch_locked(cmd, out_dir: Path, names: list[str], on_ready, cancelled, timeout: float, tile: int) -> dict:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    errf = out_dir.parent / "engine.log"
    t0 = time.perf_counter()
    ready: set = set()
    with open(errf, "wb") as ef:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=ef, creationflags=flags)
        try:
            while True:
                if cancelled and cancelled():
                    proc.terminate()
                    raise RuntimeError("отменено")
                _emit_batch_ready(out_dir, names, ready, on_ready)
                if proc.poll() is not None:
                    break
                if time.perf_counter() - t0 > timeout:
                    proc.terminate()
                    raise RuntimeError("движок завис (>15 мин)")
                time.sleep(0.2)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
    _emit_batch_ready(out_dir, names, ready, on_ready)
    wall = time.perf_counter() - t0
    stderr = ""
    try:
        stderr = errf.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    if proc.returncode != 0:
        tail = " | ".join(stderr.strip().splitlines()[-4:])
        raise RuntimeError(f"движок код {proc.returncode}: {tail}")
    missing = [name for i, name in enumerate(names) if i not in ready]
    if missing:
        raise RuntimeError("движок не записал: " + ", ".join(missing[:5]))
    return {"wall_s": wall, "tile": int(tile), "cmd": cmd, "stderr": stderr,
            "returncode": proc.returncode, "backend": "local", "count": len(names)}


def run_engine_batch(inputs: list[Path], cfg: dict, tile: int, on_ready=None, cancelled=None,
                     log: Callable[[str], None] | None = None, timeout: float = 900) -> dict:
    """Один процесс ncnn на пачку PNG. on_ready(i, image_L) — как только страница дописана, не дожидаясь остальных."""
    inputs = [Path(p) for p in inputs]
    if not inputs:
        return {"wall_s": 0.0, "tile": int(tile or 0), "backend": "local", "count": 0}
    if str(cfg.get("backend") or "local").strip().lower() in ("cloud", "modal"):
        raise RuntimeError("пакетный движок только для локального ncnn")
    exe, models, model, scale = cfg["exe"], cfg["models"], cfg["model"], int(cfg["scale"])
    if not Path(exe).is_file():
        raise FileNotFoundError(f"не найден движок: {exe}")
    if not (Path(models) / f"{model}.param").is_file():
        raise FileNotFoundError(f"не найдена модель: {models}/{model}.param")
    work = Path(inputs[0]).parent / f"_ncnn_{time.time_ns()}"
    inn, out_dir = work / "in", work / "out"
    inn.mkdir(parents=True)
    out_dir.mkdir(parents=True)
    names = []
    try:
        for i, src in enumerate(inputs):
            name = f"{i:05d}.png"
            names.append(name)
            dest = inn / name
            try:
                os.link(src, dest)
            except OSError:
                shutil.copyfile(src, dest)
        cmd = [str(exe), "-i", str(inn), "-o", str(out_dir), "-n", str(model), "-s", str(scale),
               "-m", str(models), "-f", "png"]
        if tile and int(tile) > 0:
            cmd += ["-t", str(int(tile))]
        if log:
            log("engine batch: " + " ".join(cmd))
        from .upscale import ENGINE_LOCK
        with ENGINE_LOCK:
            return _run_batch_locked(cmd, out_dir, names, on_ready, cancelled, timeout, int(tile or 0))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _run_cloud_engine(src: Path, dst: Path, cfg: dict, log=None, cancelled=None) -> dict:
    """Одна страница на L4. Тайл из автоподбора ncnn не отправляем — у L4 свой."""
    from .cloud_upscale import canonical_model, upscale_file
    model, scale = canonical_model(cfg.get("cloud_model") or cfg.get("model"))
    try:
        raw = int(cfg.get("tile") or 0)
    except (TypeError, ValueError):
        raw = 0
    tile = raw if raw > 0 else None
    if cancelled and cancelled():
        raise RuntimeError("отменено")
    if log:
        log(f"cloud: {model} ×{scale} {Path(src).name}" + (f" tile={tile}" if tile else ""))
    t0 = time.perf_counter()
    info = upscale_file(src, dst, model, tile=tile, caller=cfg.get("_cloud_fn"))
    info["wall_s"] = time.perf_counter() - t0
    return info


def _save_temp_png(im: Image.Image, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    im.save(path, format="PNG", compress_level=1)
    return path


# ---- t468: отпечаток page-шагов, индекс, память sha1 исходников ----
INDEX_VER = "t468-1"


def page_steps_fp(preset: dict, live_config: dict | None = None, split_spreads: bool | None = None) -> str:
    """Хеш всего, что влияет на итог page-шагов (descreen/4×/B/доводка + dpi раскладки для решения об апскейле)."""
    if split_spreads is None:
        split_spreads = bool(preset.get("split_spreads", True))
    up = resolve_upscale_cfg(step_params(preset, "upscale"), live_config)
    up_fp = {k: up.get(k) for k in ("model", "scale", "min_dpi", "tile")}
    if up.get("backend") == "cloud":  # локальный отпечаток не трогаем, пока способ — эта машина
        up_fp["backend"] = "cloud"
    payload = {
        "v": INDEX_VER,
        "steps": {sid: [bool(step_on(preset, sid)), step_params(preset, sid)] for sid in PAGE_STEPS},
        "split": bool(split_spreads),
        "layout_dpi": int(step_params(preset, "layout").get("dpi") or 600),
        "up": up_fp,
    }
    return sha1_bytes(canonical(payload).encode("utf-8"))[:16]


def index_key(src_hash: str, steps_fp: str) -> str:
    return sha1_bytes(f"{src_hash}|{steps_fp}".encode("utf-8"))


_SRC_MEMO: dict = {}
_SRC_MEMO_ROOT: list = [None]
_SRC_MEMO_DIRTY: list = [0]
_SRC_LOCK = threading.Lock()


def _src_memo_file(cache: "PipelineCache") -> Path:
    return cache.root / "index" / "_src_sha1.json"


def _memo_store_keys(src: Path) -> list[str]:
    src = Path(src)
    keys: list[str] = []
    for key in (str(src), os.path.normcase(os.path.abspath(str(src))), f"{src.parent.name}/{src.name}"):
        if key and key not in keys:
            keys.append(key)
    return keys


def _stored_size(entry: dict) -> int | None:
    if entry.get("size") is not None:
        try:
            return int(entry["size"])
        except (TypeError, ValueError):
            return None
    head = str(entry.get("sig") or "").split("|", 1)[0]
    try:
        return int(head)
    except ValueError:
        return None


def _lookup_stored_sha(src: Path, size: int) -> str | None:
    for key in _memo_store_keys(src):
        entry = _SRC_MEMO.get(key)
        if isinstance(entry, dict) and entry.get("sha1") and _stored_size(entry) == int(size):
            return str(entry["sha1"])
    return None


def _load_src_memo(cache: "PipelineCache") -> None:
    data, _warn, _blocked = jsonstore.read_resilient(_src_memo_file(cache))
    if isinstance(data, dict):
        _SRC_MEMO.update(data)


def _flush_src_memo(cache: "PipelineCache") -> None:
    if not _SRC_MEMO_DIRTY[0]:
        return
    path = _src_memo_file(cache)
    if str(path) in jsonstore.BLOCKED and not _SRC_MEMO:
        return
    jsonstore.write_json(path, _SRC_MEMO, backups=True)
    _SRC_MEMO_DIRTY[0] = 0


def src_sha1(cache: "PipelineCache", src: Path, compute: bool = True) -> str | None:
    """sha1 исходника. Статус не читает картинку: хватает размера, mtime диска F не обнуляет флаг.

    Новый хеш сразу пишется в индекс путей, не дожидаясь конца задания.
    """
    src = Path(src)
    st = src.stat()
    sig = f"{st.st_size}|{st.st_mtime_ns}"
    with _SRC_LOCK:
        if _SRC_MEMO_ROOT[0] != str(cache.root):
            _SRC_MEMO.clear()
            _SRC_MEMO_ROOT[0] = str(cache.root)
            _load_src_memo(cache)
        exact = _SRC_MEMO.get(str(src))
        if isinstance(exact, dict) and exact.get("sig") == sig and exact.get("sha1"):
            return str(exact["sha1"])
        stored = _lookup_stored_sha(src, st.st_size)
        if stored and not compute:
            return stored
    if not compute:
        return None
    digest = sha1_file(src)
    with _SRC_LOCK:
        entry = {
            "sig": sig, "sha1": digest, "size": int(st.st_size),
            "page_key": f"{src.parent.name}/{src.name}",
        }
        for key in _memo_store_keys(src):
            _SRC_MEMO[key] = entry
        _SRC_MEMO_DIRTY[0] += 1
        _flush_src_memo(cache)
    return digest


def src_memo_flush(cache: "PipelineCache") -> None:
    with _SRC_LOCK:
        _flush_src_memo(cache)


def prepare_halves(im: Image.Image, src_hash: str, preset: dict, split_spreads: bool,
                   say: Callable[[str], None] | None = None, src_name: str = ""):
    """Descreen на исходнике, затем разворот (w>h) режется до апскейла. Хеши как у постраничного пути."""
    w, h = im.size
    cur = im
    in_hash = src_hash
    ds_meta = None
    if step_on(preset, "descreen"):
        params = step_params(preset, "descreen")
        t0 = time.perf_counter()
        cur, ds_meta = descreen_pil_scaled(im, params=params)
        in_hash = step_hash("descreen", params, in_hash)
        if say:
            s = ds_meta.get("s") if isinstance(ds_meta, dict) else None
            try:
                s_txt = f"{float(s):.4f}"
            except (TypeError, ValueError):
                s_txt = "?"
            say(f"  descreen {src_name} {w}×{h} s={s_txt} {time.perf_counter()-t0:.2f}s")
    if split_spreads and is_spread(*cur.size):
        left, right = split_spread(cur)
        halves = [
            ("L", left, sha1_bytes(f"{in_hash}|L|{left.size}".encode())),
            ("R", right, sha1_bytes(f"{in_hash}|R|{right.size}".encode())),
        ]
        if say:
            say(f"  split {cur.size[0]}×{cur.size[1]} → {left.size} + {right.size}")
    else:
        halves = [("", cur, in_hash)]
    return halves, ds_meta


def plan_upscale(cur_im: Image.Image, cur_hash: str, preset: dict, live_config: dict | None) -> dict:
    """Решение по половине: модель, масштаб, тайл и хеш блоба. Порог dpi сохраняется."""
    up_cfg = resolve_upscale_cfg(step_params(preset, "upscale"), live_config)
    layout_dpi = int(step_params(preset, "layout").get("dpi") or 600)
    sheet_dpi = page_sheet_dpi(cur_im.size[0], cur_im.size[1], dpi=layout_dpi)
    min_dpi = int(up_cfg.get("min_dpi") or 400)
    need_up = upscale_needed(step_on(preset, "upscale"), sheet_dpi, up_cfg)
    tile = auto_tile(cur_im.size[0], cur_im.size[1], up_cfg.get("tile") or 0)
    up_key_params = {k: up_cfg[k] for k in ("model", "scale", "min_dpi")}
    up_key_params["tile_auto"] = tile
    if up_cfg.get("backend") == "cloud":
        up_key_params["backend"] = "cloud"
    up_hash = step_hash("upscale", up_key_params, cur_hash)
    try:
        chunk = int(up_cfg.get("chunk") or 8)
    except (TypeError, ValueError):
        chunk = 8
    return {
        "up_cfg": up_cfg, "sheet_dpi": sheet_dpi, "min_dpi": min_dpi, "need_up": need_up,
        "tile": tile, "up_hash": up_hash, "chunk": max(1, chunk),
    }


def finish_after_upscale(
    rec: dict,
    cur_im: Image.Image,
    cur_hash: str,
    *,
    need_up: bool,
    up_hash: str,
    preset: dict,
    cache: "PipelineCache",
    from_scratch: bool,
    chapter: str,
    preset_name: str,
    resume_at: str | None = None,
) -> dict:
    """Кривая, доводка, запись итога и манифест. Общий хвост постраничного и пакетного пути.

    resume_at='finish' — картинка уже после кривой, кривую не повторяем.
    resume_at задан — хвост пишется заново (переобработка с этапа).
    """
    sh = rec.setdefault("stage_hash", {})
    if need_up:
        cur_hash = up_hash
    redo_tail = bool(from_scratch or resume_at)
    if step_on(preset, "curve_b") and resume_at != "finish":
        bp = step_params(preset, "curve_b")
        b_hash = step_hash("curve_b", bp, cur_hash)
        blob = cache.blob_path("curve_b", b_hash)
        if (not redo_tail) and blob.is_file():
            cur_im = Image.open(blob)
            cur_im.load()
            rec.setdefault("cache", {})["curve_b"] = "hit"
        else:
            t0 = time.perf_counter()
            cur_im = apply_curve_b(cur_im, T=float(bp.get("T", 50)), k=float(bp.get("k", 0.6)), p=float(bp.get("p", 2)))
            rec.setdefault("timings", {})["curve_b_s"] = time.perf_counter() - t0
            rec.setdefault("cache", {})["curve_b"] = "computed"
            cache.write_blob("curve_b", b_hash, cur_im, overwrite=redo_tail)
        sh["curve_b"] = b_hash
        cur_hash = b_hash
    elif not step_on(preset, "curve_b"):
        sh["curve_b"] = "skip"
    if step_on(preset, "finish"):
        fp = step_params(preset, "finish")
        f_hash = step_hash("finish", fp, cur_hash)
        t0 = time.perf_counter()
        cur_im = apply_finish(cur_im, tone=fp.get("tone") or "soft", sharp=fp.get("sharp") or "soft",
                              levels=fp.get("levels", "both"))
        rec.setdefault("timings", {})["finish_s"] = time.perf_counter() - t0
        cur_hash = f_hash
        sh["finish"] = f_hash
    else:
        sh["finish"] = "skip"
    final_path = cache.blob_path("final", cur_hash)
    if (not redo_tail) and final_path.is_file() and rec["cache"].get("upscale") == "hit" and not step_on(preset, "curve_b") and not step_on(preset, "finish"):
        cur_im = Image.open(final_path)
        cur_im.load()
        rec["cache"]["final"] = "hit"
    elif final_path.is_file() and not redo_tail:
        rec["cache"]["final"] = "hit-exists"
    else:
        if cur_im.mode not in ("L", "RGB"):
            cur_im = to_L(cur_im)
        cache.write_blob("final", cur_hash, cur_im, overwrite=redo_tail)
        rec["cache"]["final"] = "miss"
    rec["final_path"] = str(cache.blob_path("final", cur_hash) if final_path.is_file() or True else final_path)
    rec["final_hash"] = cur_hash
    rec["final_size"] = list(cur_im.size)
    rec["final_mode"] = cur_im.mode
    page_id = rec["page_id"]
    man_path = cache.page_manifest_path(chapter, page_id + "__" + preset_name)
    if man_path.is_file():
        try:
            json.loads(man_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError):
            jsonstore.keep_broken(man_path)
    jsonstore.atomic_write_text(man_path, json.dumps(rec, ensure_ascii=False, indent=2, default=str) + "\n")
    rec["manifest"] = str(man_path)
    return rec


def _enabled_ids(preset: dict, live_config: dict | None = None) -> list[str]:
    return [s["id"] for s in enabled_stages(preset, live_config)]


def _load_stage_image(cache: "PipelineCache", rec: dict, sid: str):
    """Картинка выхода этапа или (None, 'skip'|None)."""
    h = (rec.get("stage_hash") or {}).get(sid)
    if h in (None, "", "skip"):
        return None, h
    path = cache.blob_path(STAGE_BLOB[sid], str(h))
    if not path.is_file():
        return None, h
    im = Image.open(path)
    im.load()
    return im, h


def _image_before(cache: "PipelineCache", rec: dict, stage: str, enabled: list[str]):
    """Выход предыдущего включённого этапа. skip — смотрим ещё раньше."""
    i = enabled.index(stage)
    for sid in reversed(enabled[:i]):
        im, h = _load_stage_image(cache, rec, sid)
        if im is not None:
            return im, str(h)
        if h == "skip":
            continue
        return None, None
    return None, None


def restart_options(files: list[Path], *, chapter: str, preset: str | None = None,
                    live_config: dict | None = None) -> dict:
    """Что можно переобработать: всё с начала или с этапа, если кеш предыдущего полный и с теми же параметрами."""
    cfg = proc_cfg(live_config)
    cache = default_cache()
    files = [Path(p) for p in files]
    stages: list[dict] = []
    seen = set()
    ready_pages = 0
    total_pages = 0
    for src in files:
        name = page_preset_for(src, chapter, preset, cache)
        if not name:
            continue
        total_pages += 1
        pr = get_preset(cfg, name)
        for st in enabled_stages(pr, cfg):
            if st["id"] not in seen:
                seen.add(st["id"])
                stages.append(dict(st))
        h = src_sha1(cache, src, compute=False)
        fp = page_steps_fp(pr, cfg, bool(pr.get("split_spreads", True)))
        ikey = index_key(h, fp) if h else ""
        owners = cache.index_owners(ikey) if h else set()
        if h and cache.read_index(ikey) and (owners is None or chapter in owners):
            ready_pages += 1
    order = {sid: i for i, sid in enumerate(PAGE_STEPS)}
    stages.sort(key=lambda s: order.get(s["id"], 99))
    for i, st in enumerate(stages, 1):
        st["label"] = f"{i}. {st['name']}"
    first = stages[0]["id"] if stages else None
    options = [{"id": "all", "label": "Всё с начала", "available": True, "reason": "",
                "stage": first}]
    if not stages:
        return {"ok": True, "stages": [], "options": options, "ready": 0, "total": 0}
    stale = ready_pages != total_pages
    stale_why = (f"Кеш неполный или параметры этапов изменились ({ready_pages} из {total_pages} стр.). "
                 f"Можно только с «{stages[0]['name']}».")
    for i, st in enumerate(stages):
        if i == 0:
            options.append({"id": st["id"], "label": f"Начиная с «{st['name']}» — этот этап и все следующие",
                            "available": True, "reason": "", "stage": st["id"]})
            continue
        prev = stages[i - 1]
        missing = 0
        if not stale:
            for src in files:
                name = page_preset_for(src, chapter, preset, cache)
                if not name:
                    continue
                pr = get_preset(cfg, name)
                h = src_sha1(cache, src, compute=False)
                fp = page_steps_fp(pr, cfg, bool(pr.get("split_spreads", True)))
                recs = cache.read_index(index_key(h, fp)) or []
                enabled = _enabled_ids(pr, cfg)
                for rec in recs:
                    mark = (rec.get("stage_hash") or {}).get(prev["id"])
                    if mark == "skip":
                        continue
                    if not mark or not cache.has_blob(STAGE_BLOB[prev["id"]], str(mark)):
                        missing += 1
        avail = (not stale) and missing == 0 and ready_pages > 0
        if stale:
            reason = stale_why
        elif missing:
            reason = (f"Кеш этапа «{prev['name']}» неполный ({missing}). "
                      f"Начните с «{prev['name']}» или раньше.")
        else:
            reason = ""
        options.append({
            "id": st["id"],
            "label": f"Начиная с «{st['name']}» — этот этап и все следующие",
            "available": avail,
            "reason": reason,
            "stage": st["id"],
        })
    return {"ok": True, "stages": stages, "options": options, "ready": ready_pages, "total": total_pages}


def process_source(
    src: Path,
    *,
    preset_name: str,
    cfg: dict,
    cache: PipelineCache,
    chapter: str,
    page_key: str,
    live_config: dict | None = None,
    from_scratch: bool = False,
    cache_only: bool = False,
    split_spreads: bool | None = None,
    work_dir: Path | None = None,
    log: Callable[[str], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    engine_hook: Callable | None = None,
    resume_at: str | None = None,
) -> list[dict]:
    """Обработать исходник до итога page-шагов. Разворот (w>h) режется после descreen, до 4×.

    Возвращает список записей (1 или 2 половины). Кеш: 4× + итог по хешу шага.
    from_scratch=True — не брать кеш этой страницы (пересчёт с нуля).
    resume_at — переобработать с этого этапа; предыдущие берутся из кеша.
    """
    def say(msg: str) -> None:
        if log:
            log(msg)

    src = Path(src)
    preset = get_preset(cfg, preset_name)
    if split_spreads is None:
        split_spreads = bool(preset.get("split_spreads", True))
    work_dir = Path(work_dir or (cache.root / "tmp" / chapter))
    work_dir.mkdir(parents=True, exist_ok=True)

    src_hash = src_sha1(cache, src)
    steps_fp = page_steps_fp(preset, live_config, split_spreads)
    ikey = index_key(src_hash, steps_fp)
    enabled = _enabled_ids(preset, live_config)
    if resume_at and resume_at in enabled and enabled.index(resume_at) > 0:
        got = cache.read_index(ikey) or []
        if not got:
            raise RuntimeError(f"нет актуального кеша до этапа «{resume_at}»")
        records = []
        for old in got:
            im, prev_h = _image_before(cache, old, resume_at, enabled)
            if im is None or not prev_h:
                raise RuntimeError(f"кеш предыдущего этапа для {src.name} неполный")
            rec = dict(old)
            rec["cache"] = dict(old.get("cache") or {})
            rec["stage_hash"] = dict(old.get("stage_hash") or {})
            rec["timings"] = {}
            rec.update(src=str(src), page_key=page_key, chapter=chapter, preset=preset_name)
            if resume_at == "upscale":
                # im — выход сглаживания. Апскейл и всё после него считаем заново.
                plan = plan_upscale(im, prev_h, preset, live_config)
                rec["stage_hash"]["descreen"] = prev_h
                rec["sheet_dpi"] = plan["sheet_dpi"]
                rec["min_dpi"] = plan["min_dpi"]
                rec["need_upscale"] = plan["need_up"]
                rec["tile"] = plan["tile"]
                cur_im, cur_hash = im, prev_h
                need_up, up_hash = plan["need_up"], plan["up_hash"]
                if not need_up:
                    rec["cache"]["upscale"] = "skip"
                    rec["stage_hash"]["upscale"] = "skip"
                    rec["upscale_size"] = list(cur_im.size)
                else:
                    in_png = work_dir / f"{rec['page_id']}_in.png"
                    out_png = work_dir / f"{rec['page_id']}_up.png"
                    try:
                        if out_png.exists():
                            out_png.unlink()
                        _save_temp_png(cur_im if cur_im.mode in ("RGB", "L") else flatten_rgb(cur_im), in_png)
                        if engine_hook is not None:
                            info = engine_hook(in_png, out_png, plan["up_cfg"], plan["tile"])
                        else:
                            info = run_engine(in_png, out_png, plan["up_cfg"], plan["tile"], log=log, cancelled=cancelled)
                        cur_im = Image.open(out_png)
                        cur_im.load()
                        if cur_im.mode != "L":
                            cur_im = to_L(cur_im)
                        cache.write_blob("upscale", up_hash, cur_im, overwrite=True)
                        rec["cache"]["upscale"] = "miss"
                        rec["stage_hash"]["upscale"] = up_hash
                        rec["upscale_path"] = str(cache.blob_path("upscale", up_hash))
                        rec["upscale_size"] = list(cur_im.size)
                        rec["engine"] = {k: info[k] for k in info if k != "stderr"}
                    finally:
                        _unlink_quietly(in_png, out_png)
                rec = finish_after_upscale(
                    rec, cur_im, cur_hash, need_up=need_up, up_hash=up_hash, preset=preset,
                    cache=cache, from_scratch=True, chapter=chapter, preset_name=preset_name,
                    resume_at="upscale",
                )
            else:
                rec = finish_after_upscale(
                    rec, im, prev_h, need_up=False, up_hash=prev_h, preset=preset,
                    cache=cache, from_scratch=True, chapter=chapter, preset_name=preset_name,
                    resume_at=resume_at,
                )
            records.append(rec)
        try:
            cache.write_index(ikey, records, src_hash=src_hash, steps_fp=steps_fp, preset=preset_name)
        except Exception as e:  # noqa: BLE001
            say(f"  индекс обработки не записан: {e}")
        return records
    if resume_at and resume_at in enabled and enabled.index(resume_at) == 0:
        from_scratch = True
    if not from_scratch:  # t468: страница уже обработана этим набором шагов — берём готовое, без descreen/4×/B
        got = cache.read_index(ikey)
        if got:
            out = []
            for r in got:
                r = dict(r)
                c0 = dict(r.get("cache") or {})
                r.update(src=str(src), page_key=page_key, chapter=chapter, preset=preset_name,
                         cache={"upscale": "skip" if c0.get("upscale") == "skip" else "hit", "final": "hit", "index": "hit"},
                         timings={})
                out.append(r)
            say(f"  {src.name}: из кеша обработки ({len(out)} стр.)")
            return out
        if cache_only:
            # Сборка не запускает descreen/4×/кривую. Нет кеша — помечаем пропуск.
            # В пару такой файл не кладётся: plan_a4_sheets останавливает сборку.
            say(f"  {src.name}: нет кеша обработки, шаг пропускаю")
            return [{
                "src": str(src),
                "final_path": str(src),
                "page_key": page_key,
                "page_id": src.stem,
                "chapter": chapter,
                "preset": preset_name,
                "side": None,
                "cache": {"index": "miss", "skipped": "cache_only"},
                "timings": {},
            }]
    im = flatten_rgb(Image.open(src))
    im.load()
    w, h = im.size
    records = []

    # --- descreen (не храним, дёшево пересчитать), разворот режется до апскейла ---
    halves, ds_meta = prepare_halves(im, src_hash, preset, split_spreads, say=say, src_name=src.name)
    for _side, him, h_in in halves:
        cache.write_blob("descreen", h_in, him, overwrite=from_scratch)

    for side, him, h_in in halves:
        page_id = src.stem + (f"_{side}" if side else "")
        rec: dict[str, Any] = {
            "src": str(src),
            "src_hash": src_hash,
            "page_key": page_key,
            "page_id": page_id,
            "chapter": chapter,
            "preset": preset_name,
            "side": side or None,
            "src_size": [w, h],
            "in_size": list(him.size),
            "descreen": ds_meta,
            "cache": {},
            "timings": {},
            "stage_hash": {"descreen": h_in},
        }
        cur_im = him
        cur_hash = h_in

        # --- upscale ---
        plan = plan_upscale(cur_im, cur_hash, preset, live_config)
        up_cfg = plan["up_cfg"]
        sheet_dpi = plan["sheet_dpi"]
        min_dpi = plan["min_dpi"]
        need_up = plan["need_up"]
        tile = plan["tile"]
        up_hash = plan["up_hash"]
        rec["sheet_dpi"] = sheet_dpi
        rec["min_dpi"] = min_dpi
        rec["need_upscale"] = need_up
        rec["tile"] = tile

        if not need_up:
            rec["cache"]["upscale"] = "skip"
            rec["stage_hash"]["upscale"] = "skip"
            rec["upscale_size"] = list(cur_im.size)
        else:
            blob = cache.blob_path("upscale", up_hash)
            if (not from_scratch) and blob.is_file():
                cur_im = Image.open(blob)
                cur_im.load()
                rec["cache"]["upscale"] = "hit"
                rec["stage_hash"]["upscale"] = up_hash
                rec["upscale_path"] = str(blob)
                rec["upscale_size"] = list(cur_im.size)
                say(f"  upscale {page_id} CACHE HIT {cur_im.size}")
            else:
                in_png = work_dir / f"{page_id}_in.png"
                out_png = work_dir / f"{page_id}_up.png"
                try:
                    if out_png.exists():
                        out_png.unlink()
                    _save_temp_png(cur_im if cur_im.mode in ("RGB", "L") else flatten_rgb(cur_im), in_png)
                    t0 = time.perf_counter()
                    if engine_hook is not None:
                        info = engine_hook(in_png, out_png, up_cfg, tile)
                    else:
                        info = run_engine(in_png, out_png, up_cfg, tile, log=log, cancelled=cancelled)
                    wall = info.get("wall_s", time.perf_counter() - t0)
                    cur_im = Image.open(out_png)
                    cur_im.load()
                    # дальше по конвейеру достаточно серого; 4× в кеше тоже L
                    if cur_im.mode != "L":
                        cur_im = to_L(cur_im)
                    cache.write_blob("upscale", up_hash, cur_im, overwrite=from_scratch)
                    rec["cache"]["upscale"] = "miss"
                    rec["stage_hash"]["upscale"] = up_hash
                    rec["upscale_path"] = str(cache.blob_path("upscale", up_hash))
                    rec["upscale_size"] = list(cur_im.size)
                    rec["timings"]["upscale_s"] = wall
                    rec["engine"] = {k: info[k] for k in info if k != "stderr"}
                    rec["engine_stderr"] = (info.get("stderr") or "")[-2000:]
                    where = info.get("backend") or "local"
                    say(f"  upscale {page_id} {rec['upscale_size']} {where} tile={info.get('tile', tile)} {wall:.2f}s")
                finally:
                    _unlink_quietly(in_png, out_png)
        rec = finish_after_upscale(
            rec, cur_im, cur_hash, need_up=need_up, up_hash=up_hash, preset=preset,
            cache=cache, from_scratch=from_scratch, chapter=chapter, preset_name=preset_name,
        )
        records.append(rec)

    try:  # t468: индекс для статуса «обработано N/N» и быстрой сборки
        cache.write_index(ikey, records, src_hash=src_hash, steps_fp=steps_fp, preset=preset_name)
    except Exception as e:  # noqa: BLE001
        say(f"  индекс обработки не записан: {e}")
    return records


# Быстрый путь: если итог уже есть — не считать B заново.
# Выше чуть расточительно. Перепишу process внутренний кусок аккуратнее в smoke? 
# Для теста кеша важно, что 4× не запускается. B за 3с ок. Оставим.

def _path_token(text: str) -> str:
    """Кусок имени файла. Подпись склейки «гл.1/001.png» не должна становиться каталогом."""
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", str(text))
    s = re.sub(r"\.(png|jpe?g|webp|gif|avif|bmp)$", "", s, flags=re.I)
    s = s.strip(" .")
    return s or "page"


def _slot_xy(g, slot: str) -> tuple[int, int]:
    if slot == "right":
        return g.x_right, g.y_page
    return g.x_left, g.y_page


def render_sheet_pages(
    finals: list[dict],
    *,
    preset: dict,
    title: str,
    labels: list[str] | None = None,
    slots: list[str] | None = None,
    out_dir: Path,
    stem: str,
    box=None,
    glue_mm: float | None = None,
    margin_mm: float | None = None,
) -> dict:
    """Собрать один лист: ячейки Lanczos, Jarvis только на содержимое, метки порогом, PDF.

    finals: записи process_source (final_path). Пустой слот — правая/левая остаётся белой.
    box: общий формат страницы сборки (normalize.Box). None при включённом шаге «нормализация» —
    наибольший формат для этого листа (все четыре поля равны).
    """
    lp = step_params(preset, "layout")
    dpi = int(lp.get("dpi") or 600)
    stretch = float(lp.get("stretch_max") or 1.0)
    g = geometry(dpi, glue_mm=glue_mm, margin_mm=margin_mm)
    norm = norm_settings(preset)
    if not norm["on"]:
        box = None
    elif box is None:
        box = sheet_box(g, norm)
    norm_reports = []
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    n = len(finals)
    if slots is None:
        slots = ["left", "right"][: max(n, 1)]
        if n == 1:
            slots = ["left"]
    labels = labels or [r.get("page_id") or "" for r in finals]

    cells_gray: list[tuple[int, int, np.ndarray, str]] = []
    for rec, slot, lab in zip(finals, slots, labels):
        im = Image.open(rec["final_path"])
        im.load()
        if im.mode != "L":
            im = to_L(im)
        if box is not None:  # ровно в общий формат: по высоте, наружный край на линии реза, лишнее — с белого поля у корешка
            cell, rep = normalize.normalize_page(
                im, box.page_w, box.page_h, "left" if slot == "right" else "right",
                inner_pad=g.mm(norm["inner_pad_mm"]), max_squeeze=norm["max_squeeze"],
            )
            norm_reports.append({"page": lab, **rep})
            x, y = box.rect(slot)[:2]
        else:
            cell = fit_to_cell(im, g, stretch_max=stretch)
            x, y = _slot_xy(g, slot)
        arr = np.asarray(cell, dtype=np.uint8)
        cells_gray.append((x, y, arr, lab))

    dither_on = step_on(preset, "dither")
    dparams = step_params(preset, "dither")
    mode = (dparams.get("mode") or "jarvis") if dither_on else "gray"
    pastes_bits = []
    for x, y, arr, lab in cells_gray:
        bits = apply_dither(arr, mode=mode, threshold=int(dparams.get("threshold") or 127))
        pastes_bits.append((x, y, bits, lab))

    label_rects = [(x, y, bits.shape[1], bits.shape[0], lab) for (x, y, bits, lab) in pastes_bits]
    # если одна страница — всё равно рисуем метки вокруг её ячейки (как t439: правая пустая, но рамка только у левой)
    from .layout import _edge_trim_marks_on, _fold_lines_on
    deco = render_deco(g, sorted(label_rects, key=lambda r: r[0]), title,
                       edge_trim=_edge_trim_marks_on(None), fold_line=_fold_lines_on(None))
    deco_1 = (np.asarray(deco) > 127).astype(np.uint8) * 255

    pdf_params = step_params(preset, "pdf")
    bpc = int(pdf_params.get("bpc") or (1 if mode == "jarvis" else 8))
    filt = pdf_params.get("filter") or "flate"
    pdf_dpi = int(pdf_params.get("dpi") or dpi)

    preview = Image.fromarray(deco_1, "L")
    for x, y, bits, _lab in pastes_bits:
        preview.paste(Image.fromarray(bits, "L"), (x, y))

    sheet_png = out_dir / f"{stem}_sheet.png"
    preview.save(sheet_png, format="PNG", compress_level=3, dpi=(dpi, dpi))
    for i, (x, y, bits, lab) in enumerate(pastes_bits):
        Image.fromarray(bits, "L").save(out_dir / f"{stem}_cell_{i}_{_path_token(lab)}.png", format="PNG", compress_level=3)

    imgs: list[dict] = []
    if filt == "jpeg":
        imgs.append(jpeg_image_obj(preview.convert("RGB"), 0, 0, dpi=pdf_dpi, quality=int(pdf_params.get("quality") or 92)))
    else:
        if bpc == 1:
            imgs.append({
                "data": encode_gray1(deco_1), "w": g.sheet_w, "h": g.sheet_h,
                "bpc": 1, "cs": "DeviceGray", "x_px": 0, "y_px": 0, "dpi": pdf_dpi,
            })
            for x, y, bits, _lab in pastes_bits:
                imgs.append({
                    "data": encode_gray1(bits), "w": int(bits.shape[1]), "h": int(bits.shape[0]),
                    "bpc": 1, "cs": "DeviceGray", "x_px": x, "y_px": y, "dpi": pdf_dpi,
                })
        else:
            # один 8-бит слой превью (декор порогом + серые ячейки уже в preview)
            imgs.append({
                "data": encode_gray8(np.asarray(preview, dtype=np.uint8)),
                "w": g.sheet_w, "h": g.sheet_h,
                "bpc": 8, "cs": "DeviceGray", "x_px": 0, "y_px": 0, "dpi": pdf_dpi,
            })

    pdf_path = out_dir / f"{stem}.pdf"
    write_pdf(pdf_path, [imgs])
    prev200 = preview.convert("RGB").resize(
        (int(round(297 * 200 / 25.4)), int(round(210 * 200 / 25.4))),
        Image.Resampling.BOX,
    )
    prev_path = out_dir / f"{stem}_preview200.png"
    prev200.save(prev_path, format="PNG", compress_level=6, dpi=(200, 200))
    return {
        "sheet_png": str(sheet_png),
        "pdf": str(pdf_path),
        "pdf_sha256": sha256_file(pdf_path),
        "pdf_bytes": pdf_path.stat().st_size,
        "preview200": str(prev_path),
        "dpi": dpi,
        "dither": mode,
        "bpc": bpc,
        "geom": {"cw": g.cw, "ch": g.ch, "x_left": g.x_left, "x_right": g.x_right, "y_page": g.y_page,
                 "sheet": [g.sheet_w, g.sheet_h]},
        "cells": [
            {"x": x, "y": y, "w": int(bits.shape[1]), "h": int(bits.shape[0]), "label": lab,
             "black": float((bits == 0).mean()) if mode != "gray" else None}
            for (x, y, bits, lab) in pastes_bits
        ],
        **({"norm_box": box.to_dict(), "norm_reports": norm_reports} if box is not None else {}),
    }


def build_box(records: list[dict], preset: dict):
    """Общий формат страницы для набора обработанных страниц (записи process_source) или None, если шаг выключен.

    Типовая пропорция — медиана по книжным страницам набора; формат зависит только от неё и геометрии листа,
    поэтому одинаков на всех листах сборки."""
    norm = norm_settings(preset)
    if not norm["on"]:
        return None
    sizes = [tuple(r["final_size"]) for r in records if len(r.get("final_size") or ()) == 2]
    dpi = int(step_params(preset, "layout").get("dpi") or 600)
    return sheet_box(geometry(dpi), norm, normalize.std_ratio(sizes))


def render_selected(
    records: list[dict],
    *,
    preset: dict,
    out_dir: Path,
    title: str,
    mode: str = "chapter_slot",
    labels: list[str] | None = None,
) -> list[dict]:
    """Печать выбранных страниц: chapter_slot (ячейка как в главе) или own_sheet (каждая на своём листе)."""
    out = []
    box = build_box(records, preset)  # один формат на все выбранные листы
    if mode == "own_sheet":
        for i, rec in enumerate(records):
            lab = (labels[i] if labels else rec.get("page_id") or f"p{i}")
            out.append(render_sheet_pages(
                [rec], preset=preset, title=title, labels=[lab], slots=["left"],
                out_dir=out_dir, stem=f"sel_{rec.get('page_id') or i}", box=box,
            ))
        return out
    # chapter_slot: пары слева-направо, как в главе; неполная пара — правая пустая
    pages = list(zip(records, labels or [r.get("page_id") or "" for r in records]))
    si = 1
    for i in range(0, len(pages), 2):
        chunk = pages[i:i + 2]
        recs = [c[0] for c in chunk]
        labs = [c[1] for c in chunk]
        slots = ["left", "right"][: len(recs)]
        out.append(render_sheet_pages(
            recs, preset=preset, title=f"{title}  ·  лист {si}", labels=labs, slots=slots,
            out_dir=out_dir, stem=f"sel_sheet{si:02d}", box=box,
        ))
        si += 1
    return out



# --------------- привязка к панели (t449) ---------------
LEGACY_PRESETS = {None, "", "off", "legacy", "none", "as-now"}
# "off" в панели = СТАРЫЙ путь (как сейчас), не новый пресет «без обработки» из JSON.


def _read_full_config() -> dict:
    p = CFG_PATH
    try:
        return json.loads(p.read_text(encoding="utf-8-sig"))
    except Exception:
        return {}


def active_preset(cfg: dict | None = None) -> str | None:
    pipe = ((cfg or _read_full_config()).get("pipeline") or {})
    v = pipe.get("active_preset")
    if v in LEGACY_PRESETS:
        return None
    return str(v)


def is_active(cfg: dict | None = None) -> bool:
    """False (по умолчанию) — боевой путь как раньше: up15/up2f, descreen после подмены, JPEG 300."""
    return active_preset(cfg) is not None


def fingerprint() -> str:
    """Для ключа сборки layout_key: пусто, если пайплайн выключен.

    В хеш входит содержимое пресета (шаги и параметры), а не только имя:
    правка кривой B / порядка шагов должна сменить ключ сборки.
    """
    if not is_active():
        return ""
    cfg = _read_full_config()
    name = active_preset(cfg)
    ov = (cfg.get("pipeline") or {}).get("page_overrides") or {}
    presets = merge_presets(cfg)
    used = set()
    if name:
        used.add(name)
    if isinstance(ov, dict):
        used.update(str(v) for v in ov.values() if v)
    payload = {"active": name, "overrides": ov, "presets": {}}
    for k in sorted(used):
        if k in presets and k not in LEGACY_PRESETS:
            payload["presets"][k] = presets[k]
    return sha1_bytes(canonical(payload).encode("utf-8"))[:16]


def cache_root() -> Path:
    # явный путь (смоук в %TEMP%, когда на D мало места)
    env = (os.environ.get("MANGAPARSER_PIPELINE_CACHE") or "").strip()
    if env:
        return Path(env)
    try:
        from . import upscale
        r = upscale.root()
        if r:
            return Path(r) / "pipeline"
    except Exception:
        pass
    return HERE.parent / "downloads_up" / "pipeline"


def default_cache() -> PipelineCache:
    root = cache_root()
    return PipelineCache(root, state_path=root / "state.json")


def page_key_of(chapter: str, filename: str, src: Path | None = None) -> str:
    """Папка главы и имя файла. В склейке 001.png разных глав не совпадают.

    Без src ключ прежний: «глава/файл» — уже посчитанный кеш одной главы от этого не меняется.
    """
    name = Path(filename).name
    folder = Path(src).parent.name if src is not None else str(chapter or "")
    return f"{folder}/{name}" if folder else name


def effective_preset(page_key: str | None, fallback: str | None = None, cache: PipelineCache | None = None) -> str | None:
    """Пресет страницы, иначе пресет главы/глобальный. None = старый путь."""
    cache = cache or default_cache()
    st = cache.load_state()
    ov = dict((_read_full_config().get("pipeline") or {}).get("page_overrides") or {})
    ov.update(st.get("page_overrides") or {})
    if page_key and ov.get(page_key) not in (None, ""):
        got = ov[page_key]
        return None if got in LEGACY_PRESETS else str(got)
    return fallback if fallback is not None else active_preset()


def backend_name(cfg: dict | None = None) -> str:
    """Где считать весь конвейер страницы: local («дома», по умолчанию) или cloud (manga-pipeline-api).

    Это не upscale.backend: тот ключ только про шаг 4× через manga-upscale-api.
    """
    pipe = ((cfg if cfg is not None else _read_full_config()).get("pipeline") or {})
    value = str(pipe.get("backend") or "local").strip().lower()
    return "cloud" if value in ("cloud", "modal", "remote", "облако") else "local"


def save_upscale_scale(value) -> dict:
    """Пишет только pipeline.upscale_scale. Остальные разделы config не трогает."""
    n = norm_upscale_scale(value, default=-1)
    if n not in UPSCALE_SCALE_CHOICES:
        raise ValueError("множитель апскейла: 1 (выкл), 2 или 4")

    def _mut(pipe: dict) -> None:
        pipe["upscale_scale"] = n

    _atomic_write_pipeline(_mut)
    return {"ok": True, "upscale_scale": n}


def save_backend(name: str | None) -> dict:
    """Пишет только pipeline.backend. upscale.* и остальные разделы config не трогает."""
    value = "cloud" if str(name or "").strip().lower() in ("cloud", "modal", "remote", "облако") else "local"

    def _mut(pipe: dict) -> None:
        pipe["backend"] = value

    _atomic_write_pipeline(_mut)
    return {"ok": True, "backend": value}


def save_active_preset(name: str | None) -> dict:
    """Пишет только pipeline.active_preset, остальные разделы config не трогает."""
    p = CFG_PATH
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except Exception:
        raise ValueError("config.json повреждён — не перезаписываю")
    if not isinstance(data, dict):
        raise ValueError("config.json повреждён — не перезаписываю")
    pipe = dict(data.get("pipeline") or {})
    # встроенные пресеты живут в коде, в config храним только пользовательские
    raw = pipe.get("presets") or {}
    if isinstance(raw, dict):
        pipe["presets"] = {k: v for k, v in raw.items() if k not in BUILTIN_IDS}
    else:
        pipe["presets"] = {}
    pipe["active_preset"] = None if name in LEGACY_PRESETS else name
    data["pipeline"] = pipe
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    return {"ok": True, "active_preset": pipe["active_preset"]}


def api_state() -> dict:
    cfg = _read_full_config()
    pipe = cfg.get("pipeline") or {}
    presets = merge_presets(cfg)
    cache = default_cache()
    st = cache.load_state()
    ov = dict(pipe.get("page_overrides") or {})
    ov.update(st.get("page_overrides") or {})
    labels = {k: (v.get("label") or k) for k, v in presets.items()}
    active = active_preset(cfg)
    page_steps = []
    if active and active in presets:
        for st in presets[active].get("steps") or []:
            sid = st.get("id")
            if sid not in PAGE_STEPS:
                continue
            page_steps.append({
                "id": sid,
                "label": (STEP_CATALOG.get(sid) or {}).get("label") or sid,
                "on": bool(st.get("on")),
            })
    state = {
        "ok": True,
        "active_preset": active,
        "legacy": not is_active(cfg),
        "presets": [{"id": k, "label": labels[k], "note": (presets[k] or {}).get("note")} for k in presets],
        "page_steps": page_steps,
        "page_overrides": ov,
        "cache_root": str(cache_root()),
        "backend": backend_name(cfg),
        "upscale_scale": upscale_scale_of(cfg),
        "upscale_scales": [
            {"id": 2, "label": "×2 — быстрее, файл меньше"},
            {"id": 4, "label": "×4 — детальнее, файл больше"},
            {"id": 1, "label": "×1 — без апскейла"},
        ],
        "upscale_model": "",
        "cloud": {"configured": False, "base": ""},
    }
    try:
        probe = get_preset(cfg, active) if active and active in presets else None
        if probe is None:
            probe = builtin_presets()["samsung-laser"]
        up = resolve_upscale_cfg(step_params(probe, "upscale"), cfg)
        state["upscale_model"] = "" if up.get("skip_engine") else str(up.get("model") or "")
        if up.get("backend") != "cloud":
            state["upscale_scale"] = int(up.get("scale") or state["upscale_scale"])
    except Exception:
        pass
    try:
        from .cloud_pipeline import base_url, token_configured
        state["cloud"] = {"configured": bool(token_configured()), "base": base_url()}
    except Exception:
        pass
    try:
        from .library import last_warning
        state["library_warning"] = last_warning()
    except Exception:
        state["library_warning"] = ""
    return state


def proc_cfg(live_config: dict | None = None) -> dict:
    cfg = live_config or _read_full_config()
    if "pipeline" not in cfg:
        cfg = {**cfg, "pipeline": {"presets": builtin_presets()}}
    elif not (cfg["pipeline"] or {}).get("presets"):
        cfg["pipeline"] = {**cfg["pipeline"], "presets": builtin_presets()}
    return cfg


def page_preset_for(src: Path, chapter: str, preset: str | None, cache: "PipelineCache") -> str | None:
    """Пресет страницы. Ключ — папка исходника и имя файла, не имя склейки.

    Общий ключ «склейка/001.png» больше не накрывает первые страницы всех глав.
    Кеш картинок от этого не зависит: он по хешу байтов.
    """
    src = Path(src)
    return effective_preset(page_key_of(chapter, src.name, src), preset, cache)


def pages_status(files: list[Path], *, chapter: str, preset: str | None = None,
                 live_config: dict | None = None) -> dict:
    """t468: сколько страниц уже обработано текущим пресетом (с учётом пресетов страниц). Картинки не читает."""
    cfg = proc_cfg(live_config)
    cache = default_cache()
    fps: dict = {}
    total = done = legacy = 0
    by_preset: dict = {}
    missing: list = []
    errors: list = []
    for src in files:
        src = Path(src)
        name = page_preset_for(src, chapter, preset, cache)
        if not name:
            legacy += 1
            continue
        total += 1
        by_preset[name] = by_preset.get(name, 0) + 1
        try:
            if name not in fps:
                fps[name] = page_steps_fp(get_preset(cfg, name), cfg)
            h = src_sha1(cache, src, compute=False)
            ikey = index_key(h, fps[name]) if h else ""
            ok = bool(h) and cache.read_index(ikey) is not None
            owners = cache.index_owners(ikey) if ok else set()
            if ok and owners is not None and chapter not in owners:
                ok = False
        except Exception as e:  # noqa: BLE001
            ok = False
            errors.append(f"{src.name}: {e}")
        if ok:
            done += 1
        else:
            missing.append(f"{src.parent.name}/{src.name}")
    state = "none" if not total else ("done" if done == total else ("partial" if done else "todo"))
    return {"ok": True, "chapter": chapter, "total": total, "done": done, "legacy_pages": legacy,
            "presets": by_preset, "missing": missing[:40], "errors": errors[:5], "state": state,
            "active_preset": active_preset(cfg)}


CLAIM_TTL = 1200  # секунд: дольше сторожа движка (15 мин), потом чужой захват можно забрать


def _claim_token(chapter: str, filename: str, src: Path | None = None) -> str:
    return page_key_of(chapter, filename, src).replace("\\", "_").replace("/", "__").replace("..", "_")


def claim_path(cache: PipelineCache, chapter: str, filename: str, src: Path | None = None) -> Path:
    return cache.root / "claims" / (_claim_token(chapter, filename, src) + ".claim")


def legacy_claim_path(cache: PipelineCache, chapter: str, filename: str) -> Path:
    """Старый путь захвата: одна папка склейки и голое имя файла."""
    safe = str(filename).replace("\\", "_").replace("/", "_").replace("..", "_")
    return cache.root / "claims" / str(chapter) / (safe + ".claim")


def _claim_owner() -> dict:
    return {"host": socket.gethostname(), "pid": os.getpid(), "at": time.time()}


def _read_claim(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _pid_alive(pid) -> bool:
    """Жив ли процесс. На Windows нулевой сигнал нельзя слать: os.kill(pid, 0) там убивает процесс."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel = ctypes.windll.kernel32
        handle = kernel.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _claim_live(data: dict | None, now: float | None = None) -> bool:
    if not data or not data.get("at"):
        return False
    now = time.time() if now is None else now
    try:
        fresh = now - float(data["at"]) < CLAIM_TTL
    except (TypeError, ValueError):
        return False
    if not fresh:
        return False
    host = data.get("host")
    if host and host == socket.gethostname() and not _pid_alive(data.get("pid")):
        return False
    return True


def _claim_paths(cache: PipelineCache, chapter: str, filename: str, src: Path | None = None) -> tuple[Path, Path]:
    return claim_path(cache, chapter, filename, src), legacy_claim_path(cache, chapter, filename)


def _release_if_stale(path: Path, me: dict) -> bool:
    """True — файл держит чужой живой процесс. False — файла нет либо он снят."""
    if not path.is_file():
        return False
    cur = _read_claim(path)
    same = bool(cur and cur.get("host") == me["host"] and cur.get("pid") == me["pid"])
    if cur is None or same or not _claim_live(cur):
        try:
            path.unlink()
        except OSError:
            return True
        return False
    return True


def try_claim(cache: PipelineCache, chapter: str, filename: str, src: Path | None = None) -> bool:
    """True — эта машина взяла страницу. False — её уже считает другой живой процесс."""
    path, legacy = _claim_paths(cache, chapter, filename, src)
    path.parent.mkdir(parents=True, exist_ok=True)
    me = _claim_owner()
    for _ in range(3):
        if _release_if_stale(legacy, me) or _release_if_stale(path, me):
            return False
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            continue
        try:
            os.write(fd, json.dumps(me, ensure_ascii=False).encode("utf-8"))
        finally:
            os.close(fd)
        return True
    return False


def release_claim(cache: PipelineCache, chapter: str, filename: str, src: Path | None = None) -> None:
    me = _claim_owner()
    for path in _claim_paths(cache, chapter, filename, src):
        cur = _read_claim(path)
        if cur and cur.get("host") == me["host"] and cur.get("pid") == me["pid"]:
            try:
                path.unlink()
            except OSError:
                pass


def _foreign_busy(cache: PipelineCache, chapter: str, filename: str, src: Path | None = None) -> dict | None:
    me = _claim_owner()
    for path in _claim_paths(cache, chapter, filename, src):
        cur = _read_claim(path)
        if not cur or not _claim_live(cur):
            continue
        if cur.get("host") == me["host"] and cur.get("pid") == me["pid"]:
            continue
        return cur
    return None


def wait_foreign_claim(cache: PipelineCache, chapter: str, filename: str, log=None,
                       cancelled: Callable[[], bool] | None = None, src: Path | None = None) -> None:
    """Ждать, пока чужой живой процесс допишет страницу. Мёртвый процесс на этом компьютере не ждём."""
    told = False
    while True:
        if cancelled and cancelled():
            raise RuntimeError("отменено")
        cur = _foreign_busy(cache, chapter, filename, src)
        if not cur:
            return
        if log and not told:
            log(f"  {filename}: считает {cur.get('host')} — жду общий кеш")
            told = True
        time.sleep(2)


def enabled_stages(preset: dict, live_config: dict | None = None) -> list[dict]:
    """Включённые page-шаги для полос прогресса. ×1 убирает апскейл. Облачный шаг остаётся."""
    rows = []
    for sid in PAGE_STEPS:
        if not step_on(preset, sid):
            continue
        if sid == "upscale":
            up = resolve_upscale_cfg(step_params(preset, "upscale"), live_config)
            if up.get("backend") != "cloud" and (up.get("skip_engine") or int(up.get("scale") or 1) <= 1):
                continue
        rows.append({"id": sid, "name": STAGE_SHORT.get(sid, sid)})
    for i, row in enumerate(rows, 1):
        row["label"] = f"{i}. {row['name']}"
    return rows


def _resume_stage(from_stage: str | None, cfg: dict, preset: str | None) -> str | None:
    """Поздний этап для переобработки. Первый этап и «всё» — это пересчёт с нуля, не resume."""
    if not from_stage or from_stage in ("all", "start"):
        return None
    name = preset or active_preset(cfg)
    if not name:
        return None
    try:
        enabled = _enabled_ids(get_preset(cfg, name), cfg)
    except KeyError:
        return None
    if from_stage not in enabled or enabled.index(from_stage) == 0:
        return None
    return from_stage


def _publish_stages(progress, rows) -> None:
    fn = getattr(progress, "stages", None) if progress else None
    if not fn:
        return
    try:
        fn(rows)
    except Exception:
        pass


def run_resume(files, *, resume_at: str, chapter: str, preset: str | None, log, live_config,
               progress, cancelled, skip_legacy: bool, stage: str, cache, cfg: dict,
               control=None, engine_hook=None) -> list:
    """Переобработка с этапа: предыдущие картинки из кеша, этот этап и следующие заново."""
    from .pipe_fast import StageBoard

    files = [Path(p) for p in files]
    found = []
    seen = set()
    for src in files:
        name = page_preset_for(src, chapter, preset, cache)
        if not name:
            continue
        try:
            pr = get_preset(cfg, name)
        except KeyError:
            continue
        for st in enabled_stages(pr, cfg):
            if st["id"] not in seen:
                seen.add(st["id"])
                found.append(dict(st))
    order = {sid: i for i, sid in enumerate(PAGE_STEPS)}
    found.sort(key=lambda s: order.get(s["id"], 99))
    for i, st in enumerate(found, 1):
        st["label"] = f"{i}. {st['name']}"
    board = StageBoard(found, len(files), lambda rows: _publish_stages(progress, rows))
    if resume_at in board.ids:
        board.begin(resume_at)
    out = []
    for i, src in enumerate(files):
        if control is not None:
            control.checkpoint()
        elif cancelled and cancelled():
            raise RuntimeError("отменено")
        src = Path(src)
        pk = page_key_of(chapter, src.name, src)
        name = page_preset_for(src, chapter, preset, cache)
        if not name:
            if skip_legacy:
                board.complete_all(i)
                continue
            raise ValueError("пресет не выбран (режим «как сейчас» пайплайн не гоняет)")
        recs = process_source(
            src, preset_name=name, cfg=cfg, cache=cache, chapter=chapter, page_key=pk,
            live_config=cfg, from_scratch=False, cache_only=False,
            work_dir=cache.root / "tmp" / chapter, log=log, engine_hook=engine_hook,
            cancelled=cancelled, resume_at=resume_at,
        )
        for sid in board.ids:
            board.mark(i, sid)
        out.extend(recs)
        if progress:
            try:
                progress(stage, i + 1, len(files))
            except Exception:
                pass
    return out


def process_files(files: list[Path], *, chapter: str, preset: str | None = None,
                  from_scratch: bool = False, cache_only: bool = False, log=None, live_config: dict | None = None,
                  progress=None, engine_hook=None, cancelled=None, skip_legacy: bool = False,
                  stage: str = "pipeline", control=None, batch_runner=None,
                  from_stage: str | None = None) -> list[dict]:
    """Обработать список исходников. Пресет страницы важнее переданного/глобального.

    progress(stage, done, total) — после каждой исходной страницы (t459: счётчик в стадии pipeline).
    pipeline.backend=cloud отправляет главу в manga-pipeline-api. cache_only и engine_hook
    остаются на домашнем пути: сборка кеш не пересчитывает, тесты движка не ходят в облако.
    """
    cfg = proc_cfg(live_config)
    resume = _resume_stage(from_stage, cfg, preset)
    if resume and not cache_only:
        cache = default_cache()
        return run_resume(
            files, resume_at=resume, chapter=chapter, preset=preset, log=log, live_config=cfg,
            progress=progress, cancelled=cancelled, skip_legacy=skip_legacy, stage=stage,
            cache=cache, cfg=cfg, control=control, engine_hook=engine_hook,
        )
    if engine_hook is None and not cache_only and backend_name(cfg) == "cloud":
        from .cloud_pipeline import run_cloud
        return run_cloud(
            files, chapter=chapter, preset=preset, from_scratch=from_scratch, log=log,
            live_config=cfg, progress=progress, cancelled=cancelled, skip_legacy=skip_legacy,
            stage=stage, from_stage=from_stage,
        )
    cache = default_cache()
    out = []
    n = max(1, len(files))
    if progress:
        try:
            progress(stage, 0, n)
        except Exception:
            pass

    def bump(done_i: int) -> None:
        if not progress:
            return
        try:
            progress(stage, done_i, n)
        except Exception:
            pass

    def one(i: int, src: Path, say) -> list | None:
        if cancelled and cancelled():
            raise RuntimeError("отменено")
        src = Path(src)
        pk = page_key_of(chapter, src.name, src)
        name = page_preset_for(src, chapter, preset, cache)
        if not name:
            if skip_legacy:  # t468: страница со «старым путём» в задании обработки просто пропускается
                return None
            raise ValueError("пресет не выбран (режим «как сейчас» пайплайн не гоняет)")
        owned = try_claim(cache, chapter, src.name, src=src)
        if not owned and from_scratch:
            if say:
                say(f"  {src.name}: уже считает другая машина, с нуля здесь не дублирую")
            return None
        if not owned:
            wait_foreign_claim(cache, chapter, src.name, log=say, cancelled=cancelled, src=src)
            owned = try_claim(cache, chapter, src.name, src=src)
        if not owned:
            if say:
                say(f"  {src.name}: захват всё ещё у другой машины — пропускаю")
            return None
        try:
            return process_source(
                src, preset_name=name, cfg=cfg, cache=cache, chapter=chapter, page_key=pk,
                live_config=cfg, from_scratch=from_scratch, cache_only=cache_only,
                work_dir=cache.root / "tmp" / chapter,
                log=say, engine_hook=engine_hook, cancelled=cancelled,
            )
        finally:
            if owned:
                release_claim(cache, chapter, src.name, src=src)

    parallel = engine_hook is None and _cloud_pool(cfg, preset) and len(files) > 1
    # Дома: один ncnn на пачку и доводка предыдущей страницы, пока видеокарта считает следующую.
    # Облако, cache_only и подмена движка (тесты одной страницы) остаются на прежнем пути.
    if engine_hook is None and not cache_only and not parallel and not _cloud_pool(cfg, preset):
        from .pipe_fast import process_local
        try:
            return process_local(
                files, chapter=chapter, preset=preset, from_scratch=from_scratch, log=log,
                live_config=cfg, progress=progress, cancelled=cancelled, skip_legacy=skip_legacy,
                stage=stage, cache=cache, cfg=cfg, control=control, batch_runner=batch_runner,
            )
        finally:
            src_memo_flush(cache)
    try:
        if not parallel:
            for i, src in enumerate(files):
                recs = one(i, src, log)
                if recs:
                    out.extend(recs)
                bump(i + 1)
                if (i + 1) % 10 == 0:
                    src_memo_flush(cache)
        else:
            # До 4 страниц сразу: столько L4 поднимает сервис. Локальный движок этим путём не идёт.
            from concurrent.futures import ThreadPoolExecutor, as_completed
            from .cloud_upscale import MAX_PARALLEL
            log_lock = threading.Lock()

            def say(msg: str) -> None:
                if not log:
                    return
                with log_lock:
                    log(msg)

            if log:
                log(f"  облако: до {min(MAX_PARALLEL, len(files))} страниц параллельно")
            slots: dict[int, list] = {}
            first_err: Exception | None = None
            workers = min(MAX_PARALLEL, len(files))
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = [ex.submit(one, i, src, say) for i, src in enumerate(files)]
                done = 0
                for fut in as_completed(futs):
                    try:
                        i = futs.index(fut)
                        recs = fut.result()
                    except Exception as e:
                        if first_err is None:
                            first_err = e
                        continue
                    slots[i] = recs or []
                    done += 1
                    bump(done)
                    if done % 10 == 0:
                        src_memo_flush(cache)
            if first_err is not None:
                raise first_err
            for i in range(len(files)):
                out.extend(slots.get(i) or [])
    finally:
        src_memo_flush(cache)
    return out


def _cloud_pool(cfg: dict, preset: str | None) -> bool:
    """Параллелить конвейер имеет смысл, только если апскейл этого пресета идёт в облако."""
    name = preset or active_preset(cfg)
    if not name:
        return str((cfg.get("upscale") or {}).get("backend") or "").strip().lower() in ("cloud", "modal")
    try:
        pr = get_preset(cfg, name)
    except KeyError:
        return False
    if not step_on(pr, "upscale"):
        return False
    try:
        return resolve_upscale_cfg(step_params(pr, "upscale"), cfg).get("backend") == "cloud"
    except ValueError:
        return False



class CacheIncomplete(RuntimeError):
    """Кеш страниц неполный. Сборка не смешивает половинки и сырые развороты."""


def cache_record_miss(rec: dict) -> bool:
    """Нет кеша только если сборка сама так пометила. Совпадение путей ещё не значит сырой исходник."""
    info = rec.get("cache") or {}
    return info.get("skipped") == "cache_only" or info.get("index") == "miss"


def _plain_page(path: Path) -> bool:
    from .layout import BLANK_NAME, COVER_NAME
    return Path(path).name in (COVER_NAME, BLANK_NAME)


def _plain_rec(path: Path) -> dict:
    path = Path(path)
    return {
        "src": str(path), "final_path": str(path), "page_id": path.stem, "side": None,
        "cache": {"index": "plain"}, "kind": path.name,
    }


def _unit_wide(unit: list[dict]) -> bool:
    if any(rec.get("side") in ("L", "R") for rec in unit):
        return True
    for rec in unit:
        size = rec.get("src_size") or rec.get("in_size")
        if isinstance(size, (list, tuple)) and len(size) >= 2 and size[0] > size[1]:
            return True
    return False


def _sheet_sources(pages, opts, cover_path: Path | None) -> tuple[str, list[Path]]:
    from .layout import BLANK_NAME, COVER_NAME
    content = [Path(p) for p in pages if Path(p).name not in (COVER_NAME, BLANK_NAME)]
    blanks = [Path(p) for p in pages if Path(p).name == BLANK_NAME]
    mode = getattr(opts, "cover", "none") or "none"
    if cover_path and mode == "first":
        return "first", [Path(cover_path)] + content + blanks
    return ("separate" if cover_path and mode == "separate" else "none"), content + blanks


def plan_a4_sheets(sources, recs, opts) -> list[list[dict]]:
    """Листы по тому же правилу, что обычная раскладка: обложка, разворот отдельно, пары портретов.

    Разворот, уже разрезанный в кеше, остаётся одним источником. Чужая страница к его половине не прилипает.
    Нет кеша хотя бы у одной страницы — сборка останавливается, сырой файл в пару не кладётся.
    """
    by_src: dict[str, list] = {}
    for rec in recs:
        by_src.setdefault(str(Path(rec.get("src") or "")), []).append(rec)
    units: list[list[dict]] = []
    missing: list[str] = []
    for src in sources:
        src = Path(src)
        if _plain_page(src):
            units.append([_plain_rec(src)])
            continue
        got = by_src.get(str(src)) or []
        if not got or any(cache_record_miss(rec) for rec in got):
            missing.append(f"{src.parent.name}/{src.name}")
            continue
        units.append(list(got))
    if missing:
        show = ", ".join(missing[:8])
        more = f" и ещё {len(missing) - 8}" if len(missing) > 8 else ""
        raise CacheIncomplete(
            "Сборка остановлена: нет обработанного кеша у "
            f"{len(missing)} стр. ({show}{more}). "
            "Нажмите «Обработать» и дождитесь конца — сырой файл в пару не подставляю, чтобы листы не съехали."
        )
    groups: list[list[dict]] = []
    if not bool(getattr(opts, "spreads_alone", False)):
        buf: list[list[dict]] = []
        for unit in units:
            buf.append(unit)
            if len(buf) == 2:
                groups.append([rec for unit in buf for rec in unit])
                buf = []
        if buf:
            groups.append([rec for unit in buf for rec in unit])
        return groups
    cur: list[list[dict]] = []

    def flush() -> None:
        nonlocal cur
        if cur:
            groups.append([rec for unit in cur for rec in unit])
            cur = []

    for unit in units:
        if _unit_wide(unit):
            flush()
            groups.append(list(unit))
        else:
            cur.append(unit)
            if len(cur) == 2:
                flush()
    flush()
    return groups


def _stitch_halves(unit: list[dict], dest: Path) -> dict:
    frames = []
    for rec in unit:
        with Image.open(rec["final_path"]) as im:
            im.load()
            frames.append(im.convert("L").copy())
    width = sum(im.width for im in frames)
    height = max(im.height for im in frames)
    canvas = Image.new("L", (max(1, width), max(1, height)), 255)
    x = 0
    for im in frames:
        canvas.paste(im, (x, (height - im.height) // 2))
        x += im.width
        im.close()
    dest.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(dest)
    rec = dict(unit[0])
    rec["final_path"] = str(dest)
    rec["side"] = None
    rec["page_id"] = Path(str(unit[0].get("src") or "page")).stem
    return rec


def present_group(group: list[dict], work: Path) -> list[dict]:
    """Один источник — одна ячейка, кроме разворота на своём листе: там левая и правая половины."""
    units: list[list[dict]] = []
    for rec in group:
        if units and units[-1][0].get("src") == rec.get("src"):
            units[-1].append(rec)
        else:
            units.append([rec])
    if len(units) == 1:
        return units[0][:2]
    out = []
    for i, unit in enumerate(units):
        if len(unit) == 1:
            out.append(unit[0])
        else:
            out.append(_stitch_halves(unit, Path(work) / f"stitch-{i}-{Path(str(unit[0].get('src') or 'page')).stem}.png"))
    return out[:2]


def sheet_geometry(opts, dpi: int = 600):
    """Геометрия листа 600 dpi с полями и склейкой из панели (opts после apply_size)."""
    return geometry(int(dpi), glue_mm=getattr(opts, "glue_mm", None), margin_mm=getattr(opts, "margin_mm", None))


def try_build_chapter(chapter_dir, out_root, pages, opts, log=print, progress=None,
                      name=None, labels=None, extra_manifest=None, reuse_from=None, cover_meta=None,
                      replace_dir=None):
    """Если пайплайн активен: обработать страницы. Для max_a4 + ordinary — собрать 600 dpi + Jarvis/серый PDF.
    Иначе вернуть {"delegate": True, "pages", "labels"} — старый render уже по готовым файлам (без второго descreen).
    """
    from dataclasses import asdict
    from .layout import (COVER_NAME, BLANK_NAME, apply_size,
                         CODE_VER, cfg_fp, contact_sheet)
    import time as _time

    name = name or Path(chapter_dir).name
    labels = dict(labels or {})
    src_pages = [p for p in pages if Path(p).name not in (COVER_NAME, BLANK_NAME)]
    special = [p for p in pages if Path(p).name in (COVER_NAME, BLANK_NAME)]
    if progress:
        progress("pipeline", 0, max(1, len(src_pages)))

    def _log(msg):
        if log:
            log(msg)

    # Сборка не считает страницы. Готовое берётся из кеша.
    # Нет кеша — запись с пропуском; обычный A4 (plan_a4_sheets) на этом останавливается.
    # Descreen / 4× / кривая запускаются только кнопкой «Обработать».
    recs = process_files(src_pages, chapter=name, log=_log, progress=progress, cache_only=True)
    rtl = bool(getattr(opts, "rtl", False))
    if rtl:  # разворот режется на левую и правую половину; при чтении справа налево первой идёт правая
        k = 0
        while k + 1 < len(recs):
            a, b = recs[k], recs[k + 1]
            if a.get("side") == "L" and b.get("side") == "R" and a.get("src") == b.get("src"):
                recs[k], recs[k + 1] = b, a
                k += 2
            else:
                k += 1
    new_pages = []
    new_labels = dict(labels)
    for rec in recs:
        fp = Path(rec["final_path"])
        new_pages.append(fp)
        src_name = Path(rec["src"]).name
        side = rec.get("side")
        lab = labels.get(Path(rec["src"])) or src_name
        if side:
            lab = f"{lab} · {('левая' if side=='L' else 'правая')}"
        new_labels[fp] = lab
    new_pages.extend(special)

    size = getattr(opts, "size", "max_a4")
    imp = getattr(opts, "imposition", "normal")
    book = size == "book"
    can_600 = (not book) and size in ("max_a4", "standard") and imp in ("normal", "pages", "")
    if not can_600:
        _log(f"  pipeline: страницы обработаны; раскладка {size}/{imp} остаётся на старом пути (300 dpi, без Jarvis)")
        return {"delegate": True, "pages": new_pages, "labels": new_labels}

    # --- 600 dpi: та же раскладка, что у обычного пути (обложка, разворот, склейка и поля панели) ---
    try:
        opts = apply_size(opts, log)
    except Exception:
        pass
    cover_info = None
    cover_path = None
    mode, seq = _sheet_sources(pages, opts, None)
    plan_a4_sheets(seq, recs, opts)  # неполный кеш — сразу, до обложки и сети
    out = Path(out_root) / name
    if getattr(opts, "cover", "none") not in ("none", "", None):
        (out / "sheets").mkdir(parents=True, exist_ok=True)
        from .cover import make_cover
        from .layout import cover_size
        bases = [p for p in new_pages if not _plain_page(p)] or list(src_pages)
        cover_info = make_cover(
            chapter_dir, bases, out, cover_size(bases, opts), getattr(opts, "cover_style", "classic"),
            getattr(opts, "cover_page", None), getattr(opts, "cover_art", None),
            online=bool(getattr(opts, "cover_online", True)), log=_log,
            art_region=getattr(opts, "cover_crop", None), meta_extra=cover_meta,
        )
        from .layout import COVER_NAME
        cover_path = out / COVER_NAME
        cover_info["path"] = COVER_NAME
        mode, seq = _sheet_sources(pages, opts, cover_path)
    spread_stats = {"pairs": 0, "aligned": 0, "blanks": 0, "failed": 0}
    from .layout import _keep_spread_pairs, align_spread_halves, spread_pair_warnings
    if _keep_spread_pairs(opts):
        seq, spread_stats = align_spread_halves(
            seq, new_labels, mode="sheet", signature_sheets=1, blank_dir=out,
            reset_wide=bool(getattr(opts, "spreads_alone", False)), per_sheet=4,
            replace_dir=replace_dir)
    groups = plan_a4_sheets(seq, recs, opts)
    if mode == "separate" and cover_path is not None:
        groups.insert(0, [_plain_rec(cover_path)])
    (out / "sheets").mkdir(parents=True, exist_ok=True)
    (out / "previews").mkdir(parents=True, exist_ok=True)
    groups = [present_group(g, out / "sheets") for g in groups]
    t0 = _time.time()
    cfg = _read_full_config()
    ch_preset = active_preset(cfg) or next((r.get("preset") for r in recs if r.get("preset")), "samsung-laser")
    from .layout import layout_reuse_plan, copy_reused_sheet, _load_layout_manifest, _norm_raw
    preset0 = get_preset(cfg if (cfg.get("pipeline") or {}).get("presets") else {"pipeline": {"presets": builtin_presets()}}, ch_preset)
    box0 = build_box(recs, preset0)
    pipe_fp = {"preset": ch_preset, "fingerprint": fingerprint(), "box": box0.to_dict() if box0 else None}
    seq_map = {Path(p): n for n, p in enumerate(new_pages, 1)}
    src_fps = []
    for grp in groups:
        rows = []
        for r in grp:
            p = Path(r["final_path"])
            st = p.stat()
            rows.append([str(p.resolve()), int(st.st_size), int(st.st_mtime_ns), seq_map.get(p),
                         new_labels.get(p) or r.get("page_id")])
        src_fps.append({"label": None, "pages": rows, "preset": (grp[0].get("preset") or ch_preset) if grp else ch_preset})
    prev_man, prev_dir = _load_layout_manifest(reuse_from)
    plan = layout_reuse_plan(prev_man, prev_dir, src_fps, opts, kind="pipeline", pipeline_fp=pipe_fp)
    sheets_meta, pdf_pages = [], []
    preview_paths = []
    norm_boxes, norm_reports, norm_rects, norm_set = {}, [], {}, None  # формат по dpi листа: один на всю сборку
    reused_n = 0
    for si, grp in enumerate(groups, 1):
        if progress:
            progress("layout", si - 1, len(groups))
        # per-sheet: if mixed presets, still render; dither from first page's preset unless mixed
        presets = [r.get("preset") or ch_preset for r in grp]
        preset_name = presets[0]
        if any(p != preset_name for p in presets):
            # смешанный лист: каждый слот своим пресетом — собираем по ячейкам через render_sheet_pages дважды? 
            # упрощение: берём пресет левой, правую тоже им (серый/jarvis одного режима на лист)
            _log(f"  лист {si}: смешанные пресеты {presets} — дизер листа по «{preset_name}»")
        preset = get_preset(cfg if (cfg.get("pipeline") or {}).get("presets") else {"pipeline": {"presets": builtin_presets()}}, preset_name)
        labs = [new_labels.get(Path(r["final_path"]), r["page_id"]) for r in grp]
        slots = (["right", "left"] if rtl else ["left", "right"])[:len(grp)]  # RTL: первая страница справа
        title = f"{name}  ·  {preset.get('label') or preset_name}  ·  лист {si}/{len(groups)}"
        sheet_dpi = int(step_params(preset, "layout").get("dpi") or 600)
        if sheet_dpi not in norm_boxes:  # пропорция считается по всем страницам сборки, не по листу
            norm_boxes[sheet_dpi] = build_box(recs, preset)
        if plan[si - 1] is not None and prev_dir is not None:
            try:
                reused = copy_reused_sheet(prev_dir, out, plan[si - 1])
                reused.close()
            except OSError as e:
                _log(f"  лист {si}: прежний файл не прочитался ({e}), рисую заново")
            else:
                meta = dict(plan[si - 1])
                meta["index"] = si
                meta["src_fp"] = src_fps[si - 1]
                sheets_meta.append(meta)
                if meta.get("norm_raw"):
                    norm_reports += meta["norm_raw"]
                    norm_rects.setdefault(sheet_dpi, []).append((si, meta.get("page_rects_px") or []))
                    norm_set = norm_set or norm_settings(preset)
                preview_paths.append(out / meta["preview"])
                reused_n += 1
                _log(f"  лист {si}/{len(groups)}: из прежней раскладки")
                continue
        info = render_sheet_pages(
            grp, preset=preset, title=title, labels=labs, slots=slots,
            out_dir=out / "sheets", stem=f"{name}_sheet{si:02d}", box=norm_boxes[sheet_dpi],
            glue_mm=getattr(opts, "glue_mm", None), margin_mm=getattr(opts, "margin_mm", None),
        )
        # copy preview into previews/
        import shutil
        from PIL import Image as _Im
        prev = out / "previews" / f"sheet{si:02d}.jpg"
        im = _Im.open(info["preview200"]).convert("RGB")
        im.save(prev, quality=85)
        im.close()
        png = Path(info["sheet_png"])
        # rename-friendly relative
        rel_png = str(png.relative_to(out)).replace("\\", "/")
        rel_prev = str(prev.relative_to(out)).replace("\\", "/")
        page_names = labs
        sheets_meta.append({
            "index": si, "pages": page_names, "left_to_right": page_names[::-1] if rtl and len(page_names) == 2 else page_names,
            "png": rel_png, "preview": rel_prev,
            "page_rects_px": [
                [c["x"], c["y"], c["x"] + c["w"], c["y"] + c["h"]] for c in info["cells"]
            ],
            "page_dpi": [600] * len(grp), "src_sizes": [r.get("final_size") or r.get("upscale_size") for r in grp],
            "spreads": [], "problems": [], "pipeline": preset_name,
            "src_fp": src_fps[si - 1],
        })
        if info.get("norm_box"):
            sheets_meta[-1]["normalize"] = [{"page": r["page"], **normalize.report_mm(r, sheet_dpi)} for r in info["norm_reports"]]
            sheets_meta[-1]["norm_raw"] = _norm_raw(info["norm_reports"])
            norm_reports += info["norm_reports"]
            norm_rects.setdefault(sheet_dpi, []).append((si, sheets_meta[-1]["page_rects_px"]))
            norm_set = norm_set or norm_settings(preset)
        preview_paths.append(prev)
        # collect pdf page from just-written single-page pdf? easier to merge write at end via stored images is hard.
        # We'll concatenate later by re-reading? For now stash pdf path
        sheets_meta[-1]["_pdf"] = info["pdf"]
        _log(f"  лист {si}/{len(groups)}: {', '.join(page_names)}")

    # merge PDFs of sheets into one (simple concatenate of 1-bit writers: rebuild via pypdf if available, else keep first+append bytes is invalid)
    # Use img2? We'll write a wrapper that copies page objects... Simpler: ghostscript not required.
    # Implement a very small merger: each sheet pdf is one page; parse? 
    # Easier: render_sheet_pages already wrote each. For chapter PDF, call write_pdf by re-encoding from sheet PNGs.
    # encode_gray1, encode_gray8 и np уже импортированы на модуле.
    # Повторный import здесь сделал бы их локальными на всю функцию и затенил глобальные.
    from PIL import Image as _Im
    merged = []
    for sm, grp in zip(sheets_meta, groups):
        # use the already written sheet png (deco+cells)
        im = _Im.open(out / sm["png"]).convert("L")
        arr = np.asarray(im)
        im.close()
        preset_name = sm.get("pipeline") or ch_preset
        preset = get_preset({"pipeline": {"presets": builtin_presets()}}, preset_name)
        bpc = int(step_params(preset, "pdf").get("bpc") or 1)
        mode = (step_params(preset, "dither").get("mode") or "jarvis") if step_on(preset, "dither") else "gray"
        if bpc == 1 or mode == "jarvis":
            merged.append([{"data": encode_gray1(arr), "w": arr.shape[1], "h": arr.shape[0],
                            "bpc": 1, "cs": "DeviceGray", "x_px": 0, "y_px": 0, "dpi": 600}])
        else:
            merged.append([{"data": encode_gray8(arr), "w": arr.shape[1], "h": arr.shape[0],
                            "bpc": 8, "cs": "DeviceGray", "x_px": 0, "y_px": 0, "dpi": 600}])
        sm.pop("_pdf", None)
    pdf = out / f"{name}_A4.pdf"
    write_pdf(pdf, merged)
    g = geometry(600)
    contact = contact_sheet(preview_paths, out / f"{name}_contact.jpg",
                            f"{name} · {len(new_pages)} стр. · {len(groups)} лист. A4 · pipeline {ch_preset}")
    from . import upscale
    warnings, problems, norm_man = [], [], None
    warnings.extend(spread_pair_warnings(spread_stats))
    if norm_reports:  # итог нормализации + проверка «все листы одинаковы» по готовым прямоугольникам страниц
        for d_, rects in norm_rects.items():
            b_ = norm_boxes[d_]
            problems += [f"нормализация: {e}" for e in normalize.check_uniform(rects, b_.sheet_w, b_.sheet_h)]
        main_dpi = max(norm_rects, key=lambda d_: len(norm_rects[d_]))
        summ = normalize.summarize(norm_reports, main_dpi)
        txt = normalize.summary_text(summ)
        if txt:
            warnings.append(txt)
        sizes = [tuple(r["final_size"]) for r in recs if len(r.get("final_size") or ()) == 2]
        norm_man = {**norm_boxes[main_dpi].to_dict(), "ratio": normalize.std_ratio(sizes), "settings": norm_set,
                    "sheets": sum(len(v) for v in norm_rects.values()), "uniform": not problems, **summ}
        _log(f"  формат страницы {norm_man['page_mm'][0]}×{norm_man['page_mm'][1]} мм на всех листах, поля "
             f"{norm_man['margins_mm']['left']} / {norm_man['margins_mm']['top']} мм (бок / верх-низ)")
    manifest = {"chapter": name, "source": str(chapter_dir), **(extra_manifest or {}),
                "pages": len(new_pages), "sheets": len(groups),
                "expected_sheets": len(groups), "cover": cover_info,
                "sheet_px": [g.sheet_w, g.sheet_h], "dpi": 600,
                "pdf": pdf.name, "contact": contact.name, "warnings": warnings,
                "options": asdict(opts) if hasattr(opts, "__dataclass_fields__") else {},
                "reading": getattr(opts, "reading_info", None),
                "problems": problems,
                **({"normalize": norm_man} if norm_man else {}),
                "built_at": _time.strftime("%Y-%m-%d %H:%M:%S"),
                "seconds": round(_time.time() - t0, 1),
                "sheet_list": sheets_meta, "reused_sheets": reused_n, "code_ver": CODE_VER, "cfg_fp": cfg_fp(),
                "upscale": upscale.pages_fp(new_pages),
                "pipeline": pipe_fp,
                **({"replace_slots": spread_stats.get("slots") or []} if spread_stats.get("slots") else {})}
    jsonstore.write_json(out / "manifest.json", manifest, backups=False)
    if progress:
        progress("layout", len(groups), len(groups))
    if reused_n and log:
        log(f"  из прежней раскладки {reused_n} лист., заново {len(groups) - reused_n}")
    if log:
        log(f"  PDF: {pdf}  ({len(groups)} листов, pipeline {ch_preset})")
    return manifest

# ---- t458: редактор пресетов, валидация, кеш (размер/очистка) ----

PRESET_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,47}$")

# Рекомендуемые группы порядка: page-шаги, затем раскладка, дизер, pdf.
STEP_GROUPS = {
    "descreen": 0, "upscale": 0, "curve_b": 0, "finish": 0,
    "normalize": 1,
    "layout": 1,
    "dither": 2,
    "pdf": 3,
}

STEP_CATALOG: dict[str, dict] = {
    "descreen": {
        "label": "Сглаживание скринтонов",
        "hint": "На исходнике, до апскейла. Пространственные окна масштабируются от высоты 1280 px; край (размытие/порог) — на родном размере.",
        "params": [
            {"key": "scale_ref_h", "type": "int", "label": "Опорная высота, px", "hint": "s = высота кадра / это число. Для 1400×1990 и разворота 2800×1990 s одинаковый.", "default": 1280, "min": 200, "max": 4000},
            {"key": "edge_at_native", "type": "bool", "label": "Край на родном размере", "hint": "Не делить PRE_BLUR / порог / дилатацию на s.", "default": True},
            {"key": "pre_blur_sigma", "type": "float", "label": "Размытие перед краем", "hint": "σ размытия для поиска края скринтона.", "default": 1.8, "min": 0, "max": 8, "step": 0.1},
            {"key": "edge_thresh", "type": "int", "label": "Порог края", "hint": "Ниже — больше маска «это край, не трогать».", "default": 50, "min": 1, "max": 255},
            {"key": "edge_dilate", "type": "int", "label": "Расширение края, px", "hint": "На родном размере, если включён пункт выше.", "default": 1, "min": 0, "max": 8},
            {"key": "ink_keep", "type": "int", "label": "Сохранять краску темнее", "hint": "Пиксели темнее этого почти не сглаживаются.", "default": 30, "min": 0, "max": 255},
            {"key": "tone_blur_sigma", "type": "float", "label": "Размытие тона σ", "default": 2.0, "min": 0, "max": 12, "step": 0.1},
            {"key": "tone_box", "type": "int", "label": "Окно тона, px", "default": 5, "min": 1, "max": 21},
            {"key": "mask_blur_sigma", "type": "float", "label": "Размытие маски σ", "default": 1.5, "min": 0, "max": 12, "step": 0.1},
            {"key": "texture_ksize", "type": "int", "label": "Окно текстуры, px", "default": 5, "min": 1, "max": 21},
            {"key": "std_thresh", "type": "float", "label": "Порог σ текстуры", "default": 6.0, "min": 0, "max": 40, "step": 0.1},
            {"key": "mild_strength", "type": "float", "label": "Сила сглаживания", "default": 0.85, "min": 0, "max": 1, "step": 0.05},
            {"key": "tex_strength_floor", "type": "float", "label": "Пол силы на текстуре", "default": 0.55, "min": 0, "max": 1, "step": 0.05},
            {"key": "mean_lo", "type": "int", "label": "Не трогать темнее", "default": 18, "min": 0, "max": 255},
            {"key": "mean_hi", "type": "int", "label": "Не трогать светлее", "default": 245, "min": 0, "max": 255},
        ],
    },
    "upscale": {
        "label": "Апскейл",
        "hint": "Локальная видеокарта или облако (Modal L4) — переключатель в настройках апскейла и ниже. tile=0 локально — авто, в облаке — тайл сервера. Если фактический dpi на листе ≥ min_dpi, шаг пропускается.",
        "params": [
            {"key": "model", "type": "enum", "label": "Модель", "hint": "Для калибровки Samsung — realesr-animevideov3-x4 (масштаб 4).",
             "default": "realesr-animevideov3-x4",
             "options": [
                 {"value": "realesr-animevideov3-x4", "label": "animevideov3 ×4"},
                 {"value": "realesr-animevideov3-x2", "label": "animevideov3 ×2"},
                 {"value": "realesrgan-x4plus-anime", "label": "realesrgan-x4plus-anime"},
                 {"value": "realesrgan-x4plus", "label": "realesrgan-x4plus"},
             ]},
            {"key": "scale", "type": "enum", "label": "Масштаб", "hint": "Должен совпадать с суффиксом модели (−x2 / −x4).", "default": 4,
             "options": [{"value": 2, "label": "2×"}, {"value": 4, "label": "4×"}]},
            {"key": "tile", "type": "int", "label": "Тайл, px", "hint": "0 = авто (как в панели). Увеличьте, если мало VRAM.", "default": 0, "min": 0, "max": 1024},
            {"key": "min_dpi", "type": "int", "label": "Не увеличивать, если dpi ≥", "hint": "Если страница уже достаточно плотная на листе — шаг-no-op.", "default": 400, "min": 0, "max": 1200},
            {"key": "chunk", "type": "int", "label": "Пачка (chunk)", "hint": "Сколько страниц подряд без перезапуска модели.", "default": 8, "min": 1, "max": 64},
            {"key": "exe", "type": "str", "label": "Путь к движку", "hint": "Пусто или null — взять из настроек апскейла панели (config.upscale). В облаке не используется.", "default": ""},
            {"key": "models", "type": "str", "label": "Папка моделей", "hint": "Пусто или null — из настроек апскейла панели. В облаке не используется.", "default": ""},
            {"key": "backend", "type": "enum", "label": "Где считать",
             "hint": "«Как в панели» берёт переключатель локально/облако из настроек апскейла. Облако — NVIDIA L4 в Modal, локальный exe не запускается.",
             "default": "",
             "options": [
                 {"value": "", "label": "как в панели"},
                 {"value": "local", "label": "локальная видеокарта"},
                 {"value": "cloud", "label": "облако (Modal L4)"},
             ]},
            {"key": "cloud_model", "type": "enum", "label": "Облачная модель",
             "hint": "Только для облака. «Из модели шага» — если имя совпадает с сервисом (animevideov3 ×4 → realesr-animevideov3). Иначе выберите модель явно.",
             "default": "",
             "options": [
                 {"value": "", "label": "из модели шага"},
                 {"value": "MangaJaNai-2x", "label": "MangaJaNai ×2"},
                 {"value": "2x-MangaScaleV3", "label": "MangaScaleV3 ×2"},
                 {"value": "realesr-animevideov3", "label": "animevideov3 ×4"},
                 {"value": "4x_eula_digimanga_bw_v1", "label": "eula digimanga ×4"},
             ]},
        ],
    },
    "curve_b": {
        "label": "Кривая B",
        "hint": "Тоновая кривая на канале L (не путать со старой доводкой уровни+резкость). y = x·(1 − k·(1 − x/T)^p) при x < T.",
        "params": [
            {"key": "T", "type": "float", "label": "Порог T", "hint": "До этой яркости кривая поднимает тени/полутона. Калибровка: 50.", "default": 50, "min": 1, "max": 255, "step": 1},
            {"key": "k", "type": "float", "label": "Сила k", "hint": "0 — кривая выкл., 0.60 — калибровка Samsung.", "default": 0.60, "min": 0, "max": 1, "step": 0.01},
            {"key": "p", "type": "float", "label": "Показатель p", "hint": "Форма кривой. Калибровка: 2.00.", "default": 2.0, "min": 0.2, "max": 8, "step": 0.05},
        ],
    },
    "finish": {
        "label": "Старая доводка",
        "hint": "Уровни (чёрная/белая точка, гамма) и нерезкая маска — как в старых режимах панели. "
                "«Только резкость» — та же маска без подтяжки чёрного. Нет поля levels — как «уровни + резкость». "
                "В «Samsung лазер» шаг выключен.",
        "params": [
            {"key": "levels", "type": "enum", "label": "Доводка", "default": "both",
             "hint": "Уровни + резкость — как раньше. Только резкость — без чёрной/белой точки и гаммы.",
             "options": [
                 {"value": "both", "label": "Доводка: уровни + резкость"},
                 {"value": "sharp", "label": "Доводка: только резкость"},
             ]},
            {"key": "tone", "type": "enum", "label": "Тон", "default": "soft",
             "options": [{"value": "soft", "label": "мягко"}, {"value": "mid", "label": "средне"}, {"value": "strong", "label": "сильно"}]},
            {"key": "sharp", "type": "enum", "label": "Резкость", "default": "soft",
             "options": [{"value": "off", "label": "выкл."}, {"value": "soft", "label": "мягко"}, {"value": "mid", "label": "средне"}, {"value": "strong", "label": "сильно"}]},
        ],
    },
    "normalize": {
        "label": "Нормализация размера страниц",
        "hint": "Один обрезной формат на все листы сборки: линия реза ровно по центру листа, поля слева = справа и сверху = снизу, "
                "все страницы одной высоты и ширины. Страница шире формата — лишнее снимается с белого поля у корешка; "
                "уже формата — белое остаётся у корешка. Выключено — прежнее вписывание в ячейку по центру.",
        "params": [
            {"key": "inner_pad_mm", "type": "float", "label": "Оставлять белого у корешка, мм", "hint": "Когда поле у корешка подрезается, столько белого остаётся до рисунка.", "default": 0.3, "min": 0, "max": 5, "step": 0.1},
            {"key": "max_squeeze", "type": "float", "label": "Макс. сжатие по ширине", "hint": "Если белого у корешка не хватило. 1.02 — до 2%, 1.0 — не сжимать (страница сразу уменьшается целиком).", "default": 1.02, "min": 1.0, "max": 1.2, "step": 0.01},
            {"key": "spine_white_max_mm", "type": "float", "label": "Допустимая белая полоса у корешка, мм", "hint": "Страницы уже формата не больше чем на столько — формат максимальный и все четыре поля равны. Уже — формат сужается до ширины страницы, боковые поля шире верхних.", "default": 3.0, "min": 0, "max": 30, "step": 0.5},
        ],
    },
    "layout": {
        "label": "Раскладка",
        "hint": "Сборка листа A4. 600 dpi — новый путь (Jarvis/серый); 300 — как старые JPEG-листы.",
        "params": [
            {"key": "dpi", "type": "enum", "label": "Разрешение листа", "default": 600,
             "options": [{"value": 300, "label": "300 dpi"}, {"value": 600, "label": "600 dpi"}]},
            {"key": "resample", "type": "enum", "label": "Масштаб в ячейку", "default": "lanczos",
             "options": [{"value": "lanczos", "label": "Lanczos"}]},
            {"key": "stretch_max", "type": "float", "label": "Макс. растяжка", "hint": "1.0 — вписать без растяжки (как сейчас). 1.02 — слабая растяжка, как в пробниках t434.", "default": 1.0, "min": 1.0, "max": 1.2, "step": 0.01},
        ],
    },
    "dither": {
        "label": "Дизеринг",
        "hint": "Только содержимое ячеек. Метки и подписи режутся порогом.",
        "params": [
            {"key": "mode", "type": "enum", "label": "Режим", "default": "jarvis",
             "options": [
                 {"value": "jarvis", "label": "Jarvis 1-бит (серпантин)"},
                 {"value": "gray", "label": "серый 8 бит (без дизера)"},
                 {"value": "threshold", "label": "порог (1-бит, без размытия ошибки)"},
             ]},
            {"key": "threshold", "type": "int", "label": "Порог", "hint": "127 — середина. Для меток всегда порог, для ячеек — если режим «порог» или как граница Jarvis.", "default": 127, "min": 1, "max": 254},
        ],
    },
    "pdf": {
        "label": "PDF",
        "hint": "1-бит Flate — точка в точку @600, без JPEG. Режим jpeg/300 — для совместимости со старым путём.",
        "params": [
            {"key": "color", "type": "enum", "label": "Цвет", "default": "gray",
             "options": [{"value": "gray", "label": "серый (DeviceGray)"}, {"value": "rgb", "label": "RGB"}]},
            {"key": "bpc", "type": "enum", "label": "Бит на канал", "default": 1,
             "options": [{"value": 1, "label": "1 бит"}, {"value": 8, "label": "8 бит"}]},
            {"key": "filter", "type": "enum", "label": "Сжатие", "default": "flate",
             "options": [{"value": "flate", "label": "Flate (без потерь)"}, {"value": "jpeg", "label": "JPEG"}]},
            {"key": "dpi", "type": "int", "label": "DPI в PDF", "default": 600, "min": 72, "max": 1200},
            {"key": "quality", "type": "int", "label": "Качество JPEG", "hint": "Только если сжатие JPEG.", "default": 92, "min": 40, "max": 100},
        ],
    },
}


def is_builtin_preset(name: str | None) -> bool:
    return str(name or "") in BUILTIN_IDS


def slugify_preset_id(text: str) -> str:
    table = str.maketrans({
        "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh", "з": "z",
        "и": "i", "й": "j", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r",
        "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "c", "ч": "ch", "ш": "sh", "щ": "sch",
        "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    })
    s = (text or "").strip().lower().translate(table)
    out = []
    for ch in s:
        if ch.isalnum() and ch.isascii():
            out.append(ch)
        elif ch in "-_ " or not ch.isascii() and ch.isalnum():
            out.append("-")
    slug = re.sub(r"[-_]+", "-", "".join(out)).strip("-")
    if not slug or not slug[0].isalpha():
        slug = ("p-" + slug).strip("-") or "preset"
    return slug[:48]


def _default_params(sid: str) -> dict:
    cat = STEP_CATALOG.get(sid) or {}
    out = {}
    for p in cat.get("params") or []:
        out[p["key"]] = p.get("default")
    return out


def default_step(sid: str, on: bool | None = None) -> dict:
    if sid not in STEP_CATALOG:
        raise ValueError(f"неизвестный шаг {sid!r}")
    return {"id": sid, "on": True if on is None else bool(on), "params": _default_params(sid)}


def catalog_public() -> list[dict]:
    out = []
    for sid, cat in STEP_CATALOG.items():
        out.append({
            "id": sid, "label": cat["label"], "hint": cat.get("hint") or "",
            "group": STEP_GROUPS.get(sid, 0), "params": cat.get("params") or [],
        })
    return out


def _coerce_param(spec: dict, value):
    typ = spec.get("type")
    if typ == "bool":
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on", "да")
        return bool(value)
    if typ in ("int",):
        v = int(value)
        if spec.get("min") is not None:
            v = max(int(spec["min"]), v)
        if spec.get("max") is not None:
            v = min(int(spec["max"]), v)
        return v
    if typ == "float":
        v = float(value)
        if spec.get("min") is not None:
            v = max(float(spec["min"]), v)
        if spec.get("max") is not None:
            v = min(float(spec["max"]), v)
        return v
    if typ == "enum":
        opts = [o["value"] for o in (spec.get("options") or [])]
        if typ == "enum" and opts:
            # allow 2 and "2"
            for o in opts:
                if value == o or str(value) == str(o):
                    return o
            raise ValueError(f"значение {value!r} не из списка для {spec.get('key')}")
        return value
    if typ == "str":
        if value is None:
            return None
        s = str(value).strip()
        return None if s == "" else s
    return value


def validate_preset(data: dict, *, require_label: bool = True, warnings: list | None = None) -> dict:
    """Проверка пресета. Возвращает нормализованную копию или бросает ValueError."""
    if warnings is None:
        warnings = []
    if not isinstance(data, dict):
        raise ValueError("пресет должен быть объектом")
    label = str(data.get("label") or "").strip()
    if require_label and not label:
        raise ValueError("нужно название пресета")
    steps_in = data.get("steps")
    if not isinstance(steps_in, list) or not steps_in:
        raise ValueError("нужен непустой список шагов")
    seen = set()
    steps = []
    for i, raw in enumerate(steps_in):
        if not isinstance(raw, dict) or not raw.get("id"):
            raise ValueError(f"шаг {i + 1}: нет id")
        sid = str(raw["id"])
        if sid not in STEP_CATALOG:
            raise ValueError(f"неизвестный шаг {sid!r}")
        if sid in seen:
            raise ValueError(f"шаг {sid} повторяется")
        seen.add(sid)
        cat = STEP_CATALOG[sid]
        params = dict(raw.get("params") or {})
        clean = _default_params(sid)
        specs = {p["key"]: p for p in cat.get("params") or []}
        for k, v in params.items():
            if k not in specs:
                continue  # лишнее отбрасываем
            try:
                clean[k] = _coerce_param(specs[k], v)
            except (TypeError, ValueError) as e:
                raise ValueError(f"{cat['label']}: параметр «{specs[k]['label']}»: {e}") from e
        steps.append({"id": sid, "on": bool(raw.get("on")), "params": clean})
    # рекомендуемый порядок групп — предупреждение, не отказ
    groups = [STEP_GROUPS.get(s["id"], 0) for s in steps]
    if groups != sorted(groups):
        warnings.append("рекомендуемый порядок: сначала обработка страницы (descreen / апскейл / кривая / доводка), затем раскладка, затем дизеринг, затем PDF")
    pr = data.get("print") or {}
    if not isinstance(pr, dict):
        raise ValueError("поле print должно быть объектом")
    quality = pr.get("quality", "high")
    if quality not in ("high", "standard"):
        raise ValueError("печать: качество high или standard")
    send = pr.get("send", "pdf")
    if send not in ("pdf", "png"):
        raise ValueError("печать: отправка pdf или png")
    out = {
        "label": label or (data.get("id") or "пресет"),
        "note": str(data.get("note") or ""),
        "steps": steps,
        "print": {"quality": quality, "mono": bool(pr.get("mono", True)), "send": send},
        "split_spreads": bool(data.get("split_spreads", True)),
    }
    return out


def _user_presets_only(pipe: dict) -> dict:
    raw = pipe.get("presets") or {}
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if k not in BUILTIN_IDS and isinstance(v, dict)}


def _atomic_write_pipeline(mutator):
    """Читает весь config, меняет только раздел pipeline, пишет атомарно. Не затирает webhook и пр."""
    p = CFG_PATH
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except Exception:
        raise ValueError("config.json повреждён — не перезаписываю")
    if not isinstance(data, dict):
        raise ValueError("config.json повреждён — не перезаписываю")
    pipe = dict(data.get("pipeline") or {})
    # не храним встроенные в файле — живая копия всегда из кода
    pipe["presets"] = _user_presets_only(pipe)
    mutator(pipe)
    pipe["presets"] = _user_presets_only(pipe)
    data["pipeline"] = pipe
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    try:
        from .fscache import invalidate
        invalidate(p)
    except Exception:  # noqa: BLE001
        pass
    return data


def save_user_preset(preset_id: str, data: dict, *, overwrite: bool = True) -> dict:
    preset_id = (preset_id or "").strip()
    if not PRESET_ID_RE.match(preset_id):
        raise ValueError("id пресета: латиница, цифры, дефис/подчёркивание, с буквы, до 48 символов")
    if is_builtin_preset(preset_id):
        raise ValueError("встроенный пресет нельзя перезаписать — сделайте «Сохранить как…»")
    clean = validate_preset(data)

    def mut(pipe):
        cur = _user_presets_only(pipe)
        if preset_id in cur and not overwrite:
            raise ValueError(f"пресет {preset_id} уже есть")
        if preset_id not in cur and not overwrite:
            pass
        cur[preset_id] = clean
        pipe["presets"] = cur

    _atomic_write_pipeline(mut)
    return {"ok": True, "id": preset_id, "preset": clean}


def save_preset_as(src_id: str, new_id: str | None, *, label: str | None = None, data: dict | None = None) -> dict:
    cfg = _read_full_config()
    if data is None:
        src = get_preset(cfg, src_id)
    else:
        src = validate_preset(data, require_label=False)
        if not src.get("label"):
            src["label"] = (get_preset(cfg, src_id).get("label") if src_id else "пресет")
    if label:
        src["label"] = label.strip()
    new_id = (new_id or slugify_preset_id(src["label"])).strip()
    if new_id in merge_presets(cfg) or is_builtin_preset(new_id):
        # подобрать свободный
        base = new_id
        for i in range(2, 50):
            cand = f"{base}-{i}"[:48]
            if cand not in merge_presets(cfg) and not is_builtin_preset(cand):
                new_id = cand
                break
        else:
            raise ValueError("не удалось подобрать свободный id")
    return save_user_preset(new_id, src, overwrite=False)


def rename_user_preset(old_id: str, new_id: str, *, label: str | None = None) -> dict:
    if is_builtin_preset(old_id):
        raise ValueError("встроенный пресет нельзя переименовать — скопируйте")
    new_id = (new_id or "").strip()
    if not PRESET_ID_RE.match(new_id):
        raise ValueError("новый id: латиница, цифры, дефис/подчёркивание, с буквы")
    if is_builtin_preset(new_id):
        raise ValueError("нельзя назвать пресет как встроенный")
    cfg = _read_full_config()
    users = _user_presets_only(cfg.get("pipeline") or {})
    if old_id not in users:
        raise ValueError(f"нет пользовательского пресета {old_id}")
    if new_id != old_id and new_id in merge_presets(cfg):
        raise ValueError(f"id {new_id} уже занят")
    data = validate_preset(users[old_id], require_label=False)
    if label:
        data["label"] = label.strip()

    def mut(pipe):
        cur = _user_presets_only(pipe)
        cur.pop(old_id, None)
        cur[new_id] = data
        pipe["presets"] = cur
        if pipe.get("active_preset") == old_id:
            pipe["active_preset"] = new_id
        ov = dict(pipe.get("page_overrides") or {})
        changed = False
        for k, v in list(ov.items()):
            if v == old_id:
                ov[k] = new_id
                changed = True
        if changed:
            pipe["page_overrides"] = ov

    _atomic_write_pipeline(mut)
    return {"ok": True, "id": new_id, "old_id": old_id, "preset": data}


def delete_user_preset(preset_id: str) -> dict:
    if is_builtin_preset(preset_id):
        raise ValueError("встроенный пресет нельзя удалить")
    cfg = _read_full_config()
    users = _user_presets_only(cfg.get("pipeline") or {})
    if preset_id not in users:
        raise ValueError(f"нет пользовательского пресета {preset_id}")

    def mut(pipe):
        cur = _user_presets_only(pipe)
        cur.pop(preset_id, None)
        pipe["presets"] = cur
        if pipe.get("active_preset") == preset_id:
            pipe["active_preset"] = None
        ov = dict(pipe.get("page_overrides") or {})
        pipe["page_overrides"] = {k: v for k, v in ov.items() if v != preset_id}

    _atomic_write_pipeline(mut)
    return {"ok": True, "deleted": preset_id}


def _human_bytes(n: int) -> str:
    x = float(n)
    for unit in ("Б", "КиБ", "МиБ", "ГиБ", "ТиБ"):
        if x < 1024 or unit == "ТиБ":
            if unit == "Б":
                return f"{int(x)} {unit}"
            return f"{x:.1f} {unit}".replace(".0 ", " ")
        x /= 1024
    return f"{n} Б"


# Кеш листов конвейера (раскладка / дизер / PDF). Page-шаги сюда не входят.
SHEET_BLOB_KINDS = ("layout", "dither", "pdf", "sheets")
SHEET_TOP_DIRS = ("layout", "dither", "pdf", "sheets")
# Тяжёлая постраничная обработка: эти каталоги drop_sheet_cache не трогает.
PAGE_CACHE_KEEP = ("blobs/upscale", "blobs/final", "blobs/descreen", "blobs/finish", "index", "pages", "state.json")


def drop_sheet_cache(chapter: str | None = None, out_root: Path | None = None) -> dict:
    """Сбросить кеш шагов «раскладка / дизеринг / PDF».

    Блобы page-шагов (descreen, апскейл, кривая, итог) и индекс обработки не трогаем.
    Найденное переносится в корзину (print_out/_trash), а не стирается.
    """
    if chapter and (chapter != Path(chapter).name or chapter in (".", "..")):
        chapter = None
    root = cache_root()
    targets: list[Path] = []
    if root.is_dir():
        blobs = root / "blobs"
        for kind in SHEET_BLOB_KINDS:
            p = blobs / kind
            if p.exists():
                targets.append(p)
        for name in SHEET_TOP_DIRS:
            p = root / name
            if not p.exists():
                continue
            if chapter:
                sub = p / chapter
                if sub.exists():
                    targets.append(sub)
            else:
                targets.append(p)
    # не уносим каталог, если уже уносим его родителя
    kept_targets: list[Path] = []
    for p in targets:
        if any(p != q and q in p.parents for q in targets):
            continue
        kept_targets.append(p)
    if not kept_targets:
        return {"ok": True, "moved": 0, "trash": None, "page_cache_kept": True, "kept": list(PAGE_CACHE_KEEP)}
    note = "кеш листов конвейера" + (f" «{chapter}»" if chapter else "") + " (раскладка, дизеринг, PDF)"
    if out_root is not None:
        from . import trash as _trash
        rec = _trash.archive_paths(Path(out_root), kept_targets, note=note, chapter=chapter or "")
        return {"ok": True, "moved": len(rec.get("files") or []), "trash": rec.get("trash"),
                "page_cache_kept": True, "kept": list(PAGE_CACHE_KEEP)}
    sink = root / f".sheet-trash-{time.strftime('%Y%m%d-%H%M%S')}"
    n = 2
    while sink.exists():
        sink = root / f".sheet-trash-{time.strftime('%Y%m%d-%H%M%S')}-{n}"
        n += 1
    sink.mkdir(parents=True)
    for i, src in enumerate(kept_targets):
        shutil.move(str(src), str(sink / f"{i:02d}-{src.name}"))
    return {"ok": True, "moved": len(kept_targets), "trash": str(sink), "page_cache_kept": True,
            "kept": list(PAGE_CACHE_KEEP)}


_PAGE_BLOB_KINDS = ("descreen", "upscale", "curve_b", "final", "finish")


def _safe_chapter_name(chapter: str) -> str:
    chapter = str(chapter or "").strip()
    if not chapter or chapter in (".", "..") or chapter != Path(chapter).name:
        raise ValueError("нужна открытая глава")
    return chapter


def _blob_key(path: Path) -> str:
    try:
        return os.path.normcase(str(path.resolve()))
    except OSError:
        return os.path.normcase(str(path))


def _record_blob_paths(cache: PipelineCache, rec: dict) -> list[Path]:
    out: list[Path] = []
    for key in ("final_path", "upscale_path"):
        raw = rec.get(key)
        if raw:
            out.append(Path(raw))
    for sid, mark in (rec.get("stage_hash") or {}).items():
        if sid in STAGE_BLOB and mark and mark != "skip":
            out.append(cache.blob_path(STAGE_BLOB[sid], str(mark)))
    return out


def _is_page_blob(cache: PipelineCache, path: Path) -> bool:
    try:
        rel = path.resolve().relative_to((cache.root / "blobs").resolve())
    except (OSError, ValueError):
        return False
    return bool(rel.parts) and rel.parts[0] in _PAGE_BLOB_KINDS


def _iter_index_payloads(cache: PipelineCache):
    root = cache.root / "index"
    if not root.is_dir():
        return
    for p in root.rglob("*.json"):
        if p.name.startswith("_"):
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            yield p, data


def _index_owners_of(data: dict) -> set[str]:
    owners = {str(x) for x in (data.get("chapters") or []) if x}
    for rec in data.get("records") or []:
        if isinstance(rec, dict) and rec.get("chapter"):
            owners.add(str(rec["chapter"]))
    return owners


def chapter_cache_plan(chapter: str) -> dict:
    """Что удалится у одной главы: её индекс и блобы, на которые больше никто не ссылается."""
    chapter = _safe_chapter_name(chapter)
    cache = default_cache()
    keep: set[str] = set()
    drop: set[str] = set()
    index_bytes = 0
    index_files = 0
    for path, data in _iter_index_payloads(cache):
        records = [r for r in (data.get("records") or []) if isinstance(r, dict)]
        owners = _index_owners_of(data)
        mine = chapter in owners or any(str(r.get("chapter") or "") == chapter for r in records)
        if not mine:
            for rec in records:
                for b in _record_blob_paths(cache, rec):
                    keep.add(_blob_key(b))
            continue
        others = [r for r in records if str(r.get("chapter") or "") not in ("", chapter)]
        still = bool(owners - {chapter}) or bool(others)
        if still:
            kept_recs = others or records
            for rec in kept_recs:
                for b in _record_blob_paths(cache, rec):
                    keep.add(_blob_key(b))
            continue
        try:
            index_bytes += path.stat().st_size
        except OSError:
            pass
        index_files += 1
        for rec in records:
            for b in _record_blob_paths(cache, rec):
                drop.add(_blob_key(b))
    extra: list[Path] = []
    for sub in (cache.root / "pages" / chapter, cache.root / "tmp" / chapter, cache.root / "claims" / chapter):
        if sub.is_dir():
            extra.append(sub)
    claims = cache.root / "claims"
    if claims.is_dir():
        token = chapter.replace("\\", "_").replace("/", "__")
        for p in claims.glob(token + "*.claim"):
            extra.append(p)
    blob_bytes = 0
    blob_files = 0
    for raw in drop - keep:
        p = Path(raw)
        if not _is_page_blob(cache, p) or not p.is_file():
            continue
        try:
            blob_bytes += p.stat().st_size
        except OSError:
            continue
        blob_files += 1
    extra_bytes = 0
    for p in extra:
        if p.is_file():
            try:
                extra_bytes += p.stat().st_size
            except OSError:
                pass
        elif p.is_dir():
            for dirpath, _dirs, names in os.walk(p):
                for name in names:
                    try:
                        extra_bytes += (Path(dirpath) / name).stat().st_size
                    except OSError:
                        pass
    total = index_bytes + blob_bytes + extra_bytes
    return {
        "ok": True,
        "chapter": chapter,
        "bytes": total,
        "files": index_files + blob_files + len(extra),
        "human": _human_bytes(total),
        "blobs": blob_files,
        "index_files": index_files,
    }


def cache_info(chapter: str | None = None) -> dict:
    if chapter:
        plan = chapter_cache_plan(chapter)
        return {"ok": True, "chapter": chapter, "bytes": plan["bytes"], "files": plan["files"],
                "human": plan["human"], "scope": "chapter"}
    root = cache_root()
    total = 0
    files = 0
    if root.is_dir():
        for dirpath, dirnames, filenames in os.walk(root):
            # не считаем мусорные tmp part как отдельную проблему, но включаем в размер
            for name in filenames:
                p = Path(dirpath) / name
                try:
                    total += p.stat().st_size
                    files += 1
                except OSError:
                    pass
    return {
        "ok": True,
        "root": str(root),
        "bytes": total,
        "files": files,
        "human": _human_bytes(total),
        "exists": root.is_dir(),
        "scope": "all",
    }


def cache_clear_chapter(chapter: str) -> dict:
    """Удалить кеш обработки одной главы. Общие блобы других глав остаются. state.json не трогаем."""
    chapter = _safe_chapter_name(chapter)
    cache = default_cache()
    root = cache.root
    if root.name != "pipeline" and "pipeline" not in root.parts and not os.environ.get("MANGAPARSER_PIPELINE_CACHE"):
        raise ValueError(f"отказываюсь чистить необычный путь кеша: {root}")
    plan = chapter_cache_plan(chapter)
    keep: set[str] = set()
    drop: set[str] = set()
    for path, data in _iter_index_payloads(cache):
        records = [r for r in (data.get("records") or []) if isinstance(r, dict)]
        owners = _index_owners_of(data)
        mine = chapter in owners or any(str(r.get("chapter") or "") == chapter for r in records)
        if not mine:
            for rec in records:
                for b in _record_blob_paths(cache, rec):
                    keep.add(_blob_key(b))
            continue
        others = [r for r in records if str(r.get("chapter") or "") not in ("", chapter)]
        still = bool(owners - {chapter}) or bool(others)
        if still:
            kept = others or records
            data = dict(data)
            data["chapters"] = sorted((owners - {chapter}) or {str(r.get("chapter")) for r in kept if r.get("chapter")})
            data["records"] = kept
            jsonstore.atomic_write_text(path, json.dumps(data, ensure_ascii=False, default=str) + "\n")
            for rec in kept:
                for b in _record_blob_paths(cache, rec):
                    keep.add(_blob_key(b))
            continue
        for rec in records:
            for b in _record_blob_paths(cache, rec):
                drop.add(_blob_key(b))
        try:
            path.unlink()
        except OSError:
            pass
    removed = 0
    for raw in drop - keep:
        p = Path(raw)
        if not _is_page_blob(cache, p) or not p.is_file():
            continue
        try:
            p.unlink()
            removed += 1
        except OSError:
            pass
    for sub in (root / "pages" / chapter, root / "tmp" / chapter, root / "claims" / chapter):
        if sub.is_dir():
            shutil.rmtree(sub, ignore_errors=True)
    claims = root / "claims"
    if claims.is_dir():
        token = chapter.replace("\\", "_").replace("/", "__")
        for p in claims.glob(token + "*.claim"):
            try:
                p.unlink()
            except OSError:
                pass
    return {"ok": True, "chapter": chapter, "cleared_bytes": plan["bytes"], "cleared_human": plan["human"],
            "blobs_removed": removed, "scope": "chapter"}


def cache_clear() -> dict:
    root = cache_root()
    # защита: очищаем только каталог .../pipeline
    if root.name != "pipeline":
        raise ValueError(f"отказываюсь чистить необычный путь кеша: {root}")
    if not root.exists():
        return {"ok": True, "cleared": 0, "root": str(root), "human": "0 Б"}
    before = cache_info()
    # только известные подкаталоги, не трогаем чужое рядом
    for sub in ("blobs", "pages", "tmp", "index"):  # t468: индекс обработки тоже
        p = root / sub
        if p.is_dir():
            shutil.rmtree(p)
    # state.json — сбросить overrides? лучше оставить page_overrides, это не кеш растра
    for leftover in root.glob("*.png"):
        try:
            leftover.unlink()
        except OSError:
            pass
    # recreate
    (root / "blobs").mkdir(parents=True, exist_ok=True)
    (root / "pages").mkdir(parents=True, exist_ok=True)
    after = cache_info()
    return {"ok": True, "root": str(root), "cleared_bytes": before["bytes"], "cleared_human": before["human"],
            "left_bytes": after["bytes"], "left_files": after["files"]}


def editor_state() -> dict:
    st = api_state()
    cfg = _read_full_config()
    presets = merge_presets(cfg)
    users = set(_user_presets_only(cfg.get("pipeline") or {}))
    rich = []
    for k, v in presets.items():
        rich.append({
            "id": k,
            "label": v.get("label") or k,
            "note": v.get("note") or "",
            "builtin": k in BUILTIN_IDS,
            "user": k in users,
            "steps": deepcopy(v.get("steps") or []),
            "print": deepcopy(v.get("print") or {}),
            "split_spreads": bool(v.get("split_spreads", True)),
        })
    st["presets"] = rich
    st["builtin_ids"] = sorted(BUILTIN_IDS)
    st["step_catalog"] = catalog_public()
    st["cache"] = cache_info()
    return st


def handle_editor_op(body: dict) -> dict:
    """Операции редактора пресетов / кеша. Не запускает обработку страниц."""
    op = body.get("op") or ""
    if op in ("editor", "catalog"):
        return editor_state()
    if op == "preset_get":
        name = body.get("id") or body.get("preset")
        if not name:
            raise ValueError("нужен id пресета")
        cfg = _read_full_config()
        return {"ok": True, "id": name, "builtin": is_builtin_preset(name), "preset": get_preset(cfg, name)}
    if op == "preset_validate":
        warns = []
        clean = validate_preset(body.get("preset") or body, warnings=warns)
        return {"ok": True, "preset": clean, "warnings": warns}
    if op == "preset_save":
        pid = body.get("id") or body.get("preset_id")
        return {**save_user_preset(pid, body.get("preset") or body), **editor_state()}
    if op in ("preset_save_as", "preset_copy"):
        return {**save_preset_as(body.get("src") or body.get("from") or body.get("id"),
                                 body.get("new_id") or body.get("as"),
                                 label=body.get("label"),
                                 data=body.get("preset")), **editor_state()}
    if op == "preset_rename":
        return {**rename_user_preset(body.get("id") or body.get("old_id"),
                                     body.get("new_id") or body.get("as"),
                                     label=body.get("label")), **editor_state()}
    if op == "preset_delete":
        if not body.get("confirm"):
            raise ValueError("для удаления пресета нужен confirm=true")
        return {**delete_user_preset(body.get("id") or body.get("preset_id")), **editor_state()}
    if op == "cache_info":
        return cache_info(body.get("chapter") or None)
    if op == "cache_clear":
        if not body.get("confirm"):
            raise ValueError("для очистки кеша нужен confirm=true")
        chapter = str(body.get("chapter") or "").strip()
        info = cache_clear_chapter(chapter) if chapter else cache_clear()
        return {**info, **editor_state()}
    raise ValueError(f"неизвестный op: {op}")
