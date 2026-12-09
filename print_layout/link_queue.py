# -*- coding: utf-8 -*-
"""Очередь ссылок для «Нового проекта».

Файл link_queue.json лежит рядом с queue.json (каталог состояния панели), не в config.json и не в auth/.
Обработка вызывает тот же разбор ссылки и создание проекта, что кнопка «Новый проект».
"""
import json
import threading
import time
import uuid
from pathlib import Path

from .library import url_key
from .sources.base import normalize_url

_LOCK = threading.Lock()
_OPEN = ("queued", "running", "done")


def queue_path(state_dir) -> Path:
    return Path(state_dir) / "link_queue.json"


def extension_may_add(origin: str, host: str) -> bool:
    """Расширение Firefox может только добавить ссылку, и только на localhost."""
    if not str(origin or "").startswith("moz-extension://"):
        return False
    return _host_name(host) in ("127.0.0.1", "localhost", "::1")


def _host_name(host: str) -> str:
    host = str(host or "").strip().lower()
    if host.startswith("["):
        end = host.find("]")
        return host[1:end] if end > 1 else ""
    return host.split(":", 1)[0]


def _load(path: Path) -> dict:
    if not path.is_file():
        return {"items": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"items": []}
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return {"items": []}
    return data


def _save(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def _pub(it: dict) -> dict:
    return {k: it.get(k) for k in ("id", "url", "title", "status", "error", "project_id", "exists", "added_at")}


def _canon(raw: str) -> tuple[str, str]:
    url = normalize_url(raw) or str(raw or "").strip()
    key = url_key(url) or url.lower()
    return url, key


def add_url(path, raw: str) -> dict:
    raw = str(raw or "").strip()
    if not raw:
        raise ValueError("вставьте ссылку")
    url, key = _canon(raw)
    path = Path(path)
    with _LOCK:
        data = _load(path)
        for it in data["items"]:
            if it.get("key") != key:
                continue
            if it.get("status") in _OPEN:
                return {"ok": True, "deduped": True, "item": _pub(it), "items": [_pub(x) for x in data["items"]]}
            if it.get("status") == "error":
                it.update(status="queued", error="", url=url, exists=False, project_id="")
                _save(path, data)
                return {"ok": True, "deduped": True, "requeued": True, "item": _pub(it),
                        "items": [_pub(x) for x in data["items"]]}
        item = {"id": uuid.uuid4().hex[:10], "url": url, "key": key, "title": "", "status": "queued",
                "error": "", "project_id": "", "exists": False,
                "added_at": time.strftime("%Y-%m-%d %H:%M:%S")}
        data["items"].append(item)
        _save(path, data)
        return {"ok": True, "deduped": False, "item": _pub(item), "items": [_pub(x) for x in data["items"]]}


def list_items(path) -> dict:
    with _LOCK:
        data = _load(Path(path))
    return {"ok": True, "items": [_pub(x) for x in data["items"]]}


def remove_item(path, item_id: str) -> dict:
    item_id = str(item_id or "").strip()
    if not item_id:
        raise ValueError("нет id")
    path = Path(path)
    with _LOCK:
        data = _load(path)
        found = next((x for x in data["items"] if x.get("id") == item_id), None)
        if not found:
            raise ValueError("нет такой ссылки в очереди")
        if found.get("status") == "running":
            raise ValueError("эта ссылка сейчас обрабатывается")
        data["items"] = [x for x in data["items"] if x.get("id") != item_id]
        _save(path, data)
    return {"ok": True, "items": [_pub(x) for x in data["items"]]}


def has_queued(path) -> bool:
    with _LOCK:
        data = _load(Path(path))
    return any(x.get("status") == "queued" for x in data["items"])


def requeue_running(path) -> None:
    """После обрыва обработки вернуть «идёт» обратно в очередь."""
    path = Path(path)
    with _LOCK:
        data = _load(path)
        changed = False
        for it in data["items"]:
            if it.get("status") == "running":
                it["status"] = "queued"
                changed = True
        if changed:
            _save(path, data)


def _claim(path: Path):
    with _LOCK:
        data = _load(path)
        for it in data["items"]:
            if it.get("status") == "queued":
                it["status"] = "running"
                it["error"] = ""
                _save(path, data)
                return dict(it)
    return None


def _finish(path: Path, item_id: str, **fields) -> None:
    with _LOCK:
        data = _load(path)
        for it in data["items"]:
            if it.get("id") == item_id:
                it.update(fields)
                break
        _save(path, data)


def process_pending(path, create) -> dict:
    """По очереди вызвать create(url) — тот же разбор, что «Новый проект». create можно подменить в тесте."""
    path = Path(path)
    results = []
    while True:
        item = _claim(path)
        if not item:
            break
        try:
            got = create(item["url"])
        except Exception as e:  # noqa: BLE001 — ошибка одной ссылки не останавливает очередь
            msg = str(e) or type(e).__name__
            _finish(path, item["id"], status="error", error=msg)
            results.append({"id": item["id"], "ok": False, "error": msg})
            continue
        if not isinstance(got, dict) or not got.get("ok"):
            msg = ""
            if isinstance(got, dict):
                msg = got.get("message") or got.get("error") or ""
            msg = str(msg or "не удалось создать проект")
            _finish(path, item["id"], status="error", error=msg)
            results.append({"id": item["id"], "ok": False, "error": msg})
            continue
        title = str(got.get("title") or "")
        _finish(path, item["id"], status="done", error="", title=title,
                project_id=str(got.get("id") or ""), exists=bool(got.get("exists")))
        results.append({"id": item["id"], "ok": True, "title": title, "exists": bool(got.get("exists"))})
    return {"ok": True, "processed": len(results), "results": results}
