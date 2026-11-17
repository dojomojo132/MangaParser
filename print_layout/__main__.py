"""CLI: python -m print_layout [главы...] [--all] [--rtl] [--marks corners|lines|both|none] ..."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .cover import add_cover_args, cover_kwargs
from .layout import Options, build_chapter, list_chapters, list_pages

PROJECT = Path(__file__).resolve().parent.parent
DEFAULT_IN = PROJECT / "downloads"
DEFAULT_OUT = PROJECT / "print_out" / "a4"


def resolve_chapters(items: list[str], root: Path) -> list[Path]:
    res = []
    for it in items:
        p = Path(it)
        if not p.is_absolute() and not p.exists():
            p = root / it
        if p.is_dir() and list_pages(p):
            res.append(p)
        elif p.is_dir() and list_chapters(p):
            res += list_chapters(p)  # передали папку с главами
        else:
            sys.exit(f"Нет папки главы: {it}")
    return res


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m print_layout",
                                 description="Раскладка глав на A4 альбом (Canon MP220), 2 стр./лист, PNG 300 dpi + PDF.")
    ap.add_argument("chapters", nargs="*", help="имя главы в --input, путь к главе или к папке с главами")
    ap.add_argument("--all", action="store_true", help="все главы из --input")
    ap.add_argument("--input", default=str(DEFAULT_IN), help=f"папка с главами (по умолчанию {DEFAULT_IN})")
    ap.add_argument("--out", default=str(DEFAULT_OUT), help=f"куда класть (по умолчанию {DEFAULT_OUT})")
    ap.add_argument("--reading", choices=["auto", "ltr", "rtl"], default=None,
                    help="направление: auto — по .source.json главы (по умолчанию), ltr, rtl")
    ap.add_argument("--rtl", action="store_true", help="синоним --reading rtl (первая страница справа)")
    ap.add_argument("--size", choices=["standard", "max_a4", "book"], default="max_a4",
                    help="standard — поля 8 мм; max_a4 — поля до предела MP220, зазор 3 мм; book — 1 стр. на A4 книжный")
    ap.add_argument("--book-format", choices=["145x205", "a5"], default="145x205", help="для --size book: 145×205 или A5 148×210")
    ap.add_argument("--marks", choices=["through", "corners", "lines", "both", "none"], default="through",
                    help="corners — угловые метки вне страницы (по умолчанию), lines — тонкая рамка по 4 сторонам")
    ap.add_argument("--margin", type=float, default=Options.margin_mm, help="поля листа, мм (по умолчанию 8)")
    ap.add_argument("--gap", type=float, default=Options.gap_mm, help="зазор между страницами, мм (по умолчанию 5)")
    ap.add_argument("--no-caption", action="store_true", help="без подписи на поле")
    ap.add_argument("--no-page-numbers", action="store_true", help="без мелких номеров страниц (тогда — прежняя подпись)")
    ap.add_argument("--no-side-marks", action="store_true", help="без метки стороны листа «л.N · 1/2»")
    ap.add_argument("--spreads-alone", action="store_true", help="развороты (ширина > высоты) — по одному на лист")
    ap.add_argument("--imposition", choices=["normal", "cut", "saddle", "fuji", "draft-saddle"], default="normal",
                    help="fuji — Фудживание (твёрдый переплёт: тетради, первый и последний лист пустые под наклейку); "
                         "draft-saddle — черновик: одна сторона, тетради, сшивка по центру (сборка в <глава>/draft/)")
    ap.add_argument("--draft-variant", choices=["spreads", "single"], default="spreads",
                    help="spreads — полные развороты (листы через один печатью внутрь/наружу); single — все наружу")
    ap.add_argument("--sig-sheets", type=int, default=5, help="листов в тетради черновика (по умолчанию 5)")
    ap.add_argument("--stitch-holes", type=int, default=5, help="точек прокола на сгибе (3–5)")
    ap.add_argument("--no-trim-marks", action="store_true", help="черновик без меток обрезки краёв")
    add_cover_args(ap)
    ap.add_argument("--print", dest="do_print", action="store_true", help="после сборки отправить на Canon MP220")
    ap.add_argument("--dry-run", action="store_true", help="с --print: не печатать, только показать команду")
    ap.add_argument("--sheets", help="с --print: только эти листы, например 1-3 или 1,4,6-8")
    ap.add_argument("--printer", help="имя принтера (по умолчанию ищется 'MP220')")
    a = ap.parse_args(argv)

    root = Path(a.input)
    chapters = list_chapters(root) if a.all else resolve_chapters(a.chapters, root)
    if not chapters:
        ap.print_help()
        print("\nГлавы в", root, ":", ", ".join(c.name for c in list_chapters(root)) or "нет")
        return 2
    rd = a.reading or ("rtl" if a.rtl else "auto")
    opts = Options(margin_mm=a.margin, gap_mm=a.gap, rtl=rd == "rtl", reading=rd, marks=a.marks, size=a.size, book_format=a.book_format,
                   caption=not a.no_caption, page_numbers=not a.no_page_numbers, side_marks=not a.no_side_marks, spreads_alone=a.spreads_alone, **cover_kwargs(a),
                   imposition=a.imposition, draft_variant=a.draft_variant, sig_sheets=a.sig_sheets, stitch_holes=a.stitch_holes,
                   trim_marks=not a.no_trim_marks)
    bad = 0
    for ch in chapters:
        print(f"[{ch.name}]")
        man = build_chapter(ch, Path(a.out), opts)
        bad += len(man["problems"])
        if a.do_print:
            from .printing import print_sheets
            out = Path(a.out) / ch.name / ("draft" if a.imposition == "draft-saddle" else "")
            from .send import parse_sheets
            idx = parse_sheets(a.sheets, man["sheets"])
            plan = print_sheets([out / s["png"] for s in man["sheet_list"] if s["index"] in idx], a.printer,
                                dry_run=a.dry_run, title=ch.name)
            print(json.dumps(plan, ensure_ascii=False, indent=1))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
