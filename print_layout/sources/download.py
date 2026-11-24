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
MISSING_NAME = ".missing_pages.json"  # список страниц, которые ни один сервер не отдал целыми
Image.MAX_IMAGE_PIXELS = 400_000_000  # кадры honey-manga до 760×26 400 и 3541×5015


class IncompletePage(SourceError):
    """Ни один адрес не отдал целую страницу. Файл не пишется, глава помечается неполной."""


def _ctype(ctype: str) -> str:
    return (ctype or "").split(";")[0].strip().lower()


def _is_avif(data: bytes, ctype: str) -> bool:
    if _ctype(ctype) == "image/avif":
        return True
    head = data[:64]
    return b"ftypavif" in head or b"ftypavis" in head


def _expects_avif(page: PageRef, url: str) -> bool:
    if (page.ext or "").lower() == "avif":
        return True
    return url.split("?", 1)[0].lower().endswith(".avif")


def _band_stats(im: Image.Image, box: tuple[int, int, int, int]) -> tuple[float, float]:
    """Среднее и разброс яркости полосы. Маленькая выборка, без полного прохода по кадру."""
    crop = im.crop(box)
    w, h = crop.size
    if w < 1 or h < 1:
        return 255.0, 1e9
    tw = min(40, w)
    th = max(1, min(h, round(h * tw / w)))
    small = crop.resize((tw, th), Image.Resampling.BOX).convert("L")
    px = list(small.get_flattened_data() if hasattr(small, "get_flattened_data") else small.getdata())
    n = len(px) or 1
    mean = sum(px) / n
    var = sum((p - mean) ** 2 for p in px) / n
    return mean, var


def _band_dead(mean: float, var: float) -> bool:
    """Почти сплошной чёрный: среднее < 5 и разброса почти нет (не штриховка)."""
    return mean < 5 and var < 4


def _band_alive(mean: float, var: float) -> bool:
    """Остальная часть кадра обычная: не такая же чёрная заливка."""
    return mean >= 12 or var >= 20


