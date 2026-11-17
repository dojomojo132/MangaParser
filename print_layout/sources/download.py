"""Общий загрузчик: по порядку, пауза, ретраи, запасные URL, пропуск уже скачанного, запись через .part."""
from __future__ import annotations

import io
import json
import threading
import time
from pathlib import Path

from PIL import Image

from .. import pace
from .base import (Adapter, AuthRequired, ChapterMeta, HttpError, NeedChapter, NotManga, PageRef, SourceError,
                   http_get, url_domain)

EXT_BY_TYPE = {"image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png", "image/webp": "webp",
               "image/avif": "avif", "image/gif": "gif", "image/bmp": "bmp"}
IMAGE_EXT = set(EXT_BY_TYPE.values()) | {"jpeg"}
RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504, 520, 522, 524}
Image.MAX_IMAGE_PIXELS = 400_000_000  # кадры honey-manga до 760×26 400 и 3541×5015


def existing_page(folder: Path, index: int) -> Path | None:
    stem = f"{index:03d}"
    for p in folder.glob(stem + ".*"):
        if p.suffix.lower().lstrip(".") in IMAGE_EXT and p.stat().st_size > 0:
            return p
    return None


def _ext(page: PageRef, url: str, ctype: str) -> str:
    if ctype in EXT_BY_TYPE:
        return EXT_BY_TYPE[ctype]
    tail = url.split("?", 1)[0].rsplit(".", 1)
    if len(tail) == 2 and tail[1].lower() in IMAGE_EXT:
        return "jpg" if tail[1].lower() == "jpeg" else tail[1].lower()
    return page.ext or "jpg"


def fetch_page(adapter: Adapter, meta: ChapterMeta, page: PageRef, retries: int = 4, log=print):
    """-> (bytes, ext). Пробует url и fallback_urls, ретраи с нарастающей паузой, refresh() при 403/404."""
    last = None
    refreshed = False
    attempt = 0
    while attempt <= retries:
        for url in [page.url] + list(page.fallback_urls):
            try:
                data, ctype = http_get(url, page.headers, timeout=90)
                if not (ctype.startswith("image/") or ctype in ("application/octet-stream", "binary/octet-stream", "")):
                    raise SourceError(f"не картинка ({ctype}): {url}")
                with Image.open(io.BytesIO(data)) as im:
                    im.verify()
                if url != page.url:
                    log(f"    стр. {page.index}: взял с запасного адреса {url.split('/')[2]}")
                return data, _ext(page, url, ctype)
            except HttpError as e:
                last = e
                pace.observe_http(meta.site, e.status, e.body)
                if e.status in (403, 404) and not refreshed:
                    newp = adapter.refresh(meta, page, e.status)
                    if newp is not None:
                        refreshed = True
                        page = newp
                        log(f"    стр. {page.index}: HTTP {e.status}, обновил ссылку")
                        break
                if e.status not in RETRY_STATUS and e.status not in (403, 404):
                    raise SourceError(f"стр. {page.index}: HTTP {e.status}") from None
            except (OSError, SourceError, Image.UnidentifiedImageError, SyntaxError) as e:
                last = e
        else:
            attempt += 1
            if attempt <= retries:
                wait = min(30, 2 ** attempt)
                log(f"    стр. {page.index}: {last}; повтор {attempt}/{retries} через {wait} с")
                time.sleep(wait)
            continue
    raise SourceError(f"стр. {page.index}: не скачалась после {retries} повторов ({last})")


def download_chapter(adapter: Adapter, meta: ChapterMeta, root: Path, log=print, progress=None) -> dict:
    folder = Path(root) / meta.folder
    pages = None
    try:
        pages = adapter.list_pages(meta)
    except (AuthRequired, NotManga, NeedChapter):
        raise
    except HttpError as e:
        pace.observe_http(meta.site, e.status, e.body)
        if e.status == 401:  # сайт прямо требует вход
            raise AuthRequired(f"{meta.site}: сайт ответил 401 — нужен вход", domain=url_domain(meta.url),
                               kind="cookie") from None
        raise SourceError(f"{meta.site}: не удалось получить список страниц: {e}") from None
    except SourceError as e:
        if pace.looks_blocked(str(e)):
            pace.note_blocked(meta.site, 429 if "429" in str(e) else 403)
        raise
    except Exception as e:
        have = sorted(p for p in folder.glob("*") if p.suffix.lower().lstrip(".") in IMAGE_EXT) if folder.is_dir() else []
        if have:
            meta.warnings.append(f"список страниц не получен ({e}); беру уже скачанные {len(have)} стр.")
            return {"folder": str(folder), "pages": len(have), "downloaded": 0, "skipped": len(have), "offline": True}
        raise SourceError(f"{meta.site}: не удалось получить список страниц: {e}") from None
    folder.mkdir(parents=True, exist_ok=True)
    got = skipped = 0
    total = len(pages)
    if pace.page_slots(meta.site) > 1:
        got, skipped = _download_pages_parallel(adapter, meta, pages, folder, total, log, progress)
        if progress:
            progress("download", total, total)
        try:
            save_page_urls(folder, pages)
        except OSError as e:
            log(f"  ссылки страниц не записаны: {e}")
        _write_source(folder, meta, total)
        return {"folder": str(folder), "pages": total, "downloaded": got, "skipped": skipped, "offline": False}
    for page in pages:
        if progress:
            progress("download", page.index - 1, total)
        ex = existing_page(folder, page.index)
        if ex is not None and (not page.size or ex.stat().st_size == page.size):
            skipped += 1
            continue
        if ex is None and existing_page(folder / "_deleted", page.index) is not None:
            skipped += 1  # t321: страницу удалили из главы кнопкой «Удалить» (файл лежит в _deleted/) - не скачиваем заново
            continue
        if got:
            time.sleep(meta.pause_s)
        data, ext = fetch_page(adapter, meta, page, log=log)
        if page.size and len(data) != page.size:
            meta.warnings.append(f"стр. {page.index}: размер {len(data)} ≠ {page.size} из API")
        target = folder / f"{page.index:03d}.{ext}"
        if ex is not None and ex != target:
            ex.replace(ex.with_name(ex.name + ".old"))  # старый файл с другим расширением — в сторону, не удаляем
        part = target.with_name(target.name + ".part")
        part.write_bytes(data)
        part.replace(target)  # перезапись своего недокачанного/битого файла
        got += 1
        log(f"  {page.index:03d}.{ext}  {len(data) // 1024} КБ  ({page.index}/{total})")
    if progress:
        progress("download", total, total)
    try:
        save_page_urls(folder, pages)
    except OSError as e:
        log(f"  ссылки страниц не записаны: {e}")
    _write_source(folder, meta, total)
    return {"folder": str(folder), "pages": total, "downloaded": got, "skipped": skipped, "offline": False}


