"""Очередь загрузок и печати + планировщик (фоновый воркер сервера панели).

Файл: print_out/queue.json — переживает перезапуск сервера:
{"version": 1,
 "settings": {"concurrency": 1, "night_start": "01:00", "night_end": "07:00", "auto_limit": 40, "paused": false},
 "tasks": [{"id", "kind": "download"|"print", "sub": "run"|"update", "title", "project", "params",
            "start": {"mode": "now"|"at"|"night", "at"}, "not_before", "state", "order", "progress",
            "result", "created_at", "started_at", "finished_at", "attempts", "origin": "manual"|"auto", ...}],
 "schedules": {"<pid>": {"enabled", "time": "HH:MM", "limit", "since", "last_run", "last_result"}}}

Состояния: waiting (ждёт), scheduled (запланировано), running (идёт), paused (пауза), done (готово),
error (ошибка), auth (нужен вход), cancelled (отменено); для печати ещё waiting_dl (ждёт скачивания),
confirm (ждёт подтверждения), printer_unavailable (принтер недоступен).

ПЕЧАТЬ: воркер запускает печать ТОЛЬКО у задачи, которую Виталий подтвердил кнопкой
(«Подтвердить печать по расписанию» -> confirmed_at) и только когда наступило её время. Задача «после
скачивания» сама не печатает никогда: она переходит в confirm и ждёт кнопки «Печатать».
После перезапуска: running -> waiting (докачка; уже скачанные страницы/главы не качаются заново).
Ничего не удаляется: завершённые задачи остаются в истории.
"""
from __future__ import annotations

import datetime as dt
import json
import threading
import time
import traceback
import uuid
from pathlib import Path


class Interrupted(BaseException):
    """Пауза/отмена из очереди. BaseException — чтобы пройти сквозь все `except Exception` в run/update."""

    def __init__(self, action: str):
        super().__init__(action)
        self.action = action


FINAL = ("done", "error", "auth", "cancelled", "printer_unavailable")
ACTIVE = ("waiting", "scheduled", "running", "paused", "waiting_dl", "confirm")
LABEL = {"waiting": "ждёт", "scheduled": "запланировано", "running": "идёт", "paused": "пауза", "done": "готово",
         "error": "ошибка", "auth": "нужен вход", "cancelled": "отменено", "waiting_dl": "ждёт скачивания",
         "confirm": "ждёт подтверждения", "printer_unavailable": "принтер недоступен",
         "flip": "ждёт переворота"}
DEFAULT_SETTINGS = {"concurrency": 1, "night_start": "01:00", "night_end": "07:00", "auto_limit": 40, "paused": False}
TFMT = "%Y-%m-%d %H:%M:%S"


def now_s(t: dt.datetime | None = None) -> str:
    return (t or dt.datetime.now()).strftime(TFMT)


def parse_t(s) -> dt.datetime | None:
    if not s:
        return None
    s = str(s).strip().replace("T", " ")
    for f in (TFMT, "%Y-%m-%d %H:%M"):
        try:
            return dt.datetime.strptime(s[:19] if f == TFMT else s[:16], f)
        except ValueError:
            pass
    raise ValueError(f"не понял время: {s!r} (нужно ГГГГ-ММ-ДД ЧЧ:ММ)")


def hhmm(s: str) -> tuple[int, int]:
    h, m = str(s).strip().split(":")[:2]
    h, m = int(h), int(m)
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError(f"время {s!r}: нужно ЧЧ:ММ")
    return h, m


def night_start(settings: dict, now: dt.datetime | None = None) -> dt.datetime:
    """Ближайший момент внутри ночного окна (сейчас, если окно уже идёт). Окно может переходить через полночь."""
    now = now or dt.datetime.now()
    (sh, sm), (eh, em) = hhmm(settings["night_start"]), hhmm(settings["night_end"])
    start = now.replace(hour=sh, minute=sm, second=0, microsecond=0)
    end = now.replace(hour=eh, minute=em, second=0, microsecond=0)
    if (sh, sm) <= (eh, em):
        if start <= now < end:
            return now
        return start if now < start else start + dt.timedelta(days=1)
    if now >= start or now < end:
        return now
    return start


