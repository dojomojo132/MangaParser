"""Направление чтения при включённом конвейере: раскладка под сшивание / Фудживание и обычная 600 dpi.

Конвейер подменяет страницы файлами из своего кеша. Направление (.source.json главы) должно определяться
по исходным папкам, иначе манга «справа налево» собирается как «слева направо».

    python print_layout/tests/reading_pipeline_test.py
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import print_layout.layout as L  # noqa: E402
import print_layout.pipeline as pipe  # noqa: E402

REAL_ACTIVE, REAL_TRY, REAL_FILES = pipe.is_active, pipe.try_build_chapter, pipe.process_files


def quiet(*_a, **_k):
    return None


def make_chapter(folder: Path, n: int, reading: str | None) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    pages = []
    for i in range(1, n + 1):
        p = folder / f"{i:03d}.png"
        im = Image.new("RGB", (640, 960), (255, 255, 255))
        ImageDraw.Draw(im).rectangle((24, 24, 280, 520), fill=(12, 12, 12))
        im.save(p)
        pages.append(p)
    if reading:
        (folder / ".source.json").write_text(json.dumps({"reading": reading}), encoding="utf-8")
    return pages


def opts(kind: str, reading: str = "auto") -> L.Options:
    return L.Options(imposition=kind, size="max_a4", align_outer=False, marks="none", reading=reading,
                     page_numbers=False, side_marks=False, cover="none", signature_sheets=5)


def fake_pipeline(cache: Path):
    """Конвейер «обработал» страницы: те же картинки, но в папке кеша (без .source.json), раскладку делегирует."""
    def _try(chapter_dir, out_root, pages, opts, log=print, progress=None, name=None, labels=None, extra_manifest=None, **_ignored):
        cache.mkdir(parents=True, exist_ok=True)
        new = []
        for k, p in enumerate(pages):
            q = cache / f"blob{k:03d}.png"
            shutil.copyfile(p, q)
            new.append(q)
        return {"delegate": True, "pages": new, "labels": {q: p.name for q, p in zip(new, pages)}}
    return _try


def test_sewn(kind: str, site: str | None, mode: str, want_rtl: bool) -> None:
    with tempfile.TemporaryDirectory(prefix="rdg-") as raw:
        root = Path(raw)
        pages = make_chapter(root / "downloads" / "ch1", 8, site)
        pipe.is_active = lambda cfg=None: True
        pipe.try_build_chapter = fake_pipeline(root / "cache")
        try:
            man = L.build_chapter(root / "downloads" / "ch1", root / "out", opts(kind, mode), log=quiet, pages=pages, name="b")
        finally:
            pipe.is_active, pipe.try_build_chapter = REAL_ACTIVE, REAL_TRY
        assert man["options"]["rtl"] is want_rtl, (kind, site, mode, man["reading"])
        if mode == "auto":
            assert man["reading"]["source"] == ("site" if site else "default"), man["reading"]
        if kind == "saddle":  # 8 стр. = одна тетрадь из 2 листов; внешний лист: лицо [8|1], оборот [2|7] (LTR), RTL - зеркально
            face, back = man["sheet_list"][0]["left_to_right"], man["sheet_list"][1]["left_to_right"]
            assert face == (["001.png", "008.png"] if want_rtl else ["008.png", "001.png"]), face
            assert back == (["007.png", "002.png"] if want_rtl else ["002.png", "007.png"]), back
        print(f"ok: {kind}, сайт {site or 'не указан'}, режим {mode} -> {'RTL' if want_rtl else 'LTR'}")


def spread_recs(folder: Path) -> list[dict]:
    """Записи конвейера: 001, разворот 002 (левая + правая половина), 003."""
    folder.mkdir(parents=True, exist_ok=True)
    recs = []
    for stem, side in (("001", None), ("002", "L"), ("002", "R"), ("003", None)):
        pid = stem + (f"_{side}" if side else "")
        fp = folder / f"{pid}.png"
        im = Image.new("L", (640, 960), 255)
        ImageDraw.Draw(im).rectangle((60, 60, 580, 900), fill=40)
        im.save(fp)
        recs.append({"src": str(folder / f"{stem}.png"), "side": side, "page_id": pid, "final_path": str(fp),
                     "final_size": [640, 960], "preset": None})
    return recs


def test_halves(rtl: bool) -> None:
    with tempfile.TemporaryDirectory(prefix="rdg-") as raw:
        root = Path(raw)
        recs = spread_recs(root / "cache")
        pipe.process_files = lambda files, **kw: [dict(r) for r in recs]
        try:
            o = opts("saddle")
            o.rtl = rtl
            res = REAL_TRY(root / "ch", root / "out", [Path(r["src"]) for r in recs[:1]], o, log=quiet, name="b")
        finally:
            pipe.process_files = REAL_FILES
        got = [p.stem for p in res["pages"]]
        want = ["001", "002_R", "002_L", "003"] if rtl else ["001", "002_L", "002_R", "003"]
        assert res.get("delegate") and got == want, got
        print(f"ok: половины разворота, {'RTL: правая первой' if rtl else 'LTR: левая первой'}")


def test_600(rtl: bool) -> None:
    with tempfile.TemporaryDirectory(prefix="rdg-") as raw:
        root = Path(raw)
        recs = spread_recs(root / "cache")
        for rec in recs:
            rec["preset"] = "samsung-laser"
            rec["cache"] = {"index": "hit", "final": "hit"}
        pipe.process_files = lambda files, **kw: [dict(r) for r in recs]
        try:
            o = opts("normal")
            o.rtl = rtl
            o.spreads_alone = True
            pages = []
            for rec in recs:
                src = Path(rec["src"])
                if src not in pages:
                    pages.append(src)
            man = REAL_TRY(root / "ch", root / "out", pages, o, log=quiet, name="b")
        finally:
            pipe.process_files = REAL_FILES
        assert [len(s["page_rects_px"]) for s in man["sheet_list"]] == [1, 2, 1], man["sheet_list"]
        lone = man["sheet_list"][0]
        mid = man["sheet_px"][0] // 2
        assert (lone["page_rects_px"][0][0] >= mid) is rtl, lone["page_rects_px"]
        spread = man["sheet_list"][1]
        placed = sorted(zip(spread["pages"], spread["page_rects_px"]), key=lambda item: item[1][0])
        assert "левая" in placed[0][0], placed
        assert "правая" in placed[1][0], placed
        assert spread["left_to_right"] == (spread["pages"][::-1] if rtl else spread["pages"])
        print(f"ok: обычная 600 dpi, разворот на своём листе, {'RTL' if rtl else 'LTR'}")


if __name__ == "__main__":
    for kind in ("saddle", "fuji"):
        test_sewn(kind, "rtl", "auto", True)
        test_sewn(kind, "ltr", "auto", False)
        test_sewn(kind, None, "auto", False)
        test_sewn(kind, "rtl", "ltr", False)   # вручную важнее сайта
        test_sewn(kind, "ltr", "rtl", True)
    for rtl in (False, True):
        test_halves(rtl)
        test_600(rtl)
    print("reading+pipeline: all checks passed")
