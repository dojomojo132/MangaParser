"""Ссылка на главу -> скачать -> собрать A4 -> пути к PDF/контакт-листу и команда печати. НИЧЕГО НЕ ПЕЧАТАЕТ.

python -m print_layout.run <url> [--rtl] [--marks corners|lines|both|none] [--target a4] [--margin 8]
                                 [--spreads-alone] [--volume N] [--chapter N|1-3] [--probe] [--no-build] [--json]
                                 [--no-request] [--parse]
Ссылку можно давать без https:// (hitomi.la/…, www.…, //…) — она нормализуется до подбора адаптера.
Коды выхода: 0 готово · 1 собрано, но проверка листов нашла проблемы · 2 ошибка источника/сети ·
3 сайт не поддерживается (заявка на адаптер в site_requests.json) · 4 вебтун (скачан, A4 не поддержан) ·
5 нужна глава (--chapter) · 6 нужен вход (auth_required: cookie/токен в print_layout/auth/<домен>.json).
"""
from __future__ import annotations

import argparse
import inspect
import json
import sys
import threading
import traceback
from pathlib import Path

from .__main__ import DEFAULT_IN, DEFAULT_OUT, PROJECT
from .cover import add_cover_args, cover_kwargs
from .layout import Options, build_chapter, list_pages, webtoon_check
from .sources import AuthRequired, NeedChapter, SourceError, UnsupportedSite, get_adapter, normalize_url
from .sources.download import download_chapter, existing_page

TARGETS = ("a4",)
EXIT = {"ok": 0, "downloaded": 0, "probe": 0, "layout_problems": 1, "unsupported_site": 3, "webtoon": 4,
        "need_chapter": 5, "auth_required": 6}


def print_command(chapter: str, sheets: str | None = None, dry: bool = False) -> str:
    # PowerShell (так вызывает Shell бота); рабочая папка — корень MangaParser
    cmd = f'Set-Location "{PROJECT}"; & "{sys.executable}" -m print_layout.send {chapter}'
    if sheets:
        cmd += f" --sheets {sheets}"
    if dry:
        cmd += " --dry-run"
    return cmd


def _fail(res, code, message, **kw):
    res.update(ok=False, status=code, error=code, message=message, **kw)
    return res


