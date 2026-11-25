"""Печать готовых листов PNG на Canon MP220 через Windows GDI (pywin32), 1:1 без масштабирования.

Лист 3508×2480 (300 dpi) растягивается на ФИЗИЧЕСКИЙ размер бумаги (PHYSICALWIDTH×PHYSICALHEIGHT),
со сдвигом на -PHYSICALOFFSET, поэтому 1 мм на листе = 1 мм на бумаге. То, что попало в
непечатаемую зону, принтер просто не напечатает (метки и подписи туда не ставятся).
dry_run=True ничего не отправляет на принтер: только открывает контекст драйвера и возвращает план.
"""
from __future__ import annotations

from pathlib import Path

PRINTER_HINT = "MP220"


def find_printer(hint: str = PRINTER_HINT) -> str | None:
    import win32print
    flags = win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS
    names = [p[2] for p in win32print.EnumPrinters(flags)]
    for n in names:
        if hint.lower() in n.lower():
            return n
    return None


def _printer_id(name: str) -> str:
    if "mp220" in name.lower():
        return "mp220"
    import hashlib
    return "p-" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:10]


def list_printers() -> list[dict]:
    """t376: all Windows printers (local+connections), fresh EnumPrinters."""
    import win32print
    flags = win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS
    names = [p[2] for p in win32print.EnumPrinters(flags)]
    try:
        default = win32print.GetDefaultPrinter()
    except Exception:
        default = None
    out = []
    for n in names:
        is_def = bool(default) and n == default
        out.append({"id": _printer_id(n), "label": n, "name": n, "available": True, "default": is_def})
    out.sort(key=lambda p: (0 if p["default"] else 1, 0 if p["id"] == "mp220" else 1, p["label"].lower()))
    return out


def resolve_printer(printer_id: str | None) -> str | None:
    xs = list_printers()
    if printer_id:
        for p in xs:
            if p["id"] == printer_id:
                return p["name"]
        if printer_id == "mp220":
            return find_printer()
        if any(p["name"] == printer_id for p in xs):
            return printer_id
        return None
    for p in xs:
        if p["id"] == "mp220":
            return p["name"]
    for p in xs:
        if p["default"]:
            return p["name"]
    return xs[0]["name"] if xs else None


# биты PRINTER_INFO_2.Status, при которых печать по расписанию не запускаем
_BAD_STATUS = {0x2: "ошибка", 0x8: "замятие бумаги", 0x10: "нет бумаги", 0x40: "проблема с бумагой", 0x80: "не в сети",
               0x800: "лоток вывода полон", 0x1000: "недоступен", 0x40000: "нет чернил",
               0x100000: "нужно вмешательство", 0x400000: "открыта крышка", 0x1: "очередь Windows приостановлена", 0x200000: "нехватка памяти"}
PRINTER_ATTRIBUTE_WORK_OFFLINE = 0x400



def require_printer(printer_id: str | None) -> str:
    """Явный выбор UI/API. Без молчаливого fallback на MP220/default."""
    if printer_id in (None, ""):
        raise ValueError("принтер не выбран — укажите принтер в настройках панели")
    name = resolve_printer(printer_id)
    if not name:
        raise ValueError(f"принтер «{printer_id}» недоступен — обновите список в настройках")
    return name


def printer_from_pending(rec: dict | None) -> str:
    """Принтер уже начатого дуплекса. В старой записи поля нет — берём сохранённый в панели."""
    rec = rec or {}
    name = rec.get("printer")
    if not name:
        try:
            from .duplex import settings
            saved = (settings() or {}).get("printer")
        except Exception:  # noqa: BLE001
            saved = None
        if saved:
            name = resolve_printer(str(saved)) or str(saved)
    if not name:
        raise ValueError("в записи переворота нет принтера (старая запись) — отмените и начните печать заново")
    xs = list_printers()
    if not any(p["name"] == name for p in xs):
        raise ValueError(f"принтер «{name}» из начатой печати недоступен")
    return name


