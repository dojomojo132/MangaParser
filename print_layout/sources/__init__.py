"""Реестр адаптеров с автообнаружением и горячей подгрузкой.

Один сайт = один файл sources/<site>.py с классом-наследником Adapter и непустым `domains`.
Файлы, начинающиеся с «_» (например _template.py), а также base.py и download.py не регистрируются.
Новый файл подхватывается без перезапуска сервера: get_adapter() при промахе вызывает reload_adapters(),
изменённые файлы (по mtime) перечитываются. См. ADAPTERS.md.
"""
from __future__ import annotations

import importlib
import inspect
import pkgutil
import sys
import threading
import traceback
from pathlib import Path

from .base import (Adapter, AuthRequired, ChapterMeta, NeedChapter, NotManga, PageRef, PaidChapter, SourceError,
                   UnsupportedSite, normalize_url, url_domain)

SKIP = {"base", "download"}
HERE = Path(__file__).resolve().parent
ADAPTERS: list[Adapter] = []
LOAD_ERRORS: dict = {}       # модуль -> текст ошибки импорта (битый новый адаптер не роняет остальные)
_MTIMES: dict = {}
_LOCK = threading.Lock()


def _classes(module) -> list[type]:
    return [cls for _, cls in inspect.getmembers(module, inspect.isclass)
            if issubclass(cls, Adapter) and cls is not Adapter and cls.__module__ == module.__name__ and cls.domains]


def reload_adapters() -> list[str]:
    """Пересканировать sources/: импортировать новые модули, перечитать изменённые. -> имена новых/обновлённых."""
    changed = []
    with _LOCK:
        importlib.invalidate_caches()
        found: list[Adapter] = []
        for mod in sorted(pkgutil.iter_modules([str(HERE)]), key=lambda m: m.name):
            if mod.name.startswith("_") or mod.name in SKIP:
                continue
            f = HERE / f"{mod.name}.py"
            mt = f.stat().st_mtime if f.is_file() else 0
            full = f"{__name__}.{mod.name}"
            try:
                if full in sys.modules and _MTIMES.get(mod.name) == mt:
                    module = sys.modules[full]
                elif full in sys.modules:
                    module = importlib.reload(sys.modules[full])
                    changed.append(mod.name)
                else:
                    module = importlib.import_module(full)
                    if _MTIMES:  # не первый проход — значит новый файл
                        changed.append(mod.name)
                _MTIMES[mod.name] = mt
                LOAD_ERRORS.pop(mod.name, None)
            except Exception as e:  # noqa: BLE001
                LOAD_ERRORS[mod.name] = f"{type(e).__name__}: {e}"
                traceback.print_exc()
                _MTIMES[mod.name] = mt
                old = [a for a in ADAPTERS if type(a).__module__ == full]
                found += old  # оставляем прежнюю рабочую версию, если была
                continue
            old = {type(a).__qualname__: a for a in ADAPTERS if type(a).__module__ == full}
            for cls in _classes(module):
                inst = old.get(cls.__qualname__)
                found.append(inst if inst is not None and type(inst) is cls else cls())
        ADAPTERS[:] = found
    return changed


reload_adapters()


def supported_domains() -> list[str]:
    return [d for a in ADAPTERS for d in a.domains]


def find_adapter(url: str) -> Adapter | None:
    url = normalize_url(url)
    for a in ADAPTERS:
        if a.match(url):
            return a
    return None


def get_adapter(url: str) -> Adapter:
    a = find_adapter(url)
    if a is None and reload_adapters():  # мог появиться новый адаптер — без перезапуска
        a = find_adapter(url)
    if a is not None:
        return a
    domain = url_domain(url) or str(url)
    e = UnsupportedSite(f"Сайт {domain} пока не поддерживается. Поддерживаются: " + ", ".join(supported_domains()))
    e.domain = domain
    raise e


__all__ = ["ADAPTERS", "get_adapter", "find_adapter", "reload_adapters", "supported_domains", "Adapter",
           "ChapterMeta", "PageRef", "SourceError", "NeedChapter", "NotManga", "PaidChapter", "AuthRequired",
           "UnsupportedSite", "normalize_url", "url_domain", "LOAD_ERRORS"]
