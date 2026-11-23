"""Черновик «одна сторона, сшивка по центру» (imposition = draft-saddle).

Физика. Лист A4 альбомно = 2 страницы по обе стороны от сгиба. Печать только с одной стороны. Листы
вкладываются друг в друга тетрадью (лист 1 — внешний) и шьются ниткой по сгибу. В тетради из S листов 4S
страниц-поверхностей, номер p (1..4S, порядок чтения):
    внешняя сторона листа k:   левая половина = 4S-2k+2, правая = 2k-1
    внутренняя сторона листа k: левая = 2k,                правая = 4S-2k+1      (для LTR; RTL — зеркально)
Напечатана только одна сторона, поэтому половина поверхностей пустая. Варианты:

  spreads (ПО УМОЛЧАНИЮ, «развороты»): нечётные листы тетради печатаются ВНУТРЬ, чётные — НАРУЖУ. Тогда
    напечатанные поверхности 2,3 | 6,7 | 10,11 … всегда образуют разворот: открыли — две страницы рядом, как
    в книге, следующий разворот целиком пустой (его можно склеить). Широкие страницы (развороты манги) встают
    на разворот целиком, обложка снаружи чистая.
  single (опция, «по одной»): все листы печатью НАРУЖУ — на каждом развороте одна страница и одна пустая.
    Складывать проще (все листы одинаково), но книга вдвое «пустее», а широкие страницы уменьшаются в половину.
  (fukuro-toji — лист сложен печатью наружу, сгиб на обрезе, шьют по открытым краям — пустот нет, но это
   шов сбоку, а не по центру; см. README/отчёт.)
"""
from __future__ import annotations

import json
import math
import time
from dataclasses import asdict
from pathlib import Path

from PIL import Image, ImageDraw

VARIANTS = ("spreads", "single")


# ---------- чистая схема (без картинок) ----------
def face_of(k: int, variant: str) -> str:
    """Какая сторона листа k (1 = внешний) напечатана: inner | outer."""
    return "inner" if variant == "spreads" and k % 2 == 1 else "outer"


def face_pages(k: int, S: int, face: str) -> dict:
    """Номера поверхностей на стороне листа (LTR): {'L': p, 'R': p}."""
    if face == "outer":
        return {"L": 4 * S - 2 * k + 2, "R": 2 * k - 1}
    return {"L": 2 * k, "R": 4 * S - 2 * k + 1}


def slots(S: int, variant: str) -> list:
    """Напечатанные поверхности тетради по порядку чтения: [(p, k, half_LTR)]."""
    out = []
    for k in range(1, S + 1):
        fp = face_pages(k, S, face_of(k, variant))
        out += [(fp["L"], k, "L"), (fp["R"], k, "R")]
    return sorted(out)


def _fill(units: list, S: int, variant: str):
    """units: [wide: bool]. -> (assign {slot_i: (unit_i, part)}, consumed)."""
    sl = slots(S, variant)
    a, i, u = {}, 0, 0
    while u < len(units) and i < len(sl):
        if units[u] and variant == "spreads":
            if i + 1 < len(sl) and sl[i][0] % 2 == 0 and sl[i + 1][0] == sl[i][0] + 1:
                a[i] = (u, "pair0"); a[i + 1] = (u, "pair1"); i += 2; u += 1
            elif i + 1 < len(sl):
                i += 1  # пустая страница, чтобы разворот встал на развороте
            else:
                break
        else:
            a[i] = (u, None); i += 1; u += 1
    return a, u


