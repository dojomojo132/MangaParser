"""Атомарная запись JSON и несколько последних целых копий.

Обрыв на USB режет файл посередине. Пишем во временный файл рядом и подменяем.
Битый оригинал не стираем: копия лежит рядом, в работу поднимается последняя целая.
"""
from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

BACKUP_KEEP = 5
BLOCKED: set[str] = set()


def _read_text(path: Path) -> str:
    try:
        from .fscache import read_text
        text = read_text(path)
        if isinstance(text, str):
            return text
    except ImportError:
        pass
    return Path(path).read_text(encoding="utf-8-sig")


def _invalidate(path: Path) -> None:
    try:
        from .fscache import invalidate
        invalidate(path)
    except ImportError:
        pass


def atomic_write_text(path: Path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def keep_broken(path: Path) -> Path | None:
    """Копия битых байтов рядом. Сам файл не удаляется."""
    path = Path(path)
    if not path.is_file():
        return None
    stamp = time.strftime("%Y%m%d%H%M%S")
    dest = path.with_name(f"{path.name}.broken-{stamp}")
    n = 0
    while dest.exists():
        n += 1
        dest = path.with_name(f"{path.name}.broken-{stamp}-{n}")
    try:
        shutil.copy2(path, dest)
    except OSError:
        return None
    return dest


def _valid_json(path: Path):
    try:
        return json.loads(_read_text(path))
    except (OSError, ValueError, UnicodeError):
        return None


def rotate_backups(path: Path, keep: int = BACKUP_KEEP) -> None:
    """Сдвинуть bak.1…bak.N. Текущий файл копируется в bak.1, только если он целый JSON."""
    path = Path(path)
    if not path.is_file() or _valid_json(path) is None:
        return
    keep = max(1, int(keep))
    parent, name = path.parent, path.name
    oldest = parent / f"{name}.bak.{keep}"
    if oldest.exists():
        try:
            oldest.unlink()
        except OSError:
            pass
    for i in range(keep - 1, 0, -1):
        src = parent / f"{name}.bak.{i}"
        dst = parent / f"{name}.bak.{i + 1}"
        if not src.exists():
            continue
        try:
            if dst.exists():
                dst.unlink()
            os.replace(src, dst)
        except OSError:
            continue
    try:
        shutil.copy2(path, parent / f"{name}.bak.1")
    except OSError:
        pass


def _newest_backup(path: Path, keep: int = BACKUP_KEEP):
    path = Path(path)
    for i in range(1, max(1, int(keep)) + 1):
        data = _valid_json(path.with_name(f"{path.name}.bak.{i}"))
        if data is not None:
            return data
    return None


def write_json(path: Path, obj, *, backups: bool = True, keep: int = BACKUP_KEEP) -> None:
    path = Path(path)
    if backups:
        rotate_backups(path, keep)
    atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=1) + "\n")
    _invalidate(path)
    BLOCKED.discard(str(path))


def read_resilient(path: Path, *, keep: int = BACKUP_KEEP) -> tuple[object | None, str, bool]:
    """(данные, предупреждение, запрет перезаписи).

    Запрет — битый файл и ни одной целой копии: вызывающий код не должен писать пустое поверх.
    """
    path = Path(path)
    if not path.is_file():
        BLOCKED.discard(str(path))
        return None, "", False
    data = _valid_json(path)
    if data is not None:
        BLOCKED.discard(str(path))
        return data, "", False
    broken = keep_broken(path)
    restored = _newest_backup(path, keep)
    if restored is not None:
        atomic_write_text(path, json.dumps(restored, ensure_ascii=False, indent=1) + "\n")
        _invalidate(path)
        BLOCKED.discard(str(path))
        extra = f" Копия битого файла: {broken.name}." if broken else ""
        return restored, f"Файл {path.name} повреждён. Поднята последняя целая копия.{extra}", False
    BLOCKED.add(str(path))
    extra = f" Копия: {broken.name}." if broken else ""
    return None, (
        f"Файл {path.name} повреждён, целой копии нет. Битый файл не затираю.{extra}"
    ), True
