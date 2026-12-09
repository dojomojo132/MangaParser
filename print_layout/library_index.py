# -*- coding: utf-8 -*-
"""Быстрый список «Библиотека»: сводка и маленькие обложки на локальном диске.

Замер на этой машине (SSD, не диск пользователя), 24 тайтла × 5 глав × 6 jpeg
и обложка 1400×2000:

- холодный ``chapters_payload``: 0,07 с, 360 обходов папок страниц (по 3 на главу);
- повтор с тёплым кешем страниц: 0,05 с;
- дерево только из library.json, без страниц: 0,003 с.

На HDD каждый обход папки и чтение manifest.json / .source.json / prints.json —
это отдельное позиционирование головки. Список тайтлов от этого не должен
зависеть. Полные страницы и сборки читаются, когда тайтл открывают.

Кеш: ``%LOCALAPPDATA%\\MangaParser\\cache`` (или ``MANGAPARSER_CACHE``,
иначе ``~/.cache/MangaParser``). Файл ``library_index.json`` и
``posters/<id>.jpg`` до 300 px. Если индекс битый — собирается заново,
а если и это не вышло, ответ берётся старым полным путём.
"""
from __future__ import annotations

import json
import os
import threading
import time
import traceback
from pathlib import Path
from urllib.parse import quote

_LOCK = threading.Lock()
_REFRESH = threading.Lock()
_LOOP = {"on": False}
_MAX_THUMB = 300


def cache_dir() -> Path:
    raw = os.environ.get("MANGAPARSER_CACHE")
    if raw:
        return Path(raw)
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return Path(local) / "MangaParser" / "cache"
    return Path.home() / ".cache" / "MangaParser"


def _index_path(root: Path | None = None) -> Path:
    return (root or cache_dir()) / "library_index.json"


def _dirty_path(root: Path | None = None) -> Path:
    return (root or cache_dir()) / "dirty"


def mark_dirty(root: Path | None = None) -> None:
    """Панель создала, переименовала или удалила проект — индекс устарел."""
    p = _dirty_path(root)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("1", encoding="utf-8")
    except OSError:
        pass


