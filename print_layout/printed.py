"""Отметки «напечатано»: журнал реальных печатей (print_out/a4/<сборка>/prints.json, пишет printing.record_print)
+ ручные отметки (print_out/print_marks.json) -> статус главы/склейки/тома.

print_marks.json: {"<глава или склейка>": {"state": "printed"|"unprinted", "at", "sheets": [..]|null, "note"}}
  printed   — напечатано (в том числе вне панели); sheets=null -> все листы.
  unprinted — снять отметку: записи prints.json до этого момента не учитываются (сами записи не удаляются).
Связь склейка <-> главы: склейка напечатана -> её главы напечатаны (частично -> по листам, на которые попали
страницы главы); все главы склейки напечатаны -> склейка тоже; часть глав -> склейка «частично».
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

_LOCK = threading.Lock()


STATE_DIR: list = []  # сервер может задать другой каталог (--state-dir) для тестового экземпляра


def marks_path(out_root: Path) -> Path:
    return (Path(STATE_DIR[0]) if STATE_DIR else Path(out_root).parent) / "print_marks.json"


def _read(p: Path, default):
    from .fscache import read_json
    try:
        data = read_json(p)
    except OSError:
        return default
    return default if data is None else data


def load_marks(out_root: Path) -> dict:
    return _read(marks_path(out_root), {})


def set_mark(out_root: Path, name: str, printed: bool, sheets=None, note: str | None = None) -> dict:
    with _LOCK:
        m = load_marks(out_root)
        prev = m.get(name) or {}
        # снять свою ручную отметку = просто погасить её (история остаётся); снять напечатанное в панели =
        # «unprinted»: записи prints.json до этого момента не считаются (сами записи не трогаем)
        state = "printed" if printed else ("cleared" if prev.get("state") == "printed" and not own_prints(out_root, name, prev)
                                           else "unprinted")
        rec = {"state": state, "at": time.strftime("%Y-%m-%d %H:%M:%S"),
               "sheets": sorted({int(s) for s in sheets}) if sheets else None}
        if note:
            rec["note"] = note
        if prev:
            rec["history"] = (prev.get("history") or [])[-9:] + [{k: prev.get(k) for k in ("state", "at", "sheets")}]
        m[name] = rec
        p = marks_path(out_root)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(m, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(p)
        return rec


def own_prints(out_root: Path, name: str, mark: dict | None = None) -> list:
    """Реальные печати из prints.json, не погашенные отметкой «unprinted»."""
    cutoff = (mark or {}).get("at") if (mark or {}).get("state") == "unprinted" else None
    return [e for e in _read(Path(out_root) / name / "prints.json", []) if not cutoff or (e.get("at") or "") > cutoff]


def _manifest(out_root: Path, name: str) -> dict | None:
    return _read(Path(out_root) / name / "manifest.json", None)


def own_status(out_root: Path, name: str, marks: dict) -> dict:
    man = _manifest(out_root, name)
    total = man["sheets"] if man else None
    allset = set(range(1, total + 1)) if total else set()
    mark = marks.get(name) or {}
    cutoff = mark.get("at") if mark.get("state") == "unprinted" else None
    got, at, full = set(), None, False
    for e in _read(Path(out_root) / name / "prints.json", []):
        if cutoff and (e.get("at") or "") <= cutoff:
            continue
        sh = e.get("sheets")
        if isinstance(sh, list):
            got |= {int(x) for x in sh if isinstance(x, int) or (isinstance(x, str) and x.strip().isdigit())}  # t303: нечисловые отметки (напр. «cover t246») не роняют статусы
        elif isinstance(sh, int) and total and sh >= total:
            got |= allset
        at = max(at or "", e.get("at") or "") or at
    manual = mark.get("state") == "printed"
    if manual:
        if mark.get("sheets"):
            got |= set(mark["sheets"])
        else:
            full = True
            got |= allset
        at = max(at or "", mark.get("at") or "")
    if total:
        got &= allset
        full = full or (bool(got) and got >= allset)
    state = "printed" if full else "partial" if got else "none"
    return {"state": state, "printed": len(got) if total else None, "total": total,
            "sheets": sorted(got), "at": at, "manual": manual, "unmarked_at": cutoff, "source": "own"}


def _bundle_sheet_chapters(man: dict) -> dict:
    """лист -> множество глав склейки, чьи страницы на нём (по сквозной нумерации страниц)."""
    parts = (man.get("bundle") or {}).get("chapters") or []
    out, k = {}, 0
    for s in man.get("sheet_list") or []:
        chs = set()
        for nm in s.get("pages") or []:
            if str(nm).split("/")[-1] == "cover.png":
                continue
            k += 1
            for p in parts:
                if p["first_page"] <= k <= p["last_page"]:
                    chs.add(p["chapter"])
        out[s["index"]] = chs
    return out


def status_map(lib: dict, out_root: Path, marks: dict | None = None) -> dict:
    marks = load_marks(out_root) if marks is None else marks
    st = {n: own_status(out_root, n, marks) for n in list(lib["chapters"]) + list(lib["bundles"])}
    # склейка -> главы
    for bid, b in lib["bundles"].items():
        bs = st[bid]
        if bs["state"] == "none":
            continue
        man = _manifest(out_root, bid) or {}
        sheet_ch = _bundle_sheet_chapters(man) if man else {}
        for ch in b.get("chapters") or []:
            if ch not in st or st[ch]["state"] == "printed":
                continue
            need = {i for i, chs in sheet_ch.items() if ch in chs}
            have = need & set(bs["sheets"])
            if bs["state"] == "printed" or (need and have >= need):
                st[ch] = dict(st[ch], state="printed", at=bs["at"], source="bundle", via=bid)
            elif have or (not need and bs["state"] == "partial"):
                st[ch] = dict(st[ch], state="partial", source="bundle", via=bid,
                              via_sheets=[len(have), len(need)] if need else None)
    # главы -> склейка
    for bid, b in lib["bundles"].items():
        chs = [c for c in b.get("chapters") or [] if c in st]
        if not chs or st[bid]["state"] == "printed":
            continue
        own_ch = [st[c] for c in chs if st[c].get("source") != "bundle"]
        full = [s for s in own_ch if s["state"] == "printed"]
        if len(full) == len(chs):
            st[bid] = dict(st[bid], state="printed", at=max(s["at"] or "" for s in full), source="chapters")
        elif own_ch and any(s["state"] != "none" for s in own_ch) and st[bid]["state"] == "none":
            st[bid] = dict(st[bid], state="partial", source="chapters",
                           via_chapters=[len(full), len(chs)])
    return st


def history(lib: dict, out_root: Path, marks: dict | None = None, limit: int = 100) -> list:
    """Журнал печати для страницы очереди: реальные печати (prints.json) + ручные отметки."""
    marks = load_marks(out_root) if marks is None else marks
    rows = []
    titles = {n: " · ".join(x for x in ((lib["projects"].get(c.get("project")) or {}).get("title"), c.get("title") or n) if x)
              for n, c in lib["chapters"].items()}
    titles.update({b: r.get("title") or b for b, r in lib["bundles"].items()})
    for n in titles:
        for e in _read(Path(out_root) / n / "prints.json", []):
            sh = e.get("sheets")
            rows.append({"at": e.get("at"), "name": n, "title": titles[n], "kind": "print", "printer": e.get("printer"),
                         "sheets": sh if isinstance(sh, list) else None, "count": len(sh) if isinstance(sh, list) else sh})
    for n, m in marks.items():
        for h in (m.get("history") or []) + [m]:
            rows.append({"at": h.get("at"), "name": n, "title": titles.get(n, n), "kind": "mark_" + h.get("state", ""),
                         "sheets": h.get("sheets"), "count": len(h["sheets"]) if h.get("sheets") else None})
    rows.sort(key=lambda r: r.get("at") or "", reverse=True)
    return rows[:limit]