def impose(units: list, sig_sheets: int = 5, variant: str = "spreads", rtl: bool = False) -> list:
    """-> список листов печати: {tetrad, k, S, face, halves: {'L': (unit, part)|None, 'R': ...}, pages: {'L': p,'R': p}}.
    part: None — страница целиком; 'left'/'right' — половина широкой страницы."""
    if variant not in VARIANTS:
        raise ValueError(f"вариант черновика: {' | '.join(VARIANTS)}")
    sig_sheets = max(1, int(sig_sheets))
    sheets, start, t = [], 0, 0
    while start < len(units) or not sheets:
        rest = units[start:]
        S = sig_sheets
        for s in range(1, sig_sheets + 1):
            if _fill(rest, s, variant)[1] == len(rest):
                S = s
                break
        a, used = _fill(rest, S, variant)
        if used == 0 and rest:
            raise ValueError("не помещается ни одна страница")
        t += 1
        sl = slots(S, variant)
        for k in range(1, S + 1):
            face = face_of(k, variant)
            fp = face_pages(k, S, face)
            halves, pages = {}, {}
            for half_ltr in ("L", "R"):
                p = fp[half_ltr]
                si = next(i for i, x in enumerate(sl) if x[0] == p)
                actual = half_ltr if not rtl else ("R" if half_ltr == "L" else "L")
                v = a.get(si)
                if v is not None:
                    v = (v[0] + start, None if v[1] is None else ("left" if actual == "L" else "right"))
                halves[actual] = v
                pages[actual] = p
            sheets.append({"tetrad": t, "k": k, "S": S, "face": face, "halves": halves, "pages": pages})
        start += used
        if not rest:
            break
    return sheets


def simulate(sheets: list, rtl: bool = False) -> tuple[list, list]:
    """Складываем и листаем (независимо от impose): -> (содержимое по порядку чтения, развороты).
    Лист плашмя внешней стороной к себе: при LTR (корешок слева) передний лист тетради = правая половина,
    его оборот = левая половина внутренней стороны (лист переворачивается вокруг вертикали)."""
    out, spreads = [], []
    for t in sorted({s["tetrad"] for s in sheets}):
        ts = sorted([s for s in sheets if s["tetrad"] == t], key=lambda s: s["k"])
        def surf(s, face, half):
            if s["face"] != face:
                return None  # эта сторона не печаталась
            return s["halves"][half]
        fr, bk = ("R", "L") if not rtl else ("L", "R")
        seq = []
        for s in ts:  # передние листы: лицо — fr внешней, оборот — bk внутренней
            seq += [surf(s, "outer", fr), surf(s, "inner", bk)]
        for s in reversed(ts):  # задние листы: лицо — fr внутренней, оборот — bk внешней
            seq += [surf(s, "inner", fr), surf(s, "outer", bk)]
        # разворот = (оборот листа j, лицо листа j+1): позиции 2m-1, 2m (0-based 1,2 / 3,4 …)
        for m in range(1, len(seq) - 1, 2):
            a, b = seq[m], seq[m + 1]  # a — левая при LTR / правая при RTL
            spreads.append({"tetrad": t, "first": a, "second": b,
                            "left": a if not rtl else b, "right": b if not rtl else a})
        out += seq
    return out, spreads


def check(units: list, sheets: list, rtl: bool) -> list:
    """Проверка схемы симуляцией складывания. -> список ошибок (пусто — всё верно)."""
    seq, spreads = simulate(sheets, rtl)
    errs, order = [], []
    for v in seq:
        if v and (not order or order[-1] != v[0]):
            order.append(v[0])
    if order != list(range(len(units))):
        errs.append(f"порядок чтения нарушен: {order[:20]}…")
    for sp in spreads:
        L, R = sp["left"], sp["right"]
        for v, side in ((L, "left"), (R, "right")):
            if v and v[1] and v[1] != side:
                errs.append(f"половина широкой стр. {v[0] + 1} не на своей стороне разворота")
        if (L and L[1]) or (R and R[1]):
            if not (L and R and L[0] == R[0]):
                errs.append("широкая страница разорвана между разворотами")
    return errs


# ---------- отрисовка ----------
def _mm(v):
    from .layout import mm
    return mm(v)


