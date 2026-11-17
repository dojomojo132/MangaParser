"""Облачный апскейл страниц через Modal (manga-upscale-api), NVIDIA L4.

Одна страница — один вызов `upscale_page`. Пачка уходит в `starmap`: Modal сам
разносит её по контейнерам. Локальный realesrgan-ncnn этот модуль не вызывает.

Токены Modal только из окружения или из `modal token set`. Их нельзя писать
в config.json, в лог и в текст ошибки.
"""
from __future__ import annotations

import io
import os
import re
import threading
from pathlib import Path

APP_NAME = "manga-upscale-api"
FN_NAME = "upscale_page"
# Столько L4 поднимает сервис по умолчанию (MANGA_UPSCALE_MAX_CONTAINERS).
MAX_PARALLEL = 4

# Каноническое имя → родной масштаб. После модели сервис ничего не ресайзит.
MODELS: dict[str, int] = {
    "MangaJaNai-2x": 2,
    "4x_eula_digimanga_bw_v1": 4,
    "realesr-animevideov3": 4,
    "2x-MangaScaleV3": 2,
}

# Алиасы сервиса и локальные имена ncnn, у которых масштаб совпадает.
# realesr-animevideov3-x2 сюда нельзя: в облаке эта модель только ×4.
ALIASES: dict[str, str] = {
    "eula": "4x_eula_digimanga_bw_v1",
    "eula_digimanga": "4x_eula_digimanga_bw_v1",
    "animevideov3": "realesr-animevideov3",
    "realesr-animevideov3-x4": "realesr-animevideov3",
    "MangaScaleV3": "2x-MangaScaleV3",
    "mangascale": "2x-MangaScaleV3",
    "mangajanai": "MangaJaNai-2x",
    "mangajanai-2x": "MangaJaNai-2x",
}

_IMG_EXT = {".png", ".jpg", ".jpeg", ".webp", ".avif"}
_FN = None
_FN_LOCK = threading.Lock()
_SECRET = re.compile(
    r"(?i)(authorization\s*:\s*bearer\s+)\S+"
    r"|((?:MODAL_TOKEN_(?:ID|SECRET)|MANGA_UPSCALE_TOKEN|MANGA_PIPELINE_TOKEN)\s*=\s*)\S+"
)


def public_error(exc: BaseException) -> str:
    """Текст ошибки без токенов и без многострочных хвостов."""
    s = str(exc).replace("\r", " ").replace("\n", " ")
    s = _SECRET.sub(lambda m: (m.group(1) or m.group(2) or "") + "…", s)
    return s.strip()[:400] or exc.__class__.__name__


def canonical_model(name: str | None) -> tuple[str, int]:
    """Имя модели сервиса и её родной масштаб. Неизвестное имя — ошибка."""
    raw = str(name or "").strip() or "MangaJaNai-2x"
    mapped = ALIASES.get(raw) or ALIASES.get(raw.lower())
    if mapped:
        raw = mapped
    for canon, scale in MODELS.items():
        if raw == canon or raw.lower() == canon.lower():
            return canon, scale
    known = ", ".join(MODELS)
    raise ValueError(f"облачная модель не известна: {name}. Доступны: {known}")


def cloud_problem() -> str | None:
    """None — пакет modal есть и авторизация, скорее всего, тоже. Секреты не читает."""
    try:
        import modal  # noqa: F401
    except ImportError:
        return "для облачного апскейла нужен пакет modal (pip install modal)"
    if os.environ.get("MODAL_TOKEN_ID") and os.environ.get("MODAL_TOKEN_SECRET"):
        return None
    if (Path.home() / ".modal.toml").is_file():
        return None
    appdata = os.environ.get("APPDATA")
    if appdata and (Path(appdata) / "modal" / "config.toml").is_file():
        return None
    return ("нет авторизации Modal: задайте MODAL_TOKEN_ID и MODAL_TOKEN_SECRET "
            "в окружении (не в config.json) или выполните modal token set")


def modal_function():
    """Функция `upscale_page`. Повторные вызовы не ходят в from_name заново."""
    global _FN
    with _FN_LOCK:
        if _FN is None:
            import modal
            _FN = modal.Function.from_name(APP_NAME, FN_NAME)
        return _FN


def _starmap(fn, args):
    try:
        return fn.starmap(args, return_exceptions=True)
    except TypeError:
        return fn.starmap(args)


def _expect_png(rec: dict, png: bytes, scale: int) -> tuple[int, int]:
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = None
    with Image.open(io.BytesIO(png)) as im:
        got = im.size
    src = rec.get("src_size") or (0, 0)
    out = rec.get("out_size") or (0, 0)
    try:
        src_w, src_h = int(src[0]), int(src[1])
        out_w, out_h = int(out[0]), int(out[1])
        got_scale = int(rec.get("scale") or 0)
    except (TypeError, ValueError, IndexError) as e:
        raise RuntimeError(f"битый ответ облака: {e}") from None
    if got_scale != scale or (out_w, out_h) != (src_w * scale, src_h * scale) or got != (out_w, out_h):
        raise RuntimeError(
            f"размер {got[0]}×{got[1]} / ответ {out_w}×{out_h} "
            f"не равен {src_w}×{src_h} ×{scale}"
        )
    return out_w, out_h


