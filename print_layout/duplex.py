"""Двусторонняя печать на принтере без автопереворота (Canon MP220) и настройки печати.

Сторона листа согласована с метками «л.N · 1/2» (layout.side_of): лист сборки i -> бумажный лист (i+1)//2,
нечётный i — лицевая (сторона 1), чётный — оборот (2).

Ручной дуплекс: проход 1 печатает лицевые всех выбранных бумажных листов; задача переходит в «ждёт переворота»
(print_out/duplex_pending.json); проход 2 (обороты) — ТОЛЬКО по кнопке «Перевернул, печатать обороты».

MP220 (задний лоток, выход вперёд печатью ВВЕРХ): после прохода 1 первый лист лежит внизу пачки, последний сверху.
Пачку переворачивают как страницу книги (вокруг длинного края, к себе) и кладут обратно в задний лоток
напечатанным вниз/от себя: теперь лист 1 — передний, его принтер берёт первым. Поэтому порядок оборотов по
умолчанию ПРЯМОЙ (1, 2, 3…), без поворота. Если пачку перекладывают иначе — настройки back_order=reverse и
back_rotate=true (поворот оборота на 180°).
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path

BLANK = None  # пустая страница: протянуть лист без печати
DEFAULTS = {"duplex": "manual", "back_order": "forward", "back_rotate": False,
            "quality": "high", "mono": True, "descreen": False,
            # имя профиля калибровки листа (print_calibration). «none» — без поправки.
            "calibration": "ML-2015 80g"}  # quality: high|standard (DEVMODE PrintQuality -4|-3); mono: ч/б + лист в оттенках серого
QUALITIES = ("high", "standard")
MODES = ("off", "manual", "auto")
NO_AUTO = ("MP220", "MP230", "MP250", "MP280", "MP150", "MP160", "MP210")


def _cfg_path() -> Path:
    from .site_requests import CONFIG
    return CONFIG


def settings() -> dict:
    p = _cfg_path()
    try:
        cfg = json.loads(p.read_text(encoding="utf-8-sig")) if p.is_file() else {}
    except ValueError:
        cfg = {}
    return {**DEFAULTS, **(cfg.get("print") or {})}


def save_settings(upd: dict) -> dict:
    p = _cfg_path()
    try:
        cfg = json.loads(p.read_text(encoding="utf-8-sig")) if p.is_file() else {}
    except ValueError:
        raise ValueError("config.json повреждён — не перезаписываю")
    cur = {**DEFAULTS, **(cfg.get("print") or {})}
    if upd.get("duplex") in MODES:
        cur["duplex"] = upd["duplex"]
    if upd.get("back_order") in ("forward", "reverse"):
        cur["back_order"] = upd["back_order"]
    if "back_rotate" in upd:
        cur["back_rotate"] = bool(upd["back_rotate"])
    if upd.get("quality") in QUALITIES:
        cur["quality"] = upd["quality"]
    if "mono" in upd:
        cur["mono"] = bool(upd["mono"])
    if "descreen" in upd:
        cur["descreen"] = bool(upd["descreen"])
    if "printer" in upd:
        # id из списка панели. Пусто — забыть выбор. Остальные ключи print.* не трогаем.
        v = str(upd.get("printer") or "").strip()
        if v:
            cur["printer"] = v[:120]
        else:
            cur.pop("printer", None)
    if "calibration" in upd or "calibration_profiles" in upd:
        from .print_calibration import normalize_name, normalize_profiles
        if "calibration_profiles" in upd:
            extra = normalize_profiles(upd.get("calibration_profiles"))
            if extra:
                cur["calibration_profiles"] = extra
            else:
                cur.pop("calibration_profiles", None)
        if "calibration" in upd:
            cur["calibration"] = normalize_name(upd.get("calibration"), cur.get("calibration_profiles"))
    cfg["print"] = cur
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)
    try:
        from .fscache import invalidate
        invalidate(p)
    except Exception:  # noqa: BLE001
        pass
    return cur

def effective_settings(printer: str | None = None) -> dict:
    """t395: global print settings with per-printer back_order from profile when available.
    Accepts UI printer id (p-…) or Windows name; resolves to name before profile match."""
    st = dict(settings())
    try:
        from .printing import resolve_printer
        name = resolve_printer(printer) if printer else None
    except Exception:  # noqa: BLE001
        name = printer
    try:
        from . import printer_profiles as _pp
        st["back_order"] = _pp.back_order_for(name or printer, st.get("back_order") or "forward")
    except Exception:  # noqa: BLE001
        pass
    return st



def leaf(i: int) -> int:
    return (int(i) + 1) // 2


def split(sel: list[int], back_order: str = "forward") -> dict:
    """Выбранные листы сборки -> проходы. fronts/backs: списки номеров листов сборки или None (пустая страница),
    выровненные по бумажным листам; хвостовые пустые обороты в прямом порядке не печатаются (лист просто
    останется в лотке)."""
    sel = sorted({int(x) for x in sel})
    leaves = sorted({leaf(i) for i in sel})
    have = set(sel)
    fronts = [2 * L - 1 if 2 * L - 1 in have else BLANK for L in leaves]
    backs = [2 * L if 2 * L in have else BLANK for L in leaves]
    notes = []
    if back_order == "reverse":
        backs = backs[::-1]
    trail = 0
    while backs and backs[-1] is BLANK:
        backs.pop()
        trail += 1
    if trail:
        notes.append(f"у последн{'его' if trail == 1 else 'их'} {trail} бумажн{'ого листа' if trail == 1 else 'ых листов'} нет оборота — "
                     f"{'он останется' if trail == 1 else 'они останутся'} в лотке, заберите")
    if any(b is BLANK for b in backs):
        notes.append("часть оборотов пустая — принтер протянет такие листы без печати, чтобы порядок не сбился")
    if any(f is BLANK for f in fronts):
        notes.append("у части листов выбран только оборот — лицевая сторона пройдёт пустой")
    return {"paper": len(leaves), "leaves": leaves, "fronts": fronts, "backs": backs, "notes": notes,
            "front_sheets": [x for x in fronts if x], "back_sheets": [x for x in backs if x]}


def _sheet_word(n: int) -> str:
    n10, n100 = abs(n) % 10, abs(n) % 100
    if n10 == 1 and n100 != 11:
        return "лист"
    if 2 <= n10 <= 4 and not 12 <= n100 <= 14:
        return "листа"
    return "листов"


def _nums(xs: list[int]) -> str:
    return ", ".join(str(x) for x in xs) if xs else "—"


def selection_plan(sides: list[int], back_order: str = "forward") -> dict:
    """Выбранные стороны сборки (нечёт — лицо, чёт — оборот) -> что печатать.

    Обе стороны есть в выборе: как обычный ручной дуплекс (сначала лица, после переворота обороты).
    Порядок оборота берётся из переданного back_order и здесь не записывается.
    Только лица или только обороты: печатается эта сторона, без второй и без ожидания переворота.
    """
    if back_order not in ("forward", "reverse"):
        back_order = "forward"
    clean = sorted({int(x) for x in sides if int(x) > 0})
    if not clean:
        raise ValueError("не выбрано ни одной стороны")
    fronts = [i for i in clean if i % 2 == 1]
    backs = [i for i in clean if i % 2 == 0]
    front_leaves = [(i + 1) // 2 for i in fronts]
    back_leaves = [(i + 1) // 2 for i in backs]
    leaves = sorted(set(front_leaves) | set(back_leaves))
    paper = f"{len(leaves)} {_sheet_word(len(leaves))}"
    if fronts and backs:
        kind = "both"
        sp = split(clean, back_order)
        order = "с последнего листа" if back_order == "reverse" else "в порядке лиц"
        summary = (f"{paper}: сначала лица ({_nums(front_leaves)}), "
                   f"после подтверждения переворота обороты ({_nums(back_leaves)}), {order}")
        notes = list(sp["notes"])
    elif fronts:
        kind = "front"
        sp = None
        summary = f"{paper}: только лица ({_nums(front_leaves)})"
        notes = []
    else:
        kind = "back"
        sp = None
        order = "с последнего листа" if back_order == "reverse" else "в прямом порядке"
        summary = f"{paper}: только обороты ({_nums(back_leaves)}), {order}"
        notes = []
    return {"kind": kind, "sides": clean, "leaves": leaves, "front_leaves": front_leaves,
            "back_leaves": back_leaves, "paper": len(leaves), "back_order": back_order,
            "notes": notes, "summary": summary,
            "split": {k: sp[k] for k in ("fronts", "backs", "front_sheets", "back_sheets")} if sp else None}


def instruction(st: dict, n_paper: int) -> str:
    if st.get("back_order") == "reverse":
        how = ("Возьмите пачку из выходного лотка, НЕ меняя порядок листов, переверните её напечатанной стороной "
               "от себя и вставьте в задний лоток. Обороты печатаются в обратном порядке (с последнего листа).")
    else:
        how = ("Возьмите всю пачку из выходного лотка (лицевой стороной вверх, лист 1 внизу). Переверните её как "
               "страницу книги — вокруг длинного края — и вставьте в задний лоток напечатанным от себя так, чтобы "
               "край, вошедший в принтер первым (на листе он отмечен стрелкой «подача»), снова вошёл первым. "
               "Лист 1 окажется передним, принтер возьмёт его первым.")
    rot = " Оборот повёрнут на 180° (настройка «перевернуть оборот»)." if st.get("back_rotate") else ""
    b = st.get("back_offset_mm") or {}
    if b.get("x") or b.get("y"):
        rot += f" Поправка оборота: x={b.get('x', 0)}, y={b.get('y', 0)} мм."
    return f"{how}{rot} Бумажных листов: {n_paper}."


# ---------- задачи «ждёт переворота» ----------
def _pending_path(out_root: Path) -> Path:
    return Path(out_root).parent / "duplex_pending.json"


def load_pending(out_root: Path) -> list:
    p = _pending_path(out_root)
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else []
    except ValueError:
        return []


def _save_pending(out_root: Path, items: list) -> None:
    p = _pending_path(out_root)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def add_pending(out_root: Path, name: str, title: str, sp: dict, st: dict, dry: bool, origin: str,
                print_opts: dict | None = None, extra: dict | None = None) -> dict:
    items = load_pending(out_root)
    rec = {"id": uuid.uuid4().hex[:8], "name": name, "title": title, "state": "flip",
           "created_at": time.strftime("%Y-%m-%d %H:%M:%S"), "origin": origin, "dry_run": dry,
           "paper": sp["paper"], "front_sheets": sp["front_sheets"], "backs": sp["backs"],
           "back_sheets": sp["back_sheets"], "notes": sp["notes"], "settings": st,
           "instruction": instruction(st, sp["paper"]),
           "print_opts": print_opts or {},  # quality/mono лицевых — по умолчанию и для оборотов
           "boot": BOOT_ID}
    if extra:  # t347: tetrad {t, n, key, ...} - печать по тетрадям
        rec.update(extra)
    items.append(rec)
    _save_pending(out_root, items)
    # t327: новая печать становится текущей; пробная (dry-run) не вытесняет настоящую текущую
    cid = current_id(out_root)
    cur = next((x for x in items if x["id"] == cid), None) if cid else None
    if not (dry and cur and not cur.get("dry_run")):
        set_current(rec["id"])
    return rec


def finish_pending(out_root: Path, pid: str, state: str) -> dict:
    items = load_pending(out_root)
    rec = next((x for x in items if x["id"] == pid), None)
    if not rec:
        raise KeyError(f"нет задачи переворота {pid}")
    if rec["state"] != "flip":
        raise ValueError(f"задача уже {rec['state']}")
    rec["state"] = state
    rec["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _save_pending(out_root, items)
    return rec


def update_pending(out_root: Path, pid: str, **fields) -> dict:
    """Обновить поля активной записи (порционная печать оборота: chunk)."""
    items = load_pending(out_root)
    rec = next((x for x in items if x["id"] == pid), None)
    if not rec:
        raise KeyError(f"нет записи переворота {pid}")
    rec.update(fields)
    _save_pending(out_root, items)
    return rec


def active_pending(out_root: Path) -> list:
    return [x for x in load_pending(out_root) if x["state"] == "flip"]


# ---------- t327: какая из «ждущих переворота» печатей — ТЕКУЩАЯ ----------
# Окно переворота и печать оборота привязаны к одной записи: той, чьё лицо печаталось последним В ЭТОМ запуске сервера.
# Всё остальное (записи прошлых запусков, вытесненные новой печатью, пробные при настоящей текущей) — «висящее»:
# оно не показывается как окно переворота и не печатает обороты, пока пользователь явно не нажмёт «Возобновить <тайтл>».
# Состояние хранится только в памяти процесса: после перезапуска сервера текущей нет, а всё записанное на диске —
# висящее (само не возобновляется никогда).
BOOT_ID = uuid.uuid4().hex[:8]
_CUR_L = threading.Lock()
_CUR: dict = {"id": None}


def set_current(pid: str | None) -> None:
    with _CUR_L:
        _CUR["id"] = pid


def current_id(out_root: Path | None = None) -> str | None:
    """id текущей записи, если она ещё ждёт переворота (иначе None)."""
    with _CUR_L:
        cid = _CUR["id"]
    if not cid:
        return None
    if out_root is None:
        return cid
    return cid if any(x["id"] == cid for x in active_pending(out_root)) else None


def is_stale(out_root: Path, rec: dict) -> bool:
    return rec.get("id") != current_id(out_root)


def stale_reason(rec: dict) -> str:
    if rec.get("boot") != BOOT_ID:
        return "осталась от прошлого запуска программы"
    return "после неё началась другая печать"


def flip_view(out_root: Path, rec: dict) -> dict:
    """Запись для окна переворота: поля как в файле + stale / stale_reason / current."""
    cid = current_id(out_root)
    st = rec.get("id") != cid
    return {**rec, "stale": st, "stale_reason": stale_reason(rec) if st else "", "current": rec.get("id") == cid}


def pending_ordered(out_root: Path) -> list:
    """Активные записи: текущая первой, затем висящие (новее раньше)."""
    items = [flip_view(out_root, x) for x in active_pending(out_root)]
    items.sort(key=lambda x: x.get("created_at") or "", reverse=True)
    items.sort(key=lambda x: not x["current"])  # устойчиво: текущая первой
    return items


def supports_auto(printer: str | None) -> bool:
    """Драйвер умеет дуплекс (DeviceCapabilities DC_DUPLEX)."""
    if not printer:
        return False
    # Драйвер Canon MP220 отвечает DC_DUPLEX=1 (у него есть программный «ручной» дуплекс), но модуля автопереворота у
    # принтера нет — такие модели исключаем явно. Можно переопределить: config.json → print.auto_duplex_ok: true.
    if any(m in printer.upper() for m in NO_AUTO) and not settings().get("auto_duplex_ok"):
        return False
    try:
        import win32print
        DC_DUPLEX = 7
        return win32print.DeviceCapabilities(printer, "", DC_DUPLEX) == 1
    except Exception:  # noqa: BLE001
        return False
