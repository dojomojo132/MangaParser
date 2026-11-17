"""Скорость скачивания по сайту.

calm — как раньше: одна глава, страницы по одной, с паузой сайта.
chapters — две главы этого сайта одновременно, страницы внутри главы по-прежнему по одной.
pages — три картинки одной главы одновременно.

Хранится в настройках очереди (site_pace). 429 и блокировка сетью возвращают сайт на calm
и оставляют пометку. Ошибка входа режим не меняет.
"""
from __future__ import annotations

import json
import queue
import re
import threading
import time

MODES = ("calm", "chapters", "pages")
CHAPTER_SLOTS = 2
PAGE_SLOTS = 3
LABEL = {"calm": "как сейчас", "chapters": "2 главы сразу", "pages": "3 страницы сразу"}

_BLOCK = re.compile(r"ddos-guard|geoblocked|geo-?block|геоблок|too many requests|rate limit", re.I)
_TEXT_BLOCK = re.compile(r"ddos-guard|geoblocked|гео-?блок|геоблок|too many requests|\b429\b", re.I)

_guard = threading.RLock()
_getter = None
_saver = None


def bind_settings(getter, saver) -> None:
    """getter() -> dict настроек очереди, saver() сохраняет его. None — читать файл очереди."""
    global _getter, _saver, _guard
    _getter = getter
    _saver = saver
    _guard = threading.RLock()


def bind_queue(q) -> None:
    """Живая очередь панели: тот же dict, что пишет /api/queue/settings."""
    global _getter, _saver, _guard
    _getter = lambda: q.data["settings"]
    _saver = q.save
    _guard = q.lock


def _queue_path():
    from .__main__ import DEFAULT_OUT
    return DEFAULT_OUT.parent / "queue.json"


def _file_data() -> dict:
    path = _queue_path()
    data = {}
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("version", 1)
    settings = data.setdefault("settings", {})
    if not isinstance(settings, dict):
        settings = {}
        data["settings"] = settings
    settings.setdefault("site_pace", {})
    settings.setdefault("site_pace_notes", {})
    return data


def _settings() -> dict:
    if _getter is not None:
        settings = _getter() or {}
        settings.setdefault("site_pace", {})
        settings.setdefault("site_pace_notes", {})
        return settings
    return _file_data()["settings"]


def _persist_file(data: dict) -> None:
    path = _queue_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def domain_for(site: str) -> str:
    """Имя адаптера или домен -> основной домен, под которым лежит настройка."""
    from .sources import ADAPTERS
    key = (site or "").strip().lower()
    for adapter in ADAPTERS:
        names = {adapter.name.lower(), *(d.lower() for d in adapter.domains)}
        if key in names and adapter.domains:
            return adapter.domains[0]
    return site


def account_site(site: str) -> bool:
    """Сайт качается cookie или токеном аккаунта. Второй адрес ему не подходит: сессия привязана к вам."""
    from .sources import ADAPTERS
    key = (site or "").strip().lower()
    for adapter in ADAPTERS:
        names = {adapter.name.lower(), *(d.lower() for d in adapter.domains)}
        if key in names:
            return bool(getattr(adapter, "needs_account", False))
    return False


def mode_for(site: str) -> str:
    if account_site(site):
        return "calm"
    domain = domain_for(site)
    with _guard:
        mode = (_settings().get("site_pace") or {}).get(domain, "calm")
    return mode if mode in MODES else "calm"


def chapter_slots(site: str) -> int:
    return CHAPTER_SLOTS if mode_for(site) == "chapters" else 1


def page_slots(site: str) -> int:
    return PAGE_SLOTS if mode_for(site) == "pages" else 1


def is_rate_block(status: int, body: bytes | str = b"") -> bool:
    """429 — ограничение частоты. 403 — только если в теле явная блокировка сети, не страница входа."""
    if status == 429:
        return True
    if status != 403:
        return False
    if isinstance(body, str):
        text = body[:8000]
    else:
        text = bytes(body or b"")[:8000].decode("utf-8", "replace")
    return bool(_BLOCK.search(text))