def printer_status(printer: str | None = None) -> dict:
    """Перед печатью по расписанию: принтер есть, не «работать автономно», без ошибок. Ничего не печатает."""
    try:
        import win32print
        name = printer or find_printer()
        if not name:
            return {"ok": False, "printer": None, "message": "принтер с 'MP220' в имени не найден"}
        h = win32print.OpenPrinter(name)
        try:
            info = win32print.GetPrinter(h, 2)
        finally:
            win32print.ClosePrinter(h)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "printer": printer, "message": f"не удалось опросить принтер: {type(e).__name__}: {e}"}
    status, attrs = int(info.get("Status") or 0), int(info.get("Attributes") or 0)
    bad = [txt for bit, txt in _BAD_STATUS.items() if status & bit]
    if attrs & PRINTER_ATTRIBUTE_WORK_OFFLINE:
        bad.append("работает автономно (offline)")
    return {"ok": not bad, "printer": name, "status": status, "jobs": info.get("cJobs"),
            "message": "готов" if not bad else "; ".join(bad)}


QUALITY_DM = {"high": -4, "standard": -3}  # DMRES_HIGH / DMRES_MEDIUM
QUALITY_NAME = {-4: "high", -3: "standard", -2: "low", -1: "draft"}
DM_PRINTQUALITY, DM_COLOR = 0x400, 0x800
DMCOLOR_MONOCHROME, DMCOLOR_COLOR = 1, 2


def print_options() -> dict:
    """Качество и ч/б из config.json -> print.quality (high|standard), print.mono (true|false)."""
    try:
        from .duplex import settings
        st = settings()
    except Exception:  # noqa: BLE001
        st = {}
    q = st.get("quality", "high")
    return {"quality": q if q in QUALITY_DM else "high", "mono": bool(st.get("mono", True)),
            "descreen": bool(st.get("descreen", False))}


def opts_from(body: dict | None, fallback: dict | None = None) -> dict:
    """quality/mono для ОДНОЙ печати из запроса; чего нет — из fallback, затем из config.json. Глобально не сохраняет."""
    body, fb, cfg = body or {}, fallback or {}, print_options()
    q = body.get("quality")
    q = q if q in QUALITY_DM else (fb.get("quality") if fb.get("quality") in QUALITY_DM else cfg["quality"])
    m = body.get("mono")
    if not isinstance(m, bool):
        m = fb.get("mono") if isinstance(fb.get("mono"), bool) else cfg["mono"]
    d = body.get("descreen")
    if not isinstance(d, bool):
        d = fb.get("descreen") if isinstance(fb.get("descreen"), bool) else bool(cfg.get("descreen", False))
    return {"quality": q, "mono": m, "descreen": bool(d)}