def _write_png(dest: Path, png: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    try:
        tmp.write_bytes(png)
        os_replace(tmp, dest)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def os_replace(src: Path, dest: Path) -> None:
    os.replace(src, dest)


def _call_args(image_bytes: bytes, model: str, filename: str, tile: int | None) -> tuple:
    if tile and int(tile) > 0:
        return (image_bytes, model, filename, int(tile))
    return (image_bytes, model, filename)


def upscale_file(src: Path, dst: Path, model: str, *, tile: int | None = None,
                 caller=None) -> dict:
    """Одна страница. `caller` — подмена функции Modal в тестах (метод remote)."""
    src, dst = Path(src), Path(dst)
    name, scale = canonical_model(model)
    data = src.read_bytes()
    fn = caller or modal_function()
    try:
        rec = fn.remote(*_call_args(data, name, src.name, tile))
    except Exception as e:
        raise RuntimeError(f"облачный апскейл {src.name}: {public_error(e)}") from None
    return _store_record(rec, data, dst, name, scale, tile)


def upscale_directory(src: Path, dst: Path, model: str, *, tile: int | None = None,
                      log=None, cancelled=None, on_count=None, caller=None) -> dict:
    """Все картинки папки одним starmap. Имена файлов на выходе те же.

    Битая страница не отменяет остальные. Если не вышло ни одной — вызывающий
    решает, ошибка это или пустая папка.
    """
    src, dst = Path(src), Path(dst)
    name, scale = canonical_model(model)
    pages = sorted(p for p in src.iterdir() if p.is_file() and p.suffix.lower() in _IMG_EXT)
    dst.mkdir(parents=True, exist_ok=True)
    if not pages:
        return {"ok": 0, "failed": 0, "errors": [], "model": name, "scale": scale}
    args = []
    for p in pages:
        if cancelled and cancelled():
            raise RuntimeError("отменено")
        args.append(_call_args(p.read_bytes(), name, p.name, tile))
    fn = caller or modal_function()
    try:
        stream = _starmap(fn, args)
    except Exception as e:
        raise RuntimeError(f"облачный апскейл: {public_error(e)}") from None
    ok_n = 0
    errors: list[str] = []
    for rec in stream:
        if cancelled and cancelled():
            raise RuntimeError("отменено")
        if isinstance(rec, Exception):
            errors.append(public_error(rec))
            continue
        try:
            filename = str((rec or {}).get("filename") or "")
            png = (rec or {}).get("png")
            if not filename or not isinstance(png, (bytes, bytearray)):
                raise RuntimeError("в ответе нет png")
            out_w, out_h = _expect_png(rec, bytes(png), scale)
            sent = src / Path(filename).name
            from PIL import Image
            Image.MAX_IMAGE_PIXELS = None
            with Image.open(sent) as im:
                sw, sh = im.size
            if (out_w, out_h) != (sw * scale, sh * scale):
                raise RuntimeError(f"размер {out_w}×{out_h} не равен {sw}×{sh} ×{scale}")
            _write_png(dst / Path(filename).name, bytes(png))
        except Exception as e:
            label = ""
            if isinstance(rec, dict) and rec.get("filename"):
                label = str(rec.get("filename")) + ": "
            errors.append(label + public_error(e))
            continue
        ok_n += 1
        if on_count:
            try:
                on_count(ok_n)
            except Exception:
                pass
    if errors and log:
        log("облако, часть страниц не вышла: " + "; ".join(errors[:5]))
    return {"ok": ok_n, "failed": len(errors), "errors": errors[:8], "model": name, "scale": scale}


def _store_record(rec: dict, src_bytes: bytes, dst: Path, model: str, scale: int,
                  tile: int | None) -> dict:
    if isinstance(rec, Exception):
        raise RuntimeError(public_error(rec))
    if not isinstance(rec, dict):
        raise RuntimeError("облако вернуло не объект")
    png = rec.get("png")
    if not isinstance(png, (bytes, bytearray)):
        raise RuntimeError("в ответе нет png")
    png = bytes(png)
    out_w, out_h = _expect_png(rec, png, scale)
    # Сверяем ещё и с файлом, который отправили, а не только с эхом сервиса.
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = None
    with Image.open(io.BytesIO(src_bytes)) as im:
        sw, sh = im.size
    if (out_w, out_h) != (sw * scale, sh * scale):
        raise RuntimeError(f"размер {out_w}×{out_h} не равен {sw}×{sh} ×{scale}")
    _write_png(dst, png)
    return {
        "wall_s": float(rec.get("seconds") or 0),
        "tile": int(tile or 0),
        "backend": "cloud",
        "model": model,
        "scale": scale,
        "gpu": str(rec.get("gpu") or ""),
        "seconds": rec.get("seconds"),
        "stderr": "",
        "returncode": 0,
        "src_size": [sw, sh],
        "out_size": [out_w, out_h],
    }