def run_url(url: str, rtl: bool = False, marks: str = "through", target: str = "a4", chapter: str | None = None,
            build: bool = True, probe: bool = False, margin_mm: float | None = None, spreads_alone: bool = False,
            page_numbers: bool = True, side_marks: bool = True,
            input_root: Path = DEFAULT_IN, out_root: Path = DEFAULT_OUT, log=print, progress=None,
            cover: str = "none", cover_page: int | None = None, cover_style: str = "classic",
            cover_art: str | None = None, cover_online: bool = True, cover_crop: list | None = None,
            request_adapter: bool = True, notify_background: bool = True, volume: str | None = None, reading: str | None = None,
            size: str = "max_a4", book_format: str = "145x205",
            merge_volume: bool = False, chapter_progress=None) -> dict:
    raw = url
    url = normalize_url(url)
    res = {"ok": False, "url": url, "target": target, "cwd": str(PROJECT), "python": sys.executable,
           "chapters": []}
    if raw != url:
        res["input_url"] = raw
    if not url.startswith("https://"):
        return _fail(res, "error", f"Это не похоже на ссылку: {str(raw)[:120]!r}")
    try:
        adapter = get_adapter(url)
        res["site"] = adapter.name
        if progress:
            progress("resolve", 0, 1)
        if volume not in (None, "") and "volume" in inspect.signature(adapter.resolve).parameters:
            metas = adapter.resolve(url, chapter, volume=str(volume))
        else:
            metas = adapter.resolve(url, chapter)
    except UnsupportedSite as e:
        dom = getattr(e, "domain", "")
        extra = {"domain": dom}
        if request_adapter and dom:
            from . import site_requests
            try:
                rec = site_requests.add(url, dom, str(e), background=notify_background)
                extra["site_request"] = {k: rec.get(k) for k in ("id", "status", "created_at", "webhook", "fresh")}
            except Exception as ex:  # очередь не должна ломать ответ
                extra["site_request_error"] = f"{type(ex).__name__}: {ex}"
        return _fail(res, "unsupported_site", str(e), **extra)
    except AuthRequired as e:
        return _fail(res, "auth_required", str(e), auth=e.info())
    except NeedChapter as e:
        return _fail(res, "need_chapter", str(e), available=e.chapters)
    except SourceError as e:
        return _fail(res, e.code, str(e))
    except Exception as e:  # сеть и прочее
        return _fail(res, "error", f"{type(e).__name__}: {e}")

    worst = "ok"
    res["plan"] = {"chapters": len(metas), "volumes": sorted({m.volume for m in metas if m.volume},
                                                              key=lambda v: float(v) if v.replace(".", "", 1).isdigit() else 0)}
    merging = merge_volume and len(metas) > 1 and not probe
    if merging:
        log(f"глав {len(metas)}: качаю все, затем склейка тома (отдельные главы не собираю — собрать можно в панели)")
    from . import pace
    chapter_slots = 1 if probe or build or len(metas) <= 1 else pace.chapter_slots(adapter.name)
    if chapter_slots > 1:
        log(f"скорость: {pace.LABEL['chapters']} ({adapter.name})")
    res["chapters"] = [None] * len(metas)
    state_lock = threading.Lock()

    def one(pair):
        nonlocal worst
        ci, meta = pair
        if chapter_progress and not probe:  # очередь: «глава X из Y»; там же проверка паузы/отмены
            chapter_progress(ci, len(metas), meta.title or meta.folder)
        ch = {"chapter": meta.folder, "title": meta.title, "source_url": meta.url, "site": meta.site,
              "warnings": meta.warnings}
        res["chapters"][ci - 1] = ch
        log(f"[{meta.site}] {meta.folder}  {meta.title}")
        if probe:
            try:
                pages = adapter.list_pages(meta)
                ch["reading_hint"] = meta.reading  # после list_pages: адаптер мог уточнить направление по размерам страниц
            except AuthRequired as e:
                ch.update(status="auth_required", error="auth_required", message=str(e), auth=e.info())
                with state_lock:
                    worst = "auth_required" if worst in ("ok", "probe") else worst
                return
            except Exception as e:
                ch.update(status=getattr(e, "code", "error"), error=getattr(e, "code", "error"), message=str(e))
                with state_lock:
                    worst = "error"
                return
            folder = Path(input_root) / meta.folder
            ch.update(status="probe", pages=len(pages), chapter_dir=str(folder),
                      already_downloaded=sum(1 for p in pages if folder.is_dir() and existing_page(folder, p.index)),
                      first_pages=[{"index": p.index, "url": p.url, "fallback_urls": p.fallback_urls, "ext": p.ext,
                                    "size": p.size, "width": p.width, "height": p.height} for p in pages[:5]])
            return
        try:
            dl = download_chapter(adapter, meta, input_root, log=log, progress=progress, out_root=out_root)
            ch["reading_hint"] = meta.reading  # list_pages внутри download_chapter
        except AuthRequired as e:
            ch.update(status="auth_required", error="auth_required", message=str(e), auth=e.info())
            with state_lock:
                worst = "auth_required" if worst == "ok" else worst
            return
        except SourceError as e:
            ch.update(status=e.code, error=e.code, message=str(e))
            with state_lock:
                worst = "error"
            return
        except Exception as e:
            ch.update(status="error", error="error", message=f"{type(e).__name__}: {e}")
            with state_lock:
                worst = "error"
            return
        chapter_dir = Path(dl["folder"])
        pages = list_pages(chapter_dir)
        try:  # библиотека: проект → том → глава (print_out/library.json)
            from . import library
            ch["library"] = library.register(chapter_dir, Path(out_root))
        except Exception as e:  # noqa: BLE001
            log(f"  библиотека: не привязал ({type(e).__name__}: {e})")
        ch.update(chapter_dir=str(chapter_dir), pages=len(pages), downloaded=dl["downloaded"],
                  skipped_existing=dl["skipped"])
        log(f"  скачано {dl['downloaded']}, уже было {dl['skipped']}, всего {len(pages)} стр. -> {chapter_dir}")
        if dl.get("missing"):
            msg = dl.get("incomplete_message") or "глава скачана не полностью"
            ch.update(incomplete=True, missing_pages=dl["missing"], message=msg)
            log("  " + msg)
            if not pages:
                ch.update(status="error", error="incomplete")
                with state_lock:
                    worst = "error"
                return
        is_webtoon, tall = webtoon_check(pages)
        if is_webtoon:
            ch.update(status="webtoon", error="webtoon", message="вебтун, раскладка A4 пока не поддержана "
                      f"({tall} из {len(pages)} кадров выше 3× ширины)")
            with state_lock:
                worst = "webtoon" if worst == "ok" else worst
            return
        if tall:
            meta.warnings.append(f"{tall} кадр(ов) выше 3× ширины — на A4 будут мелкими")
        if not build or merging:
            ch["status"] = "downloaded"
            return
        prev_man = Path(out_root) / meta.folder / "manifest.json"
        if not dl["downloaded"] and prev_man.is_file():
            # ничего нового не скачано, сборка уже есть — не пересобираем (сохраняются настройки раскладки главы)
            try:
                import json as _json
                pm = _json.loads(prev_man.read_text(encoding="utf-8"))
                ch.update(status="ok", sheets=pm["sheets"], problems=pm.get("problems", []), reused_build=True,
                          out_dir=str(prev_man.parent), pdf=str(prev_man.parent / pm["pdf"]))
                log("  сборка уже есть, новых страниц нет — не пересобираю")
                return
            except (ValueError, KeyError, OSError):
                pass
        opts = Options(rtl=rtl, reading=(reading or ("rtl" if rtl else "auto")), marks=marks, spreads_alone=spreads_alone, cover=cover, cover_page=cover_page,
                       cover_style=cover_style, cover_art=cover_art, cover_online=cover_online,
                       cover_crop=cover_crop)
        if margin_mm is not None:
            opts.margin_mm = margin_mm
        opts.page_numbers = page_numbers
        opts.side_marks = side_marks
        opts.size, opts.book_format = size, book_format
        man = build_chapter(chapter_dir, out_root, opts, log=log, progress=progress)
        out = Path(out_root) / meta.folder
        ch.update(status="ok" if not man["problems"] else "layout_problems", sheets=man["sheets"],
                  expected_sheets=man["expected_sheets"], problems=man["problems"],
                  warnings=meta.warnings + man.get("warnings", []),
                  out_dir=str(out), pdf=str(out / man["pdf"]), contact_sheet=str(out / man["contact"]),
                  sheet_png=[str(out / s["png"]) for s in man["sheet_list"]],
                  options={"rtl": man["options"].get("rtl", rtl), "reading": man.get("reading"), "marks": marks, "margin_mm": opts.margin_mm, "spreads_alone": spreads_alone,
                           "cover": cover, "cover_style": cover_style, "cover_page": cover_page, "cover_art": cover_art,
                           "cover_crop": cover_crop},
                  cover=(str(out / man["cover"]["path"]) if man.get("cover") else None),
                  cover_art_choice=({k: man["cover"].get(k) for k in ("art_page", "art_box", "reason", "art")
                                     if man["cover"].get(k)} if man.get("cover") else None),
                  print_command=print_command(meta.folder),
                  print_command_sheets_example=print_command(meta.folder, "1-3"),
                  print_dry_run_command=print_command(meta.folder, dry=True))
        with state_lock:
            if man["problems"] and worst == "ok":
                worst = "layout_problems"

    pace.run_limited(list(enumerate(metas, 1)), one, chapter_slots)
    res["chapters"] = [c for c in res["chapters"] if c]
    if probe and worst == "ok":
        worst = "probe"
    if probe:
        res["plan"]["pages"] = sum(c.get("pages") or 0 for c in res["chapters"])
    if merging and build:
        done = [c["chapter"] for c in res["chapters"] if c.get("status") == "downloaded"]
        opts = Options(rtl=rtl, reading=(reading or ("rtl" if rtl else "auto")), marks=marks, spreads_alone=spreads_alone, cover=cover,  # t281: «нет» остаётся «нет» (раньше принудительно "first")
                       cover_page=None, cover_style=cover_style, cover_online=cover_online)
        if margin_mm is not None:
            opts.margin_mm = margin_mm
        opts.page_numbers = page_numbers
        opts.side_marks = side_marks
        opts.size, opts.book_format = size, book_format
        try:
            from . import library
            res["bundles"] = library.volume_bundles(Path(out_root), done, Path(input_root), opts, log=log,
                                                    progress=progress)
            if any(b["problems"] for b in res["bundles"]) and worst == "ok":
                worst = "layout_problems"
        except Exception as e:  # noqa: BLE001
            res["bundle_error"] = f"{type(e).__name__}: {e}"
            log("склейка тома не вышла:", res["bundle_error"])
    res["ok"] = all(c.get("status") in ("ok", "downloaded", "probe") for c in res["chapters"])
    if worst == "error" and res["chapters"] and all(c.get("status") == "auth_required" for c in res["chapters"]
                                                    if c.get("status") not in ("ok", "downloaded", "probe")):
        worst = "auth_required"
    res["status"] = worst
    auths = [c["auth"] for c in res["chapters"] if c.get("auth")]
    if auths and "auth" not in res:
        res["auth"] = auths[0]
    if progress:
        progress("done", 1, 1)
    return res


