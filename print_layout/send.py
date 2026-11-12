"""Печать УЖЕ собранной главы на Canon MP220 (без пересборки).

python -m print_layout.send <глава> [--sheets 1-3,5] [--dry-run] [--json]
Печать только по явному запуску этой команды.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .__main__ import DEFAULT_OUT


def parse_sheets(spec: str | None, total: int) -> list[int]:
    if not spec:
        return list(range(1, total + 1))
    res = []
    for part in spec.replace(" ", "").split(","):
        if not part:
            continue
        lo, _, hi = part.partition("-")
        lo, hi = int(lo), int(hi or lo)
        if lo < 1 or hi > total or lo > hi:
            raise ValueError(f"листы {part}: в главе листы 1–{total}")
        res += [i for i in range(lo, hi + 1) if i not in res]
    return res


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m print_layout.send")
    ap.add_argument("chapter", help="имя главы (папка в print_out/a4) или путь к ней")
    ap.add_argument("--sheets", help="диапазон листов: 1-3 или 1,4,6-8 (по умолчанию все)")
    ap.add_argument("--dry-run", action="store_true", help="не печатать, только показать план")
    ap.add_argument("--printer", help="имя принтера (по умолчанию ищется 'MP220')")
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--duplex", choices=["off", "manual", "auto"], help="двусторонняя: off | manual (ручной переворот) | auto")
    ap.add_argument("--side", choices=["front", "back"], help="для --duplex manual: front — лицевые (нечётные), back — обороты")
    ap.add_argument("--quality", choices=["high", "standard"], help="качество для этой печати (по умолчанию из config.json print.quality)")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--mono", dest="mono", action="store_true", default=None, help="ч/б, без цветных чернил (по умолчанию из config.json print.mono)")
    g.add_argument("--color", dest="mono", action="store_false", help="цветная печать для этой печати")
    a = ap.parse_args(argv)
    d = Path(a.chapter)
    if not (d / "manifest.json").is_file():
        d = Path(a.out) / a.chapter
    mf = d / "manifest.json"
    if not mf.is_file():
        sys.exit(f"Глава не собрана: {d} (сначала python -m print_layout.run <url> или python -m print_layout <глава>)")
    man = json.loads(mf.read_text(encoding="utf-8"))
    idx = parse_sheets(a.sheets, man["sheets"])
    from . import duplex
    from .printing import print_sheets
    st = duplex.settings()
    mode = a.duplex or "off"
    png_of = {s["index"]: d / s["png"] for s in man["sheet_list"]}
    rotate = False
    side = a.side or "front"
    if mode == "manual":
        sp = duplex.split(idx, st["back_order"])
        side = a.side or "front"
        order = sp["fronts"] if side == "front" else sp["backs"]
        w, h = man.get("sheet_px") or (1, 0)  # книжный формат: оборот +180° к калибровке альбомных листов
        rotate = side == "back" and (bool(st["back_rotate"]) != (h > w))
        pngs = [png_of[i] if i else None for i in order]
        idx = [i for i in order if i]
        print(f"Ручной дуплекс, {'лицевые' if side == 'front' else 'обороты'}: листы {order} (None — пустая), бумаги {sp['paper']} шт.")
        for n in sp["notes"]:
            print("  !", n)
        if side == "front":
            print("После печати: " + duplex.instruction(st, sp["paper"]) + f"  Затем: --duplex manual --side back --sheets {a.sheets or 'все'}")
        else:
            b = st.get("back_offset_mm") or {}
            print(f"  Поправка оборота back_offset_mm: x={b.get('x', 0)}, y={b.get('y', 0)} мм (-y — вверх)."
                  " Пачка: перевёрнута вокруг длинного края, край, вошедший в принтер первым, снова входит первым,"
                  " напечатанным от себя.")
    else:
        pngs = [png_of[i] for i in idx]
    plan = print_sheets(pngs, a.printer, dry_run=a.dry_run, title=f"{man['chapter']} листы {a.sheets or 'все'}",
                        rotate180=rotate, duplex_auto=mode == "auto", quality=a.quality, mono=a.mono,
                        back=mode == "manual" and side == "back")
    plan["sheet_numbers"] = idx
    if not a.dry_run and plan.get("sent"):
        from .printing import record_print
        record_print(d, plan)
    if a.json:
        print(json.dumps(plan, ensure_ascii=False, indent=1))
    else:
        print(("DRY-RUN, ничего не отправлено: " if a.dry_run else "Отправлено: ") + plan["command"])
        print(f"Листы {idx} ({len(pngs)} шт.), принтер {plan['printer']}; качество {plan.get('quality')}, {plan.get('color')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
