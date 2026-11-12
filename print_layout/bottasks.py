"""Задания боту (обложка / заполнители пустых страниц): print_out/bot_tasks/<id>.json + части в <id>/parts/.
Слоты обложки: front, back, spine, title_text. Заполненный слот = генерация не нужна; части хранятся отдельно,
слот можно перезаполнить (старая часть остаётся с суффиксом .old-<время>), сшивание в обложку - отдельным шагом в конце."""
from __future__ import annotations

import base64
import json
import re
import time
import uuid
from pathlib import Path

SLOTS = ("front", "back", "spine", "title_text")
STATUSES = ("new", "planned", "clarify", "approved", "in_progress", "done", "cancelled")


def root(out_root: Path) -> Path:
    return Path(out_root).parent / "bot_tasks"


def _path(out_root: Path, tid: str) -> Path:
    if not re.fullmatch(r"bt-[0-9a-z-]+", tid or ""):
        raise ValueError("bad task id")
    return root(out_root) / f"{tid}.json"


def load(out_root: Path, tid: str) -> dict:
    p = _path(out_root, tid)
    if not p.is_file():
        raise KeyError(f"нет задания {tid}")
    return json.loads(p.read_text(encoding="utf-8"))


def save(out_root: Path, t: dict) -> dict:
    t["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    p = _path(out_root, t["id"])
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(t, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)
    return t


def list_tasks(out_root: Path, name: str | None = None) -> list:
    d = root(out_root)
    out = []
    for p in sorted(d.glob("bt-*.json")) if d.is_dir() else []:
        try:
            t = json.loads(p.read_text(encoding="utf-8"))
        except ValueError:
            continue
        if name and (t.get("item") or {}).get("name") != name:
            continue
        out.append(t)
    out.sort(key=lambda t: t.get("created_at") or "", reverse=True)
    return out


def create(out_root: Path, item: dict, kind: str, need: dict, fillers: dict | None, notes: str = "") -> dict:
    tid = "bt-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    slots = {s: {"filled": False, "file": None, "source": None, "needed": bool(need.get(s, s != "title_text"))} for s in SLOTS}
    t = {"id": tid, "kind": kind, "status": "new", "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
         "item": item, "slots": slots if kind == "cover" else {}, "fillers": fillers or {"needed": 0},
         "need_fillers": bool((fillers or {}).get("needed")), "notes": str(notes or "")[:2000], "history": [],
         "results": [], "assembled": None,
         "howto": "Бот: план/уточнение -> status planned/clarify/approved; каждую часть грузить в свой слот "
                  "(POST /api/bot-tasks/slot), доп. страницы - POST /api/bot-tasks/result kind=extra_page; "
                  "сшивать обложку только в конце."}
    return save(out_root, t)


def _store_file(out_root: Path, t: dict, sub: str, filename: str, data: bytes) -> Path:
    safe = re.sub(r"[^0-9A-Za-z._-]+", "_", filename or "file.png")[-80:] or "file.png"
    d = root(out_root) / t["id"] / sub
    d.mkdir(parents=True, exist_ok=True)
    p = d / safe
    if p.exists():  # не перезаписываем: старая версия остаётся рядом
        p.rename(p.with_name(p.name + ".old-" + time.strftime("%Y%m%d%H%M%S")))
    p.write_bytes(data)
    return p


def set_slot(out_root: Path, tid: str, slot: str, *, page: int | None = None, page_path: Path | None = None,
             data_b64: str | None = None, filename: str | None = None, text: str | None = None,
             clear: bool = False, source: str = "user") -> dict:
    t = load(out_root, tid)
    if slot not in SLOTS:
        raise ValueError("слот: " + "|".join(SLOTS))
    s = t["slots"].setdefault(slot, {})
    if clear:
        s.update(filled=False, file=None, source=None, page=None, text=None)
    elif slot == "title_text" and text is not None:
        s.update(filled=bool(text.strip()), text=text.strip(), source=source)
    elif page_path is not None:
        p = _store_file(out_root, t, "parts", f"{slot}_p{page}{Path(page_path).suffix}", Path(page_path).read_bytes())
        s.update(filled=True, file=str(p), source=f"{source}:page", page=page)
    elif data_b64:
        raw = base64.b64decode(data_b64.split(",", 1)[-1])
        ext = Path(filename or "x.png").suffix or ".png"
        p = _store_file(out_root, t, "parts", f"{slot}{ext}", raw)
        s.update(filled=True, file=str(p), source=source, page=None)
    else:
        raise ValueError("нужно page | data_b64 | text | clear")
    t["history"].append({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "slot": slot, "source": source,
                         "action": "clear" if clear else "fill"})
    return save(out_root, t)


def set_spine(out_root: Path, tid: str, mm) -> dict:
    """Ручная ширина корешка для этого задания (None/"" - расчётная из настроек обложки)."""
    t = load(out_root, tid)
    if mm in (None, ""):
        t.pop("spine_mm", None)
    else:
        v = float(mm)
        if not 0 <= v <= 60:
            raise ValueError("корешок 0..60 мм")
        t["spine_mm"] = round(v, 2)
    t["history"].append({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "spine_mm": t.get("spine_mm")})
    return save(out_root, t)


def set_status(out_root: Path, tid: str, status: str, note: str = "") -> dict:
    if status not in STATUSES:
        raise ValueError("статус: " + "|".join(STATUSES))
    t = load(out_root, tid)
    t["status"] = status
    t["history"].append({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "status": status, "note": str(note)[:500]})
    return save(out_root, t)


def view(t: dict) -> dict:
    sl = t.get("slots") or {}
    return {"id": t["id"], "kind": t.get("kind"), "status": t.get("status"), "created_at": t.get("created_at"),
            "updated_at": t.get("updated_at"), "item": t.get("item"), "need_fillers": t.get("need_fillers"),
            "fillers": t.get("fillers"), "results": t.get("results"),
            "slots": {k: {"filled": v.get("filled"), "needed": v.get("needed"), "source": v.get("source"),
                          "page": v.get("page"), "text": v.get("text"), "has_file": bool(v.get("file"))} for k, v in sl.items()},
            "assembled": t.get("assembled"), "spine_mm": t.get("spine_mm"), "to_generate": [k for k, v in sl.items() if v.get("needed") and not v.get("filled")]}