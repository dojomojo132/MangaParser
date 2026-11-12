"""Калибровочный лист A4 альбом (300 dpi, 1:1): линейки мм от каждого края бумаги и центр листа.
После печати: число у края бумаги = на сколько мм сдвиг. Ставить в config.json print.offset_mm.
python -m print_layout.calib [папка]  -> calib_A4.png (печать только вручную через send)."""
from __future__ import annotations
import sys
from pathlib import Path
from PIL import Image, ImageDraw
from .layout import SHEET_W, SHEET_H, mm, _font


def make(out: Path) -> Path:
    im = Image.new("RGB", (SHEET_W, SHEET_H), "white")
    d = ImageDraw.Draw(im)
    f = _font(mm(2.6))
    k = (0, 0, 0)
    cy, cx = SHEET_H // 2, SHEET_W // 2
    for v in range(0, 31):  # мм от края
        ln = mm(6 if v % 5 == 0 else 3)
        for x in (mm(v), SHEET_W - 1 - mm(v)):  # левый / правый край: вертикальные штрихи у средней линии
            d.rectangle([x, cy - ln, x + 1, cy + ln], fill=k)
        for y in (mm(v), SHEET_H - 1 - mm(v)):  # верх / низ
            d.rectangle([cx - ln - mm(40), y, cx - mm(40) + ln, y + 1], fill=k)
        if v % 5 == 0 and v:
            d.text((mm(v) - mm(1), cy + mm(7)), str(v), fill=k, font=f)
            d.text((SHEET_W - mm(v) - mm(1.5), cy + mm(7)), str(v), fill=k, font=f)
            d.text((cx - mm(40) + mm(7), mm(v) - mm(1)), str(v), fill=k, font=f)
            d.text((cx - mm(40) + mm(7), SHEET_H - mm(v) - mm(2)), str(v), fill=k, font=f)
    d.rectangle([cx, 0, cx + 1, SHEET_H], fill=(90, 90, 90))  # центр листа = 148,5 мм
    for v in range(-10, 11):
        ln = mm(4 if v % 5 == 0 else 2)
        x = cx + mm(v) if v >= 0 else cx - mm(-v)
        d.rectangle([x, cy - mm(30) - ln, x + 1, cy - mm(30) + ln], fill=k)
    d.text((cx + mm(3), cy - mm(45)), "центр 148,5 мм", fill=k, font=f)
    d.text((mm(35), mm(35)), "Калибровка MP220: A4 альбом 1:1. Число у края бумаги = мм до края листа.\n"
           "Если слева видно с 12, а справа есть ещё 12 мм пустого — сдвиг влево 12 мм -> offset_mm.x = +12.",
           fill=k, font=f)
    out.mkdir(parents=True, exist_ok=True)
    p = out / "calib_A4.png"
    im.save(p, dpi=(300, 300))
    return p


if __name__ == "__main__":
    print(make(Path(sys.argv[1] if len(sys.argv) > 1 else r"D:\Git\MangaParser\print_out\_test_size\calib")))
