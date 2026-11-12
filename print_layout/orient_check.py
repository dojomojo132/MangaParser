"""Калибровочный лист для ручного дуплекса «под разрез» (НЕ печатает).

python -m print_layout.orient_check [--out DIR]
Делает 4 синтетические страницы (1,3 — «ЛИЦО ↑ ВВЕРХ», 2,4 — «ОБОРОТ ↑ ВВЕРХ», крупный номер,
стрелка вверх) и собирает их обычной cut-раскладкой: те же стрелка подачи, линия реза, номер листа,
поворот/зеркало оборота по config.json layout.back_rotate_180. Итог: PDF + PNG листов в DIR.
Поверх листов — 3 креста с миллиметровой шкалой ±12 мм (в одних и тех же точках листа на лице и
на обороте, с учётом зеркала): на просвет со стороны лица видно, на сколько мм и куда уехал оборот.
Риски лица — вверх/влево от оси, риски оборота — вниз/вправо, центр оборота — кружок.
У каждого края — крупная цифра края 1–4 (лицо: 1 верх, 2 право, 3 низ, 4 лево картинки лица). На обороте
те же физические края подписаны теми же цифрами (зеркало x -> 1-x; при layout.back_rotate_180 — y -> 1-y).
Цифру края, который первым входит в принтер, выбирают в «Калибровке принтера» → «Край подачи».
"""
import argparse
from pathlib import Path

from PIL import Image, ImageDraw

import json

from .layout import Options, build_chapter, _font, mm, SHEET_W, SHEET_H, DPI

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "print_out" / "_test_duplex" / "orient_check"
W, H = 1400, 2000