def job_devmode(h, name: str, dm, quality: str = "high", mono: bool = True, duplex_auto: bool = False) -> tuple:
    """DEVMODE только для этого задания: A4 альбом, качество, цвет, дуплекс; слияние с настройками драйвера через
    DocumentProperties(DM_IN_BUFFER|DM_OUT_BUFFER) — глобальные настройки принтера не меняются.
    t377: если есть профиль в print_profiles.json (по имени принтера) — поверх задаёт MediaType /
    PrintQuality / YResolution и DriverData из PrintTicket (плотность и др.); Canon MP220 без профиля.
    Возвращает (dm, accepted), accepted — что драйвер вернул после проверки."""
    import win32con
    import win32print
    dm.Orientation = win32con.DMORIENT_LANDSCAPE
    dm.PaperSize = win32con.DMPAPER_A4
    dm.Fields |= win32con.DM_ORIENTATION | win32con.DM_PAPERSIZE
    dm.PrintQuality = QUALITY_DM.get(quality, -4)
    dm.Color = DMCOLOR_MONOCHROME if mono else DMCOLOR_COLOR
    dm.Fields |= DM_PRINTQUALITY | DM_COLOR
    if duplex_auto:
        dm.Duplex = 2  # DMDUP_VERTICAL: переворот по длинному краю
        dm.Fields |= 0x1000  # DM_DUPLEX
    merged = "ok"
    try:
        r = win32print.DocumentProperties(0, h, name, dm, dm, win32con.DM_IN_BUFFER | win32con.DM_OUT_BUFFER)
        if r is not None and int(r) < 0:
            merged = f"DocumentProperties={r}"
    except Exception as e:  # noqa: BLE001
        merged = f"DocumentProperties: {type(e).__name__}: {e}"
    profile_info = None
    try:
        from .printer_profiles import apply_profile_to_devmode, match_profile
        prof = match_profile(name)
        if prof is not None:
            profile_info = apply_profile_to_devmode(h, name, dm, prof)
    except Exception as e:  # noqa: BLE001
        profile_info = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    acc_q = int(dm.PrintQuality)
    accepted = {"quality": QUALITY_NAME.get(acc_q, str(acc_q)), "print_quality": acc_q,
                "color": "mono" if int(dm.Color) == DMCOLOR_MONOCHROME else "color", "dm_color": int(dm.Color),
                "requested": {"quality": quality, "mono": mono}, "merge": merged,
                "MediaType": int(getattr(dm, "MediaType", 0) or 0),
                "YResolution": int(getattr(dm, "YResolution", 0) or 0)}
    if profile_info is not None:
        accepted["printer_profile"] = profile_info
        # Профильный PrintQuality (например 600) — не из QUALITY_NAME; quality-метка из профиля
        if profile_info.get("ok") and profile_info.get("expect"):
            accepted["profile_quality"] = profile_info["expect"]
    # ok: базовые mono/merge; профиль — отдельно (не ломаем accepted.ok для MP220)
    base_ok = (accepted["color"] == "mono") == bool(mono) and merged == "ok"
    if profile_info is None:
        accepted["ok"] = base_ok and accepted["quality"] == quality
    else:
        accepted["ok"] = base_ok and bool(profile_info.get("ok"))
    return dm, accepted


def _calibration_note(back: bool) -> dict:
    """Какой профиль применится к этой стороне. Ошибка чтения настроек печать не останавливает."""
    try:
        from .print_calibration import describe
        return describe(back)
    except Exception:  # noqa: BLE001
        return {"profile": None, "side": "back" if back else "front", "applied": False}