def _lib_sig(out_root: Path) -> tuple[int, int] | None:
    from .library import lib_path
    try:
        st = lib_path(out_root).stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _read(root: Path) -> dict | None:
    try:
        data = json.loads(_index_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(data, dict):
        return None
    payload = data.get("payload")
    if not isinstance(payload, dict) or not isinstance(payload.get("tree"), list):
        return None
    return data


def _cover_src(pid: str, out: Path) -> Path | None:
    """Своя обложка тайтла, иначе скачанный poster.jpg."""
    from .library import poster_path
    from .server import _cv_file
    src = _cv_file(pid)
    if src.is_file():
        return src
    src = poster_path(out, pid)
    return src if src.is_file() else None


def _cover_token(src: Path) -> str:
    st = src.stat()
    return "%x.%x" % (st.st_mtime_ns, st.st_size)


def _cover_sig(out: Path, tree: list) -> dict:
    """mtime и размер обложки каждого тайтла. Сверка только в фоне, не на каждом запросе."""
    sig = {}
    for project in tree or []:
        pid = project.get("id")
        if not pid:
            continue
        src = _cover_src(pid, out)
        if src is None:
            sig[pid] = None
            continue
        try:
            st = src.stat()
            sig[pid] = [st.st_mtime_ns, st.st_size]
        except OSError:
            sig[pid] = None
    return sig


def _apply_thumbs(tree: list, out: Path) -> None:
    for project in tree:
        src = _cover_src(project.get("id") or "", out)
        if not src:
            continue
        try:
            project["thumb"] = "/lcache/poster/%s.jpg?v=%s" % (quote(project["id"]), _cover_token(src))
        except OSError:
            pass


def _dirty_stamp(root: Path) -> int | None:
    p = _dirty_path(root)
    try:
        return p.stat().st_mtime_ns if p.is_file() else None
    except OSError:
        return None


def _clear_dirty(root: Path, stamp: int | None) -> None:
    """Снять флаг, только если за время сборки панель не пометила индекс снова."""
    if stamp is None or _dirty_stamp(root) != stamp:
        return
    try:
        _dirty_path(root).unlink()
    except OSError:
        pass


def _write(root: Path, payload: dict, cheap: str, sig: tuple[int, int] | None, covers: dict | None = None) -> None:
    root.mkdir(parents=True, exist_ok=True)
    body = {"sig": list(sig) if sig else None, "cheap_rev": cheap,
            "covers": covers if covers is not None else {}, "payload": payload}
    tmp = root / "library_index.json.tmp"
    tmp.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    tmp.replace(_index_path(root))


def _stub_info(lib: dict, name: str) -> dict:
    kind = "bundle" if name in (lib.get("bundles") or {}) else "chapter"
    return {"pages": 0, "built": False, "status": "downloaded", "sheets": 0, "thumb": "",
            "source": {"site": "", "url": None, "title": ""}, "kind": kind,
            "psess": {"st": "none", "pct": 0}, "reading_flag": None}


def build_light(inp: Path, out: Path) -> dict:
    """Сводка для плиток библиотеки. Страницы глав и manifest не читаются."""
    from . import library
    from .server import _cv_decorate
    lib = library.load(out)
    library._OUT_FOR_POSTERS[:] = [out]

    def info(name):
        return _stub_info(lib, name)

    tree = library.tree(lib, info)
    _apply_thumbs(tree, out)
    try:
        _cv_decorate(tree)
    except Exception:  # noqa: BLE001
        traceback.print_exc()
    printers = []
    saved = None
    try:
        from .server import printers as list_printers
        printers = list_printers()
    except Exception:  # noqa: BLE001
        printers = []
    try:
        from .duplex import settings as print_settings
        saved = (print_settings().get("printer") or None)
    except Exception:  # noqa: BLE001
        saved = None
    auth_rows, reqs = [], []
    try:
        from .server import auth_list, requests_payload
        auth_rows = auth_list()
        reqs = requests_payload()
    except Exception:  # noqa: BLE001
        pass
    try:
        from .server import CFG
        dry = bool(CFG.get("force_dry"))
    except Exception:  # noqa: BLE001
        dry = False
    return {"input": str(inp), "out": str(out), "force_dry": dry,
            "printers": printers, "saved_printer": saved,
            "tree": tree, "folders": library.folders_view(lib),
            "requests": reqs, "auth": auth_rows, "library_cache": True}


def poster_file(pid: str, out: Path, root: Path | None = None) -> Path | None:
    """Маленькая обложка. Если файл старше исходника — пересобрать. Нет исходника — None."""
    if not pid or any(x in pid for x in ("/", "\\", "..")):
        return None
    src = _cover_src(pid, out)
    if src is None:
        return None
    root = root or cache_dir()
    dest = root / "posters" / (pid + ".jpg")
    sig_path = dest.with_suffix(".sig")
    try:
        st = src.stat()
    except OSError:
        return None
    sig = "%s:%s" % (st.st_mtime_ns, st.st_size)
    try:
        if dest.is_file() and sig_path.is_file() and sig_path.read_text(encoding="utf-8") == sig:
            return dest
    except OSError:
        pass
    try:
        from PIL import Image
        dest.parent.mkdir(parents=True, exist_ok=True)
        with Image.open(src) as im:
            im = im.convert("RGB")
            im.thumbnail((_MAX_THUMB, _MAX_THUMB))
            im.save(dest, "JPEG", quality=80)
        sig_path.write_text(sig, encoding="utf-8")
    except Exception:  # noqa: BLE001
        return dest if dest.is_file() else None
    return dest


def _fresh(data: dict, out: Path, root: Path) -> bool:
    if _dirty_path(root).is_file():
        return False
    sig = _lib_sig(out)
    stored = data.get("sig")
    if not sig or not isinstance(stored, list) or len(stored) != 2:
        return False
    return [sig[0], sig[1]] == stored


def serve(schedule: bool = False) -> dict:
    """Ответ /api/chapters. Готовый индекс отдаётся сразу, даже если он устарел."""
    from .server import CFG
    root = cache_dir()
    out = Path(CFG["out"])
    data = _read(root)
    if data is not None:
        if schedule and not _fresh(data, out, root):
            kick()
        payload = data["payload"]
        payload["library_cache"] = True
        return payload
    try:
        stamp = _dirty_stamp(root)
        payload = build_light(Path(CFG["input"]), out)
        _write(root, payload, "", _lib_sig(out), _cover_sig(out, payload.get("tree") or []))
        _clear_dirty(root, stamp)
    except Exception as e:  # noqa: BLE001
        print("[library-index] сводка не собралась, отдаю полный список:", e, flush=True)
        from .server import _chapters_payload
        return _chapters_payload()
    if schedule:
        kick()
    return payload


def refresh_if_needed() -> bool:
    """Фон: сверка глав, если на диске что-то изменилось, и пересборка сводки."""
    from . import library
    from .server import CFG
    root = cache_dir()
    inp, out = Path(CFG["input"]), Path(CFG["out"])
    if not _REFRESH.acquire(blocking=False):
        return False
    try:
        stamp = _dirty_stamp(root)
        data = _read(root)
        try:
            rev = library.cheap_rev(inp, out)
        except Exception:  # noqa: BLE001
            rev = ""
        dirty = _dirty_path(root).is_file()
        sig = _lib_sig(out)
        stored_sig = (data or {}).get("sig")
        sig_same = isinstance(stored_sig, list) and sig is not None and stored_sig == [sig[0], sig[1]]
        rev_same = bool(data) and data.get("cheap_rev") == rev and rev != ""
        tree = ((data or {}).get("payload") or {}).get("tree") or []
        covers = _cover_sig(out, tree)
        covers_same = bool(data) and data.get("covers") == covers
        if data and sig_same and rev_same and covers_same and not dirty:
            return False
        if not rev_same:
            try:
                library.sync(inp, out)
            except Exception:  # noqa: BLE001
                traceback.print_exc()
        payload = build_light(inp, out)
        fresh_rev = library.cheap_rev(inp, out)
        _write(root, payload, fresh_rev, _lib_sig(out), _cover_sig(out, payload.get("tree") or []))
        _clear_dirty(root, stamp)
        return True
    finally:
        _REFRESH.release()


def kick() -> None:
    if not _REFRESH.acquire(blocking=False):
        return
    _REFRESH.release()

    def job():
        try:
            refresh_if_needed()
        except Exception:  # noqa: BLE001
            traceback.print_exc()

    threading.Thread(target=job, name="library-index", daemon=True).start()


def ensure_loop() -> None:
    with _LOCK:
        if _LOOP["on"]:
            return
        _LOOP["on"] = True

    def loop():
        while True:
            time.sleep(8)
            try:
                refresh_if_needed()
            except Exception:  # noqa: BLE001
                traceback.print_exc()

    threading.Thread(target=loop, name="library-index-loop", daemon=True).start()


def rev_token() -> str:
    """Отпечаток для опроса UI: mtime индекса на локальном диске, без обхода загрузок."""
    p = _index_path()
    try:
        st = p.stat()
    except OSError:
        return "0"
    return "%x.%x" % (st.st_mtime_ns, st.st_size)


def title_detail(pid: str) -> dict:
    """Главы одного тайтла: страницы, миниатюры, сборка. Остальные тайтлы не читаются с диска."""
    from . import library
    from .server import CFG, _cv_decorate, chapter_info, psess_of
    out = Path(CFG["out"])
    lib = library.load(out)
    if pid not in (lib.get("projects") or {}):
        raise KeyError("нет проекта")
    shown = library.visible_names(lib)
    heavy: dict = {}
    for name, chapter in (lib.get("chapters") or {}).items():
        if chapter.get("project") != pid or name not in shown or chapter.get("hidden"):
            continue
        folder = Path(CFG["input"]) / name
        if folder.is_dir():
            heavy[name] = chapter_info(folder, lib=lib)
    for bid, rec in (lib.get("bundles") or {}).items():
        if rec.get("project") == pid:
            heavy[bid] = chapter_info(rec, lib=lib)
    library._OUT_FOR_POSTERS[:] = [out]

    def info(name):
        if name not in heavy:
            return _stub_info(lib, name)
        ci = heavy[name]
        row = {k: ci.get(k) for k in ("pages", "built", "status", "sheets", "thumb", "source", "kind")}
        row["reading_flag"] = ci.get("reading_flag") or (ci.get("draft") or {}).get("reading_flag")
        where = out / name if name in (lib.get("bundles") or {}) else Path(CFG["input"]) / name
        row["psess"] = psess_of(where)
        return row

    nodes = [p for p in library.tree(lib, info) if p["id"] == pid]
    if not nodes:
        raise KeyError("нет проекта")
    try:
        _cv_decorate(nodes)
    except Exception:  # noqa: BLE001
        traceback.print_exc()
    _apply_thumbs(nodes, out)
    return {"ok": True, "project": nodes[0]}
