"""Очередь заявок «нужен адаптер для нового сайта»: print_layout/site_requests.json (+ вебхук боту).

Запись:
  {"id": "sr-20261019-031500-mangadex-org", "url": "https://mangadex.org/chapter/…", "domain": "mangadex.org",
   "urls": ["…все ссылки, с которыми приходили…"], "created_at": "2026-10-19T03:15:00+03:00",
   "updated_at": "…", "status": "new" | "adapter_found" | "in_progress" | "done" | "failed", "message": "…",
   "adapter": "mangadex" (когда done), "webhook": {"sent": true, "http_status": 200, "error": null, "at": "…"}}

refresh() НЕ закрывает заявки: если для заявки new появился файл адаптера в sources/, она получает
промежуточный статус adapter_found («адаптер найден, ждёт проверки»); пропал файл — снова new.
Заявки in_progress / done / failed refresh() не трогает (для in_progress только пишет load_error).
done / failed ставит только бот явной командой после проверки адаптера:
  python -m print_layout.site_requests set <id|домен> in_progress|done|failed|new [--message "…"]
  python -m print_layout.site_requests list
  python -m print_layout.site_requests resend <id|домен>        (повторить POST на вебхук)

Вебхук: print_layout/config.json -> "bot_webhook_url" (пусто = не слать). Формат POST — см. payload().
"""
from __future__ import annotations

import argparse
import json
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
QUEUE = HERE / "site_requests.json"
CONFIG = HERE / "config.json"
DEFAULT_CONFIG = {"bot_webhook_url": "", "bot_webhook_timeout_s": 15}
STATUSES = ("new", "adapter_found", "in_progress", "done", "failed")
OPEN = ("new", "adapter_found", "in_progress", "failed")  # заявка по домену ещё не закрыта
_LOCK = threading.RLock()


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG.is_file():
        try:
            cfg.update(json.loads(CONFIG.read_text(encoding="utf-8-sig")) or {})
        except ValueError:
            pass
    else:
        CONFIG.write_text(json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=1), encoding="utf-8")
    return cfg


def load() -> list[dict]:
    if not QUEUE.is_file():
        return []
    try:
        return json.loads(QUEUE.read_text(encoding="utf-8")) or []
    except ValueError:
        return []


def _save(items: list[dict]) -> None:
    tmp = QUEUE.with_name(QUEUE.name + ".part")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(QUEUE)


def _find(items, key: str):
    key = (key or "").lower()
    for it in reversed(items):
        if it["id"] == key or it["domain"] == key:
            return it
    return None


def add(url: str, domain: str, error: str = "", notify_now: bool = True, background: bool = True) -> dict:
    """Новая заявка (или та же открытая по домену — дописываем ссылку). Шлёт вебхук, если настроен."""
    with _LOCK:
        items = load()
        open_ = next((it for it in reversed(items) if it["domain"] == domain and it["status"] in OPEN), None)
        if open_:
            if url not in open_["urls"]:
                open_["urls"].append(url)
            if open_["status"] == "failed":
                open_["status"] = "new"
            open_["updated_at"] = now_iso()
            open_["repeats"] = open_.get("repeats", 0) + 1
            rec, fresh = open_, False
        else:
            rec = {"id": f"sr-{time.strftime('%Y%m%d-%H%M%S')}-{re.sub(r'[^a-z0-9]+', '-', domain)[:40]}",
                   "url": url, "domain": domain, "urls": [url], "created_at": now_iso(), "updated_at": now_iso(),
                   "status": "new", "message": error, "adapter": None, "webhook": None, "repeats": 0}
            items.append(rec)
            fresh = True
        _save(items)
    rec = dict(rec, fresh=fresh)
    if notify_now and (fresh or not (rec.get("webhook") or {}).get("sent")):
        if background:
            threading.Thread(target=notify, args=(rec["id"],), daemon=True).start()
        else:
            notify(rec["id"])
    return rec


def set_status(key: str, status: str, message: str | None = None, adapter: str | None = None) -> dict:
    if status not in STATUSES:
        raise ValueError(f"статус: {', '.join(STATUSES)}")
    with _LOCK:
        items = load()
        it = _find(items, key)
        if not it:
            raise KeyError(f"нет заявки {key}")
        it["status"] = status
        it["updated_at"] = now_iso()
        if message is not None:
            it["message"] = message
        if adapter:
            it["adapter"] = adapter
        if status == "done":
            it["done_at"] = it["updated_at"]
        _save(items)
        return it


