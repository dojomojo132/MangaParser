"""Фудживание: одна пустая страница формата манги перед первой и одна после последней.

    python print_layout/tests/fuji_test.py
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import print_layout.layout as L  # noqa: E402
import print_layout.pipeline as pipe  # noqa: E402

pipe.is_active = lambda cfg=None: False


def quiet(*_a, **_k):
    return None


def make_pages(folder: Path, n: int) -> list[Path]:
    pages = []
    for i in range(1, n + 1):
        p = folder / f"{i:03d}.png"
        im = Image.new("RGB", (640, 960), (255, 255, 255))
        ImageDraw.Draw(im).rectangle((24, 24, 280, 520), fill=(12, 12, 12))
        im.save(p)
        pages.append(p)
    return pages


def opts(kind: str) -> L.Options:
    return L.Options(imposition=kind, size="max_a4", align_outer=False, marks="none",
                     page_numbers=False, side_marks=False, cover="none")


def reading_order(man: dict) -> list[str]:
    """Порядок чтения из тетрадной раскладки: лицо [P | 1], оборот [P-1 | 2]."""
    S = int(man["options"]["signature_sheets"] or 1)
    sides = man["sheet_list"]
    leaves = [(sides[i]["pages"], sides[i + 1]["pages"]) for i in range(0, len(sides), 2)]
    out = []
    i = 0
    while i < len(leaves):
        sn = min(S, len(leaves) - i)
        P = 4 * sn
        slot = [None] * P
        for j in range(1, sn + 1):
            face, back = leaves[i + j - 1]
            slot[(P - 2 * j + 2) - 1] = face[0]
            slot[(2 * j - 1) - 1] = face[1]
            slot[(P - 2 * j + 1) - 1] = back[0]
            slot[(2 * j) - 1] = back[1]
        assert None not in slot
        out.extend(slot)
        i += sn
    return out


def check_fuji(man: dict, pages: list[Path], saddle: dict) -> None:
    names = [p.name for p in pages]
    order = reading_order(man)
    assert man["options"]["imposition"] == "fuji"
    assert order[0] == L.BLANK_NAME
    assert order[1:1 + len(names)] == names
    assert order[1 + len(names)] == L.BLANK_NAME
    assert all(x == L.BLANK_NAME for x in order[1 + len(names):])
    assert reading_order(saddle)[0] == names[0]
    sizes = set()
    mixed = False
    for s in man["sheet_list"]:
        rects = s["page_rects_px"]
        assert len(rects) == 2, s["index"]
        for r in rects:
            sizes.add((r[2] - r[0], r[3] - r[1]))
        pages_here = s["pages"]
        if L.BLANK_NAME in pages_here and any(p != L.BLANK_NAME for p in pages_here):
            mixed = True
    assert len(sizes) == 1, sizes
    assert mixed
    assert any("перед первой" in w for w in man["warnings"])


def build(folder: Path, pages: list[Path], kind: str, name: str) -> tuple[dict, Path]:
    out = folder / "out"
    man = L.build_chapter(folder, out, opts(kind), log=quiet, pages=pages, name=name)
    return man, out / name


def test_build(n: int) -> None:
    with tempfile.TemporaryDirectory(prefix="fuji-") as raw:
        folder = Path(raw)
        pages = make_pages(folder, n)
        fuji, _fuji_dir = build(folder, pages, "fuji", "fuji")
        saddle, _sad_dir = build(folder, pages, "saddle", "saddle")
        check_fuji(fuji, pages, saddle)
        print(f"ok: {n} стр. → фудживание {fuji['sheets']} сторон, пустая страница до и после")


def test_ui_and_opts() -> None:
    html = (ROOT / "print_layout" / "static" / "index.html").read_text(encoding="utf-8")
    assert 'value="fuji"' in html and "Фудживание" in html and 'id="fujiHint"' in html
    from print_layout import server
    o = server.opts_from({"imposition": "fuji"})
    assert o.imposition == "fuji" and o.signature_sheets
    assert server.opts_from({"imposition": "normal"}).imposition == "normal"
    print("ok: пункт «Фудживание» в раскладке, opts_from принимает fuji")


if __name__ == "__main__":
    test_ui_and_opts()
    test_build(4)
    test_build(5)
    print("fuji: all checks passed")
