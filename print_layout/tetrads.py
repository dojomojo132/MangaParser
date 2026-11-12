"""t347: печать «по тетрадям» для раскладки под сшивание (ручной дуплекс).

Один «заход» (run) = одна раскладка главы. Тетрадь печатается обычным ручным дуплексом (лица всех листов тетради ->
переворот -> обороты этой тетради), а между тетрадями заход стоит на паузе и ничего сам не печатает: следующая тетрадь
уходит только по явной кнопке. Состояние (какие тетради напечатаны, где остановились) хранится на диске рядом с
duplex_pending.json и переживает перезапуск сервера. Ничего не печатает — только учёт.

Состояние тетради:  none - не печаталась;  front - лицо напечатано, ждёт переворота (есть запись в duplex_pending.json);
done - лицо и оборот напечатаны;  cancelled - лицо напечатано, оборот отменён («Обороты не нужны»).
Состояние захода:   idle | printing (идёт тетрадь) | between (тетрадь готова, ждём выбора) | stopped | done.
Пробные (dry-run) заходы ведутся отдельно от настоящих (ключ с суффиксом |dry) и настоящие отметки не трогают.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

_LOCK = threading.RLock()


def _path(out_root) -> Path:
    return Path(out_root).parent / "tetrad_runs.json"


def _load(out_root) -> dict:
    try:
        d = json.loads(_path(out_root).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) and isinstance(d.get("runs"), dict) else {"runs": {}}
    except (OSError, ValueError):
        return {"runs": {}}


def _save(out_root, d: dict) -> None:
    p = _path(out_root)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def run_key(dname: str, dry: bool) -> str:
    return str(dname) + ("|dry" if dry else "")


def sig_of(man: dict, total: int, S: int) -> str:
    """Отпечаток структуры раскладки: пересборка с тем же числом страниц/листов/тетрадей отметки не сбрасывает."""
    return f"{int(man.get('sheets') or 0)}|{total}|{S}|{(man.get('options') or {}).get('imposition') or man.get('imposition')}"


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _blank(key: str, sig: str, total: int) -> dict:
    return {"key": key, "sig": sig, "total": total, "state": "idle", "current": None, "tetrads": {},
            "created_at": _now(), "updated_at": _now(), "log": []}


def _heal(run: dict, active_ids: set[str]) -> bool:
    """Тетрадь в состоянии front, чьей записи ожидания переворота больше нет (сброшена вручную) -> cancelled."""
    ch = False
    for t, v in run["tetrads"].items():
        if v.get("state") == "front" and v.get("job_id") not in active_ids:
            v["state"] = "cancelled"
            v["note"] = "запись ожидания переворота пропала"
            ch = True
    if ch and run["state"] == "printing":
        run["state"] = "stopped"
    return ch


def get(out_root, key: str, sig: str, total: int, active_ids=()) -> dict:
    """Заход для раскладки (создаётся пустой; при другой структуре раскладки отметки начинаются заново)."""
    with _LOCK:
        d = _load(out_root)
        run = d["runs"].get(key)
        fresh = False
        if not run or run.get("sig") != sig:
            old = run
            run = _blank(key, sig, total)
            if old:
                run["log"].append({"at": _now(), "ev": "reset", "why": "раскладка пересобрана с другой структурой", "was": old.get("sig")})
                fresh = True
        ch = _heal(run, set(active_ids))
        run["total"] = total
        if fresh or ch:  # пустой заход без единой печати на диск не пишем
            d["runs"][key] = run
            _save(out_root, d)
        return run


def _store(out_root, run: dict) -> dict:
    run["updated_at"] = _now()
    d = _load(out_root)
    d["runs"][run["key"]] = run
    _save(out_root, d)
    return run


def next_undone(run: dict, after: int | None = None) -> int | None:
    """Следующая ненапечатанная тетрадь: после указанной (или последней готовой), иначе первая ненапечатанная."""
    total = int(run["total"])
    undone = [t for t in range(1, total + 1) if (run["tetrads"].get(str(t)) or {}).get("state") != "done"]
    if not undone:
        return None
    if after is None:
        done = sorted(int(t) for t, v in run["tetrads"].items() if v.get("state") == "done")
        after = (run.get("last_done") if run.get("last_done") else (done[-1] if done else 0))
    nxt = [t for t in undone if t > int(after)]
    return (nxt or undone)[0]


def mark_front(out_root, run: dict, t: int, job_id: str, dry: bool) -> dict:
    with _LOCK:
        prev = run["tetrads"].get(str(t)) or {}
        run["tetrads"][str(t)] = {"state": "front", "job_id": job_id, "front_at": _now(), "dry": bool(dry),
                                  **({"was_done": True, "back_at": prev.get("back_at")} if prev.get("state") == "done" or prev.get("was_done") else {})}
        run["state"], run["current"] = "printing", int(t)
        run["log"].append({"at": _now(), "ev": "front", "t": int(t), "job": job_id})
        return _store(out_root, run)


def finish(out_root, key: str, t: int, job_id: str, result: str) -> dict | None:
    """Обороты тетради напечатаны (result=done) или отменены (cancelled). Возвращает {run, next, ...} для окна выбора."""
    with _LOCK:
        d = _load(out_root)
        run = d["runs"].get(key)
        if not run:
            return None
        v = run["tetrads"].get(str(t))
        if not v or v.get("job_id") != job_id:
            return None
        v["state"] = "done" if result == "done" or v.get("was_done") else "cancelled"  # отмена ПЕРЕпечатки готовой тетради её не «снимает»
        v["back_at" if result == "done" else "cancelled_at"] = _now()
        v.pop("was_done", None)
        run["log"].append({"at": _now(), "ev": result, "t": int(t), "job": job_id})
        run["current"] = None
        if result == "done":
            run["last_done"] = int(t)
            run["state"] = "done" if next_undone(run, 0) is None else "between"
        else:
            run["state"] = "stopped"
        _store(out_root, run)
        return run


def stop(out_root, run: dict) -> dict:
    with _LOCK:
        if any(v.get("state") == "front" for v in run["tetrads"].values()):
            raise ValueError("тетрадь ждёт переворота - сначала допечатайте обороты или нажмите «Обороты не нужны»")
        if run["state"] != "done":
            run["state"] = "stopped"
        run["log"].append({"at": _now(), "ev": "stop"})
        return _store(out_root, run)


def reset(out_root, run: dict) -> dict:
    """Начать заход заново (отметки тетрадей сбрасываются; напечатанное на бумаге это, конечно, не отменяет)."""
    with _LOCK:
        if any(v.get("state") == "front" for v in run["tetrads"].values()):
            raise ValueError("тетрадь ждёт переворота - сначала допечатайте обороты или нажмите «Обороты не нужны»")
        new = _blank(run["key"], run["sig"], run["total"])
        new["log"] = (run.get("log") or [])[-20:] + [{"at": _now(), "ev": "reset", "why": "по кнопке"}]
        return _store(out_root, new)


def abort_all(out_root, why: str = "очередь очищена в панели") -> int:
    """t355: прервать все заходы «по тетрадям»: тетради, ждущие переворота (front), -> cancelled (если это была перепечатка
    готовой - остаётся done), заход -> stopped. Ничего не печатает и не удаляет. Возвращает число затронутых заходов."""
    n = 0
    with _LOCK:
        d = _load(out_root)
        for run in d["runs"].values():
            ch = False
            for t, v in (run.get("tetrads") or {}).items():
                if v.get("state") == "front":
                    v["state"] = "done" if v.get("was_done") else "cancelled"
                    v.pop("was_done", None)
                    v["cancelled_at"] = _now()
                    v["note"] = why
                    ch = True
            if ch or run.get("state") == "printing":
                run["state"] = "stopped"
                run["current"] = None
                run["updated_at"] = _now()
                run.setdefault("log", []).append({"at": _now(), "ev": "queue_clear", "why": why})
                n += 1
        if n:
            _save(out_root, d)
    return n