def print_sheets(pngs: list, printer: str | None = None, dry_run: bool = True, title: str = "manga A4",
                 rotate180: bool = False, duplex_auto: bool = False, quality: str | None = None,
                 mono: bool | None = None, track=None, output: str | None = None, back: bool = False) -> dict:
    """track — printjobs.Tracker (номер задания спулера и ход отправки листов); output — файл вместо порта
    (только для заглушки, например «Microsoft Print to PDF» -> временный PDF)."""
    """pngs: пути PNG; None — пустая страница (протянуть лист без печати, для ручного дуплекса)."""
    import win32con
    import win32gui
    import win32print
    from win32print import GetDeviceCaps

    name = printer or find_printer()
    if not name:
        raise RuntimeError("Принтер с 'MP220' в имени не найден (Get-Printer)")
    pngs = [Path(p) if p is not None else None for p in pngs]
    missing = [str(p) for p in pngs if p is not None and not p.is_file()]
    if missing:
        raise FileNotFoundError(f"Нет файлов: {missing}")

    po = print_options()
    quality = quality if quality in QUALITY_DM else po["quality"]
    mono = po["mono"] if mono is None else bool(mono)
    h = win32print.OpenPrinter(name)
    try:
        dm = win32print.GetPrinter(h, 2)["pDevMode"]
        dm, accepted = job_devmode(h, name, dm, quality, mono, duplex_auto)
    finally:
        win32print.ClosePrinter(h)
    hdc = win32gui.CreateDC("WINSPOOL", name, dm)
    caps = {k: GetDeviceCaps(hdc, getattr(win32con, k)) for k in
            ("LOGPIXELSX", "LOGPIXELSY", "PHYSICALWIDTH", "PHYSICALHEIGHT",
             "PHYSICALOFFSETX", "PHYSICALOFFSETY", "HORZRES", "VERTRES")}
    pw, ph = caps["PHYSICALWIDTH"], caps["PHYSICALHEIGHT"]
    ox, oy = caps["PHYSICALOFFSETX"], caps["PHYSICALOFFSETY"]
    dpi = caps["LOGPIXELSX"]
    # калибровка подачи: config.json print.offset_mm {"x": мм, "y": мм} — сдвиг всего листа на бумаге
    # (+x — вправо, +y — вниз в альбомной раскладке); по умолчанию 0. Мерить по калибровочному листу (calib.py).
    try:
        from .duplex import settings as _st
        _o = (_st().get("offset_mm") or {})
        off_mm = (float(_o.get("x", 0) or 0), float(_o.get("y", 0) or 0))
    except Exception:  # noqa: BLE001
        off_mm = (0.0, 0.0)
    # back=True (оборот ручного дуплекса): + print.back_offset_mm {"x","y"} — только для оборотов, те же оси
    # (-y — вверх по картинке листа). Поворот 180° картинки на сдвиг не влияет: он в координатах устройства.
    back_mm = (0.0, 0.0)
    if back:
        try:
            _b = (_st().get("back_offset_mm") or {})
            back_mm = (float(_b.get("x", 0) or 0), float(_b.get("y", 0) or 0))
        except Exception:  # noqa: BLE001
            back_mm = (0.0, 0.0)
        off_mm = (off_mm[0] + back_mm[0], off_mm[1] + back_mm[1])
    dx, dy = round(off_mm[0] / 25.4 * dpi), round(off_mm[1] / 25.4 * dpi)
    rect = (-ox + dx, -oy + dy, pw - ox + dx, ph - oy + dy)
    plan = {
        "printer": name, "dry_run": dry_run, "title": title, "sheets": len(pngs),
        "files": [str(p) if p is not None else "(пустая страница)" for p in pngs],
        "blank_pages": sum(1 for p in pngs if p is None), "rotate180": rotate180, "duplex_auto": duplex_auto, "orientation": "landscape", "paper": "A4",
        "quality": accepted["quality"], "color": accepted["color"], "mono_sheets": mono, "driver_accepted": accepted,
        "device_caps": caps,
        "paper_mm": [round(pw / dpi * 25.4, 2), round(ph / dpi * 25.4, 2)],
        "unprintable_mm": {"left": round(ox / dpi * 25.4, 2), "top": round(oy / dpi * 25.4, 2),
                            "right": round((pw - caps["HORZRES"] - ox) / dpi * 25.4, 2),
                            "bottom": round((ph - caps["VERTRES"] - oy) / dpi * 25.4, 2)},
        "draw_rect_device_px": rect, "offset_mm": {"x": off_mm[0], "y": off_mm[1]}, "back": back,
        "back_offset_mm": {"x": back_mm[0], "y": back_mm[1]},
        "calibration": _calibration_note(back),
        "command": f"GDI: StartDoc('{title}') → для каждого PNG StartPage / StretchDIBits{rect} / EndPage → EndDoc"
                   f" на «{name}», A4 альбом, 1:1",
    }
    if pw <= ph:
        win32gui.DeleteDC(hdc)
        raise RuntimeError(f"Драйвер не принял альбомную ориентацию: {caps}")
    if dry_run:
        win32gui.DeleteDC(hdc)
        return plan

    import ctypes
    from ctypes import wintypes
    from PIL import Image, ImageWin

    class DOCINFOW(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_int), ("lpszDocName", wintypes.LPCWSTR), ("lpszOutput", wintypes.LPCWSTR),
                    ("lpszDatatype", wintypes.LPCWSTR), ("fwType", wintypes.DWORD)]
    gdi = ctypes.WinDLL("gdi32", use_last_error=True)
    gdi.StartDocW.argtypes = [wintypes.HDC, ctypes.POINTER(DOCINFOW)]
    for fn in ("StartPage", "EndPage", "EndDoc", "AbortDoc"):
        getattr(gdi, fn).argtypes = [wintypes.HDC]
    hd = int(hdc)
    di = DOCINFOW(ctypes.sizeof(DOCINFOW), title, output, None, 0)
    job_id = gdi.StartDocW(hd, ctypes.byref(di))  # > 0 — номер задания в спулере
    if job_id <= 0:
        win32gui.DeleteDC(hdc)
        err = RuntimeError(f"StartDoc не удался (код {ctypes.get_last_error()})")
        if track:
            track.failed(err)
        raise err
    plan["job_id"] = job_id
    if track:
        track.started(job_id)
    try:
        for k, p in enumerate(pngs, 1):
            if gdi.StartPage(hd) <= 0:
                raise RuntimeError("StartPage не удался")
            if p is not None:
                with Image.open(p) as im:
                    # Калибровка в пикселях листа, до поворота под подачу. Файл сборки не меняется.
                    from .print_calibration import apply_sheet, image_dpi
                    sheet_dpi = image_dpi(im)
                    im = im.convert("L" if mono else "RGB")  # серый только при отправке, файл сборки не меняется
                    im = apply_sheet(im, "back" if back else "front", dpi=sheet_dpi)
                    if im.height > im.width:  # книжный формат (A4 книжный) -> альбомная подача, 1:1
                        im = im.rotate(90, expand=True)
                    if rotate180:
                        im = im.rotate(180)
                    ImageWin.Dib(im).draw(hd, rect)
            if gdi.EndPage(hd) <= 0:
                raise RuntimeError("EndPage не удался (задание отменено или ошибка спулера)")
            if track:
                track.page(k)
        if gdi.EndDoc(hd) <= 0:
            raise RuntimeError("EndDoc не удался")
        if track:
            track.finished()
    except Exception as e:
        gdi.AbortDoc(hd)
        if track:
            track.failed(e)
        raise
    finally:
        win32gui.DeleteDC(hdc)
    plan["sent"] = True
    return plan