def page_reject_reason(data: bytes, ctype: str, page: PageRef, url: str) -> str | None:
    """Почему байты нельзя сохранять. None — страница целая.

    AVIF вместо ожидаемого JPEG/WebP — повод взять другой сервер (img2h.hentaicdn.org
    на *.jpg отдаёт AVIF, у которого жива только левая треть). Битая — если полная
    распаковка не удалась или правая треть / нижняя полоса почти сплошь чёрные,
    а остальной кадр обычный. Целиком тёмная страница остаётся.
    """
    if _is_avif(data, ctype) and not _expects_avif(page, url):
        return "пришёл AVIF"
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
    except (OSError, Image.UnidentifiedImageError, SyntaxError, ValueError) as e:
        return f"не декодируется ({type(e).__name__})"
    if (im.format or "").upper() == "AVIF" and not _expects_avif(page, url):
        return "пришёл AVIF"
    gray = im if im.mode == "L" else im.convert("L")
    w, h = gray.size
    if w < 9 or h < 9:
        return None
    rx = (w * 2) // 3
    right = _band_stats(gray, (rx, 0, w, h))
    left = _band_stats(gray, (0, 0, max(1, w // 3), h))
    if _band_dead(*right) and _band_alive(*left):
        return "правая треть чёрная"
    by = (h * 2) // 3
    bottom = _band_stats(gray, (0, by, w, h))
    top = _band_stats(gray, (0, 0, w, max(1, h // 3)))
    if _band_dead(*bottom) and _band_alive(*top):
        return "нижняя полоса чёрная"
    return None


def stored_page_unusable(path: Path, page: PageRef) -> bool:
    """Уже лежащий файл — мусор с прошлого скачивания (битый AVIF/чёрная полоса)."""
    try:
        data = path.read_bytes()
    except OSError:
        return True
    if not data:
        return True
    return page_reject_reason(data, "", page, page.url or "") is not None


def missing_message(missing: list[int], total: int) -> str:
    nums = ", ".join(str(n) for n in missing)
    return f"глава скачана не полностью: пропущены страницы {nums} ({len(missing)} из {total})"


def write_missing_pages(folder: Path, missing: list[int], total: int) -> str:
    """Файл в папке главы. Пустой список стирает старую отметку (докачка добрала страницы)."""
    dest = Path(folder) / MISSING_NAME
    if not missing:
        if dest.is_file():
            dest.unlink()
        return ""
    note = missing_message(missing, total)
    dest.write_text(json.dumps({"incomplete": True, "missing": list(missing), "total": total,
                                 "note": "глава скачана не полностью"},
                                ensure_ascii=False, indent=1), encoding="utf-8")
    return note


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
    """-> (bytes, ext). Пробует url и fallback_urls, ретраи с нарастающей паузой, refresh() при 403/404.

    Битый кадр или AVIF вместо JPEG не сохраняется: берётся следующий сервер.
    Если целой страницы нет ни на одном адресе — IncompletePage (без лишних повторов).
    """
    last = None
    refreshed = False
    attempt = 0
    reasons: list[str] = []
    while attempt <= retries:
        incomplete_only = True
        tried = False
        reasons = []
        for url in [page.url] + list(page.fallback_urls):
            tried = True
            host = url.split("/")[2] if url.startswith("http") and url.count("/") >= 2 else url
            try:
                data, ctype = http_get(url, page.headers, timeout=90)
                if not (_ctype(ctype).startswith("image/") or _ctype(ctype) in ("application/octet-stream", "binary/octet-stream", "")):
                    raise SourceError(f"не картинка ({ctype}): {url}")
                why = page_reject_reason(data, ctype, page, url)
                if why:
                    raise IncompletePage(f"{host}: {why}")
                if url != page.url:
                    log(f"    стр. {page.index}: взял с запасного адреса {host}")
                return data, _ext(page, url, ctype)
            except IncompletePage as e:
                last = e
                reasons.append(str(e))
            except HttpError as e:
                incomplete_only = False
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
                incomplete_only = False
                last = e
        else:
            if tried and incomplete_only and isinstance(last, IncompletePage):
                break  # все адреса отдали битое/AVIF — повтор тех же байтов ничего не изменит
            attempt += 1
            if attempt <= retries:
                wait = min(30, 2 ** attempt)
                log(f"    стр. {page.index}: {last}; повтор {attempt}/{retries} через {wait} с")
                time.sleep(wait)
            continue
    if isinstance(last, IncompletePage):
        detail = "; ".join(reasons) if reasons else str(last)
        raise IncompletePage(f"стр. {page.index}: не целая ни с одного сервера ({detail}). Файл не сохранён.")
    raise SourceError(f"стр. {page.index}: не скачалась после {retries} повторов ({last})")


def download_chapter(adapter: Adapter, meta: ChapterMeta, root: Path, log=print, progress=None,
                     out_root: Path | None = None) -> dict:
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
            return {"folder": str(folder), "pages": len(have), "downloaded": 0, "skipped": len(have),
                    "missing": [], "incomplete": False, "incomplete_message": "", "offline": True}
        raise SourceError(f"{meta.site}: не удалось получить список страниц: {e}") from None
    folder.mkdir(parents=True, exist_ok=True)
    got = skipped = 0
    missing: list[int] = []
    total = len(pages)
    if pace.page_slots(meta.site) > 1:
        got, skipped, missing = _download_pages_parallel(adapter, meta, pages, folder, total, log, progress)
        return _finish_download(folder, meta, pages, total, got, skipped, missing, log, progress, out_root)
    for page in pages:
        if progress:
            progress("download", page.index - 1, total)
        skip, ex = _page_pending(folder, page)
        if skip:
            skipped += 1
            continue
        if got:
            time.sleep(meta.pause_s)
        try:
            data, ext = fetch_page(adapter, meta, page, log=log)
        except IncompletePage as e:
            missing.append(page.index)
            _drop_unusable(ex, page)
            log(f"  стр. {page.index:03d}: пропущена — {e}")
            continue
        warn = _store_page(folder, page, data, ext, ex)
        if warn:
            meta.warnings.append(warn)
        got += 1
        log(f"  {page.index:03d}.{ext}  {len(data) // 1024} КБ  ({page.index}/{total})")
    return _finish_download(folder, meta, pages, total, got, skipped, missing, log, progress, out_root)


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


def _finish_download(folder, meta, pages, total, got, skipped, missing, log, progress, out_root=None) -> dict:
    if progress:
        progress("download", total, total)
    try:
        save_page_urls(folder, pages)
    except OSError as e:
        log(f"  ссылки страниц не записаны: {e}")
    note = write_missing_pages(folder, missing, total)
    if note:
        meta.warnings.append(note)
        log("  " + note)
    _write_source(folder, meta, total, missing)
    if out_root is not None:
        try:
            from .. import library
            library.register(Path(folder), Path(out_root))
        except Exception as e:  # noqa: BLE001 — скачивание уже на диске, каталог догонит sync
            log(f"  библиотека: версия главы не записана ({type(e).__name__}: {e})")
    return {"folder": str(folder), "pages": total, "downloaded": got, "skipped": skipped,
            "missing": list(missing), "incomplete": bool(missing), "incomplete_message": note, "offline": False}


def _drop_unusable(ex: Path | None, page: PageRef) -> None:
    """Битый файл с прошлого раза не оставляем, если целую страницу так и не скачали."""
    if ex is not None and ex.is_file() and stored_page_unusable(ex, page):
        try:
            ex.unlink()
        except OSError:
            pass


def _write_source(folder: Path, meta: ChapterMeta, total: int, missing: list[int] | None = None) -> None:
    info = {"site": meta.site, "url": meta.url, "title": meta.title, "folder": meta.folder, "pages": total,
            "downloaded_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "series": meta.series, "volume": meta.volume, "chapter": meta.number, "kind": meta.kind,
            "source_id": meta.source_id, "reading": meta.reading}
    if missing:
        info["incomplete"] = True
        info["missing_pages"] = list(missing)
    (folder / ".source.json").write_text(json.dumps(info, ensure_ascii=False, indent=1), encoding="utf-8")


def _page_pending(folder: Path, page: PageRef):
    """Уже скачанная или удалённая страница. -> (пропустить, существующий файл).

    Битый файл (чёрная полоса / AVIF вместо JPEG) не пропускается: его скачают заново.
    """
    ex = existing_page(folder, page.index)
    if ex is not None and stored_page_unusable(ex, page):
        return False, ex
    if ex is not None and (not page.size or ex.stat().st_size == page.size):
        return True, ex
    if ex is None and existing_page(folder / "_deleted", page.index) is not None:
        return True, None  # t321: страницу удалили кнопкой «Удалить» — не скачиваем заново
    return False, ex


def _store_page(folder: Path, page: PageRef, data: bytes, ext: str, ex: Path | None) -> str | None:
    warn = None
    if page.size and len(data) != page.size:
        warn = f"стр. {page.index}: размер {len(data)} ≠ {page.size} из API"
    target = folder / f"{page.index:03d}.{ext}"
    if ex is not None and ex != target:
        if stored_page_unusable(ex, page):
            try:
                ex.unlink()
            except OSError:
                pass
        else:
            ex.replace(ex.with_name(ex.name + ".old"))  # другое расширение — в сторону, не удаляем
    part = target.with_name(target.name + ".part")
    part.write_bytes(data)
    part.replace(target)
    return warn


def _download_pages_parallel(adapter, meta, pages, folder, total, log, progress) -> tuple[int, int, list[int]]:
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
    missing: list[int] = []
    lock = threading.Lock()
    serial = threading.Lock()
    last = {"t": 0.0, "used": False}

    def work(item):
        page, ex = item
        slow = pace.page_slots(meta.site) == 1
        if slow:
            serial.acquire()
        skipped_page = False
        data, ext, warn = b"", "", None
        try:
            if slow and last["used"]:
                wait = last["t"] + meta.pause_s - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
            try:
                data, ext = fetch_page(adapter, meta, page, log=log)
            except IncompletePage as e:
                skipped_page = True
                _drop_unusable(ex, page)
                log(f"  стр. {page.index:03d}: пропущена — {e}")
            else:
                warn = _store_page(folder, page, data, ext, ex)
                if slow:
                    last["t"] = time.monotonic()
                    last["used"] = True
        finally:
            if slow:
                serial.release()
        with lock:
            if skipped_page:
                missing.append(page.index)
            else:
                if warn:
                    warns.append(warn)
                state["got"] += 1
            state["done"] += 1
            done = state["done"]
        if not skipped_page:
            log(f"  {page.index:03d}.{ext}  {len(data) // 1024} КБ  ({page.index}/{total})")
        if progress:
            progress("download", done, total)

    pace.run_limited(pending, work, pace.PAGE_SLOTS)
    meta.warnings.extend(warns)
    missing.sort()
    return state["got"], skipped, missing