def instruction(variant: str, rtl: bool, holes: int, n_tetr: int, trim: bool = True) -> str:
    spine = "справа (манга, RTL)" if rtl else "слева"
    if variant == "spreads":
        fold = ("Каждый лист сложите пополам по пунктиру так, как написано в метке: «печатью ВНУТРЬ» — картинки "
                "внутри сгиба, «печатью НАРУЖУ» — снаружи (у листов тетради это чередуется).")
    else:
        fold = "Каждый лист сложите пополам по пунктиру печатью НАРУЖУ."
    return (f"1) Печать односторонняя, листы по порядку меток «тетр. N · лист k/S». 2) {fold} 3) Вложите листы тетради "
            f"друг в друга: лист 1 — самый внешний, последний — в центре. 4) Шилом проколите сгиб по {holes} точкам "
            f"(у всех листов они в одном месте; удобнее проколоть каждый сложенный лист отдельно). 5) Сшейте тетрадь ниткой "
            f"по сгибу: изнутри в средний прокол наружу, дальше «змейкой» до края, обратно до другого края и снова к центру, "
            f"концы завяжите внутри вокруг стежка. Корешок — {spine}."
            + (f" 6) Тетрадей {n_tetr}: сшейте каждую, сложите по порядку и скрепите корешок (клей/скрепки/нитка насквозь)."
               if n_tetr > 1 else "")
            + (" Обрезка: метки на каждом листе уже учитывают выступание внутренних листов (creep), поэтому у сшитой тетради "
               "они совпадают. Метки на листах «печатью ВНУТРЬ» снаружи не видны: откройте первый разворот, проколите "
               "иглой насквозь всю тетрадь в трёх точках переднего края (верх, середина, низ) и в угловых метках сверху/снизу, "
               "закройте и режьте по проколам линейкой и ножом. Если первый лист печатью НАРУЖУ — режьте прямо по его меткам."
               if trim else ""))


