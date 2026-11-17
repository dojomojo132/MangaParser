"""Воркер конвейера для второй машины в одной сети.

Считает страницы уже скачанных глав и кладёт результат в общий кеш
downloads_up/pipeline. Ничего не качает, листы не собирает и не печатает.
Захват страницы общий с панелью: одну страницу не считают дважды.

Пример (пути — общая папка с основного компьютера):

    python -m print_layout.worker --input \\\\MAIN\\downloads --cache \\\\MAIN\\downloads_up\\pipeline --chapter vetrolom-17-142

При локальном апскейле на этой машине должен быть realesrgan-ncnn-vulkan.
upscale.backend=cloud — только шаг 4× через manga-upscale-api (пакет modal и токен Modal).
pipeline.backend=cloud — весь конвейер страницы через manga-pipeline-api по HTTP
(MANGA_PIPELINE_TOKEN или %USERPROFILE%\\.manga_pipeline_token), без modal и без exe.
Пресет тот же (--preset или pipeline.active_preset в местном config.json).
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

_IMG = (".jpg", ".jpeg", ".png", ".webp", ".avif")


def chapter_files(chapter_dir: Path) -> list[Path]:
    from .layout import natural_key
    files = [p for p in chapter_dir.iterdir() if p.is_file() and p.suffix.lower() in _IMG]
    return sorted(files, key=lambda p: natural_key(p.name))


def run_chapters(chapters: list[str], input_root: Path, cache: Path, preset: str | None,
                 from_scratch: bool = False) -> dict:
    os.environ["MANGAPARSER_PIPELINE_CACHE"] = str(cache)
    from .pipeline import is_active, process_files
    if preset is None and not is_active():
        raise SystemExit("пресет не выбран: укажите --preset samsung-laser (или другой) "
                         "либо pipeline.active_preset в config.json этой машины")
    cache.mkdir(parents=True, exist_ok=True)
    total = computed = 0
    for chapter in chapters:
        d = input_root / chapter
        if not d.is_dir():
            print(f"нет папки главы: {d}", file=sys.stderr)
            continue
        files = chapter_files(d)
        print(f"{chapter}: {len(files)} стр.")
        recs = process_files(files, chapter=chapter, preset=preset, from_scratch=from_scratch,
                             log=print, skip_legacy=preset is None)
        hits = sum(1 for r in recs if (r.get("cache") or {}).get("index") == "hit")
        total += len(recs)
        computed += len(recs) - hits
        print(f"{chapter}: готово {len(recs)}, из кеша {hits}, посчитано {len(recs) - hits}")
    return {"pages": total, "computed": computed}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m print_layout.worker", description=__doc__.split("\n\n")[0])
    ap.add_argument("--input", type=Path, required=True, help="папка downloads (локальная или сетевая)")
    ap.add_argument("--cache", type=Path, required=True, help="общая папка downloads_up/pipeline")
    ap.add_argument("--chapter", action="append", required=True, help="имя папки главы, можно несколько раз")
    ap.add_argument("--preset", default=None, help="пресет конвейера, если в местном config он не выбран")
    ap.add_argument("--from-scratch", action="store_true", help="не брать кеш этих страниц")
    a = ap.parse_args(argv)
    if not a.input.is_dir():
        print(f"нет папки исходников: {a.input}", file=sys.stderr)
        return 2
    run_chapters(a.chapter, a.input, a.cache, a.preset, a.from_scratch)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