def looks_blocked(text: str) -> bool:
    return bool(_TEXT_BLOCK.search(text or ""))


def validate_site_pace(raw: dict) -> dict:
    from .sources import ADAPTERS
    allowed = {a.domains[0] for a in ADAPTERS if a.domains}
    cleaned = {}
    for domain, mode in (raw or {}).items():
        if domain not in allowed:
            continue
        if mode not in MODES:
            raise ValueError(f"неизвестный режим скорости для {domain}: {mode}")
        cleaned[domain] = "calm" if account_site(domain) else mode
    return cleaned


def apply_site_pace(settings: dict, raw: dict) -> None:
    cleaned = validate_site_pace(raw)
    pace = settings.setdefault("site_pace", {})
    notes = settings.setdefault("site_pace_notes", {})
    for domain, mode in cleaned.items():
        pace[domain] = mode
        notes.pop(domain, None)


def note_blocked(site: str, status: int) -> None:
    """Быстрый режим этого сайта больше не используем. Повторный 429 уже на calm пометку не затирает."""
    domain = domain_for(site)
    with _guard:
        if _getter is not None:
            settings = _settings()
            if not _demote(settings, domain, status):
                return
            if _saver is not None:
                _saver()
            return
        data = _file_data()
        if not _demote(data["settings"], domain, status):
            return
        _persist_file(data)


def _demote(settings: dict, domain: str, status: int) -> bool:
    pace = settings.setdefault("site_pace", {})
    mode = pace.get(domain, "calm")
    if mode not in ("chapters", "pages"):
        return False
    pace[domain] = "calm"
    settings.setdefault("site_pace_notes", {})[domain] = {
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "status": int(status),
        "mode": mode,
        "message": f"сайт ответил {int(status)} в режиме «{LABEL[mode]}» — снова «как сейчас»",
    }
    return True


def observe_http(site: str, status: int, body: bytes | str = b"") -> None:
    if is_rate_block(status, body):
        note_blocked(site, 429 if status == 429 else 403)


def catalog(settings: dict | None = None) -> list[dict]:
    """Строки для страницы очереди: каждый адаптер и его режим."""
    from .sources import ADAPTERS
    if settings is None:
        with _guard:
            settings = _settings()
    saved = settings.get("site_pace") or {}
    notes = settings.get("site_pace_notes") or {}
    rows = []
    seen = set()
    for adapter in ADAPTERS:
        if not adapter.domains:
            continue
        domain = adapter.domains[0]
        if domain in seen:
            continue
        seen.add(domain)
        account = bool(getattr(adapter, "needs_account", False))
        mode = "calm" if account else saved.get(domain, "calm")
        if mode not in MODES:
            mode = "calm"
        rows.append({"domain": domain, "label": domain, "mode": mode, "account": account,
                     "note": None if account else notes.get(domain)})
    rows.sort(key=lambda row: row["domain"])
    return rows


def run_limited(items, fn, slots: int) -> None:
    """Вызвать fn(item) для каждого элемента, одновременно не больше slots. fn идёт по порядку при slots=1."""
    items = list(items)
    slots = max(1, int(slots or 1))
    if slots == 1 or len(items) <= 1:
        for item in items:
            fn(item)
        return
    pending: queue.Queue = queue.Queue()
    for item in items:
        pending.put(item)
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker() -> None:
        while True:
            with lock:
                if errors:
                    return
            try:
                item = pending.get_nowait()
            except queue.Empty:
                return
            try:
                fn(item)
            except BaseException as exc:  # noqa: BLE001 — пауза очереди это BaseException, её надо пробросить
                with lock:
                    errors.append(exc)
                return

    threads = [threading.Thread(target=worker, name="pace") for _ in range(min(slots, len(items)))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if errors:
        raise errors[0]
