"""Чтение маленьких JSON по mtime.

Повторный разбор не открывает файл, пока не изменились mtime и размер.
Каждый вызов json.loads даёт новый объект: вызывающий код может его менять.
"""
from __future__ import annotations

import contextvars
import json
import os
import stat
import threading
from pathlib import Path

_LOCK = threading.Lock()
_TEXT: dict[str, tuple[int, int, str]] = {}
_MAX = 20000
# На время одного запроса повторный stat того же пути не нужен: файл за это время не меняется.
_BATCH: contextvars.ContextVar = contextvars.ContextVar("mp_fs_batch", default=None)


def _key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


class batch:
    """Один проход по библиотеке: stat каждого пути один раз."""

    def __enter__(self):
        self._tok = _BATCH.set({})
        return self

    def __exit__(self, *exc):
        _BATCH.reset(self._tok)
        return False


def cached_stat(path: Path):
    """os.stat или None. Внутри batch() повтор того же пути не ходит на диск."""
    p = Path(path)
    key = _key(p)
    memo = _BATCH.get()
    if memo is not None and key in memo:
        return memo[key]
    try:
        st = p.stat()
    except OSError:
        st = None
    if memo is not None:
        memo[key] = st
    return st


def invalidate(path: Path) -> None:
    """Файл только что перезаписан — забыть и текст, и stat этого запроса."""
    key = _key(Path(path))
    memo = _BATCH.get()
    if memo is not None:
        memo.pop(key, None)
    with _LOCK:
        _TEXT.pop(key, None)


def read_text(path: Path) -> str | None:
    """Текст файла или None, если его нет или это не обычный файл."""
    p = Path(path)
    st = cached_stat(p)
    if st is None or not stat.S_ISREG(st.st_mode):
        return None
    key = _key(p)
    with _LOCK:
        hit = _TEXT.get(key)
        if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
            return hit[2]
    try:
        # utf-8-sig: файл с BOM (блокнот Windows) — целый JSON, не «битый».
        text = p.read_text(encoding="utf-8-sig")
    except OSError:
        return None
    try:
        st2 = p.stat()
    except OSError:
        return text
    if st2.st_mtime_ns == st.st_mtime_ns and st2.st_size == st.st_size:
        with _LOCK:
            if len(_TEXT) >= _MAX:
                _TEXT.clear()
            _TEXT[key] = (st.st_mtime_ns, st.st_size, text)
    return text


def read_json(path: Path):
    """Разобранный JSON, либо None если файла нет или он не JSON."""
    text = read_text(path)
    if text is None:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def clear() -> None:
    with _LOCK:
        _TEXT.clear()
