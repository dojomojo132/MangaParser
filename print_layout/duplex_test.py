"""Тест направления ручной двусторонней печати Canon MP220 (A4 альбом, геометрия «Максимум A4» с зоной склейки).

Лист 1 — ЛИЦО, лист 2 — ОБОРОТ. Оборот рассчитан по текущей логике duplex.py/send.py: back_rotate=false,
альбомный лист -> оборот БЕЗ поворота; пачку переворачивают вокруг длинного края (оси подачи), значит точка
лица (x, y) оказывается на обороте в (x, H - y): зеркало по вертикали, x не меняется. При правильном перевороте
все линии и перекрестия совпадают на просвет.

Драйвер: DC_ORIENTATION = 270 -> альбом получается поворотом книжного на 90° по часовой, верх книжного листа
(край, который принтер берёт первым) = ПРАВЫЙ край альбомной картинки.

python -m print_layout.duplex_test [папка]   (по умолчанию print_out/_test_duplex/duplex_test)
Печать (только по команде Виталия):
  python -m print_layout.send <папка> --duplex manual --side front --sheets 1-2
  python -m print_layout.send <папка> --duplex manual --side back  --sheets 1-2
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from PIL import Image, ImageDraw

from .layout import SHEET_W, SHEET_H, DPI, mm, _font, Options, apply_size, _margins

INK, THIN = (0, 0, 0), (120, 120, 120)
PAGE_RATIO = 195.7 / 137.8  # высота/ширина типичной страницы (you-ll-make-me-ill, «Максимум A4»)


def geometry() -> dict:
    o = apply_size(Options(size="max_a4"))
    ml, mr, mt, mb = _margins(o)
    C, G = SHEET_W // 2, mm(o.glue_mm or 0)
    cw = min(C - G - ml, SHEET_W - mr - C - G)
    ch = min(SHEET_H - mt - mb, round(cw * PAGE_RATIO))
    cw = min(cw, round(ch / PAGE_RATIO))
    y0 = (SHEET_H - ch) // 2
    return {"C": C, "G": G, "pages": [(C - G - cw, y0, C - G, y0 + ch), (C + G, y0, C + G + cw, y0 + ch)],
            "glue_mm": o.glue_mm}


def render(back: bool) -> Image.Image:
    W, H = SHEET_W, SHEET_H
    im = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(im)
    Y = (lambda y: H - 1 - y) if back else (lambda y: y)  # зеркало оборота по вертикали

    def hline(x0, x1, y, fill=THIN, w=2):
        y = Y(y); d.rectangle([x0, y - w // 2, x1, y + (w - 1) // 2], fill=fill)

    def vline(x, y0, y1, fill=THIN, w=2, dash=None):
        a, b = sorted((Y(y0), Y(y1)))
        if not dash:
            d.rectangle([x - w // 2, a, x + (w - 1) // 2, b], fill=fill); return
        k = a
        while k < b:
            d.rectangle([x - w // 2, k, x + (w - 1) // 2, min(b, k + dash[0])], fill=fill); k += dash[0] + dash[1]

    def rect(r, fill=THIN):
        x0, y0, x1, y1 = r
        hline(x0, x1, y0, fill); hline(x0, x1, y1, fill); vline(x0, y0, y1, fill); vline(x1, y0, y1, fill)

    def cross(x, y, n):
        L = mm(4)
        hline(x - L, x + L, y, INK); vline(x, y - L, y + L, INK)
        d.ellipse([x - mm(1.5), Y(y) - mm(1.5), x + mm(1.5), Y(y) + mm(1.5)], outline=INK, width=2)
        d.text((x + mm(2), Y(y) + mm(1.5)), n, fill=INK, font=_font(mm(2.5)))

    def text(x, y, s, size, fill=INK, anchor="la"):
        d.text((x, Y(y)), s, fill=fill, font=_font(mm(size)), anchor=anchor)

    g = geometry()
    C, G = g["C"], g["G"]
    # сетка 10 мм: точки на пересечениях (минимум чернил)
    for xm in range(10, 297, 10):
        for ym in range(10, 210, 10):
            x, y = mm(xm), Y(mm(ym))
            d.rectangle([x - 1, y - 1, x + 1, y + 1], fill=(170, 170, 170))
    # контуры страниц, рез по центру, сгибы
    for r in g["pages"]:
        rect(r)
    vline(C, 0, H - 1, INK, 2, dash=(mm(2), mm(1)))
    for fx in (C - G, C + G):
        vline(fx, 0, H - 1, THIN, 2, dash=(mm(0.4), mm(0.8)))
    text(C + mm(1), mm(60), "центр 148,5", 2.2)
    # линейки у каждого края: мм от края бумаги
    f = _font(mm(2.2))
    for v in range(0, 26):
        ln = mm(5 if v % 5 == 0 else 2.5)
        for x in (mm(v), W - 1 - mm(v)):
            vline(x, mm(150) - ln, mm(150) + ln, INK, 2)
        for y in (mm(v), H - 1 - mm(v)):
            hline(mm(100) - ln, mm(100) + ln, y, INK, 2)
        if v % 5 == 0 and v:
            d.text((mm(v) - mm(1), Y(mm(150) + mm(6))), str(v), fill=INK, font=f)
            d.text((W - mm(v) - mm(1.5), Y(mm(150) + mm(6))), str(v), fill=INK, font=f)
            d.text((mm(100) + mm(6), Y(mm(v)) - mm(1)), str(v), fill=INK, font=f)
            d.text((mm(100) + mm(6), Y(H - mm(v)) - mm(1)), str(v), fill=INK, font=f)
    # перекрестия: несимметричные точки, должны совпасть на просвет
    for n, (xm, ym) in enumerate(((30, 30), (260, 45), (80, 170), (200, 120), (148.5, 105)), 1):
        cross(mm(xm), mm(ym), f"K{n}")
    for r in g["pages"]:
        for (x, y) in ((r[0], r[1]), (r[2], r[3])):
            cross(x, y, "")
    # подписи краёв (в координатах ЛИЦА — на обороте окажутся у того же края бумаги)
    s = 3.2
    text(mm(160), mm(12), "ВЕРХ (на лице)", s)
    text(mm(160), H - mm(16), "НИЗ (на лице)", s)
    text(mm(30), mm(100), "ЛЕВО", s)
    text(W - mm(30), mm(100), "ПРАВО", s, anchor="ra")
    text(W - mm(32), mm(110), "этот край входит в принтер ПЕРВЫМ", s, anchor="ra")
    # крупная надпись и стрелка к ведущему краю
    big = "ОБОРОТ" if back else "ЛИЦО, верх ↑"
    d.text((mm(170), Y(mm(55 if not back else 155))), big, fill=INK, font=_font(mm(14)), anchor="mm")
    ay = mm(80)
    hline(mm(165), mm(235), ay, INK, 6)
    yy = Y(ay)
    d.polygon([(mm(240), yy), (mm(230), yy - mm(5)), (mm(230), yy + mm(5))], outline=INK, width=3)
    text(mm(165), ay + mm(4), "→ подача в принтер", 2.6)
    if back:
        text(mm(115), mm(196), "Оборот: если всё совпало на просвет с лицом (K1–K5, контуры, центр) — переворот верный.", 2.4)
        text(mm(115), mm(190), "Надпись «ВЕРХ (на лице)» здесь внизу — так и должно быть (переворот вокруг длинного края).", 2.4)
    else:
        text(mm(115), mm(20), "Лицо. После печати: лист перевернуть вокруг длинного края (верх <-> низ),", 2.4)
        text(mm(115), mm(25), "напечатанным от себя, этим же ПРАВЫМ краем вниз в задний лоток.", 2.4)
    return im


def make(out: Path) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    (out / "sheets").mkdir(exist_ok=True)
    lst = []
    for i, back in ((1, False), (2, True)):
        p = f"sheets/duplex_test_sheet{i:02d}_A4.png"
        render(back).save(out / p, dpi=(DPI, DPI))
        lst.append({"index": i, "png": p})
    man = {"chapter": "duplex_test", "sheets": 2, "sheet_list": lst, "sheet_px": [SHEET_W, SHEET_H],
           "problems": [], "test": "направление ручного дуплекса", "geometry": geometry()}
    (out / "manifest.json").write_text(json.dumps(man, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


if __name__ == "__main__":
    print(make(Path(sys.argv[1] if len(sys.argv) > 1 else r"D:\Git\MangaParser\print_out\_test_duplex\duplex_test")))