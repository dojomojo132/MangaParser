"""Пересборка раскладки не рисует листы заново, если на них те же страницы.

Число листов другое — сборка с нуля. Число то же — заново только листы с другими страницами.

    python print_layout/tests/reuse_layout_test.py
"""
from __future__ import annotations

import hashlib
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


def make_pages(folder: Path, n: int, mark: int = 0) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    pages = []
    for i in range(1, n + 1):
        p = folder / f"{i:03d}.png"
        im = Image.new("RGB", (640, 960), (255, 255, 255))
        ImageDraw.Draw(im).rectangle((24, 24, 280, 520), fill=(12 + mark, 30 * i, 40))
        im.save(p)
        pages.append(p)
    return pages


def opts(**kw) -> L.Options:
    base = dict(imposition="normal", size="max_a4", align_outer=False, marks="none",
                page_numbers=False, side_marks=False, cover="none", sheet_number=True)
    base.update(kw)
    return L.Options(**base)


def build(folder: Path, pages: list[Path], name: str, o: L.Options, reuse: Path | None = None) -> tuple[dict, Path]:
    out = folder / "out"
    man = L.build_chapter(folder, out, o, log=quiet, pages=pages, name=name, threads=1, reuse_from=reuse)
    return man, out / name


def hashes(man_dir: Path, man: dict) -> list[str]:
    out = []
    for s in man["sheet_list"]:
        out.append(hashlib.sha1((man_dir / s["png"]).read_bytes()).hexdigest())
    return out


def sheets_with(man: dict, name: str) -> set[int]:
    return {s["index"] for s in man["sheet_list"] if name in s["pages"]}


def check_tail(kind: str) -> None:
    with tempfile.TemporaryDirectory(prefix="reuse-") as raw:
        root = Path(raw)
        pages = make_pages(root / "src", 4)
        o = opts(imposition=kind, signature_sheets=5)
        first, first_dir = build(root / "a", pages, "ch", o)
        assert first["reused_sheets"] == 0, first["reused_sheets"]
        assert all(s.get("src_fp") for s in first["sheet_list"])
        h1 = hashes(first_dir, first)

        same, same_dir = build(root / "b", pages, "ch", o, reuse=first_dir)
        assert same["reused_sheets"] == same["sheets"] == first["sheets"], (
            f"{kind}: повтор без правок пересобрал листы {same['reused_sheets']}/{same['sheets']}")
        assert hashes(same_dir, same) == h1

        last = pages[-1]
        im = Image.new("RGB", (640, 960), (255, 255, 255))
        ImageDraw.Draw(im).rectangle((40, 40, 400, 700), fill=(200, 20, 20))
        im.save(last)
        changed, changed_dir = build(root / "c", pages, "ch", o, reuse=same_dir)
        touched = sheets_with(changed, last.name)
        assert touched, last.name
        assert changed["sheets"] == first["sheets"]
        assert changed["reused_sheets"] == changed["sheets"] - len(touched), (
            f"{kind}: заново {changed['sheets'] - changed['reused_sheets']} лист., "
            f"страница {last.name} на листах {sorted(touched)}")
        h3 = hashes(changed_dir, changed)
        for s, a, b in zip(changed["sheet_list"], h1, h3):
            if s["index"] in touched:
                assert a != b, f"{kind}: лист {s['index']} со страницей {last.name} не перерисован"
            else:
                assert a == b, f"{kind}: лист {s['index']} перерисован зря"
        print(f"ok: {kind}, {changed['sheets']} лист., заново {len(touched)} (стр. {last.name})")


def check_order() -> None:
    """Поменять местами две последние страницы: первый лист тот же, последний рисуется заново."""
    with tempfile.TemporaryDirectory(prefix="reuse-order-") as raw:
        root = Path(raw)
        pages = make_pages(root / "src", 4)
        o = opts()
        first, first_dir = build(root / "a", pages, "ch", o)
        swapped = [pages[0], pages[1], pages[3], pages[2]]
        man, man_dir = build(root / "b", swapped, "ch", o, reuse=first_dir)
        assert man["sheets"] == first["sheets"]
        assert man["reused_sheets"] == man["sheets"] - 1, man["reused_sheets"]
        h0, h1 = hashes(first_dir, first), hashes(man_dir, man)
        assert h0[0] == h1[0]
        assert h0[1] != h1[1]
        assert man["sheet_list"][1]["pages"] == [pages[3].name, pages[2].name]
        print("ok: порядок последних страниц — заново только последний лист")


def check_count_and_settings() -> None:
    with tempfile.TemporaryDirectory(prefix="reuse-full-") as raw:
        root = Path(raw)
        pages = make_pages(root / "src", 4)
        o = opts()
        first, first_dir = build(root / "a", pages, "ch", o)
        extra = []
        for i, name in ((5, "005.png"), (6, "006.png")):
            p = root / "src" / name
            im = Image.new("RGB", (640, 960), (255, 255, 255))
            ImageDraw.Draw(im).rectangle((24, 24, 280, 520), fill=(12, 12, 12))
            im.save(p)
            extra.append(p)
        grown, _grown_dir = build(root / "b", pages + extra, "ch", o, reuse=first_dir)
        assert grown["sheets"] != first["sheets"]
        assert grown["reused_sheets"] == 0, grown["reused_sheets"]

        rtl, _rtl_dir = build(root / "c", pages, "ch", opts(rtl=True), reuse=first_dir)
        assert rtl["sheets"] == first["sheets"]
        assert rtl["reused_sheets"] == 0, "другие настройки должны собирать все листы заново"
        print(f"ok: другое число листов ({first['sheets']} → {grown['sheets']}) и смена rtl — сборка с нуля")


if __name__ == "__main__":
    check_tail("normal")
    check_tail("saddle")
    check_order()
    check_count_and_settings()
    print("reuse layout: all checks passed")