def last_due(time_hhmm: str, now: dt.datetime | None = None) -> dt.datetime:
    """Последний наступивший момент ежедневного расписания."""
    now = now or dt.datetime.now()
    h, m = hhmm(time_hhmm)
    t = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return t if t <= now else t - dt.timedelta(days=1)


def next_due(time_hhmm: str, now: dt.datetime | None = None) -> dt.datetime:
    return last_due(time_hhmm, now) + dt.timedelta(days=1)


def classify(res: dict) -> str:
    """Итог исполнителя -> состояние задачи."""
    res = res or {}
    if res.get("error") == "printer_unavailable":
        return "printer_unavailable"
    if res.get("error") == "auth_required" or res.get("status") == "auth_required":
        return "auth"
    if res.get("ok"):
        return "done"
    if res.get("downloaded") or any(c.get("status") in ("ok", "downloaded", "layout_problems")
                                    for c in res.get("chapters") or []):
        return "done"  # скачано, но с замечаниями (раскладка/часть глав)
    sk = res.get("skipped") or []
    if sk and not res.get("failed") and all(s.get("reason") == "нужен вход" for s in sk):
        return "auth"
    return "error"


def compact(res) -> dict:
    """Сводка результата для queue.json (без длинных списков файлов)."""
    if not isinstance(res, dict):
        return {"value": str(res)[:300]}
    out = {k: res.get(k) for k in ("ok", "status", "error", "message", "title", "planned", "dry_run", "printer",
                                   "sheet_numbers", "sheets", "warning") if res.get(k) is not None}
    if res.get("chapters"):
        out["chapters"] = [{k: c.get(k) for k in ("chapter", "title", "status", "sheets", "pages", "message",
                                                  "downloaded", "skipped_existing") if c.get(k) is not None}
                           for c in res["chapters"]][:60]
    for k in ("downloaded", "skipped", "failed", "unavailable"):
        if isinstance(res.get(k), list):
            out[k] = [{kk: e.get(kk) for kk in ("volume", "chapter", "folder", "pages", "reason", "message")
                       if e.get(kk) is not None} for e in res[k]][:60]
    if res.get("bundles"):
        out["bundles"] = [{k: b.get(k) for k in ("id", "title", "sheets", "volume") if b.get(k) is not None}
                          for b in res["bundles"]]
    if isinstance(res.get("auth"), dict):
        out["auth"] = {k: res["auth"].get(k) for k in ("domain", "reason", "site") if res["auth"].get(k)}
    return out


