"""Локальный интерфейс предпросмотра и печати: python -m print_layout.server [--port 43125] [--print-dry-run]

Только 127.0.0.1. Ссылка -> «Скачать» (только картинки), обработка и раскладка — отдельно, список глав, сетка листов A4,
лайтбокс, настройки с пересборкой, сводка и предупреждения, печать выбранных листов после подтверждения
в модальном окне. Печать только по нажатию.
"""
from __future__ import annotations

import argparse
import json
import re
import sys


def _safe_stdio():
    # консоль Windows (cp1251) падает на «→» и т.п.: пишем utf-8, непредставимое заменяем
    for st in (sys.stdout, sys.stderr):
        try:
            if st is not None:
                st.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

import math
import mimetypes
import threading
import time
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from . import mobile_auth
from pathlib import Path
from urllib.parse import quote, unquote, urlparse, parse_qs

from . import auth, library, printed, site_requests, tasks, trash, upscale
from .__main__ import DEFAULT_IN, DEFAULT_OUT
from .layout import (Options, build_bundle, build_chapter, cached_pages, excluded_names, list_chapters,
                     list_pages, pipeline_enabled, set_excluded)
from .sources.base import AuthRequired, normalize_url

_safe_stdio()

HERE = Path(__file__).resolve().parent
CFG = {"input": DEFAULT_IN, "out": DEFAULT_OUT, "force_dry": False, "state": None}
LOCK = threading.Lock()
JOBS: dict = {}
Q: list = []  # [tasks.Queue] — очередь загрузок/печати (создаётся в main)


def queue() -> "tasks.Queue | None":
    return Q[0] if Q else None


def _read_json(p: Path):
    from .fscache import read_json
    try:
        return read_json(p)
    except OSError:
        return None


_NO_THUMB = object()


def _thumb_url(name: str, pages: list[Path]) -> str:
    """Версия в адресе — mtime первой страницы, чтобы долгий кеш браузера не показывал старый кадр."""
    ver = 0
    if pages:
        from .fscache import cached_stat
        st = cached_stat(pages[0])
        if st is not None:
            ver = st.st_mtime_ns
    return "/thumb/" + quote(name) + ".jpg?v=" + format(ver, "x")


def _substitutes_pages(d: Path) -> bool:
    """Старый апскейл может подменить первую страницу файлом из другой папки — тогда mtime главы недостаточно."""
    if not upscale.UP_ROOT:
        return False
    on = pipeline_enabled()
    if on is True:
        return False
    if on is None:
        return True
    try:
        r = upscale.root()
        d = Path(d)
        if r is None or d.parent == r or d.parent.parent == r:
            return False
        return bool(upscale.is_active(d.name))
    except Exception:
        return True


def _thumb_fresh(d: Path, t: Path):
    """Готовый файл миниатюры, если он не старше первой страницы. None — надо смотреть страницы."""
    try:
        if not t.is_file():
            return None
        ts = t.stat()
    except OSError:
        return None
    cached = cached_pages(d)
    if cached is not None:
        if not cached:
            return _NO_THUMB
        try:
            if ts.st_mtime >= cached[0].stat().st_mtime:
                return t
        except OSError:
            return None
        return None
    try:
        if ts.st_mtime >= Path(d).stat().st_mtime:
            return t
    except OSError:
        return None
    return None


def thumb_path(d: Path) -> Path | None:
    d = Path(d)
    t = CFG["out"] / "_thumbs" / f"{d.name}.jpg"
    if not _substitutes_pages(d):
        fresh = _thumb_fresh(d, t)
        if fresh is _NO_THUMB:
            return None
        if fresh is not None:
            return fresh
    pages = list_pages(d, include_excluded=True)
    if not pages:
        return None
    try:
        stale = (not t.is_file()) or t.stat().st_mtime < pages[0].stat().st_mtime
    except OSError:
        stale = True
    if stale:
        from PIL import Image
        t.parent.mkdir(parents=True, exist_ok=True)
        with Image.open(pages[0]) as im:
            im = im.convert("RGB")
            im.thumbnail((120, 170))
            im.save(t, quality=82)
    return t


def page_thumb(d: Path, n: int, pages: list[Path] | None = None, name: str | None = None,
               size=(150, 220), prefix: str = "p") -> Path | None:
    pages = pages if pages is not None else list_pages(d, include_excluded=True)
    if not 1 <= n <= len(pages):
        return None
    src = pages[n - 1]
    try:  # t321: токен страницы в имени файла - после удаления/возврата страницы номера сдвигаются, старые превью не подходят
        import hashlib as _hl
        _s = src.stat()
        tok = _hl.md5(f"{src}|{_s.st_size}|{_s.st_mtime_ns}|{size}".encode("utf-8")).hexdigest()[:6]
    except OSError:
        tok = "0"
    t = CFG["out"] / "_thumbs" / (name or d.name) / f"{prefix}{n:03d}-{tok}.jpg"
    if not t.is_file() or t.stat().st_mtime < src.stat().st_mtime:
        from PIL import Image
        t.parent.mkdir(parents=True, exist_ok=True)
        with Image.open(src) as im:
            im = im.convert("RGB")
            im.thumbnail(size)
            im.save(t, quality=82)
    return t


TITLE_CACHE: dict = {}  # url_key(title_url) -> {"info", "poster_tmp"} для «+ проект»


def title_info_payload(raw: str) -> dict:
    """GET /api/title-info: название/обложка/автор/главы по ссылке; дубль проекта; неизвестный сайт -> заявка."""
    import hashlib

    from .sources import UnsupportedSite, get_adapter
    url = normalize_url(raw)
    if not url.startswith("https://"):
        return {"ok": False, "error": "error", "message": "это не похоже на ссылку"}
    try:
        a = get_adapter(url)
    except UnsupportedSite as e:
        dom = getattr(e, "domain", "")
        out = {"ok": False, "error": "unsupported_site", "message": str(e), "domain": dom, "url": url}
        if dom:
            try:
                rec = site_requests.add(url, dom, str(e))
                out["site_request"] = {k: rec.get(k) for k in ("id", "status", "created_at", "webhook", "fresh")}
            except Exception as ex:  # noqa: BLE001
                out["site_request_error"] = f"{type(ex).__name__}: {ex}"
        return out
    lib = library.load(CFG["out"])
    try:
        info = dict(a.title_info(url), site=a.name)
    except AuthRequired as e:
        return {"ok": False, "error": "auth_required", "message": str(e), "auth": e.info(), "site": a.name, "url": url}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": getattr(e, "code", "error"), "message": f"{type(e).__name__}: {e}", "site": a.name}
    dup = library.find_project_by_url(lib, info.get("title_url") or url)
    key = library.url_key(info.get("title_url") or url)
    tmp = None
    if info.get("poster_url"):
        tmp = library.projects_dir(CFG["out"]) / "_preview" / (hashlib.sha1(key.encode()).hexdigest()[:16] + ".jpg")
        try:
            library.fetch_poster(info, tmp) if not tmp.is_file() else None
        except Exception as e:  # noqa: BLE001
            info["poster_error"] = str(e)
            tmp = None
    TITLE_CACHE[key] = {"info": info, "poster_tmp": tmp}
    pub = {k: v for k, v in info.items() if k not in ("poster_headers", "poster_fallback_urls")}
    return {"ok": True, "url": url, "info": pub, "key": key,
            "poster_preview": f"/ppreview/{tmp.name}" if tmp else None,
            "existing": {"id": dup, "title": lib["projects"][dup]["title"]} if dup else None}


def create_project_from_url(raw: str, title: str = "", key: str = "") -> dict:
    """Тот же путь, что «Новый проект» по ссылке: title_info и library.create_project.

    key — разбор, который окно уже положило в TITLE_CACHE (повторный запрос на сайт не нужен).
    Очередь ключ не передаёт и идёт через title_info_payload. Если проект уже есть — ok и exists.
    """
    url = normalize_url(raw)
    cached = TITLE_CACHE.get(str(key)) if key else None
    if cached and isinstance(cached.get("info"), dict):
        info = cached["info"]
        lib = library.load(CFG["out"])
        dup = library.find_project_by_url(lib, info.get("title_url") or url)
        if dup:
            return {"ok": True, "exists": True, "id": dup, "title": lib["projects"][dup]["title"]}
        poster = cached.get("poster_tmp")
    else:
        looked = title_info_payload(url)
        if not looked.get("ok"):
            return looked
        if looked.get("existing"):
            ex = looked["existing"]
            return {"ok": True, "exists": True, "id": ex["id"], "title": ex["title"]}
        cached = TITLE_CACHE.get(looked["key"]) or {}
        info = cached.get("info") or looked["info"]
        poster = cached.get("poster_tmp")
    try:
        project = library.create_project(CFG["out"], str(title or ""), url, info, poster)
    except FileExistsError as e:
        lib = library.load(CFG["out"])
        pid = str(e)
        return {"ok": True, "exists": True, "id": pid, "title": lib["projects"][pid]["title"]}
    return {"ok": True, "exists": False, "id": project["id"], "title": project["title"]}


def _link_queue_file() -> Path:
    root = CFG.get("state") or Path(CFG["out"]).parent
    return Path(root) / "link_queue.json"


def link_queue_handle(body: dict) -> dict:
    from . import link_queue as lq
    path = _link_queue_file()
    op = str(body.get("op") or ("add" if body.get("url") else "list"))
    if op == "add":
        return lq.add_url(path, body.get("url") or "")
    if op == "list":
        return lq.list_items(path)
    if op == "remove":
        return lq.remove_item(path, str(body.get("id") or ""))
    if op == "process":
        return link_queue_start()
    raise ValueError("op: add, list, remove или process")


_LQ_START = threading.Lock()


def link_queue_start() -> dict:
    """Поставить обработку очереди в ту же полосу заданий. Повторный запуск не стартует вторую."""
    from . import link_queue as lq
    with _LQ_START:
        return _link_queue_start(lq)


def _link_queue_start(lq) -> dict:
    running = [j for j in JOBS.values() if j.get("kind") == "linkqueue" and j.get("state") == "running"]
    if running:
        return {"ok": True, "already": True, "job": running[0]["id"]}
    path = _link_queue_file()
    lq.requeue_running(path)
    if not lq.has_queued(path):
        return {"ok": True, "already": False, "empty": True, "processed": 0}
    jid, job = new_job("linkqueue")
    job["title"] = "Очередь ссылок"
    job["nolock"] = True  # разбор сайта не держит общий LOCK панели

    def work():
        return lq.process_pending(path, create_project_from_url)

    run_job(job, work)
    return {"ok": True, "already": False, "job": jid}


BUSY_KINDS = ("run", "update", "build", "merge", "print", "rebuild", "upscale", "pipeline", "layout", "process")  # t468: + обработка
RESTART_ARGS: list[str] = []
RESTART_PORT = 43125


def busy_payload() -> dict:
    """Идёт ли сейчас скачивание/«Обновить»/сборка/раскладка/печать (для безопасного перезапуска сервера). t459: kind=layout тоже busy."""
    jobs = [{k: j.get(k) for k in ("id", "kind", "stage", "done", "total", "ch_i", "ch_n", "ch_label", "backend", "paused")} |
            {"running_s": round(time.time() - j.get("started", time.time()))}
            for j in list(JOBS.values()) if j.get("state") == "running" and j.get("kind") in BUSY_KINDS]
    q = queue()
    from . import printjobs
    pj = printjobs.active_count()
    out = {"busy": bool(jobs) or pj > 0, "jobs": jobs, "print_jobs": pj}
    if q:
        # очередь: идущая загрузка/печать уже в jobs; ждущие и запланированные переживут перезапуск
        out["queue"] = q.counts()
    return out


def schedule_restart() -> dict:
    """Поднять тот же сервер заново: код из этой папки, те же аргументы запуска. Ответ уходит до остановки процесса."""
    import os
    import subprocess
    root = Path(__file__).resolve().parent.parent
    log_dir = Path(CFG["state"]) / "runlogs"
    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out_log = log_dir / f"server_{stamp}.log"
    err_log = log_dir / f"server_{stamp}.err.log"
    script = log_dir / f"restart_{stamp}.ps1"

    def q(s) -> str:
        return "'" + str(s).replace("'", "''") + "'"

    arg_ps = ",".join(q(a) for a in ["-m", "print_layout.server", *RESTART_ARGS])
    script.write_text(
        "\n".join([
            "$ErrorActionPreference = 'Continue'",
            "Start-Sleep -Seconds 1",
            f"Stop-Process -Id {os.getpid()} -Force -ErrorAction SilentlyContinue",
            "$deadline = (Get-Date).AddSeconds(25)",
            "while ((Get-Date) -lt $deadline) {",
            f"  $still = Get-NetTCPConnection -LocalPort {RESTART_PORT} -State Listen -ErrorAction SilentlyContinue",
            "  if (-not $still) { break }",
            "  Start-Sleep -Milliseconds 300",
            "}",
            f"Start-Process -FilePath {q(sys.executable)} -ArgumentList @({arg_ps}) -WorkingDirectory {q(root)} -WindowStyle Hidden -RedirectStandardOutput {q(out_log)} -RedirectStandardError {q(err_log)}",
            "",
        ]),
        encoding="utf-8",
    )
    subprocess.Popen(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        cwd=str(root),
        creationflags=0x00000008 | 0x00000200 | 0x08000000,
        close_fds=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return {"ok": True, "message": "Панель перезапускается. Страница обновится сама.", "log": str(out_log)}


def _progress_job(j, qjobs) -> bool:
    """Идущие задания и итог остановленной домашней обработки, пока это текущее задание главы."""
    if j.get("id") in qjobs:
        return False
    if j.get("state") == "running":
        return True
    res = j.get("result")
    return (j.get("kind") == "process" and j.get("id") in set(PROCESS_JOBS.values())
            and isinstance(res, dict) and res.get("stopped"))


def progress_payload() -> dict:
    """Панель хода: задания очереди и фоновые работы (сборка, раскладка, …) со своим прогрессом."""
    q = queue()
    qt, qjobs = [], set()
    if q:
        for t in sorted([x for x in q.data["tasks"] if x.get("state") in tasks.ACTIVE], key=lambda x: x.get("order", 0)):
            v = q.view(t)
            qjobs.add(t.get("job"))
            qt.append({k: v.get(k) for k in ("id", "kind", "title", "state", "state_label", "progress", "position",
                                             "not_before", "stopping")})
    jobs = [{k: j.get(k) for k in ("id", "kind", "stage", "done", "total", "ch_i", "ch_n", "ch_label", "threads", "title", "lane", "resources", "stages", "paused", "result")} |
            {"running_s": round(time.time() - j.get("started", time.time())),
             "position": proc_position(j)}
            for j in list(JOBS.values()) if _progress_job(j, qjobs)]
    return {"ok": True, "tasks": qt, "jobs": jobs}


def delete_conflicts(names: list[str]) -> dict:
    """Что из удаляемого сейчас в очереди/качается/собирается/печатается -> {имя: причина}."""
    lib = library.load(CFG["out"])
    out = {}
    q = queue()
    tasks_ = [t for t in (q.data["tasks"] if q else []) if t.get("state") in tasks.ACTIVE]
    for n in names:
        rec = lib["chapters"].get(n) or lib["bundles"].get(n) or {}
        pid = rec.get("project")
        for t in tasks_:
            label = tasks.LABEL.get(t["state"], t["state"]) if hasattr(tasks, "LABEL") else t["state"]
            if t["kind"] == "print" and (any(it.get("name") == n for it in t.get("items") or [])
                                         or (t.get("item_project") and t.get("item_project") == pid)):
                out[n] = f"в очереди печати: «{t.get('title')}» ({label})"
            elif t["kind"] == "download" and pid and t.get("project") == pid:
                out[n] = f"проект в очереди загрузки: «{t.get('title')}» ({label})"
        for j in list(JOBS.values()):
            if j.get("state") == "running" and j.get("kind") in ("build", "merge", "print") and \
                    n in json.dumps(j.get("result") or {}, ensure_ascii=False) + " ".join(list(map(str, j.get("log") or []))[-5:]):
                out[n] = "сейчас собирается/печатается"
    return out


def delete_plan(names: list[str]) -> dict:
    pl = trash.plan(CFG["out"], names)
    all_ = [x["name"] for k in ("chapters", "bundles", "bundles_auto") for x in pl[k]]
    pl["blocked"] = delete_conflicts(all_)
    pl["busy"] = busy_payload()["busy"]
    return pl


def project_delete_plan(pid: str) -> dict:
    """t291: что уйдёт в корзину при удалении проекта целиком (главы, склейки, запись проекта, обложки)."""
    lib = library.load(CFG["out"])
    pr = lib["projects"].get(pid)
    if not pr:
        raise KeyError(f"нет проекта {pid}")
    names = [n for n, c in lib["chapters"].items() if c.get("project") == pid] + \
            [b for b, r in lib["bundles"].items() if r.get("project") == pid]
    pl = delete_plan(names)
    q = queue()
    for t in (q.data["tasks"] if q else []):
        if t.get("project") == pid and t.get("state") in tasks.ACTIVE and t.get("kind") in ("download", "update", "print"):
            pl["blocked"]["__project"] = f"в очереди: «{t.get('title')}»"
            break
    if any(j.get("state") == "running" and j.get("kind") in ("run", "update") for j in list(JOBS.values())):
        pl["blocked"]["__project"] = "сейчас идёт скачивание/обновление — дождитесь окончания"
    pl["project"] = {"id": pid, "title": pr.get("title"), "folder": pr.get("folder")}
    pl["names"] = names
    return pl


def check_site_auth(domain: str) -> dict | None:
    from .sources import ADAPTERS
    a = next((x for x in ADAPTERS if domain in x.domains), None)
    if not a:
        return None
    try:
        return a.check_auth()
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "message": f"не проверил: {type(e).__name__}"}


_POSTER_TRIED: set = set()


def _auto_posters(lib: dict) -> None:
    """t229: проекты, созданные автоматически из загрузки (строка ссылки / очередь), раньше оставались без
    обложки - постер качался только в «Новый тайтл» (create_project). Докачиваем в фоне один раз за запуск."""
    for pid, p in list((lib.get("projects") or {}).items()):
        if pid in _POSTER_TRIED or not p.get("url") or p.get("duplicate_of") or p.get("collection"):
            continue
        dest = library.poster_path(CFG["out"], pid)
        if dest.is_file():
            continue
        _POSTER_TRIED.add(pid)

        def job(pid=pid, url=p["url"], dest=dest):
            try:
                from .sources import get_adapter
                info = get_adapter(url).title_info(url)
                dest.parent.mkdir(parents=True, exist_ok=True)
                library.fetch_poster(info, dest)
                print(f"[poster] {pid}: скачана обложка")
            except Exception as e:  # noqa: BLE001
                print(f"[poster] {pid}: не скачалась ({e})")
        threading.Thread(target=job, daemon=True).start()


def lib_now() -> dict:
    lib = library.sync(CFG["input"], CFG["out"])
    try:
        _auto_posters(lib)
    except Exception as e:  # noqa: BLE001
        print(f"[poster] пропуск: {e}")
    return lib


_BG_LOCK = threading.Lock()
_BG_SYNC = {"running": False, "seen": None, "thread": None}


def schedule_library_sync(rev: str | None = None) -> None:
    """Полная сверка downloads с library.json не на пути /api/library/rev: один фоновый проход на отпечаток."""
    if rev is None:
        rev = library.cheap_rev(CFG["input"], CFG["out"])
    with _BG_LOCK:
        if _BG_SYNC["running"] or _BG_SYNC["seen"] == rev:
            return
        _BG_SYNC["running"] = True
        _BG_SYNC["seen"] = rev

        def job():
            try:
                library.sync(CFG["input"], CFG["out"])
            except Exception:  # noqa: BLE001
                traceback.print_exc()
            finally:
                with _BG_LOCK:
                    _BG_SYNC["running"] = False
                    try:
                        _BG_SYNC["seen"] = library.cheap_rev(CFG["input"], CFG["out"])
                    except Exception:  # noqa: BLE001
                        _BG_SYNC["seen"] = rev

        t = threading.Thread(target=job, name="library-sync", daemon=True)
        _BG_SYNC["thread"] = t
        t.start()


def chapters_payload() -> dict:
    """Дерево библиотеки за один обход папок: сводки глав общие для дерева и склеек."""
    from .fscache import batch
    with batch():
        return _chapters_payload()


def _chapters_payload() -> dict:
    root = Path(CFG["input"])
    present_list = list_chapters(root)
    lib = library.sync(root, CFG["out"], present={d.name: d for d in present_list})
    try:
        _auto_posters(lib)
    except Exception as e:  # noqa: BLE001
        print(f"[poster] пропуск: {e}")
    infos: dict = {}
    known = lib.get("chapters") or {}
    shown = library.visible_names(lib)
    for d in present_list:
        if d.name not in shown or (known.get(d.name) or {}).get("hidden"):
            continue
        infos[d.name] = chapter_info(d, lib=lib)
    for bid, rec in (lib.get("bundles") or {}).items():
        infos[bid] = chapter_info(rec, lib=lib)
    from .duplex import settings as _print_settings
    return {"input": str(CFG["input"]), "out": str(CFG["out"]), "force_dry": CFG["force_dry"],
            "printers": printers(), "saved_printer": (_print_settings().get("printer") or None),
            "tree": tree_payload(lib, infos), "folders": library.folders_view(lib),
            "requests": requests_payload(), "auth": auth_list()}


def bundle_dirs(rec: dict) -> list[Path]:
    """Папки склейки как записаны. Если папки нет — текущая версия той же главы, список не переписывается."""
    try:
        lib = library.load(CFG["out"])
    except Exception:  # noqa: BLE001
        lib = {}
    return [library.bundle_chapter_dir(lib, CFG["input"], n) for n in (rec.get("chapters") or [])]


def bundle_pages(rec: dict, include_excluded: bool = False) -> list[Path]:
    covs = library.bundle_chapter_covers(CFG["out"], CFG["input"], rec, include_excluded)  # t303 п.9: обложки глав (если включены)
    out: list[Path] = []
    for d, c in zip(bundle_dirs(rec), covs):
        if c:
            out.append(c)
        out += list_pages(d, include_excluded) if d.is_dir() else []
    return out + library.bundle_extra_pages(CFG["out"], rec, include_excluded)


def item_all_pages(item) -> list[Path]:
    """Все страницы главы/склейки, включая исключённые (для просмотра постранично)."""
    return bundle_pages(item, True) if isinstance(item, dict) else list_pages(item, include_excluded=True)


def excluded_indexes(item) -> list[int]:
    """Номера (с 1, по всем страницам) исключённых страниц."""
    cache: dict = {}
    out = []
    for i, p in enumerate(item_all_pages(item), 1):
        if p.parent not in cache:
            cache[p.parent] = excluded_names(p.parent)
        if p.name in cache[p.parent]:
            out.append(i)
    return out


def exclude_pages(name: str, pages: list, exclude: bool) -> dict:
    """Исключить/вернуть страницы (номера по всем страницам). Пишет <папка главы>/.excluded.json, файлы не трогает.
    Ключ кеша раскладок (layout_key) считается по оставшимся страницам — раскладки этой главы пересоберутся
    при следующем выборе режима; старые сборки и кеш не удаляются."""
    item = find_item(name)
    allp = item_all_pages(item)
    idx = sorted({int(n) for n in pages if 1 <= int(n) <= len(allp)})
    by_dir: dict = {}
    for n in idx:
        by_dir.setdefault(allp[n - 1].parent, set()).add(allp[n - 1].name)
    for d, names in by_dir.items():
        cur = excluded_names(d)
        set_excluded(d, (cur | names) if exclude else (cur - names))
    ex = excluded_indexes(item)
    if len(ex) >= len(allp):
        for d, names in by_dir.items():  # нельзя исключить всё — откат
            cur = excluded_names(d)
            set_excluded(d, cur - names)
        raise ValueError("нельзя исключить все страницы")
    return {"excluded": excluded_indexes(item), "pages": len(allp)}


# ---------- t321: «Удалить» страницу из главы полностью (файл НЕ стирается: уходит в <глава>/_deleted/, можно вернуть) ----------
DELETED_DIR = "_deleted"
DELETED_FILE = ".deleted.json"


def deleted_items(chdir: Path) -> list:
    """Записи удалённых страниц главы (только те, чей файл реально лежит в _deleted/)."""
    out = []
    for x in (_read_json(Path(chdir) / DELETED_DIR / DELETED_FILE) or {}).get("items") or []:
        if isinstance(x, dict) and x.get("name") and (Path(chdir) / DELETED_DIR / (x.get("stored") or x["name"])).is_file():
            out.append(x)
    return out


def _deleted_save(chdir: Path, items: list) -> None:
    f = Path(chdir) / DELETED_DIR / DELETED_FILE
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f.name + ".tmp")
    tmp.write_text(json.dumps({"items": items}, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(f)
    from .layout import drop_page_cache
    drop_page_cache(chdir)


def _del_items_of(name: str, chs) -> list:
    """Сама глава/склейка + склейки, в которые входят эти главы (у них свои настройки обложки с номерами страниц)."""
    out = [name]
    for c in chs:
        if c not in out:
            out.append(c)
    for bid, b in library.load(CFG["out"])["bundles"].items():
        if bid not in out and set(chs) & set(b.get("chapters") or []):
            out.append(bid)
    return out


def _del_blocker(items: list, chs, ignore_up: bool = False) -> str | None:
    """Пока по главе идёт печать/незакрыт дуплекс/собирается раскладка/идёт апскейл - страницы не трогаем (оборот должен совпасть с лицом)."""
    for n in items:
        pl = print_lock(n)
        if pl:
            return f"«{n}»: {pl['reason']}"
        if layout_building(n):
            return f"«{n}»: сейчас собирается раскладка"
    if not ignore_up and up_running(list(chs)):
        return "идёт апскейл этой главы — дождитесь окончания"
    return None


def _page_key(p: Path) -> str:
    return f"{upscale.orig_dir(p.parent)}|{p.name}"


def _snap_pages(items: list) -> dict:
    out = {}
    for n in items:
        try:
            out[n] = [_page_key(p) for p in item_all_pages(find_item(n))]
        except Exception:  # noqa: BLE001
            pass
    return out


def _remap_cover_pages(before: dict, alias: dict | None = None, second: dict | None = None) -> None:
    """В настройках обложки 'page:N' и excluded_by_cover - номера по всем страницам; после удаления/возврата страницы номера сдвигаются."""
    for nm, old in before.items():
        try:
            new = [_page_key(p) for p in item_all_pages(find_item(nm))]
            if old == new:
                continue
            pos = {s: i for i, s in enumerate(new, 1)}
            mp = {i: pos.get(s) or (pos.get(alias[s]) if alias and s in alias else None) for i, s in enumerate(old, 1)}
            sec = {i: pos[second[s]] for i, s in enumerate(old, 1) if second and s in second and second[s] in pos}  # t335: 2-я половина разделённой страницы
            f = _ps_path(nm).with_name(".cover_settings.json")
            st = _read_json(f)
            if not st and not sec:
                continue
            st = dict(st or {})
            ch = False
            of = st.get("front", "page:1")
            for k in ("front", "spine", "back", "inner"):
                v = st.get(k)
                if isinstance(v, str) and v.startswith("page:") and v[5:].isdigit():
                    nn = mp.get(int(v[5:]))
                    nv = f"page:{nn}" if nn else ("page:1" if k == "front" else None)
                    if nv != v:
                        if nv is None:
                            st.pop(k, None)
                        else:
                            st[k] = nv
                        if k == "front" and not nn:
                            st["exclude_front"] = False
                        ch = True
            if isinstance(of, str) and of.startswith("page:") and of[5:].isdigit() and int(of[5:]) in sec and not st.get("back"):
                st["back"] = f"page:{sec[int(of[5:])]}"  # разворот-лицо: лицо = 1-я половина, оборот = 2-я
                ch = True
            e = st.get("excluded_by_cover")
            if isinstance(e, int) and mp.get(e) != e:
                if mp.get(e):
                    st["excluded_by_cover"] = mp[e]
                else:
                    st.pop("excluded_by_cover", None)
                ch = True
            if ch:
                tmp = f.with_name(f.name + ".tmp")
                tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
                tmp.replace(f)
        except Exception as e:  # noqa: BLE001
            print("[delete] cover remap:", nm, e, flush=True)


def _variant_dirs(chapter: str) -> list:
    r = upscale.root()
    if not r or not r.is_dir():
        return []
    return [v for v in sorted(r.iterdir()) if v.is_dir() and (v / chapter).is_dir()]


def delete_pages(name: str, pages: list) -> dict:
    """Удалить страницы (номера по всем страницам, с 1) из главы: оригинал -> <глава>/_deleted/, варианты апскейла
    (downloads_up/<вариант>/<глава>/) -> там же в _deleted/, запись из .excluded.json убирается. Ничего не стирается.
    Ключ кеша раскладок (layout_key) считается по списку страниц - раскладка пересоберётся сама; превью страниц
    получают новый токен; номера страниц в настройках обложки пересчитываются."""
    import os
    item = find_item(name)
    allp = item_all_pages(item)
    idx = sorted({int(n) for n in pages if 1 <= int(n) <= len(allp)})
    if not idx:
        raise ValueError("не выбрано ни одной страницы")
    ex = set(excluded_indexes(item))
    if not [i for i in range(1, len(allp) + 1) if i not in idx and i not in ex]:
        raise ValueError("нельзя удалить все страницы (в сборке должна остаться хотя бы одна)")
    extra_ps, targets = [], []
    for n in idx:
        p = allp[n - 1]
        if _is_extra_page(item, p):
            extra_ps.append(p)
            continue
        od = upscale.orig_dir(p.parent)
        if od.parent.resolve() != CFG["input"].resolve() or not (od / p.name).is_file():
            raise ValueError(f"стр. {n}: это не страница главы (обложка главы) — удалить нельзя")
        targets.append((od, p.name))
    chs = sorted({od.name for od, _ in targets})
    items = _del_items_of(name, chs)
    why = _del_blocker(items, chs)
    if why:
        raise ValueError("сейчас нельзя удалять страницы: " + why)
    before = _snap_pages(items)
    if extra_ps:
        _delete_extras(item, extra_ps)
    import datetime as _dt
    moved = 0
    by_dir: dict = {}
    for od, fname in targets:
        by_dir.setdefault(od, []).append(fname)
    for od, names in by_dir.items():
        recs = deleted_items(od)
        exn = excluded_names(od)
        ddir = od / DELETED_DIR
        ddir.mkdir(exist_ok=True)
        try:
            for fname in names:
                stored = fname
                if (ddir / stored).exists():
                    stored = f"{Path(fname).stem}~{int(time.time())}{Path(fname).suffix}"
                os.replace(od / fname, ddir / stored)
                rec = {"name": fname, "stored": stored, "at": _dt.datetime.now().isoformat(timespec="seconds"),
                       "was_excluded": fname in exn, "variants": [], "up": {}}
                for v in _variant_dirs(od.name):
                    s = v / od.name / fname
                    if s.is_file():
                        vd = v / od.name / DELETED_DIR
                        vd.mkdir(exist_ok=True)
                        os.replace(s, vd / stored)
                        rec["variants"].append(v.name)
                rec["up"] = upscale.pop_page_entries(od.name, fname)
                recs.append(rec)
                _deleted_save(od, recs)
                moved += 1
        finally:
            set_excluded(od, excluded_names(od) - set(names))
    _remap_cover_pages(before)
    item = find_item(name)
    return {"deleted": moved + len(extra_ps), "excluded": excluded_indexes(item), "pages": len(item_all_pages(item)),
            "trash": _trash_count(item)}


_SIZE_CACHE: dict = {}


def page_size(p: Path):
    """(w, h) страницы по заголовку файла (кеш по mtime/размеру) или None."""
    try:
        st = Path(p).stat()
        k = (str(p), st.st_mtime_ns, st.st_size)
        v = _SIZE_CACHE.get(k)
        if v is None:
            from PIL import Image
            with Image.open(p) as im:
                v = im.size
            if len(_SIZE_CACHE) > 6000:
                _SIZE_CACHE.clear()
            _SIZE_CACHE[k] = v
        return v
    except Exception:  # noqa: BLE001
        return None


def page_is_wide(p: Path) -> bool:
    s = page_size(p)
    return bool(s and s[0] > s[1])


def split_default_order(name: str) -> dict:
    """t335: порядок половин по умолчанию = направление, по которому раскладка соберёт главу (печать = превью):
    ручное (настройка «Порядок» главы) > сайт (.source.json) > по умолчанию раскладки; нечего определить - RTL."""
    try:
        r = cover_reading(name, "auto")
        d = r.get("direction")
        return {"order": d if d in ("ltr", "rtl") else "rtl", "source": r.get("source"), "label": r.get("label")}
    except Exception:  # noqa: BLE001
        return {"order": "rtl", "source": "fallback", "label": "RTL (по умолчанию)"}


def white_bands(im, thr: int = 245, min_frac: float = 0.015, keep_min: float = 0.35) -> tuple:
    """(сверху, снизу) в пикселях: полностью белые полосы по всей ширине (≥99,6% белых), которые можно убрать.
    Консервативно: полоса < 1,5% высоты не трогается, остаётся запас 0,4% высоты, содержимое должно остаться ≥35% высоты."""
    from PIL import Image
    w, h = im.size
    if w < 8 or h < 8:
        return 0, 0
    g = im
    if g.mode in ("RGBA", "LA") or (g.mode == "P" and "transparency" in g.info):
        rgba = g.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        g = bg
    g = g.convert("L").point(lambda v: 255 if v >= thr else 0)
    col = list(g.resize((1, h), Image.BOX).getdata())
    blank = [v >= 254 for v in col]
    top = 0
    while top < h and blank[top]:
        top += 1
    if top >= h:
        return 0, 0
    bot = 0
    while bot < h - top and blank[h - 1 - bot]:
        bot += 1
    pad = max(2, int(h * 0.004))
    top, bot = max(0, top - pad), max(0, bot - pad)
    if top < h * min_frac:
        top = 0
    if bot < h * min_frac:
        bot = 0
    if h - top - bot < h * keep_min:
        return 0, 0
    return top, bot


def _save_part(p_img, dest: Path, ext: str, dpi) -> None:
    from PIL import Image
    tmp = dest.with_name(dest.name + ".part")
    kw = {"dpi": dpi} if dpi else {}
    e = ext.lower()
    if e in (".jpg", ".jpeg"):
        if p_img.mode in ("RGBA", "LA") or (p_img.mode == "P" and "transparency" in p_img.info):
            bg = Image.new("RGB", p_img.size, (255, 255, 255))
            bg.paste(p_img.convert("RGB"), mask=p_img.convert("RGBA").split()[3])
            bg.save(tmp, format="JPEG", quality=95, subsampling=0, **kw)
        else:
            p_img.convert("RGB").save(tmp, format="JPEG", quality=95, subsampling=0, **kw)
    elif e == ".png":
        p_img.save(tmp, format="PNG", **kw)
    elif e == ".webp":
        p_img.save(tmp, format="WEBP", quality=95, **kw)
    else:
        p_img.save(tmp, format=Image.registered_extensions().get(e), **kw)
    tmp.replace(dest)


def split_pages(name: str, pages: list, order: str | None = None, trim: bool = True, force: bool = False, ignore_up: bool = False) -> dict:
    """Разрезать страницу-разворот по вертикали на 2 страницы (левая/правая половина).
    Порядок: order 'rtl' - первой идёт правая половина, 'ltr' - левая; не задан/'auto' - направление главы (split_default_order).
    Оригинал уходит в <глава>/_deleted/ (не стирается, загрузчик его видит), половины - <имя>-1.<ext>/<имя>-2.<ext> на месте оригинала.
    trim: у широкой страницы сначала убираются полностью белые полосы сверху/снизу (одинаково для обеих половин).
    Не широкую (w<=h) страницу режем только при force. Обложка: если разворот был лицом, лицо = 1-я половина, оборот = 2-я
    (если оборот не задан); исключённый «лицом» оригинал не теряет вторую половину из печати."""
    import datetime as _dt
    import os
    from PIL import Image

    item = find_item(name)
    allp = item_all_pages(item)
    idx = sorted({int(n) for n in pages if 1 <= int(n) <= len(allp)})
    if not idx:
        raise ValueError("не выбрано ни одной страницы для разделения")
    ordr = str(order or "").strip().lower()
    dflt = split_default_order(name)
    if ordr not in ("ltr", "rtl"):
        ordr = dflt["order"]

    extra_paths, targets = [], []
    for n in idx:
        p = allp[n - 1]
        if _is_extra_page(item, p):
            sz = page_size(p)
            if not sz or sz[0] < 2:
                raise ValueError(f"стр. {n}: не удалось прочитать картинку или она слишком узкая")
            if not force and sz[0] <= sz[1]:
                raise ValueError(f"стр. {n}: не разворот ({sz[0]}×{sz[1]}, не шире, чем выше) — разделить портретную страницу можно только с подтверждением (force)")
            extra_paths.append(p)
            continue
        od = upscale.orig_dir(p.parent)
        if od.parent.resolve() != CFG["input"].resolve() or not (od / p.name).is_file():
            raise ValueError(f"стр. {n}: это не страница главы (обложка главы) — разделить нельзя")
        sz = page_size(od / p.name)
        if not sz or sz[0] < 2:
            raise ValueError(f"стр. {n}: не удалось прочитать картинку или она слишком узкая")
        if not force and sz[0] <= sz[1]:
            raise ValueError(f"стр. {n}: не разворот ({sz[0]}×{sz[1]}, не шире, чем выше) — разделить портретную страницу можно только с подтверждением (force)")
        targets.append((od, p.name))

    chs = sorted({od.name for od, _ in targets})
    items = _del_items_of(name, chs)
    why = _del_blocker(items, chs, ignore_up)
    if why:
        raise ValueError("сейчас нельзя разделять страницы: " + why)

    before = _snap_pages(items)
    # какие страницы исключены «лицом обложки» (excluded_by_cover) - у них вторая половина не должна пропасть из печати
    cover_ex: dict = {}
    for it in items:
        try:
            st = _read_json(_ps_path(it).with_name(".cover_settings.json")) or {}
            e = st.get("excluded_by_cover")
            if isinstance(e, int) and 1 <= e <= len(before.get(it, [])):
                cover_ex.setdefault(before[it][e - 1], []).append(it)
        except Exception:  # noqa: BLE001
            pass
    created_total: list[str] = []
    if extra_paths:
        created_total.extend(_split_extras(item, extra_paths, ordr, trim, force))
    trimmed: list = []
    alias: dict = {}
    second: dict = {}
    pk2: dict = {}
    by_dir: dict = {}
    for od, fname in targets:
        by_dir.setdefault(od, []).append(fname)

    for od, names in by_dir.items():
        recs = deleted_items(od)
        exn = excluded_names(od)
        ddir = od / DELETED_DIR
        ddir.mkdir(exist_ok=True)
        exn_new = set(exn)
        for fname in names:
            orig_path = od / fname
            with Image.open(orig_path) as im:
                im.load()
                w, h = im.size
                orig_dpi = im.info.get("dpi")
                tb = (0, 0)
                if trim and w > h:
                    tb = white_bands(im)
                    if tb[0] or tb[1]:
                        im = im.crop((0, tb[0], w, h - tb[1]))
                mid = w // 2
                left_img = im.crop((0, 0, mid, im.size[1]))
                right_img = im.crop((mid, 0, w, im.size[1]))
            p1_img, p2_img = (left_img, right_img) if ordr == "ltr" else (right_img, left_img)

            stem, ext = Path(fname).stem, Path(fname).suffix
            k = 1
            while (od / f"{stem}-{k}{ext}").exists() or (od / f"{stem}-{k+1}{ext}").exists():
                k += 2
            p1_name, p2_name = f"{stem}-{k}{ext}", f"{stem}-{k+1}{ext}"
            done = []
            try:
                for p_img, p_name in ((p1_img, p1_name), (p2_img, p2_name)):
                    _save_part(p_img, od / p_name, ext, orig_dpi)
                    done.append(od / p_name)
            except Exception:
                for f in done:
                    f.unlink(missing_ok=True)
                for f in (od / (p1_name + ".part"), od / (p2_name + ".part")):
                    f.unlink(missing_ok=True)
                raise
            created_total.extend([p1_name, p2_name])
            trimmed.append([tb[0], tb[1]])

            stored = fname
            if (ddir / stored).exists():
                stored = f"{Path(fname).stem}~{int(time.time())}{Path(fname).suffix}"
            os.replace(orig_path, ddir / stored)
            rec = {"name": fname, "stored": stored, "at": _dt.datetime.now().isoformat(timespec="seconds"),
                   "was_excluded": fname in exn, "variants": [], "up": {}, "split_parts": [p1_name, p2_name],
                   "split_order": ordr, "split_trim": [tb[0], tb[1]]}
            for v in _variant_dirs(od.name):
                s = v / od.name / fname
                if s.is_file():
                    vd = v / od.name / DELETED_DIR
                    vd.mkdir(exist_ok=True)
                    os.replace(s, vd / stored)
                    rec["variants"].append(v.name)
            rec["up"] = upscale.pop_page_entries(od.name, fname)
            recs.append(rec)
            _deleted_save(od, recs)

            ok_, k1, k2 = f"{od}|{fname}", f"{od}|{p1_name}", f"{od}|{p2_name}"
            alias[ok_], second[ok_], pk2[ok_] = k1, k2, p2_name
            if fname in exn_new:
                exn_new.discard(fname)
                exn_new.update((p1_name, p2_name))
        set_excluded(od, exn_new)

    _remap_cover_pages(before, alias=alias, second=second)

    # исключённый «лицом» оригинал: вторая половина остаётся исключённой, только если она стала оборотом обложки
    for ok_, its in cover_ex.items():
        if ok_ not in second:
            continue
        used = False
        for it in its:
            try:
                new = [_page_key(p) for p in item_all_pages(find_item(it))]
                st = _read_json(_ps_path(it).with_name(".cover_settings.json")) or {}
                i2 = new.index(second[ok_]) + 1
                if any(st.get(kk) == f"page:{i2}" for kk in ("front", "back", "inner", "spine")):
                    used = True
            except Exception:  # noqa: BLE001
                pass
        if not used:
            od_s, _, _fn = ok_.partition("|")
            odp = Path(od_s)
            set_excluded(odp, excluded_names(odp) - {pk2[ok_]})

    item = find_item(name)
    return {"split": len(idx), "created": created_total, "order": ordr, "order_label": dflt.get("label"), "trimmed": trimmed,
            "excluded": excluded_indexes(item), "pages": len(item_all_pages(item)),
            "trash": _trash_count(item)}


def deleted_view(name: str) -> dict:
    item = find_item(name)
    out = []
    for ch in (item["chapters"] if isinstance(item, dict) else [item.name]):
        for x in deleted_items(CFG["input"] / ch):
            s = x.get("stored") or x["name"]
            out.append({"chapter": ch, "name": x["name"], "stored": s, "at": x.get("at"), "was_excluded": bool(x.get("was_excluded")),
                        "variants": x.get("variants") or [], "thumb": f"/dthumb/{quote(ch)}/{quote(s)}.jpg",
                        "split_parts": x.get("split_parts") or []})
    if isinstance(item, dict):
        ch = _extra_ch(item["id"])
        root = library.bundle_extra_dir(CFG["out"], item["id"])
        for x in deleted_items(root):
            s = x.get("stored") or x["name"]
            out.append({"chapter": ch, "name": x["name"], "stored": s, "at": x.get("at"), "was_excluded": bool(x.get("was_excluded")),
                        "variants": [], "thumb": f"/dthumb/{quote(ch)}/{quote(s)}.jpg",
                        "split_parts": x.get("split_parts") or []})
    return {"items": out}


SPLIT_PARTS_DIR = "_split_parts"


def restore_pages(name: str, items: list | None = None) -> dict:
    """Вернуть удалённые страницы из _deleted/ под прежними именами (оригинал и варианты апскейла). items=None - все.
    t335: у разделённой страницы половины НЕ стираются, а переносятся в _deleted/_split_parts/ (там же варианты апскейла)."""
    import os
    item = find_item(name)
    chs = list(item["chapters"]) if isinstance(item, dict) else [item.name]
    want = None if items is None else {(str(i.get("chapter") or ""), str(i.get("name") or "")) for i in items}
    why = _del_blocker(_del_items_of(name, chs), chs)
    if why:
        raise ValueError("сейчас нельзя возвращать страницы: " + why)
    before = _snap_pages(_del_items_of(name, chs))
    alias: dict = {}
    back = 0
    for ch in chs:
        od = CFG["input"] / ch
        recs = deleted_items(od)
        keep = []
        for r in recs:
            if want is not None and (ch, r["name"]) not in want:
                keep.append(r)
                continue
            stored = r.get("stored") or r["name"]
            if (od / r["name"]).exists():
                raise ValueError(f"«{r['name']}»: в главе уже есть файл с таким именем")
            parts = list(r.get("split_parts") or [])
            if parts:
                sp = od / DELETED_DIR / SPLIT_PARTS_DIR
                sp.mkdir(parents=True, exist_ok=True)
                tag = f"~{int(time.time())}"

                def _dst(d: Path, nm: str) -> Path:
                    t = d / nm
                    return t if not t.exists() else d / (Path(nm).stem + tag + Path(nm).suffix)
                for part in parts:
                    pf = od / part
                    if pf.is_file():
                        os.replace(pf, _dst(sp, part))
                    for vn in _variant_dirs(ch):
                        vf = vn / ch / part
                        if vf.is_file():
                            vsp = vn / ch / DELETED_DIR / SPLIT_PARTS_DIR
                            vsp.mkdir(parents=True, exist_ok=True)
                            os.replace(vf, _dst(vsp, part))
                    upscale.pop_page_entries(ch, part)
                set_excluded(od, excluded_names(od) - set(parts))
                alias[f"{od}|{parts[0]}"] = f"{od}|{r['name']}"
            os.replace(od / DELETED_DIR / stored, od / r["name"])
            for vn in r.get("variants") or []:
                s = (upscale.root() / vn / ch / DELETED_DIR / stored) if upscale.root() else None
                if s is not None and s.is_file() and not (upscale.root() / vn / ch / r["name"]).exists():
                    os.replace(s, upscale.root() / vn / ch / r["name"])
            upscale.put_page_entries(ch, r["name"], r.get("up") or {})
            if r.get("was_excluded"):
                set_excluded(od, excluded_names(od) | {r["name"]})
            back += 1
        _deleted_save(od, keep)
    if isinstance(item, dict):
        back += _restore_extras(item, want)
    _remap_cover_pages(before, alias=alias)
    item = find_item(name)
    return {"restored": back, "excluded": excluded_indexes(item), "pages": len(item_all_pages(item)),
            "trash": _trash_count(item)}


# ---------- t353: массовое деление разворотов («Кандидаты на деление») ----------
NOSPLIT_FILE = ".nosplit.json"
_GUT_CACHE: dict = {}


def nosplit_names(od: Path) -> set:
    """Страницы, помеченные «не делить» (хранится у оригинала главы; файлы не трогаются)."""
    try:
        v = json.loads((upscale.orig_dir(Path(od)) / NOSPLIT_FILE).read_text(encoding="utf-8"))
        return {str(x) for x in (v.get("files") or [])}
    except Exception:  # noqa: BLE001
        return set()


def _nosplit_save(od: Path, names) -> None:
    p = upscale.orig_dir(Path(od)) / NOSPLIT_FILE
    names = sorted(set(names))
    if not names and not p.exists():
        return
    tmp = p.with_name(p.name + ".part")
    tmp.write_text(json.dumps({"files": names, "updated": time.strftime("%Y-%m-%d %H:%M:%S")}, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def split_mark(chapter: str, names: list, nosplit: bool = True) -> dict:
    """Пометить страницы главы «не делить» (nosplit=True) или снять пометку. Автоделение такие страницы пропускает."""
    od = CFG["input"] / find_chapter(chapter).name
    have = {p.name for p in list_pages(od, include_excluded=True)}
    want = {str(n) for n in names if str(n) in have}
    cur = nosplit_names(od)
    _nosplit_save(od, (cur | want) if nosplit else (cur - want))
    return {"chapter": chapter, "nosplit": sorted(nosplit_names(od))}


def split_gutter(p: Path) -> dict:
    """Подсказка, где проходит линия деления: резка всегда по центру (w//2); смотрим, чистый ли там белый стык
    или рисунок пересекает линию, и есть ли рядом (в пределах 40-60% ширины) более чистая вертикальная полоса."""
    try:
        st = Path(p).stat()
        key = (str(p), st.st_mtime_ns, st.st_size)
        hit = _GUT_CACHE.get(key)
        if hit is not None:
            return hit
        from PIL import Image
        with Image.open(p) as im:
            im.load()
            g = im.convert("L")
        g.thumbnail((800, 800))
        W = g.size[0]
        dark = list(g.point(lambda v: 255 if v < 200 else 0).resize((W, 1), Image.BOX).getdata())
        dark = [v / 255.0 for v in dark]
        bw = max(2, int(W * 0.02))

        def band(x0):
            seg = dark[x0:x0 + bw]
            return sum(seg) / max(1, len(seg))
        c0 = W // 2 - bw // 2
        cen = band(c0)
        best_x, best = c0, cen
        for x in range(int(W * 0.40), int(W * 0.60) - bw):
            b = band(x)
            if b < best - 1e-9:
                best_x, best = x, b
        off = ((best_x + bw / 2) - W / 2) / W * 100.0
        res = {"center_dark": round(cen, 3), "best_dark": round(best, 3), "offset_pct": round(off, 1)}
    except Exception:  # noqa: BLE001
        res = {"center_dark": None, "best_dark": None, "offset_pct": 0.0}
    if len(_GUT_CACHE) > 3000:
        _GUT_CACHE.clear()
    _GUT_CACHE[key if "key" in locals() else (str(p), 0, 0)] = res
    return res


def split_hint(g: dict, order: str) -> dict:
    cd, bd, off = g.get("center_dark"), g.get("best_dark"), g.get("offset_pct") or 0.0
    first = "правая" if order == "rtl" else "левая"
    if cd is None:
        kind, txt = "unknown", "линия деления — по центру страницы"
    elif cd <= 0.01:
        kind, txt = "clean", "линия деления по центру — на чистом белом стыке"
    elif bd is not None and bd <= 0.01 and abs(off) >= 1.5:
        kind = "shifted"
        txt = f"белый стык смещён {'вправо' if off > 0 else 'влево'} на ~{abs(off):.0f}%, а линия пройдёт по центру и заденет рисунок"
    else:
        kind, txt = "cross", "линия деления по центру пересекает рисунок (общая картинка на две страницы)"
    return {"kind": kind, "text": txt + f"; первой пойдёт {first} половина"}


def split_scope_chapters(name: str, scope: str = "item"):
    """-> (главы, lib). scope: item (глава / главы склейки) | volume (тот же том тайтла) | title (весь тайтл)."""
    from .layout import natural_key
    item = find_item(name)
    lib = library.load(CFG["out"])
    if isinstance(item, dict):
        chs, pid = list(item["chapters"]), item.get("project")
    else:
        chs, pid = [item.name], (lib["chapters"].get(item.name) or {}).get("project")
    fpid = _final_proj(lib, pid) if pid else None
    if scope in ("volume", "title"):
        if not fpid:
            raise ValueError("у этой главы нет тайтла")
        shown = library.visible_names(lib)
        allc = sorted((n for n, c in lib["chapters"].items()
                       if n in shown and not c.get("missing") and _final_proj(lib, c["project"]) == fpid), key=natural_key)
        if scope == "title":
            chs = allc
        else:
            vols = {str((lib["chapters"].get(n) or {}).get("volume") or "") for n in chs} - {""}
            if not vols:
                raise ValueError("у этой главы нет тома")
            chs = [n for n in allc if str((lib["chapters"].get(n) or {}).get("volume") or "") in vols]
    return [n for n in chs if (CFG["input"] / n).is_dir()], lib


def split_candidates(name: str, scope: str = "item") -> dict:
    """Список широких страниц (w>h) выбранной главы/склейки/тома/тайтла: миниатюры, подсказка по линии деления и по порядку половин.
    Портретные страницы в список не попадают. Ничего не меняет."""
    chs, lib = split_scope_chapters(name, scope)
    items, chap_info = [], []
    nos_total = 0
    for ch in chs:
        od = CFG["input"] / ch
        try:
            pages = list_pages(od, include_excluded=True)
        except OSError:
            continue
        ex, ns = excluded_names(od), nosplit_names(od)
        so = split_default_order(ch)
        order = so.get("order") if so.get("order") in ("ltr", "rtl") else "rtl"
        lab = library.chapter_label(lib, ch)
        k = 0
        for i, p in enumerate(pages, 1):
            sz = page_size(p)
            if not sz or sz[0] <= sz[1]:
                continue
            k += 1
            h = split_hint(split_gutter(p), order)
            try:
                v = "?v=" + str(Path(p).stat().st_mtime_ns // 1000000000)
            except OSError:
                v = ""
            nos = p.name in ns
            nos_total += 1 if nos else 0
            items.append({"chapter": ch, "label": lab, "name": p.name, "page": i, "w": sz[0], "h": sz[1],
                          "excluded": p.name in ex, "nosplit": nos, "order": order,
                          "first": "right" if order == "rtl" else "left",
                          "thumb": f"/pthumb/{quote(ch)}/{i}.jpg{v}", "gutter": h["kind"], "hint": h["text"]})
        chap_info.append({"chapter": ch, "label": lab, "pages": len(pages), "wide": k, "order": order, "order_label": so.get("label")})
    return {"scope": scope, "name": name, "chapters": chap_info, "items": items,
            "wide": len(items), "nosplit": nos_total, "pages": sum(c["pages"] for c in chap_info),
            "autosplit": bool(upscale.cfg().get("autosplit"))}


def split_bulk(picks: list, order: str | None = None, trim: bool = True, ignore_up: bool = False) -> dict:
    """Массовое деление выбранных широких страниц: picks=[{chapter, names:[...]}]. Каждая глава режется одним вызовом split_pages
    (порядок половин по направлению главы, если order не задан; белые поля - как при ручном делении), половины встают на место
    оригинала, оригинал уходит в _deleted/ (откат - restore_pages: ответ содержит готовый список «restore»).
    Портретные страницы не режутся (без force): такие имена пропускаются. Ошибка в одной главе не отменяет остальные."""
    res_ch, restore, errors = [], [], []
    total = 0
    for pk in picks or []:
        ch = str(pk.get("chapter") or "")
        want = [str(n) for n in (pk.get("names") or [])]
        if not ch or not want:
            continue
        try:
            od = CFG["input"] / find_chapter(ch).name
            pages = list_pages(od, include_excluded=True)
        except (KeyError, OSError) as e:
            errors.append({"chapter": ch, "error": str(e)})
            continue
        idx, names, skipped = [], [], []
        for i, p in enumerate(pages, 1):
            if p.name in want:
                if page_is_wide(p):
                    idx.append(i)
                    names.append(p.name)
                else:
                    skipped.append(p.name)
        miss = [n for n in want if n not in {p.name for p in pages}]
        if not idx:
            res_ch.append({"chapter": ch, "split": 0, "skipped_portrait": skipped, "missing": miss})
            continue
        try:
            r = split_pages(ch, idx, order, trim, False, ignore_up)
        except ValueError as e:
            errors.append({"chapter": ch, "error": str(e)})
            continue
        total += r["split"]
        restore.extend({"chapter": ch, "name": n} for n in names)
        res_ch.append({"chapter": ch, "split": r["split"], "created": r["created"], "order": r["order"], "trimmed": r["trimmed"],
                       "pages": r["pages"], "skipped_portrait": skipped, "missing": miss})
    return {"split": total, "chapters": res_ch, "restore": restore, "errors": errors}


def auto_split_chapter(ch: str, log=None, order: str | None = None) -> dict:
    """t353: автоделение широких страниц главы (настройка upscale.autosplit, по умолчанию выключена): делятся только широкие (w>h),
    не исключённые и не помеченные «не делить»; портретные не трогаются. Вызывается после обработки страниц (внутри задачи апскейла)."""
    log = log or (lambda *a: None)
    od = CFG["input"] / ch
    ex, ns = excluded_names(od), nosplit_names(od)
    names = [p.name for p in list_pages(od, include_excluded=True) if page_is_wide(p) and p.name not in ex and p.name not in ns]
    if not names:
        return {"split": 0}
    r = split_bulk([{"chapter": ch, "names": names}], order, True, ignore_up=True)
    for e in r["errors"]:
        log(f"автоделение: {e['error']}")
    if r["split"]:
        log(f"автоделение: разделено широких страниц — {r['split']}")
    return r


def _span_key(num: str):
    try:
        return (0, float(str(num).replace(",", ".")))
    except ValueError:
        return (1, str(num))


def bundle_span(lib: dict | None, rec: dict) -> dict:
    """Название тайтла, номер тома и диапазон глав «1-9» — без имён папок."""
    lib = lib or {}
    chs = [lib.get("chapters", {}).get(n) or {} for n in rec.get("chapters") or []]
    nums = [str(c["number"]) for c in chs if c.get("number") not in (None, "")]
    nums.sort(key=_span_key)
    if not nums:
        rng = ""
    elif len(set(nums)) == 1:
        rng = nums[0]
    else:
        rng = f"{nums[0]}-{nums[-1]}"
    proj = lib.get("projects", {}).get(rec.get("project")) or {}
    vol_ids = {c.get("volume") for c in chs if c.get("volume")}
    vol = ""
    if len(vol_ids) == 1:
        vid = next(iter(vol_ids))
        v = next((x for x in (proj.get("volumes") or []) if x.get("id") == vid), None)
        if v:
            vol = str(v.get("number") or "").strip() or str(v.get("title") or "").strip()
    if not vol and rec.get("volume_bundle"):
        vol = str(rec["volume_bundle"])
    return {"project_title": proj.get("title") or "", "volume": vol, "chapter_range": rng}


def bundle_empty_chapters(rec: dict, lib: dict | None) -> list:
    """t348: главы склейки, в которых нет страниц для сборки (все удалены/исключены, папки нет, не докачана) -
    при сборке такая глава пропускается с предупреждением; здесь - чтобы показать причину в панели заранее."""
    from .layout import empty_chapter_reason
    out = []
    for n in rec.get("chapters") or []:
        try:
            d = CFG["input"] / n
            if d.is_dir() and list_pages(d):
                continue
            out.append({"chapter": n, "label": library.chapter_label(lib or {}, n), "reason": empty_chapter_reason(d)})
        except Exception:  # noqa: BLE001
            continue
    return out


def _missing_pages(folder: Path) -> list[int]:
    """Номера страниц из .missing_pages.json (глава скачана не целиком)."""
    data = _read_json(Path(folder) / ".missing_pages.json") if folder else None
    if not isinstance(data, dict):
        return []
    out = []
    for n in data.get("missing") or []:
        try:
            out.append(int(n))
        except (TypeError, ValueError):
            continue
    return out


def _mark_incomplete(info: dict, folders: list[tuple[str, Path]]) -> None:
    """Панель: глава неполная, со списком пропущенных номеров."""
    notes = []
    flat: list[int] = []
    per = []
    many = len(folders) > 1
    for label, folder in folders:
        if not isinstance(folder, Path) or not folder.is_dir():
            continue
        miss = _missing_pages(folder)
        if not miss:
            continue
        per.append({"chapter": label, "missing": miss})
        flat.extend(miss)
        nums = ", ".join(str(n) for n in miss)
        if many:
            notes.append(f"глава скачана не полностью ({label}): пропущены страницы {nums}")
        else:
            notes.append(f"глава скачана не полностью: пропущены страницы {nums}")
    if not notes:
        return
    info["incomplete"] = True
    info["missing_pages"] = flat
    info["missing_by_chapter"] = per
    warns = list(info.get("warnings") or [])
    for note in reversed(notes):
        if note not in warns:
            warns.insert(0, note)
    info["warnings"] = warns


def chapter_info(d, full: bool = False, lib: dict | None = None, rel: str | None = None) -> dict:
    """Глава (Path папки) или склейка (dict из library.bundles) -> сводка для UI."""
    is_bundle = isinstance(d, dict)
    lib = lib if lib is not None else (library.load(CFG["out"]) if is_bundle else None)
    if is_bundle:
        rec, name = d, d["id"]
        first = CFG["input"] / rec["chapters"][0]
        npages = len(bundle_pages(rec, True))
        proj = (lib or {}).get("projects", {}).get(rec["project"], {})
        src = {"site": "склейка", "url": None, "title": rec.get("title") or name}
        thumb_dir = first
        thumb_pages = list_pages(first, include_excluded=True) if first.is_dir() else []
    else:
        name = d.name
        thumb_pages = list_pages(d, include_excluded=True)
        npages = len(thumb_pages)
        src = _read_json(d / ".source.json")
        thumb_dir = d
    out = CFG["out"] / (rel or name)
    man = _read_json(out / "manifest.json")
    prints = _read_json(out / "prints.json") or []
    if is_bundle:
        site = "склейка"
    else:
        site = (src or {}).get("site") or ("mangabuff" if name.startswith("vetrolom") else "папка")
    info = {"name": name, "kind": "bundle" if is_bundle else "chapter", "pages": npages, "built": bool(man),
            "status": "printed" if prints else "built" if man else "downloaded",
            "source": {"site": site, "url": (src or {}).get("url"), "title": (src or {}).get("title") or ""},
            "thumb": _thumb_url(thumb_dir.name, thumb_pages), "prints": prints}
    if is_bundle:
        span = bundle_span(lib, rec)
        info["bundle"] = {"chapters": rec["chapters"], "project": rec["project"], "project_title": span["project_title"] or proj.get("title"),
                          "title": rec.get("title"), "volume": span["volume"], "chapter_range": span["chapter_range"],
                          "warnings": rec.get("warnings", []),
                          "num": rec.get("num"), "code": rec.get("code"), "extra_pages": rec.get("extra_pages") or [],
                          "chapter_covers": bool(rec.get("chapter_covers")), "empty": bundle_empty_chapters(rec, lib)}
    if full:
        try:
            info["excluded"] = excluded_indexes(d)
        except Exception:  # noqa: BLE001
            info["excluded"] = []
        info["blanks_est"] = blank_estimate(max(0, info["pages"] - len(info["excluded"])))
        n = min(info["pages"], 4)
        try:  # t321: ?v=<отпечаток списка страниц> - браузер не берёт из кеша чужую картинку после удаления/возврата
            import hashlib as _hl
            _v = "?v=" + _hl.md5("|".join(f"{upscale.orig_dir(p.parent).name}/{p.name}" for p in item_all_pages(d)).encode("utf-8")).hexdigest()[:8]
        except Exception:  # noqa: BLE001
            _v = ""
        info["page_thumbs"] = [f"/pthumb/{quote(name)}/{i}.jpg{_v}" for i in range(1, n + 1)]
        info["page_views"] = [f"/ppage/{quote(name)}/{i}.jpg{_v}" for i in range(1, info["pages"] + 1)]
        try:
            info["page_files"] = [f"{p.parent.name}/{p.name}" for p in item_all_pages(d)]
        except Exception:  # noqa: BLE001
            info["page_files"] = []
        try:  # t335: какие страницы широкие (разворот, w>h) - подсветка и подтверждение для портретных; порядок половин по умолчанию
            info["page_wide"] = [page_is_wide(p) for p in item_all_pages(d)]
            info["split_order"] = split_default_order(name)
        except Exception:  # noqa: BLE001
            info["page_wide"] = []
        try:
            info["page_kinds"] = [_page_kind(d, p) for p in item_all_pages(d)]
        except Exception:  # noqa: BLE001
            info["page_kinds"] = []
        try:
            info["deleted"] = _trash_count(d if is_bundle else d)
        except Exception:  # noqa: BLE001
            info["deleted"] = 0
    if man:
        base = "/files/" + quote(rel or name) + "/"
        info.update({
            "sheets": man["sheets"], "leaves": paper_leaves(man), "built_at": man["built_at"],
            "imposition": (man.get("options") or {}).get("imposition") or man.get("imposition") or "normal", "problems": man["problems"],
            "warnings": man.get("warnings", []),
            "options": {k: man["options"].get(k) for k in ("rtl", "reading", "reading_info", "marks", "margin_mm", "gap_mm", "spreads_alone", "page_numbers", "side_marks",
                                                           "cover", "cover_page", "cover_style", "cover_crop", "size", "book_format", "descreen")},
            "sheet_px": man.get("sheet_px"), "size": man.get("size"),
            "pdf": base + quote(man["pdf"]),
            "contact": base + quote(man["contact"]) if man.get("contact") else None,
        })
        info["blanks"] = blank_info(man)
        info["replace_slots"] = man.get("replace_slots") or []
        cv = man.get("cover")
        if cv:
            info["cover"] = {"style": cv.get("style"), "png": base + quote(cv["path"]),
                             "preview": base + "previews/cover.jpg", "art_page": cv.get("art_page"),
                             "reason": cv.get("reason"), "meta": cv.get("meta")}
        if full:
            info["sheet_list"] = [{"index": s["index"], "pages": s["left_to_right"],
                                   "png": base + quote(s["png"]), "preview": base + quote(s["preview"]),
                                   "dpi": s.get("page_dpi"), "spreads": s.get("spreads", []),
                                   "problems": s.get("problems", [])} for s in man["sheet_list"]]
    dm = _read_json(out / "draft" / "manifest.json")
    if dm:
        db = "/files/" + quote(rel or name) + "/draft/"
        im = dm.get("imposition") or {}
        info["draft"] = {"sheets": dm["sheets"], "built_at": dm["built_at"], "problems": dm.get("problems", []),
                         "warnings": dm.get("warnings", []), "pdf": db + quote(dm["pdf"]),
                         "contact": db + quote(dm["contact"]) if dm.get("contact") else None,
                         "imposition": im, "prints": _read_json(out / "draft" / "prints.json") or []}
        if full:
            info["draft"]["sheet_list"] = [{"index": s["index"], "pages": s["left_to_right"], "label": s.get("label"),
                                            "face": s.get("face"), "png": db + quote(s["png"]),
                                            "preview": db + quote(s["preview"]), "dpi": [], "spreads": [],
                                            "problems": []} for s in dm["sheet_list"]]
    _mark_incomplete(info, [(name, d)] if not is_bundle else [(p.name, p) for p in bundle_dirs(rec)])
    try:  # направление чтения: сайт против сборки (для пометки в карточке и списке)
        from . import reading as rdg
        summ = rdg.site_summary(bundle_dirs(rec) if is_bundle else [d])
        info["reading"] = {"site": summ}
        if man:
            info["reading_flag"] = rdg.check(man, summ)
        if dm:
            info["draft"]["reading_flag"] = rdg.check(dm, summ)
    except Exception:  # noqa: BLE001
        pass
    return info


# Настройки раскладки/печати в панели: ключи config.json "layout" (и "layout"."cover"), умолчания = прежние жёсткие числа.
LAYOUT_SETTINGS = [
    # (ключ, группа, подпись, тип, умолчание)
    ("keep_spread_pairs", "Раскладка", "Держать половинки разворота рядом", "bool", True),
    ("margin_mm", "Поля и промежутки", "Поля листа, «стандарт», мм", "num", 8.0),
    ("gap_mm", "Поля и промежутки", "Промежуток между страницами, «стандарт», мм", "num", 5.0),
    ("max_a4_margin_mm", "Поля и промежутки", "Поля листа, «максимум A4», мм (не меньше непечатаемой зоны)", "num", 3.0),
    ("max_a4_gap_mm", "Поля и промежутки", "Промежуток посередине, «максимум A4» без склейки, мм", "num", 3.0),
    ("glue_mm", "Поля и промежутки", "Склейка у центра, «максимум A4», мм на сторону (0 = выкл.)", "num", 5.0),
    ("saddle_glue_mm", "Поля и промежутки", "Сшивание: отступ от сгиба до страницы, мм на сторону (промежуток = 2×)", "num", 2.0),
    ("cut_gap_mm", "Поля и промежутки", "Под разрез: промежуток посередине, мм", "num", 4.0),
    ("draft_gutter_mm", "Поля и промежутки", "Черновик-тетрадь: отступ страницы от сгиба, мм", "num", 6.0),
    ("safety_mm", "Поля и промежутки", "Запас к непечатаемой зоне, мм", "num", 0.3),
    ("frame_white_mm", "Поля и промежутки", "Белая рамка с обеих сторон, мм (ставить по центру)", "num", 3.0),
    ("threads", "Производительность", "Потоков на сборку листов одного тайтла (1 = последовательно; не вызывает пересборку)", "int", 1),
    ("stitch_marks_mm", "Прошивка", "Шаги точек прошивки от края страницы, мм (каждый отдельно, накопительно)", "list", [20, 30, 30]),
    ("signature_sheets", "Прошивка", "Листов в тетради", "int", 4),
    ("paper_mm", "Прошивка", "Толщина листа для creep, мм (кнопка «авто» в лесенке)", "num", 0.1),
    ("creep_ladder_mm", "Прошивка", "Лесенка сдвига, мм (1 = внешний лист … N = внутренний)", "mmlist", [0.0, 0.0, 0.0, 0.0]),
    ("fold_lines", "Метки и подписи", "Линии сгиба (пунктир по центру, только сшивание)", "bool", True),
    ("fold_first_sheet_only", "Метки и подписи", "Разметка сгиба только на первом листе тетради", "bool", True),
    ("fold_line_back", "Метки и подписи", "Линия сгиба на обороте", "bool", True),
    ("stitch_holes_back", "Метки и подписи", "Точки прокола на обороте", "bool", True),
    ("edge_trim_marks", "Метки и подписи", "Краевые метки реза (верх, низ, бока)", "bool", True),
    ("trim_outer_only", "Метки и подписи", "Сшивание: линии среза только на лице внешнего листа", "bool", False),
    ("mark_len_mm", "Метки и подписи", "Длина угловой метки, мм", "num", 2.2),
    ("mark_offset_mm", "Метки и подписи", "Отступ метки от страницы, мм", "num", 0.8),
    ("caption_mm", "Метки и подписи", "Высота шрифта подписи, мм", "num", 1.9),
    ("page_numbers_pt", "Метки и подписи", "Кегль номеров страниц, pt", "num", 6.5),
    ("sheet_number", "Метки и подписи", "«Лист N из M» на поле", "bool", True),
    ("feed_arrow", "Метки и подписи", "Стрелка подачи", "bool", True),
    ("book_formats", "Бумага", "Книжные форматы, мм (имя: ширина×высота)", "formats", {"145x205": [145.0, 205.0], "a5": [148.0, 210.0]}),
    ("cover.gsm", "Обложка", "Плотность бумаги блока, г/м²", "int", 80),
    ("cover.thickness_mm", "Обложка", "Толщина листа по плотности, мм", "formats1", {"80": 0.1, "90": 0.11, "100": 0.12, "120": 0.15, "160": 0.2}),
    ("cover.margin_mm", "Обложка", "Поля листа обложки, мм", "num", 5.0),
    ("cover.glue_mm", "Обложка", "Клей (внутренние метки), мм", "num", 5.0),
    ("cover.side_extra_mm", "Обложка", "Поправка ширины сторон, мм", "num", 1.0),
    ("cover.side_extra_h_mm", "Обложка", "Поправка высоты сторон, мм", "num", 0.0),
    ("cover.panel_w_mm", "Обложка", "Ширина стороны (лицо/оборот), мм", "num", 140.0),
    ("cover.panel_front_w_mm", "Обложка", "Ширина лица, мм", "num", 140.0),
    ("cover.panel_back_w_mm", "Обложка", "Ширина оборота, мм", "num", 140.0),
    ("cover.panel_h_mm", "Обложка", "Высота стороны для текста корешка, мм (0 — как сейчас)", "num", 0.0),
    ("cover.case_face_folds", "Обложка", "Пунктир сгибов на лицевой стороне (два листа)", "bool", False),
    ("cover.spine_text_min_mm", "Обложка", "Мин. ширина корешка для текста, мм", "num", 2.0),
    ("cover.spine_font_min_mm", "Обложка", "Мин. кегль текста корешка, мм", "num", 1.1),
    ("cover.spine_inset_min_mm", "Обложка", "Мин. отступ рисунка корешка, мм", "num", 6.0),
    ("cover.fold_marks", "Обложка", "Метки сгиба", "bool", True),
]


def layout_settings_get() -> dict:
    ly = (_read_json(_calib_cfg_path()) or {}).get("layout") or {}
    out = []
    for k, g, lab, typ, dv in LAYOUT_SETTINGS:
        cur = (ly.get("cover") or {}).get(k[6:]) if k.startswith("cover.") else ly.get(k)
        out.append({"key": k, "group": g, "label": lab, "type": typ, "default": dv,
                    "value": dv if cur is None else cur, "custom": cur is not None})
    return {"ok": True, "settings": out, "note": "после сохранения сборки пересоберутся при открытии (отпечаток параметров)"}


def layout_settings_set(values: dict, reset) -> dict:
    import shutil
    import datetime as _dt
    p = _calib_cfg_path()
    raw = p.read_text(encoding="utf-8-sig") if p.is_file() else "{}"
    try:
        cfg = json.loads(raw)
    except ValueError:
        raise ValueError("config.json повреждён — не перезаписываю")
    ly = dict(cfg.get("layout") or {})
    cv = dict(ly.get("cover") or {})
    spec = {k: (typ, dv) for k, g, lab, typ, dv in LAYOUT_SETTINGS}
    keys = list(spec) if reset is True else list(reset or [])
    for k in keys:
        if k in spec:
            (cv if k.startswith("cover.") else ly).pop(k[6:] if k.startswith("cover.") else k, None)
    for k, v in (values or {}).items():
        if k not in spec:
            raise ValueError("неизвестная настройка: " + k)
        typ = spec[k][0]
        if typ == "num":
            v = float(v)
            if k == "cover.panel_h_mm":
                if not 0 <= v <= 300:
                    raise ValueError("высота стороны: 0..300 мм (0 — как сейчас)")
            else:
                _hi = 200 if k in ("cover.panel_w_mm", "cover.panel_front_w_mm", "cover.panel_back_w_mm") else 100
                if not -50 <= v <= _hi:
                    raise ValueError(f"{k}: вне диапазона")
        elif typ == "int":
            v = int(v)
        elif typ == "bool":
            v = bool(v)
        elif typ == "list":
            v = [float(x) for x in (v if isinstance(v, list) else str(v).replace(";", ",").split(",")) if str(x).strip()]
            if not v or any(x <= 0 for x in v):
                raise ValueError("шаги прошивки: положительные числа через запятую")
        elif typ == "mmlist":
            seq = v if isinstance(v, list) else str(v).replace(";", ",").split(",")
            v = []
            for x in seq:
                if str(x).strip() == "":
                    continue
                f = float(x)
                if not 0 <= f <= 10:
                    raise ValueError("лесенка сдвига: 0..10 мм на позицию")
                v.append(round(f, 2))
            if not v:
                v = [0.0]
        elif typ in ("formats", "formats1"):
            if not isinstance(v, dict):
                raise ValueError(k + ": ожидается словарь")
        if k.startswith("cover."):
            cv[k[6:]] = v
        else:
            ly[k] = v
    if cv:
        ly["cover"] = cv
    else:
        ly.pop("cover", None)
    cfg["layout"] = ly
    if p.is_file():
        shutil.copy2(p, p.with_name(p.name + ".bak-ls-" + _dt.datetime.now().strftime("%Y%m%d-%H%M%S")))
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)
    return layout_settings_get()


def _blank_page_name(p) -> bool:
    if p is None:
        return True
    name = Path(str(p)).name
    return name == "_blank.png" or name.startswith("_slot-")


def blank_info(man: dict) -> dict:
    """Пустые страницы на листах сборки: добивка, слот под замену и незаполненные места (листы по 2 страницы)."""
    where = []
    for s in (man or {}).get("sheet_list", []):
        ps = s.get("left_to_right") or s.get("pages") or []
        for k, p in enumerate(ps):
            if _blank_page_name(p):
                where.append({"sheet": s["index"], "pos": k + 1})
        if len(ps) < 2 and not s.get("spreads"):
            where += [{"sheet": s["index"], "pos": k + 1} for k in range(len(ps), 2)]
    rects = [(r[2] - r[0], r[3] - r[1]) for s in (man or {}).get("sheet_list", []) for r in (s.get("page_rects_px") or [])]
    px = max(set(rects), key=rects.count) if rects else None
    return {"count": len(where), "where": where, "sheets": sorted({w["sheet"] for w in where}),
            "page_px": list(px) if px else None, "dpi": (man or {}).get("dpi")}


def _manifest_replace_slots(name: str) -> list:
    man = _read_json(CFG["out"] / name / "manifest.json") or {}
    slots = man.get("replace_slots") or []
    return [s for s in slots if isinstance(s, dict) and s.get("id")]


def save_replace_slot(name: str, slot_id: str, data: bytes, filename: str | None) -> dict:
    """Картинка в слот выравнивания. Следующая сборка поставит её вместо серой «под замену»."""
    import io
    from PIL import Image
    if not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._-]{0,79}", slot_id or ""):
        raise ValueError("слот: lead-1, lead-2 или gap-…")
    if not data or len(data) > 40_000_000:
        raise ValueError("пустой файл или больше 40 МБ")
    with Image.open(io.BytesIO(data)) as im:
        im.verify()
    d = replace_slot_dir(name)
    d.mkdir(parents=True, exist_ok=True)
    ext = Path(filename or "slot.png").suffix.lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp"):
        ext = ".png"
    for old in d.glob(slot_id + ".*"):
        old.unlink()
    (d / f"{slot_id}{ext}").write_bytes(data)
    return {"ok": True, "slot": slot_id, "file": f"{slot_id}{ext}"}


def blank_estimate(n_pages: int, cover: bool = True) -> dict:
    """Оценка до сборки: сколько пустых страниц добавит раскладка (тетради/резка кратны 4, обычная - 2)."""
    t = n_pages + (1 if cover else 0)
    return {"pages": t, "saddle": (-t) % 4, "cut": (-t) % 4, "normal": t % 2}


def bot_item(name: str) -> dict:
    lib = library.load(CFG["out"])
    d = find_item(name)
    if isinstance(d, dict):
        rec, kind, chs = d, "bundle", list(d["chapters"])
        pid = d.get("project")
    else:
        rec, kind, chs = {}, "chapter", [name]
        pid = (lib["chapters"].get(name) or {}).get("project")
    p = lib["projects"].get(pid) or {}
    ch = lambda n: lib["chapters"].get(n) or {}
    vols = sorted({str(ch(n).get("volume") or "") for n in chs} - {""})
    return {"name": name, "kind": kind, "title": item_title(lib, name), "code": rec.get("code"), "project": pid,
            "project_title": p.get("title"), "volumes": vols,
            "chapters": [{"name": n, "number": ch(n).get("number"), "title": ch(n).get("title")} for n in chs],
            "pages": len(item_all_pages(d)), "extra_pages": rec.get("extra_pages") or []}


def _prompt_ru_en(series: str, label: str, title: str, w: int, h: int, kind: str, k: int = 0) -> dict:
    asp = f"{w}:{h}"
    if kind == "cover":
        what_en = f"chapter title page for the manga «{series}», {label}" + (f" — {title}" if title else "")
        what_ru = f"титульная страница главы манги «{series}», {label}" + (f" — {title}" if title else "")
    else:
        what_en = f"decorative filler page #{k} for the manga «{series}» (atmospheric scene, no story text)"
        what_ru = f"декоративная страница-заполнитель №{k} к манге «{series}» (атмосферный кадр, без текста по сюжету)"
    en = (f"Black-and-white manga ink illustration, screentones, clean linework, {what_en}. "
          f"NO faces: show characters only from behind, as silhouettes, cropped below the eyes, hands, objects, "
          f"scenery or a symbolic still life. Portrait format {w}x{h} px (aspect {asp}), keep 5% margins free of key details, "
          f"no text, no logos, no watermark.")
    ru = (f"Чёрно-белая иллюстрация в стиле манги, тушь, растровые тона, чёткий контур: {what_ru}. "
          f"БЕЗ лиц: персонажи только со спины, силуэтом, обрезаны ниже глаз, руки, предметы, пейзаж или символический натюрморт. "
          f"Вертикальный формат {w}×{h} px (пропорция {asp}), поля 5% без важных деталей, без текста, логотипов и подписей.")
    return {"prompt": en, "prompt_ru": ru}


def _extra_root(item) -> Path | None:
    """Папка добавленных страниц склейки (не обложки глав в chcov/)."""
    if not isinstance(item, dict):
        return None
    return library.bundle_extra_dir(CFG["out"], item["id"]).resolve()


def _is_extra_page(item, p: Path) -> bool:
    root = _extra_root(item)
    if root is None:
        return False
    try:
        return Path(p).resolve().parent == root
    except OSError:
        return False


def _extra_ch(bid: str) -> str:
    return "xextra-" + str(bid)


def _page_kind(item, p: Path) -> str:
    if _is_extra_page(item, p):
        return "extra"
    root = _extra_root(item)
    if root is not None:
        try:
            par = Path(p).resolve().parent
            if par.name == library.CHCOV and par.parent == root:
                return "cover"
        except OSError:
            pass
    return "page"


def _bundle_added(rec: dict) -> list:
    """Добавленные страницы склейки: номер в общем списке (с 1) и имя файла."""
    if not isinstance(rec, dict):
        return []
    out = []
    try:
        pages = bundle_pages(rec, True)
    except Exception:  # noqa: BLE001
        return []
    for i, p in enumerate(pages, 1):
        if _is_extra_page(rec, p):
            out.append({"page": i, "name": p.name})
    return out


def _trash_count(item) -> int:
    if isinstance(item, dict):
        n = sum(len(deleted_items(CFG["input"] / c)) for c in (item.get("chapters") or []))
        root = library.bundle_extra_dir(CFG["out"], item["id"])
        return n + len(deleted_items(root))
    return len(deleted_items(Path(item) if not isinstance(item, dict) else CFG["input"]))


def bundle_needs(name: str) -> dict:
    """t303 п.9: сколько слотов (по 4 на лист: 2 стороны x 2 страницы) не заполнено в склейке и где нужны картинки
    (обложка главы / заполнитель в конец) - с готовыми текстами-промптами. Картинки не генерируются."""
    rec = find_item(name)
    if not isinstance(rec, dict):
        raise ValueError("обложки глав — только для склеек")
    lib = library.load(CFG["out"])
    bid = rec["id"]
    proj = (lib.get("projects") or {}).get(rec.get("project")) or {}
    series = proj.get("title") or rec.get("title") or bid
    chs, first = [], None
    for n, d in zip(rec["chapters"], bundle_dirs(rec)):
        pg = list_pages(d) if d.is_dir() else []
        if pg and first is None:
            first = pg[0]
        own = library.chapter_cover_own(CFG["out"], bid, n)
        chs.append({"name": n, "label": library.chapter_label(lib, n), "title": (lib["chapters"].get(n) or {}).get("title") or "",
                    "pages": len(pg), "own": own.name if own else None,
                    "own_url": ("/files/" + quote(str(own.relative_to(CFG["out"].parent)).replace("\\", "/"))) if own else None})
    w, h = (800, 1200)
    if first is not None:
        try:
            from PIL import Image
            with Image.open(first) as im:
                w, h = im.size
        except Exception:  # noqa: BLE001
            pass
    on = bool(rec.get("chapter_covers"))
    base = sum(c["pages"] for c in chs)
    fill = len(library.bundle_extra_pages(CFG["out"], rec))
    ncov = sum(1 for c in chs if c["pages"])
    tot_off, tot_on = base + fill, base + ncov + fill
    blanks_off, blanks_on = (-tot_off) % 4, (-tot_on) % 4
    cur_blanks = blanks_on if on else blanks_off
    needs = []
    if on:
        for c in chs:
            if c["pages"] and not c["own"]:
                needs.append({"slot": "cover:" + c["name"], "kind": "cover", "title": f"Обложка: {c['label']}" + (f" — {c['title']}" if c["title"] else ""),
                              "chapter": c["name"], **_prompt_ru_en(series, c["label"], c["title"], w, h, "cover")})
    for k in range(1, cur_blanks + 1):
        needs.append({"slot": f"filler:{k}", "kind": "filler", "title": f"Пустое место №{k} — своя картинка",
                      **_prompt_ru_en(series, "", "", w, h, "filler", k)})
    for sl in _manifest_replace_slots(bid):
        if sl.get("filled"):
            continue
        where = "в начале" if sl.get("role") == "lead" else "перед разворотом"
        needs.append({"slot": "replace:" + sl["id"], "kind": "filler",
                      "title": f"Под замену ({where}): {sl['id']}",
                      **_prompt_ru_en(series, "", "", w, h, "filler")})
    total = tot_on if on else tot_off
    return {"ok": True, "name": name, "id": bid, "chapter_covers": on, "chapters": chs, "page_px": [w, h],
            "pages": base, "fillers": fill, "total": total, "slots_per_sheet": 4,
            "sheets": (total + cur_blanks) // 4, "blanks": cur_blanks,
            "if_on": {"total": tot_on, "blanks": blanks_on, "covers": ncov}, "if_off": {"total": tot_off, "blanks": blanks_off},
            "needs": needs, "added": _bundle_added(rec), "replace_slots": _manifest_replace_slots(bid),
            "note": ("Пустых слотов нет — все 4 места на каждом листе заняты." if not cur_blanks and not needs else
                     f"Не хватает слотов: {cur_blanks}; нужны картинки: {len(needs)}. Пока их нет, места остаются пустыми. "
                     "Добавить больше, чем не хватает, можно кнопкой «Добавить страницу».")}


def bundle_set_covers(name: str, on: bool) -> dict:
    rec = find_item(name)
    if not isinstance(rec, dict):
        raise ValueError("обложки глав — только для склеек")
    library.set_chapter_covers(CFG["out"], rec["id"], bool(on))
    return bundle_needs(name)


# ---------- t306: апскейл страниц ----------
def up_targets(name: str, scope: str):
    """-> (главы для действия, id тайтла, library). scope: chapter (глава/все главы склейки) | title (весь тайтл)."""
    from .layout import natural_key
    item = find_item(name)
    lib = library.load(CFG["out"])
    if isinstance(item, dict):
        chs, pid = list(item["chapters"]), item.get("project")
    else:
        chs, pid = [item.name], (lib["chapters"].get(item.name) or {}).get("project")
    fpid = _final_proj(lib, pid) if pid else None
    if scope == "title":
        if not fpid:
            raise ValueError("у этой главы нет тайтла")
        shown = library.visible_names(lib)
        chs = sorted((n for n, c in lib["chapters"].items()
                      if n in shown and not c.get("missing") and _final_proj(lib, c["project"]) == fpid), key=natural_key)
    return [n for n in chs if (CFG["input"] / n).is_dir()], fpid, lib


def up_running(chs) -> dict | None:
    want = set(chs)
    for j in list(JOBS.values()):
        if j.get("kind") == "upscale" and j.get("state") == "running" and want & set(j.get("names") or []):
            return j
    return None


# главы, для которых уже ставили догоняющую очередь в этом процессе (чтобы get-поллинг не рестартовал при ошибке)
_UP_CATCHUP: set = set()


def up_queue_mismatch(name: str, view: dict) -> dict:
    """Если выбранный режим не готов, но есть другой готовый вариант — поставить догоняющую обработку, не молчать."""
    if view.get("job"):
        return view
    running = []
    j = up_running([s.get("chapter") for s in (view.get("chapters") or []) if s.get("chapter")])
    if j:
        running = list(j.get("names") or [])
    todo = upscale.catchup_names(view.get("chapters") or [], running=running, already=_UP_CATCHUP)
    if not todo:
        return view
    for n in todo:
        _UP_CATCHUP.add(n)
    up_start(todo, f"Догоняющая обработка: {name}")
    return up_view(name)


def up_start(chs: list, title: str) -> str:
    j = up_running(chs)
    if j and set(chs) <= set(j.get("names") or []):
        return j["id"]
    jid, job = new_job("upscale")
    job.update(title=title, names=list(chs), nolock=True, ch_n=len(chs), ch_i=0, ch_label="")

    def go():
        res = []
        for i, n in enumerate(chs, 1):
            if job.get("cancel"):
                break
            job.update(ch_i=i, ch_label=n, stage=upscale.MODE_NAMES.get(upscale.selection(n)[0], "обработка").lower(), done=0, total=0)
            try:
                r = upscale.process_chapter(
                    CFG["input"] / n, lambda d, t: job.update(done=d, total=t),
                    lambda m: job["log"].append(f"{n}: {m}"), lambda: bool(job.get("cancel")))
                res.append({"chapter": n, **r})
                if not r.get("errors") and not r.get("error"):
                    _UP_CATCHUP.discard(n)
                job["log"].append(f"{n}: готово ({r['upscaled']} из {r['total']} стр., кеш {r['cached']}, пропущено {r['skipped']}, {r['seconds']} с)")
                if upscale.cfg().get("autosplit") and not job.get("cancel"):  # t353: автоделение после обработки; половины обрабатываются отдельным проходом
                    try:
                        sr = auto_split_chapter(n, lambda m: job["log"].append(f"{n}: {m}"))
                        if sr.get("split"):
                            job.update(stage="обработка половин", done=0, total=0)
                            r2 = upscale.process_chapter(
                                CFG["input"] / n, lambda d, t: job.update(done=d, total=t),
                                lambda m: job["log"].append(f"{n}: {m}"), lambda: bool(job.get("cancel")))
                            res[-1]["autosplit"] = sr["split"]
                            job["log"].append(f"{n}: половины обработаны ({r2['upscaled']} стр.)")
                    except Exception as e2:  # noqa: BLE001
                        job["log"].append(f"{n}: автоделение не выполнено — {type(e2).__name__}: {e2}")
            except Exception as e:  # noqa: BLE001
                msg = f"{type(e).__name__}: {e}" if not isinstance(e, RuntimeError) else str(e)
                upscale.set_error(n, msg)
                res.append({"chapter": n, "error": msg})
                job["log"].append(f"{n}: ошибка — {msg}")
                if "отменено" in msg:
                    break
        return {"ok": all(not r.get("error") for r in res), "chapters": res}
    run_job(job, go)
    return jid


def up_view(name: str) -> dict:
    chs, fpid, lib = up_targets(name, "chapter")
    st = [upscale.status(n, CFG["input"] / n) for n in chs]
    tchs = up_targets(name, "title")[0] if fpid else []
    t_en = sum(1 for n in tchs if upscale.is_enabled(n))
    t_modes = {upscale.selection(n)[0] for n in tchs}
    j = up_running(tchs or chs)
    job = None
    if j:
        job = {k: j.get(k) for k in ("id", "stage", "done", "total", "ch_i", "ch_n", "ch_label", "title")}
    errs = [s["error"] for s in st if s.get("error")]
    ups = [s["updated"] for s in st if s.get("updated")]
    sels = {((s["mode"], s["tone"], s["sharp"]) if s["mode"] in upscale.FINISH_MODES else (s["mode"],)) for s in st}
    md = {s["mode"] for s in st}
    fs = next((s for s in st if s["mode"] in upscale.FINISH_MODES), st[0] if st else None)
    pj = (lib["projects"].get(fpid) or {}) if fpid else {}
    return {"ok": True, "name": name, "chapters": st, "enabled": bool(st) and all(s["enabled"] for s in st),
            "mode": (next(iter(md)) if len(md) == 1 else "mixed") if st else "off",
            "tone": fs["tone"] if fs else upscale.DEF_TONE, "sharp": fs["sharp"] if fs else upscale.DEF_SHARP,
            "levels": (fs.get("levels") if fs else None) or "both",
            "mixed": len(sels) > 1,
            "modes": [{"id": m, "name": upscale.MODE_NAMES[m]} for m in upscale.MODES],
            "tones": upscale.TONES, "sharps": upscale.SHARPS, "finish_modes": list(upscale.FINISH_MODES),
            "active": bool(st) and all(s["active"] for s in st),
            "pages_total": sum(s["total"] for s in st), "upscaled": sum(s["upscaled"] for s in st),
            "skipped": sum(s["skipped"] for s in st), "errors": sum(s["errors"] for s in st),
            "error": errs[0] if errs else None, "updated": max(ups) if ups else None,
            "title": ({"id": fpid, "name": (lib["projects"].get(fpid) or {}).get("title") or fpid,
                       "enabled": bool(pj.get("upscale")), "mode": pj.get("upscale_mode") or ("up15" if pj.get("upscale") else "off"),
                       "modes": sorted(t_modes), "chapters": len(tchs), "enabled_n": t_en} if fpid else None),
            "job": job, "settings": upscale.cfg(), "problem": upscale.engine_problem(),
            "mode_mismatch": any(s.get("mode_mismatch") for s in st),
            "other_variants": sorted({v for s in st for v in (s.get("other_variants") or [])}),
            "skip_reasons": {k: sum(s.get("skip_reasons", {}).get(k, 0) for s in st)
                             for k in {x for s in st for x in (s.get("skip_reasons") or {})} },
            "page_errors": [e for s in st for e in (s.get("page_errors") or [])][:30],
            "warnings": list(dict.fromkeys(w for s in st for w in (s.get("warnings") or []) if w))}


def up_api(body: dict) -> dict:
    """op: get | settings | set | run. set: mode (off|up15|up2f|fin) + tone/sharp (сила доводки) или старый enabled (t306)."""
    op = str(body.get("op") or "get")
    if op == "settings":
        if body.get("values"):
            upscale.save_settings(body["values"])
        return {"ok": True, "settings": upscale.cfg(), "problem": upscale.engine_problem(), "defaults": upscale.DEFAULTS}
    name = str(body["name"])
    scope = "title" if body.get("scope") == "title" else "chapter"
    if op in ("set", "run"):
        bm = body.get("mode")
        if bm is not None and bm not in upscale.MODES:
            raise ValueError("Режим: " + ", ".join(upscale.MODES))
        bt, bs = body.get("tone"), body.get("sharp")
        if bt is not None and bt not in upscale.TONES:
            raise ValueError("Тени доводки: " + ", ".join(upscale.TONES))
        if bs is not None and bs not in upscale.SHARPS:
            raise ValueError("Резкость доводки: " + ", ".join(upscale.SHARPS))
        chs, fpid, lib = up_targets(name, scope)
        if not chs:
            raise ValueError("нет глав для обработки")
        plan = {}
        for n in chs:
            cur = upscale.selection(n)[0]
            last = upscale.norm_mode(upscale.load_state(n).get("last_mode"), "up15") or "up15"
            if op == "run":
                m = bm or (cur if cur != "off" else (last if last != "off" else "up15"))
            elif bm:
                m = bm
            elif "enabled" in body:
                m = (cur if cur != "off" else (last if last != "off" else "up15")) if body.get("enabled") else "off"
            else:
                m = cur
            plan[n] = m
        for m in set(plan.values()):
            prob = upscale.mode_problem(m)
            if prob:
                raise ValueError("Апскейл: " + prob)
        for n, m in plan.items():
            upscale.set_mode(n, m, bt, bs, body.get("levels"))
        if scope == "title" and fpid:
            m0 = next(iter(set(plan.values()))) if len(set(plan.values())) == 1 else "mixed"
            library.set_project_flag(CFG["out"], fpid, "upscale", m0 != "off")
            library.set_project_flag(CFG["out"], fpid, "upscale_mode", m0)
            library.set_project_flag(CFG["out"], fpid, "upscale_tone", upscale.selection(chs[0])[1])
            library.set_project_flag(CFG["out"], fpid, "upscale_sharp", upscale.selection(chs[0])[2])
        # enqueue: false — только записать режим. Очередь ставит кнопка «Обработать» (op=run).
        # По умолчанию set по-прежнему запускает, чтобы старые вызовы и смоук не менялись.
        start = op == "run" or body.get("enqueue", True) is not False
        todo = [n for n in chs if plan[n] != "off" and (op == "run" or not upscale.is_ready(n))]
        if start and todo:
            t = (lib["projects"].get(fpid) or {}).get("title") if scope == "title" and fpid else name
            up_start(todo, f"Обработка страниц: {t or name}")
            for n in todo:
                _UP_CATCHUP.add(n)
    view = up_view(name)
    # get больше не ставит догоняющую обработку: открытие главы не запускает очередь.
    return view


def bundle_upload_slot(name: str, slot: str, data_b64: str, filename: str | None) -> dict:
    import base64 as _b64
    rec = find_item(name)
    if not isinstance(rec, dict):
        raise ValueError("слоты — только для склеек")
    raw = _b64.b64decode(str(data_b64).split(",", 1)[-1])
    if not raw or len(raw) > 40_000_000:
        raise ValueError("пустой файл или больше 40 МБ")
    kind, _, arg = str(slot).partition(":")
    if kind == "cover":
        if arg not in rec["chapters"]:
            raise ValueError("нет такой главы в склейке")
        library.save_chapter_cover(CFG["out"], rec["id"], arg, filename or "cover.png", raw)
    elif kind == "replace":
        save_replace_slot(rec["id"], arg, raw, filename)
    elif kind in ("filler", "page"):
        from PIL import Image
        import io
        with Image.open(io.BytesIO(raw)) as im:
            im.verify()
        d = library.bundle_extra_dir(CFG["out"], rec["id"])
        d.mkdir(parents=True, exist_ok=True)
        fn = re.sub(r"[^0-9A-Za-z._-]+", "_", str(filename or "filler.jpg"))[-60:] or "filler.jpg"
        pth, k = d / fn, 1
        while pth.exists():
            pth = d / f"{Path(fn).stem}_{k}{Path(fn).suffix}"
            k += 1
        pth.write_bytes(raw)
        library.set_bundle_extra_pages(CFG["out"], rec["id"], list(rec.get("extra_pages") or []) + [pth.name])
    else:
        raise ValueError("слот: cover:<глава> | filler:<n> | page")
    return bundle_needs(name)


def _delete_extras(item: dict, paths: list) -> int:
    """Добавленная страница -> bundle_extras/<id>/_deleted/ и вычёркивается из порядка."""
    import os
    import datetime as _dt
    root = _extra_root(item)
    if root is None:
        raise ValueError("добавленные страницы есть только у склейки")
    recs = deleted_items(root)
    exn = excluded_names(root)
    ddir = root / DELETED_DIR
    ddir.mkdir(parents=True, exist_ok=True)
    gone = []
    for p in paths:
        fname = Path(p).name
        src = root / fname
        if not src.is_file():
            raise ValueError(f"нет файла {fname}")
        stored = fname
        if (ddir / stored).exists():
            stored = f"{Path(fname).stem}~{int(time.time())}{Path(fname).suffix}"
        os.replace(src, ddir / stored)
        recs.append({"name": fname, "stored": stored, "at": _dt.datetime.now().isoformat(timespec="seconds"),
                     "was_excluded": fname in exn, "variants": [], "up": {}})
        gone.append(fname)
    _deleted_save(root, recs)
    set_excluded(root, exn - set(gone))
    names = [n for n in (item.get("extra_pages") or []) if n not in set(gone)]
    library.set_bundle_extra_pages(CFG["out"], item["id"], names)
    return len(gone)


def _split_extras(item: dict, paths: list, ordr: str, trim: bool, force: bool) -> list:
    """Разрезать добавленную страницу на две и подставить половины на её место в порядке склейки."""
    import os
    import datetime as _dt
    from PIL import Image
    root = _extra_root(item)
    if root is None:
        raise ValueError("добавленные страницы есть только у склейки")
    names = list(item.get("extra_pages") or [])
    recs = deleted_items(root)
    exn = set(excluded_names(root))
    ddir = root / DELETED_DIR
    ddir.mkdir(parents=True, exist_ok=True)
    created = []
    for p in paths:
        fname = Path(p).name
        orig_path = root / fname
        with Image.open(orig_path) as im:
            im.load()
            w, h = im.size
            orig_dpi = im.info.get("dpi")
            if w < 2:
                raise ValueError(f"«{fname}»: слишком узкая")
            if not force and w <= h:
                raise ValueError(f"«{fname}»: не разворот ({w}×{h})")
            tb = white_bands(im) if trim and w > h else (0, 0)
            if tb[0] or tb[1]:
                im = im.crop((0, tb[0], w, h - tb[1]))
            mid = im.size[0] // 2
            left_img = im.crop((0, 0, mid, im.size[1]))
            right_img = im.crop((mid, 0, im.size[0], im.size[1]))
            left_img.load()
            right_img.load()
        p1_img, p2_img = (left_img, right_img) if ordr == "ltr" else (right_img, left_img)
        stem, ext = Path(fname).stem, Path(fname).suffix or ".jpg"
        k = 1
        while (root / f"{stem}-{k}{ext}").exists() or (root / f"{stem}-{k+1}{ext}").exists():
            k += 2
        p1_name, p2_name = f"{stem}-{k}{ext}", f"{stem}-{k+1}{ext}"
        done = []
        try:
            for p_img, p_name in ((p1_img, p1_name), (p2_img, p2_name)):
                _save_part(p_img, root / p_name, ext, orig_dpi)
                done.append(root / p_name)
        except Exception:
            for f in done:
                f.unlink(missing_ok=True)
            raise
        stored = fname
        if (ddir / stored).exists():
            stored = f"{Path(fname).stem}~{int(time.time())}{Path(fname).suffix}"
        os.replace(orig_path, ddir / stored)
        recs.append({"name": fname, "stored": stored, "at": _dt.datetime.now().isoformat(timespec="seconds"),
                     "was_excluded": fname in exn, "variants": [], "up": {},
                     "split_parts": [p1_name, p2_name], "split_order": ordr})
        if fname in names:
            i = names.index(fname)
            names[i:i + 1] = [p1_name, p2_name]
        else:
            names.extend([p1_name, p2_name])
        if fname in exn:
            exn.discard(fname)
            exn.update((p1_name, p2_name))
        created.extend([p1_name, p2_name])
    _deleted_save(root, recs)
    set_excluded(root, exn)
    library.set_bundle_extra_pages(CFG["out"], item["id"], names)
    item["extra_pages"] = names
    return created


def _restore_extras(item: dict, want) -> int:
    """Вернуть удалённые добавленные страницы. want=None — все; иначе пары (xextra-<id>, имя)."""
    import os
    root = library.bundle_extra_dir(CFG["out"], item["id"])
    key = _extra_ch(item["id"])
    recs = deleted_items(root)
    if not recs:
        return 0
    names = list(item.get("extra_pages") or [])
    keep, back = [], 0
    for r in recs:
        if want is not None and (key, r["name"]) not in want:
            keep.append(r)
            continue
        stored = r.get("stored") or r["name"]
        if (root / r["name"]).exists():
            raise ValueError(f"«{r['name']}»: такой файл уже есть среди добавленных")
        parts = list(r.get("split_parts") or [])
        if parts:
            sp = root / DELETED_DIR / SPLIT_PARTS_DIR
            sp.mkdir(parents=True, exist_ok=True)
            tag = f"~{int(time.time())}"
            for part in parts:
                pf = root / part
                if pf.is_file():
                    dest = sp / part
                    if dest.exists():
                        dest = sp / (Path(part).stem + tag + Path(part).suffix)
                    os.replace(pf, dest)
            names = [n for n in names if n not in set(parts)]
            set_excluded(root, excluded_names(root) - set(parts))
        os.replace(root / DELETED_DIR / stored, root / r["name"])
        if r["name"] not in names:
            names.append(r["name"])
        if r.get("was_excluded"):
            set_excluded(root, excluded_names(root) | {r["name"]})
        back += 1
    _deleted_save(root, keep)
    library.set_bundle_extra_pages(CFG["out"], item["id"], names)
    return back


def move_bundle_extra(name: str, page: int, direction: int) -> dict:
    """Поменять добавленную страницу местами с соседней добавленной (не с страницами глав)."""
    item = find_item(name)
    if not isinstance(item, dict):
        raise ValueError("менять местами добавленные страницы можно в склейке")
    allp = item_all_pages(item)
    n = int(page)
    step = -1 if int(direction) < 0 else 1
    if not (1 <= n <= len(allp)) or not _is_extra_page(item, allp[n - 1]):
        raise ValueError("это не добавленная страница")
    names = list(item.get("extra_pages") or [])
    fn = allp[n - 1].name
    if fn not in names:
        raise ValueError("страница не в списке добавленных")
    i = names.index(fn)
    j = i + step
    if j < 0 or j >= len(names):
        raise ValueError("дальше двигать некуда")
    names[i], names[j] = names[j], names[i]
    library.set_bundle_extra_pages(CFG["out"], item["id"], names)
    return bundle_needs(name)


def find_chapter(name: str) -> Path:
    if name and name == Path(name).name and not name.startswith((".", "_")):  # t290: быстрый путь (миниатюры не листают всю загрузку)
        d0 = CFG["input"] / name
        if d0.is_dir():
            return d0
    for d in list_chapters(CFG["input"]):
        if d.name == name:
            return d
    raise KeyError(f"Нет главы {name}")


def find_item(name: str):
    """Глава (Path) или склейка (dict)."""
    lib = library.load(CFG["out"])
    if name in lib["bundles"]:
        return lib["bundles"][name]
    return find_chapter(name)


def replace_slot_dir(name: str) -> Path:
    """Свои картинки слотов «под замену». Не в папке сборки: пересборка её подменяет."""
    safe = re.sub(r"[^0-9A-Za-z._-]+", "_", str(name))[:80] or "x"
    return CFG["out"] / "replace_slots" / safe


def build_item(item, opts: Options, log, progress, out_root: Path | None = None, reuse_from: Path | None = None) -> dict:
    root = out_root or CFG["out"]
    rd = replace_slot_dir(item["id"] if isinstance(item, dict) else item.name)
    if isinstance(item, dict):
        return library.build_bundle_rec(item, CFG["input"], root, opts, log=log, progress=progress, lib_root=CFG["out"],
                                        reuse_from=reuse_from, replace_dir=rd)
    return build_chapter(item, root, opts, log=log, progress=progress, reuse_from=reuse_from, replace_dir=rd)


LAYOUT_JOBS: dict = {}  # key -> job id (идущая сборка в кеш)


def layout_key(item, opts: Options) -> str:
    """Ключ кеша раскладки: параметры + исходные страницы (имя/размер/mtime) + настройки config.json layout +
    версия кода (t281: хеш содержимого файлов, влияющих на вид листов - layout.CODE_VER_FILES)."""
    import hashlib
    from dataclasses import asdict
    from .layout import CODE_VER, cfg_fp
    h = hashlib.sha1()
    o = asdict(opts)
    o.pop("reading_info", None)
    h.update(json.dumps(o, sort_keys=True, default=str, ensure_ascii=False).encode("utf-8"))
    pages = bundle_pages(item) if isinstance(item, dict) else list_pages(item)
    for p in pages:
        st = p.stat()
        h.update(f"{p.parent.name}/{p.name}|{st.st_size}|{st.st_mtime_ns}".encode("utf-8"))
    up_fp = "|".join(upscale.fingerprint(d.name) for d in (bundle_dirs(item) if isinstance(item, dict) else [item]))
    if up_fp.strip("|"):  # t306: страницы из downloads_up - отдельный ключ сборки
        h.update(f"up:{up_fp}".encode("utf-8"))
    h.update(f"cfg:{cfg_fp()}|code:{CODE_VER}".encode("utf-8"))
    rd = replace_slot_dir(item["id"] if isinstance(item, dict) else item.name)
    if rd.is_dir():
        for p in sorted(x for x in rd.iterdir() if x.is_file()):
            st = p.stat()
            h.update(f"slot:{p.name}|{st.st_size}|{st.st_mtime_ns}".encode("utf-8"))
    return h.hexdigest()[:12]


def build_stale(m: dict | None, opts) -> dict | None:
    """t281: сборка (manifest) собрана другим кодом / другими настройками раскладки / другим отпечатком «для сшивания»?
    None - сборка актуальна. Ничего не переименовывает и не пересобирает."""
    import copy
    from .layout import CODE_VER, cfg_fp, saddle_fp, apply_size
    m = m or {}
    rs = []
    if m.get("code_ver") != CODE_VER:
        rs.append("code")
    if m.get("cfg_fp") and m.get("cfg_fp") != cfg_fp():
        rs.append("config")
    if opts.imposition in ("saddle", "fuji"):
        try:
            cur = saddle_fp(apply_size(copy.deepcopy(opts)))
        except Exception:  # noqa: BLE001
            cur = None
        if cur is not None and m.get("saddle_fp") != cur:
            rs.append("saddle")
    if not rs:
        return None
    label = "собрано старым кодом" if "code" in rs else "собрано при других настройках раскладки"
    return {"reasons": rs, "label": label, "built_code": m.get("code_ver"), "code_ver": CODE_VER}


def _older_build(d, nm: str, opts, exclude_key: str, draft: bool = False) -> str | None:
    """t281: самая свежая сборка в кеше с теми же (разрешёнными) параметрами и теми же страницами, но под другим ключом
    (собрана другим кодом/настройками). Она НЕ подставляется как текущая: панель показывает её с плашкой
    «собрано старым кодом» и кнопкой «Пересобрать»; новая сборка идёт в ключ текущего кода, старая остаётся."""
    import copy
    from dataclasses import asdict
    from .layout import apply_size
    try:
        want = asdict(apply_size(copy.deepcopy(opts)))
        want.pop("reading_info", None)
        pages = bundle_pages(d) if isinstance(d, dict) else list_pages(d)
        newest = max((p.stat().st_mtime for p in pages), default=0)
        best = None
        pat = f"*/{nm}/draft/manifest.json" if draft else f"*/{nm}/manifest.json"
        for mf in (CFG["out"] / "_cache" / nm).glob(pat):
            k = (mf.parent.parent.parent if draft else mf.parent.parent).name
            if k == exclude_key or not re.fullmatch(r"[0-9a-f]{12}", k):
                continue
            m = _read_json(mf) or {}
            o = dict(m.get("options") or {})
            o.pop("reading_info", None)
            if o != want or m.get("pages") != len(pages) or mf.stat().st_mtime < newest:
                continue
            if not best or mf.stat().st_mtime > best[0]:
                best = (mf.stat().st_mtime, k)
        return best[1] if best else None
    except Exception as e:  # noqa: BLE001
        print("[layout] older:", e, flush=True)
        return None


def layout_rel(name: str, key: str) -> str:
    return f"_cache/{name}/{key}/{name}"


# t286: ДИНАМИЧЕСКАЯ СБОРКА. Старые ключи из _cache не подставляются. Если отпечаток совпал — рабочая папка отдаётся как есть.
# Если изменились только страницы, а число листов и настройки те же — заново рисуются листы с другими страницами,
# остальные копируются из рабочей папки. Другое число листов, код или настройки — сборка с нуля.
# Временные файлы текущей сборки - ОДНА рабочая папка на главу
# _cache/<имя>/WORK_KEY/<имя>/ (перезаписывается; ключ фиксированный и 16-ричный, чтобы пути и проверки layout_key
# в остальных местах работали как раньше). Отпечаток (layout_key: параметры+страницы+настройки+код) последней сборки лежит
# рядом (.fp.json): тот же отпечаток -> сборка и так сделана этим кодом и этими настройками, повторно не строим.
# Пока по сборке идёт печать / есть задание в очереди / не закончен дуплекс (ждёт оборота) / не закрыта сессия печати,
# сборка ФИКСИРУЕТСЯ: отдаётся как есть и не перезаписывается (оборот должен совпасть с лицом).
WORK_KEY = "0000000000a4"
_WORK_LOCKS: dict = {}
_WORK_LOCKS_G = threading.Lock()


def work_rel(name: str) -> str:
    return layout_rel(name, WORK_KEY)


def work_fp(nm: str) -> dict:
    return _read_json(CFG["out"] / "_cache" / nm / WORK_KEY / ".fp.json") or {}


def _work_lock(nm: str):
    with _WORK_LOCKS_G:
        return _WORK_LOCKS.setdefault(nm, threading.Lock())


def layout_building(nm: str) -> bool:
    """Идёт ли сейчас сборка раскладки этой главы (печатать из рабочей папки в этот момент нельзя)."""
    return any(k.startswith(nm + ":") and JOBS.get(j, {}).get("state") == "running" for k, j in list(LAYOUT_JOBS.items()))


def print_lock(nm: str) -> dict | None:
    """t286: зафиксирована ли сборка главы/склейки: {'reason', 'rels': [папки сборок, по которым идёт печать]} или None.
    Источники: незавершённый дуплекс (ждёт оборота), задание печати в очереди, идущая печать, незакрытая сессия печати."""
    from . import duplex
    reasons, rels = [], []

    def add(why, rel=None):
        if why not in reasons:
            reasons.append(why)
        if rel and rel not in rels:
            rels.append(rel)
    for r in duplex.active_pending(CFG["out"]):
        n = r.get("name") or ""
        if not r.get("dry_run") and _chapter_of(n) == nm:
            add("двусторонняя печать не закончена (ждёт оборота)", n[:-6] if n.endswith("/draft") else n)
    q = queue()
    for t in (q.data["tasks"] if q else []):
        if t.get("state") in tasks.ACTIVE and t.get("kind") == "print":
            for it in t.get("items") or []:
                n = it.get("name") or ""
                if _chapter_of(n) == nm:
                    add(f"сборка в очереди печати: «{t.get('title')}»", n[:-6] if n.endswith("/draft") else n)
    for j in list(JOBS.values()):
        if j.get("state") == "running" and j.get("kind") == "print" and \
                nm in " ".join(map(str, (j.get("log") or [])[-5:])) + json.dumps(j.get("result") or {}, ensure_ascii=False):
            add("сборка сейчас печатается")
    try:
        sv = session_view(nm)["active"]
        if sv and not sv.get("complete"):
            add("сессия печати не закрыта (не все стороны напечатаны)", sv.get("dname"))
    except Exception:  # noqa: BLE001
        pass
    return {"reason": "; ".join(reasons), "rels": rels} if reasons else None


def _retry(fn, n: int = 8):
    for i in range(n):
        try:
            return fn()
        except OSError:
            if i == n - 1:
                raise
            time.sleep(0.4)


def _carry_state(old: Path, new: Path) -> None:
    """Журнал печати и служебные файлы рабочей сборки переносим в новую (prints.json и .*)."""
    import shutil
    if not old.is_dir():
        return
    for f in old.iterdir():
        if f.is_file() and (f.name == "prints.json" or f.name.startswith(".")) and not (new / f.name).exists():
            shutil.copy2(f, new / f.name)


def _swap_dir(src: Path, dst: Path, base: Path, *, retire: str | None = None, chapter: str = "") -> None:
    """Заменить dst на src (всё внутри _cache/<имя>/).

    Без retire старое уходит во временное имя и удаляется (обычная пересборка при смене параметров).
    retire — подпись для корзины: старая сборка переносится в print_out/_trash и не стирается
    (кнопка «Пересобрать раскладку»).
    """
    import shutil
    assert base in dst.parents or dst.parent == base, dst
    old = None
    if dst.exists():
        if retire:
            trash.archive_paths(CFG["out"], [dst], note=retire, chapter=chapter or dst.name)
        else:
            old = base / f".old-{uuid.uuid4().hex[:6]}"
            _retry(lambda: dst.rename(old))
    dst.parent.mkdir(parents=True, exist_ok=True)
    _retry(lambda: shutil.move(str(src), str(dst)))
    if old is not None:
        shutil.rmtree(old, ignore_errors=True)


def work_build(d, nm: str, opts: Options, key: str, draft: bool, log, progress, force: bool = False) -> dict:
    """Собирает (если отпечаток не совпал) в рабочую папку главы через временную папку и подмену.

    force=True — не отдавать готовую сборку этого ключа как есть: собрать заново.
    Листы с тем же отпечатком копируются из прежней раскладки (её папка ещё на месте).
    Старая сборка после этого уезжает в корзину. Черновик по-прежнему с нуля.
    При активном пресете конвейера сбрасывается только кеш листов (раскладка, дизер, PDF).
    Страницы (сглаживание, апскейл, кривая) из кеша. Нет кеша — обычная сборка A4 останавливается.
    Считает их кнопка «Обработать».
    """
    import shutil
    base = CFG["out"] / "_cache" / nm
    work = base / WORK_KEY
    mode = "draft" if draft else "normal"
    with _work_lock(nm):
        fpf = work / ".fp.json"
        fp = _read_json(fpf) or {}
        mf = work / nm / ("draft/manifest.json" if draft else "manifest.json")
        if not force and fp.get(mode) == key and mf.is_file():
            return {"problems": (_read_json(mf) or {}).get("problems"), "reused": True}
        lk = print_lock(nm)
        if lk and (not lk["rels"] or work_rel(nm) in lk["rels"]):
            return {"locked": lk["reason"], "problems": None}
        if force:
            try:
                from . import pipeline as _pipe
                if _pipe.is_active():
                    _pipe.drop_sheet_cache(nm, CFG["out"])
                    log("[layout] кеш листов конвейера сброшен; страницы из кеша обработки, без кеша сборка остановится")
            except Exception as e:  # noqa: BLE001
                log(f"[layout] не удалось сбросить кеш листов: {e}")
        if base.is_dir():  # остатки прерванных сборок
            for x in base.glob(".stage-*"):
                shutil.rmtree(x, ignore_errors=True)
            for x in base.glob(".old-*"):
                shutil.rmtree(x, ignore_errors=True)
        stage = base / f".stage-{uuid.uuid4().hex[:6]}"
        t0 = time.time()
        prev = work / nm
        # force тоже переиспользует листы: папка ещё не в корзине, layout_reuse_plan решит, что рисовать.
        # Черновик — всегда с нуля.
        reuse_from = None if draft or not (prev / "manifest.json").is_file() else prev
        try:
            res = build_item(d, opts, log, progress, out_root=stage, reuse_from=reuse_from)
            lk = print_lock(nm)  # печать могла начаться, пока собирали
            if lk and (not lk["rels"] or work_rel(nm) in lk["rels"]):
                return {"locked": lk["reason"], "problems": None}
            new = stage / nm
            note = f"прежняя раскладка «{nm}» ({'черновик' if draft else 'обычная'})" if force else None
            if draft:
                _carry_state(work / nm / "draft", new / "draft")
                if not (work / nm).is_dir():
                    (work / nm).mkdir(parents=True, exist_ok=True)
                _swap_dir(new / "draft", work / nm / "draft", base, retire=note, chapter=nm)
            else:
                _carry_state(work / nm, new)
                od = work / nm / "draft"
                if od.is_dir() and not (new / "draft").exists():
                    shutil.move(str(od), str(new / "draft"))  # черновик (отдельная сборка) остаётся рядом
                _swap_dir(new, work / nm, base, retire=note, chapter=nm)
            fp[mode] = key
            fp[mode + "_s"] = round(time.time() - t0, 1)
            from .jsonstore import read_resilient, write_json
            prev, _warn, _blocked = read_resilient(fpf)
            if isinstance(prev, dict):
                for k, v in prev.items():
                    fp.setdefault(k, v)
            write_json(fpf, fp, backups=True)
            return {"problems": res.get("problems"), "reused": False, "force": force,
                    "reused_sheets": int(res.get("reused_sheets") or 0), "sheets": res.get("sheets")}
        finally:
            shutil.rmtree(stage, ignore_errors=True)


def layout_force_block(nm: str) -> str | None:
    """Почему «Пересобрать раскладку» нельзя: уже идёт сборка, печать или ждёт оборота."""
    if layout_building(nm):
        return "раскладка этой главы уже собирается"
    lk = print_lock(nm)
    if lk:
        return lk["reason"]
    return rebuild_block(nm)


def rebuild_block(nm: str) -> str | None:
    """t231: причина, по которой принудительная пересборка запрещена (незавершённая печать по этой сборке)."""
    from . import duplex
    for r in duplex.active_pending(CFG["out"]):
        if not r.get("dry_run") and (_chapter_of(r.get("name") or "") == nm or (r.get("name") or "").split("/")[0] == nm):
            return "по этой сборке есть незавершённая двусторонняя печать (ждёт оборота)"
    q = queue()
    for t in (q.data["tasks"] if q else []):
        if t.get("state") in tasks.ACTIVE and t.get("kind") == "print" and \
                any(_chapter_of(it.get("name") or "") == nm for it in t.get("items") or []):
            return f"сборка в очереди печати: «{t.get('title')}»"
        if t.get("state") in tasks.ACTIVE and t.get("sub") == "rebuild" and (t.get("params") or {}).get("chapter") == nm:
            return "пересборка уже в очереди"
    for j in list(JOBS.values()):
        if j.get("state") == "running" and j.get("kind") == "print" and \
                nm in " ".join(map(str, (j.get("log") or [])[-5:])) + json.dumps(j.get("result") or {}, ensure_ascii=False):
            return "сборка сейчас печатается"
    return None


def exec_rebuild(t: dict, progress=None, chapter_progress=None, log=print) -> dict:
    """t231: задача очереди (kind=download, sub=rebuild): старую сборку копируем в print_out/a4_bak/<имя>.bak-<время>
    (ничего не удаляем), затем собираем текущим кодом раскладки в ту же папку."""
    import shutil
    p = t.get("params") or {}
    nm, rel = str(p["chapter"]), str(p["rel"])
    from . import duplex
    for r in duplex.active_pending(CFG["out"]):
        if not r.get("dry_run") and _chapter_of(r.get("name") or "") == nm:
            return {"ok": False, "error": "print_pending", "message": "есть незавершённая печать - пересборка отменена"}
    d = find_item(nm)
    opts = opts_from(dict(p.get("body") or {}))
    src = CFG["out"] / rel
    bak = CFG["out"].parent / "a4_bak" / f"{nm}.bak-{time.strftime('%Y%m%d-%H%M%S')}"
    if src.is_dir():
        bak.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, bak)
        log(f"[rebuild] копия старой сборки: {bak}")
    root = CFG["out"] / rel.rsplit("/", 1)[0] if rel.startswith("_cache/") else CFG["out"]
    if p.get("from_rel") and not src.is_dir():  # t281: старая сборка другим кодом остаётся на месте, новая - в ключ текущего кода
        log(f"[rebuild] старая сборка {p['from_rel']} не трогается; новая - {rel}")
    res = build_item(d, opts, log, None, out_root=root)
    log(f"[rebuild] {nm}: пересобрано текущим кодом")
    return {"ok": True, "chapter": nm, "rel": rel, "backup": str(bak) if src.is_dir() else None,
            "problems": res.get("problems")}


def exec_download_or_rebuild(t: dict, **kw) -> dict:
    if t.get("sub") == "rebuild":
        return exec_rebuild(t, **kw)
    return exec_download(t, **kw)


def layout_api(body: dict) -> tuple[int, dict]:
    """POST /api/layout. force=true — пересобрать текущую главу, не беря кеш этого ключа.

    Задание обычное (kind=layout): видно в /api/busy и в панели хода, со стадией и прогрессом.
    Пока по главе идёт печать или она ждёт оборота — 409 и понятный текст, сборка не трогается.
    """
    d = find_item(body["chapter"])
    nm = d["id"] if isinstance(d, dict) else d.name
    opts = opts_from(body)
    key = layout_key(d, opts)
    draft = opts.imposition == "draft-saddle"
    mfn = "draft/manifest.json" if draft else "manifest.json"
    force = bool(body.get("force"))
    if force:
        why = layout_force_block(nm)
        if why:
            msg = "Нельзя пересобрать: " + why
            return 409, {"ok": False, "error": msg, "message": msg, "locked": True}
    lk = print_lock(nm)
    if lk and not force:
        for rel in [*lk["rels"], work_rel(nm)]:
            if (CFG["out"] / rel / mfn).is_file():
                m = _read_json(CFG["out"] / rel / mfn) or {}
                fk = rel.split("/")[2] if rel.startswith("_cache/") else None
                fpd = work_fp(nm) if fk == WORK_KEY else {}
                same = fk == WORK_KEY and fpd.get("draft" if draft else "normal") == key
                return 200, {"ok": True, "cached": True, "key": fk, "cur_key": key, "draft": draft,
                             "locked": {"reason": lk["reason"], "current": same, "stale": build_stale(m, opts)},
                             "info": chapter_info(d, full=True, rel=rel)}
    rel = work_rel(nm)
    fpd = work_fp(nm)
    if not force and fpd.get("draft" if draft else "normal") == key and (CFG["out"] / rel / mfn).is_file():
        m = _read_json(CFG["out"] / rel / mfn) or {}
        return 200, {"ok": True, "cached": True, "key": WORK_KEY, "cur_key": key, "draft": draft,
                     "built_s": fpd.get(("draft" if draft else "normal") + "_s"),
                     "info": chapter_info(d, full=True, rel=rel)}
    jk = f"{nm}:{key}"
    jid = LAYOUT_JOBS.get(jk)
    if jid and JOBS.get(jid, {}).get("state") == "running":
        return 200, {"ok": True, "cached": False, "key": WORK_KEY, "job": jid, "force": force}
    jid, job = new_job("layout")
    job["title"] = ("Пересборка раскладки: " if force else "Раскладка: ") + nm
    job["names"] = [nm]
    LAYOUT_JOBS[jk] = jid

    def _go():
        t0 = time.time()
        if force:
            job["log"].append("пересборка без кеша раскладки")
        r_ = work_build(d, nm, opts, key, draft, lambda *x: job["log"].append(" ".join(map(str, x))), _progress(job), force=force)
        if r_.get("locked"):
            return {"ok": True, "locked": r_["locked"], "chapter": nm, "key": WORK_KEY, "force": force}
        return {"ok": True, "problems": r_.get("problems"), "chapter": nm, "key": WORK_KEY,
                "reused": r_.get("reused"), "force": force, "reused_sheets": r_.get("reused_sheets"),
                "sheets": r_.get("sheets"), "seconds": round(time.time() - t0, 1)}
    run_job(job, _go)
    return 200, {"ok": True, "cached": False, "key": WORK_KEY, "job": jid, "force": force}


def psess_of(path: Path) -> dict:
    """t288: статус печати по сессиям печати (.print_session.json в папке главы/склейки), не по глобальной отметке.
    -> {"st": "done"|"part"|"none", "pct": 0..100}. done - полный цикл (лицо+оборот+обложка, без брака) хотя бы раз
    или сейчас; part - есть отправленные стороны (pct = доля сторон); none - сессий нет."""
    try:
        d = _read_json(Path(path) / SESSION_FILE)
        if not d:
            return {"st": "none", "pct": 0}
        a = d.get("active")
        hist = d.get("history") or []
        if a:
            man = _read_json(CFG["out"] / a["dname"] / "manifest.json") or {}
            tot = len(man.get("sheet_list") or [])
            sent = len(set(a.get("sent_sides") or []))
            if a.get("complete_at") or any(h.get("status") == "complete" for h in hist):
                return {"st": "done", "pct": 100}
            pct = int(round(100.0 * sent / tot)) if tot else 0
            return {"st": "part" if pct > 0 else "none", "pct": min(99, pct)}
        if any(h.get("status") == "complete" for h in hist):
            return {"st": "done", "pct": 100}
        h = hist[-1] if hist else {}
        tot = int(h.get("sides_total") or 0)
        sm = h.get("summary") or {}
        sent = sm.get("sent") if isinstance(sm.get("sent"), int) else 0
        pct = int(round(100.0 * sent / tot)) if tot and sent else 0
        return {"st": "part" if pct > 0 else "none", "pct": min(99, pct)}
    except Exception:  # noqa: BLE001
        return {"st": "none", "pct": 0}


# ---------- t290: обложки проекта и томов (данные проекта projects/<id>/covers, не кеш) ----------
def _cv_dir(pid: str) -> Path:
    return library.projects_dir(CFG["out"]) / Path(pid).name / "covers"


def _cv_file(pid: str, vid: str | None = None) -> Path:
    return _cv_dir(pid) / ("title.jpg" if not vid else "vol-" + re.sub(r"[^\w.\-]+", "_", str(vid)) + ".jpg")


def _cv_meta(pid: str) -> dict:
    return _read_json(_cv_dir(pid) / "meta.json") or {}


def project_cover(b: dict) -> dict:
    """Своя обложка тайтла (volume не задан) или тома: страница из глав / загруженный файл / сброс на авто."""
    import base64
    import io
    from PIL import Image
    lib = library.load(CFG["out"])
    pid = str(b["project"])
    pr = lib["projects"].get(pid)
    if not pr:
        raise KeyError(f"нет проекта {pid}")
    vid = str(b["volume"]) if b.get("volume") not in (None, "") else None
    if vid and not any(v["id"] == vid for v in pr["volumes"]):
        raise KeyError(f"нет тома {vid} в проекте {pid}")
    op = str(b.get("op") or "")
    dest = _cv_file(pid, vid)
    key = ("vol:" + vid) if vid else "title"
    meta = _cv_meta(pid)
    if op == "reset":
        dest.unlink(missing_ok=True)
        meta.pop(key, None)
    elif op in ("page", "upload"):
        if op == "page":
            ch = Path(str(b["chapter"])).name
            d = CFG["input"] / ch
            if not d.is_dir():
                raise KeyError(f"нет главы {ch}")
            pages = list_pages(d, include_excluded=True)
            n = int(b["page"])
            if not 1 <= n <= len(pages):
                raise ValueError(f"в главе {len(pages)} стр., а запрошена {n}")
            im = Image.open(pages[n - 1])
            info = {"src": "page", "chapter": ch, "page": n}
        else:
            raw = base64.b64decode(str(b["data"]).split(",", 1)[-1])
            if len(raw) > 40 * 1024 * 1024:
                raise ValueError("файл больше 40 МБ")
            try:
                im = Image.open(io.BytesIO(raw))
            except Exception:  # noqa: BLE001
                raise ValueError("это не картинка")
            info = {"src": "upload", "fname": Path(str(b.get("fname") or "img")).name[-80:]}
        im.load()
        im = im.convert("RGB")
        if im.height > 900:
            im = im.resize((round(im.width * 900 / im.height), 900), Image.LANCZOS)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".part")
        im.save(tmp, "JPEG", quality=88)
        tmp.replace(dest)
        info["at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        meta[key] = info
    else:
        raise ValueError("op: page|upload|reset")
    mp = _cv_dir(pid) / "meta.json"
    if meta:
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    elif mp.is_file():
        mp.unlink()
    return {"ok": True, "project": pid, "volume": vid, "op": op}


def _cv_decorate(tr: list) -> None:
    for p in tr:
        d = _cv_dir(p["id"])
        if not d.is_dir():
            continue
        meta = _cv_meta(p["id"])
        f = _cv_file(p["id"])
        if f.is_file():
            p["poster"] = max(int(f.stat().st_mtime), p.get("poster") or 0)
            p["cover_src"] = meta.get("title") or {"src": "?"}
        for v in p["volumes"]:
            fv = _cv_file(p["id"], v["id"])
            if fv.is_file():
                v["cover"] = int(fv.stat().st_mtime)
                v["cover_src"] = meta.get("vol:" + v["id"]) or {"src": "?"}


def tree_payload(lib: dict, infos: dict | None = None) -> list:
    library._OUT_FOR_POSTERS[:] = [CFG["out"]]
    infos = infos if infos is not None else {}
    try:
        pm = printed.status_map(lib, CFG["out"])
    except Exception:  # noqa: BLE001 — статус печати не должен ломать дерево
        traceback.print_exc()
        pm = {}

    def info(name):
        ci = infos.get(name)
        if ci is None:
            if name in lib["bundles"]:
                d = lib["bundles"][name]
            else:
                d = CFG["input"] / name
            ci = chapter_info(d, lib=lib)
            infos[name] = ci
        d = {k: ci.get(k) for k in ("pages", "built", "status", "sheets", "thumb", "source", "kind")}
        d["reading_flag"] = ci.get("reading_flag") or (ci.get("draft") or {}).get("reading_flag")
        d["printed"] = pm.get(name)
        d["psess"] = psess_of(CFG["out"] / name if name in lib["bundles"] else CFG["input"] / name)
        return d
    tr = library.tree(lib, info)
    q = queue()
    for p in tr:
        p["auto"] = q.schedule_view(p["id"]) if q else None
        if q:
            p["queue_active"] = sum(1 for t in q.data["tasks"] if t.get("project") == p["id"] and t["state"] in tasks.ACTIVE)
    try:
        _cv_decorate(tr)
    except Exception:  # noqa: BLE001 — свои обложки не должны ломать дерево
        traceback.print_exc()
    return tr


def auth_list() -> list:
    from .sources import ADAPTERS
    known = {d for a in ADAPTERS for d in a.domains}
    saved = {s["domain"]: s for s in auth.list_all()}
    return [saved.get(d, {"domain": d, "saved": False}) for d in sorted(known | set(saved))]


def requests_payload() -> list:
    items = site_requests.refresh()
    return sorted(items, key=lambda x: x.get("created_at") or "", reverse=True)[:30]


def opts_from(body: dict) -> Options:
    from .reading import norm_mode
    rd = norm_mode(body.get("reading"), bool(body.get("rtl")))
    from .layout import MARK_MODES, SIZES, BOOK_FORMATS
    o = Options(rtl=rd == "rtl", reading=rd, marks=body.get("marks") if body.get("marks") in MARK_MODES else "through",
                spreads_alone=bool(body.get("spreads_alone")), page_numbers=body.get("page_numbers") is not False,
                side_marks=body.get("side_marks") is not False)
    o.size = body.get("size") if body.get("size") in SIZES else "max_a4"
    o.book_format = body.get("book_format") if body.get("book_format") in BOOK_FORMATS else "145x205"
    if body.get("margin_mm") not in (None, ""):
        o.margin_mm = max(3.0, min(30.0, float(body["margin_mm"])))
    # t303: титульная/автообложка в сборку страниц больше НЕ добавляется (на бумагу - ровно то, что в превью);
    # обложка печатается отдельно («Печать обложки»), поле body["cover"] игнорируется
    o.cover = "none"
    if body.get("cover_style") in ("classic", "frame", "minimal", "page"):  # t266
        o.cover_style = body["cover_style"]
    if body.get("cover_page") not in (None, "", 0, "0", "auto"):
        o.cover_page = int(body["cover_page"])
    if body.get("cover_crop") and o.cover_page:
        from .cover import parse_crop
        o.cover_crop = parse_crop(body["cover_crop"])
    elif o.cover_page and body.get("chapter"):
        # ручная область кадра (--cover-crop) сохраняется при пересборке из интерфейса, пока страница та же
        man = _read_json(CFG["out"] / Path(str(body["chapter"])).name / "manifest.json") or {}
        mo = man.get("options") or {}
        if mo.get("cover_page") == o.cover_page and mo.get("cover_crop"):
            o.cover_crop = mo["cover_crop"]
    imp = body.get("imposition") or _cfg_layout_imposition()
    if imp in ("cut", "saddle", "fuji"):
        o.imposition = imp
    if body.get("imposition") == "draft-saddle":
        o.imposition = "draft-saddle"
        o.draft_variant = body.get("draft_variant") if body.get("draft_variant") in ("spreads", "single") else "spreads"
        o.sig_sheets = max(1, min(20, int(body.get("sig_sheets") or 5)))
        o.stitch_holes = max(3, min(7, int(body.get("stitch_holes") or 5)))
        o.trim_marks = body.get("trim_marks") is not False
    if o.imposition in ("saddle", "fuji"):  # тетради: листов в тетради = своё у главы, иначе общее по умолчанию (входит в ключ кеша)
        try:
            o.signature_sheets = sig_info(str(body["chapter"]) if body.get("chapter") else None)["effective"]
        except Exception:
            o.signature_sheets = None
        try:  # t363: выравнивание по внешнему краю и ручной сдвиг (.print_settings.json, входит в ключ кеша через Options)
            al = align_info(str(body["chapter"])) if body.get("chapter") else None
            if al:
                o.align_outer = al["override"]
                o.align_shift = al["shift"] or None
        except Exception:
            pass
    # t384: descreen from body or print settings (default off)
    if "descreen" in body:
        o.descreen = bool(body.get("descreen"))
    else:
        try:
            from . import duplex as _dup
            o.descreen = bool(_dup.settings().get("descreen", False))
        except Exception:
            o.descreen = False
    return o


PRINT_SETTINGS_FILE = ".print_settings.json"  # в папке главы (склейки — в её папке сборки): {"signature_sheets": N}


def _ps_path(name: str) -> Path:
    item = find_item(name)
    d = CFG["out"] / item["id"] if isinstance(item, dict) else Path(item)
    return d / PRINT_SETTINGS_FILE


def sig_default() -> int:
    from .layout import _cfg_signature_sheets
    return max(1, min(20, int(_cfg_signature_sheets() or 5)))


def sig_override(name: str):
    try:
        v = (_read_json(_ps_path(name)) or {}).get("signature_sheets")
        return max(1, min(20, int(v))) if v not in (None, "") else None
    except Exception:
        return None


def sig_info(name: str | None) -> dict:
    d = sig_default()
    o = sig_override(name) if name else None
    return {"default": d, "override": o, "effective": o or d}


def sig_set_default(n: int) -> None:
    """config.json layout.signature_sheets (бэкап config.json.bak-sig-<дата-время>); прочие ключи не трогаются."""
    import shutil
    import datetime as _dt
    n = int(n)
    if not 1 <= n <= 20:
        raise ValueError("листов в тетради: 1..20")
    p = _calib_cfg_path()
    raw = p.read_text(encoding="utf-8-sig") if p.is_file() else "{}"
    try:
        cfg = json.loads(raw)
    except ValueError:
        raise ValueError("config.json повреждён — не перезаписываю")
    ly = dict(cfg.get("layout") or {})
    if ly.get("signature_sheets") == n:
        return
    ly["signature_sheets"] = n
    cfg["layout"] = ly
    if p.is_file():
        shutil.copy2(p, p.with_name(p.name + ".bak-sig-" + _dt.datetime.now().strftime("%Y%m%d-%H%M%S")))
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def sig_set_override(name: str, n) -> None:
    p = _ps_path(name)
    if not p.parent.is_dir():
        raise ValueError("папка главы не найдена — сначала соберите")
    from .jsonstore import read_resilient, write_json
    loaded, warn, blocked = read_resilient(p) if p.is_file() else ({}, "", False)
    if blocked:
        raise ValueError(warn or "файл настроек печати повреждён — не перезаписываю")
    d = loaded if isinstance(loaded, dict) else {}
    if n in (None, "", "default"):
        if "signature_sheets" not in d:
            return
        d.pop("signature_sheets", None)
    else:
        n = int(n)
        if not 1 <= n <= 20:
            raise ValueError("листов в тетради: 1..20")
        d["signature_sheets"] = n
    import datetime as _dt
    d["updated"] = _dt.datetime.now().isoformat(timespec="seconds")
    write_json(p, d, backups=True)


# ---------- t363: выравнивание контента по внешнему краю (сшивание) + ручной сдвиг, мм ----------
ALIGN_MAX_MM = 30.0


def _align_norm(sh) -> dict:
    """{"all": мм, "chapters": {метка: мм}, "pages": {метка: мм}} - только ненулевые числа, + = наружу."""
    def _num(v):
        try:
            v = round(float(v), 2)
        except (TypeError, ValueError):
            return None
        return max(-ALIGN_MAX_MM, min(ALIGN_MAX_MM, v))
    out = {}
    if isinstance(sh, dict):
        v = _num(sh.get("all"))
        if v:
            out["all"] = v
        for k in ("chapters", "pages"):
            m = {str(a): _num(b) for a, b in (sh.get(k) or {}).items()} if isinstance(sh.get(k), dict) else {}
            m = {a: b for a, b in m.items() if b}
            if m:
                out[k] = m
    return out


def align_info(name: str) -> dict:
    from .layout import _cfg_align_outer, _cfg_outer_pad_mm
    d = _read_json(_ps_path(name)) or {}
    ov = d.get("align_outer")
    return {"default": _cfg_align_outer(), "override": ov if isinstance(ov, bool) else None,
            "effective": ov if isinstance(ov, bool) else _cfg_align_outer(),
            "pad_mm": _cfg_outer_pad_mm(), "shift": _align_norm(d.get("align_shift"))}


def align_set(name: str, body: dict) -> dict:
    """body: align_outer: true|false|null (null = как по умолч.); shift: {all, chapters, pages} (замена целиком) или
    set: {"key": "" | "гл.2" | "гл.2/046-2.jpg", "mm": число|null} - поправка одной записи ("" = вся сборка)."""
    p = _ps_path(name)
    if not p.parent.is_dir():
        raise ValueError("папка главы не найдена — сначала соберите")
    d = _read_json(p) or {}
    before = json.dumps([d.get("align_outer"), d.get("align_shift")], sort_keys=True)
    if "align_outer" in body:
        v = body["align_outer"]
        if v in (None, "", "default"):
            d.pop("align_outer", None)
        else:
            d["align_outer"] = bool(v)
    sh = _align_norm(d.get("align_shift"))
    if isinstance(body.get("shift"), dict):
        sh = _align_norm(body["shift"])
    st = body.get("set")
    if isinstance(st, dict):
        key = str(st.get("key") or "").strip()
        try:
            mmv = None if st.get("mm") in (None, "") else float(st["mm"])
        except (TypeError, ValueError):
            raise ValueError("сдвиг: число, мм")
        if mmv is not None and abs(mmv) > ALIGN_MAX_MM:
            raise ValueError(f"сдвиг: не больше {ALIGN_MAX_MM:g} мм по модулю")
        if not key:
            if mmv:
                sh["all"] = mmv
            else:
                sh.pop("all", None)
        else:
            grp = sh.setdefault("pages" if "/" in key else "chapters", {})
            if mmv:
                grp[key] = mmv
            else:
                grp.pop(key, None)
        sh = _align_norm(sh)
    if sh:
        d["align_shift"] = sh
    else:
        d.pop("align_shift", None)
    if json.dumps([d.get("align_outer"), d.get("align_shift")], sort_keys=True) != before:
        import datetime as _dt
        d["updated"] = _dt.datetime.now().isoformat(timespec="seconds")
        p.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    return align_info(name)


MARKS_FILE = ".print_marks.json"
PRINT_MARK_IMPS = ("normal", "cut", "saddle", "fuji")


def _marks_path(name: str) -> Path:
    return _ps_path(name).with_name(MARKS_FILE)


def marks_get(name: str, mode: str) -> dict:
    if mode not in PRINT_MARK_IMPS:
        raise ValueError("раскладка: normal|cut|saddle|fuji")
    m = ((_read_json(_marks_path(name)) or {}).get("modes") or {}).get(mode) or {}
    return {str(k): v for k, v in (m.get("sides") or {}).items() if v in ("up", "down")}


def marks_set(name: str, mode: str, side=None, mark=None, reset=False) -> dict:
    if mode not in PRINT_MARK_IMPS:
        raise ValueError("раскладка: normal|cut|saddle|fuji")
    p = _marks_path(name)
    if not p.parent.is_dir():
        raise ValueError("папка главы не найдена — сначала соберите")
    d = _read_json(p) or {}
    md = d.setdefault("modes", {}).setdefault(mode, {})
    sides = md.setdefault("sides", {})
    if reset:
        sides.clear()
    elif side is not None:
        k = str(int(side))
        if int(k) < 1:
            raise ValueError("сторона: номер с 1")
        if mark in ("up", "down"):
            sides[k] = mark
        elif mark in (None, "", "none"):
            sides.pop(k, None)
        else:
            raise ValueError("mark: up|down|none")
    import datetime as _dt
    md["updated"] = _dt.datetime.now().isoformat(timespec="seconds")
    tmp = p.with_name(MARKS_FILE + ".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)
    return marks_get(name, mode)


# ---------- «Сессия печати»: только по кнопке; пишет реальные отправки, 👎, перепечатки, обложку ----------
SESSION_FILE = ".print_session.json"
_SESS_LOCK = threading.Lock()


def _now_iso() -> str:
    import datetime as _dt
    return _dt.datetime.now().isoformat(timespec="milliseconds")


def _sess_path(name: str) -> Path:
    return _ps_path(name).with_name(SESSION_FILE)


def _sess_load(name: str) -> dict:
    from .jsonstore import read_resilient
    data, warn, blocked = read_resilient(_sess_path(name))
    if warn:
        print("[session]", warn, flush=True)
    if blocked or not isinstance(data, dict):
        return {"active": None, "history": []}
    data.setdefault("active", None)
    data.setdefault("history", [])
    return data


def _sess_save(name: str, d: dict) -> None:
    from .jsonstore import BLOCKED, write_json
    p = _sess_path(name)
    if str(p) in BLOCKED:
        print("[session] не перезаписываю повреждённый файл", p.name, flush=True)
        return
    write_json(p, d, backups=True)


def _chapter_of(dname: str) -> str:
    d = dname[:-6] if dname.endswith("/draft") else dname
    return d.split("/")[1] if d.startswith("_cache/") else d


def _proj_of_item(lib: dict, nm) -> str | None:
    """Проект главы/склейки; объединённый проект (merged_into) считается одним проектом - берём конечный."""
    rec = (lib["bundles"].get(nm) or lib["chapters"].get(nm)) if nm else None
    return _final_proj(lib, rec.get("project") if rec else None)


def _final_proj(lib: dict, pid) -> str | None:
    seen = set()
    while pid in lib["projects"] and lib["projects"][pid].get("merged_into") in lib["projects"] and pid not in seen:
        seen.add(pid)
        pid = lib["projects"][pid]["merged_into"]
    return pid if pid in lib["projects"] else None


def sess_state_project(lib: dict, st) -> str | None:
    """t303: проект рабочей сессии по её состоянию: открытая глава/склейка, иначе проект из состояния/навигации."""
    st = st if isinstance(st, dict) else {}
    pid = _proj_of_item(lib, st.get("cur")) if st.get("cur") else None
    if not pid and st.get("curProj"):
        pid = _final_proj(lib, st.get("curProj"))
    if not pid and isinstance(st.get("nav"), dict) and st["nav"].get("p"):
        pid = _final_proj(lib, st["nav"]["p"])
    return pid


def sess_state_check(lib: dict, st, want: str | None) -> str | None:
    """t303: в сессию нельзя добавить чужой тайтл: открытая глава/склейка и все главы склейки - из проекта сессии.
    Возвращает проект состояния; при нарушении - ValueError (сессия не меняется)."""
    p = sess_state_project(lib, st)
    if want and p and p != want:
        raise ValueError(f"эта сессия относится к тайтлу «{(lib['projects'].get(want) or {}).get('title', want)}» - "
                         f"глава из «{(lib['projects'].get(p) or {}).get('title', p)}» в неё не добавляется")
    base = want or p
    bd = (st or {}).get("bundle") if isinstance(st, dict) else None
    for c in (bd or {}).get("chapters") or []:
        cp = _proj_of_item(lib, c)
        if base and cp and cp != base:
            raise ValueError(f"в склейке есть глава из другого тайтла ({(lib['projects'].get(cp) or {}).get('title', cp)}) - "
                             "сессия строго в рамках одного тайтла")
    return p


def session_view(name: str, d: dict | None = None) -> dict:
    d = d if d is not None else _sess_load(name)
    a = d.get("active")
    res = {"active": None, "history": [{k: h.get(k) for k in ("id", "started", "closed", "status", "complete_at", "imposition", "sides_total", "sends_count")}
                                       for h in reversed(d.get("history") or [])][:20]}
    if not a:
        return res
    man = _read_json(CFG["out"] / a["dname"] / "manifest.json") or {}
    sides = sorted(int(s["index"]) for s in man.get("sheet_list", []))
    sent = set(int(x) for x in a.get("sent_sides") or [])
    imp = a.get("imposition") or "normal"
    try:
        mk = marks_get(name, imp) if imp in PRINT_MARK_IMPS else {}
    except Exception:
        mk = {}
    down_at, rep = a.get("down_at") or {}, a.get("reprinted") or {}
    bad = [i for i in sides if mk.get(str(i)) == "down" and not (rep.get(str(i)) and rep[str(i)] > down_at.get(str(i), a["started"]))]
    fixed = [i for i in sides if mk.get(str(i)) == "down" and i not in bad]
    unsent = [i for i in sides if i not in sent]
    cover = a.get("cover") or {"done": False}
    complete = bool(sides) and not unsent and not bad and bool(cover.get("done"))
    res["active"] = {**{k: a.get(k) for k in ("id", "started", "dname", "layout_key", "imposition", "complete_at", "printed_marked")},
                     "sides_total": len(sides), "sent": len([i for i in sides if i in sent]), "unsent": unsent,
                     "bad": bad, "bad_fixed": fixed, "cover": cover, "complete": complete,
                     "sends": list(reversed(a.get("sends") or []))[:50], "sends_count": len(a.get("sends") or [])}
    return res


def _sess_check_complete(name: str, d: dict) -> None:
    """Полный цикл -> статус complete + автоматическая отметка «напечатано» (один раз; не блокирует перепечатку)."""
    v = session_view(name, d)["active"]
    a = d["active"]
    if v and v["complete"]:
        if not a.get("complete_at"):
            a["complete_at"] = _now_iso()
        if not a.get("printed_marked"):
            try:
                printed.set_mark(CFG["out"], name, True, None, "сессия печати: полный цикл")
                a["printed_marked"] = True
            except Exception as e:
                print("[session] printed mark:", e, flush=True)
    elif a.get("complete_at"):
        a["complete_at"] = None  # новый 👎 после полного цикла - цикл снова открыт


def session_note(dname: str, plan: dict, kind: str, side: str = "") -> None:
    """Вызывается после РЕАЛЬНОЙ отправки листов. Вне сессии ничего не делает."""
    if not plan.get("sent"):
        return
    name = _chapter_of(dname)
    try:
        with _SESS_LOCK:
            d = _sess_load(name)
            a = d.get("active")
            if not a:
                return
            nums = [int(x) for x in (plan.get("sheet_numbers") or []) if x]
            same = dname == a["dname"]
            a.setdefault("sends", []).append({"at": _now_iso(), "kind": kind, "side": side, "sheets": nums,
                                              "layout": dname, "same_layout": same, "command": plan.get("command")})
            if same:
                a["sent_sides"] = sorted(set(a.get("sent_sides") or []) | set(nums))
                if kind.startswith("reprint"):
                    rp = a.setdefault("reprinted", {})
                    for i in nums:
                        rp[str(i)] = _now_iso()
            _sess_check_complete(name, d)
            _sess_save(name, d)
    except Exception as e:
        print("[session] note:", e, flush=True)


def session_mark(name: str, mode: str, side, mark) -> None:
    try:
        with _SESS_LOCK:
            d = _sess_load(name)
            a = d.get("active")
            if not a or side is None or a.get("imposition") != mode:
                return
            if mark == "down":
                a.setdefault("down_at", {})[str(int(side))] = _now_iso()
            _sess_check_complete(name, d)
            _sess_save(name, d)
    except Exception as e:
        print("[session] mark:", e, flush=True)


def session_cover(name: str, done: bool, source: str) -> None:
    with _SESS_LOCK:
        d = _sess_load(name)
        a = d.get("active")
        if not a:
            return
        a["cover"] = {"done": bool(done), "at": _now_iso(), "source": source}
        _sess_check_complete(name, d)
        _sess_save(name, d)


def session_api(b: dict) -> dict:
    name = str(b["chapter"])
    op = b.get("op") or "get"
    if op == "get":
        return session_view(name)
    with _SESS_LOCK:
        d = _sess_load(name)
        if op == "start":
            if d.get("active"):
                raise ValueError("сессия уже идёт - сначала завершите её")
            item = find_item(name)
            if not item:
                raise ValueError("нет такой главы/склейки")
            nm = item["id"] if isinstance(item, dict) else Path(item).name
            lk = b.get("layout_key")
            if lk:
                import re as _re
                if not _re.fullmatch(r"[0-9a-f]{12}", str(lk)):
                    raise ValueError("bad layout_key")
                dname = layout_rel(nm, lk)
            else:
                dname = nm
            man = _read_json(CFG["out"] / dname / "manifest.json")
            if not man:
                raise ValueError("сначала выберите и соберите раскладку")
            imp = (man.get("options") or {}).get("imposition") or man.get("imposition") or "normal"
            d["active"] = {"id": uuid.uuid4().hex[:10], "started": _now_iso(), "dname": dname, "layout_key": lk,
                           "imposition": imp, "sends": [], "sent_sides": [], "reprinted": {}, "down_at": {},
                           "cover": {"done": False}}
        elif op == "close":
            a = d.get("active")
            if not a:
                raise ValueError("нет активной сессии")
            v = session_view(name, d)["active"]
            a.update(closed=_now_iso(), status="complete" if v["complete"] else "closed",
                     sides_total=v["sides_total"], sends_count=v["sends_count"], summary={k: v[k] for k in ("sent", "unsent", "bad", "bad_fixed", "cover")})
            d.setdefault("history", []).append(a)
            d["active"] = None
        elif op == "cover":
            if not d.get("active"):
                raise ValueError("нет активной сессии")
            d["active"]["cover"] = {"done": bool(b.get("done")), "at": _now_iso(), "source": "manual"}
            _sess_check_complete(name, d)
        else:
            raise ValueError("op: get|start|close|cover")
        _sess_save(name, d)
    return session_view(name)


def marks_summary(plan: dict, marks: dict) -> dict:
    """👎 на любой стороне => весь бумажный лист (лицо+оборот) в перепечатку."""
    idx = [x["index"] for it in plan["items"] for x in (it["face"], it["back"]) if x]
    up = sum(1 for i in idx if marks.get(str(i)) == "up")
    down = sum(1 for i in idx if marks.get(str(i)) == "down")
    bad_leaves, bad_pages = [], set()
    for it in plan["items"]:
        ss = [x for x in (it["face"], it["back"]) if x]
        if any(marks.get(str(x["index"])) == "down" for x in ss):
            bad_leaves.append(it["leaf"])
            for x in ss:
                bad_pages.update(v for v in x["pages"] if v)
    return {"up": up, "down": down, "none": len(idx) - up - down, "sides_total": len(idx),
            "bad_leaves": bad_leaves, "bad_pages": sorted(bad_pages)}


# ---------- «Печать обложки»: свой режим, свои настройки (.cover_settings.json в папке главы) ----------
_CASE_COVER_KEYS = ("cover_mode", "case_sheet", "case_board_mm", "case_hinge_mm", "case_turn_mm",
                    "case_flap_mm", "case_bleed_mm", "case_margin_mm", "case_kant_mm", "case_flap", "case_split")
COVER_KEYS = ("gsm", "spine_mm", "front", "spine", "back", "title", "number", "exclude_front", "fold_marks", "margin_mm", "reading", "inner", "spine_dark", "volume", "full_volume", "glue_mm", "side_extra_mm", "side_extra_h_mm", "panel_w_mm", "panel_front_w_mm", "panel_back_w_mm", "panel_h_mm", "panel_fit", "band_style", "band_color", "band_divider", "spine_text", "case_face_folds") + _CASE_COVER_KEYS


def _cover_dir(name: str) -> Path:
    return CFG["out"] / "_cache" / "_covers" / name.replace("/", "_")


def _spine_meta(name: str) -> dict:
    """Том и главы из .source.json (склейка: диапазон глав A–B)."""
    vols, chs = [], []
    try:
        item = find_item(name)
        dirs = bundle_dirs(item) if isinstance(item, dict) else [item]
    except Exception:
        dirs = []
    for d in dirs:
        sj = _read_json(Path(d) / ".source.json") or {}
        if sj.get("volume"):
            vols.append(str(sj["volume"]))
        if sj.get("chapter"):
            chs.append(str(sj["chapter"]))
    def _k(x):
        try:
            return float(x)
        except ValueError:
            return 0.0
    chs = sorted(set(chs), key=_k)
    rng = "" if not chs else (chs[0] if len(chs) == 1 else f"{chs[0]}–{chs[-1]}")
    return {"volume": vols[0] if vols else "", "chapters": rng, "many": len(chs) > 1}


def spine_label(st: dict) -> str:
    """t329: текст корешка = свой текст из поля «Текст корешка» (st.spine_text), иначе автоматический (spine_label_auto).
    Один и тот же текст идёт в превью, сборку и печать."""
    custom = re.sub(r"\s+", " ", str(st.get("spine_text") or "")).strip()
    return custom or spine_label_auto(st)


def spine_label_auto(st: dict) -> str:
    """Одна глава: «Название · Том N · Глава M»; склейка: «… · Главы A–B»; полный том: «Название · Том N»."""
    t, v, n = (st.get("title") or "").strip(), str(st.get("volume") or "").strip(), str(st.get("number") or "").strip()
    t = re.sub(r"\s*[·•|,–-]?\s*(Том|Глава|Главы|гл\.|т\.)\s*[\d.–-]+\s*$", "", t, flags=re.I).strip()  # без дублей тома/главы
    t = re.sub(r"\s*[·•|,–-]?\s*(Том|Глава|Главы|гл\.|т\.)\s*[\d.–-]+\s*$", "", t, flags=re.I).strip()
    parts = [t] if t else []
    if v:
        parts.append("Том " + v)
    if n and not st.get("full_volume"):
        parts.append(("Главы " if re.search(r"[–\-,]", n) else "Глава ") + n)
    return " · ".join(parts)


def cover_auto_meta(name: str) -> dict | None:
    """t303: название и том для надписи корешка - автоматически из библиотеки (не из ручных полей).
    title - название тайтла; volume - «N», только если у тайтла есть тома (даже один) и у главы/склейки известен том."""
    try:
        lib = library.load(CFG["out"])
        rec = lib["bundles"].get(name) or lib["chapters"].get(name)
        if not rec:
            return None
        pid = _final_proj(lib, rec.get("project"))
        proj = lib["projects"].get(pid) or {}
        vols = proj.get("volumes") or (lib["projects"].get(rec.get("project")) or {}).get("volumes") or []
        vol = ""
        if vols:
            ids = {lib["chapters"][c].get("volume") for c in rec.get("chapters") or [] if c in lib["chapters"]} \
                if name in lib["bundles"] else {rec.get("volume")}
            ids.discard(None)
            if len(ids) == 1:
                v = next((x for x in vols if x.get("id") == next(iter(ids))), None)
                if v:
                    m = re.search(r"\d+(?:[.,]\d+)?", str(v.get("number") or v.get("title") or ""))
                    vol = m.group(0) if m else ""
        return {"title": proj.get("title") or "", "volume": vol, "has_volumes": bool(vols)}
    except Exception:
        return None


def cover_settings(name: str) -> dict:
    from .cover_sheet import cfg_defaults
    dfl = cfg_defaults()
    st = _read_json(_ps_path(name).with_name(".cover_settings.json")) or {}
    import re as _re
    mnum = _re.search(r"(\d+)$", name)
    meta = _spine_meta(name)
    base = {"volume": meta["volume"], "full_volume": False, "gsm": dfl["gsm"], "spine_mm": None, "front": "page:1", "spine": "auto", "back": None, "spine_dark": True,
            "title": item_title(library.load(CFG["out"]), name) if name else "", "number": meta["chapters"] or (mnum.group(1) if mnum else ""),
            "exclude_front": False, "fold_marks": dfl["fold_marks"], "margin_mm": dfl["margin_mm"],
            "reading": "auto", "inner": None, "spine_text": ""}
    auto = cover_auto_meta(name) if name else None
    if auto:  # t303: название/том - автоматически (ручные поля скрыты в панели; сохранённые прежние значения не используются)
        base["title"] = auto["title"] or base["title"]
        base["volume"] = auto["volume"]
        if not auto.get("has_volumes"):  # t304: у тайтла нет томов - на корешке только название (без «Том N» и без «Глава N»)
            base["number"] = ""
            base["volume"] = ""
    base.update({k: v for k, v in st.items()
                 if (k in COVER_KEYS or k == "excluded_by_cover") and not (auto and k in ("title", "volume", "number"))})
    return base


def _cover_src(name: str, src):
    """'page:N' | 'file:<имя>' | 'front' (для корешка) | None -> Path | None."""
    if not src:
        return None
    if src in ("front", "auto", "plain"):
        return None
    if src == "built":  # обложка-страница, которую рисует cover.py (make_cover) при сборке с --cover
        p = CFG["out"] / name / "cover.png"
        if not p.is_file():
            raise ValueError("нет cover.png сборки - соберите главу с обложкой (cover.py)")
        return p
    if str(src).startswith("page:"):
        allp = item_all_pages(find_item(name))
        n = int(str(src)[5:])
        if not 1 <= n <= len(allp):
            raise ValueError(f"нет страницы {n}")
        return allp[n - 1]
    if str(src).startswith("file:"):
        p = (_cover_dir(name) / "uploads" / Path(str(src)[5:]).name)
        if not p.is_file():
            raise ValueError("файл обложки не найден — загрузите заново")
        return p
    raise ValueError("картинка: page:N | file:имя | пусто")


def cover_leaves(name: str, imposition: str | None) -> dict:
    """Бумажных листов в главе для корешка: из собранной раскладки, иначе ⌈страниц/4⌉ (2 стр. на сторону)."""
    item = find_item(name)
    n = len(bundle_pages(item) if isinstance(item, dict) else list_pages(item))
    try:
        dname, man, out = reprint_resolve({"chapter": name})
        lp = leaves_plan(name, dname, man)
        if lp["leaves"]:
            fold = 2 if lp["imposition"] in ("saddle", "fuji", "cut") else 1  # saddle/fuji - лист сложен, cut - разрезан пополам
            return {"leaves": lp["leaves"], "pages": n, "fold": fold, "stack": lp["leaves"] * fold,
                    "from": "сборка " + lp["imposition"] + (f", лист ×{fold} в корешке" if fold > 1 else "")}
    except Exception:
        pass
    return {"leaves": math.ceil(n / 4), "pages": n, "fold": 1, "stack": math.ceil(n / 4), "from": "оценка: ⌈стр./4⌉"}


def cover_reading(name: str, mode: str = "auto") -> dict:
    """Направление чтения для обложки: ltr|rtl вручную, auto - настройка печати главы (.print_settings.json reading),
    иначе reading.resolve по .source.json (как при сборке)."""
    from . import reading as rdg
    if mode in ("ltr", "rtl"):
        return {"mode": mode, "direction": mode, "source": "manual", "label": mode.upper() + " (выбрано для обложки)"}
    ps = _read_json(_ps_path(name)) or {}
    if ps.get("reading") in ("ltr", "rtl"):
        return {"mode": "auto", "direction": ps["reading"], "source": "print_settings",
                "label": ps["reading"].upper() + " (из настроек печати главы)"}
    item = find_item(name)
    dirs = bundle_dirs(item) if isinstance(item, dict) else [item]
    rtl, info = rdg.resolve("auto", dirs)
    return {"mode": "auto", "direction": "rtl" if rtl else "ltr", "source": info.get("source"), "label": info.get("label")}


SPINE_STATS = "spine_stats.json"


def spine_stats() -> list:
    return list(_read_json(CFG["out"] / SPINE_STATS) or [])


def spine_measure(name: str, mm_val, imposition: str | None = None) -> dict:
    """Пользователь измерил напечатанную пачку: пишем в общую статистику и ставим толщину корешка вручную."""
    v = round(float(mm_val), 2)
    if not 0 < v <= 60:
        raise ValueError("измеренная толщина: 0..60 мм")
    st = cover_settings(name)
    lv = cover_leaves(name, imposition)
    if not lv["stack"]:
        raise ValueError("нет листов для замера")
    import datetime as _dt
    rec = {"at": _dt.datetime.now().isoformat(timespec="seconds"), "chapter": name, "leaves": lv["leaves"],
           "stack": lv["stack"], "fold": lv["fold"], "gsm": int(st["gsm"]), "imposition": lv["from"], "mm": v,
           "mm_per_sheet": round(v / lv["stack"], 4)}
    p = CFG["out"] / SPINE_STATS
    data = spine_stats() + [rec]
    tmp = p.with_name(SPINE_STATS + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)
    cover_set(name, {"spine_mm": v})
    return rec


def spine_suggest(stack: int, gsm, dfl: dict) -> dict:
    """Подсказка толщины: медиана «мм на лист» по замерам этой плотности; нет замеров - таблица (грубо)."""
    from .cover_sheet import thickness
    ms = sorted(r["mm_per_sheet"] for r in spine_stats() if int(r.get("gsm") or 0) == int(gsm) and r.get("mm_per_sheet"))
    if ms:
        n = len(ms)
        med = ms[n // 2] if n % 2 else (ms[n // 2 - 1] + ms[n // 2]) / 2
        return {"sheet_mm": round(med, 4), "spine_mm": round(stack * med, 2), "source": "measured", "measures": n,
                "source_label": f"по замерам: {n} шт. для {int(gsm)} г/м²"}
    t = thickness(gsm, dfl)
    return {"sheet_mm": round(t, 3), "spine_mm": round(stack * t, 2), "source": "table", "measures": 0,
            "source_label": "грубая оценка по таблице (замеров для этой плотности нет)"}


def cover_info(name: str, imposition: str | None = None) -> dict:
    from .cover_case import DEFAULTS as case_defaults
    from .cover_sheet import cfg_defaults, spine_rec, thickness
    st = cover_settings(name)
    dfl = cfg_defaults()
    lv = cover_leaves(name, imposition)
    sg = spine_suggest(lv["stack"], st["gsm"], dfl)
    rec = sg["spine_mm"]
    eff = float(st["spine_mm"]) if st.get("spine_mm") not in (None, "") else rec
    up = _cover_dir(name) / "uploads"
    files = sorted(p.name for p in up.iterdir()) if up.is_dir() else []
    return {"settings": st, "defaults": dfl, "spine_text": {"effective": spine_label(st), "auto": spine_label_auto(st),
            "custom": bool(str(st.get("spine_text") or "").strip())}, "rec": {**lv, "gsm": st["gsm"], "sheet_mm": sg["sheet_mm"],
            "spine_mm": rec, "source": sg["source"], "source_label": sg["source_label"], "measures": sg["measures"]},
            "measured": [r for r in spine_stats() if r.get("chapter") == name][-5:], "spine_mm": round(eff, 2), "manual": st.get("spine_mm") not in (None, ""),
            "uploads": files, "page": cover_page_size(name, imposition), "reading": cover_reading(name, st.get("reading") or "auto"),
            "built_cover": (CFG["out"] / name / "cover.png").is_file(), "excluded": excluded_indexes(find_item(name)), "total_pages": len(item_all_pages(find_item(name))),
            "case_defaults": case_defaults}


def cover_set(name: str, b: dict) -> None:
    p = _ps_path(name).with_name(".cover_settings.json")
    if not p.parent.is_dir():
        raise ValueError("папка главы не найдена")
    st = _read_json(p) or {}
    for k in COVER_KEYS:
        if k not in b:
            continue
        v = b[k]
        if k == "gsm":
            v = int(v)
            if not 40 <= v <= 400:
                raise ValueError("плотность: 40..400 г/м²")
        elif k == "full_volume":
            v = bool(v)
        elif k == "volume":
            v = str(v or "").strip()[:20]
        elif k == "spine_mm":
            v = None if v in (None, "") else round(float(v), 2)
            if v is not None and not 0 <= v <= 60:
                raise ValueError("корешок: 0..60 мм")
        elif k == "margin_mm":
            v = float(v)
            if not 0 <= v <= 30:
                raise ValueError("поля: 0..30 мм")
        elif k == "spine_text":  # t329: пусто = автотекст; перевод строк -> пробел; до 200 знаков
            v = re.sub(r"\s+", " ", str(v or "")).strip()[:200]
            if not v:
                st.pop(k, None)
                continue
        elif k in ("exclude_front", "fold_marks", "spine_dark", "case_face_folds"):
            v = bool(v)
        elif k == "panel_h_mm":
            v = None if v in (None, "", 0, 0.0, "0") else round(float(v), 2)
            if v is not None and not 20 <= v <= 300:
                raise ValueError("высота стороны: 20..300 мм (пусто — как сейчас)")
            if v is None:
                st.pop(k, None)
                continue
        elif k in ("side_extra_mm", "side_extra_h_mm"):
            v = None if v in (None, "") else round(float(v), 2)
            if v is not None and not -10 <= v <= 10:
                raise ValueError("поправка стороны: -10..10 мм")
        elif k in ("panel_w_mm", "panel_front_w_mm", "panel_back_w_mm"):
            v = None if v in (None, "") else round(float(v), 2)
            if v is not None and not (v == 0 or 80 <= v <= 148):
                raise ValueError("ширина стороны обложки: 80..148 мм (или 0 = по странице манги)")
        elif k == "panel_fit":
            v = (None if v in (None, "") else str(v).strip().lower())
            if v == "stretch":
                v = "band"  # t402
            if v is not None and v not in ("band", "crop", "stretch"):
                raise ValueError("panel_fit: band|crop")
        elif k == "band_style":
            v = (None if v in (None, "") else str(v).strip().lower())
            if v is not None and v not in ("hatch", "pinstripe", "dots", "chevron", "solid"):
                raise ValueError("бортик: hatch|pinstripe|dots|chevron|solid")
        elif k == "band_color":
            v = (None if v in (None, "") else str(v).strip().lower())
            if v is not None and v not in ("spine", "edge", "white"):
                raise ValueError("цвет бортика: spine|edge|white")
        elif k == "band_divider":
            v = None if v in (None, "") else bool(v)

        elif k == "glue_mm":
            v = None if v in (None, "") else round(float(v), 1)
            if v is not None and not 0 <= v <= 30:
                raise ValueError("клей: 0..30 мм")
        elif k == "reading":
            v = str(v or "auto")
            if v not in ("auto", "ltr", "rtl"):
                raise ValueError("reading: auto|ltr|rtl")
        elif k in ("front", "spine", "back", "inner"):
            v = v or None
            if k == "inner" and v == "marks":
                st[k] = v
                continue
            if k == "inner" and v and not str(v).startswith("file:"):
                raise ValueError("внутренняя сторона: только своя загруженная картинка (file:) или белая")
            if v and v not in ("front", "auto", "plain"):
                _cover_src(name, v)
        elif k in _CASE_COVER_KEYS:
            from .cover_case import clean_setting
            v = clean_setting(k, v)
            if v is None:
                st.pop(k, None)
                continue
        else:
            v = str(v or "")[:120]
        st[k] = v
    # «исключить выбранную страницу из печати страниц»: через .excluded.json, снимаем только то, что исключили сами
    want = None
    fr = st.get("front", "page:1") if "front" in st else "page:1"
    if st.get("exclude_front") and str(fr).startswith("page:"):
        want = int(str(fr)[5:])
    had = st.get("excluded_by_cover")
    if had and had != want:
        exclude_pages(name, [had], False)
        st.pop("excluded_by_cover", None)
    if want and had != want:
        exclude_pages(name, [want], True)
        st["excluded_by_cover"] = want
    import datetime as _dt
    st["updated"] = _dt.datetime.now().isoformat(timespec="seconds")
    tmp = p.with_name(".cover_settings.json.tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def cover_upload(name: str, slot: str, fname: str, data_b64: str) -> str:
    import base64, io, re as _re
    if slot not in ("front", "spine", "back", "inner"):
        raise ValueError("slot: front|spine|back|inner")
    raw = base64.b64decode(data_b64.split(",", 1)[-1])
    if len(raw) > 40 * 1024 * 1024:
        raise ValueError("файл больше 40 МБ")
    from PIL import Image as _I
    with _I.open(io.BytesIO(raw)) as im:
        im.verify()
    safe = _re.sub(r"[^\w.\-]+", "_", Path(fname or "img.png").name)[-80:]
    up = _cover_dir(name) / "uploads"
    up.mkdir(parents=True, exist_ok=True)
    nm = f"{slot}_{int(time.time())}_{safe}"
    (up / nm).write_bytes(raw)
    return "file:" + nm


def cover_page_size(name: str, imposition: str | None = None) -> dict | None:
    """Высота напечатанной страницы из сборки главы (manifest): последняя сборка этой раскладки, иначе любая."""
    d = find_item(name)
    dname = d["id"] if isinstance(d, dict) else d.name
    cands = [CFG["out"] / dname / "manifest.json"] + list((CFG["out"] / "_cache" / dname).glob("*/*/manifest.json"))
    best = None
    for p in cands:
        if not p.is_file():
            continue
        m = _read_json(p) or {}
        imp = (m.get("options") or {}).get("imposition")
        if not m.get("sheet_list") or imp == "draft-saddle":
            continue
        pj = p.with_name("prints.json")  # приоритет: сборка, которую реально печатали (последняя печать)
        pt = pj.stat().st_mtime if pj.is_file() else 0
        k = (imposition is None or imp == imposition, pt, p.stat().st_mtime)
        if best is None or k > best[0]:
            best = (k, p, m, imp)
    if not best:
        return None
    _, p, m, imp = best
    dpi = int(m.get("dpi") or 300)
    from collections import Counter
    rs = [(r[2] - r[0], r[3] - r[1]) for s in m["sheet_list"] for r in s.get("page_rects_px") or []]
    if not rs:
        return None
    # как страница реально выходит на бумаге: самый частый размер (широкие/развороты - исключения)
    (w0, h0), _n = Counter(rs).most_common(1)[0]
    hpx = h0 * 300 / dpi
    wpx = w0 * 300 / dpi
    return {"h_px": round(hpx), "h_mm": round(hpx * 25.4 / 300, 2), "w_px": round(wpx), "w_mm": round(wpx * 25.4 / 300, 2), "imposition": imp,
            "page_mm": (m.get("size") or {}).get("page_mm"), "built_at": m.get("built_at"), "printed": bool(best[0][1]), "wide_pages": sum(1 for w, h in rs if w > w0 + 2), "layout": p.parent.parent.name}


def _cover_panel_geom(pg, st, dfl):
    """t398: apply panel_w_mm / panel_fit / height extras to cover_page_size result."""
    from .cover_sheet import apply_panel_geom
    return apply_panel_geom(pg, st, dfl)

def _bot_live_ctx(tid: str):
    from . import bottasks
    t = bottasks.load(CFG["out"], tid)
    name = t["item"]["name"]
    sl = t.get("slots") or {}
    ci = cover_info(name)
    st = ci["settings"]
    pg = _cover_panel_geom(cover_page_size(name), st, ci["defaults"])
    if pg:
        w_px, h_px = pg["w_px"], (pg["h_px"] or 2400)
    else:
        w_px, h_px = 1600, 2400
    if t.get("spine_mm") not in (None, ""):
        ci = {**ci, "spine_mm_calc": ci["spine_mm"], "spine_mm": float(t["spine_mm"])}
    return t, name, sl, ci, st, w_px, h_px


def bot_live(tid: str) -> dict:
    """Живая разметка обложки задания (без генерации/печати): реальные пропорции и состояние слотов."""
    import hashlib
    t, name, sl, ci, st, w_px, h_px = _bot_live_ctx(tid)
    def _f(k):
        v = sl.get(k) or {}
        p = v.get("file")
        return bool(v.get("filled") and p and Path(p).is_file()), p
    reg = {}
    for k in ("back", "spine", "front"):
        ok, p = _f(k)
        fb = None
        if not ok and k in ("front", "back"):
            c = _cover_src(name, st.get(k))
            fb = str(c) if c else None
        reg[k] = {"filled": ok, "needed": bool((sl.get(k) or {}).get("needed")), "exists": k in sl,
                  "source": (sl.get(k) or {}).get("source"), "page": (sl.get(k) or {}).get("page"), "fallback": bool(fb),
                  "mtime": Path(p).stat().st_mtime if ok else 0}
    tt = sl.get("title_text") or {}
    txt = tt.get("text") if tt.get("filled") else None
    sig = hashlib.sha1(repr((reg, txt, w_px, h_px, ci["spine_mm"])).encode()).hexdigest()[:10]
    return {"ok": True, "id": tid, "name": name, "title": (t.get("item") or {}).get("title"),
            "side_mm": [round(w_px * 25.4 / 300, 2), round(h_px * 25.4 / 300, 2)], "spine_mm": ci["spine_mm"],
            "spine_mm_calc": ci.get("spine_mm_calc", ci["spine_mm"]), "spine_manual": "spine_mm_calc" in ci,
            "rtl": ci["reading"]["direction"] == "rtl", "regions": reg,
            "spine_text": txt if txt else ("" if tt.get("text") == "" else spine_label(st)), "spine_text_filled": bool(txt), "title_text_exists": "title_text" in sl, "sig": sig}


def bot_live_img(tid: str, k: str, hpx: int = 700) -> bytes | None:
    """Содержимое заполненного слота с обрезкой как при сшивке (cover_sheet._fit_cover / центральная полоса корешка)."""
    import io
    from PIL import Image
    from .cover_sheet import _fit_cover, _place_cover
    t, name, sl, ci, st, w_px, h_px = _bot_live_ctx(tid)
    v = sl.get(k) or {}
    p = v.get("file")
    if not (v.get("filled") and p and Path(p).is_file()):
        return None
    hpx = max(100, min(int(hpx), 1600))
    sc = hpx / h_px
    if k == "spine":
        S = max(2, round(ci["spine_mm"] * 300 / 25.4 * sc))
        si = Image.open(p).convert("RGB")
        si = si.resize((max(S, round(si.width * hpx / si.height)), hpx), Image.LANCZOS)
        cx = si.width // 2
        im = si.crop((cx - S // 2, 0, cx - S // 2 + S, hpx))
    else:
        _rtl = (ci.get("reading") or {}).get("direction") == "rtl"
        _sol = (k == "front") != bool(_rtl)
        im, _ = _place_cover(Image.open(p), max(1, round(w_px * sc)), hpx, "band",
                             spine_on_left=_sol,
                             band_style=st.get("band_style") or ci["defaults"].get("band_style") or "hatch",
                             band_color_mode=st.get("band_color") or ci["defaults"].get("band_color") or "spine",
                             divider=bool(st["band_divider"] if "band_divider" in st else ci["defaults"].get("band_divider", False)))
    b = io.BytesIO()
    im.save(b, "JPEG", quality=85)
    return b.getvalue()


def bot_assemble(tid: str) -> dict:
    """Сшить обложку из слотов задания боту - только в конце, по правилам обложек: сторона = страница из сборки
    (+ поправка side_extra_mm), корешок по числу листов/плотности, текст корешка из слота «текст». Без печати.
    Каждая сшивка - новый файл (прежние не перезаписываются)."""
    from . import bottasks
    from .cover_sheet import render_cover
    t = bottasks.load(CFG["out"], tid)
    name = t["item"]["name"]
    sl = t.get("slots") or {}
    ci = cover_info(name)
    if t.get("spine_mm") not in (None, ""):
        ci = {**ci, "spine_mm_calc": ci["spine_mm"], "spine_mm": float(t["spine_mm"])}
    st = ci["settings"]
    fp = lambda k: Path(sl[k]["file"]) if (sl.get(k) or {}).get("filled") and sl[k].get("file") and Path(sl[k]["file"]).is_file() else None
    front = fp("front") or _cover_src(name, st.get("front"))
    back = fp("back") or _cover_src(name, st.get("back"))
    spine = fp("spine")
    missing = [k for k in ("front", "back", "spine") if (sl.get(k) or {}).get("needed") and not (sl.get(k) or {}).get("filled")]
    pg = _cover_panel_geom(cover_page_size(name), st, ci["defaults"])
    txt = (sl.get("title_text") or {}).get("text") if (sl.get("title_text") or {}).get("filled") else None
    img, info = render_cover(front, spine, back, ci["spine_mm"], st.get("title") or t["item"].get("title") or "", st.get("number") or "",
                             float(st.get("margin_mm") or ci["defaults"].get("margin_mm", 5)), bool(st.get("fold_marks", True)),
                             rtl=ci["reading"]["direction"] == "rtl",
                             spine_text_min_mm=float(ci["defaults"].get("spine_text_min_mm", 2.0)),
                             spine_style="design", spine_inset=spine, spine_dark=bool(st.get("spine_dark", True)),  # t330: файл слота - не текст на корешок
                             page_h_px=(pg or {}).get("h_px"), page_w_px=(pg or {}).get("w_px"), page_front_w_px=(pg or {}).get("front_w_px"), page_back_w_px=(pg or {}).get("back_w_px"), panel_fit=(pg or {}).get("panel_fit") or ci["defaults"].get("panel_fit") or "band", band_style=st.get("band_style") or ci["defaults"].get("band_style") or "hatch", band_color=st.get("band_color") or ci["defaults"].get("band_color") or "spine", band_divider=bool(st["band_divider"] if "band_divider" in st else ci["defaults"].get("band_divider", False)),
                             spine_text=txt if txt else ("" if (sl.get("title_text") or {}).get("text") == "" else spine_label(st)),
                             text_span_mm=_panel_h_mm(st, ci["defaults"]))  # t249
    info["page"] = pg
    od = CFG["out"] / "_bot_assembled" / tid
    od.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    png, prev = od / f"cover_{stamp}.png", od / f"cover_{stamp}_preview.jpg"
    img.save(png, dpi=(300, 300))
    img.resize((img.width // 4, img.height // 4)).save(prev, quality=88)
    rel = od.relative_to(CFG["out"]).as_posix()
    t["assembled"] = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "png": str(png), "preview": "/files/" + quote(rel) + "/" + prev.name,
                      "info": {k: info.get(k) for k in ("spine_mm", "panel_mm", "outer_mm", "rtl")}, "page": pg,
                      "missing": missing, "used": {"front": str(front) if front else None, "back": str(back) if back else None,
                                                   "spine": str(spine) if spine else "дизайн по умолчанию"}}
    bottasks.save(CFG["out"], t)
    return {"ok": True, "assembled": t["assembled"], "task": bottasks.view(t)}


def _panel_h_mm(st, dfl) -> float | None:
    """Высота стороны для надписи корешка. Пусто и 0 — не задана, надпись как раньше."""
    for src in (st, dfl):
        v = (src or {}).get("panel_h_mm")
        if v in (None, "", 0, 0.0):
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if f > 0:
            return f
    return None


def _case_face_folds(st, dfl) -> bool:
    """Пунктир загиба/шарнира на лицевой крышке. Нет ключа у главы — берётся глобальная настройка, по умолчанию выкл."""
    if st is not None and "case_face_folds" in st and st.get("case_face_folds") not in (None, ""):
        return bool(st.get("case_face_folds"))
    return bool((dfl or {}).get("case_face_folds", False))


def _case_block_mm(pg, front, st, dfl):
    """Формат книги для политурки: ширина лица и оборота и высота из сборки, иначе из настроек сторон."""
    if pg and pg.get("front_mm") and pg.get("back_mm") and pg.get("side_mm") and pg["side_mm"][1]:
        return float(pg["front_mm"]), float(pg["back_mm"]), float(pg["side_mm"][1])
    fw = st.get("panel_front_w_mm")
    if fw in (None, ""):
        fw = dfl.get("panel_front_w_mm", 140)
    bw = st.get("panel_back_w_mm")
    if bw in (None, ""):
        bw = dfl.get("panel_back_w_mm", fw)
    fw, bw = float(fw or 140), float(bw or fw or 140)
    if fw <= 0:
        fw = float((pg or {}).get("w_mm") or 140)
    if bw <= 0:
        bw = float((pg or {}).get("w_mm") or fw)
    if pg and pg.get("h_px"):
        h = pg["h_px"] * 25.4 / 300
    elif front:
        from PIL import Image
        with Image.open(front) as im:
            h = fw * im.height / max(1, im.width)
    else:
        h = fw * 1.45
    return fw, bw, float(h)


def _cover_build_case(name, ci, st, front, back, rtl, pg, style, inset) -> dict:
    """Два листа под картон + PDF. Обычный cover_sheet.render_cover не вызывается."""
    from PIL import Image
    from .cover_case import geometry, opts_from_settings, prepare_panels, render, write_pdf
    from .layout import DPI
    opts = opts_from_settings(st)
    fw, bw, bh = _case_block_mm(pg, front, st, ci["defaults"])
    g = geometry(fw, bw, bh, ci["spine_mm"], rtl=rtl, **opts)
    span = _panel_h_mm(st, ci["defaults"])
    if span:
        g["trim_y_mm"] = g["turn_mm"] + float(opts.get("kant_mm") or 0) + span
    face_folds = _case_face_folds(st, ci["defaults"])
    dpi = int(DPI)
    front_im = Image.open(front) if front else None
    back_im = Image.open(back) if back else None
    try:
        f_im, b_im, s_im, smeta = prepare_panels(
            front_im, back_im, g, dpi,
            spine_text=spine_label(st), spine_dark=bool(st.get("spine_dark", True)),
            spine_inset=inset,
            spine_font_min_mm=float(ci["defaults"].get("spine_font_min_mm", 1.1)),
            spine_inset_min_mm=float(ci["defaults"].get("spine_inset_min_mm", 6.0)),
            seed=(st.get("title") or "") + (st.get("number") or ""),
            band_style=st.get("band_style") or ci["defaults"].get("band_style") or "hatch",
            band_color=st.get("band_color") or ci["defaults"].get("band_color") or "spine",
            band_divider=bool(st["band_divider"] if "band_divider" in st else ci["defaults"].get("band_divider", False)),
            rtl=rtl, bg_art=front_im if style == "front" else None,
            text_span_mm=span, text_origin_mm=float(opts.get("kant_mm") or 0))
        out = render(f_im, b_im, s_im, g, dpi=dpi, marks=True, face_folds=face_folds)
    finally:
        for im in (front_im, back_im):
            if im is not None:
                im.close()
    od = _cover_dir(name)
    od.mkdir(parents=True, exist_ok=True)
    v = str(int(time.time()))
    rel = od.relative_to(CFG["out"]).as_posix()
    urls, prevs = [], []
    for i, im in enumerate(out["sheets"], 1):
        im.save(od / f"cover_case_{i}.png", dpi=(dpi, dpi))
        im.resize((max(1, im.width // 4), max(1, im.height // 4))).save(od / f"cover_case_{i}_preview.jpg", quality=85)
        urls.append("/files/" + quote(rel) + f"/cover_case_{i}.png?v=" + v)
        prevs.append("/files/" + quote(rel) + f"/cover_case_{i}_preview.jpg?v=" + v)
    write_pdf(od / "cover_case.pdf", out["sheets"], g)
    sheets_info = [{"n": s["n"], "role": s["role"], "label": s["label"],
                    "piece_mm": [round(s["piece_w"], 1), round(s["piece_h"], 1)]} for s in g["sheets"]]
    info = {"mode": "case", "rtl": bool(rtl), "spine_mm": g["spine_mm"], "cut_mm": g["cut"], "board": g["board"],
            "warnings": g["warnings"], "sheet": g["sheet_format"], "flap_style": g["flap_style"], "split": g["split"],
            "overlap_mm": round(g["overlap"]["x1"] - g["overlap"]["x0"], 2), "spine": smeta, "sheets": sheets_info,
            "block_mm": {"front": round(fw, 2), "back": round(bw, 2), "h": round(bh, 2)}, "dpi": dpi,
            "kant_mm": g["kant_mm"], "hinge_mm": g["hinge_mm"], "turn_mm": g["turn_mm"]}
    return {**ci, "mode": "case", "info": info, "case": info,
            "preview": prevs[0], "preview2": prevs[1], "png": urls[0], "png2": urls[1],
            "pdf": "/files/" + quote(rel) + "/cover_case.pdf?v=" + v, "inner": None}


def _cover_print_case(name: str, b: dict) -> dict:
    """Два листа внешней развёртки. A4 уходит в тот же print_sheets, что и обложка целиком."""
    from .printing import opts_from as print_opts_from, print_sheets
    side = b.get("side") or "outer"
    if side == "inner":
        raise ValueError("в режиме «на двух листах» печатается внешняя развёртка; внутренняя сторона — в режиме «целиком»")
    real = not bool(b.get("dry_run", True))
    if real and b.get("confirm") is not True:
        raise ValueError("нужно подтверждение печати (confirm)")
    dry = not real or CFG["force_dry"]
    built = cover_build(name, b.get("imposition"))
    case = built.get("case") or {}
    fmt = case.get("sheet") or {}
    sheet_name = fmt.get("name") or "A4"
    warns = " ".join(w.get("text") or "" for w in case.get("warnings") or [])
    instruction = ("Два листа: лист 1 — лицо и корешок, лист 2 — оборот. "
                   "Вырежьте по сплошной, совместите кресты и склейте клапан под соседний лист. " + warns).strip()
    popts = print_opts_from({"quality": b.get("quality"), "mono": b.get("mono")})
    base = {"side": "outer", "dry_run": dry, "sheets": 2, "mode": "case", "has_inner": False,
            "quality": popts["quality"], "color": "mono" if popts["mono"] else "color",
            "preview": built.get("preview"), "preview2": built.get("preview2"), "pdf": built.get("pdf"),
            "warnings": case.get("warnings") or [], "rotate180": False}
    if sheet_name != "A4":
        if not dry:
            raise ValueError(
                f"Печать из панели идёт на A4, как обложка целиком. Сейчас выбран {sheet_name}: откройте PDF и печатайте его форматом листа.")
        return {**base, "dry_run": True, "plan": {"sheets": 2, "paper": sheet_name, "dry_run": True},
                "instruction": instruction + f" Формат {sheet_name} на принтер A4 не отправлялся — печатайте PDF."}
    od = _cover_dir(name)
    pngs = [od / "cover_case_1.png", od / "cover_case_2.png"]
    _prn = pick_printer(b)
    with LOCK:
        plan = print_sheets(pngs, printer=_prn, dry_run=dry, title=f"{name} обложка (картон, 2 листа)",
                            quality=popts["quality"], mono=popts["mono"])
    if plan.get("sent"):
        try:
            session_cover(name, True, "print case")
        except Exception as e:
            print("[session] cover:", e, flush=True)
    print("[print] cover case", "DRY-RUN" if dry else "SENT", plan.get("command"), flush=True)
    return {**base, "plan": plan, "instruction": instruction}


def cover_build(name: str, imposition: str | None = None) -> dict:
    from .cover_sheet import render_cover, render_inner
    ci = cover_info(name, imposition)
    st = ci["settings"]
    front = _cover_src(name, st.get("front"))
    sp = st.get("spine") or "plain"
    style = "front" if sp == "front" else "design"
    spine = front if sp == "front" else None
    inset = "gen" if sp == "auto" else (None if sp in ("plain", "front") else _cover_src(name, sp))
    back = _cover_src(name, st.get("back"))
    rtl = ci["reading"]["direction"] == "rtl"
    pg = _cover_panel_geom(cover_page_size(name, imposition), st, ci["defaults"])
    if (st.get("cover_mode") or "whole") == "case":
        return _cover_build_case(name, ci, st, front, back, rtl, pg, style, inset)
    img, info = render_cover(front, spine, back, ci["spine_mm"], st.get("title") or "", st.get("number") or "",
                             float(st.get("margin_mm") or 5), bool(st.get("fold_marks", True)), rtl=rtl,
                             spine_text_min_mm=float(ci["defaults"].get("spine_text_min_mm", 2.0)),
                             spine_style=style, spine_inset=inset, spine_dark=bool(st.get("spine_dark", True)),
                             page_h_px=(pg or {}).get("h_px"), page_w_px=(pg or {}).get("w_px"), page_front_w_px=(pg or {}).get("front_w_px"), page_back_w_px=(pg or {}).get("back_w_px"), panel_fit=(pg or {}).get("panel_fit") or ci["defaults"].get("panel_fit") or "band", band_style=st.get("band_style") or ci["defaults"].get("band_style") or "hatch", band_color=st.get("band_color") or ci["defaults"].get("band_color") or "spine", band_divider=bool(st["band_divider"] if "band_divider" in st else ci["defaults"].get("band_divider", False)), spine_text=spine_label(st),
                             text_span_mm=_panel_h_mm(st, ci["defaults"]))
    info["page"] = pg
    od = _cover_dir(name)
    od.mkdir(parents=True, exist_ok=True)
    img.save(od / "cover_sheet.png", dpi=(300, 300))
    img.resize((img.width // 4, img.height // 4)).save(od / "cover_preview.jpg", quality=88)
    rel = od.relative_to(CFG["out"]).as_posix()
    v = str(int(time.time()))
    res = {**ci, "info": info, "png": "/files/" + quote(rel) + "/cover_sheet.png?v=" + v,
           "preview": "/files/" + quote(rel) + "/cover_preview.jpg?v=" + v, "inner": None}
    marks = st.get("inner") == "marks"
    inner = _cover_src(name, st.get("inner")) if st.get("inner") and not marks else None
    for f in ("cover_inner.png", "cover_inner_preview.jpg"):
        if not inner and (od / f).is_file():
            (od / f).rename(od / f"{f}.old{int(time.time())}")  # белая сторона - старый оборот не печатаем (не удаляем)
    if inner or marks:
        from .cover_sheet import render_inner_marks
        glue = st.get("glue_mm")
        glue = float(glue if glue not in (None, "") else ci["defaults"].get("glue_mm", 5.0))
        im2, i2 = render_inner_marks(info, glue) if marks else render_inner(info, inner)
        im2.save(od / "cover_inner.png", dpi=(300, 300))
        im2.resize((im2.width // 4, im2.height // 4)).save(od / "cover_inner_preview.jpg", quality=88)
        res["inner"] = {**i2, "png": "/files/" + quote(rel) + "/cover_inner.png?v=" + v,
                        "preview": "/files/" + quote(rel) + "/cover_inner_preview.jpg?v=" + v}
    return res


def cover_print(name: str, b: dict) -> dict:
    """Печать обложки: side=outer (внешняя) | inner (оборот, ручной дуплекс). По умолчанию пробный прогон;
    реальная печать только с confirm=true и dry_run=false (и если сервер не в --print-dry-run).
    Режим «на двух листах» печатает внешнюю развёртку двумя листами тем же print_sheets."""
    if (cover_settings(name).get("cover_mode") or "whole") == "case":
        return _cover_print_case(name, b)
    from . import duplex
    from .printing import print_sheets, opts_from as print_opts_from
    side = b.get("side") or "outer"
    if side not in ("outer", "inner"):
        raise ValueError("side: outer|inner")
    real = not bool(b.get("dry_run", True))
    if real and b.get("confirm") is not True:
        raise ValueError("нужно подтверждение печати (confirm)")
    dry = not real or CFG["force_dry"]
    popts = print_opts_from({"quality": b.get("quality"), "mono": b.get("mono")})
    built = cover_build(name, b.get("imposition"))  # печатаем всегда то, что сейчас в настройках
    od = _cover_dir(name)
    has_inner = bool(built.get("inner"))
    if side == "inner" and not has_inner:
        raise ValueError("внутренняя сторона белая - печатать нечего (односторонняя печать)")
    st = duplex.effective_settings(b.get("printer") or find_printer_name())
    rotate = side == "inner" and bool(st.get("back_rotate"))  # лист альбомный: как обороты альбомных листов
    png = od / ("cover_inner.png" if side == "inner" else "cover_sheet.png")
    _prn = pick_printer(b)
    with LOCK:
        plan = print_sheets([png], printer=_prn, dry_run=dry, title=f"{name} обложка ({'внутр.' if side == 'inner' else 'внешн.'})",
                            rotate180=rotate, quality=popts["quality"], mono=popts["mono"], back=side == "inner")
    if plan.get("sent"):
        try:
            session_cover(name, True, "print " + side)
        except Exception as e:
            print("[session] cover:", e, flush=True)
    print("[print] cover", side, "DRY-RUN" if dry else "SENT", plan.get("command"), flush=True)
    res = {"side": side, "dry_run": dry, "plan": plan, "quality": popts["quality"], "color": "mono" if popts["mono"] else "color",
           "has_inner": has_inner, "rotate180": rotate, "preview": built["preview"],
           "inner_preview": (built.get("inner") or {}).get("preview")}
    if side == "outer" and has_inner:
        res["next"] = "inner"
        res["instruction"] = ("Когда внешняя сторона напечатается, вставьте этот же лист для оборота: "
                              + duplex.instruction(st, 1))
    elif side == "outer":
        res["instruction"] = "Внутренняя сторона белая - лист печатается с одной стороны."
    else:
        res["instruction"] = "Оборот напечатан с учётом калибровки (back_offset_mm" + (", поворот 180°" if rotate else "") + ")."
    return res


def _cfg_layout_imposition() -> str:
    """config.json layout.imposition: normal | cut - раскладка по умолчанию, если панель не передала."""
    try:
        v = (json.loads((Path(__file__).parent / "config.json").read_text(encoding="utf-8-sig")).get("layout") or {}).get("imposition")
        return v if v in ("normal", "cut", "saddle", "fuji") else "normal"
    except Exception:
        return "normal"


def new_job(kind: str) -> tuple[str, dict]:
    jid = uuid.uuid4().hex[:8]
    job = {"id": jid, "kind": kind, "state": "running", "stage": "queued", "done": 0, "total": 0,
           "log": [], "result": None, "started": time.time()}
    JOBS[jid] = job
    return jid, job


def _progress(job):
    def f(stage, done, total):
        # stage остаётся короткой строкой (pipeline / cloud / queued): /api/busy читает её как раньше.
        job.update(stage=stage, done=done, total=total, paused=bool(job.get("pause")))
    f.threads = lambda lst: job.update(threads=lst)  # прогресс каждого потока (layout.threads > 1)
    f.stages = lambda rows: job.update(stages=list(rows or []), paused=bool(job.get("pause")))
    return f


# Очередь обработки. Загрузки идут своей очередью (tasks.py) и эту не ждут.
# Видеокарта, процессор и лёгкая работа — разные полосы: они идут одновременно,
# если это разные тайтлы. В одном тайтле задания остаются друг за другом.
# Внутри полосы — по одному: два апскейла или две сборки листов не стартуют вместе.
# Облачная обработка — отдельная полоса: пока задание считается, следующие из очереди
# уже создаются в сервисе (не больше cloud_parallel, по умолчанию 2 при 8 GPU).
# Раскладка — всегда полоса процессора, даже если страницы ещё не в кеше:
# она стартует рядом с чужой обработкой. Движок видеокарты один (upscale.ENGINE_LOCK):
# второй запуск ждёт конца текущего прогона, а не всей чужой очереди.
PROC_WAIT: list = []
PROC_RUN: set = set()
PROC_CV = threading.Condition()


def _scope_keys(names, projects) -> list:
    """Ключ очереди тайтла: один проект (с учётом склейки проектов) ждёт сам себя."""
    lib = None
    try:
        lib = library.load(CFG["out"])
    except Exception:  # noqa: BLE001
        lib = None
    out = []
    for n in names or []:
        pid = _proj_of_item(lib, n) if lib else None
        out.append(pid or ("ch:" + str(n)))
    for p in projects or []:
        fp = _final_proj(lib, p) if lib else None
        out.append(fp or ("pr:" + str(p)))
    seen = []
    for k in out:
        if k and k not in seen:
            seen.append(k)
    return seen


def _is_cloud_job(job) -> bool:
    """Задание обработки, которое считает manga-pipeline-api, а не местную видеокарту."""
    return (job or {}).get("kind") == "process" and (job or {}).get("backend") == "cloud"


def _cloud_limit() -> int:
    try:
        from .cloud_pipeline import cloud_parallel
        return cloud_parallel()
    except Exception:  # noqa: BLE001
        return 2


def _resources_for(job) -> list:
    kind = job.get("kind")
    if _is_cloud_job(job):
        return ["cloud"]
    if kind in ("upscale", "process"):
        return ["gpu"]
    # Раскладка не занимает полосу видеокарты. Необработанные страницы она досчитает
    # сама, а realesrgan в этот момент сериализует ENGINE_LOCK.
    if kind in ("layout", "build", "pipeline", "rebuild", "merge"):
        return ["cpu"]
    return ["light"]


def _prepare_job(job) -> None:
    if not job.get("resources"):
        job["resources"] = _resources_for(job)
    if job.get("scope") is None:
        job["scope"] = _scope_keys(job.get("names") or [], job.get("projects") or [])
    job["lane"] = "processing"


def _scope_waiting(job_id) -> bool:
    """Впереди в том же тайтле ещё есть задание (идёт или ждёт).

    Два облачных задания одного тайтла друг друга не держат: их страницы разные,
    а пауза между ними гасит GPU. Локальная обработка по-прежнему ждёт свой тайтл.
    """
    me = JOBS.get(job_id) or {}
    scope = set(me.get("scope") or [])
    if not scope:
        return False
    me_cloud = _is_cloud_job(me)
    for jid in PROC_WAIT:
        if jid == job_id:
            return False
        other = JOBS.get(jid) or {}
        if other.get("cancel"):
            continue
        if not (scope & set(other.get("scope") or [])):
            continue
        if me_cloud and _is_cloud_job(other):
            continue
        return True
    return False


def _lane_blocked(job_id) -> bool:
    """Полоса занята, либо в этом тайтле раньше стоит другое задание, либо впереди своя полоса."""
    job = JOBS.get(job_id) or {}
    if job.get("cancel"):
        return False
    need = set(job.get("resources") or ["cpu"])
    busy = set()
    cloud_running = 0
    for jid in PROC_RUN:
        res = set((JOBS.get(jid) or {}).get("resources") or [])
        busy |= res
        if "cloud" in res:
            cloud_running += 1
    if "cloud" in need:
        if cloud_running >= _cloud_limit():
            return True
        need = need - {"cloud"}
    if need & busy:
        return True
    if _scope_waiting(job_id):
        return True
    for jid in PROC_WAIT:
        if jid == job_id:
            break
        other = JOBS.get(jid) or {}
        if other.get("cancel") or jid in PROC_RUN:
            continue
        other_res = set(other.get("resources") or [])
        if "cloud" in (job.get("resources") or []) and "cloud" in other_res:
            return True  # очередь облака сохраняет порядок, лимит проверяется выше
        if need & other_res:
            # Раньше встали в ту же полосу. Пропускаем только если их держит свой тайтл,
            # а эта полоса уже свободна — иначе сборка другого тайтла не обгонит чужой апскейл.
            if not _scope_waiting(jid):
                return True
    return False


def proc_position(job) -> int | None:
    jid = job.get("id")
    if job.get("stage") != "queued":
        return None
    try:
        wait = list(PROC_WAIT)
    except RuntimeError:
        return None
    if jid not in wait:
        return None
    n = 0
    for other_id in wait:
        if other_id == jid:
            break
        other = JOBS.get(other_id) or {}
        if other.get("state") == "running" and not other.get("cancel"):
            n += 1
    return n + 1


def run_job(job, fn):
    _prepare_job(job)
    with PROC_CV:
        PROC_WAIT.append(job["id"])
    def work():
        try:
            with PROC_CV:
                while not job.get("cancel") and _lane_blocked(job["id"]):
                    PROC_CV.wait(1.0)
                if job.get("cancel"):
                    raise RuntimeError("отменено в очереди обработки")
                PROC_RUN.add(job["id"])
            job["stage"] = "start"
            job["started"] = time.time()
            if job.get("nolock"):  # t306: долгий апскейл не держит общий LOCK (остальное API работает)
                job["result"] = fn()
            else:
                with LOCK:
                    job["result"] = fn()
        except AuthRequired as e:
            job["result"] = {"ok": False, "error": "auth_required", "message": str(e), "auth": e.info()}
        except Exception as e:
            if getattr(e, "offer_local", False):
                job["result"] = {"ok": False, "error": "cloud", "message": str(e), "offer_local": True}
            else:
                traceback.print_exc()
                job["result"] = {"ok": False, "error": "error", "message": f"{type(e).__name__}: {e}"}
        finally:
            with PROC_CV:
                PROC_RUN.discard(job["id"])
                if job["id"] in PROC_WAIT:
                    PROC_WAIT.remove(job["id"])
                PROC_CV.notify_all()
        job["stage"] = "done"
        job["state"] = "done"
    threading.Thread(target=work, daemon=True).start()


# ---------- очередь: исполнители ----------
def run_title(url: str, body: dict) -> tuple[str, str | None]:
    """Подпись задачи загрузки по ссылке + проект (если ссылка уже известна библиотеке)."""
    lib = library.load(CFG["out"])
    pid = None
    try:
        from .run import parse_link
        r = parse_link(url)
        pid = library.find_project_by_url(lib, r.get("title_url") or url)
        body = dict(body)
        if r.get("kind") == "chapter":  # ссылка на главу: том/глава из ссылки
            body.setdefault("volume", r.get("volume"))
            body.setdefault("chapter", r.get("chapter"))
    except Exception:  # noqa: BLE001
        pid = library.find_project_by_url(lib, url)
    name = lib["projects"][pid]["title"] if pid else urlparse(url).netloc.replace("www.", "")
    bits = [name]
    if str(body.get("volume") or "").strip():
        bits.append(f"том {body['volume']}")
    if str(body.get("chapter") or "").strip():
        bits.append(f"гл. {body['chapter']}")
    return " · ".join(bits), pid


def exec_download(t: dict, progress, chapter_progress, log) -> dict:
    p = t["params"]
    o = opts_from(p)
    if t.get("sub") == "update":
        from . import update as upd
        vols = [str(v) for v in p["volumes"]] if p.get("volumes") is not None else None
        # Панель: «Обновить» только докачивает. Склейки и A4 не собираются (assemble=False).
        res = upd.execute(p["project"], vols, CFG["input"], CFG["out"], o, log=log, progress=progress,
                          chapter_progress=chapter_progress, assemble=False)
        if t.get("print_after"):
            log("скачивание не собирает листы — печать после загрузки не подготовится, раскладка отдельно")
        return res
    from .run import run_url
    # build=False: очередь скачивания не вызывает раскладку и не гоняет конвейер внутри сборки.
    # merge_volume из старых записей queue.json игнорируется — склейка остаётся отдельной кнопкой.
    return run_url(p["url"], rtl=o.rtl, reading=o.reading, size=o.size, book_format=o.book_format, marks=o.marks, chapter=p.get("chapter") or None,
                   volume=str(p.get("volume") or "").strip() or None, merge_volume=False, build=False,
                   margin_mm=o.margin_mm, spreads_alone=o.spreads_alone, page_numbers=o.page_numbers, side_marks=o.side_marks, cover=o.cover, cover_style=o.cover_style,
                   cover_page=o.cover_page, input_root=CFG["input"], out_root=CFG["out"], request_adapter=True,
                   log=log, progress=progress, chapter_progress=chapter_progress)


def item_title(lib: dict, name: str) -> str:
    if name in lib["bundles"]:
        return lib["bundles"][name].get("title") or name
    c = lib["chapters"].get(name) or {}
    pr = lib["projects"].get(c.get("project"), {})
    return f"{pr.get('title', '')} · {c.get('title') or name}".strip(" ·")


def items_after(t: dict, res: dict) -> list:
    """После загрузки: что собрано и может пойти в печать (только для «ждёт подтверждения»)."""
    lib = library.load(CFG["out"])
    names = [b["id"] for b in res.get("bundles") or []]
    if not names:
        names = [c["chapter"] for c in res.get("chapters") or [] if c.get("sheets")]
        names += [e["folder"] for e in res.get("downloaded") or [] if e.get("folder")]
    out = []
    for n in dict.fromkeys(names):
        man = _read_json(CFG["out"] / n / "manifest.json")
        if man:
            out.append({"name": n, "title": item_title(lib, n), "sheets": None, "count": man["sheets"],
                        "contact": "/files/" + quote(n) + "/" + quote(man["contact"]) if man.get("contact") else None})
    return out


def forbid_title_sheet(man: dict) -> None:
    """t303: в печать идёт ровно то, что в превью. В сборке с автообложкой/титульным листом (старые сборки основной
    папки, cover=first|separate) титульный лист попал бы на бумагу, хотя в превью (рабочая раскладка) его нет."""
    if man.get("cover") or (man.get("options") or {}).get("cover") not in (None, "none"):
        raise ValueError("в этой сборке есть автообложка/титульный лист, которого нет в превью (старая сборка). "
                         "Откройте главу и пересоберите раскладку - печатается только то, что в превью")


def resolve_sheets(name: str, sheets) -> tuple[dict, list[int]]:
    man = _read_json(CFG["out"] / name / "manifest.json")
    if not man:
        raise ValueError("сначала соберите главу/склейку")
    forbid_title_sheet(man)
    if isinstance(sheets, str):
        from .send import parse_sheets
        sheets = parse_sheets(sheets, man["sheets"]) if sheets.strip() else None
    sel = sorted({int(x) for x in sheets}) if sheets else [s["index"] for s in man["sheet_list"]]
    sel = whole_leaves(sel, man)
    if not sel:
        raise ValueError("не выбрано ни одного листа")
    return man, sel


def whole_leaves(sel, man: dict) -> list[int]:
    """Печать только целыми бумажными листами: сторона i -> лист ⌈i/2⌉ = стороны 2L-1 (лицо) и 2L (оборот).
    Одиночная сторона расширяется до пары (если оборот есть в сборке)."""
    have = {int(s["index"]) for s in man.get("sheet_list") or []} or set(range(1, int(man.get("sheets") or 0) + 1))
    out = set()
    for i in {int(x) for x in sel}:
        if i in have:
            L = (i + 1) // 2
            out.update(x for x in (2 * L - 1, 2 * L) if x in have)
    return sorted(out)


def printer_check(printer: str | None = None) -> dict:
    """Единая проверка принтера. Smoke подменяет её, чтобы dry-прогон не зависел от «offline»."""
    from .printing import printer_status
    return printer_status(printer)


def tetrad_title(title, tm) -> str:
    """Название печати для плашки/очереди: с номером тетради (t347)."""
    return f"{title} — Тетр. {tm['t']}/{tm['n']}" if tm else title


def tetrad_view(name: str, dname: str, man: dict, dry: bool):
    """t347: тетради раскладки под сшивание + состояние захода печати по тетрадям. None - не сшивание/нет тетрадей."""
    from . import duplex, tetrads
    lp = leaves_plan(name, dname, man)
    its = [it for it in lp["items"] if it.get("sig")]
    if lp.get("imposition") not in ("saddle", "fuji") or not its:
        return None
    by: dict[int, dict] = {}
    for it in its:
        tt = by.setdefault(it["sig"]["t"], {"t": it["sig"]["t"], "leaves": [], "sheets": [], "pages": set(), "paste": False})
        if it["sig"].get("paste"):
            tt["paste"] = True
        tt["leaves"].append(it["leaf"])
        for sd in (it.get("face"), it.get("back")):
            if sd:
                tt["sheets"].append(sd["index"])
                tt["pages"].update(p for p in sd.get("pages") or [] if p)
    tets = [by[k] for k in sorted(by)]
    S = max(it["sig"]["n"] for it in its)
    act = {r["id"] for r in duplex.active_pending(CFG["out"])}
    key = tetrads.run_key(dname, dry)
    run = tetrads.get(CFG["out"], key, tetrads.sig_of(man, lp["leaves"], S), len(tets), act)
    for tt in tets:
        v = run["tetrads"].get(str(tt["t"])) or {}
        tt["pages"] = sorted(tt["pages"])
        tt["state"] = v.get("state", "none")
        tt["front_at"], tt["back_at"], tt["job_id"] = v.get("front_at"), v.get("back_at"), v.get("job_id")
        tt["dry"] = bool(v.get("dry"))
    return {"ok": True, "dry": bool(dry), "key": key, "sig": run["sig"], "total": len(tets), "per": S, "leaves": lp["leaves"],
            "tetrads": tets, "next": tetrads.next_undone(run),
            "run": {"state": run["state"], "current": run.get("current"), "last_done": run.get("last_done"),
                    "updated_at": run.get("updated_at"), "log": (run.get("log") or [])[-6:]}}


def tetrad_close(rec: dict, result: str) -> dict:
    """t347: обороты тетради напечатаны/отменены -> отметка в заходе и данные для окна «остановиться / следующая»."""
    tm = rec.get("tetrad")
    if not tm:
        return {}
    from . import tetrads
    run = tetrads.finish(CFG["out"], tm["key"], tm["t"], rec["id"], result)
    if not run:
        return {}
    return {"tetrad_done": {"t": tm["t"], "n": tm["n"], "result": result, "title": rec.get("title"), "chapter": tm.get("chapter"),
                            "layout_key": tm.get("layout_key"), "dry_run": bool(rec.get("dry_run")), "run_state": run["state"],
                            "next": tetrads.next_undone(run) if result == "done" else None}}


def print_queue_clear() -> dict:
    """t355: «Очистить очередь» в плашке печати: сброс ВНУТРЕННЕЙ очереди панели. Принтер и спулер Windows не трогаются
    (ни win32print, ни опрос принтера) - работает при недоступном принтере. Задания помечаются cancelled (история),
    ждущие переворота дуплексы -> cancelled, заходы «по тетрадям» прерываются. Ничего не удаляется; состояние до сброса
    сначала пишется в print_out/_queue_backups/queue-<время>.json (не вышло записать - очередь не трогаем)."""
    from . import duplex, printjobs, tetrads
    out = Path(CFG["out"])
    pend = duplex.active_pending(out)
    try:
        runs = json.loads(tetrads._path(out).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        runs = None
    snap = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "jobs": printjobs.active_views(), "pending_duplex": pend,
            "duplex_current": duplex.current_id(out), "tetrad_runs": runs, "note": "состояние перед «Очистить очередь» (t355)"}
    bdir = out.parent / "_queue_backups"
    bdir.mkdir(parents=True, exist_ok=True)
    bf = bdir / f"queue-{time.strftime('%Y%m%d-%H%M%S')}.json"
    k = 1
    while bf.exists():
        bf = bdir / f"queue-{time.strftime('%Y%m%d-%H%M%S')}-{k}.json"
        k += 1
    bf.write_text(json.dumps(snap, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    why = "очередь очищена кнопкой в панели"
    jobs = printjobs.clear_active(why)
    done = []
    n_close = 0
    for rec in pend:
        try:
            duplex.finish_pending(out, rec["id"], "cancelled")
            if tetrad_close(rec, "cancelled"):
                n_close += 1
            done.append(rec.get("title") or rec["id"])
        except (KeyError, ValueError):
            pass
    n_run = n_close + tetrads.abort_all(out, why)
    duplex.set_current(None)
    print(f"[queue-clear] заданий: {len(jobs)}, ждущих переворота: {len(done)}, заходов по тетрадям: {n_run}; бэкап {bf}", flush=True)
    return {"jobs": len(jobs), "job_titles": [j.get("title") for j in jobs], "pending": len(done), "pending_titles": done,
            "tetrad_runs": n_run, "backup": str(bf)}


def pending_view(rec: dict) -> dict:
    """Сводка незавершённой ручной двусторонней печати (хранится на сервере, print_out/.../pending): где остановились."""
    fc, ch = rec.get("front_chunk") or {}, rec.get("chunk") or {}
    fronts = rec.get("fronts") or rec.get("front_sheets") or []
    if fc and not fc.get("done"):
        stage, nxt, tot = "front_paused", int(fc.get("next") or 0) + 1, len(fronts)
        label = f"лицевая на паузе: отправлены листы {', '.join(map(str, fc.get('sent') or [])) or '-'} из {tot}"
    elif ch and ch.get("sent"):
        stage, nxt, tot = "back_paused", int(ch.get("next") or 0) + 1, len(rec.get("backs") or [])
        label = f"оборот на паузе: отправлены листы {', '.join(map(str, ch.get('sent') or []))} из {tot}"
    else:
        stage, nxt, tot = "flip", 1, len(rec.get("backs") or [])
        label = "лицевая напечатана — ждёт переворота, оборот не начат"
    from . import duplex
    st = duplex.is_stale(CFG["out"], rec)
    return {"id": rec["id"], "name": rec["name"], "title": rec.get("title"), "stage": stage, "next": nxt, "total": tot,
            "label": label, "dry_run": bool(rec.get("dry_run")), "created_at": rec.get("created_at"),
            "front_reprints": rec.get("front_reprints") or [], "fronts": fronts,
            "paper": rec.get("paper"), "n_backs": len(rec.get("backs") or []),
            "tetrad": ({"t": rec["tetrad"]["t"], "n": rec["tetrad"]["n"]} if rec.get("tetrad") else None),
            "stale": st, "stale_reason": duplex.stale_reason(rec) if st else ""}


def descreen_print_gate(man: dict, want_ds: bool):
    """Сверка галочки «Сглаживать скринтоны» со сборкой перед /api/print.

    Старый путь (pipeline.active_preset is None): как раньше — тело 409, если галочка
    не совпала с manifest.options.descreen.
    Активный пресет конвейера: сверку не делаем, скринтоны — шаг descreen. Если этот шаг
    выключен или его нет, возвращаем мягкий текст; печать не блокируется.

    Возвращает (block, notice): block — тело 409 или None; notice — строка или None.
    """
    from . import pipeline
    name = pipeline.active_preset()
    if not name:
        built_ds = bool((man.get("options") or {}).get("descreen", False))
        if want_ds != built_ds:
            return ({
                "error": ("Включите «Сглаживать скринтоны» и пересоберите главу" if want_ds else "Выключите «Сглаживать скринтоны» и пересоберите главу")
                         + f" (built={built_ds}, want={want_ds})",
                "need_rebuild": True, "descreen": want_ds, "built_descreen": built_ds,
            }, None)
        return None, None
    notice = None
    try:
        preset = pipeline.get_preset(pipeline.load_wip_config(), name)
        on = pipeline.step_on(preset, "descreen")
    except Exception:
        on = False
    if not on:
        notice = ("В активном пресете конвейера шаг «Сглаживание скринтонов» выключен или отсутствует. "
                  "Печать не блокируется.")
    return None, notice


def pending_ack_block(body: dict, dry: bool):
    """t327: запуск НОВОЙ настоящей печати при висящем (ждущем переворота) дуплексе — только с явным ack_pending=true.
    Возвращает (payload, 409) или None. Висящую печать это не возобновляет и не отменяет."""
    if dry or body.get("ack_pending") is True:
        return None
    from . import duplex
    items = [r for r in duplex.pending_ordered(CFG["out"]) if not r.get("dry_run")]
    if not items:
        return None
    lst = [{"id": r["id"], "title": r.get("title"), "created_at": r.get("created_at"), "paper": r.get("paper"),
            "stale": r["stale"], "stale_reason": r["stale_reason"]} for r in items]
    names = "; ".join(f"«{r['title']}» ({r.get('paper')} л., лицо напечатано {r.get('created_at')}" +
                      (f", {r['stale_reason']}" if r["stale"] else ", ждёт переворота") + ")" for r in lst)
    return ({"error": f"Есть недопечатанная двусторонняя печать: {names}. Новая печать её НЕ продолжает и не отменяет; "
                      "убедитесь, что в лотке нет листов от неё. Начать новую печать?",
             "need_ack": "pending_duplex", "pending": lst}, 409)


def pending_for(cur) -> list:
    from . import duplex
    if not cur:
        return []
    return [pending_view(r) for r in duplex.active_pending(CFG["out"])
            if _chapter_of(r["name"]) == cur or r["name"].split("/")[0] == cur]


def track_for(name: str, man: dict, order: list, side: str, title: str, popts: dict, printer, pending_flip=False):
    """Трекер печати (printjobs) для задания панели: глава, сторона, листы по порядку, превью листов."""
    from . import printjobs
    prev = {s["index"]: "/files/" + quote(name) + "/" + quote(s["preview"]) for s in man.get("sheet_list", []) if s.get("preview")}
    return printjobs.begin({"name": name, "title": title or name, "side": side, "sheets": list(order),
                            "previews": [prev.get(i) for i in order], "printer": printer or find_printer_name(),
                            "quality": popts.get("quality"), "color": "mono" if popts.get("mono") else "color",
                            "pending_flip": pending_flip})


def find_printer_name():
    try:
        from .printing import find_printer
        return find_printer()
    except Exception:  # noqa: BLE001
        return None


def portrait_sheet(man: dict) -> bool:
    w, h = (man or {}).get("sheet_px") or (1, 0)
    return h > w


def duplex_print(name: str, sel: list, mode: str, side: str, dry: bool, printer=None, origin: str = "панель",
                 title: str = "", popts: dict | None = None, front_chunk: int = 0, tetrad: dict | None = None) -> dict:
    """Печать с учётом режима: off | auto | manual (side=front — лицевые и запись «ждёт переворота»; back — обороты)."""
    from . import duplex
    from .printing import print_sheets, record_print, opts_from as print_opts_from
    popts = print_opts_from(popts)
    out = CFG["out"] / name
    man = _read_json(out / "manifest.json")
    if not man:
        raise ValueError("сначала соберите главу")
    png_of = {s["index"]: out / s["png"] for s in man["sheet_list"]}
    sel = sorted(i for i in {int(x) for x in sel} if i in png_of)
    if not sel:
        raise ValueError("не выбрано ни одного листа")
    st = duplex.effective_settings(printer)
    res = {"mode": mode, "side": side}
    rotate = False
    if mode == "manual":
        sp = duplex.split(sel, st["back_order"])
        order = sp["fronts"] if side == "front" else sp["backs"]
        # книжный формат (лист A4 книжный, при печати повёрнут на 90°): оборот переворачивают вокруг другой оси
        # листа, поэтому к калибровке альбомных листов добавляется 180° — верх оборота совпадает с верхом лица
        rotate = side == "back" and (bool(st["back_rotate"]) != portrait_sheet(man))
        res.update(paper=sp["paper"], notes=sp["notes"])
    else:
        order = sel
    fch = None  # пауза лицевой: порциями по front_chunk листов (только ручной дуплекс, лицо)
    if mode == "manual" and side == "front" and front_chunk:
        if not 1 <= int(front_chunk) <= 50:
            raise ValueError("Пауза: порция 1..50 листов")
        ftot = len(order)
        fend = min(ftot, int(front_chunk))
        fch = {"n": int(front_chunk), "total": ftot, "sent": list(range(1, fend + 1)), "next": fend,
               "done": fend >= ftot, "log": [{"at": time.strftime("%Y-%m-%d %H:%M:%S"), "from": 1, "to": fend}]}
        order = order[:fend]
    pngs = [png_of[i] if i else None for i in order]
    side_lbl = {"off": "односторонняя", "auto": "двусторонняя (авто)"}.get(mode) or ("лицевые" if side == "front" else "обороты")
    tr = None if dry else track_for(name, man, order, side_lbl, tetrad_title(title, tetrad), popts, printer,
                                    pending_flip=mode == "manual" and side == "front" and (not fch or fch["done"]))
    with LOCK:
        plan = print_sheets(pngs, printer=printer, dry_run=dry, track=tr, title=f"{name.split('/')[1] if name.startswith('_cache/') else name} листы {sel}" + (f" ({side})" if mode == "manual" else "") + (f" порция 1-{fch['next']} из {fch['total']}" if fch and not fch["done"] else ""),
                            rotate180=rotate, duplex_auto=mode == "auto", quality=popts["quality"], mono=popts["mono"],
                            back=mode == "manual" and side == "back")
    plan["sheet_numbers"] = [i for i in order if i]
    plan["order"] = order
    if plan.get("sent"):
        record_print(out, plan)
        session_note(name, plan, "reprint-bad" if origin == "перепечатка плохих" else "print", side if mode == "manual" else mode)  # после лицевых — ◐, после оборотов набор полный — ●
    print("[print]", mode, side, "DRY-RUN" if dry else "SENT", plan["command"], flush=True)
    res["plan"] = plan
    if mode == "manual" and side == "front":
        _pextra = {}
        if tetrad:
            _pextra["tetrad"] = tetrad
        if printer:
            _pextra["printer"] = printer
        res["pending"] = duplex.add_pending(CFG["out"], name, title or name, sp, st, dry, origin, print_opts=popts,
                                            extra=_pextra or None)
        if tetrad:  # t347: тетрадь в состоянии «лицо напечатано, ждёт переворота»
            from . import tetrads
            act = {r["id"] for r in duplex.active_pending(CFG["out"])}
            run = tetrads.get(CFG["out"], tetrad["key"], tetrad["sig"], tetrad["n"], act)
            tetrads.mark_front(CFG["out"], run, tetrad["t"], res["pending"]["id"], dry)
        if not fch:
            res["pending"] = duplex.update_pending(CFG["out"], res["pending"]["id"], fronts=sp["fronts"])
        if fch:
            fch["log"][0]["sent"] = bool(plan.get("sent"))
            res["pending"] = duplex.update_pending(CFG["out"], res["pending"]["id"], fronts=sp["fronts"], front_chunk=fch)
            res["paused"] = not fch["done"]
    return res


# ---------- калибровка принтера (раздел панели «Калибровка принтера») ----------
def calib_defaults() -> dict:
    from .layout import FEED_TEXT_FRONT, FEED_TEXT_BACK
    return {"offset_mm": {"x": 0.0, "y": 0.0}, "back_offset_mm": {"x": 0.0, "y": 0.0}, "back_rotate": False,
            "feed_arrow": True, "feed_arrow_edge": "top", "feed_arrow_dir": "right",
            "feed_arrow_text_front": FEED_TEXT_FRONT, "feed_arrow_text_back": FEED_TEXT_BACK, "back_rotate_180": False}


def _calib_cfg_path() -> Path:
    return Path(__file__).parent / "config.json"


def calib_get() -> dict:
    cfg = _read_json(_calib_cfg_path()) or {}
    pr, ly, dv = cfg.get("print") or {}, cfg.get("layout") or {}, calib_defaults()
    xy = lambda v, d: {"x": float((v or d).get("x", 0) or 0), "y": float((v or d).get("y", 0) or 0)}
    cur = {"offset_mm": xy(pr.get("offset_mm"), dv["offset_mm"]), "back_offset_mm": xy(pr.get("back_offset_mm"), dv["back_offset_mm"]),
           "back_rotate": bool(pr.get("back_rotate", dv["back_rotate"]))}
    for k in ("feed_arrow", "feed_arrow_edge", "feed_arrow_dir", "feed_arrow_text_front", "feed_arrow_text_back", "back_rotate_180"):
        cur[k] = ly.get(k, dv[k])
    return {"values": cur, "defaults": dv, "range_mm": 20}


def calib_save(v: dict) -> dict:
    """Записать калибровку в config.json (с бэкапом config.json.bak-calib-<дата-время>). Прочие ключи не трогаются."""
    import shutil
    from .layout import FEED_EDGES, FEED_DIRS
    p = _calib_cfg_path()
    raw = p.read_text(encoding="utf-8-sig") if p.is_file() else "{}"
    try:
        cfg = json.loads(raw)
    except ValueError:
        raise ValueError("config.json повреждён — не перезаписываю")
    cur = calib_get()["values"]

    def xy(o, old):
        o = o if isinstance(o, dict) else old
        out = {}
        for a in ("x", "y"):
            f = float(o.get(a, old[a]))
            if not -20 <= f <= 20:
                raise ValueError(f"сдвиг {a} = {f} мм вне диапазона ±20 мм")
            out[a] = round(f, 2)
        return out
    pr, ly = dict(cfg.get("print") or {}), dict(cfg.get("layout") or {})
    pr["offset_mm"] = xy(v.get("offset_mm"), cur["offset_mm"])
    pr["back_offset_mm"] = xy(v.get("back_offset_mm"), cur["back_offset_mm"])
    if "back_rotate" in v:
        pr["back_rotate"] = bool(v["back_rotate"])
    if "feed_arrow" in v:
        ly["feed_arrow"] = bool(v["feed_arrow"])
    if v.get("feed_arrow_edge") is not None:
        if v["feed_arrow_edge"] not in FEED_EDGES:
            raise ValueError("край стрелки: top|bottom|left|right")
        ly["feed_arrow_edge"] = v["feed_arrow_edge"]
    if v.get("feed_arrow_dir") is not None:
        if v["feed_arrow_dir"] not in FEED_DIRS:
            raise ValueError("направление стрелки: right|left|up|down")
        ly["feed_arrow_dir"] = v["feed_arrow_dir"]
    for k in ("feed_arrow_text_front", "feed_arrow_text_back"):
        if k in v:
            t = str(v[k] or "").strip()
            if len(t) > 160:
                raise ValueError("текст подсказки длиннее 160 символов")
            ly[k] = t
    if "back_rotate_180" in v:
        ly["back_rotate_180"] = bool(v["back_rotate_180"])
    cfg["print"], cfg["layout"] = pr, ly
    import datetime as _dt
    bak = p.with_name(p.name + ".bak-calib-" + _dt.datetime.now().strftime("%Y%m%d-%H%M%S"))
    if p.is_file():
        shutil.copy2(p, bak)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)
    return {**calib_get(), "backup": bak.name}


CALIB_NAME = "_calib/orient_check"


def calib_test_build() -> dict:
    from . import orient_check
    with LOCK:
        out = orient_check.build(CFG["out"] / "_calib", log=lambda *a: None)
    man = _read_json(out / "manifest.json") or {}
    import time as _t
    v = str(int(_t.time()))
    base = "/files/" + quote(CALIB_NAME) + "/"
    return {"name": CALIB_NAME, "sheets": man.get("sheets"),
            "previews": [base + quote(s["preview"]) + "?v=" + v for s in man.get("sheet_list", [])],
            "pngs": [base + quote(s["png"]) + "?v=" + v for s in man.get("sheet_list", [])],
            "pdf": base + quote(man["pdf"]) if man.get("pdf") else None}


# ---------- «Допечатать обороты» / «Перепечатать лица»: листы в порядке кликов пользователя ----------
def reprint_resolve(body: dict) -> tuple[str, dict, Path]:
    """Сборка, как в /api/print: основная или из кеша (layout_key). Черновик (одна сторона) — не поддержан."""
    if body.get("build") == "draft":
        raise ValueError("черновик печатается одной стороной — допечатка оборотов не нужна")
    d = find_item(body["chapter"])
    dname = d["id"] if isinstance(d, dict) else d.name
    lk = body.get("layout_key")
    if lk:
        import re as _re
        if not _re.fullmatch(r"[0-9a-f]{12}", str(lk)):
            raise ValueError("bad layout_key")
        dname = layout_rel(dname, lk)
    out = CFG["out"] / dname
    man = _read_json(out / "manifest.json")
    if not man:
        raise ValueError("сначала соберите главу")
    return dname, man, out


def reprint_info(dname: str, man: dict, out: Path) -> dict:
    """Подсказка: листы, у которых по prints.json / ожиданию переворота напечатано только лицо."""
    from . import duplex
    have = {int(s["index"]) for s in man.get("sheet_list", [])}
    done_sides = set()
    for rec in (_read_json(out / "prints.json") or []):
        done_sides.update(int(x) for x in (rec.get("sheets") or []) if isinstance(x, int) or str(x).isdigit())
    for rec in duplex.active_pending(CFG["out"]):
        if rec.get("name") == dname and not rec.get("dry_run"):
            done_sides.update(int(x) for x in rec.get("front_sheets") or [])
    leaves = sorted({(i + 1) // 2 for i in have})
    front_only = [L for L in leaves if (2 * L - 1) in done_sides and (2 * L) in have and (2 * L) not in done_sides]
    back_only = [L for L in leaves if (2 * L) in done_sides and (2 * L - 1) not in done_sides]
    return {"leaves": len(leaves), "sides": len(have), "front_only": front_only, "back_only": back_only}


def reprint_plan(dname: str, man: dict, out: Path, side: str, leaves: list, printer=None) -> dict:
    """side=back: для каждого отмеченного листа (в порядке кликов) — его оборот 2L; side=front — лицо 2L-1.
    Порядок подачи — как в штатном ручном дуплексе (duplex.split): forward — в порядке лиц, reverse — наоборот;
    у листа без оборота — пустая страница, хвостовые пустые не печатаются."""
    from . import duplex
    if side not in ("back", "front"):
        raise ValueError("side: back|front")
    have = {int(s["index"]): s for s in man.get("sheet_list", [])}
    seq, seen = [], set()
    for L in leaves:
        L = int(L)
        if L in seen:
            continue
        if (2 * L - 1) not in have and (2 * L) not in have:
            raise ValueError(f"нет листа {L} в этой сборке")
        seen.add(L)
        seq.append(L)
    if not seq:
        raise ValueError("не отмечено ни одного листа")
    st = duplex.effective_settings(printer)
    notes = []
    if side == "back":
        order = [2 * L if 2 * L in have else None for L in seq]
        if st["back_order"] == "reverse":
            order = order[::-1]
        trail = 0
        while order and order[-1] is None:
            order.pop()
            trail += 1
        if trail:
            notes.append(f"у последних {trail} лист. нет оборота — их в лоток не кладите")
        if any(x is None for x in order):
            notes.append("у части листов оборота нет — принтер протянет такой лист пустым, чтобы порядок не сбился")
        instr = ("Отмечено в порядке печати лиц (первым — лист, напечатанный первым; в выходном лотке он внизу). "
                 + duplex.instruction(st, len(seq)))
        rotate = bool(st["back_rotate"]) != portrait_sheet(man)
    else:
        order = [2 * L - 1 if 2 * L - 1 in have else None for L in seq]
        instr = "Положите чистые листы в задний лоток, как обычно. Лица печатаются в отмеченном порядке."
        rotate = False
    base = "/files/" + quote(dname) + "/"
    items = [{"leaf": L, "side_index": x, "blank": x is None,
              "preview": (base + quote(have[x]["preview"])) if x and have[x].get("preview") else None}
             for L, x in zip(seq if side == "front" or st["back_order"] != "reverse" else seq[::-1], order)]
    return {"side": side, "leaves": seq, "order": order, "items": items, "paper": len(seq), "notes": notes,
            "instruction": instr, "rotate180": rotate, "back_offset_mm": st.get("back_offset_mm") if side == "back" else None,
            "back_order": st["back_order"]}


FEED_DIGIT = {"up": 1, "right": 2, "down": 3, "left": 4}


def bad_pages_plan(name: str, dname: str, man: dict, pages: list, printer=None) -> dict:
    """«Перепечатать плохие»: номера страниц (по всем страницам главы/склейки, как в постраничном виде) ->
    бумажные листы текущей сборки (лицо 2L-1 + оборот 2L), без дублей, по порядку. Ничего не печатает."""
    from . import duplex
    item = find_item(name)
    allp = item_all_pages(item)
    nums = sorted({int(n) for n in pages if str(n).lstrip("-").isdigit()})
    if not nums:
        raise ValueError("не отмечено ни одной страницы")
    bad = [n for n in nums if not 1 <= n <= len(allp)]
    if bad:
        raise ValueError(f"нет страниц {bad} (всего {len(allp)})")
    labels = {c.get("chapter"): c.get("label") for c in ((man.get("bundle") or {}).get("chapters") or [])}

    def pid(p):
        return f"{labels[p.parent.name]}/{p.name}" if p.parent.name in labels else p.name
    id2num = {pid(p): i for i, p in enumerate(allp, 1)}
    side_of = {}
    for s in man.get("sheet_list", []):
        for nm in s.get("pages") or []:
            side_of.setdefault(nm, []).append(int(s["index"]))
    have = {int(s["index"]): s for s in man.get("sheet_list", [])}
    leaves, missing = set(), []
    for n in nums:
        sides = side_of.get(pid(allp[n - 1]))
        if not sides:
            missing.append(n)
            continue
        leaves.update((i + 1) // 2 for i in sides)
    if not leaves:
        raise ValueError(f"страниц {missing} нет в этой сборке (исключены или собрано без них)")
    base = "/files/" + quote(dname) + "/"

    def side_info(i):
        s = have.get(i)
        if not s:
            return None
        return {"index": i, "pages": [id2num.get(x) for x in s.get("pages") or []],
                "names": s.get("pages") or [], "preview": base + quote(s["preview"]) if s.get("preview") else None}
    items = [{"leaf": L, "face": side_info(2 * L - 1), "back": side_info(2 * L),
              "bad": sorted(n for n in nums if any(id2num.get(x) == n for i in (2 * L - 1, 2 * L) if have.get(i)
                                                    for x in have[i].get("pages") or []))} for L in sorted(leaves)]
    sides = sorted(i for L in leaves for i in (2 * L - 1, 2 * L) if i in have)
    st = duplex.effective_settings(printer)
    sp = duplex.split(sides, st["back_order"])
    lay = _calib_layout()
    digit = FEED_DIGIT.get(lay.get("feed_arrow_dir") or "right", 2)
    return {"pages": nums, "missing": missing, "leaves": sorted(leaves), "items": items, "sides": sides,
            "paper": sp["paper"], "notes": sp["notes"], "feed_digit": digit,
            "imposition": (man.get("options") or {}).get("imposition") or man.get("imposition") or "normal",
            "instruction": f"Лица: чистые листы в задний лоток, краем {digit} вперёд (по стрелке подачи). "
                           "Потом обороты: стопку перевернуть вокруг длинного края, как при обычном ручном дуплексе. "
                           + duplex.instruction(st, sp["paper"])}


def paper_leaves(man: dict) -> int:
    """Физических листов бумаги при двусторонней печати: стороны 2L-1 (лицо) + 2L (оборот) = лист L
    (та же логика, что leaves_plan / /api/leaves)."""
    idx = [int(s["index"]) for s in (man or {}).get("sheet_list", [])]
    return (max(idx) + 1) // 2 if idx else 0


def leaves_plan(name: str, dname: str, man: dict) -> dict:
    """Вид «По листам»: каждый бумажный лист сборки (лицо 2L-1 + оборот 2L) с номерами страниц (сквозные, как
    в постраничном виде) и превью сторон как они печатаются (с поворотами раскладки). Ничего не печатает."""
    item = find_item(name)
    allp = item_all_pages(item)
    labels = {c.get("chapter"): c.get("label") for c in ((man.get("bundle") or {}).get("chapters") or [])}

    def pid(p):
        return f"{labels[p.parent.name]}/{p.name}" if p.parent.name in labels else p.name
    id2num = {pid(p): i for i, p in enumerate(allp, 1)}
    have = {int(s["index"]): s for s in man.get("sheet_list", [])}
    base = "/files/" + quote(dname) + "/"

    def side_info(i):
        s = have.get(i)
        if not s:
            return None
        return {"index": i, "pages": [id2num.get(x) for x in s.get("pages") or []], "names": s.get("pages") or [],
                "label": s.get("label"), "preview": base + quote(s["preview"]) if s.get("preview") else None}
    n = (max(have) + 1) // 2 if have else 0
    items = [{"leaf": L, "face": side_info(2 * L - 1), "back": side_info(2 * L)} for L in range(1, n + 1)]
    tet = 0
    opt = man.get("options") or {}
    imp = (opt.get("imposition") or man.get("imposition"))
    if imp in ("saddle", "fuji") and n:
        stored = []
        ok_sig = True
        for it in items:
            src = have.get(2 * it["leaf"] - 1) or have.get(2 * it["leaf"]) or {}
            sig = src.get("sig") if isinstance(src, dict) else None
            if not (isinstance(sig, dict) and sig.get("t") and sig.get("j") and sig.get("n")):
                ok_sig = False
                break
            stored.append({"t": int(sig["t"]), "j": int(sig["j"]), "n": int(sig["n"]),
                           **({"paste": True} if sig.get("paste") else {})})
        if ok_sig and len(stored) == n:
            for it, sig in zip(items, stored):
                it["sig"] = sig
            tet = max(s["t"] for s in stored)
        elif imp in ("saddle", "fuji"):
            # t343: сшивание без записи sig в манифесте — тетрадь = S листов, последняя короче
            try:
                from .layout import _cfg_signature_sheets
                S = max(1, int(opt.get("signature_sheets") or _cfg_signature_sheets() or 5))
            except Exception:
                S = 5
            for it in items:
                t, j = (it["leaf"] - 1) // S + 1, (it["leaf"] - 1) % S + 1
                it["sig"] = {"t": t, "j": j, "n": min(S, n - (t - 1) * S)}
            tet = (n - 1) // S + 1
    return {"leaves": n, "sides": len(have), "items": items, "total_pages": len(allp), "tetrads": tet,
            "imposition": imp or "normal"}


def _calib_layout() -> dict:
    return (_read_json(_calib_cfg_path()) or {}).get("layout") or {}


def exec_print(t: dict, log) -> dict:
    """Печать задачи очереди — ТОЛЬКО подтверждённой кнопкой (confirmed_at), через printing.py."""
    from .printing import print_sheets, record_print
    if not t.get("confirmed_at"):
        return {"ok": False, "error": "error", "message": "печать не подтверждена — ничего не отправлено"}
    from .printing import require_printer
    try:
        _prn = require_printer(t.get("printer"))
    except ValueError as e:
        return {"ok": False, "error": "printer_unavailable", "message": str(e), "printer": t.get("printer")}
    st = printer_check(_prn)
    log(f"принтер: {st.get('printer')} — {st.get('message')}")
    if not st.get("ok"):
        return {"ok": False, "error": "printer_unavailable", "message": st.get("message"), "printer": st.get("printer")}
    dry = CFG["force_dry"] or bool(t.get("dry_run"))
    done, total = [], 0
    try:  # t327: висящие дуплексы не возобновляются; печать по расписанию лишь делает новую запись текущей
        from . import duplex as _dx
        for _r in _dx.pending_ordered(CFG["out"]):
            if not _r.get("dry_run"):
                log(f"внимание: есть недопечатанный дуплекс «{_r.get('title')}» ({_r.get('created_at')}) — он не продолжается, "
                    "возобновить можно только вручную кнопкой «Возобновить»")
    except Exception:  # noqa: BLE001
        pass
    for it in t.get("items") or []:
        man, sel = resolve_sheets(it["name"], it.get("sheets"))
        mode = t.get("duplex") or "off"
        r = duplex_print(it["name"], sel, mode, "front", dry, printer=_prn,
                         origin="расписание", title=it.get("title") or it["name"],
                         popts={"quality": t.get("quality"), "mono": t.get("mono")})
        log(("DRY-RUN: " if dry else "отправлено: ") + f"{it['name']} листы {r['plan']['sheet_numbers']}"
            + (" — только лицевые, ждёт переворота и подтверждения" if mode == "manual" else ""))
        done.append({"name": it["name"], "sheets": sel})
        total += len(sel)
    return {"ok": True, "dry_run": dry, "printer": _prn, "sheets": total, "sheet_numbers": done}


def planner(pid: str) -> dict:
    from . import update as upd
    return upd.make_plan(pid, CFG["input"], CFG["out"], log=lambda *x: None)


def queue_payload() -> dict:
    q = queue()
    lib = library.load(CFG["out"])
    ts = q.data["tasks"]
    active = sorted([t for t in ts if t["state"] in tasks.ACTIVE], key=lambda t: t["order"])
    hist = sorted([t for t in ts if t["state"] in tasks.FINAL], key=lambda t: t.get("finished_at") or "", reverse=True)
    scheds = []
    for pid, sc in q.data["schedules"].items():
        if pid in lib["projects"]:
            scheds.append({"project": pid, "title": lib["projects"][pid]["title"], **(q.schedule_view(pid) or {})})
    st = q.data["settings"]
    from . import pace
    return {"settings": st, "counts": q.counts(), "tasks": [q.view(t) for t in active],
            "history": [q.view(t) for t in hist[:200]], "schedules": scheds, "force_dry": CFG["force_dry"],
            "night_next": tasks.now_s(tasks.night_start(st)), "prints": printed.history(lib, CFG["out"]),
            "printers": printers(), "now": tasks.now_s(), "paces": pace.catalog(st)}


def print_preview(name: str, sheets) -> dict:
    lib = library.load(CFG["out"])
    man, sel = resolve_sheets(name, sheets)
    base = "/files/" + quote(name) + "/"
    st = printer_check()
    return {"name": name, "title": item_title(lib, _chapter_of(name)), "kind": "bundle" if _chapter_of(name) in lib["bundles"] else "chapter",
            "sheets": sel, "count": len(sel), "total": man["sheets"],
            "contact": base + quote(man["contact"]) if man.get("contact") else None,
            "previews": [base + quote(s["preview"]) for s in man["sheet_list"] if s["index"] in sel][:40],
            "printer": {"name": st.get("printer") or printers()[0]["name"], "ok": st.get("ok"), "message": st.get("message"),
                        "label": (st.get("printer") or "принтер") + " · A4"},
            "force_dry": CFG["force_dry"]}



# ---- t468: отдельное задание «обработка» (page-шаги пресета для всех страниц главы/склейки, в кеш) ----
PROCESS_JOBS: dict = {}  # имя главы/склейки -> id задания «обработка»
PROC_CTRL: dict = {}  # id задания -> RunControl (пауза/стоп будят ожидание)


def proc_pages(name: str) -> tuple:
    """Те же страницы, что берёт сборка (list_pages / bundle_pages, без cover.png/_blank.png)."""
    from .layout import COVER_NAME, BLANK_NAME
    d = find_item(name)
    nm = d["id"] if isinstance(d, dict) else d.name
    pages = bundle_pages(d) if isinstance(d, dict) else list_pages(d)
    return nm, [p for p in pages if Path(p).name not in (COVER_NAME, BLANK_NAME)]


def _chapter_process_busy(name: str) -> bool:
    if proc_job_of(name):
        return True
    for n, jid in PROCESS_JOBS.items():
        j = JOBS.get(jid)
        if not j or j.get("state") != "running":
            continue
        if n == name or name in (j.get("names") or []):
            return True
    return False


def _any_process_busy() -> bool:
    for jid in PROCESS_JOBS.values():
        j = JOBS.get(jid)
        if j and j.get("state") == "running":
            return True
    return False


def proc_job_of(name: str):
    jid = PROCESS_JOBS.get(name)
    j = JOBS.get(jid) if jid else None
    return j if j and j.get("state") == "running" else None


def proc_status(names: list) -> dict:
    from . import pipeline
    items = {}
    for n in [str(x) for x in names if x]:
        try:
            nm, files = proc_pages(n)
            st = pipeline.pages_status(files, chapter=nm)
        except Exception as e:  # noqa: BLE001
            st = {"ok": False, "error": str(e), "total": 0, "done": 0, "state": "error"}
        j = proc_job_of(n)
        if j:
            st["job"] = {k: j.get(k) for k in ("id", "stage", "done", "total", "ch_i", "ch_n", "ch_label", "from_scratch", "backend", "stages", "paused", "title")}
        else:
            jid = PROCESS_JOBS.get(n)
            fin = JOBS.get(jid) if jid else None
            res = (fin or {}).get("result") if fin and fin.get("state") != "running" else None
            if isinstance(res, dict) and res.get("ok") is False:
                st["error"] = res.get("message") or res.get("error")
                st["offer_local"] = bool(res.get("offer_local"))
                st["job_id"] = jid
            elif isinstance(res, dict) and res.get("stopped"):
                st["stopped"] = True
                st["message"] = res.get("message") or ""
                st["job_id"] = jid
        items[n] = st
    return {"ok": True, "active_preset": pipeline.active_preset(), "items": items}


def process_heading(names: list) -> str:
    """Короткая шапка прогресса: название тома или склейки, без «обработка» и имени файла."""
    names = [str(n) for n in names if n]
    if not names:
        return "Обработка"
    try:
        lib = library.load(CFG["out"])
    except Exception:
        return names[0]
    titles = []
    for n in names:
        bundle = (lib.get("bundles") or {}).get(n)
        if bundle:
            titles.append(bundle.get("title") or n)
            continue
        ch = (lib.get("chapters") or {}).get(n) or {}
        proj = (lib.get("projects") or {}).get(ch.get("project") or "") or {}
        vol = None
        if ch.get("volume"):
            vol = next((v for v in proj.get("volumes") or [] if v.get("id") == ch.get("volume")), None)
        titles.append((vol or {}).get("title") or ch.get("title") or proj.get("title") or n)
    uniq = list(dict.fromkeys(t for t in titles if t))
    return uniq[0] if uniq else names[0]


def _running_process(body: dict | None = None):
    body = body or {}
    jid = str(body.get("job") or "")
    if jid and jid in JOBS and JOBS[jid].get("kind") == "process" and JOBS[jid].get("state") == "running":
        return JOBS[jid]
    for n in body.get("chapters") or []:
        j = proc_job_of(str(n))
        if j:
            return j
    for j in list(JOBS.values()):
        if j.get("kind") == "process" and j.get("state") == "running":
            return j
    return None


def _wake_process(job) -> None:
    ctrl = PROC_CTRL.get(job.get("id"))
    if ctrl:
        ctrl.wake()
    with PROC_CV:
        PROC_CV.notify_all()


def proc_pause(body: dict | None = None) -> dict:
    j = _running_process(body)
    if not j:
        raise ValueError("обработка не идёт")
    j["pause"] = True
    j["paused"] = True
    return {"ok": True, "job": j["id"], "paused": True}


def proc_resume(body: dict | None = None) -> dict:
    j = _running_process(body)
    if not j:
        raise ValueError("нет поставленной на паузу обработки")
    j["pause"] = False
    j["paused"] = False
    _wake_process(j)
    return {"ok": True, "job": j["id"], "paused": False}


def proc_stop(body: dict | None = None) -> dict:
    j = _running_process(body)
    if not j:
        raise ValueError("обработка не идёт")
    j["cancel"] = True
    j["pause"] = False
    j["paused"] = False
    _wake_process(j)
    return {"ok": True, "job": j["id"], "stopped": True}


def proc_restart(names: list) -> dict:
    """Варианты «Переобработать»: всё с начала или с этапа, если кеш предыдущего актуален."""
    from . import pipeline
    names = [str(n) for n in names if n]
    if not names:
        raise ValueError("нужна глава (chapters)")
    files = []
    chapter = ""
    for n in names:
        nm, pages = proc_pages(n)
        chapter = chapter or nm
        files.extend(pages)
    opt = pipeline.restart_options(files, chapter=chapter or (names[0] if names else ""))
    return opt


def proc_start(names: list, from_scratch: bool = False, confirm: bool = False, from_stage: str | None = None) -> dict:
    from . import pipeline
    names = [str(n) for n in names if n]
    if not names:
        raise ValueError("нужна глава (chapters)")
    if from_stage in ("", "all", "start"):
        from_stage = None
    if (from_scratch or from_stage) and not confirm:
        raise ValueError("«Переобработать» пересчитывает с нуля — нужно подтверждение")
    for n in names:
        j = proc_job_of(n)
        if j:
            return {"ok": True, "job": j["id"], "already": True}
    plan = []
    for n in names:
        nm, files = proc_pages(n)
        st = pipeline.pages_status(files, chapter=nm)
        if st["total"]:
            plan.append((n, nm, files))
    if not plan:
        raise ValueError("Нечего обрабатывать: пресет конвейера не выбран (старый путь). Выберите пресет в «Постобработке страниц».")
    if from_stage:
        opt = pipeline.restart_options([p for _n, _nm, fs in plan for p in fs], chapter=plan[0][1])
        choice = next((o for o in opt.get("options") or [] if o.get("id") == from_stage), None)
        if not choice or not choice.get("available"):
            raise ValueError((choice or {}).get("reason") or "этот этап сейчас недоступен — начните раньше")
        stages = opt.get("stages") or []
        if stages and from_stage == stages[0]["id"]:
            from_scratch = True
            from_stage = None
    total = sum(len(p[2]) for p in plan)
    jid, job = new_job("process")
    job["backend"] = pipeline.backend_name()
    from .pipe_fast import PipeStopped, RunControl, stopped_summary
    ctrl = RunControl(lambda: bool(job.get("cancel")), lambda: bool(job.get("pause")))
    PROC_CTRL[jid] = ctrl
    job.update(title=process_heading([nm for _n, nm, _f in plan]), from_scratch=bool(from_scratch),
               paused=False, total=total, nolock=True, names=[nm for _n, nm, _f in plan])
    for n, _nm, _f in plan:
        PROCESS_JOBS[n] = jid

    def _go():
        t0 = time.time()
        log = lambda *x: job["log"].append(" ".join(map(str, x)))  # noqa: E731
        res = {"ok": True, "pages": 0, "from_cache": 0, "computed": 0, "items": [], "from_scratch": bool(from_scratch)}
        written: list = []
        base = 0

        def _cloud_many():
            from .cloud_pipeline import cloud_parallel, run_cloud_chapters
            slots = cloud_parallel()
            log_lock = threading.Lock()

            def clog(*x):
                with log_lock:
                    job["log"].append(" ".join(map(str, x)))

            clog(f"облако: в очереди {len(plan)} глав, одновременно до {slots}")
            done_at = [0] * len(plan)
            plock = threading.Lock()

            def stopped():
                return bool(job.get("cancel") or job.get("cloud_stop"))

            def run_one(i):
                _n, nm, files = plan[i]

                def prog(stage, d, t, _i=i, _nm=nm):
                    with plock:
                        done_at[_i] = d
                        job.update(stage=stage, done=sum(done_at), total=total, ch_i=_i + 1,
                                   ch_n=len(plan), ch_label=_nm, paused=bool(job.get("pause")))

                prog.stages = lambda rows: job.update(stages=list(rows or []), paused=bool(job.get("pause")))
                try:
                    return pipeline.process_files(
                        files, chapter=nm, from_scratch=bool(from_scratch), log=clog, progress=prog,
                        cancelled=stopped, skip_legacy=True, control=ctrl,
                    )
                except Exception as exc:
                    job["cloud_error"] = exc
                    job["cloud_stop"] = True
                    raise

            return run_cloud_chapters(len(plan), slots, run_one, cancelled=lambda: bool(job.get("cancel")))

        try:
            if job.get("backend") == "cloud" and not from_stage and len(plan) > 1:
                try:
                    parts = _cloud_many()
                except RuntimeError as e:
                    if "отменено" not in str(e):
                        raise
                    err = job.get("cloud_error")
                    if err is not None and "отменено" not in str(err):
                        raise err
                    res["stopped"] = True
                    res["seconds"] = round(time.time() - t0, 1)
                    log("остановка: готовые страницы в кеше")
                    return res
                for (_n, nm, _files), recs in zip(plan, parts):
                    recs = recs or []
                    written.extend(recs)
                    hits = sum(1 for r in recs if (r.get("cache") or {}).get("index") == "hit")
                    res["items"].append({"chapter": nm, "records": len(recs), "from_cache": hits})
                    res["pages"] += len(recs)
                    res["from_cache"] += hits
                    res["computed"] += len(recs) - hits
                res["seconds"] = round(time.time() - t0, 1)
                log(f"обработка: {res['pages']} стр., из кеша {res['from_cache']}, посчитано {res['computed']}, {res['seconds']} с")
                return res
            for i, (n, nm, files) in enumerate(plan, 1):
                job.update(ch_i=i, ch_n=len(plan), ch_label=nm)

                def prog(stage, d, t, _b=base):
                    job.update(stage=stage, done=_b + d, total=total, paused=bool(job.get("pause")))
                prog.stages = lambda rows, _b=base: job.update(stages=list(rows or []), paused=bool(job.get("pause")))
                try:
                    recs = pipeline.process_files(
                        files, chapter=nm, from_scratch=bool(from_scratch), from_stage=from_stage,
                        log=log, progress=prog,
                        cancelled=lambda: bool(job.get("cancel")), skip_legacy=True, control=ctrl,
                    )
                except RuntimeError as e:
                    if isinstance(e, PipeStopped):
                        written.extend(e.records)
                        part = stopped_summary(
                            written, base + e.done, total,
                            seconds=round(time.time() - t0, 1), from_scratch=bool(from_scratch),
                        )
                        res.update(part)
                        log(part["message"])
                        return res
                    if "отменено" not in str(e):
                        raise
                    res["stopped"] = True
                    res["seconds"] = round(time.time() - t0, 1)
                    log("остановка: готовые страницы в кеше")
                    return res
                written.extend(recs)
                hits = sum(1 for r in recs if (r.get("cache") or {}).get("index") == "hit")
                res["items"].append({"chapter": nm, "records": len(recs), "from_cache": hits})
                res["pages"] += len(recs)
                res["from_cache"] += hits
                res["computed"] += len(recs) - hits
                base += len(files)
            res["seconds"] = round(time.time() - t0, 1)
            log(f"обработка: {res['pages']} стр., из кеша {res['from_cache']}, посчитано {res['computed']}, {res['seconds']} с")
            return res
        finally:
            PROC_CTRL.pop(jid, None)
    run_job(job, _go)
    return {"ok": True, "job": jid, "total": total}


def pipeline_api(body: dict | None = None) -> dict:
    """t449: пресеты конвейера, обработка страниц, пресет страницы, превью без печати."""
    from . import pipeline
    body = body or {}
    op = body.get("op") or "state"
    EDITOR_OPS = {
        "editor", "catalog", "preset_get", "preset_validate",
        "preset_save", "preset_save_as", "preset_copy", "preset_rename",
        "preset_delete", "cache_info", "cache_clear",
    }
    if op in EDITOR_OPS:
        if op == "cache_clear":
            chapter = str(body.get("chapter") or "").strip()
            if chapter and _chapter_process_busy(chapter):
                raise ValueError(f"глава «{chapter}» сейчас обрабатывается — очистка кеша отменена")
            if not chapter and _any_process_busy():
                raise ValueError("идёт обработка — очистка кеша всех глав отменена")
        return pipeline.handle_editor_op(body)
    if op in ("state", "get"):
        st = pipeline.api_state()
        st["legacy_default"] = True  # по умолчанию старый путь, пока пресет не выбран явно
        return st
    if op == "settings":
        if "backend" in body:
            pipeline.save_backend(body.get("backend"))
        if "upscale_scale" in body:
            pipeline.save_upscale_scale(body.get("upscale_scale"))
        if "active_preset" in body or ("backend" not in body and "upscale_scale" not in body):
            saved = pipeline.save_active_preset(body.get("active_preset"))
        else:
            saved = {}
        return {**saved, **pipeline.api_state()}
    if op == "page_preset":
        key = body.get("page_key") or ""
        if not key:
            raise ValueError("нужен page_key (глава/файл)")
        pipeline.default_cache().set_page_preset(key, body.get("preset"))
        return pipeline.api_state()
    if op in ("proc_status", "proc_start", "proc_pause", "proc_resume", "proc_stop", "proc_restart"):
        if op == "proc_pause":
            return proc_pause(body)
        if op == "proc_resume":
            return proc_resume(body)
        if op == "proc_stop":
            return proc_stop(body)
        names = body.get("chapters") or ([body["chapter"]] if body.get("chapter") else [])
        if op == "proc_status":
            return proc_status(names)
        if op == "proc_restart":
            return proc_restart(names)
        return proc_start(names, bool(body.get("from_scratch")), bool(body.get("confirm")), body.get("from_stage"))
    if op == "selftest":
        from .layout import _maybe_descreen
        from . import descreen
        out = {"ok": True, "checks": []}
        def chk(name, ok, **info):
            out["checks"].append({"test": name, "ok": bool(ok), **info})
            if not ok:
                out["ok"] = False
        chk("pipeline.is_active по умолчанию выключен (старый путь)", not pipeline.is_active())
        chk("модули импортируются", True)
        # descreen_gray официальный (без масштаба) на крошечном изображении
        try:
            import numpy as np
            from PIL import Image
            g = np.full((32, 32), 180, np.uint8)
            a, _, _ = descreen.descreen_gray(g)
            chk("descreen_gray (старый, без масштаба) работает", a.shape == (32, 32))
            im = Image.fromarray(g).convert("RGB")
            out_im = _maybe_descreen(im, Options(descreen=True))
            chk("_maybe_descreen на старом пути меняет/пропускает кадр", out_im.size == (32, 32))
        except Exception as e:
            chk("descreen старый путь", False, error=str(e))
        try:
            # substitute не должен ломаться при выключенном пайплайне
            r = upscale.substitute(Path("."), [])
            chk("upscale.substitute([]) безопасен", r == [])
        except Exception as e:
            chk("upscale.substitute", False, error=str(e))
        return out
    if op in ("process", "render"):
        # синхронно для короткого смоука; панель тоже может вызвать и подождать
        chapter = body.get("chapter")
        if not chapter:
            raise ValueError("нужна chapter")
        d = find_chapter(chapter) if not isinstance(chapter, Path) else Path(chapter)
        from .layout import IMAGE_EXT
        names = body.get("pages") or body.get("files") or []
        allp = list_pages(d, include_excluded=True)
        if names:
            want = {str(x).replace("\\", "/") for x in names}
            files = [p for p in allp if p.name in want or p.stem in want or f"{p.parent.name}/{p.name}" in want]
            if not files:
                raise ValueError(f"страницы не найдены: {names}")
        else:
            files = [p for p in allp if p.suffix.lower() in IMAGE_EXT]
        try:
            recs = pipeline.process_files(
                files, chapter=d.name, preset=body.get("preset"),
                from_scratch=bool(body.get("from_scratch")),
            )
        except Exception as exc:
            if getattr(exc, "offer_local", False):
                return {"ok": False, "error": str(exc), "message": str(exc), "offer_local": True}
            raise
        result = {"ok": True, "chapter": d.name, "records": [
            {k: r.get(k) for k in ("page_id", "page_key", "preset", "side", "src", "final_path", "final_hash",
                                    "final_size", "cache", "timings", "tile", "need_upscale", "sheet_dpi")}
            for r in recs
        ]}
        if op == "render":
            preset_name = body.get("preset") or pipeline.effective_preset(recs[0]["page_key"] if recs else None)
            if not preset_name:
                raise ValueError("для render нужен пресет")
            cfg = pipeline._read_full_config()
            if not (cfg.get("pipeline") or {}).get("presets"):
                cfg = {**cfg, "pipeline": {**(cfg.get("pipeline") or {}), "presets": pipeline.builtin_presets()}}
            preset = pipeline.get_preset(cfg, preset_name)
            out_dir = Path(CFG["out"]) / "_pipeline_preview" / d.name
            sheets = pipeline.render_selected(
                recs, preset=preset, out_dir=out_dir,
                title=f"{d.name} · {preset_name}",
                mode=body.get("mode") or "own_sheet",
                labels=[r["page_id"] for r in recs],
            )
            result["sheets"] = sheets
        return result
    raise ValueError(f"неизвестный op: {op}")


# ---------- вкладка «Коллаж»: сборка во временной папке, запись только по «Сохранить» ----------
_COLLAGE_LOCK = threading.Lock()
_COLLAGE_JOBS: dict = {}


def _collage_flag(v, default):
    if v is None or v == "":
        return default
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("1", "on", "true", "yes", "да", "вкл"):
        return True
    if s in ("0", "off", "false", "no", "нет", "выкл"):
        return False
    raise ValueError("нужно включено или выключено")


def _collage_page_box(bundle_id: str):
    """Размер листа из normalize.page_px самой свежей сборки склейки, dpi оттуда (иначе 300)."""
    lib = library.load(CFG["out"])
    rec = (lib.get("bundles") or {}).get(bundle_id)
    if not rec:
        raise ValueError("нет склейки: %s" % bundle_id)
    cands = [Path(CFG["out"]) / bundle_id / "manifest.json"]
    cache = Path(CFG["out"]) / "_cache" / bundle_id
    if cache.is_dir():
        cands.extend(cache.glob("*/*/manifest.json"))
    best = None
    for p in cands:
        if not p.is_file():
            continue
        norm = (_read_json(p) or {}).get("normalize") or {}
        pp = norm.get("page_px")
        if not (isinstance(pp, (list, tuple)) and len(pp) >= 2):
            continue
        try:
            w, h = int(pp[0]), int(pp[1])
        except (TypeError, ValueError):
            continue
        if w < 50 or h < 50:
            continue
        mt = p.stat().st_mtime
        if best is None or mt > best[0]:
            try:
                dpi = int(norm.get("dpi") or 300)
            except (TypeError, ValueError):
                dpi = 300
            best = (mt, w, h, dpi if dpi > 0 else 300, rec)
    if not best:
        raise ValueError(
            "у склейки нет размера страницы: в manifest.json нет normalize.page_px. Сначала соберите раскладку.")
    return best[1], best[2], best[3], best[4]


def _collage_decode_images(images):
    import base64
    import io
    import os
    from PIL import Image
    from . import collage
    if not isinstance(images, list) or not images:
        raise ValueError("добавьте хотя бы одну картинку")
    if len(images) > 14:
        raise ValueError("не больше 14 картинок")
    out = []
    for i, item in enumerate(images, start=1):
        if isinstance(item, str):
            raw, name = item, ""
        elif isinstance(item, dict):
            raw = item.get("data") or item.get("data_b64") or ""
            name = str(item.get("name") or "")
        else:
            raise ValueError("картинка %d не читается" % i)
        raw = str(raw).strip()
        if "," in raw and raw.lower().startswith("data:"):
            raw = raw.split(",", 1)[1]
        try:
            data = base64.b64decode(raw)
        except Exception:
            raise ValueError("картинка %d не читается" % i)
        if not data or len(data) > 12 * 1024 * 1024:
            raise ValueError("картинка %d пустая или больше 12 МБ" % i)
        try:
            im = Image.open(io.BytesIO(data))
            im.load()
        except Exception:
            raise ValueError("картинка %d не открывается" % i)
        ext = os.path.splitext(name)[1].lower()
        if ext not in collage.EXTS:
            ext = ".jpg" if im.format == "JPEG" else ".webp" if im.format == "WEBP" else ".png"
        out.append((im, ext))
    return out


def _collage_drop_old(keep=6):
    import shutil
    while len(_COLLAGE_JOBS) > keep:
        old = next(iter(_COLLAGE_JOBS))
        dropped = _COLLAGE_JOBS.pop(old)
        shutil.rmtree(dropped.get("work") or "", ignore_errors=True)


def collage_preview(body: dict) -> dict:
    """Собрать лист во временной папке. В downloads ничего не пишется."""
    import base64
    import io
    import os
    import random
    import shutil
    import tempfile
    from PIL import Image
    from . import collage
    bid = str(body.get("bundle") or "").strip()
    if not bid:
        raise ValueError("выберите склейку")
    w, h, dpi, rec = _collage_page_box(bid)
    decoded = _collage_decode_images(body.get("images"))
    try:
        seed = int(body["seed"]) if body.get("seed") not in (None, "") else random.randrange(1, 10 ** 9)
    except (TypeError, ValueError):
        raise ValueError("seed — целое число")
    order = body.get("order") or "random"
    if order not in ("random", "name"):
        raise ValueError("порядок: как в ленте или подбор")
    try:
        angle = float(body["angle"]) if body.get("angle") not in (None, "") else 12.0
    except (TypeError, ValueError):
        raise ValueError("угол — число градусов")
    shadow = _collage_flag(body.get("shadow"), True)
    border_on = _collage_flag(body.get("border_on"), True)
    if not border_on:
        border = 0.0
    elif body.get("border") in (None, ""):
        border = None
    else:
        try:
            border = float(body["border"])
        except (TypeError, ValueError):
            raise ValueError("рамка — число пикселей")
        if border < 0:
            raise ValueError("рамка не может быть отрицательной")
    bg = collage.color_rgb(body.get("bg") or "#e9e6e1")
    work = tempfile.mkdtemp(prefix="mp_collage_")
    try:
        paths = []
        for i, (im, ext) in enumerate(decoded, start=1):
            fp = os.path.join(work, "%03d%s" % (i, ext))
            if ext in (".jpg", ".jpeg"):
                im.convert("RGB").save(fp, quality=95)
            elif ext == ".webp":
                im.save(fp, quality=95)
            else:
                im.save(fp)
            paths.append(fp)
        image, meta = collage.run_collage(paths, w, h, seed, border, angle, order, bg, shadow)
        full = os.path.join(work, "sheet.png")
        image.save(full, dpi=(dpi, dpi))
        tw = 480
        thumb = image
        if image.width > tw:
            thumb = image.resize((tw, max(1, round(image.height * tw / image.width))), Image.LANCZOS)
        buf = io.BytesIO()
        thumb.convert("RGB").save(buf, format="JPEG", quality=80)
        token = uuid.uuid4().hex
        chapters = list(rec.get("chapters") or [])
        chapter = chapters[-1] if chapters else ""
        with _COLLAGE_LOCK:
            _COLLAGE_JOBS[token] = {"path": full, "work": work, "bundle": bid, "dpi": dpi,
                                    "seed": seed, "chapter": chapter, "counts": list(meta["counts"])}
            _collage_drop_old()
        return {"ok": True, "token": token, "seed": seed, "width": image.width, "height": image.height,
                "dpi": dpi, "grid": list(meta["counts"]),
                "preview_b64": base64.b64encode(buf.getvalue()).decode("ascii"),
                "chapter": chapter}
    except Exception:
        shutil.rmtree(work, ignore_errors=True)
        raise


def collage_save(body: dict) -> dict:
    """Записать уже собранный лист следующим номером в последнюю главу склейки."""
    import os
    from PIL import Image
    from . import collage
    token = str(body.get("token") or "")
    with _COLLAGE_LOCK:
        job = _COLLAGE_JOBS.get(token)
    if not job or not os.path.isfile(job.get("path") or ""):
        raise ValueError("сначала соберите коллаж")
    lib = library.load(CFG["out"])
    rec = (lib.get("bundles") or {}).get(job["bundle"])
    if not rec:
        raise ValueError("склейка уже не найдена")
    chapters = list(rec.get("chapters") or [])
    if not chapters:
        raise ValueError("у склейки нет глав")
    folder = library.bundle_chapter_dir(lib, CFG["input"], chapters[-1])
    if not folder.is_dir():
        raise ValueError("нет папки последней главы: %s" % chapters[-1])
    dest = collage.next_free_page(folder)
    if dest.exists():
        raise ValueError("файл уже есть, не перезаписываю: %s" % dest)
    im = Image.open(job["path"])
    im.load()
    rgb = im.convert("RGB")
    part = dest.with_name(dest.name + ".part")
    dpi = (int(job["dpi"]), int(job["dpi"]))
    ext = dest.suffix.lower()
    try:
        if ext in (".jpg", ".jpeg"):
            rgb.save(part, quality=95, dpi=dpi)
        elif ext == ".webp":
            rgb.save(part, quality=95)
        elif ext == ".avif":
            rgb.save(part, quality=95)
        else:
            rgb.save(part, dpi=dpi)
    except Exception as e:
        part.unlink(missing_ok=True)
        raise ValueError("не удалось записать %s: %s" % (dest.name, e))
    if dest.exists():
        part.unlink(missing_ok=True)
        raise ValueError("файл уже есть, не перезаписываю: %s" % dest)
    os.replace(part, dest)
    return {"ok": True, "path": str(dest), "name": dest.name, "chapter": folder.name}


class H(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print("[http]", fmt % args, flush=True)

    def _send(self, code, body: bytes, ctype="application/json; charset=utf-8", cache=False, cors=False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "max-age=60" if cache else "no-store")
        if cors:
            origin = self.headers.get("Origin") or ""
            if origin.startswith("moz-extension://"):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200, cors=False):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), cors=cors)

    def _extension_add_ok(self) -> bool:
        from .link_queue import extension_may_add
        return extension_may_add(self.headers.get("Origin") or "", self.headers.get("Host") or "")

    def do_OPTIONS(self):
        path = urlparse(self.path).path
        if path == "/api/link-queue" and self._extension_add_ok():
            self.send_response(204)
            origin = self.headers.get("Origin") or ""
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send_thumb(self, path: Path):
        """Долгий кеш: версия уже в URL (?v=), плюс ETag и Last-Modified на сам файл."""
        from email.utils import formatdate
        st = path.stat()
        etag = f'W/"{st.st_mtime_ns:x}-{st.st_size:x}"'
        inm = self.headers.get("If-None-Match")
        if inm and etag in {part.strip() for part in inm.split(",")}:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "public, max-age=604800")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=604800")
        self.send_header("ETag", etag)
        self.send_header("Last-Modified", formatdate(st.st_mtime, usegmt=True))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def _local_only(self) -> bool:
        origin = self.headers.get("Origin")
        return origin is None or origin.endswith("//" + self.headers.get("Host", ""))

    def do_GET(self):
        path = unquote(urlparse(self.path).path)
        try:
            if path in ("/", "/index.html"):
                return self._send(200, (HERE / "static" / "index.html").read_bytes(), "text/html; charset=utf-8")
            if path == "/api/printers":
                return self._json({"ok": True, "printers": printers()})
            if path == "/api/chapters":
                return self._json(chapters_payload())
            if path.startswith("/api/chapter/"):
                return self._json(chapter_info(find_item(path.rsplit("/", 1)[-1]), full=True))
            if path == "/api/parse":
                from .run import parse_link
                q = parse_qs(urlparse(self.path).query)
                return self._json(parse_link((q.get("url") or [""])[0]))
            if path == "/api/library":
                return self._json(lib_now())
            if path == "/api/title-info":
                return self._json(title_info_payload((parse_qs(urlparse(self.path).query).get("url") or [""])[0]))
            if path.startswith("/vcover/") and path.endswith(".jpg"):  # t290: обложка тома
                pid, vid = path[len("/vcover/"):-4].split("/", 1)
                f = _cv_file(pid, vid)
                return self._send(200, f.read_bytes(), "image/jpeg") if f.is_file() else self._json({}, 404)
            if path == "/api/chapter-pages":  # t290: число страниц главы (для выбора обложки)
                nm = (parse_qs(urlparse(self.path).query).get("name") or [""])[0]
                return self._json({"name": nm, "pages": len(list_pages(find_chapter(Path(nm).name), include_excluded=True))})
            if path.startswith("/poster/") and path.endswith(".jpg"):
                f = library.poster_path(CFG["out"], Path(path[len("/poster/"):-4]).name)
                if _cv_file(f.parent.name).is_file():  # t290: своя обложка важнее автоматической
                    f = _cv_file(f.parent.name)
                return self._send(200, f.read_bytes(), "image/jpeg") if f.is_file() else self._json({}, 404)
            if path.startswith("/ppreview/") and path.endswith(".jpg"):
                f = library.projects_dir(CFG["out"]) / "_preview" / Path(path).name
                return self._send(200, f.read_bytes(), "image/jpeg") if f.is_file() else self._json({}, 404)
            if path == "/api/auth":
                return self._json({"sites": auth_list()})
            if path == "/api/site-requests":
                return self._json({"requests": requests_payload(),
                                   "webhook_configured": bool(site_requests.load_config().get("bot_webhook_url"))})
            if path == "/api/library/rev":
                rev = library.cheap_rev(CFG["input"], CFG["out"])
                schedule_library_sync(rev)
                return self._json({"rev": rev})
            if path == "/api/trash":
                return self._json({"ok": True, "items": trash.list_trash(CFG["out"]), "root": str(trash.trash_root(CFG["out"]))})
            if path == "/api/print/settings":
                from . import duplex
                from . import printer_profiles as _pp
                from .printing import resolve_printer
                qs = parse_qs(urlparse(self.path).query)
                want_raw = (qs.get("printer") or [None])[0]
                want = resolve_printer(want_raw) if want_raw else (resolve_printer(None) or (printers()[0]["name"] if printers() else None))
                st = duplex.effective_settings(want)
                prof = _pp.match_profile(want)
                from .print_calibration import catalog as _cal_catalog
                return self._json({"settings": st, "auto_supported": duplex.supports_auto(want), "printer": want,
                                   "profile_id": (prof or {}).get("id"), "back_order_source": "profile" if (prof and prof.get("back_order")) else "global",
                                   "calibration_profiles": _cal_catalog(st.get("calibration_profiles"))})
            if path == "/api/print/pending":
                from . import duplex
                return self._json({"pending": duplex.pending_ordered(CFG["out"]), "current": duplex.current_id(CFG["out"]),
                                   "boot": duplex.BOOT_ID})
            if path == "/api/print/status":
                from . import duplex, printjobs
                return self._json(printjobs.status(find_printer_name(), duplex.pending_ordered(CFG["out"])))
            if path == "/static/printbar.js":
                return self._send(200, (HERE / "static" / "printbar.js").read_bytes(), "text/javascript; charset=utf-8")
            if path == "/api/pipeline":
                return self._json(pipeline_api({"op": "state"}))
            if path == "/api/busy":
                return self._json(busy_payload())
            if path in ("/queue", "/queue/"):
                return self._send(200, (HERE / "static" / "queue.html").read_bytes(), "text/html; charset=utf-8")
            if path == "/api/queue":
                return self._json(queue_payload())
            if path == "/api/queue/counts":
                return self._json(queue().counts())
            if path == "/api/layout-settings":
                return self._json(layout_settings_get())
            if path == "/api/sessions":
                sd = CFG["out"].parent / "sessions"
                ss = [x for x in (_read_json(f) for f in sorted(sd.glob("ss-*.json"))) if x] if sd.is_dir() else []
                ss.sort(key=lambda x: x.get("updated_at") or "", reverse=True)
                from . import duplex
                seen = set()
                for x in ss:
                    x["print_pending"] = pending_for((x.get("state") or {}).get("cur"))
                    if x.get("status") != "closed":
                        seen |= {p["id"] for p in x["print_pending"]}
                orphan = [pending_view(r) for r in duplex.active_pending(CFG["out"]) if r["id"] not in seen]
                return self._json({"ok": True, "sessions": ss, "orphan_pending": orphan})
            if path in ("/api/bot-tasks/live", "/api/bot-tasks/live-img"):
                qs = parse_qs(urlparse(self.path).query)
                tid = (qs.get("id") or [""])[0]
                if path.endswith("live"):
                    return self._json(bot_live(tid))
                b = bot_live_img(tid, (qs.get("k") or [""])[0], int((qs.get("h") or ["700"])[0]))
                return self._send(200, b, "image/jpeg") if b else self._json({}, 404)
            if path == "/api/bot-tasks":
                from . import bottasks
                nm = (parse_qs(urlparse(self.path).query).get("name") or [None])[0]
                return self._json({"ok": True, "tasks": [bottasks.view(t) for t in bottasks.list_tasks(CFG["out"], nm)]})
            if path == "/api/progress":
                return self._json(progress_payload())
            if path.startswith("/api/job/"):
                jid = path.rsplit("/", 1)[-1]
                job = JOBS.get(jid)
                if not job and queue():
                    try:
                        t = queue().get(jid)
                    except KeyError:
                        t = None
                    if t and (t["state"] in tasks.FINAL or t["state"] == "paused"):
                        job = {"id": jid, "state": "done", "stage": "done", "done": 0, "total": 0,
                               "log": t.get("log_tail") or [], "task": t["id"],
                               "result": t.get("result") or {"ok": False, "error": t["state"],
                                                             "message": tasks.LABEL[t["state"]]}}
                    elif t:
                        v = queue().view(t)
                        job = {"id": jid, "state": "running", "stage": "queued", "done": 0, "total": 0, "task": t["id"],
                               "log": [f"в очереди: {v['state_label']}" + (f", впереди {v['position']}" if v.get("position") else "")]}
                return self._json(job) if job else self._json({"error": "нет задачи"}, 404)
            if path.startswith("/thumb/") and path.endswith(".jpg"):
                t = thumb_path(find_chapter(path[len("/thumb/"):-4]))
                return self._send_thumb(t) if t else self._json({}, 404)
            if path == "/api/pages/deleted":
                try:
                    from urllib.parse import parse_qs as _pq
                    return self._json({"ok": True, **deleted_view((_pq(urlparse(self.path).query).get("chapter") or [""])[0])})
                except (ValueError, OSError) as e:
                    return self._json({"ok": False, "error": str(e), "message": str(e)}, 400)
            if path.startswith("/dthumb/") and path.endswith(".jpg"):
                from urllib.parse import unquote as _uq
                ch, _, sn = path[len("/dthumb/"):-4].partition("/")
                ch, sn = _uq(ch), _uq(sn)
                if ch.startswith("xextra-"):
                    bid = ch[len("xextra-"):]
                    f = library.bundle_extra_dir(CFG["out"], bid) / DELETED_DIR / sn
                    bad = not bid or not sn or "/" in sn or "\\" in sn or ".." in (bid, sn) or "/" in bid or "\\" in bid
                else:
                    f = CFG["input"] / ch / DELETED_DIR / sn
                    bad = not ch or not sn or "/" in sn or ".." in (ch, sn)
                if bad or not f.is_file():
                    return self._json({}, 404)
                import io

                from PIL import Image
                with Image.open(f) as im:
                    im = im.convert("RGB")
                    im.thumbnail((150, 220))
                    bio = io.BytesIO()
                    im.save(bio, "JPEG", quality=80)
                return self._send(200, bio.getvalue(), "image/jpeg")
            if path.startswith("/pthumb/") and path.endswith(".jpg"):
                ch, n = path[len("/pthumb/"):-4].rsplit("/", 1)
                it = find_item(ch)
                if isinstance(it, dict):
                    t = page_thumb(CFG["input"] / it["chapters"][0], int(n), bundle_pages(it, True), it["id"])
                else:
                    t = page_thumb(it, int(n))
                return self._send(200, t.read_bytes(), "image/jpeg", cache=True) if t else self._json({}, 404)
            if path.startswith("/ppage/") and path.endswith(".jpg"):
                ch, n = path[len("/ppage/"):-4].rsplit("/", 1)
                it = find_item(ch)
                if isinstance(it, dict):
                    t = page_thumb(CFG["input"] / it["chapters"][0], int(n), bundle_pages(it, True), it["id"], (700, 1000), "v")
                else:
                    t = page_thumb(it, int(n), size=(700, 1000), prefix="v")
                return self._send(200, t.read_bytes(), "image/jpeg", cache=True) if t else self._json({}, 404)
            if path.startswith("/files/"):
                target = (CFG["out"] / path[len("/files/"):]).resolve()
                if CFG["out"].resolve() not in target.parents or not target.is_file():
                    return self._json({"error": "not found"}, 404)
                ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
                return self._send(200, target.read_bytes(), ctype)
            return self._json({"error": "not found"}, 404)
        except KeyError as e:
            return self._json({"error": str(e)}, 404)
        except Exception as e:
            traceback.print_exc()
            return self._json({"error": str(e)}, 500)

    def _enqueue_download(self, sub: str, body: dict, pid: str | None) -> dict:
        q = queue()
        keep = ("url", "chapter", "volume", "volumes", "project")
        params = {k: body.get(k) for k in keep if body.get(k) is not None}
        if sub == "update":
            lib = library.load(CFG["out"])
            title = "Обновить: " + (lib["projects"].get(pid) or {}).get("title", pid)
            params["project"] = pid
        else:
            title, pid = run_title(params["url"], params)
        t = q.add("download", title, params, sub=sub, project=pid, start=body.get("start"))
        v = q.view(t)
        return {"ok": True, "job": t["job"], "task": t["id"], "state": t["state"], "state_label": v["state_label"],
                "position": v.get("position", 0), "not_before": t.get("not_before"), "title": title,
                "print_task": None}

    def do_POST(self):
        path = urlparse(self.path).path
        ext_add = path == "/api/link-queue" and self._extension_add_ok()
        if not self._local_only() and not ext_add:
            return self._json({"error": "forbidden origin"}, 403)
        try:
            body = self._body()
            if path == "/api/link-queue":
                op = str(body.get("op") or ("add" if body.get("url") else "list"))
                if ext_add and op != "add":
                    return self._json({"ok": False, "error": "forbidden origin", "message": "расширению доступно только добавление"}, 403, cors=True)
                try:
                    return self._json(link_queue_handle(body), cors=ext_add)
                except ValueError as e:
                    return self._json({"ok": False, "error": str(e), "message": str(e)}, 400, cors=ext_add)
            if path == "/api/build":
                d = find_item(body["chapter"])
                opts = opts_from(body)
                jid, job = new_job("build")
                nm = d["id"] if isinstance(d, dict) else d.name
                job["names"] = [nm]
                job["title"] = "Сборка: " + nm
                run_job(job, lambda: {"ok": True, "problems": build_item(
                    d, opts, lambda *x: job["log"].append(" ".join(map(str, x))), _progress(job))["problems"],
                    "chapter": nm})
                return self._json({"ok": True, "job": jid})
            if path == "/api/layout":
                # t286: динамическая сборка в рабочую папку главы (WORK_KEY). Тот же отпечаток — из кеша.
                # force=true («Пересобрать раскладку») игнорирует кеш этого ключа; старая сборка уходит в корзину.
                # Сборка зафиксирована печатью / ждёт оборота — force получает 409, без force отдаём как есть.
                code, payload = layout_api(body)
                return self._json(payload, code)
            if path == "/api/signature":
                try:
                    nm = str(body["chapter"]) if body.get("chapter") else None
                    if "default" in body and body["default"] not in (None, ""):
                        sig_set_default(body["default"])
                    if nm and "override" in body:
                        sig_set_override(nm, body["override"])
                    return self._json({"ok": True, **sig_info(nm)})
                except (ValueError, KeyError) as e:
                    return self._json({"ok": False, "error": str(e), "message": str(e)}, 400)
            if path == "/api/align":
                try:
                    nm = str(body["chapter"])
                    if "set" in body or "shift" in body or "align_outer" in body:
                        return self._json({"ok": True, **align_set(nm, body)})
                    return self._json({"ok": True, **align_info(nm)})
                except (ValueError, KeyError) as e:
                    return self._json({"ok": False, "error": str(e), "message": str(e)}, 400)
            if path == "/api/collage":
                try:
                    op = body.get("op") or "preview"
                    if op == "save":
                        return self._json(collage_save(body))
                    if op not in ("preview", "build"):
                        raise ValueError("op: preview или save")
                    return self._json(collage_preview(body))
                except (ValueError, KeyError, OSError, argparse.ArgumentTypeError) as e:
                    return self._json({"ok": False, "error": str(e), "message": str(e)}, 400)
            if path == "/api/cover":
                try:
                    nm = str(body["chapter"])
                    find_item(nm)
                    op = body.get("op") or "get"
                    imp = body.get("imposition")
                    if op == "set":
                        cover_set(nm, body.get("settings") or {})
                    elif op == "upload":
                        ref = cover_upload(nm, body.get("slot"), body.get("name") or "", body.get("data") or "")
                        cover_set(nm, {body["slot"]: ref})
                    elif op == "build":
                        return self._json({"ok": True, **cover_build(nm, imp)})
                    elif op == "print":
                        blk = pending_ack_block(body, bool(body.get("dry_run", True)))
                        if blk:
                            return self._json(*blk)
                        return self._json({"ok": True, **cover_print(nm, body)})
                    elif op == "measure":
                        spine_measure(nm, body.get("mm"), imp)
                    elif op != "get":
                        raise ValueError("op: get|set|upload|build|print|measure")
                    return self._json({"ok": True, **cover_info(nm, imp)})
                except (ValueError, KeyError, OSError) as e:
                    return self._json({"ok": False, "error": str(e), "message": str(e)}, 400)
            if path == "/api/marks":
                try:
                    nm = str(body["chapter"])
                    dname, man, out = reprint_resolve(body)
                    plan = leaves_plan(nm, dname, man)
                    mode = body.get("mode") or plan["imposition"]
                    op = body.get("op") or "get"
                    if op == "get":
                        mk = marks_get(nm, mode)
                    elif op == "set":
                        mk = marks_set(nm, mode, body.get("side"), body.get("mark"))
                        session_mark(nm, mode, body.get("side"), body.get("mark"))
                    elif op == "reset":
                        mk = marks_set(nm, mode, reset=True)
                    else:
                        raise ValueError("op: get|set|reset")
                    return self._json({"ok": True, "mode": mode, "marks": mk, **marks_summary(plan, mk)})
                except (ValueError, KeyError) as e:
                    return self._json({"ok": False, "error": str(e), "message": str(e)}, 400)
            if path in ("/api/split/candidates", "/api/split/bulk", "/api/split/mark"):
                try:
                    if path.endswith("candidates"):
                        r = split_candidates(str(body["name"]), str(body.get("scope") or "item"))
                    elif path.endswith("bulk"):
                        o = str(body.get("order") or "").lower()
                        r = split_bulk(body.get("picks") or [], o if o in ("ltr", "rtl") else None, body.get("trim", True) is not False)
                    else:
                        r = split_mark(str(body["chapter"]), body.get("names") or [], body.get("nosplit", True) is not False)
                except (ValueError, OSError, KeyError) as e:
                    return self._json({"ok": False, "error": str(e), "message": str(e)}, 400)
                return self._json({"ok": True, **r})
            if path in ("/api/pages/delete", "/api/pages/restore", "/api/pages/split"):
                try:
                    if path.endswith("delete"):
                        r = delete_pages(body["chapter"], body.get("pages") or [])
                    elif path.endswith("split"):
                        r = split_pages(body["chapter"], body.get("pages") or [], body.get("order"), body.get("trim", True) is not False, bool(body.get("force")))
                    else:
                        r = restore_pages(body["chapter"], None if body.get("all") else (body.get("items") or []))
                except (ValueError, OSError) as e:
                    return self._json({"ok": False, "error": str(e), "message": str(e)}, 400)
                return self._json({"ok": True, **r})
            if path == "/api/exclude":
                try:
                    r = exclude_pages(body["chapter"], body.get("pages") or [], body.get("action", "exclude") != "restore")
                except ValueError as e:
                    return self._json({"ok": False, "error": str(e), "message": str(e)}, 400)
                return self._json({"ok": True, **r})
            if path in ("/api/sessions/save", "/api/sessions/close"):
                # именованные рабочие сессии: состояние (глава/склейка, раскладка, вид, выбор листов, исключённые, с какого листа продолжать)
                import uuid as _uuid
                sd = CFG["out"].parent / "sessions"
                sd.mkdir(parents=True, exist_ok=True)
                sid = str(body.get("id") or "")
                if sid and not re.fullmatch(r"ss-[0-9a-z-]+", sid):
                    raise ValueError("bad session id")
                f = sd / f"{sid}.json" if sid else None
                if f and f.is_file():
                    from .jsonstore import read_resilient
                    loaded, warn, blocked = read_resilient(f)
                    if blocked:
                        raise ValueError(warn or "сессия повреждена — не перезаписываю")
                    ss = loaded if isinstance(loaded, dict) else {}
                else:
                    ss = {}
                if path.endswith("close"):
                    if not ss:
                        raise KeyError("нет сессии")
                    ss["status"] = "closed" if not body.get("reopen") else "open"
                else:
                    if not sid:
                        sid = "ss-" + time.strftime("%Y%m%d-%H%M%S") + "-" + _uuid.uuid4().hex[:4]
                        f = sd / f"{sid}.json"
                        ss = {"id": sid, "created_at": time.strftime("%Y-%m-%d %H:%M:%S"), "status": "open"}
                    if body.get("name"):
                        ss["name"] = str(body["name"])[:120]
                    if isinstance(body.get("state"), dict):
                        _lib = library.load(CFG["out"])
                        _want = ss.get("project") or sess_state_project(_lib, ss.get("state"))  # у старых сессий - из прежнего состояния
                        _p = sess_state_check(_lib, body["state"], _want)  # ValueError -> 400, сессия не меняется
                        if not ss.get("project") and (_want or _p):
                            ss["project"] = _want or _p
                        _new, _old = body["state"], (ss.get("state") or {})
                        if not _new.get("cur") and _old.get("cur") and not body.get("clear"):
                            # t370: вышли из главы на страницу тайтла/плитки - последнее рабочее место не затираем
                            _new = {**_old, "nav": _new.get("nav", _old.get("nav")), "at_title": True}
                        else:
                            _new = {**_new, "at_title": False} if _new.get("cur") else _new
                        ss["state"] = _new
                        ss["saves"] = int(ss.get("saves") or 0) + 1
                    try:  # снимок незавершённой печати - на сервере, не только в браузере
                        pp = pending_for((ss.get("state") or {}).get("cur"))
                        if pp or ss.get("print"):
                            ss["print"] = {"saved_at": time.strftime("%Y-%m-%d %H:%M:%S"), "pending": pp}
                    except Exception as e:  # noqa: BLE001
                        print("[sessions] print snapshot:", e, flush=True)
                    if body.get("leave"):
                        ss["left_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                ss["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                from .jsonstore import write_json
                write_json(f, ss, backups=True)
                return self._json({"ok": True, "session": ss})
            if path == "/api/jobs/cancel":
                j = JOBS.get(str(body.get("id")))
                if not j:
                    raise KeyError("нет задачи")
                if j.get("stage") != "queued" and j.get("kind") not in ("upscale", "process"):  # t306/t468: апскейл и обработку можно остановить на ходу
                    raise ValueError("задача уже выполняется — отменить можно только ожидающую в очереди обработки")
                j["cancel"] = True
                j["pause"] = False
                j["paused"] = False
                ctrl = PROC_CTRL.get(j.get("id"))
                if ctrl:
                    ctrl.wake()
                with PROC_CV:
                    PROC_CV.notify_all()
                return self._json({"ok": True})
            if path == "/api/collections/create":
                rec = library.make_collection(CFG["out"], list(body.get("chapters") or []), body.get("title"))
                return self._json({"ok": True, "bundle": rec})
            if path == "/api/collections/suggest":
                return self._json({"ok": True, "title": library.collection_suggest(library.load(CFG["out"]), list(body.get("chapters") or []))})
            if path == "/api/bundle/needs":
                return self._json(bundle_needs(str(body["name"])))
            if path == "/api/pipeline":
                return self._json(pipeline_api(body))
            if path == "/api/upscale":
                return self._json(up_api(body))
            if path == "/api/bundle/covers":
                return self._json(bundle_set_covers(str(body["name"]), bool(body.get("on"))))
            if path == "/api/bundle/slot":
                return self._json(bundle_upload_slot(str(body["name"]), str(body["slot"]), body["data_b64"], body.get("filename")))
            if path == "/api/replace-slot":
                import base64 as _b64
                raw = _b64.b64decode(str(body.get("data_b64") or "").split(",", 1)[-1])
                return self._json(save_replace_slot(str(body["name"]), str(body["slot"]), raw, body.get("filename")))
            if path == "/api/bundle/extra":
                return self._json(move_bundle_extra(str(body["name"]), int(body["page"]), int(body.get("dir") or body.get("direction") or 1)))
            if path == "/api/bot-tasks/assemble":
                return self._json(bot_assemble(str(body["id"])))
            if path == "/api/layout-settings":
                return self._json(layout_settings_set(body.get("values") or {}, body.get("reset")))
            if path.startswith("/api/bot-tasks/"):
                # задания боту: обложка (слоты лицевая/оборот/корешок/текст) и заполнители пустых страниц
                from . import bottasks
                op = path.rsplit("/", 1)[-1]
                if op == "create":
                    nm = str(body["name"])
                    item = bot_item(nm)
                    rel = layout_rel(nm, body["layout_key"]) if body.get("layout_key") and re.fullmatch(r"[0-9a-f]{12}", str(body["layout_key"])) else nm
                    bl = blank_info(_read_json(CFG["out"] / rel / "manifest.json") or {})
                    fill = {"needed": bl["count"] if body.get("fillers", True) else 0, "where": bl["where"],
                            "page_px": bl["page_px"], "dpi": bl["dpi"], "layout": rel, "suggest_end": True}
                    kind = body.get("kind") if body.get("kind") in ("cover", "filler") else "cover"
                    t = bottasks.create(CFG["out"], item, kind, dict(body.get("need") or {}), fill, body.get("notes") or "")
                    return self._json({"ok": True, "task": bottasks.view(t)})
                if op == "slot":
                    t = bottasks.load(CFG["out"], str(body["id"]))
                    pg = body.get("page")
                    pp = None
                    if pg:
                        allp = item_all_pages(find_item(t["item"]["name"]))
                        if not 1 <= int(pg) <= len(allp):
                            raise ValueError(f"страница 1..{len(allp)}")
                        pp = allp[int(pg) - 1]
                    t = bottasks.set_slot(CFG["out"], t["id"], str(body["slot"]), page=int(pg) if pg else None, page_path=pp,
                                          data_b64=body.get("data_b64"), filename=body.get("filename"), text=body.get("text"),
                                          clear=bool(body.get("clear")), source=str(body.get("source") or "user")[:20])
                    return self._json({"ok": True, "task": bottasks.view(t)})
                if op == "spine":
                    return self._json({"ok": True, "task": bottasks.view(bottasks.set_spine(CFG["out"], str(body["id"]), body.get("spine_mm")))})
                if op == "status":
                    return self._json({"ok": True, "task": bottasks.view(bottasks.set_status(CFG["out"], str(body["id"]), str(body["status"]), body.get("note") or ""))})
                if op == "result":
                    # результат бота обратно: доп. страница в конец склейки (bundle_extras) - без перезаписи
                    import base64 as _b64
                    t = bottasks.load(CFG["out"], str(body["id"]))
                    if body.get("kind") != "extra_page":
                        raise ValueError("kind: extra_page (части обложки - через /api/bot-tasks/slot)")
                    lib = library.load(CFG["out"])
                    bid = t["item"]["name"]
                    if bid not in lib["bundles"]:
                        raise ValueError("доп. страницы пока только для склеек (сначала склейте главу в склейку)")
                    d = library.bundle_extra_dir(CFG["out"], bid)
                    d.mkdir(parents=True, exist_ok=True)
                    fn = re.sub(r"[^0-9A-Za-z._-]+", "_", str(body.get("filename") or "filler.jpg"))[-60:]
                    pth = d / fn
                    k = 1
                    while pth.exists():
                        pth = d / f"{Path(fn).stem}_{k}{Path(fn).suffix}"
                        k += 1
                    pth.write_bytes(_b64.b64decode(str(body["data_b64"]).split(",", 1)[-1]))
                    names = list(lib["bundles"][bid].get("extra_pages") or []) + [pth.name]
                    library.set_bundle_extra_pages(CFG["out"], bid, names)
                    t["results"].append({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "kind": "extra_page", "file": str(pth)})
                    bottasks.save(CFG["out"], t)
                    return self._json({"ok": True, "file": pth.name, "extra_pages": names, "task": bottasks.view(t)})
                raise KeyError("bot-tasks: create|slot|spine|status|result")
            if path == "/api/merge":
                rec = library.make_bundle(CFG["out"], list(body.get("chapters") or []), body.get("title") or None)
                return self._json({"ok": True, "bundle": rec})
            if path == "/api/delete/plan":
                return self._json({"ok": True, **delete_plan(list(body.get("names") or []))})
            if path == "/api/delete":
                if body.get("confirm") is not True:
                    return self._json({"error": "нужно подтверждение"}, 400)
                pl = delete_plan(list(body.get("names") or []))
                if pl["blocked"]:
                    return self._json({"error": "сейчас в очереди/качается: " + "; ".join(
                        f"{k} — {v}" for k, v in pl["blocked"].items()), "blocked": pl["blocked"]}, 409)
                names = [x["name"] for k in ("chapters", "bundles") for x in pl[k]]
                return self._json(trash.delete_items(CFG["input"], CFG["out"], names))
            if path == "/api/delete-sheets":
                if body.get("confirm") is not True:
                    return self._json({"error": "нужно подтверждение"}, 400)
                name = str(body["chapter"])
                bl = delete_conflicts([name])
                if bl:
                    return self._json({"error": "сейчас в очереди: " + bl[name], "blocked": bl}, 409)
                return self._json(trash.delete_sheets(CFG["out"], name, list(body.get("sheets") or [])))
            if path == "/api/trash/restore":
                return self._json(trash.restore(CFG["input"], CFG["out"], str(body["id"])))
            if path == "/api/projects/merge-plan":
                return self._json({"ok": True, **library.merge_plan(library.load(CFG["out"]), list(body.get("projects") or []),
                                                                    str(body.get("target") or ""))})
            if path == "/api/projects/merge":
                if body.get("confirm") is not True:
                    return self._json({"error": "нужно подтверждение"}, 400)
                return self._json(library.merge_projects(CFG["out"], list(body.get("projects") or []),
                                                         str(body.get("target") or ""), body.get("title")))
            if path == "/api/projects/unmerge":
                return self._json(library.unmerge_projects(CFG["out"], str(body["project"])))
            if path.startswith("/api/folders/"):
                return self._json(library.folder_op(CFG["out"], path.rsplit("/", 1)[1], body))
            if path == "/api/library/move":
                library.move(CFG["out"], list(body.get("chapters") or []), str(body["project"]), body.get("volume"))
                return self._json({"ok": True})
            if path == "/api/library/rename":
                library.rename(CFG["out"], body["kind"], body["id"], body.get("title", ""), body.get("project"))
                return self._json({"ok": True})
            if path == "/api/library/volume":
                return self._json({"ok": True, "id": library.add_volume(CFG["out"], body["project"], body["title"])})
            if path == "/api/library/project":
                if body.get("url"):
                    # key из окна «Новый проект» не обязателен: create_project_from_url сам вызовет title_info.
                    # Если разбор уже есть в TITLE_CACHE, title_info_payload заполнит его снова тем же путём.
                    got = create_project_from_url(str(body.get("url") or ""), str(body.get("title") or ""),
                                                   str(body.get("key") or ""))
                    if not got.get("ok"):
                        return self._json(got, 400)
                    if got.get("exists"):
                        return self._json({"ok": False, "error": "exists",
                                           "existing": {"id": got["id"], "title": got["title"]},
                                           "message": f"проект с этой ссылкой уже есть: «{got['title']}»"}, 409)
                    return self._json({"ok": True, "id": got["id"], "title": got["title"]})
                return self._json({"ok": True, "id": library.add_project(CFG["out"], body["title"])})
            if path == "/api/project/refresh-info":
                try:
                    return self._json({"ok": True, **library.enrich(CFG["out"], CFG["input"], str(body["project"]),
                                                                    log=lambda *x: None, force_poster=bool(body.get("poster")))})
                except AuthRequired as e:
                    return self._json({"ok": False, "error": "auth_required", "message": str(e), "auth": e.info()})
            if path == "/api/project/delete-plan":  # t291
                return self._json({"ok": True, **project_delete_plan(str(body["project"]))})
            if path == "/api/project/delete":  # t291: мягкое удаление проекта в корзину (восстановимо)
                if body.get("confirm") is not True:
                    return self._json({"error": "нужно подтверждение"}, 400)
                pid = str(body["project"])
                pl = project_delete_plan(pid)
                if pl["blocked"]:
                    return self._json({"error": "сейчас занято: " + "; ".join(f"{k} — {v}" for k, v in pl["blocked"].items()),
                                       "blocked": pl["blocked"]}, 409)
                names = [x["name"] for k in ("chapters", "bundles", "bundles_auto") for x in pl[k]]
                res = trash.delete_items(CFG["input"], CFG["out"], names, note="проект «%s»" % pl["project"]["title"], project=pid)
                try:
                    if queue():
                        queue().set_schedule(pid, False, None, None)
                except Exception:  # noqa: BLE001 — расписание проекта не должно ломать удаление
                    traceback.print_exc()
                return self._json(res)
            if path == "/api/project/cover":  # t290
                return self._json(project_cover(body))
            if path == "/api/project/settings":
              try:
                pr = library.set_project(CFG["out"], str(body["project"]), body.get("title"),
                                         body.get("url") if "url" in body else None)
                return self._json({"ok": True, "project": {k: pr.get(k) for k in ("id", "title", "url", "url_auto")}})
              except AuthRequired as e:
                return self._json({"ok": False, "error": "auth_required", "message": str(e), "auth": e.info()})
            if path == "/api/update":
                from . import update as upd
                pid = str(body["project"])
                if not body.get("plan"):
                    return self._json(self._enqueue_download("update", body, pid))
                jid, job = new_job("update")
                job["projects"] = [pid]
                lg = lambda *x: job["log"].append(" ".join(map(str, x)))  # noqa: E731
                if body.get("plan"):
                    run_job(job, lambda: {"ok": True, "plan": upd.make_plan(pid, CFG["input"], CFG["out"], log=lg)})
                return self._json({"ok": True, "job": jid})
            if path == "/api/library/hidden":
                library.set_hidden(CFG["out"], body["chapter"], bool(body.get("hidden")))
                return self._json({"ok": True})
            if path == "/api/auth":
                # значения только принимаем и пишем в print_layout/auth/<домен>.json; наружу — сводка без значений
                st = auth.save(str(body.get("domain") or ""), cookie=body.get("cookie") or None,
                               token=body.get("token") or None, refresh_token=body.get("refresh_token") or None,
                               email=body.get("email") or None, password=body.get("password") or None)
                chk = check_site_auth(st["domain"])
                print(f"[auth] сохранён вход для {st['domain']} (cookie: {st.get('has_cookie')}, "
                      f"token: {st.get('has_token')}, refresh: {st.get('has_refresh_token')}, "
                      f"проверка: {None if chk is None else chk.get('ok')})", flush=True)
                return self._json({"ok": True, "status": auth.status(st["domain"]) | {"cookie_report": st.get("cookie_report")},
                                   "check": chk})
            if path == "/api/auth/check":
                return self._json({"ok": True, "check": check_site_auth(str(body.get("domain") or "")),
                                   "status": auth.status(str(body.get("domain") or ""))})
            if path == "/api/site-requests/resend":
                return self._json({"ok": True, "request": site_requests.notify(body["id"])})
            if path == "/api/site-requests/status":
                return self._json({"ok": True, "request": site_requests.set_status(body["id"], body["status"],
                                                                                   body.get("message"))})
            if path == "/api/run":
                url = normalize_url(body.get("url"))
                if not url.startswith("https://"):
                    return self._json({"error": "это не похоже на ссылку на главу"}, 400)
                if not body.get("probe"):
                    body["url"] = url
                    return self._json(self._enqueue_download("run", body, None))
                from .run import run_url
                o = opts_from(body)
                jid, job = new_job("run")
                run_job(job, lambda: run_url(url, rtl=o.rtl, reading=o.reading, size=o.size, book_format=o.book_format, marks=o.marks, chapter=body.get("chapter") or None,
                                             volume=str(body.get("volume") or "").strip() or None,
                                             probe=bool(body.get("probe")), merge_volume=bool(body.get("merge_volume")),
                                             margin_mm=o.margin_mm, spreads_alone=o.spreads_alone, page_numbers=o.page_numbers, side_marks=o.side_marks,
                                             cover=o.cover, cover_style=o.cover_style, cover_page=o.cover_page,
                                             input_root=CFG["input"], out_root=CFG["out"], request_adapter=True,
                                             log=lambda *x: job["log"].append(" ".join(map(str, x))),
                                             progress=_progress(job)))
                return self._json({"ok": True, "job": jid})
            if path == "/api/queue/action":
                t = queue().action(str(body["id"]), str(body["action"]))
                if body.get("note") and t["state"] == "cancelled":
                    t["cancel_note"] = str(body["note"])[:80]
                    queue().save()
                return self._json({"ok": True, "task": queue().view(t)})
            if path == "/api/queue/settings":
                return self._json({"ok": True, "settings": queue().settings(body)})
            if path == "/api/queue/hold":
                queue().hold = (str(body.get("reason") or "перезапуск") if body.get("hold") else None)
                print(f"[queue] hold: {queue().hold}", flush=True)
                return self._json({"ok": True, "hold": queue().hold, **busy_payload()})
            if path == "/api/project/schedule":
                pid = str(body["project"])
                if pid not in library.load(CFG["out"])["projects"]:
                    raise KeyError(f"нет проекта {pid}")
                sc = queue().set_schedule(pid, bool(body.get("enabled")), body.get("time"), body.get("limit"))
                return self._json({"ok": True, "schedule": queue().schedule_view(pid) or sc})
            if path == "/api/printed/mark":
                rec = printed.set_mark(CFG["out"], str(body["name"]), bool(body.get("printed")), body.get("sheets"),
                                       body.get("note"))
                return self._json({"ok": True, "mark": rec})
            if path == "/api/print/preview":
                pname = str(body["chapter"])
                if body.get("layout_key"):
                    import re as _re
                    if not _re.fullmatch(r"[0-9a-f]{12}", str(body["layout_key"])):
                        return self._json({"error": "bad layout_key"}, 400)
                    pname = layout_rel(pname, body["layout_key"])
                return self._json({"ok": True, **print_preview(pname, body.get("sheets"))})
            if path == "/api/print/schedule":
                from .printing import opts_from as print_opts_from
                # запись появляется только по кнопке «Подтвердить печать по расписанию» (confirm=true)
                if body.get("confirm") is not True:
                    return self._json({"error": "нужно подтверждение кнопкой «Подтвердить печать по расписанию»"}, 400)
                name = str(body["chapter"])
                if body.get("layout_key"):  # t303: печатать ту же раскладку, что показана в превью (а не основную сборку)
                    import re as _re
                    if not _re.fullmatch(r"[0-9a-f]{12}", str(body["layout_key"])):
                        return self._json({"error": "bad layout_key"}, 400)
                    name = layout_rel(name, body["layout_key"])
                if WORK_KEY in name and layout_building(_chapter_of(name)):
                    return self._json({"error": "сборка этой главы сейчас пересобирается - подождите пару секунд и повторите"}, 409)
                man, sel = resolve_sheets(name, body.get("sheets"))
                lib = library.load(CFG["out"])
                q = queue()
                st, nb = q.resolve_start(body.get("start") or {"mode": "at", "at": body.get("at")})
                if not nb:
                    return self._json({"error": "для печати по расписанию укажите время (или «ночью»)"}, 400)
                if tasks.parse_t(nb) <= tasks.dt.datetime.now():
                    return self._json({"error": "это время уже прошло"}, 400)
                it = {"name": name, "title": item_title(lib, _chapter_of(name)), "sheets": sel, "count": len(sel), "total": man["sheets"],
                      "contact": "/files/" + quote(name) + "/" + quote(man["contact"]) if man.get("contact") else None}
                proj = (lib["bundles"].get(_chapter_of(name)) or lib["chapters"].get(_chapter_of(name)) or {}).get("project")
                _prn = pick_printer(body)
                t = q.add("print", f"Печать: {it['title']} — {len(sel)} лист.", {}, project=None, start=st,
                          state="scheduled", extra={"items": [it], "item_project": proj, "printer": _prn,
                                                    "confirmed_at": tasks.now_s(),
                                                    "duplex": body.get("duplex") if body.get("duplex") in ("off", "manual", "auto") else "off",
                                                    **print_opts_from(body),  # quality/mono только для этой печати
                                                    "confirmed_by": "кнопка «Подтвердить печать по расписанию»"})
                return self._json({"ok": True, "task": q.view(t)})
            if path == "/api/calib":
                op = body.get("op") or "get"
                if op == "get":
                    return self._json({"ok": True, **calib_get()})
                if op == "save":
                    return self._json({"ok": True, **calib_save(body.get("values") or {})})
                if op == "reset":  # только значения по умолчанию в форму; запись — кнопкой «Сохранить»
                    return self._json({"ok": True, "values": calib_defaults(), "defaults": calib_defaults(), "range_mm": 20})
                return self._json({"error": "op: get|save|reset"}, 400)
            if path == "/api/calib/test":
                if body.get("op") == "print":  # лицо тестового листа; оборот — штатной кнопкой «Перевернул» (ожидание переворота)
                    if not (CFG["out"] / CALIB_NAME / "manifest.json").is_file():
                        return self._json({"error": "сначала соберите тестовый лист"}, 400)
                    dry = bool(body.get("dry_run", True)) or CFG["force_dry"]
                    blk = pending_ack_block(body, bool(body.get("dry_run", True)))
                    if blk:
                        return self._json(*blk)
                    from .printing import opts_from as print_opts_from
                    r = duplex_print(CALIB_NAME, [1, 2], "manual", "front", dry, printer=pick_printer(body), title="Калибровочный лист", origin="калибровка", popts=print_opts_from(body))
                    return self._json({"ok": True, **r})
                return self._json({"ok": True, **calib_test_build()})
            if path == "/api/session":
                try:
                    return self._json({"ok": True, **session_api(body)})
                except (ValueError, KeyError) as e:
                    return self._json({"ok": False, "error": str(e), "message": str(e)}, 400)
            if path == "/api/leaves":
                try:
                    dname, man, out = reprint_resolve(body)
                    return self._json({"ok": True, **leaves_plan(body["chapter"], dname, man)})
                except ValueError as e:
                    return self._json({"ok": False, "error": str(e), "message": str(e)}, 400)
            if path == "/api/tetrads":
                # t347: состояние печати по тетрадям (get) / «остановиться» (stop) / «начать заход заново» (reset). Ничего не печатает.
                try:
                    dname, man, out = reprint_resolve(body)
                    dry = bool(body.get("dry")) or CFG["force_dry"]
                    tv = tetrad_view(body["chapter"], dname, man, dry)
                    if not tv:
                        return self._json({"ok": True, "available": False, "message": "печать по тетрадям - только для раскладки под сшивание"})
                    op = body.get("op") or "get"
                    if op in ("stop", "reset"):
                        from . import duplex, tetrads
                        run = tetrads.get(CFG["out"], tv["key"], tv["sig"], tv["total"], {r["id"] for r in duplex.active_pending(CFG["out"])})
                        (tetrads.stop if op == "stop" else tetrads.reset)(CFG["out"], run)
                        tv = tetrad_view(body["chapter"], dname, man, dry)
                    elif op != "get":
                        raise ValueError("op: get | stop | reset")
                    return self._json({**tv, "available": True})
                except ValueError as e:
                    return self._json({"ok": False, "error": str(e), "message": str(e)}, 400)
            if path == "/api/print/reprint-bad":
                try:
                    _prn = pick_printer(body)
                except ValueError as e:
                    return self._json({"error": str(e)}, 400)
                try:
                    dname, man, out = reprint_resolve(body)
                    pages = list(body.get("pages") or [])
                    if body.get("use_marks"):
                        lp = leaves_plan(body["chapter"], dname, man)
                        ms = marks_summary(lp, marks_get(str(body["chapter"]), body.get("mode") or lp["imposition"]))
                        pages = sorted(set(int(x) for x in pages) | set(ms["bad_pages"]))
                        if not pages:
                            raise ValueError("нет листов с 👎 и номеров страниц")
                    plan0 = bad_pages_plan(body["chapter"], dname, man, pages, printer=body.get("printer"))
                except ValueError as e:
                    return self._json({"ok": False, "error": str(e), "message": str(e)}, 400)
                op = body.get("op") or "preview"
                if op == "preview":
                    return self._json({"ok": True, **plan0})
                if op != "print":
                    return self._json({"error": "op: preview|print"}, 400)
                dry = bool(body.get("dry_run", True)) or CFG["force_dry"]
                blk = pending_ack_block(body, bool(body.get("dry_run", True)))
                if blk:
                    return self._json(*blk)
                nm = dname.split("/")[1] if dname.startswith("_cache/") else dname
                r = duplex_print(dname, plan0["sides"], "manual", "front", dry, printer=_prn, origin="перепечатка плохих",
                                 title=item_title(library.load(CFG["out"]), nm) + " · перепечатка",
                                 popts={"quality": body.get("quality"), "mono": body.get("mono")})
                return self._json({"ok": True, **plan0, **r})
            if path == "/api/print/reprint":
                from .printing import print_sheets, record_print, opts_from as print_opts_from
                try:
                    _prn = pick_printer(body)
                except ValueError as e:
                    return self._json({"error": str(e)}, 400)
                dname, man, out = reprint_resolve(body)
                op = body.get("op") or "info"
                if op == "info":
                    return self._json({"ok": True, **reprint_info(dname, man, out)})
                side_sel = body.get("sides")
                selp = None
                if side_sel is not None:
                    from . import duplex as _dxsel
                    have = {int(s["index"]) for s in man.get("sheet_list") or []}
                    picked = []
                    for x in side_sel:
                        try:
                            n = int(x)
                        except (TypeError, ValueError):
                            continue
                        if n in have and n not in picked:
                            picked.append(n)
                    try:
                        selp = _dxsel.selection_plan(picked, _dxsel.effective_settings(body.get("printer"))["back_order"])
                    except ValueError as e:
                        return self._json({"ok": False, "error": str(e), "message": str(e)}, 400)
                    if selp["kind"] == "both":
                        if op == "preview":
                            st = _dxsel.effective_settings(body.get("printer"))
                            return self._json({"ok": True, **selp,
                                               "instruction": _dxsel.instruction(st, selp["paper"])})
                        if op != "print":
                            return self._json({"error": "op: info|preview|print"}, 400)
                        dry = bool(body.get("dry_run", True)) or CFG["force_dry"]
                        blk = pending_ack_block(body, bool(body.get("dry_run", True)))
                        if blk:
                            return self._json(*blk)
                        nm = dname.split("/")[1] if dname.startswith("_cache/") else dname
                        r = duplex_print(dname, selp["sides"], "manual", "front", dry, printer=_prn,
                                         origin="допечатка", title=item_title(library.load(CFG["out"]), nm),
                                         popts=print_opts_from(body))
                        return self._json({"ok": True, **selp, **r})
                    side = selp["kind"]
                    leaves = selp["front_leaves"] if side == "front" else selp["back_leaves"]
                else:
                    side = body.get("side") or "back"
                    leaves = body.get("leaves") or []
                plan0 = reprint_plan(dname, man, out, side, leaves, printer=body.get("printer"))
                if selp:
                    plan0["summary"] = selp["summary"]
                    plan0["kind"] = selp["kind"]
                    plan0["front_leaves"] = selp["front_leaves"]
                    plan0["back_leaves"] = selp["back_leaves"]
                if op == "preview":
                    return self._json({"ok": True, **plan0})
                if op != "print":
                    return self._json({"error": "op: info|preview|print"}, 400)
                dry = bool(body.get("dry_run", True)) or CFG["force_dry"]
                blk = pending_ack_block(body, bool(body.get("dry_run", True)))
                if blk:
                    return self._json(*blk)
                popts = print_opts_from(body)
                png_of = {s["index"]: out / s["png"] for s in man["sheet_list"]}
                back = plan0["side"] == "back"
                lbl = "допечатка оборотов" if back else "перепечатка лиц"
                tr = None if dry else track_for(dname, man, [x for x in plan0["order"] if x], lbl, item_title(library.load(CFG["out"]), dname.split("/")[1] if dname.startswith("_cache/") else dname), popts, _prn)
                with LOCK:
                    plan = print_sheets([png_of[i] if i else None for i in plan0["order"]], printer=_prn, dry_run=dry, track=tr,
                                        title=f"{dname.split('/')[1] if dname.startswith('_cache/') else dname} {lbl} {[x for x in plan0['order'] if x]}",
                                        rotate180=plan0["rotate180"], quality=popts["quality"], mono=popts["mono"], back=back)
                plan["sheet_numbers"] = [x for x in plan0["order"] if x]
                plan["order"] = plan0["order"]
                if plan.get("sent"):
                    record_print(out, plan)
                    session_note(dname, plan, "reprint-back" if back else "reprint-face", plan0["side"])
                print("[print]", lbl, "DRY-RUN" if dry else "SENT", plan["command"], flush=True)
                return self._json({"ok": True, "plan": plan, **plan0})
            if path == "/api/print":
                from .printing import print_sheets, record_print
                try:
                    _prn = pick_printer(body)
                except ValueError as e:
                    return self._json({"error": str(e)}, 400)
                d = find_item(body["chapter"])
                dname = d["id"] if isinstance(d, dict) else d.name
                draft = body.get("build") == "draft"
                if draft:
                    body["duplex"] = "off"  # черновик — всегда односторонний
                    dname_item, dname = dname, dname + "/draft"
                title_nm = dname_item if draft else dname
                lk = body.get("layout_key")
                if lk:
                    import re as _re
                    if not _re.fullmatch(r"[0-9a-f]{12}", str(lk)):
                        return self._json({"error": "bad layout_key"}, 400)
                    dname = layout_rel(title_nm, lk) + ("/draft" if draft else "")
                    if lk == WORK_KEY and layout_building(title_nm):
                        return self._json({"error": "раскладка этой главы сейчас пересобирается - подождите пару секунд и повторите"}, 409)
                out = CFG["out"] / dname
                man = _read_json(out / "manifest.json")
                if not man:
                    return self._json({"error": "сначала соберите главу"}, 400)
                if not draft:
                    try:
                        forbid_title_sheet(man)
                    except ValueError as e:
                        return self._json({"error": str(e)}, 409)
                sel = body.get("sheets")
                if isinstance(sel, str):
                    from .send import parse_sheets
                    sel = parse_sheets(sel, man["sheets"]) if sel.strip() else None
                sel = [int(x) for x in sel] if sel else [s["index"] for s in man["sheet_list"]]
                if not draft:  # черновик печатается одной стороной — там пары не нужны
                    sel = whole_leaves(sel, man)
                dry = bool(body.get("dry_run", True)) or CFG["force_dry"]
                mode = body.get("duplex") if body.get("duplex") in ("off", "manual", "auto") else "off"
                tmeta = None
                if body.get("tetrad") is not None:
                    # t347: печать по тетрадям (сшивание): ОДНА тетрадь = лица её листов -> переворот -> обороты
                    if draft:
                        return self._json({"error": "печать по тетрадям - только для чистовой раскладки под сшивание"}, 400)
                    tv = tetrad_view(title_nm, dname, man, dry)
                    if not tv:
                        return self._json({"error": "печать по тетрадям - только для раскладки под сшивание"}, 400)
                    try:
                        tn = int(body["tetrad"])
                    except (TypeError, ValueError):
                        return self._json({"error": "tetrad: номер тетради"}, 400)
                    tt = next((x for x in tv["tetrads"] if x["t"] == tn), None)
                    if not tt:
                        return self._json({"error": f"тетради {tn} нет (в раскладке 1..{tv['total']})"}, 400)
                    wait = next((x for x in tv["tetrads"] if x["state"] == "front"), None)
                    if wait:
                        return self._json({"error": f"Тетрадь {wait['t']}/{tv['total']} ждёт переворота - сначала допечатайте её обороты "
                                                    "(или «Обороты не нужны»), потом следующую.", "need_flip": True, "tetrad": wait["t"]}, 409)
                    if tt["state"] == "done" and body.get("reprint_ok") is not True:
                        return self._json({"error": f"Тетрадь {tn}/{tv['total']} уже напечатана ({tt.get('back_at')}). Печатать ещё раз?",
                                           "need_confirm": "tetrad_done", "tetrad": tn}, 409)
                    sel, mode = list(tt["sheets"]), "manual"
                    tmeta = {"t": tn, "n": tv["total"], "key": tv["key"], "sig": tv["sig"], "leaves": tt["leaves"],
                             "chapter": title_nm, "layout_key": lk}
                blk = pending_ack_block(body, bool(body.get("dry_run", True)))
                if blk:
                    return self._json(*blk)
                lib = library.load(CFG["out"])
                from . import duplex as _dup_ds
                want_ds = bool(body.get("descreen")) if "descreen" in body else bool(_dup_ds.settings().get("descreen", False))
                block, notice = descreen_print_gate(man, want_ds)
                if block:
                    return self._json(block, 409)
                r = duplex_print(dname, sel, mode, "front", dry, printer=_prn, title=item_title(lib, title_nm),
                                 popts={"quality": body.get("quality"), "mono": body.get("mono"), "descreen": want_ds},
                                 front_chunk=int(body.get("front_chunk") or 0) if mode == "manual" else 0, tetrad=tmeta)
                out = {"ok": True, **r}
                if notice:
                    out["descreen_notice"] = notice
                return self._json(out)
            if path == "/api/printers":
                return self._json({"ok": True, "printers": printers()})
            if path == "/api/print/settings":
                from . import duplex
                from . import printer_profiles as _pp
                from .printing import resolve_printer
                st = duplex.save_settings(body)
                prn_raw = body.get("printer")
                prn = resolve_printer(prn_raw) if prn_raw else None
                if prn and body.get("back_order") in ("forward", "reverse"):
                    _pp.save_back_order(prn, body["back_order"])
                    st = duplex.effective_settings(prn)
                from .print_calibration import catalog as _cal_catalog
                return self._json({"ok": True, "settings": st, "printer": prn,
                                   "profile_id": ((_pp.match_profile(prn) or {}).get("id") if prn else None),
                                   "calibration_profiles": _cal_catalog(st.get("calibration_profiles"))})
            if path == "/api/print/clear-queue":
                # t355: сброс внутренней очереди панели; принтер/спулер не трогаются; только с подтверждением
                if body.get("confirm") is not True:
                    return self._json({"error": "очистка очереди только с подтверждением"}, 400)
                try:
                    return self._json({"ok": True, **print_queue_clear()})
                except OSError as e:
                    return self._json({"error": f"не удалось сохранить бэкап очереди, очередь не тронута: {e}"}, 500)
            if path == "/api/print/job":
                # «Пауза» / «Продолжить» / «Отмена задания» — только по кнопке в панели (отмена — с подтверждением)
                from . import printjobs
                if body.get("op") == "cancel" and body.get("confirm") is not True:
                    return self._json({"error": "отмена только с подтверждением"}, 400)
                return self._json({"ok": True, "job": printjobs.control(str(body.get("id")), str(body.get("op")))})
            if path == "/api/print/simulate":
                # имитация задания для проверки плашки: принтер и спулер не используются
                from . import printjobs
                name = body.get("chapter")
                meta = {"name": name, "title": body.get("title") or name, "side": body.get("side") or "односторонняя",
                        "printer": "имитация", "quality": "high", "color": "mono"}
                if name:
                    man = _read_json(CFG["out"] / name / "manifest.json") or {}
                    sl = man.get("sheet_list", [])[: int(body.get("sheets") or 6)]
                    meta["sheets"] = [x["index"] for x in sl]
                    meta["previews"] = ["/files/" + quote(name) + "/" + quote(x["preview"]) for x in sl if x.get("preview")]
                return self._json({"ok": True, "job": printjobs.simulate(meta, body.get("sheets") or 6, body.get("sps") or 4,
                                                                         error_at=body.get("error_at"))})
            if path == "/api/print/flip":
                # «Перевернул, печатать обороты» (op=back) или «Отменить обороты» (op=cancel)
                from . import duplex
                rec = next((x for x in duplex.active_pending(CFG["out"]) if x["id"] == body.get("id")), None)
                if not rec:
                    raise KeyError("нет задачи, ждущей переворота")
                # t327: окно переворота и печать оборота привязаны к ТЕКУЩЕЙ записи (лицо которой напечатано последним
                # в этом запуске); всё остальное — только после явного «Возобновить <тайтл>» (resume_title = название)
                cur_id = duplex.current_id(CFG["out"])
                if body.get("op") == "resume":
                    if str(body.get("resume_title") or "") != str(rec.get("title") or ""):
                        return self._json({"error": f"Чтобы возобновить, подтвердите название печати: «{rec.get('title')}»",
                                           "need_confirm_title": rec.get("title")}, 409)
                    duplex.set_current(rec["id"])
                    print("[flip] возобновлена печать", rec["id"], rec.get("title"), "(явное подтверждение)", flush=True)
                    return self._json({"ok": True, "resumed": True, "pending": duplex.flip_view(CFG["out"], rec)})
                if body.get("op") != "cancel":
                    if rec["id"] != cur_id:
                        return self._json({"error": f"Печать «{rec.get('title')}» (лицо напечатано {rec.get('created_at')}) сейчас не "
                                                    f"активна: {duplex.stale_reason(rec)}. Обороты печатаются только для той печати, "
                                                    "лицо которой напечатано последним. Если нужно продолжить именно её — "
                                                    "кнопка «Возобновить».", "stale": True, "id": rec["id"],
                                           "title": rec.get("title")}, 409)
                    tm = rec.get("tetrad")
                    if tm and str(body.get("tetrad")) != str(tm["t"]):
                        return self._json({"error": f"Окно переворота показывает не ту тетрадь: сервер ждёт «{rec.get('title')}», "
                                                    f"Тетр. {tm['t']}/{tm['n']}. Обновите страницу.", "id": rec["id"],
                                           "title": rec.get("title"), "tetrad": tm["t"]}, 409)
                    if body.get("job_id") not in (None, rec["id"]) or \
                            (body.get("expect_title") is not None and str(body["expect_title"]) != str(rec.get("title") or "")):
                        return self._json({"error": f"Окно переворота показывает не ту печать: сервер ждёт «{rec.get('title')}». "
                                                    "Обновите страницу.", "id": rec["id"], "title": rec.get("title")}, 409)
                if body.get("op") == "cancel":
                    fin = duplex.finish_pending(CFG["out"], rec["id"], "cancelled")
                    return self._json({"ok": True, "pending": fin, **tetrad_close(rec, "cancelled")})
                dry = rec.get("dry_run") or bool(body.get("dry_run")) or CFG["force_dry"]
                fc = dict(rec.get("front_chunk") or {})
                if body.get("op") == "front_reprint":
                    # допечатка брака лицевой: после лица и до переворота - только указанные листы (номера по порядку лицевой)
                    if fc and not fc.get("done"):
                        raise ValueError("лицевая ещё на паузе - сначала допечатайте её до конца")
                    if (rec.get("chunk") or {}).get("sent"):
                        raise ValueError("оборот уже начат - допечатка лицевой невозможна")
                    fronts = rec.get("fronts") or rec.get("front_sheets") or []
                    raw = body.get("sheets")
                    if isinstance(raw, str):
                        raw = re.findall(r"\d+", raw)
                    leaves = sorted({int(x) for x in (raw or [])})
                    if not leaves:
                        raise ValueError("укажите листы, например: 3, 7, 12")
                    bad = [x for x in leaves if not 1 <= x <= len(fronts)]
                    if bad:
                        raise ValueError(f"листы {bad} вне 1..{len(fronts)}")
                    empty = [x for x in leaves if not fronts[x - 1]]
                    part = [fronts[x - 1] for x in leaves if fronts[x - 1]]
                    if not part:
                        raise ValueError("у этих листов лицевая пустая - печатать нечего")
                    from .printing import print_sheets, record_print, opts_from as print_opts_from
                    popts = print_opts_from(body, rec.get("print_opts"))
                    out = CFG["out"] / rec["name"]
                    man = _read_json(out / "manifest.json") or {}
                    png_of = {s["index"]: out / s["png"] for s in man.get("sheet_list", [])}
                    if any(i not in png_of for i in part):
                        raise ValueError("сборка изменилась после начала печати - листы не совпадают")
                    _prn = printer_from_pending(rec)
                    tr = None if dry else track_for(rec["name"], man, part, "лицевая (допечатка)", tetrad_title(rec.get("title"), rec.get("tetrad")), popts, _prn,
                                                    pending_flip=True)
                    with LOCK:
                        plan = print_sheets([png_of[i] for i in part], printer=_prn, dry_run=dry, track=tr,
                                            title=f"{rec['name']} допечатка лицевой: листы {', '.join(map(str, leaves))}",
                                            quality=popts["quality"], mono=popts["mono"])
                    plan["sheet_numbers"] = part
                    plan["order"] = part
                    if plan.get("sent"):
                        record_print(out, plan)
                        session_note(rec["name"], plan, "reprint-front", "front")
                    print("[print] допечатка лицевой", leaves, "DRY-RUN" if dry else "SENT", plan["command"], flush=True)
                    rl = list(rec.get("front_reprints") or [])
                    rl.append({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "leaves": leaves, "sides": part, "skipped_empty": empty,
                               "sent": bool(plan.get("sent")), "dry_run": bool(plan.get("dry_run"))})
                    return self._json({"ok": True, "plan": plan, "side": "front", "reprint": rl[-1],
                                       "pending": duplex.update_pending(CFG["out"], rec["id"], front_reprints=rl)})
                if body.get("op") in ("front", "front_continue"):
                    # пауза ЛИЦЕВОЙ (задаётся при запуске печати): front_continue - следующая порция; front + from=X - повтор с листа X
                    if not fc:
                        raise ValueError("лицевая печатается не порциями")
                    fronts = rec.get("fronts") or []
                    ftot = len(fronts)
                    if body.get("op") == "front_continue":
                        if fc.get("done"):
                            raise ValueError("лицевая уже допечатана - переверните пачку")
                        pos = int(fc.get("next") or 0)
                    else:
                        if body.get("chunk"):
                            n = int(body["chunk"])
                            if not 1 <= n <= 50:
                                raise ValueError("Пауза: порция 1..50 листов")
                            fc["n"] = n
                        pos = int(body.get("from") or 1) - 1
                        if not 0 <= pos < ftot:
                            raise ValueError(f"лист {pos + 1} вне 1..{ftot}")
                    fend = min(ftot, pos + int(fc["n"]))
                    part = fronts[pos:fend]
                    from .printing import print_sheets, record_print, opts_from as print_opts_from
                    popts = print_opts_from(body, rec.get("print_opts"))
                    out = CFG["out"] / rec["name"]
                    man = _read_json(out / "manifest.json") or {}
                    png_of = {s["index"]: out / s["png"] for s in man.get("sheet_list", [])}
                    if any(i and i not in png_of for i in part):
                        raise ValueError("сборка изменилась после начала печати - листы не совпадают")
                    last = fend >= ftot
                    _prn = printer_from_pending(rec)
                    tr = None if dry else track_for(rec["name"], man, part, "лицевая", tetrad_title(rec.get("title"), rec.get("tetrad")), popts, _prn,
                                                    pending_flip=last)
                    with LOCK:
                        plan = print_sheets([png_of[i] if i else None for i in part], printer=_prn, dry_run=dry, track=tr,
                                            title=f"{rec['name']} лицевая порция {pos + 1}-{fend} из {ftot}",
                                            quality=popts["quality"], mono=popts["mono"])
                    plan["sheet_numbers"] = [i for i in part if i]
                    plan["order"] = part
                    if plan.get("sent"):
                        record_print(out, plan)
                        session_note(rec["name"], plan, "print", "front")
                    print("[print] лицевая", f"порция {pos + 1}-{fend}/{ftot}", "DRY-RUN" if dry else "SENT", plan["command"], flush=True)
                    fc["sent"] = sorted(set(fc.get("sent") or []) | set(range(pos + 1, fend + 1)))
                    fc["next"] = fend
                    fc["done"] = bool(fc.get("done")) or last
                    fc.setdefault("log", []).append({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "from": pos + 1, "to": fend,
                                                     "sent": bool(plan.get("sent"))})
                    return self._json({"ok": True, "plan": plan, "paused": not fc["done"], "side": "front",
                                       "pending": duplex.update_pending(CFG["out"], rec["id"], front_chunk=fc)})
                if fc and not fc.get("done") and body.get("op") in ("back", "continue"):
                    raise ValueError("сначала допечатайте лицевую (пауза лицевой не закончена)")
                # Порции оборота (MP220 иногда берёт два листа): chunk=N - печать по N листов бумаги, следующая
                # порция по op=continue; op=back с from=X (1..len) - повторить с листа X. Лицевая не затронута.
                ch = dict(rec.get("chunk") or {})
                total = len(rec["backs"])
                if body.get("op") == "continue":
                    if not ch:
                        raise ValueError("оборот печатается не порциями")
                    pos = int(ch.get("next") or 0)
                else:
                    n = int(body.get("chunk") or 0)
                    if n:
                        if not 1 <= n <= 50:
                            raise ValueError("пауза: каждые 1..50 листов")
                        ch["n"] = n
                    elif body.get("from") is None:
                        ch = {}
                    pos = int(body.get("from") or 1) - 1
                    if ch and not 0 <= pos < total:
                        raise ValueError(f"лист {pos + 1} вне 1..{total}")
                if body.get("op") not in ("back", "continue"):
                    raise ValueError("op: back | continue | cancel")
                if ch:
                    end = min(total, pos + int(ch["n"]))
                    part_backs = rec["backs"][pos:end]
                else:
                    pos, end, part_backs = 0, total, rec["backs"]
                if not rec["back_sheets"]:
                    fin = duplex.finish_pending(CFG["out"], rec["id"], "done")
                    return self._json({"ok": True, "pending": fin, **tetrad_close(rec, "done")})
                from .printing import print_sheets, record_print, opts_from as print_opts_from
                popts = print_opts_from(body, rec.get("print_opts"))  # по умолчанию — как у лицевых
                out = CFG["out"] / rec["name"]
                man = _read_json(out / "manifest.json") or {}
                png_of = {s["index"]: out / s["png"] for s in man.get("sheet_list", [])}
                if any(i and i not in png_of for i in part_backs):
                    raise ValueError("сборка изменилась после печати лицевых — обороты не совпадут")
                _prn = printer_from_pending(rec)
                tr = None if dry else track_for(rec["name"], man, part_backs, "обороты", tetrad_title(rec.get("title"), rec.get("tetrad")), popts, _prn)
                with LOCK:
                    plan = print_sheets([png_of[i] if i else None for i in part_backs], printer=_prn, dry_run=dry, track=tr,
                                        title=f"{rec['name']} обороты" + (f" листы {pos + 1}-{end} из {total}" if ch else ""), rotate180=bool(rec["settings"].get("back_rotate")) != portrait_sheet(man),
                                        quality=popts["quality"], mono=popts["mono"], back=True)
                plan["sheet_numbers"] = [i for i in part_backs if i]  # в сессию - только реально отправленные
                plan["order"] = part_backs
                if plan.get("sent"):
                    record_print(out, plan)
                    session_note(rec["name"], plan, "back", "back")
                print("[print] обороты", f"листы {pos + 1}-{end}/{total}" if ch else "", "DRY-RUN" if dry else "SENT", plan["command"], flush=True)
                if ch:
                    ch["sent"] = sorted(set(ch.get("sent") or []) | set(range(pos + 1, end + 1)))
                    ch["next"] = end
                    ch.setdefault("log", []).append({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "from": pos + 1, "to": end,
                                                     "sent": bool(plan.get("sent"))})
                    if end < total:
                        return self._json({"ok": True, "plan": plan, "paused": True,
                                           "pending": duplex.update_pending(CFG["out"], rec["id"], chunk=ch)})
                    duplex.update_pending(CFG["out"], rec["id"], chunk=ch)
                fin = duplex.finish_pending(CFG["out"], rec["id"], "done")
                return self._json({"ok": True, "plan": plan, "pending": fin, **tetrad_close(rec, "done")})
            if path == "/api/restart":
                if body.get("confirm") is not True:
                    return self._json({"error": "перезапуск только с подтверждением"}, 400)
                busy = busy_payload()
                if busy.get("busy") and body.get("force") is not True:
                    bits = []
                    for j in busy.get("jobs") or []:
                        label = j.get("ch_label") or j.get("kind") or "задача"
                        bits.append(f"{label} {j.get('done')}/{j.get('total')}".strip())
                    if busy.get("print_jobs"):
                        bits.append(f"печать: {busy['print_jobs']}")
                    return self._json({"error": "Сейчас идёт: " + "; ".join(bits),
                                       "need_confirm": "busy", "busy": busy}, 409)
                return self._json(schedule_restart())
            return self._json({"error": "not found"}, 404)
        except KeyError as e:
            return self._json({"error": str(e)}, 404)
        except ValueError as e:
            return self._json({"error": str(e)}, 400)
        except Exception as e:
            traceback.print_exc()
            return self._json({"error": f"{type(e).__name__}: {e}"}, 500)


def printers():
    """t376: fresh list of all Windows printers (no cache)."""
    try:
        from .printing import list_printers
        return list_printers()
    except Exception:  # noqa: BLE001
        return []


def pick_printer(body: dict | None = None) -> str:
    """Id из запроса, иначе сохранённый в панели print.printer.

    Без молчаливой подстановки MP220 или принтера Windows по умолчанию:
    если выбора нет ни в запросе, ни в настройках — та же ошибка, что и раньше.
    """
    from .duplex import settings
    from .printing import require_printer
    pid = (body or {}).get("printer")
    if pid in (None, ""):
        pid = (settings() or {}).get("printer")
    return require_printer(pid if pid not in (None, "") else None)


def printer_from_pending(rec: dict | None) -> str:
    from .printing import printer_from_pending as _pfp
    return _pfp(rec)



MOBILE_PORT = 43126
MOBILE_GET_ALLOW = {
    "/", "/mobile", "/mobile.html", "/static/mobile.html", "/static/mobile.js",
    "/api/busy", "/api/queue", "/api/queue/counts", "/api/print/pending",
    "/api/print/status", "/api/printers",
}
MOBILE_POST_ALLOW = {
    "/api/mobile/login", "/api/mobile/logout",
    "/api/queue/action", "/api/queue/settings",
    "/api/print/flip", "/api/print/job", "/api/print", "/api/tetrads",
}
MOBILE_QUEUE_ACTIONS = {"print_now", "pause", "resume", "cancel", "retry"}
MOBILE_FLIP_OPS = {"back", "cancel", "continue", "front_continue", "resume", "front"}


class MobileH(H):
    """Companion :43126 — тот же queue/duplex, PIN-cookie, урезанный API."""

    def _pin_file(self):
        return mobile_auth.pin_path(CFG.get("state") or CFG["out"].parent)

    def _session_token(self):
        return mobile_auth.parse_cookie(self.headers.get("Cookie"))

    def _authed(self) -> bool:
        return mobile_auth.check_session(self._session_token())

    def _send(self, code, body: bytes, ctype="application/json; charset=utf-8", cache=False, extra_headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "max-age=60" if cache else "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200, extra_headers=None):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), extra_headers=extra_headers)

    def _local_only(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        host = self.headers.get("Host", "")
        return origin == ("http://" + host) or origin == ("https://" + host) or origin.endswith("//" + host)

    def _mobile_page(self):
        p = HERE / "static" / "mobile.html"
        return self._send(200, p.read_bytes(), "text/html; charset=utf-8")

    def do_GET(self):
        path = unquote(urlparse(self.path).path)
        if path in ("/", "/mobile", "/mobile.html", "/static/mobile.html"):
            return self._mobile_page()
        if path == "/static/mobile.js":
            return self._send(200, (HERE / "static" / "mobile.js").read_bytes(), "application/javascript; charset=utf-8")
        if path not in MOBILE_GET_ALLOW:
            return self._json({"error": "not available on mobile panel"}, 404)
        if path.startswith("/api/") and not self._authed():
            return self._json({"error": "auth", "message": "нужен PIN"}, 401)
        return super().do_GET()

    def do_POST(self):
        path = urlparse(self.path).path
        if not self._local_only():
            return self._json({"error": "forbidden origin"}, 403)
        if path == "/api/mobile/login":
            try:
                body = self._body()
            except Exception:
                return self._json({"error": "bad json"}, 400)
            if not mobile_auth.verify_pin(self._pin_file(), body.get("pin")):
                return self._json({"error": "bad_pin", "message": "неверный PIN"}, 401)
            tok = mobile_auth.create_session(self._pin_file())
            return self._json({"ok": True}, extra_headers={"Set-Cookie": mobile_auth.set_cookie_header(tok)})
        if path == "/api/mobile/logout":
            mobile_auth.revoke_session(self._session_token())
            return self._json({"ok": True}, extra_headers={"Set-Cookie": mobile_auth.clear_cookie_header()})
        if path not in MOBILE_POST_ALLOW:
            return self._json({"error": "not available on mobile panel"}, 404)
        if not self._authed():
            return self._json({"error": "auth", "message": "нужен PIN"}, 401)
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            body = json.loads(raw or b"{}")
            self._body = lambda body=body: body
            if path == "/api/queue/action":
                act = str(body.get("action") or "")
                if act not in MOBILE_QUEUE_ACTIONS:
                    return self._json({"error": f"action не доступен в мобильной: {act}"}, 400)
            if path == "/api/print/flip":
                op = str(body.get("op") or "")
                if op not in MOBILE_FLIP_OPS:
                    return self._json({"error": f"op не доступен в мобильной: {op}"}, 400)
            if path == "/api/print":
                if body.get("tetrad") is None:
                    return self._json({"error": "с мобильной — только печать тетради (tetrad)"}, 400)
            if path == "/api/tetrads":
                if str(body.get("op") or "") not in ("stop", "get"):
                    return self._json({"error": "с мобильной — tetrads op=stop|get"}, 400)
            if path == "/api/queue/settings":
                body = {"paused": body.get("paused")}
                self._body = lambda body=body: body
        except Exception as e:
            return self._json({"error": str(e)}, 400)
        return super().do_POST()


def start_mobile_server(port: int = MOBILE_PORT):
    """Фоновый companion 0.0.0.0:port — общий процесс/очередь с основной панелью."""
    mobile_auth.ensure_pin(mobile_auth.pin_path(CFG.get("state") or CFG["out"].parent))

    class DualStack(ThreadingHTTPServer):
        allow_reuse_address = True

    srv = DualStack(("0.0.0.0", port), MobileH)
    t = threading.Thread(target=srv.serve_forever, name="mobile-companion", daemon=True)
    t.start()
    pin_p = mobile_auth.pin_path(CFG.get("state") or CFG["out"].parent)
    print(f"мобильная панель: http://0.0.0.0:{port}/  (PIN-файл: {pin_p})", flush=True)
    return srv


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m print_layout.server")
    ap.add_argument("--port", type=int, default=43125)
    ap.add_argument("--input", default=str(DEFAULT_IN))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--print-dry-run", action="store_true", help="кнопка печати только показывает команду")
    ap.add_argument("--state-dir", default=None, help="где queue.json и print_marks.json (по умолчанию print_out)")
    ap.add_argument("--no-scheduler", action="store_true", help="не запускать автообновления по расписанию")
    global RESTART_ARGS, RESTART_PORT
    a = ap.parse_args(argv)
    RESTART_ARGS = list(sys.argv[1:] if argv is None else argv)
    RESTART_PORT = a.port
    CFG.update(input=Path(a.input), out=Path(a.out), force_dry=a.print_dry_run)
    upscale.set_root(CFG["input"].parent / "downloads_up", CFG["input"])  # t306: апскейленные страницы рядом с downloads
    CFG["out"].mkdir(parents=True, exist_ok=True)
    CFG["state"] = Path(a.state_dir) if a.state_dir else CFG["out"].parent
    CFG["state"].mkdir(parents=True, exist_ok=True)
    printed.STATE_DIR[:] = [CFG["state"]] if a.state_dir else []
    q = tasks.Queue(CFG["state"] / "queue.json", JOBS, {"download": exec_download_or_rebuild, "print": exec_print},
                    planner=planner, items_after=items_after, scheduler=not a.no_scheduler,
                    log=lambda *x: print(*x, flush=True))
    Q[:] = [q]
    from . import pace
    pace.bind_queue(q)
    q.start()
    from . import printjobs
    printjobs.init(CFG["out"])
    site_requests.load_config()  # создаст config.json с пустым bot_webhook_url, если его нет

    def watch_adapters():
        # горячая подгрузка: новый sources/<site>.py -> заявка done, сайт работает без перезапуска
        while True:
            time.sleep(10)
            try:
                if any(it["status"] in ("new", "in_progress", "failed") for it in site_requests.load()):
                    site_requests.refresh()
            except Exception:  # noqa: BLE001
                traceback.print_exc()
    threading.Thread(target=watch_adapters, daemon=True).start()
    try:  # t394: keep mobile companion across restart-ui
        start_mobile_server()
    except Exception:  # noqa: BLE001
        traceback.print_exc()
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), H)
    print(f"Интерфейс: http://127.0.0.1:{a.port}/  (главы: {CFG['input']}, выход: {CFG['out']}"
          f"{', печать: dry-run' if a.print_dry_run else ''}; очередь: {CFG['state'] / 'queue.json'})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