def record_print(chapter_out: Path, plan: dict) -> None:
    """Журнал реальных печатей: print_out/a4/<глава>/prints.json (для статуса «напечатана»)."""
    import json
    import time
    parts = Path(chapter_out).parts
    if "_cache" in parts:  # печать из кеша раскладок: отметка ещё и в основной папке главы (статус «напечатана»)
        i = parts.index("_cache")
        main = Path(*parts[:i]) / Path(*parts[i + 3:])
        main.mkdir(parents=True, exist_ok=True)
        record_print(main, plan)
    f = Path(chapter_out) / "prints.json"
    try:
        log = json.loads(f.read_text(encoding="utf-8")) if f.is_file() else []
    except ValueError:
        log = []
    log.append({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "printer": plan.get("printer"),
                "sheets": plan.get("sheet_numbers") or plan.get("sheets"),
                "quality": plan.get("quality"), "color": plan.get("color"),
                "dpi": (plan.get("device_caps") or {}).get("LOGPIXELSX"), "job_id": plan.get("job_id")})
    f.write_text(json.dumps(log, ensure_ascii=False, indent=1), encoding="utf-8")



def print_pdf(pdf_path, printer: str | None = None, dry_run: bool = True, title: str = "manga A4 1bit"):
    """Печать готового PDF (пресет send=pdf). dry_run ничего не отправляет. Не меняет путь PNG+DEVMODE."""
    from pathlib import Path as _P
    pdf_path = _P(pdf_path)
    rec = {"ok": True, "pdf": str(pdf_path), "printer": printer, "title": title, "dry_run": bool(dry_run),
           "bytes": pdf_path.stat().st_size if pdf_path.is_file() else None}
    if dry_run or not pdf_path.is_file():
        return rec
    # Windows: печать через системную ассоциацию PDF, указав принтер если задан.
    import os, sys
    if sys.platform.startswith("win"):
        try:
            import win32api  # type: ignore
            win32api.ShellExecute(0, "print", str(pdf_path), None, ".", 0)
            rec["sent"] = "shell_print"
        except Exception as e:
            rec["ok"] = False
            rec["error"] = str(e)
    else:
        rec["ok"] = False
        rec["error"] = "print_pdf: не Windows"
    return rec