class Queue:
    """executors: {"download": f(task, progress, chapter_progress, log) -> dict, "print": f(task, log) -> dict}
    planner(pid) -> план «Обновить» (для автообновления); items_after(dl_task) -> [{"name","sheets"}] собранного."""

    def __init__(self, path: Path, jobs: dict, executors: dict, planner=None, items_after=None,
                 scheduler: bool = True, log=print):
        self.path = Path(path)
        self.jobs = jobs
        self.executors = executors
        self.planner = planner
        self.items_after = items_after
        self.scheduler_on = scheduler
        self.log = log
        self.lock = threading.RLock()
        self.ctrl: dict = {}
        self.hold = None  # причина «не начинать новые» (перезапуск); только в памяти
        self.checking: set = set()
        self._last_save = 0.0
        self.data = self._load()

    # ---------- файл ----------
    def _load(self) -> dict:
        d = None
        if self.path.is_file():
            try:
                d = json.loads(self.path.read_text(encoding="utf-8"))
            except ValueError:
                self.path.replace(self.path.with_name(self.path.name + f".broken-{time.strftime('%Y%m%d%H%M%S')}"))
        d = d or {}
        d.setdefault("version", 1)
        d["settings"] = {**DEFAULT_SETTINGS, **(d.get("settings") or {})}
        d.setdefault("tasks", [])
        d.setdefault("schedules", {})
        return d

    def save(self) -> None:
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self.path)
            self._last_save = time.time()

    # ---------- задачи ----------
    def get(self, tid: str) -> dict:
        t = next((x for x in self.data["tasks"] if x["id"] == tid or x.get("job") == tid), None)
        if not t:
            raise KeyError(f"нет задачи {tid}")
        return t

    def _next_order(self) -> int:
        return max([t.get("order", 0) for t in self.data["tasks"]] + [0]) + 1

    def resolve_start(self, start) -> tuple[dict, str | None]:
        start = start or {}
        if isinstance(start, str):
            start = {"mode": start}
        mode = start.get("mode") or "now"
        if mode == "now":
            return {"mode": "now"}, None
        if mode == "night":
            t = night_start(self.data["settings"])
            return {"mode": "night"}, now_s(t)
        if mode == "at":
            t = parse_t(start.get("at"))
            if not t:
                raise ValueError("укажите дату и время старта")
            return {"mode": "at", "at": now_s(t)}, now_s(t)
        raise ValueError(f"неизвестный режим старта {mode!r}")

    def add(self, kind: str, title: str, params: dict | None = None, sub: str | None = None, project: str | None = None,
            start=None, origin: str = "manual", state: str | None = None, extra: dict | None = None) -> dict:
        st, nb = self.resolve_start(start)
        t = {"id": uuid.uuid4().hex[:10], "job": uuid.uuid4().hex[:8], "kind": kind, "sub": sub, "title": title,
             "project": project, "params": params or {}, "start": st, "not_before": nb,
             "state": state or ("scheduled" if nb and parse_t(nb) > dt.datetime.now() else "waiting"),
             "order": self._next_order(), "progress": {}, "result": None, "created_at": now_s(),
             "started_at": None, "finished_at": None, "attempts": 0, "origin": origin, **(extra or {})}
        with self.lock:
            self.data["tasks"].append(t)
            self.save()
        self.log(f"[queue] + {kind} «{title}» {LABEL[t['state']]}" + (f" на {nb}" if nb else ""))
        self.tick()
        return t

    def position(self, t: dict) -> int:
        """Сколько загрузок впереди (идут + ждут раньше по порядку)."""
        if t["state"] == "running":
            return 0
        ahead = [x for x in self.data["tasks"] if x["kind"] == "download" and x is not t and
                 (x["state"] == "running" or (x["state"] == "waiting" and x["order"] < t["order"]))]
        return len(ahead) + (1 if t["state"] == "scheduled" else 0)

    def key(self, t: dict) -> str:
        return t.get("project") or t["params"].get("url") or t["id"]

    def action(self, tid: str, act: str) -> dict:
        with self.lock:
            t = self.get(tid)
            s = t["state"]
            if act == "pause":
                if s == "running":
                    self.ctrl.setdefault(t["id"], {})["stop"] = "pause"
                    t["stopping"] = "pause"
                elif s in ("waiting", "scheduled"):
                    t["paused_from"] = s
                    t["state"] = "paused"
                else:
                    raise ValueError(f"нельзя поставить на паузу: {LABEL.get(s, s)}")
            elif act == "resume":
                if s != "paused":
                    raise ValueError("задача не на паузе")
                back = t.pop("paused_from", None)
                t["state"] = "scheduled" if back == "scheduled" and t.get("not_before") and \
                    parse_t(t["not_before"]) > dt.datetime.now() else "waiting"
            elif act == "cancel":
                if s == "running":
                    self.ctrl.setdefault(t["id"], {})["stop"] = "cancel"
                    t["stopping"] = "cancel"
                elif s in ACTIVE:
                    t.update(state="cancelled", finished_at=now_s(), cancel_note="отменено вручную")
                    self._after(t, {})
                else:
                    raise ValueError("задача уже завершена")
            elif act == "retry":
                if s not in FINAL:
                    raise ValueError("повтор — только для завершённых задач")
                t["attempts"] = t.get("attempts", 0) + 1
                t.update(result=None, finished_at=None, progress={}, started_at=None)
                t.pop("cancel_note", None)
                if t["kind"] == "print":
                    t["state"] = "confirm"  # печать снова только по кнопке «Печатать»
                    t.pop("confirmed_at", None)
                else:
                    t["state"] = "waiting"
                    t["not_before"] = None
                    t["job"] = uuid.uuid4().hex[:8]
            elif act in ("up", "down"):
                act_list = sorted([x for x in self.data["tasks"] if x["state"] in ACTIVE], key=lambda x: x["order"])
                i = act_list.index(t) if t in act_list else -1
                j = i - 1 if act == "up" else i + 1
                if i < 0 or not 0 <= j < len(act_list):
                    return t
                o = act_list[j]
                t["order"], o["order"] = o["order"], t["order"]
            elif act == "print_now":
                if t["kind"] != "print" or s != "confirm":
                    raise ValueError("«Печатать» — только у задачи печати в статусе «ждёт подтверждения»")
                t["confirmed_at"] = now_s()
                t["confirmed_by"] = "кнопка «Печатать»"
                t["not_before"] = None
                self._start(t)
            else:
                raise ValueError(f"неизвестное действие {act!r}")
            self.save()
        self.tick()
        return t

    def settings(self, upd: dict) -> dict:
        with self.lock:
            s = self.data["settings"]
            if "concurrency" in upd:
                s["concurrency"] = max(1, min(4, int(upd["concurrency"])))
            for k in ("night_start", "night_end"):
                if upd.get(k):
                    hhmm(upd[k])
                    s[k] = "%02d:%02d" % hhmm(upd[k])
            if "auto_limit" in upd:
                s["auto_limit"] = max(1, int(upd["auto_limit"]))
            if isinstance(upd.get("site_pace"), dict):
                from . import pace
                pace.apply_site_pace(s, upd["site_pace"])
            if "paused" in upd:
                s["paused"] = bool(upd["paused"])
            self.save()
        self.tick()
        return s

    def set_schedule(self, pid: str, enabled: bool, time_hhmm: str | None = None, limit=None) -> dict:
        with self.lock:
            cur = self.data["schedules"].get(pid) or {}
            sc = dict(cur)
            sc["enabled"] = bool(enabled)
            if time_hhmm:
                sc["time"] = "%02d:%02d" % hhmm(time_hhmm)
            sc.setdefault("time", "06:00")
            sc["limit"] = int(limit) if limit not in (None, "") else sc.get("limit") or self.data["settings"]["auto_limit"]
            if enabled and (not cur.get("enabled") or cur.get("time") != sc["time"]):
                sc["since"] = now_s()  # пропущенные до включения моменты не догоняем
            self.data["schedules"][pid] = sc
            self.save()
        return sc

    def schedule_view(self, pid: str) -> dict | None:
        sc = self.data["schedules"].get(pid)
        if not sc:
            return None
        v = dict(sc)
        if sc.get("enabled"):
            v["next_at"] = now_s(next_due(sc["time"]) if last_due(sc["time"]) <= max(
                parse_t(sc.get("last_run")) or dt.datetime.min, parse_t(sc.get("since")) or dt.datetime.min)
                else last_due(sc["time"]))
        return v

    # ---------- воркер ----------
    def recover(self) -> None:
        """После перезапуска: прерванные загрузки — снова в очередь (докачка), печать — без автоповтора."""
        with self.lock:
            for t in self.data["tasks"]:
                if t["state"] == "running":
                    if t["kind"] == "download":
                        t["state"] = "waiting"
                        t["resumed"] = t.get("resumed", 0) + 1
                        t["job"] = uuid.uuid4().hex[:8]
                    else:
                        t.update(state="error", finished_at=now_s(),
                                 result={"ok": False, "error": "interrupted",
                                         "message": "сервер перезапустился во время печати — проверьте лоток; "
                                                    "автоповтора нет"})
                t.pop("stopping", None)
            self.save()

    def start(self) -> None:
        self.recover()
        threading.Thread(target=self._loop, daemon=True, name="queue").start()

    def _loop(self) -> None:
        n = 0
        while True:
            try:
                self.tick()
                if self.scheduler_on and n % 15 == 0:
                    self.check_schedules()
            except Exception:  # noqa: BLE001
                traceback.print_exc()
            n += 1
            time.sleep(2)

    def tick(self) -> None:
        with self.lock:
            now = dt.datetime.now()
            for t in self.data["tasks"]:
                if t["state"] == "scheduled" and t["kind"] == "download" and parse_t(t["not_before"]) <= now:
                    t["state"] = "waiting"
            if self.hold:
                return
            # печать: только подтверждённые кнопкой и только когда наступило время
            if not any(t["kind"] == "print" and t["state"] == "running" for t in self.data["tasks"]):
                for t in sorted(self.data["tasks"], key=lambda x: x["order"]):
                    if t["kind"] == "print" and t["state"] == "scheduled" and t.get("confirmed_at") and \
                            parse_t(t["not_before"]) <= now:
                        self._start(t)
                        break
            if self.data["settings"].get("paused"):
                return
            running = [t for t in self.data["tasks"] if t["kind"] == "download" and t["state"] == "running"]
            slots = int(self.data["settings"].get("concurrency") or 1) - len(running)
            busy_keys = {self.key(t) for t in running}
            for t in sorted(self.data["tasks"], key=lambda x: x["order"]):
                if slots <= 0:
                    break
                if t["kind"] == "download" and t["state"] == "waiting" and self.key(t) not in busy_keys:
                    self._start(t)
                    busy_keys.add(self.key(t))
                    slots -= 1

    def _start(self, t: dict) -> None:
        jid = t.get("job") or uuid.uuid4().hex[:8]
        t["job"] = jid
        kind = "print" if t["kind"] == "print" else (t.get("sub") or "run")
        job = {"id": jid, "kind": kind, "state": "running", "stage": "queued", "done": 0, "total": 0, "log": [],
               "result": None, "started": time.time(), "task": t["id"]}
        self.jobs[jid] = job
        t.update(state="running", started_at=now_s(), progress={})
        self.ctrl[t["id"]] = {}
        self.save()
        threading.Thread(target=self._run, args=(t, job), daemon=True, name=f"task-{t['id']}").start()

    def _progress_save(self, t, job) -> None:
        t["progress"] = {k: job.get(k) for k in ("stage", "done", "total", "ch_i", "ch_n", "ch_label")}
        if time.time() - self._last_save > 3:
            self.save()

    def _run(self, t: dict, job: dict) -> None:
        ctrl = self.ctrl.setdefault(t["id"], {})

        def check():
            if ctrl.get("stop"):
                raise Interrupted(ctrl["stop"])

        def progress(stage, done, total):
            check()
            job.update(stage=stage, done=done, total=total)
            self._progress_save(t, job)

        def chapter_progress(i, n, label):
            check()
            job.update(ch_i=i, ch_n=n, ch_label=label)
            self._progress_save(t, job)

        def log(*x):
            job["log"].append(" ".join(map(str, x)))
            del job["log"][:-300]

        try:
            if t["kind"] == "print":
                res = self.executors["print"](t, log=log)
            else:
                res = self.executors["download"](t, progress=progress, chapter_progress=chapter_progress, log=log)
            state = classify(res)
            if ctrl.get("stop") == "cancel" and state != "done":
                state = "cancelled"  # отмену нажали, пока шёл запрос к сайту
        except Interrupted as e:
            state = "paused" if e.action == "pause" else "cancelled"
            res = {"ok": False, "error": state, "message": "пауза — продолжите, докачка с места остановки"
                   if state == "paused" else "отменено; уже скачанное осталось"}
            log("[queue]", res["message"])
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            state = "error"
            res = {"ok": False, "error": "error", "message": f"{type(e).__name__}: {e}"}
        job.update(result=res, stage="done", state="done")
        with self.lock:
            t.pop("stopping", None)
            t["state"] = state
            t["result"] = compact(res)
            t["progress"] = {k: job.get(k) for k in ("stage", "done", "total", "ch_i", "ch_n", "ch_label")}
            t["log_tail"] = job["log"][-8:]
            if state == "cancelled":
                t.setdefault("cancel_note", "отменено вручную")
            if state != "paused":
                t["finished_at"] = now_s()
            else:
                t["started_at"] = None
                t["job"] = uuid.uuid4().hex[:8]
            self.ctrl.pop(t["id"], None)
            self._after(t, res)
            self.save()
        self.log(f"[queue] {t['kind']} «{t['title']}» -> {LABEL[state]}")
        self.tick()

    def _after(self, t: dict, res: dict) -> None:
        """Связанные задачи печати «после скачивания» -> «ждёт подтверждения» (сами НЕ печатают)."""
        if t["kind"] != "download":
            return
        if t.get("project") and t["state"] == "done" and t.get("sub") == "update":
            sc = self.data["schedules"].get(t["project"])
            if sc and (sc.get("last_result") or {}).get("action") == "need_choice":
                sc["last_result"] = dict(sc["last_result"], action="resolved", resolved_at=now_s())
        for p in self.data["tasks"]:
            if p["kind"] != "print" or p["state"] != "waiting_dl" or p.get("after") != t["id"]:
                continue
            if t["state"] == "paused":
                continue
            if t["state"] != "done":
                p.update(state="cancelled", finished_at=now_s(),
                         cancel_note=f"загрузка не завершилась ({LABEL[t['state']]}) — печать не готовилась")
                continue
            items = self.items_after(t, res) if self.items_after else []
            if items:
                p["items"] = items
                p["title"] = "Печать: " + ", ".join(i.get("title") or i["name"] for i in items)[:160]
                p["state"] = "confirm"
                p["ready_at"] = now_s()
            else:
                p.update(state="cancelled", finished_at=now_s(), cancel_note="после загрузки нет собранных листов")

    # ---------- автообновление ----------
    def check_schedules(self, now: dt.datetime | None = None) -> list:
        started = []
        with self.lock:
            for pid, sc in self.data["schedules"].items():
                if not sc.get("enabled") or pid in self.checking:
                    continue
                due = last_due(sc["time"], now)
                since = max(parse_t(sc.get("since")) or dt.datetime.min, parse_t(sc.get("last_run")) or dt.datetime.min)
                if due <= since:
                    continue
                if any(t["kind"] == "download" and t.get("project") == pid and t["state"] in ACTIVE
                       for t in self.data["tasks"]):
                    sc["last_run"] = now_s(now)
                    sc["last_result"] = {"at": now_s(now), "action": "skip", "message": "обновление уже в очереди"}
                    continue
                self.checking.add(pid)
                started.append(pid)
                threading.Thread(target=self._auto_check, args=(pid, due), daemon=True).start()
            if started:
                self.save()
        return started

    def _auto_check(self, pid: str, due: dt.datetime) -> None:
        from .sources.base import AuthRequired
        r = {"at": now_s(), "due": now_s(due)}
        try:
            plan = self.planner(pid)
            sc = self.data["schedules"].get(pid) or {}
            limit = int(sc.get("limit") or self.data["settings"]["auto_limit"])
            n = plan["new_total"]
            r.update(new=n, limit=limit)
            if n == 0 and not any(V.get("bundle_action") for V in plan["volumes"]):
                r.update(action="none", message="новых глав нет")
            elif n <= limit:
                vols = plan["todo_volumes"]
                t = self.add("download", f"Автообновление: {plan['title']}", {"project": pid, "volumes": vols},
                             sub="update", project=pid, origin="auto")
                r.update(action="queued", task=t["id"], volumes=vols,
                         message=f"новых глав {n} — поставлено в очередь")
            else:
                r.update(action="need_choice", message=f"есть новые: {n} (больше лимита {limit}) — нужен выбор томов")
        except AuthRequired as e:
            r.update(action="auth", message=str(e))
        except Exception as e:  # noqa: BLE001
            r.update(action="error", message=f"{type(e).__name__}: {e}")
        with self.lock:
            sc = self.data["schedules"].get(pid)
            if sc is not None:
                sc["last_run"] = now_s()
                sc["last_result"] = r
            self.checking.discard(pid)
            self.save()
        self.log(f"[auto] {pid}: {r.get('message')}")

    # ---------- сводки ----------
    def counts(self) -> dict:
        c: dict = {}
        for t in self.data["tasks"]:
            c[t["state"]] = c.get(t["state"], 0) + 1
        active = sum(c.get(s, 0) for s in ACTIVE)
        nxt = sorted(t["not_before"] for t in self.data["tasks"] if t["state"] == "scheduled" and t.get("not_before"))
        return {"by_state": c, "active": active, "running": c.get("running", 0), "waiting": c.get("waiting", 0),
                "scheduled": c.get("scheduled", 0), "confirm": c.get("confirm", 0), "next_at": nxt[0] if nxt else None,
                "hold": self.hold, "paused": bool(self.data["settings"].get("paused"))}

    def view(self, t: dict) -> dict:
        v = dict(t)
        v["state_label"] = LABEL.get(t["state"], t["state"])
        if t["state"] == "running" and t.get("job") in self.jobs:
            j = self.jobs[t["job"]]
            v["progress"] = {k: j.get(k) for k in ("stage", "done", "total", "ch_i", "ch_n", "ch_label")}
            v["log_tail"] = j["log"][-3:]
        if t["kind"] == "download" and t["state"] in ("waiting", "scheduled"):
            v["position"] = self.position(t)
        return v