def refresh() -> list[dict]:
    """Перечитать sources/ (горячая подгрузка). Заявки НЕ закрывает: new -> adapter_found, если файл адаптера
    для домена появился (adapter_found -> new, если пропал). in_progress/done/failed не меняет — их закрывает
    только явный `site_requests set <id> done|failed` после проверки адаптера."""
    from .sources import find_adapter, reload_adapters, LOAD_ERRORS
    items = load()
    pending = [it for it in items if it["status"] in ("new", "adapter_found", "in_progress")]
    if not pending:
        return items
    reload_adapters()
    changed = False
    with _LOCK:
        items = load()
        for it in items:
            st = it["status"]
            if st not in ("new", "adapter_found", "in_progress"):
                continue
            if st == "in_progress":  # закрывает только бот командой set; здесь лишь ошибки загрузки адаптеров
                if LOAD_ERRORS:
                    err = "; ".join(f"{k}: {v}" for k, v in LOAD_ERRORS.items())
                    if it.get("load_error") != err:
                        it["load_error"] = err
                        changed = True
                continue
            a = find_adapter(it["url"])
            if a is not None and st == "new":
                it.update(status="adapter_found", adapter=a.name, updated_at=now_iso(),
                          message=f"найден файл адаптера {a.name} — ждёт проверки ботом")
                changed = True
            elif a is None and st == "adapter_found":
                it.update(status="new", updated_at=now_iso(), message="файл адаптера пропал — заявка снова открыта")
                changed = True
        if changed:
            _save(items)
    return items


def payload(rec: dict) -> dict:
    """JSON, который уходит POST-ом на bot_webhook_url."""
    from .__main__ import PROJECT
    from .sources import supported_domains
    return {
        "type": "manga_site_adapter_request",
        "version": 1,
        "request": {k: rec.get(k) for k in ("id", "url", "domain", "urls", "created_at", "status", "message")},
        "project": {
            "path": str(PROJECT),
            "adapters_dir": str(HERE / "sources"),
            "template": str(HERE / "sources" / "_template.py"),
            "docs": str(HERE / "sources" / "ADAPTERS.md"),
            "supported_domains": supported_domains(),
            "probe_command": f'python -m print_layout.run "{rec.get("url")}" --probe --json',
            "status_command": f"python -m print_layout.site_requests set {rec.get('id')} in_progress|failed",
        },
        "machine": socket.gethostname(),
        "sent_at": now_iso(),
    }


def notify(key: str) -> dict:
    """POST заявки на вебхук бота. Результат пишется в заявку (без тела ответа)."""
    cfg = load_config()
    url = (cfg.get("bot_webhook_url") or "").strip()
    with _LOCK:
        items = load()
        it = _find(items, key)
        if not it:
            raise KeyError(key)
        rec = dict(it)
    if not url:
        res = {"sent": False, "http_status": None, "error": "bot_webhook_url пуст — заявка только в очереди",
               "at": now_iso()}
    else:
        body = json.dumps(payload(rec), ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json; charset=utf-8",
                                              "User-Agent": "MangaParser-print_layout/1"})
        try:
            with urllib.request.urlopen(req, timeout=float(cfg.get("bot_webhook_timeout_s") or 15)) as r:
                res = {"sent": 200 <= r.status < 300, "http_status": r.status, "error": None, "at": now_iso()}
        except urllib.error.HTTPError as e:
            res = {"sent": False, "http_status": e.code, "error": f"HTTP {e.code}", "at": now_iso()}
        except Exception as e:  # noqa: BLE001
            res = {"sent": False, "http_status": None, "error": f"{type(e).__name__}: {e}"[:200], "at": now_iso()}
    with _LOCK:
        items = load()
        it = _find(items, key)
        if it:
            it["webhook"] = res
            _save(items)
            return it
    return rec


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m print_layout.site_requests")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    s = sub.add_parser("set")
    s.add_argument("key")
    s.add_argument("status", choices=STATUSES)
    s.add_argument("--message")
    r = sub.add_parser("resend")
    r.add_argument("key")
    sub.add_parser("refresh")
    a = ap.parse_args(argv)
    if a.cmd == "list":
        out = load()
    elif a.cmd == "set":
        out = set_status(a.key, a.status, a.message)
    elif a.cmd == "resend":
        out = notify(a.key)
    else:
        out = refresh()
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