def make_page(n: int, path: Path):
    face = n % 2 == 1
    im = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(im)
    d.rectangle([6, 6, W - 7, H - 7], outline=(0, 0, 0), width=8)
    f_big, f_mid, f_sm = _font(560), _font(120), _font(60)
    t = str(n)
    b = d.textbbox((0, 0), t, font=f_big)
    d.text(((W - (b[2] - b[0])) // 2 - b[0], 700 - b[1]), t, fill=(0, 0, 0), font=f_big)
    lab = ("ЛИЦО" if face else "ОБОРОТ") + " ↑ ВВЕРХ"
    b = d.textbbox((0, 0), lab, font=f_mid)
    d.text(((W - (b[2] - b[0])) // 2 - b[0], 420 - b[1]), lab, fill=(0, 0, 0), font=f_mid)
    cx = W // 2  # стрелка вверх (на случай если в шрифте нет ↑)
    d.polygon([(cx, 60), (cx - 130, 230), (cx - 45, 230), (cx - 45, 330), (cx + 45, 330), (cx + 45, 230), (cx + 130, 230)], fill=(0, 0, 0))
    hint = f"стр. {n} · {'лицо' if face else 'оборот'} · за стр. {n - 1 if not face else n + 1} на другой стороне"
    b = d.textbbox((0, 0), hint, font=f_sm)
    d.text(((W - (b[2] - b[0])) // 2 - b[0], H - 160 - b[1]), hint, fill=(60, 60, 60), font=f_sm)
    im.save(path)


CROSS_POINTS = ((0.25, 0.75), (0.75, 0.75), (0.5, 0.5))  # доли листа; набор симметричен зеркалу x -> 1-x


def draw_cross(d, cx, cy, back: bool, font):
    """Крест со шкалой ±12 мм, риски каждый 1 мм (5 мм — длиннее, подписи 5/10)."""
    k, lw = (0, 0, 0), max(1, mm(0.12))
    R = mm(12)
    d.rectangle([cx - R, cy - lw // 2, cx + R, cy + lw // 2], fill=k)
    d.rectangle([cx - lw // 2, cy - R, cx + lw // 2, cy + R], fill=k)
    s = 1 if back else -1  # лицо: риски вверх/влево; оборот: вниз/вправо
    for v in range(-12, 13):
        if v == 0:
            continue
        ln = mm(2.5 if v % 10 == 0 else 1.8 if v % 5 == 0 else 1.0)
        x = cx + mm(v)
        d.rectangle([x - lw // 2, min(cy, cy + s * ln), x + lw // 2, max(cy, cy + s * ln)], fill=k)
        y = cy + mm(v)
        d.rectangle([min(cx, cx + s * ln), y - lw // 2, max(cx, cx + s * ln), y + lw // 2], fill=k)
        if v % 5 == 0:
            t = str(abs(v))
            tb = d.textbbox((0, 0), t, font=font)
            tw, th = tb[2] - tb[0], tb[3] - tb[1]
            off = mm(3.2)
            d.text((x - tw // 2 - tb[0], cy + s * off - th // 2 - tb[1]), t, fill=k, font=font)
            d.text((cx + s * off - tw // 2 - tb[0], y - th // 2 - tb[1]), t, fill=k, font=font)
    r = mm(1.0)
    if back:
        d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=k, width=lw)
    lab = "О" if back else "Л"
    tb = d.textbbox((0, 0), lab, font=font)
    lx = cx + (mm(6) if back else -mm(6)) - (tb[2] - tb[0]) // 2
    ly = cy + (mm(6) if back else -mm(6)) - (tb[3] - tb[1]) // 2
    d.text((lx - tb[0], ly - tb[1]), lab, fill=k, font=font)


EDGE_POS = {1: (0.5, None), 2: (None, 0.5), 3: (0.5, None), 4: (None, 0.5)}
EDGE_HINT = {1: "верх лица", 2: "право лица", 3: "низ лица", 4: "лево лица"}


def _back_rot180() -> bool:
    try:
        cfg = json.loads((Path(__file__).parent / "config.json").read_text(encoding="utf-8-sig"))
        return bool((cfg.get("layout") or {}).get("back_rotate_180", False))
    except Exception:
        return False


def draw_edge_digits(im, back: bool, rot180: bool):
    """Крупные цифры краёв 1–4. Позиции на лице: 1 сверху, 2 справа, 3 снизу, 4 слева; на обороте —
    там, где тот же физический край окажется после переворота (зеркало по x, при rot180 — по y)."""
    d = ImageDraw.Draw(im)
    inset, box_w, box_h = mm(16), mm(15), mm(19)
    f_big, f_sm = _font(mm(12)), _font(mm(2.4))
    face_xy = {1: (SHEET_W // 2, inset), 2: (SHEET_W - inset, SHEET_H // 2),
               3: (SHEET_W // 2, SHEET_H - inset), 4: (inset, SHEET_H // 2)}
    for n, (x, y) in face_xy.items():
        if back:
            if rot180:
                y = SHEET_H - y
            else:
                x = SHEET_W - x
        x0, y0 = x - box_w // 2, y - box_h // 2
        d.rectangle([x0, y0, x0 + box_w, y0 + box_h], fill="white", outline=(0, 0, 0), width=max(3, mm(0.4)))
        t = str(n)
        b = d.textbbox((0, 0), t, font=f_big)
        d.text((x - (b[2] - b[0]) // 2 - b[0], y0 + mm(1) - b[1]), t, fill=(0, 0, 0), font=f_big)
        cap = "край " + t
        b = d.textbbox((0, 0), cap, font=f_sm)
        d.text((x - (b[2] - b[0]) // 2 - b[0], y0 + box_h - mm(3.6) - b[1]), cap, fill=(0, 0, 0), font=f_sm)


def add_rulers(out: Path):
    from PIL import ImageDraw as _D
    man = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    font = _font(mm(1.8))
    rot180 = _back_rot180()
    pages = []
    for s in man["sheet_list"]:
        p = out / s["png"]
        im = Image.open(p).convert("RGB")
        d = _D.Draw(im)
        for fx, fy in CROSS_POINTS:
            draw_cross(d, int(fx * SHEET_W), int(fy * SHEET_H), back=s["index"] % 2 == 0, font=font)
        draw_edge_digits(im, back=s["index"] % 2 == 0, rot180=rot180)
        im.save(p)
        if s.get("preview"):
            pv = out / s["preview"]
            with Image.open(pv) as old:
                size = old.size
            im.resize(size, Image.LANCZOS).save(pv)
        pages.append(im)
    if man.get("pdf"):
        pages[0].save(out / man["pdf"], save_all=True, append_images=pages[1:], resolution=DPI)
    return man


def build(out_root: Path = DEFAULT_OUT, log=print) -> Path:
    """Собрать калибровочный лист в out_root/orient_check (текущие настройки config.json). Не печатает."""
    out_root = Path(out_root)
    src = out_root / "_src" / "orient_check"
    src.mkdir(parents=True, exist_ok=True)
    for n in range(1, 5):
        make_page(n, src / f"{n:03d}.png")
    build_chapter(src, out_root, Options(imposition="cut", cover="none", cover_online=False), log=log)
    out = out_root / "orient_check"
    add_rulers(out)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m print_layout.orient_check", description=__doc__)
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    a = ap.parse_args(argv)
    out = build(Path(a.out))
    print("готово (ничего не печаталось):", out)


if __name__ == "__main__":
    main()