def save_page_urls(folder: Path, pages) -> int:
    """Ссылки парсера в .page_urls.json, чтобы облачный конвейер мог скачать страницу сам.

    Заголовки и cookie не пишутся. Страницы без http(s)-ссылки или уже удалённые пропускаются.
    """
    out = {}
    for page in pages or []:
        url = getattr(page, "url", "") or ""
        if not str(url).lower().startswith(("http://", "https://")):
            continue
        ex = existing_page(Path(folder), getattr(page, "index", 0))
        if ex is None:
            continue
        rec = {"url": url}
        fb = [u for u in (getattr(page, "fallback_urls", None) or [])
              if str(u).lower().startswith(("http://", "https://"))]
        if fb:
            rec["fallback_urls"] = fb
        out[ex.name] = rec
    dest = Path(folder) / ".page_urls.json"
    if not out:
        if dest.is_file():
            dest.unlink()
        return 0
    dest.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return len(out)


def _write_source(folder: Path, meta: ChapterMeta, total: int) -> None:
    info = {"site": meta.site, "url": meta.url, "title": meta.title, "folder": meta.folder, "pages": total,
            "downloaded_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "series": meta.series, "volume": meta.volume, "chapter": meta.number, "kind": meta.kind,
            "source_id": meta.source_id, "reading": meta.reading}
    (folder / ".source.json").write_text(json.dumps(info, ensure_ascii=False, indent=1), encoding="utf-8")


def _page_pending(folder: Path, page: PageRef):
    """Уже скачанная или удалённая страница. -> (пропустить, существующий файл)."""
    ex = existing_page(folder, page.index)
    if ex is not None and (not page.size or ex.stat().st_size == page.size):
        return True, ex
    if ex is None and existing_page(folder / "_deleted", page.index) is not None:
        return True, None
    return False, ex


def _store_page(folder: Path, page: PageRef, data: bytes, ext: str, ex: Path | None) -> str | None:
    warn = None
    if page.size and len(data) != page.size:
        warn = f"стр. {page.index}: размер {len(data)} ≠ {page.size} из API"
    target = folder / f"{page.index:03d}.{ext}"
    if ex is not None and ex != target:
        ex.replace(ex.with_name(ex.name + ".old"))
    part = target.with_name(target.name + ".part")
    part.write_bytes(data)
    part.replace(target)
    return warn


def _download_pages_parallel(adapter, meta, pages, folder, total, log, progress) -> tuple[int, int]:
    """До pace.PAGE_SLOTS картинок одновременно. Если сайт по ходу вернули на calm — остальные по одной."""
    skipped = 0
    pending = []
    for page in pages:
        skip, ex = _page_pending(folder, page)
        if skip:
            skipped += 1
            continue
        pending.append((page, ex))
    if len(pending) > 1:
        log(f"  страницы: {pace.PAGE_SLOTS} сразу")
    state = {"got": 0, "done": skipped}
    warns: list[str] = []
    lock = threading.Lock()
    serial = threading.Lock()
    last = {"t": 0.0, "used": False}

    def work(item):
        page, ex = item
        slow = pace.page_slots(meta.site) == 1
        if slow:
            serial.acquire()
        try:
            if slow and last["used"]:
                wait = last["t"] + meta.pause_s - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
            data, ext = fetch_page(adapter, meta, page, log=log)
            warn = _store_page(folder, page, data, ext, ex)
            if slow:
                last["t"] = time.monotonic()
                last["used"] = True
        finally:
            if slow:
                serial.release()
        with lock:
            if warn:
                warns.append(warn)
            state["got"] += 1
            state["done"] += 1
            done = state["done"]
        log(f"  {page.index:03d}.{ext}  {len(data) // 1024} КБ  ({page.index}/{total})")
        if progress:
            progress("download", done, total)

    pace.run_limited(pending, work, pace.PAGE_SLOTS)
    meta.warnings.extend(warns)
    return state["got"], skipped