def parse_link(url: str) -> dict:
    """Разбор ссылки адаптером (для панели и --parse): ссылка на тайтл + том + глава."""
    raw, url = url, normalize_url(url)
    res = {"ok": False, "input_url": raw, "url": url, "title_url": None, "volume": None, "chapter": None,
           "kind": "unknown"}
    if not url.startswith("https://"):
        res.update(error="error", message="это не похоже на ссылку")
        return res
    try:
        adapter = get_adapter(url)
    except UnsupportedSite as e:
        res.update(error="unsupported_site", message=str(e), domain=getattr(e, "domain", ""))
        return res
    res["site"] = adapter.name
    try:
        p = adapter.parse_url(url) or {}
    except AuthRequired as e:
        res.update(error="auth_required", message=str(e), auth=e.info())
        return res
    except Exception as e:  # noqa: BLE001
        res.update(error=getattr(e, "code", "error"), message=f"{e}")
        return res
    res.update({k: p.get(k) for k in ("title_url", "volume", "chapter", "kind")}, ok=True)
    return res


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m print_layout.run",
                                 description="Ссылка на главу -> downloads/<глава> -> print_out/a4/<глава>. Без печати.")
    ap.add_argument("url")
    ap.add_argument("--reading", choices=["auto", "ltr", "rtl"], default=None,
                    help="направление: auto — по сайту главы (по умолчанию), ltr, rtl")
    ap.add_argument("--rtl", action="store_true", help="синоним --reading rtl")
    ap.add_argument("--marks", choices=["through", "corners", "lines", "both", "none"], default="through",
                    help="through — сквозные линии реза + засечки (по умолчанию)")
    ap.add_argument("--size", choices=["standard", "max_a4", "book"], default="max_a4",
                    help="standard — поля 8 мм; max_a4 — поля до предела MP220; book — 1 стр. на A4 книжный")
    ap.add_argument("--book-format", choices=["145x205", "a5"], default="145x205", help="для --size book")
    ap.add_argument("--margin", type=float, help="поля, мм (по умолчанию 8)")
    ap.add_argument("--spreads-alone", action="store_true", help="развороты по одному на лист")
    ap.add_argument("--no-page-numbers", action="store_true", help="без мелких номеров страниц на листе")
    ap.add_argument("--no-side-marks", action="store_true", help="без метки стороны листа «л.N · 1/2»")
    ap.add_argument("--target", choices=TARGETS, default="a4")
    ap.add_argument("--volume", help="том (вместе с --chapter для ссылки на тайтл; mangabuff строит ссылку на главу сам)")
    ap.add_argument("--merge-volume", action="store_true",
                    help="несколько глав: после скачивания склеить каждый том в одну сборку с обложкой «Том N»")
    ap.add_argument("--parse", action="store_true", help="только разобрать ссылку: ссылка на тайтл, том, глава (JSON)")
    ap.add_argument("--chapter", help="для ссылки на тайтл (honey-manga /book/): N или диапазон 1-3, 1,4,7-9")
    add_cover_args(ap)
    ap.add_argument("--probe", action="store_true", help="только метаданные и первые URL страниц, без скачивания")
    ap.add_argument("--no-build", action="store_true", help="только скачать")
    ap.add_argument("--json", action="store_true", help="итог одним JSON в stdout (лог — в stderr)")
    ap.add_argument("--no-request", action="store_true",
                    help="для неподдерживаемого сайта не ставить заявку на адаптер (site_requests.json/вебхук)")
    a = ap.parse_args(argv)
    log = (lambda *x: print(*x, file=sys.stderr, flush=True)) if a.json else print
    if a.parse:
        r = parse_link(a.url)
        print(json.dumps(r, ensure_ascii=False, indent=1))
        return 0 if r["ok"] else EXIT.get(r.get("error"), 2)
    try:
        res = run_url(a.url, a.rtl, a.marks, a.target, a.chapter, not a.no_build, a.probe, a.margin,
                      a.spreads_alone, log=log, request_adapter=not a.no_request, reading=a.reading or ("rtl" if a.rtl else "auto"), size=a.size, book_format=a.book_format, notify_background=False,
                      volume=a.volume, merge_volume=a.merge_volume, page_numbers=not a.no_page_numbers, side_marks=not a.no_side_marks,
                      **cover_kwargs(a))
    except Exception as e:
        traceback.print_exc(file=sys.stderr)
        res = {"ok": False, "url": a.url, "status": "error", "error": "error", "message": f"{type(e).__name__}: {e}",
               "chapters": []}
    if a.json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    else:
        if res.get("input_url"):
            print("ссылка исправлена:", res["url"])
        if res.get("error"):
            print("ОШИБКА:", res.get("message", res["error"]))
        if res.get("site_request"):
            sr = res["site_request"]
            print(f"  заявка на адаптер: {sr['id']} ({sr['status']}); вебхук: "
                  f"{(sr.get('webhook') or {}).get('error') or (sr.get('webhook') or {}).get('http_status') or 'в фоне'}")
        if res.get("auth"):
            au = res["auth"]
            print(f"  нужен вход на {au['domain']} ({au['kind']}, {au['reason']}); сохранено: "
                  f"{'да' if au['saved'].get('saved') else 'нет'}\n  {au['hint']}")
        for c in res.get("available", [])[:300]:
            print(f"  том {c['volume']} розд. {c['chapter']}{' (платна)' if c['paid'] else ''}  {c['title']}  {c['url']}")
        for c in res["chapters"]:
            print(f"\n== {c['chapter']}: {c.get('status')}  {c.get('title', '')}")
            for k in ("message", "chapter_dir", "pages", "already_downloaded", "sheets", "pdf", "contact_sheet",
                      "print_command", "print_dry_run_command"):
                if c.get(k) not in (None, ""):
                    print(f"  {k}: {c[k]}")
            for p in c.get("first_pages", []):
                print(f"  стр. {p['index']}: {p['url']}")
            for w in c.get("warnings", []):
                print("  ВНИМАНИЕ:", w)
            for p in c.get("problems", []):
                print("  ПРОБЛЕМА:", p)
        for b in res.get("bundles", []):
            print(f"\n== склейка {b['id']} ({b['title']}): {b['sheets']} лист., проблем {len(b['problems'])}\n  pdf: {b['pdf']}")
        if res.get("plan") and a.probe:
            print(f"\nплан: глав {res['plan']['chapters']}, страниц ~{res['plan'].get('pages', 0)}")
    return EXIT.get(res.get("status"), 2)


if __name__ == "__main__":
    sys.exit(main())
