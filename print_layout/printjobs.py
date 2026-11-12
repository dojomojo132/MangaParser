"""Отслеживание печати: задания панели ↔ задания спулера Windows (Canon MP220).

Что реально сообщает спулер для MP220 (RAW, свой Print Processor Canon, порт USB «Dynamic Print Monitor»,
атрибут DO_COMPLETE_FIRST): задание появляется при StartDoc, пока панель рисует листы — «спулинг»
(TotalPages растёт по мере EndPage), затем «печать»; когда последний байт ушёл в USB, задание исчезает из
очереди. Момент выхода листа из принтера драйвер не сообщает: «готово» = данные целиком переданы принтеру,
последний лист может выходить ещё ~1 мин. PagesPrinted для RAW-заданий часто 0 — тогда «напечатано» —
оценка по времени (помечается estimate). Ошибки (нет бумаги, замятие) Canon без своего монитора состояния
обычно не передаёт в спулер; видно лишь «ошибка/офлайн» задания или принтера, если порт USB перестал
принимать данные или принтер отключён.

Имитация (simulate) — только для проверки интерфейса: ничего не печатает, спулер не трогает.
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path

JOB_STATUS = {0x1: "пауза", 0x2: "ошибка", 0x4: "удаляется", 0x8: "спулинг", 0x10: "печать", 0x20: "офлайн",
              0x40: "нет бумаги", 0x80: "передано", 0x100: "удалено", 0x200: "заблокировано (драйвер)",
              0x400: "нужно вмешательство", 0x800: "перезапуск", 0x1000: "готово", 0x2000: "сохранено",
              0x4000: "рендеринг на ПК"}
ERR_BITS = 0x2 | 0x20 | 0x40 | 0x200 | 0x400
JOB_CONTROL = {"pause": 1, "resume": 2, "cancel": 5}  # JOB_CONTROL_DELETE — рекомендуемая отмена
DEFAULT_SPS = 45.0  # сек на лист A4 (MP220, высокое качество ч/б) пока нет своей статистики
ACTIVE = ("rendering", "spooled", "printing", "paused", "error")

_L = threading.RLock()
_JOBS: dict[str, dict] = {}
_HIST: list[dict] = []
_STATE = {"file": None, "thread": None, "printer": None, "printer_at": 0.0, "out": None}


def init(out_root: Path) -> None:
    _STATE["out"] = Path(out_root)
    _STATE["file"] = Path(out_root).parent / "print_jobs.json" if Path(out_root).name == "a4" else Path(out_root) / "print_jobs.json"
    try:
        _HIST[:] = json.loads(_STATE["file"].read_text(encoding="utf-8"))[-40:]
    except Exception:  # noqa: BLE001
        _HIST[:] = []
    if not _STATE["thread"]:
        t = threading.Thread(target=_loop, daemon=True, name="printjobs")
        _STATE["thread"] = t
        t.start()


def _save() -> None:
    f = _STATE["file"]
    if not f:
        return
    real = [j for j in _HIST if not j.get("sim")][-40:]
    tmp = f.with_name(f.name + ".tmp")
    tmp.write_text(json.dumps(real, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(f)


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


class Tracker:
    """Передаётся в printing.print_sheets(track=...): started(jobid) / page(k) / finished() / failed(e)."""

    def __init__(self, rec: dict):
        self.rec = rec

    def started(self, spool_id: int | None) -> None:
        with _L:
            if self.rec.get("cleared"):  # t355: очередь сброшена кнопкой - поздние сообщения потока печати игнорируем
                return
            self.rec.update(spool_id=spool_id, state="rendering", spool_seen=False)

    def page(self, k: int) -> None:
        with _L:
            if self.rec.get("cleared"):
                return
            self.rec["sent"] = k

    def finished(self) -> None:
        with _L:
            if self.rec.get("cleared"):
                return
            self.rec.update(state="spooled", sent_at=time.time())

    def failed(self, e: Exception) -> None:
        with _L:
            if self.rec.get("cleared"):
                return
            self.rec.update(state="failed", error=f"{type(e).__name__}: {e}")
            _finish(self.rec, "failed")


def begin(meta: dict) -> Tracker:
    """meta: name, title, side, sheets[list|None], previews[list], printer, quality, color."""
    sheets = list(meta.get("sheets") or [])
    rec = {"id": uuid.uuid4().hex[:8], "name": meta.get("name"), "title": meta.get("title") or meta.get("name"),
           "side": meta.get("side") or "", "sheets": sheets, "total": len(sheets) or int(meta.get("total") or 0),
           "previews": meta.get("previews") or [], "printer": meta.get("printer"), "quality": meta.get("quality"),
           "color": meta.get("color"), "sent": 0, "printed": 0, "printed_estimate": True, "state": "rendering",
           "status_text": "подготовка листов", "errors": [], "started": time.time(), "started_at": _now(),
           "spool_id": None, "sim": bool(meta.get("sim")), "pending_flip": bool(meta.get("pending_flip"))}
    with _L:
        _JOBS[rec["id"]] = rec
    return Tracker(rec)


def _finish(rec: dict, state: str) -> None:
    rec["state"] = state
    rec["finished"] = time.time()
    rec["finished_at"] = _now()
    rec["elapsed_s"] = round(rec["finished"] - rec["started"])
    if state == "done":
        rec["printed"] = rec["total"]
        rec["note"] = ("данные целиком переданы принтеру; точный момент выхода последнего листа драйвер не сообщает"
                       if not rec.get("sim") else "имитация завершена")
    _JOBS.pop(rec["id"], None)
    _HIST.append({k: v for k, v in rec.items() if k not in ("_sim",)})
    del _HIST[:-40]
    try:
        _save()
    except Exception:  # noqa: BLE001
        pass


def active_views() -> list[dict]:
    """t355: снимок внутренней очереди (для бэкапа перед очисткой); спулер не опрашивается."""
    with _L:
        return [_view(r) for r in _JOBS.values()]


def clear_active(why: str = "сброшено кнопкой «Очистить очередь»") -> list[dict]:
    """t355: сбросить ТОЛЬКО внутреннюю очередь панели: все активные задания помечаются cancelled (уходят в историю).
    К принтеру и спулеру Windows не обращается вообще (ни win32print, ни опрос) - работает при недоступном принтере.
    Записи и файлы не удаляются; поздние сообщения потока печати по сброшенному заданию игнорируются."""
    out = []
    with _L:
        for r in list(_JOBS.values()):
            r["cancel_requested"] = True
            r["cleared"] = True
            r["status_text"] = "отменено (очередь очищена в панели)"
            r["note"] = why
            r["control_error"] = None
            _finish(r, "cancelled")
            out.append({k: v for k, v in r.items() if not k.startswith("_")})
    return out


def sec_per_sheet() -> float:
    xs = [j["elapsed_s"] / j["total"] for j in _HIST[-8:]
          if j.get("state") == "done" and not j.get("sim") and j.get("total") and j.get("elapsed_s")]
    return round(sum(xs) / len(xs), 1) if xs else DEFAULT_SPS


# ---------------- опрос спулера ----------------
def _enum_jobs(printer: str) -> list[dict]:
    import win32print
    h = win32print.OpenPrinter(printer)
    try:
        return list(win32print.EnumJobs(h, 0, 999, 2))
    finally:
        win32print.ClosePrinter(h)


def _printer_status(printer: str | None) -> dict:
    if time.time() - _STATE["printer_at"] < 1.0 and _STATE["printer"]:
        return _STATE["printer"]
    try:
        from .printing import printer_status
        st = printer_status(printer)
    except Exception as e:  # noqa: BLE001
        st = {"ok": False, "printer": printer, "message": f"{type(e).__name__}: {e}"}
    _STATE.update(printer=st, printer_at=time.time())
    return st


def _status_text(bits: int) -> list[str]:
    return [t for b, t in JOB_STATUS.items() if bits & b]


def _poll_real(recs: list[dict]) -> None:
    by_printer: dict[str, list] = {}
    for r in recs:
        by_printer.setdefault(r.get("printer") or "", []).append(r)
    for printer, rs in by_printer.items():
        try:
            jobs = _enum_jobs(printer) if printer else []
        except Exception as e:  # noqa: BLE001
            for r in rs:
                r["status_text"] = f"спулер недоступен: {type(e).__name__}"
            continue
        by_id = {j["JobId"]: j for j in jobs}
        for r in rs:
            j = by_id.get(r.get("spool_id")) if r.get("spool_id") else None
            if j is None and r.get("spool_id") is None:
                j = next((x for x in jobs if x.get("pDocument") == r["title"]), None)
            if j:
                r["spool_seen"] = True
                bits = int(j.get("Status") or 0)
                r["spool_status"] = bits
                r["status_list"] = _status_text(bits)
                r["spool_pages"] = int(j.get("TotalPages") or 0)
                pp = int(j.get("PagesPrinted") or 0)
                r["position"] = j.get("Position")
                r["spool_size"] = j.get("Size")
                if pp:
                    r["printed"], r["printed_estimate"] = min(pp, r["total"]), False
                if bits & ERR_BITS:
                    r["state"] = "error"
                    msg = ", ".join(_status_text(bits & ERR_BITS)) or "ошибка"
                    if msg not in r["errors"]:
                        r["errors"].append(msg)
                elif bits & 0x1:
                    r["state"] = "paused"
                elif r["state"] in ("spooled", "error", "paused") or bits & 0x10:
                    if r["state"] != "rendering":
                        r["state"] = "printing"
                        r.setdefault("printing_since", time.time())
                r["status_text"] = ", ".join(r["status_list"]) or ("в очереди" if r["state"] != "rendering" else "спулинг")
            elif r["state"] != "rendering":
                # задание ушло из очереди спулера
                if r.get("cancel_requested"):
                    _finish(r, "cancelled")
                else:
                    _finish(r, "done")


def _poll_sim(r: dict) -> None:
    s = r["_sim"]
    now = time.time()
    if r["state"] == "paused":
        s["t0"] += now - s.get("last", now)
    s["last"] = now
    if r.get("cancel_requested"):
        _finish(r, "cancelled")
        return
    if r["state"] == "paused":
        return
    t = now - s["t0"]
    render = s["render_s"] * r["total"]
    if t < render:
        r.update(state="rendering", sent=min(r["total"], int(t / s["render_s"]) + 1), status_text="спулинг (имитация)")
        return
    r["sent"] = r["total"]
    tp = t - render
    if s.get("error_at") is not None and s["error_at"] <= tp < s["error_at"] + s.get("error_s", 8):
        r.update(state="error", status_text="ошибка (имитация: нет бумаги)")
        if "нет бумаги (имитация)" not in r["errors"]:
            r["errors"].append("нет бумаги (имитация)")
        return
    if s.get("error_at") is not None and tp >= s["error_at"]:
        tp -= s.get("error_s", 8)
    r.setdefault("printing_since", now)
    r.update(state="printing", status_text="печать (имитация)", printed=min(r["total"], int(tp / s["sps"])),
             printed_estimate=False)
    if tp >= s["sps"] * r["total"]:
        _finish(r, "done")


def _estimate(r: dict) -> None:
    sps = r.get("_sim", {}).get("sps") or sec_per_sheet()
    r["sec_per_sheet"] = sps
    if r["state"] in ("printing",) and r.get("printed_estimate"):
        since = time.time() - r.get("printing_since", time.time())
        r["printed"] = min(max(r["total"] - 1, 0), int(since / sps))
    r["elapsed_s"] = round(time.time() - r["started"])
    left = max(0, r["total"] - r["printed"])
    r["eta_s"] = round(left * sps) if r["state"] not in ("paused", "error") else None


def _loop() -> None:
    while True:
        try:
            with _L:
                recs = list(_JOBS.values())
                real = [r for r in recs if not r.get("sim")]
                if real:
                    _poll_real(real)
                for r in [r for r in recs if r.get("sim")]:
                    _poll_sim(r)
                for r in _JOBS.values():
                    _estimate(r)
        except Exception:  # noqa: BLE001
            import traceback
            traceback.print_exc()
        time.sleep(1.0 if _JOBS else 2.0)


# ---------------- API ----------------
def _view(r: dict) -> dict:
    v = {k: val for k, val in r.items() if not k.startswith("_")}
    i = min(r.get("printed", 0), max(0, len(r.get("previews") or []) - 1))
    v["current_sheet"] = (r["sheets"][i] if r.get("sheets") and i < len(r["sheets"]) else None)
    v["current_preview"] = (r["previews"][i] if r.get("previews") and i < len(r["previews"]) else None)
    v["active"] = r["state"] in ACTIVE
    return v


def external_jobs(printer: str | None) -> list[dict]:
    """Задания в очереди MP220, отправленные не панелью (другие программы)."""
    if not printer:
        return []
    try:
        jobs = _enum_jobs(printer)
    except Exception:  # noqa: BLE001
        return []
    mine = {r.get("spool_id") for r in _JOBS.values()}
    return [{"spool_id": j["JobId"], "document": j.get("pDocument"), "status": ", ".join(_status_text(int(j.get("Status") or 0))),
             "pages": j.get("TotalPages"), "printed": j.get("PagesPrinted"), "submitted_by": j.get("pUserName")}
            for j in jobs if j["JobId"] not in mine]


def status(printer: str | None, pending: list | None = None) -> dict:
    with _L:
        active = [_view(r) for r in _JOBS.values()]
        recent = [_view(r) for r in reversed(_HIST[-12:])]
    pr = _printer_status(printer)
    return {"active": active, "recent": recent, "printer": pr, "external": external_jobs(pr.get("printer") or printer),
            "pending_flip": [{"id": p["id"], "title": p.get("title"), "back_sheets": p.get("back_sheets"),
                              "dry_run": p.get("dry_run"), "stale": bool(p.get("stale")), "paper": p.get("paper"),
                              "created_at": p.get("created_at")} for p in (pending or [])],
            "sec_per_sheet": sec_per_sheet(), "busy": bool(active),
            "honesty": "«напечатано» — по счётчику спулера, если драйвер его даёт, иначе оценка по времени; "
                       "«готово» — данные ушли в принтер, выход последнего листа драйвер не сообщает"}


def active_count() -> int:
    with _L:
        return sum(1 for r in _JOBS.values() if not r.get("sim"))


def control(jid: str, op: str) -> dict:
    if op not in JOB_CONTROL:
        raise ValueError("op: pause | resume | cancel")
    with _L:
        r = _JOBS.get(jid)
        if not r:
            raise KeyError("задание уже завершено")
        if r.get("sim"):
            if op == "cancel":
                r["cancel_requested"] = True
            else:
                r["state"] = "paused" if op == "pause" else "printing"
            return _view(r)
        sid = r.get("spool_id")
        printer = r.get("printer")
    if not sid:
        raise ValueError("задание ещё не получило номер в спулере — повторите через секунду")
    import win32print
    h = win32print.OpenPrinter(printer)
    try:
        win32print.SetJob(h, sid, 0, None, JOB_CONTROL[op])
    finally:
        win32print.ClosePrinter(h)
    with _L:
        if op == "cancel":
            r["cancel_requested"] = True
        r["last_control"] = {"op": op, "at": _now()}
        return _view(r)


def simulate(meta: dict, sheets: int = 6, sps: float = 4.0, render_s: float = 0.6, error_at: float | None = None) -> dict:
    """Имитация задания для проверки интерфейса: принтер и спулер не используются."""
    n = max(1, min(60, int(sheets)))
    meta = {**meta, "sim": True}
    meta.setdefault("sheets", list(range(1, n + 1)))
    meta["sheets"] = list(meta["sheets"])[:n]
    tr = begin(meta)
    tr.rec["_sim"] = {"t0": time.time(), "sps": float(sps), "render_s": float(render_s),
                      "error_at": error_at, "error_s": 8}
    tr.rec["title"] = (tr.rec["title"] or "") + " (имитация)"
    return _view(tr.rec)