def build_draft(name: str, source: Path, pages: list, out_dir: Path, opts, labels=None, log=print, progress=None,
                extra_manifest=None, replace_dir=None) -> dict:
    from .layout import (SHEET_W, SHEET_H, DPI, WEBTOON_RATIO, _font, contact_sheet, page_number_map, _margins,
                         _printable, _dash_line, _paste_rot, CODE_VER, cfg_fp, _draw_corner_numbers, corner_seq_map,
                         _cfg_corner_numbers, _edge_trim_marks_on, BLANK_NAME, _keep_spread_pairs,
                         align_spread_halves, spread_pair_warnings)
    from .pdf import write_pdf
    t0 = time.time()
    variant = getattr(opts, "draft_variant", "spreads")
    S0 = int(getattr(opts, "sig_sheets", 5) or 5)
    holes = max(2, min(9, int(getattr(opts, "stitch_holes", 5) or 5)))
    trim = bool(getattr(opts, "trim_marks", True)) and _edge_trim_marks_on(opts)
    paper_mm = float(getattr(opts, "paper_mm", 0.1) or 0.1)  # толщина листа (80 г/м² ≈ 0,1 мм) — для creep
    size = getattr(opts, "size", "max_a4") or "max_a4"
    if size == "book":
        raise ValueError("черновик: книжный формат пока не поддерживается — выберите «стандарт» или «максимум A4»")
    maxa4 = size == "max_a4"  # поля до предела MP220, номера и подпись листа — в отступе у сгиба
    through = getattr(opts, "marks", "") == "through"
    rtl = bool(opts.rtl)
    out_dir = Path(out_dir)
    (out_dir / "sheets").mkdir(parents=True, exist_ok=True)
    (out_dir / "previews").mkdir(parents=True, exist_ok=True)
    # Печатные слоты черновика-разворотов идут парами (2–3, 6–7, …): чётный индекс списка.
    # «По одной» на развороте одна страница и пустое место — пару половинок туда не поставить.
    spread_stats = {"pairs": 0, "aligned": 0, "blanks": 0, "failed": 0}
    if _keep_spread_pairs(opts):
        pages, spread_stats = align_spread_halves(
            list(pages), labels, mode="sheet" if variant == "spreads" else "none",
            signature_sheets=S0, blank_dir=out_dir, per_sheet=2, replace_dir=replace_dir)
    sizes = []
    for p in pages:
        with Image.open(p) as im:
            sizes.append(im.size)
    units = [w > h for (w, h) in sizes]
    sheets = impose(units, S0, variant, rtl)
    errs = check(units, sheets, rtl)
    if errs:
        raise RuntimeError("схема черновика не прошла проверку складывания: " + "; ".join(errs))
    content_pages = [p for p in pages if Path(p).name != BLANK_NAME]
    pn = page_number_map(content_pages, labels)
    seq = corner_seq_map(content_pages)
    corner_on = getattr(opts, "corner_numbers", None) if getattr(opts, "corner_numbers", None) is not None else _cfg_corner_numbers()
    ml, mr, mt, mb = _margins(opts)
    m = max(ml, mr)
    cx = SHEET_W // 2
    try:
        import json as _j
        _gmm = float(((_j.loads((Path(__file__).parent / "config.json").read_text(encoding="utf-8-sig")).get("layout") or {}).get("draft_gutter_mm", 6)))
    except Exception:
        _gmm = 6.0
    gut = _mm(_gmm)  # отступ страницы от сгиба (нитка, прокол); config layout.draft_gutter_mm
    boxw, boxh = cx - gut - m, SHEET_H - mt - mb - (0 if maxa4 else _mm(3))
    clip = _printable(opts)
    top = mt
    fnt, fsm = _font(_mm(2.2)), _font(_mm(1.9))
    n_tetr = max(s["tetrad"] for s in sheets)
    meta, pdf_imgs, warnings = [], [], []
    for msg in spread_pair_warnings(spread_stats):
        warnings.append(msg)
        log(f"  {msg}")
    for i, sh in enumerate(sheets, 1):
        if progress:
            progress("layout", i - 1, len(sheets))
        # creep: в тетради лист k вложен в k-1 внешних, его сгиб сдвинут к обрезу на (k-1)·толщину. Сдвигаем
        # содержимое и метки к сгибу на столько же — после сшивки страницы и метки всех листов совпадают.
        cr = round((sh["k"] - 1) * paper_mm * DPI / 25.4)
        img = Image.new("RGB", (SHEET_W, SHEET_H), "white")
        d = ImageDraw.Draw(img)
        names, prects, dgrp, dsides = {}, [], [], []
        for half in ("L", "R"):
            v = sh["halves"].get(half)
            if not v:
                names[half] = ""
                continue
            u, part = v
            p = pages[u]
            with Image.open(p) as im:
                im = im.convert("RGB")
                if getattr(opts, "descreen", False):
                    from .descreen import maybe_descreen
                    im = maybe_descreen(im, True)  # t384 before scale
                w, h = im.size
                if part:  # половина широкой страницы — к сгибу
                    s = min(2 * boxw / w, boxh / h)
                    im = im.resize((max(2, int(w * s)), max(1, int(h * s))), Image.LANCZOS)
                    hw = im.width // 2
                    piece = im.crop((0, 0, hw, im.height)) if part == "left" else im.crop((hw, 0, im.width, im.height))
                    x = (cx - gut - piece.width + cr) if half == "L" else (cx + gut - cr)
                else:
                    if w > h:
                        warnings.append(f"лист {i}: {p.name} — разворот на половине листа (вариант «по одной»)")
                    s = min(boxw / w, boxh / h)
                    if max(boxw / w, boxh / h) / s <= 1.02:  # почти по ячейке - растянуть (<=2%), чтобы края шли по резу
                        piece = im.resize((boxw, boxh), Image.LANCZOS)
                    else:
                        piece = im.resize((max(1, int(w * s)), max(1, int(h * s))), Image.LANCZOS)
                    x0 = m if half == "L" else cx + gut
                    x = x0 + (boxw - piece.width) // 2 + (cr if half == "L" else -cr)
                y = top + (boxh - piece.height) // 2
                img.paste(piece, (x, y))
                prects.append((x, y, x + piece.width, y + piece.height))
                dgrp.append(pages[u])
                dsides.append("left" if half == "L" else "right")
            names[half] = "" if p.name == BLANK_NAME else (labels or {}).get(p, p.name)
            if p.name == BLANK_NAME or p not in pn:
                continue
            pre, num = pn[p]
            # t314: в отступе у сгиба (maxa4) надписей нет — номер страницы стоит в наружном углу верхнего поля
            if opts.page_numbers and not maxa4:
                t = f"{pre + ' ' if pre else ''}стр. {num}" + (" (½)" if part else "")
                tw = d.textlength(t, font=fsm)
                d.text((x + piece.width / 2 - tw / 2, y + piece.height + _mm(0.8)), t, fill=(150, 150, 150), font=fsm)
        if corner_on and prects:  # t313: сквозной номер на срезаемом поле у верхнего наружного угла страницы
            _draw_corner_numbers(img, d, dgrp, prects, seq, pn, [], clip, 2, sides=dsides)
        if trim:  # угловые метки обреза готовой страницы: только внешние углы, у сгиба нет
            off, ln, wpx = _mm(0.8), _mm(3.0), 3
            if maxa4:  # линии реза вплотную к блоку страниц
                ty0, ty1 = top - 2, top + boxh + 1
            else:
                ty0, ty1 = top - _mm(1), top + boxh + _mm(3)  # снизу с запасом под номера страниц

            def seg(a, b):  # засечка, обрезанная по печатаемой зоне MP220
                (xa, ya), (xb, yb) = a, b
                xa, xb = [min(max(v, clip[0]), clip[2]) for v in (xa, xb)]
                ya, yb = [min(max(v, clip[1]), clip[3]) for v in (ya, yb)]
                if max(abs(xb - xa), abs(yb - ya)) >= _mm(0.6):
                    d.line([(xa, ya), (xb, yb)], fill=(0, 0, 0), width=wpx)
            fxs = []
            for half in ("L", "R"):
                if maxa4:
                    fx = (m - 2 + cr) if half == "L" else (SHEET_W - m + 1 - cr)
                else:
                    fx = (m - _mm(1) + cr) if half == "L" else (SHEET_W - m + _mm(1) - cr)
                fxs.append(fx)
                sg = -1 if half == "L" else 1  # наружу от страницы
                for ty, sv in ((ty0, -1), (ty1, 1)):
                    seg((fx + sg * off, ty), (fx + sg * (off + ln), ty))
                    seg((fx, ty + sv * off), (fx, ty + sv * (off + ln)))
                # засечки линии переднего обреза посередине края (по ней режут блок после сшивки)
                ym = (ty0 + ty1) // 2
                seg((fx + sg * off, ym), (fx + sg * (off + ln), ym))
            if through:  # сквозные линии реза блока: верх/низ через весь лист, передний обрез на всю высоту
                for ty in (ty0, ty1):
                    _dash_line(d, "h", ty - 1, clip[0], clip[2], 2, prects)
                for fx in fxs:
                    _dash_line(d, "v", fx - 1, clip[1], clip[3], 2, prects)
        # линия сгиба (пунктир) и точки прокола
        dash, y = _mm(3), 0
        while y < SHEET_H:
            d.line([(cx, y), (cx, min(SHEET_H, y + dash))], fill=(170, 170, 170), width=2)
            y += 2 * dash
        y0, y1 = top + _mm(12), top + boxh - _mm(12)
        r = _mm(0.9)
        for j in range(holes):
            yy = round(y0 + (y1 - y0) * j / (holes - 1))
            d.ellipse([cx - r, yy - r, cx + r, yy + r], fill=(60, 60, 60))
        lab = (f"тетр. {sh['tetrad']} · лист {sh['k']}/{sh['S']} · печатью "
               f"{'ВНУТРЬ' if sh['face'] == 'inner' else 'НАРУЖУ'}")
        # t314: подпись листа — на верхнем внешнем поле, сдвинута вправо от угла (угол занят номером страницы);
        # в отступе у сгиба и над сгибом надписей нет
        short = f"т{sh['tetrad']} · л{sh['k']}/{sh['S']} · {'ВНУТРЬ' if sh['face'] == 'inner' else 'НАРУЖУ'}"
        ph = min((r[1] for r in prects), default=top)
        sy0, sy1 = clip[1], ph - 7   # t325: zazor do linii reza 0,4 mm + liniya (bylo 9 px)
        hh = sy1 - sy0
        lx = (min((r[0] for r in prects), default=m)) + _mm(9)
        for t in (lab, short):
            fc = bb = None
            # t325: kegl po vysote polya (do 4 mm vysoty znakov) i po shirine (do sgiba); dlinnaya podpis - ne mel'che 2 mm
            for px in range(round(_mm(4.0) * 1.5), (_mm(2.0) if t is lab else _mm(1.4)) - 1, -1):
                f = _font(px)
                b2 = d.textbbox((0, 0), t, font=f)
                if b2[3] - b2[1] <= min(hh - 1, _mm(4.0)) and lx + (b2[2] - b2[0]) <= cx - gut:
                    fc, bb = f, b2
                    break
            if fc is None:
                continue
            d.text((lx - bb[0], sy0 + (hh - (bb[3] - bb[1])) // 2 - bb[1]), t, fill=(90, 90, 90), font=fc)
            break
        png = out_dir / "sheets" / f"{name}_draft{i:02d}_A4.png"
        img.save(png, dpi=(DPI, DPI))
        prev = out_dir / "previews" / f"draft{i:02d}.jpg"
        img.resize((800, round(800 * SHEET_H / SHEET_W)), Image.LANCZOS).save(prev, quality=85)
        pdf_imgs.append(img)
        ltr = [names["L"], names["R"]]
        meta.append({"index": i, "pages": [x or "—" for x in ltr], "left_to_right": [x or "—" for x in ltr],
                     "label": f"тетр.{sh['tetrad']} · л.{sh['k']}/{sh['S']} · {'внутрь' if sh['face'] == 'inner' else 'наружу'}",
                     "tetrad": sh["tetrad"], "k": sh["k"], "S": sh["S"], "face": sh["face"],
                     "surfaces": sh["pages"],
                     "png": str(png.relative_to(out_dir)).replace("\\", "/"),
                     "preview": str(prev.relative_to(out_dir)).replace("\\", "/"),
                     "page_dpi": [], "spreads": [], "problems": []})
        log(f"  черновик лист {i}/{len(sheets)}: {lab}: {ltr}")
    pdf = out_dir / f"{name}_draft_A4.pdf"
    write_pdf(pdf, pdf_imgs, title=name + " — черновик")
    contact = contact_sheet([out_dir / s["preview"] for s in meta], out_dir / f"{name}_draft_contact.jpg",
                            f"{name} · черновик ({'развороты' if variant == 'spreads' else 'по одной'}) · {len(pages)} стр. · "
                            f"{len(sheets)} лист. · {n_tetr} тетр." + (" · RTL" if rtl else ""))
    tetr = [{"tetrad": t, "sheets": max(s["k"] for s in sheets if s["tetrad"] == t)} for t in range(1, n_tetr + 1)]
    man = {"chapter": name, "source": str(source), "kind": "draft", **(extra_manifest or {}),
           "imposition": {"type": "draft-saddle", "variant": variant, "sig_sheets": S0, "holes": holes, "rtl": rtl,
                          "tetrads": tetr, "check": "ok", "instruction": instruction(variant, rtl, holes, n_tetr, trim),
                          "trim_marks": trim, "paper_mm": paper_mm},
           "pages": len(pages), "sheets": len(sheets), "sheet_px": [SHEET_W, SHEET_H], "dpi": DPI,
           "size": {"mode": size, "margins_mm": [round(v * 25.4 / DPI, 1) for v in (ml, mr, mt, mb)],
                    "box_mm": [round(boxw * 25.4 / DPI, 1), round(boxh * 25.4 / DPI, 1)]},
           "pdf": pdf.name, "contact": contact.name, "warnings": warnings, "problems": [],
           **({"replace_slots": spread_stats.get("slots") or []} if spread_stats.get("slots") else {}),
           "options": asdict(opts), "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
           "seconds": round(time.time() - t0, 1), "sheet_list": meta, "code_ver": CODE_VER, "cfg_fp": cfg_fp()}
    (out_dir / "manifest.json").write_text(json.dumps(man, ensure_ascii=False, indent=1), encoding="utf-8")
    if progress:
        progress("layout", len(sheets), len(sheets))
    log(f"  черновик: {pdf} ({len(sheets)} листов, {n_tetr} тетр., проверка складывания пройдена)")
    return man
