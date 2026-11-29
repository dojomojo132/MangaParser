"""Раскладка: 2 страницы манги на альбомный лист A4 300 dpi с метками реза.

Параметры по умолчанию взяты из GrokTools/printer/manga_a4.py (3508×2480, 300 dpi, зазор 5 мм,
вписывание LANCZOS) и скорректированы под непечатаемую зону Canon MP220 (см. README.md).
"""
from __future__ import annotations

import json
import math
import os
import re
import stat
import threading
import time
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from . import normalize, upscale
from .pdf import write_pdf

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".avif"}


def is_service_folder(name: str) -> bool:
    """Служебная папка верхнего уровня: не глава каталога.

    *.bak и *.bak-* — прежние скачивания. Имена с «_» или «.» — служебные (_deleted на верхнем
    уровне, .cache). Внутри главы _deleted/ сюда не попадает: list_chapters смотрит только корень.
    """
    n = str(name or "")
    if not n or n[0] in ("_", "."):
        return True
    return n.endswith(".bak") or ".bak-" in n
Image.MAX_IMAGE_PIXELS = 400_000_000  # огромные кадры (honey-manga до 3541×5015 и вебтуны 760×26 400)
WEBTOON_RATIO = 3.0  # высота > 3× ширины — вебтун
DPI = 300
SHEET_W, SHEET_H = 3508, 2480  # A4 альбом при 300 dpi, как в manga_a4.py

# Непечатаемая зона Canon MP220 (A4 альбом), мм, по GetDeviceCaps драйвера (600 dpi):
# слева 70/600", сверху 80/600", справа 119/600", снизу 80/600".
MP220_UNPRINTABLE_MM = {"left": 2.96, "top": 3.39, "right": 5.04, "bottom": 3.39}


def mm(v: float) -> int:
    return int(round(v * DPI / 25.4))


def natural_key(s: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


EXCLUDED_FILE = ".excluded.json"  # в папке главы: {"files": [имена картинок]} — страницы, исключённые из сборки


_PAGE_LOCK = threading.Lock()
_PAGE_CACHE: dict[str, tuple] = {}  # abs path -> (mtime_ns, size, tuple[Path])
_PIPE_CACHE: dict = {}
_PIPE_BROKEN = False


def clear_page_cache() -> None:
    global _PIPE_BROKEN
    with _PAGE_LOCK:
        _PAGE_CACHE.clear()
    _PIPE_CACHE.clear()
    _PIPE_BROKEN = False


def _dir_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def drop_page_cache(chapter_dir: Path) -> None:
    """Забыть список страниц папки.

    Кеш сверяет mtime каталога. Переименование файла внутри папки mtime часто не двигает
    (одна и та же отсечка времени), и список остаётся старым: после отката деления
    видны половины, хотя на диске уже оригинал.
    """
    with _PAGE_LOCK:
        _PAGE_CACHE.pop(_dir_key(Path(chapter_dir)), None)


def _dir_sig(path: Path, fresh: bool = False):
    from .fscache import cached_stat, invalidate
    path = Path(path)
    if fresh:
        invalidate(path)
    st = cached_stat(path)
    if st is None or not stat.S_ISDIR(st.st_mode):
        return None
    return (st.st_mtime_ns, st.st_size)


def cached_pages(chapter_dir: Path) -> list[Path] | None:
    """Картинки из памяти, если mtime папки тот же. None — записи нет (папка не читалась или изменилась)."""
    chapter_dir = Path(chapter_dir)
    sig = _dir_sig(chapter_dir)
    if sig is None:
        return None
    with _PAGE_LOCK:
        hit = _PAGE_CACHE.get(_dir_key(chapter_dir))
    if hit and (hit[0], hit[1]) == sig:
        return list(hit[2])
    return None


def _scan_pages(chapter_dir: Path) -> list[Path]:
    """Имена картинок через scandir (DirEntry.is_file, без отдельного stat на каждый файл). Кеш по mtime папки."""
    chapter_dir = Path(chapter_dir)
    sig = _dir_sig(chapter_dir)
    if sig is None:
        return []
    key = _dir_key(chapter_dir)
    with _PAGE_LOCK:
        hit = _PAGE_CACHE.get(key)
        if hit and (hit[0], hit[1]) == sig:
            return list(hit[2])
    files: list[Path] = []
    try:
        with os.scandir(chapter_dir) as it:
            for entry in it:
                try:
                    if not entry.is_file():
                        continue
                except OSError:
                    continue
                if os.path.splitext(entry.name)[1].lower() in IMAGE_EXT:
                    files.append(chapter_dir / entry.name)
    except OSError:
        return []
    files.sort(key=lambda p: natural_key(p.name))
    tup = tuple(files)
    if _dir_sig(chapter_dir, fresh=True) == sig:
        with _PAGE_LOCK:
            if len(_PAGE_CACHE) > 20000:
                _PAGE_CACHE.clear()
            _PAGE_CACHE[key] = (sig[0], sig[1], tup)
    return list(tup)


def pipeline_enabled() -> bool | None:
    """Конвейер включён? None — модуль не загрузился. Успешный ответ кешируется по mtime config.json."""
    global _PIPE_BROKEN
    if _PIPE_BROKEN:
        return None
    try:
        from . import pipeline
    except Exception:
        # битый импорт не кэширует модуль: не компилировать его заново на каждой главе
        _PIPE_BROKEN = True
        return None
    try:
        try:
            st = pipeline.CFG_PATH.stat()
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            sig = None
        hit = _PIPE_CACHE.get("hit")
        if hit and hit[0] == sig:
            return hit[1]
        on = bool(pipeline.is_active())
    except Exception:
        return None
    _PIPE_CACHE["hit"] = (sig, on)
    return on


def excluded_names(chapter_dir: Path) -> set[str]:
    """Имена исключённых страниц главы (файлы не удаляются, просто не идут в сборку)."""
    try:
        from .fscache import read_json
        v = read_json(upscale.orig_dir(chapter_dir) / EXCLUDED_FILE)
        if not isinstance(v, dict):
            return set()
        return {str(x) for x in (v.get("files") or [])}
    except Exception:
        return set()


def set_excluded(chapter_dir: Path, names) -> None:
    import time as _t
    p = upscale.orig_dir(chapter_dir) / EXCLUDED_FILE  # t306: исключения хранятся у оригинала, не в downloads_up
    names = sorted(set(names), key=natural_key)
    if not names and not p.exists():
        return
    tmp = p.with_suffix(".part")
    tmp.write_text(json.dumps({"files": names, "updated": _t.strftime("%Y-%m-%d %H:%M:%S")}, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def list_pages(chapter_dir: Path, include_excluded: bool = False) -> list[Path]:
    """Страницы главы по порядку. По умолчанию без исключённых (.excluded.json) — так собирают все режимы."""
    files = _scan_pages(Path(chapter_dir))
    if upscale.UP_ROOT:  # старый апскейл подменяет файлы только когда конвейер выключен
        pipe = pipeline_enabled()
        if pipe is not True:
            # False — конвейер выключен. None — не прочитался: подмена как раньше после сбоя импорта,
            # но без повторного import на каждую главу.
            files = upscale.substitute(chapter_dir, files, pipe_on=False)
    if include_excluded:
        return files
    ex = excluded_names(chapter_dir)
    return [p for p in files if p.name not in ex] if ex else files


def page_sizes(pages: list[Path]) -> list[tuple[int, int]]:
    out = []
    for p in pages:
        with Image.open(p) as im:
            out.append(im.size)
    return out


def webtoon_check(pages: list[Path]) -> tuple[bool, int]:
    """-> (это вебтун?, число очень длинных кадров). Вебтун — если длинных кадров ≥ половины."""
    tall = sum(1 for w, h in page_sizes(pages) if h > WEBTOON_RATIO * w)
    return (tall * 2 >= len(pages) and tall > 0), tall


def contact_sheet(previews: list[Path], out: Path, title: str, width: int = 1600) -> Path:
    """Одна картинка со всеми листами (из previews/*.jpg), ~1600 px по ширине, с номерами листов."""
    n = len(previews)
    cols = 1 if n == 1 else 2 if n <= 4 else 3 if n <= 12 else 4
    pad, head = 12, 44
    tw = (width - pad * (cols + 1)) // cols
    with Image.open(previews[0]) as _im0:  # книжный формат — портретные превью
        th = round(tw * _im0.height / _im0.width)
    rows = math.ceil(n / cols)
    label = 22
    img = Image.new("RGB", (width, head + rows * (th + label + pad) + pad), (236, 236, 236))
    d = ImageDraw.Draw(img)
    d.text((pad, 10), title, fill=(30, 30, 30), font=_font(26))
    f = _font(18)
    for i, p in enumerate(previews):
        r, c = divmod(i, cols)
        x = pad + c * (tw + pad)
        y = head + r * (th + label + pad)
        with Image.open(p) as im:
            img.paste(im.convert("RGB").resize((tw, th), Image.LANCZOS), (x, y))
        d.rectangle([x - 1, y - 1, x + tw, y + th], outline=(150, 150, 150))
        d.text((x, y + th + 2), f"лист {i + 1}", fill=(60, 60, 60), font=f)
    img.save(out, quality=88)
    return out


def list_chapters(root: Path) -> list[Path]:
    root = Path(root)
    try:
        if not root.is_dir():
            return []
    except OSError:
        return []
    dirs = []
    try:
        with os.scandir(root) as it:
            for entry in it:
                try:
                    if entry.is_dir() and not is_service_folder(entry.name) and _scan_pages(root / entry.name):
                        dirs.append(root / entry.name)
                except OSError:
                    continue
    except OSError:
        return []
    return sorted(dirs, key=lambda d: natural_key(d.name))


@dataclass
class Options:
    margin_mm: float = 8.0       # поля листа (образец: 5 мм, см. README — почему 8)
    gap_mm: float = 5.0          # зазор между страницами (как в образце)
    rtl: bool = False            # True: первая страница справа
    marks: str = "through"       # through (сквозные линии + засечки) | corners | lines | both | none
    mark_len_mm: float = 2.2     # длина угловой метки
    mark_offset_mm: float = 0.8  # отступ метки от края страницы (метка не касается страницы)
    mark_px: int = 2             # толщина линии, px при 300 dpi (≈0,17 мм)
    caption: bool = True
    caption_mm: float = 1.9      # высота шрифта подписи
    spreads_alone: bool = False  # разворот (ширина > высоты) печатать один на листе
    safety_mm: float = 0.3       # запас к непечатаемой зоне при проверке
    unprintable_mm: dict = field(default_factory=lambda: dict(MP220_UNPRINTABLE_MM))
    cover: str = "none"         # none | first (обложка = первая страница) | separate (отдельным листом)
    cover_page: int | None = None  # страница-источник арта (1-based); None = авто по первым 4
    cover_style: str = "classic"   # classic | frame | minimal
    cover_art: str | None = None   # свой арт для обложки (задел под ИИ-обложку)
    cover_crop: list | None = None  # [x0, y0, x1, y1] — область кадра на странице cover_page (px исходника)
    cover_online: bool = True      # подтягивать название/переводчика с сайта (кэш cover_meta.json)
    page_numbers: bool = True      # мелкие серые номера страниц под страницами + «стр. 1-2 · лист 5/40» в углу
    page_numbers_pt: float = 6.5   # кегль номеров, pt
    imposition: str = "normal"     # normal | cut (под разрез: лицо [4k-3|4k-1], оборот [4k|4k-2] зеркально; поворот 180 только при layout.back_rotate_180) | saddle | fuji (Фудживание: тетради как saddle, одна пустая страница формата манги перед первой и одна после последней) | draft-saddle (черновик: одна сторона, тетрадь, сшивка по центру -> <сборка>/draft/)
    draft_variant: str = "spreads"  # spreads (листы через один печатью внутрь/наружу, полные развороты) | single
    sig_sheets: int = 5            # листов в тетради черновика
    stitch_holes: int = 5          # точек прокола на сгибе
    trim_marks: bool = True        # угловые метки обреза в черновике (с поправкой на creep)
    paper_mm: float = 0.1          # толщина листа для creep
    creep_ladder_mm: list | None = None  # t404: мм к сгибу по позиции листа в тетради (1=внешний ... N=внутренний); нули = выкл.
    side_marks: bool = True        # «л.N · 1|2»: сторона бумажного листа при ручной двусторонней печати
    reading: str = ""              # auto | ltr | rtl; "" = по старому rtl (True -> rtl вручную, False -> auto)
    reading_info: dict | None = None  # итог: direction, source (site|majority|manual|default), site, counts
    size: str = "max_a4"           # standard | max_a4 (поля до предела MP220) | book (1 стр. на A4 книжный)
    cut_gap_mm: float | None = None  # под разрез: промежуток между половинами по центру (None = config.json layout.cut_gap_mm, 4)
    glue_mm: float | None = None   # «максимум A4»: зона склейки по центру, мм на сторону (None = из config.json layout.glue_mm, 0 = выкл.)
    book_format: str = "145x205"   # для size=book: 145x205 | a5 (148×210)
    sheet_number: bool | None = None  # «лист N из M» на верхнем поле над левой страницей (None = config.json layout.sheet_number, по умолч. true)
    signature_sheets: int | None = None  # saddle: бумажных листов в тетрадке (None = config.json layout.signature_sheets, 5)
    margin_style: str | None = None  # v1 (прежние подписи) | v2 (крупно «ЛИСТ N/M · ЛИЦО/ОБОРОТ», «стр. N/всего», стрелки «низ»); None = config.json layout.margin_style, по умолч. v1
    corner_numbers: bool | None = None  # t311: сквозной номер страницы на срезаемом поле у верхнего наружного угла (None = config.json layout.corner_numbers, по умолч. true)
    feed_arrow: bool | None = None # стрелка «подача» на верхнем поле (None = config.json layout.feed_arrow, по умолч. true)
    align_outer: bool | None = None  # t363: saddle - контент страницы выравнивается по внешнему краю (линия реза), лишнее белое уходит к корешку (None = config.json layout.align_outer, по умолч. true)
    outer_pad_mm: float | None = None  # t363: отступ контента от линии реза, мм (None = config.json layout.outer_pad_mm, по умолч. 0,5)
    align_shift: dict | None = None  # t363: ручная поправка, мм, + = наружу: {"all": мм, "chapters": {"гл.2": мм}, "pages": {"гл.2/046-2.jpg": мм}}
    std_ratio: float | None = None  # t363: (расчётное) типовое отношение ширины к высоте страницы сборки - ширина общей ячейки
    descreen: bool = False  # t384: screentone melt before scale; sources on disk unchanged
    stitch_holes_back: bool | None = None  # t450: метки прокола и на обороте (None = config layout.stitch_holes_back, по умолч. true)
    fold_lines: bool | None = None  # пунктир сгиба в «под сшивание» (None = config layout.fold_lines, по умолч. true). Точки прокола не трогает.
    fold_line_back: bool | None = None  # пунктир сгиба на обороте (None = config layout.fold_line_back, по умолч. true). Лицевая линия не трогается.
    fold_first_sheet_only: bool | None = None  # сгиб и проколы только на первом листе тетради (None = config layout.fold_first_sheet_only, по умолч. true)
    edge_trim_marks: bool | None = None  # краевые метки реза: верх, низ, бока (None = config layout.edge_trim_marks, по умолч. true)
    trim_outer_only: bool | None = None  # линии среза только на лице внешнего листа тетради (None = config layout.trim_outer_only, по умолч. false)
    frame_white_mm: float | None = None  # белое с обеих сторон шире этого (мм на печати) — рамка, ставить по центру (None = config layout.frame_white_mm, по умолч. 3)
    keep_spread_pairs: bool | None = None  # половинки разрезанного разворота (-1 и -2) на одном развороте (None = config layout.keep_spread_pairs, по умолч. true)



COVER_MODES = ("none", "first", "separate")


def _maybe_descreen(im, opts):
    """t384: optional screentone melt before LANCZOS scale; no disk writes."""
    try:
        from .pipeline import is_active
        if is_active():  # t449: descreen уже сделан на исходнике в конвейере
            return im
    except Exception:
        pass
    if not getattr(opts, "descreen", False):
        return im
    from .descreen import maybe_descreen
    return maybe_descreen(im, True)


def _font(px: int):
    for name in ("arial.ttf", "segoeui.ttf", "DejaVuSans.ttf"):
        for base in ("C:/Windows/Fonts/", ""):
            try:
                return ImageFont.truetype(base + name, px)
            except OSError:
                pass
    return ImageFont.load_default()


_HALF_RE = re.compile(r"^(?P<stem>.+)-(?P<n>[12])$", re.I)


def _keep_spread_pairs(opts) -> bool:
    """Держать половинки разрезанного разворота на одном развороте. По умолчанию включено."""
    return _opt_flag(opts, "keep_spread_pairs", "keep_spread_pairs", True)


def _half_key(path: Path, labels: dict | None):
    """(глава, основа имени, '1'|'2') или None. Глава — из подписи «гл.N/файл», иначе папка файла."""
    if not isinstance(path, Path):
        return None
    m = _HALF_RE.match(Path(path).stem)
    if not m:
        return None
    lab = (labels or {}).get(path) or (labels or {}).get(Path(path))
    if lab and "/" in str(lab):
        chap = str(lab).rsplit("/", 1)[0]
    else:
        chap = Path(path).parent.name
    return chap, m.group("stem").casefold(), m.group("n")


def _is_half_pair(a: Path, b: Path, labels: dict | None) -> bool:
    """Соседние файлы «имя-1» и «имя-2» одной главы. Порядок уже чтение: -1 первая (справа при RTL), -2 вторая."""
    ka, kb = _half_key(a, labels), _half_key(b, labels)
    return bool(ka and kb and ka[0] == kb[0] and ka[1] == kb[1] and ka[2] == "1" and kb[2] == "2")


def _mate_later(pages: list[Path], i: int, labels: dict | None) -> bool:
    """-1, чья -2 есть дальше по списку, но не следующим файлом: рядом их уже не поставить без перестановки."""
    k = _half_key(pages[i], labels)
    if not k or k[2] != "1" or i + 1 >= len(pages):
        return False
    nxt = _half_key(pages[i + 1], labels)
    if nxt and nxt[0] == k[0] and nxt[1] == k[1] and nxt[2] == "2":
        return False
    for p in pages[i + 2:]:
        m = _half_key(p, labels)
        if m and m[0] == k[0] and m[1] == k[1] and m[2] == "2":
            return True
    return False


def _page_wide(path: Path) -> bool:
    if not isinstance(path, Path) or Path(path).name == BLANK_NAME or Path(path).name.startswith("_slot-"):
        return False
    try:
        with Image.open(path) as im:
            return im.width > im.height
    except OSError:
        return False


class SpreadSlot:
    """Место под замену: начало тома, граница главы или крайний случай внутри главы."""

    def __init__(self, role: str, key: str, chapter: str = "", place: str = ""):
        self.role = role
        self.key = key
        self.chapter = chapter
        self.place = place

    @property
    def name(self) -> str:
        return f"_slot-{self.key}.png"


def _write_spread_blank(dest_dir: Path, sample: Path | None) -> Path:
    """Белая портретная страница. Широкий образец не копируем: пустая не должна занять разворот целиком."""
    dest = Path(dest_dir) / BLANK_NAME
    if not dest.is_file():
        w, h = _portrait_size(sample)
        dest.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (w, h), "white").save(dest)
    return dest


def _portrait_size(sample: Path | None) -> tuple[int, int]:
    w, h = 80, 120
    if sample is not None:
        try:
            with Image.open(sample) as im:
                w, h = im.size
        except OSError:
            pass
    if w > h:
        w, h = h, w
    return max(1, int(w)), max(1, int(h))


def _slot_placeholder(dest: Path, sample: Path | None, slot: SpreadSlot) -> None:
    """Серая страница с подписью «под замену» — как заполнитель обложки главы, пока нет своей картинки."""
    w, h = _portrait_size(sample)
    im = Image.new("RGB", (w, h), (238, 238, 238))
    d = ImageDraw.Draw(im)
    b = max(2, min(w, h) // 40)
    d.rectangle([b, b, w - b - 1, h - b - 1], outline=(0, 0, 0), width=max(1, b // 2))
    title = "под замену"
    sub = slot.place or ("в начале тома" if slot.role == "lead" else "перед главой")
    f1 = _font(max(12, min(w // 6, h // 8)))
    f2 = _font(max(10, min(w // 10, h // 14)))

    def _center(text, font, y, fill):
        box = d.textbbox((0, 0), text, font=font)
        d.text(((w - (box[2] - box[0])) // 2, y), text, font=font, fill=fill)

    _center(title, f1, int(h * 0.38), (0, 0, 0))
    _center(sub, f2, int(h * 0.55), (60, 60, 60))
    dest.parent.mkdir(parents=True, exist_ok=True)
    im.save(dest)


def _materialize_slot(slot: SpreadSlot, replace_dir: Path | None, blank_dir: Path, sample: Path | None) -> tuple[Path, bool]:
    """Своя картинка слота, если её уже положили в панель. Иначе серый заполнитель в сборке."""
    if replace_dir is not None:
        for ext in (".png", ".jpg", ".jpeg", ".webp"):
            got = Path(replace_dir) / f"{slot.key}{ext}"
            if got.is_file():
                return got, True
    dest = Path(blank_dir) / slot.name
    if not dest.is_file():
        _slot_placeholder(dest, sample, slot)
    return dest, False


def _sig_spans(n: int, sheets: int) -> list[tuple[int, int]]:
    """Отрезки страниц тетрадей, как их режет saddle: последняя тетрадь короче, хвост добивается до кратности 4."""
    S = max(1, int(sheets or 1))
    if n <= 0:
        return []
    n = n + (4 - n % 4) % 4
    spans, base = [], 0
    while base < n:
        sn = min(S, (n - base) // 4)
        if sn < 1:
            break
        spans.append((base, base + 4 * sn))
        base += 4 * sn
    return spans


def saddle_openings(n: int, signature_sheets: int) -> list[tuple[int, int]]:
    """Индексы (0-based), которые после сшивания лежат на одном развороте: стр. (2,3), (4,5), … внутри тетради.
    Последняя страница тетради смотрит на обложку следующей, это не разворот пары."""
    out = []
    for a, b in _sig_spans(n, signature_sheets):
        for j in range(a + 1, b - 1, 2):
            out.append((j, j + 1))
    return out


def _spread_slot_ok(index: int, mode: str, total: int, sheets: int) -> bool:
    if mode == "sheet":
        return index % 2 == 0
    if mode == "facing":
        if index % 2 == 0:
            return False
        for a, b in _sig_spans(total, sheets):
            if a <= index < b:
                return index + 1 < b
        return False
    return False


def _gap_key(path: Path, labels: dict | None, n: int) -> str:
    key = _half_key(path, labels)
    raw = f"{key[0]}-{key[1]}" if key else Path(path).stem
    safe = re.sub(r"[^0-9A-Za-z]+", "-", raw).strip("-")[:40] or "pair"
    return f"gap-{safe}-{n}"


def _structural_head(seq) -> int:
    """Служебные страницы в начале (обложка, пустая Фудживания): слоты ставятся после них."""
    n = 0
    for p in seq:
        name = getattr(p, "name", "")
        if name in (BLANK_NAME, COVER_NAME) or str(name).startswith("_slot-"):
            n += 1
            continue
        break
    return n


def _paper_account(n: int, per_sheet: int) -> tuple[int, int]:
    """(бумажных листов, пустых в конце до полного листа). Лист дуплекса — 4 слота, черновика — 2."""
    per = max(1, int(per_sheet or 4))
    pad = (-n) % per
    return (n + pad) // per, pad


def _chapter_of(page, labels: dict | None) -> str:
    if isinstance(page, SpreadSlot):
        return page.chapter or ""
    lab = (labels or {}).get(page) or (labels or {}).get(Path(page)) if isinstance(page, Path) else None
    if lab and "/" in str(lab):
        return str(lab).rsplit("/", 1)[0]
    if isinstance(page, Path):
        return page.parent.name
    return ""


def _split_chapters(pages: list, labels: dict | None) -> list[tuple[str, list]]:
    groups: list[tuple[str, list]] = []
    for p in pages:
        name = _chapter_of(p, labels)
        if groups and groups[-1][0] == name:
            groups[-1][1].append(p)
        else:
            groups.append((name, [p]))
    return groups


def _safe_slot_id(text: str) -> str:
    return re.sub(r"[^0-9A-Za-z]+", "-", str(text)).strip("-")[:40] or "ch"


def _cursor_ok(cursor: int, mode: str, signature_sheets: int) -> bool:
    """Чётность листа или позиция в полной тетради. Короткая последняя тетрадь проверяется отдельно."""
    if mode == "sheet":
        return cursor % 2 == 0
    if mode == "facing":
        span = 4 * max(1, int(signature_sheets or 1))
        return cursor % 2 == 1 and (cursor % span) != span - 1
    return False


def _need_shift(cursor: int, mode: str, signature_sheets: int) -> int | None:
    limit = 4 * max(1, int(signature_sheets or 1)) + 4
    for k in range(0, limit):
        if _cursor_ok(cursor + k, mode, signature_sheets):
            return k
    return None


_WIDE_CACHE: dict = {}


def _page_wide_cached(path) -> bool:
    if not isinstance(path, Path):
        return False
    key = str(path)
    got = _WIDE_CACHE.get(key)
    if got is None:
        got = _page_wide(path)
        _WIDE_CACHE[key] = got
    return got


def _place_chapter(pages: list, labels, cursor: int, pos: int, *, mode: str, signature_sheets: int,
                   reset_wide: bool, allow_internal: bool, chapter: str) -> dict:
    """Разложить одну главу с курсора. Внутренние слоты — только если пара ещё не на развороте."""
    out: list = []
    aligned = failed = internal = pairs = 0
    gap_n = 0
    i = 0
    sheet_mode = mode == "sheet" and reset_wide
    while i < len(pages):
        if i + 1 < len(pages) and _is_half_pair(pages[i], pages[i + 1], labels):
            pairs += 1
            k = _need_shift(cursor, mode, signature_sheets)
            if k is None:
                failed += 1
                out.extend((pages[i], pages[i + 1]))
                cursor += 2
                pos += 2
            elif k == 0 or not allow_internal:
                if k == 0:
                    aligned += 1
                else:
                    failed += 1
                out.extend((pages[i], pages[i + 1]))
                cursor += 2
                pos += 2
            else:
                for _j in range(k):
                    gap_n += 1
                    out.append(SpreadSlot("gap", _gap_key(pages[i], labels, gap_n), chapter,
                                          f"внутри главы {chapter}"))
                internal += k
                aligned += 1
                out.extend((pages[i], pages[i + 1]))
                cursor += k + 2
                pos += k + 2
            i += 2
            continue
        if _mate_later(pages, i, labels):
            pairs += 1
            failed += 1
        out.append(pages[i])
        if sheet_mode and _page_wide_cached(pages[i]):
            cursor = 0
        else:
            cursor += 1
        pos += 1
        i += 1
    return {"items": out, "cursor": cursor, "pos": pos, "aligned": aligned, "failed": failed,
            "internal": internal, "pairs": pairs}


def _boundary_slots(count: int, first: bool, chapter: str) -> list:
    if not count:
        return []
    if first:
        return [SpreadSlot("lead", f"lead-{i + 1}", chapter, "начало тома") for i in range(count)]
    safe = _safe_slot_id(chapter)
    place = f"перед главой {chapter}"
    return [SpreadSlot("before", f"before-{safe}-{i + 1}", chapter, place) for i in range(count)]


def align_spread_halves(pages: list[Path], labels: dict | None = None, *, mode: str = "sheet",
                        signature_sheets: int = 1, blank_dir: Path | None = None,
                        reset_wide: bool = False, per_sheet: int = 4, frozen_head: int = 0,
                        frozen_tail: int = 0, replace_dir: Path | None = None) -> tuple[list[Path], dict]:
    """Пары «-1»/«-2» на одном развороте.

    Сдвиг 0/1/2 слота под замену — в начале тома и перед каждой главой (чётность копится).
    Вставка внутрь главы только если у пар главы разная чётность и границей это не лечится.
    Меньше всего: сначала несобранные пары, потом слоты, потом бумажные листы с добивкой в конце.
    """
    pages = list(pages)
    empty = {"pairs": 0, "aligned": 0, "blanks": 0, "failed": 0, "lead": 0, "internal": 0,
             "end_pad": 0, "sheets": 0, "slots": [], "where": [], "conflicts": []}
    if mode == "none":
        i = 0
        while i < len(pages):
            if i + 1 < len(pages) and _is_half_pair(pages[i], pages[i + 1], labels):
                empty["pairs"] += 1
                empty["failed"] += 1
                i += 2
            elif _mate_later(pages, i, labels):
                empty["pairs"] += 1
                empty["failed"] += 1
                i += 1
            else:
                i += 1
        return pages, empty

    head_n = max(0, min(int(frozen_head or 0), len(pages)))
    tail_n = max(0, min(int(frozen_tail or 0), len(pages) - head_n))
    head, tail = pages[:head_n], (pages[-tail_n:] if tail_n else [])
    body = pages[head_n:len(pages) - tail_n if tail_n else len(pages)]
    has_pair = any(_is_half_pair(pages[i], pages[i + 1], labels) or _mate_later(pages, i, labels)
                   for i in range(len(pages) - 1))
    if not has_pair:
        sheets, end_pad = _paper_account(len(pages), per_sheet)
        empty["sheets"], empty["end_pad"] = sheets, end_pad
        return pages, empty

    chapters = _split_chapters(body, labels)
    cursor = head_n
    if mode == "sheet" and reset_wide:
        cursor = 0
        for p in head:
            cursor = 0 if _page_wide_cached(p) else cursor + 1
    _PLAN_LABELS = labels
    # _place_chapter в ДП вызывается с labels=None — подменяем через глобал на время плана.
    items, plan = _plan_with_labels(chapters, head_n, cursor, labels=labels, mode=mode,
                                   signature_sheets=signature_sheets, reset_wide=reset_wide,
                                   per_sheet=per_sheet, tail_len=tail_n)
    walked = list(head) + items + list(tail)
    # Точная проверка последней короткой тетради: если пара всё же на краю, один проход добивает слот.
    walked, extra = _fix_short_signature(walked, labels, mode=mode, signature_sheets=signature_sheets,
                                         reset_wide=reset_wide and mode == "sheet")
    if extra:
        plan["internal"] = plan.get("internal", 0) + extra["internal"]
        plan["slots"] = plan.get("slots", 0) + extra["internal"]
        plan["aligned"] = extra["aligned"]
        plan["failed"] = extra["failed"]
        plan["pairs"] = extra["pairs"]
        for name, n in extra["by_chapter"].items():
            plan.setdefault("where", []).append({"place": f"внутри главы {name}", "n": n, "chapter": name})
            plan.setdefault("conflicts", []).append(name)
        sheets, end_pad = _paper_account(len(walked), per_sheet)
        plan["sheets"], plan["end_pad"] = sheets, end_pad
    sample = next((p for p in body if isinstance(p, Path)), None)
    final: list[Path] = []
    slots = []
    for p in walked:
        if isinstance(p, SpreadSlot):
            if blank_dir is None and replace_dir is None:
                continue
            path, filled = _materialize_slot(p, replace_dir, blank_dir or replace_dir, sample)
            final.append(path)
            slots.append({"id": p.key, "role": p.role, "file": path.name, "filled": filled,
                          "chapter": p.chapter, "place": p.place})
        else:
            final.append(Path(p))
    plan["slots"] = slots
    plan["blanks"] = len(slots)
    plan["internal"] = sum(1 for s in slots if s["role"] == "gap")
    plan["lead"] = sum(1 for s in slots if s["role"] == "lead")
    return final, plan


def _plan_with_labels(chapters, start_pos, start_cursor, *, labels, mode, signature_sheets, reset_wide,
                      per_sheet, tail_len):
    """Та же ДП, но _place_chapter видит подписи глав."""
    memo: dict = {}

    def rec(i: int, pos: int, cursor: int):
        key = (i, pos, cursor)
        hit = memo.get(key)
        if hit is not None:
            return hit
        if i == len(chapters):
            sheets, end_pad = _paper_account(pos + tail_len, per_sheet)
            memo[key] = {"aligned": 0, "failed": 0, "pairs": 0, "slots": 0, "internal": 0,
                         "sheets": sheets, "end_pad": end_pad, "shift": None}
            return memo[key]
        name = chapters[i][0]
        best = None
        best_rank = None
        for shift in (0, 1, 2):
            laid = _place_chapter(chapters[i][1], labels, cursor + shift, pos + shift, mode=mode,
                                  signature_sheets=signature_sheets, reset_wide=reset_wide,
                                  allow_internal=True, chapter=name)
            sub = rec(i + 1, laid["pos"], laid["cursor"])
            cand = {"aligned": laid["aligned"] + sub["aligned"], "failed": laid["failed"] + sub["failed"],
                    "pairs": laid["pairs"] + sub["pairs"], "slots": shift + laid["internal"] + sub["slots"],
                    "internal": laid["internal"] + sub["internal"], "sheets": sub["sheets"],
                    "end_pad": sub["end_pad"], "shift": shift}
            rank = (-cand["aligned"], cand["slots"], cand["sheets"], cand["internal"], shift)
            if best is None or rank < best_rank:
                best, best_rank = cand, rank
        memo[key] = best
        return best

    plan = rec(0, start_pos, start_cursor)
    items: list = []
    where = []
    conflicts = []
    pos, cursor = start_pos, start_cursor
    for i, (name, ch_pages) in enumerate(chapters):
        shift = memo[(i, pos, cursor)]["shift"] or 0
        items.extend(_boundary_slots(shift, i == 0, name))
        laid = _place_chapter(ch_pages, labels, cursor + shift, pos + shift, mode=mode,
                              signature_sheets=signature_sheets, reset_wide=reset_wide,
                              allow_internal=True, chapter=name)
        items.extend(laid["items"])
        if shift:
            where.append({"place": "начало тома" if i == 0 else f"перед главой {name}",
                          "n": shift, "chapter": name})
        if laid["internal"]:
            where.append({"place": f"внутри главы {name}", "n": laid["internal"], "chapter": name})
            conflicts.append(name)
        pos, cursor = laid["pos"], laid["cursor"]
    plan["where"] = where
    plan["conflicts"] = conflicts
    plan["lead"] = next((w["n"] for w in where if w["place"] == "начало тома"), 0)
    return items, plan


def _fix_short_signature(pages: list, labels, *, mode: str, signature_sheets: int, reset_wide: bool) -> tuple[list, dict | None]:
    """Если пара попала на край короткой последней тетради, вставить слот прямо перед ней."""
    if mode != "facing":
        return pages, None
    out: list = []
    moved = False
    by: dict[str, int] = {}
    aligned = failed = pairs = internal = 0
    i = 0
    while i < len(pages):
        if i + 1 < len(pages) and _is_half_pair(pages[i], pages[i + 1], labels):
            pairs += 1
            rest = len(pages) - i
            k = None
            limit = 4 * max(1, int(signature_sheets or 1)) + 4
            for cand in range(0, limit):
                if _spread_slot_ok(len(out) + cand, mode, len(out) + cand + rest, signature_sheets):
                    k = cand
                    break
            if k:
                chap = _chapter_of(pages[i], labels)
                for j in range(1, k + 1):
                    out.append(SpreadSlot("gap", _gap_key(pages[i], labels, j) + "-edge", chap,
                                          f"внутри главы {chap}"))
                internal += k
                by[chap] = by.get(chap, 0) + k
                moved = True
            if k is None:
                failed += 1
            else:
                aligned += 1
            out.extend((pages[i], pages[i + 1]))
            i += 2
            continue
        out.append(pages[i])
        i += 1
    if not moved:
        return pages, None
    return out, {"internal": internal, "aligned": aligned, "failed": failed, "pairs": pairs, "by_chapter": by}


def spread_pair_warnings(stats: dict | None) -> list[str]:
    if not stats or not stats.get("pairs"):
        return []
    out = []
    if stats.get("aligned") or stats.get("blanks") or stats.get("lead") or stats.get("internal") or stats.get("where"):
        out.append(
            f"половинки разворота: в начале {stats.get('lead', 0)} стр., "
            f"вставок внутри {stats.get('internal', 0)}, "
            f"слотов под замену {stats.get('blanks', 0)}, "
            f"листов {stats.get('sheets', 0)}, рядом {stats.get('aligned', 0)} пар.")
        where = [w for w in (stats.get("where") or []) if w.get("n")]
        if where:
            out.append("слоты под замену: " + "; ".join(f"{w['place']}: {w['n']}" for w in where) + ".")
    for name in stats.get("conflicts") or []:
        out.append(f"половинки разворота: внутри главы {name} пары разной чётности, "
                   f"сдвигом перед главой не выровнять.")
    if stats.get("failed"):
        out.append(f"половинки разворота: не удалось поставить рядом {stats['failed']} пар")
    return out


def _groups_cut(flat: list[Path], labels: dict | None, keep: bool) -> list[list[Path]]:
    """Под разрез. Без пар — прежняя схема [1|3]/[2|4]. Пара -1/-2 остаётся на одной стороне листа."""
    groups = []
    for k in range(0, len(flat), 4):
        a, b, c, d = flat[k:k + 4]
        if keep and (_is_half_pair(a, b, labels) or _is_half_pair(c, d, labels)):
            if _is_half_pair(c, d, labels) and not _is_half_pair(a, b, labels):
                groups += [[c, d], [a, b]]
            else:
                groups += [[a, b], [c, d]]
        else:
            groups += [[a, c], [b, d]]
    return groups


def _group(pages: list[Path], opts: Options) -> list[list[Path]]:
    if not opts.spreads_alone:
        return [pages[i:i + 2] for i in range(0, len(pages), 2)]
    groups, cur = [], []
    for p in pages:
        with Image.open(p) as im:
            wide = im.width > im.height
        if wide:
            if cur:
                groups.append(cur); cur = []
            groups.append([p])
        else:
            cur.append(p)
            if len(cur) == 2:
                groups.append(cur); cur = []
    if cur:
        groups.append(cur)
    return groups


def _margins(opts: Options) -> tuple[int, int, int, int]:
    corner = opts.mark_offset_mm + opts.mark_len_mm
    if opts.marks == "through":  # в «максимум A4» засечки укорачиваются до печатаемой зоны, нужны только линии
        need = 0.25 if getattr(opts, "size", "standard") == "max_a4" else corner
    else:
        need = {"corners": corner, "both": corner, "lines": 0.2}.get(opts.marks, 0.0)
    u = opts.unprintable_mm
    out = [mm(max(opts.margin_mm, u[k] + opts.safety_mm + need + 0.05)) for k in ("left", "right", "top", "bottom")]
    if getattr(opts, "size", "standard") == "max_a4":
        # t314: на ВЕРХНЕМ и НИЖНЕМ внешних полях всегда есть полоса под номера и подписи (как в обычной раскладке «максимум»),
        # иначе в cut/saddle (страницы выше, зазор у сгиба узкий) метки некуда ставить, а в зазор между страницами нельзя
        for i, k in ((2, "top"), (3, "bottom")):
            out[i] = max(out[i], mm(u[k] + opts.safety_mm) + LABEL_STRIP_PX)
    return tuple(out)


def cover_size(pages: list[Path], opts: Options) -> tuple[int, int]:
    """Размер обложки = размер обычной (не разворот) страницы главы в ячейке пары, px @300 dpi."""
    if getattr(opts, "size", "") == "book":
        r = book_rect(opts)
        return r[2] - r[0], r[3] - r[1]
    ml, mr, mt, mb = _margins(opts)
    cw, ch = (SHEET_W - ml - mr - mm(opts.gap_mm)) // 2, SHEET_H - mt - mb
    ratio = 2 ** -0.5
    for p in pages[:6]:
        with Image.open(p) as im:
            w, h = im.size
        if w < h <= WEBTOON_RATIO * w:
            ratio = w / h
            break
    s = min(cw / ratio, ch)
    return max(1, int(s * ratio)), max(1, int(s))


def _sewn(opts) -> bool:
    """Тетради со сгибом: «под сшивание» и «Фудживание» (твёрдый переплёт)."""
    return getattr(opts, "imposition", "") in ("saddle", "fuji")


def render_sheet(chapter: str, group: list[Path], idx: int, total: int, opts: Options, labels: dict | None = None,
                 pnums: dict | None = None, rot180: bool = False, sheet_label: str | None = None,
                 back_mirror: bool = False, seq: dict | None = None, norm: dict | None = None,
                 norm_ratio: float | None = None):
    """Возвращает (PIL.Image, info). info содержит прямоугольники страниц и элементов для проверки.

    labels: {Path: "гл.142/001.jpg"} — имена страниц для склейки (у разных глав одинаковые 001.jpg).
    norm: настройки нормализации страниц (normalize.settings); None = config.json layout.normalize.
    norm_ratio: типовое отношение ширина/высота страниц сборки (None = opts.std_ratio) - общий формат на все листы."""
    labels = labels or {}
    norm = norm if norm is not None else normalize.config_settings()
    if back_mirror:  # оборот без поворота (layout.back_rotate_180=false): колонки зеркально [4|2], страница 2 ровно за 1
        opts = replace(opts, rtl=not opts.rtl)
    if rot180:  # cut-оборот: рисуем зеркально (rtl наоборот, непечатаемые поля переставлены), потом поворот 180
        u0 = dict(opts.unprintable_mm)
        opts = replace(opts, rtl=not opts.rtl, unprintable_mm={"left": u0["right"], "right": u0["left"], "top": u0["bottom"], "bottom": u0["top"]})
    names = [labels.get(p) or p.name for p in group]
    sheet = Image.new("RGB", (SHEET_W, SHEET_H), "white")
    d = ImageDraw.Draw(sheet)
    g = mm(opts.gap_mm)
    # поля по сторонам: не меньше margin_mm и не меньше, чем нужно меткам снаружи страницы, чтобы они
    # остались в печатаемой зоне MP220 (справа она 5 мм — важно для широких разворотов)
    ml, mr, mt, mb = _margins(opts)
    ch = SHEET_H - mt - mb
    single = len(group) == 1
    lone = False  # t228: одиночная узкая страница (нечётный хвост) - в свою половину, вторая половина = пустой слот
    if single:
        with Image.open(group[0]) as _im:
            lone = _im.width <= _im.height
        single = not lone
    cw = SHEET_W - ml - mr if single else (SHEET_W - ml - mr - g) // 2
    glue = opts.size == "max_a4" and not single and (opts.glue_mm or 0) > 0
    cutg = opts.imposition == "cut" and not single and opts.size != "book"
    if cutg:  # под разрез: промежуток cut_gap_mm ровно по центру (по половине с каждой стороны), линия разреза в центре
        glue = True
        GC, GG = SHEET_W // 2, mm((opts.cut_gap_mm if opts.cut_gap_mm is not None else _cfg_cut_gap_mm()) / 2)
        cw = min(GC - GG - ml, SHEET_W - mr - GC - GG)
    elif glue:  # по центру: линия реза (лист пополам), по бокам на glue_mm — линии сгиба; страницы к внешним краям
        GC, GG = SHEET_W // 2, mm(opts.glue_mm)
        cw = min(GC - GG - ml, SHEET_W - mr - GC - GG)
    # Нормализация: один обрезной формат на все листы сборки, поля слева = справа и сверху = снизу,
    # середина между страницами = центр листа. Разворот на весь лист и книжный формат не трогаем.
    nbox = None
    if norm.get("on") and not single and opts.size != "book":
        nbox = normalize.trim_box(SHEET_W, SHEET_H, GG if glue else (g + 1) // 2, max(ml, mr, mt, mb),
                                  ratio=norm_ratio if norm_ratio is not None else opts.std_ratio,
                                  spine_white_max=mm(norm["spine_white_max_mm"]), dpi=DPI)
        cw, ch = nbox.page_w, nbox.page_h

    raw, src_sizes = [], []
    for p in group:
        im = Image.open(p)
        im.load()
        im = im.convert("RGB")
        im = _maybe_descreen(im, opts)  # t384 before scale
        src_sizes.append(im.size)
        raw.append(im)
    # t363: сшивание - общая ячейка стандартной ширины, контент выравнивается по внешнему краю (по линии реза)
    wc = None
    if (_sewn(opts) and len(group) == 2 and not lone and not single and opts.size != "book"
            and opts.std_ratio and all(im.width <= im.height for im in raw)):
        wc = nbox.page_w if nbox else min(cw, round(ch * opts.std_ratio))
    imgs = []
    if not nbox:
        for im in raw:
            s = min(cw / im.width, ch / im.height)
            imgs.append(im.resize((max(1, int(im.width * s)), max(1, int(im.height * s))), Image.LANCZOS))

    order = list(range(len(group)))
    if opts.rtl:
        order.reverse()  # первая страница справа
    align_info, align_warn, norm_info = [], [], []
    if nbox:
        # Каждая страница - ровно в формат: по высоте, наружный край на линии реза, лишняя ширина снимается
        # с белого поля у корешка. t363 (сшивание): сдвиг контента к линии реза остаётся, считается в том же проходе.
        do_align = bool(wc) and (opts.align_outer if opts.align_outer is not None else _cfg_align_outer())
        pad_mm = opts.outer_pad_mm if opts.outer_pad_mm is not None else _cfg_outer_pad_mm()
        for i, src in enumerate(raw):
            plain = group[i].name in (COVER_NAME, BLANK_NAME)
            outer_left = (not opts.rtl) if lone else order.index(i) == 0
            wl, wr = (0, 0) if plain else normalize.white_cols(src)
            k = nbox.page_h / src.height
            m_out, m_in = (wl, wr) if outer_left else (wr, wl)
            m_out, m_in = round(m_out * k), round(m_in * k)
            man = align_shift_mm(opts, names[i]) if wc else 0.0
            left_mm = wl * k * 25.4 / DPI
            right_mm = wr * k * 25.4 / DPI
            frame_mm = _frame_white_mm(opts)
            # Рамка: белое с обеих сторон. Ручной сдвиг важнее и оставляет прежнее выравнивание к обрезу.
            is_frame = bool(do_align and not plain and abs(man) < 1e-9
                            and left_mm > frame_mm and right_mm > frame_mm)
            if is_frame:
                cell, rep = normalize.center_frame(src, nbox.page_w, nbox.page_h, mm(pad_mm))
                side_l, side_r = rep.pop("side_white_px")
                rep["spine_white_px"] = side_r if outer_left else side_l
                a_px = 0
            else:
                auto = max(0, m_out - mm(pad_mm)) if (not plain and 0 < m_out <= mm(ALIGN_CAP_MM)) else 0
                a_px = (auto + (mm(abs(man)) * (1 if man >= 0 else -1))) if do_align else 0
                cell, rep = normalize.normalize_page(src, nbox.page_w, nbox.page_h, "right" if outer_left else "left",
                                                     white=(wl, wr), outer_shift=a_px, inner_pad=mm(norm["inner_pad_mm"]),
                                                     max_squeeze=norm["max_squeeze"])
            imgs.append(cell)
            if not plain:
                norm_info.append({"page": names[i], **rep})
            if wc:
                align_info.append({"page": names[i], "side": "L" if outer_left else "R", "m_out_mm": round(m_out / DPI * 25.4, 2),
                                   "m_in_mm": round(m_in / DPI * 25.4, 2), "shift_mm": round(a_px / DPI * 25.4, 2),
                                   "manual_mm": man, "scale": rep["scale"], "centered": bool(rep.get("centered"))})
                if rep["cut_out_px"] > mm(ALIGN_WARN_MM):
                    align_warn.append((names[i], f"контент срезан по линии реза снаружи на {rep['cut_out_px'] / DPI * 25.4:.1f} мм (ручной сдвиг больше белого поля)"))
    elif wc:
        do_align = opts.align_outer if opts.align_outer is not None else _cfg_align_outer()
        pad_mm = opts.outer_pad_mm if opts.outer_pad_mm is not None else _cfg_outer_pad_mm()
        hc = ch  # t391: fixed slot height for all sheets (was max per sheet)
        cells = []
        for i, (im, src) in enumerate(zip(imgs, raw)):
            plain = group[i].name in (COVER_NAME, BLANK_NAME)
            outer_left = order.index(i) == 0
            m_out = m_in = 0
            if not plain:
                cl, cr = content_cols(src)
                m_out, m_in = (cl, cr) if outer_left else (cr, cl)
                m_out, m_in = round(m_out * im.width / src.width), round(m_in * im.width / src.width)
            man = align_shift_mm(opts, names[i])
            src_l, src_r = (0, 0) if plain else content_cols(src)
            k_src = (im.height / src.height) if src.height else 1.0
            left_mm = src_l * k_src * 25.4 / DPI
            right_mm = src_r * k_src * 25.4 / DPI
            is_frame = bool(do_align and not plain and abs(man) < 1e-9
                            and left_mm > _frame_white_mm(opts) and right_mm > _frame_white_mm(opts))
            if is_frame:
                cell, rep = normalize.center_frame(src, wc, hc, mm(pad_mm))
                a_px = 0
                rec = {"page": names[i], "side": "L" if outer_left else "R", "m_out_mm": round(m_out / DPI * 25.4, 2),
                       "m_in_mm": round(m_in / DPI * 25.4, 2), "shift_mm": 0.0, "manual_mm": man,
                       "scale": rep["scale"], "centered": True}
                cells.append(cell)
                align_info.append(rec)
                continue
            auto = max(0, m_out - mm(pad_mm)) if (not plain and 0 < m_out <= mm(ALIGN_CAP_MM)) else 0
            a_px = auto + (mm(abs(man)) * (1 if man >= 0 else -1))
            rec = {"page": names[i], "side": "L" if outer_left else "R", "m_out_mm": round(m_out / DPI * 25.4, 2),
                   "m_in_mm": round(m_in / DPI * 25.4, 2), "shift_mm": round(a_px / DPI * 25.4, 2), "manual_mm": man, "scale": 1.0}
            if do_align:
                cell, f, c_out, c_in = _align_page(im, wc, hc, m_out, m_in, a_px, outer_left)
                rec["scale"] = round(f, 4)
                if c_out > mm(ALIGN_WARN_MM):
                    align_warn.append((names[i], f"контент срезан по линии реза снаружи на {c_out / DPI * 25.4:.1f} мм (ручной сдвиг больше белого поля)"))
                if c_in > mm(ALIGN_WARN_MM):
                    align_warn.append((names[i], f"контент срезан у корешка на {c_in / DPI * 25.4:.1f} мм (не помещается в ячейку)"))
                cells.append(cell)
            else:
                over = im.width - wc - m_out  # ячейка шире стандартной, контент заходит за стандартную линию реза
                if over > mm(ALIGN_WARN_MM) and not plain:
                    align_warn.append((names[i], f"контент заходит за стандартную линию реза на {over / DPI * 25.4:.1f} мм"))
            align_info.append(rec)
        imgs = cells if do_align else _common_cell(imgs, wc or cw, ch)
    else:
        imgs = _common_cell(imgs, cw, ch)  # t391: layout-constant slot
    if lone:  # пустой слот-заглушка той же ячейки: страница не центрируется поверх линии реза
        imgs = imgs + [None]
        order = [0, 1] if not opts.rtl else [1, 0]
    # t404: сдвиг лесенки — только содержимое внутри уже готовых слотов, блок не двигаем
    creep = _creep_mm(opts, idx, sheet_label) if _sewn(opts) else 0.0
    creep_px = mm(creep) if creep else 0
    if creep_px and not single:
        imgs = [
            (im if im is None else _shift_toward_spine(im, creep_px, spine_on_right=(order.index(i) == 0)))
            for i, im in enumerate(imgs)
        ]
    # t404: линия сгиба = геометрический центр листа на лице и обороте.
    # Несимметричные ml/mr (непечатаемая зона) больше не сдвигают блок в «печатаемую середину».
    # Выравнивание по торцу (t363) остаётся внутри фиксированных слотов.
    fold_x = SHEET_W // 2
    pages_rects, slots = [], {}
    for pos, i in enumerate(order):
        im = imgs[i]
        if im is None:  # пустой слот: только сдвиг, ничего не рисуем
            continue
        if nbox:  # формат и его место одинаковы на всех листах
            x, y = nbox.rect("left" if pos == 0 else "right")[:2]
            sheet.paste(im, (x, y))
            slots[i] = (x, y, x + im.width, y + im.height)
            continue
        if glue:
            x = GC - GG - im.width if pos == 0 else GC + GG
        elif not single:
            x = fold_x - (g // 2) - im.width if pos == 0 else fold_x + (g - g // 2)
        else:
            x = ml + (SHEET_W - ml - mr - im.width) // 2
        y = mt + (SHEET_H - mt - mb - im.height) // 2
        sheet.paste(im, (x, y))
        rect = (x, y, x + im.width, y + im.height)  # [x0, x1) полуоткрытый
        slots[i] = rect
    for i in range(len(group)):
        pages_rects.append(slots[i])
    if lone:
        order = [0]

    elements = []  # (kind, (x0,y0,x1,y1)) для проверки
    ink = (0, 0, 0)
    w = opts.mark_px
    off, ln = mm(opts.mark_offset_mm), mm(opts.mark_len_mm)
    # инженерная метка не должна залезать к соседней странице: внутри зазора ограничиваем длину
    inner_ln = max(mm(0.6), min(ln, g // 2 - off - mm(0.3)))

    clip = _printable(opts)
    back_side = bool(rot180 or back_mirror)
    # Срез только на лице внешнего листа (j=1) тетради. Оборот внешнего и все внутренние — без линий среза.
    # По умолчанию выключено: линии среза на каждом листе, как раньше.
    # edge_trim_marks=false убирает все краевые метки (верх, низ, бока). Линия сгиба остаётся.
    draw_trim = _edge_trim_marks_on(opts)
    if draw_trim and _sewn(opts) and _trim_outer_only(opts):
        _tno, _j, _sn = _sig_sheet_j(idx, opts, sheet_label)
        draw_trim = _j == 1 and not back_side

    def line(kind, x0, y0, x1, y1):
        box = (min(x0, x1), min(y0, y1), max(x0, x1) + 1, max(y0, y1) + 1)
        if opts.marks == "through":  # засечки — сколько влезает в печатаемую зону («максимум A4»: почти без полей)
            box = (max(box[0], clip[0]), max(box[1], clip[1]), min(box[2], clip[2]), min(box[3], clip[3]))
            if box[2] <= box[0] or box[3] <= box[1] or max(box[2] - box[0], box[3] - box[1]) < mm(0.6):
                return
        d.rectangle([box[0], box[1], box[2] - 1, box[3] - 1], fill=ink)
        elements.append((kind, box))

    if draw_trim:
      for (x0, y0, x1, y1) in pages_rects:
        L, T, R, B = x0, y0, x1 - 1, y1 - 1  # последние пиксели страницы
        left_inner = any(r[2] <= x0 and x0 - r[2] <= g + 2 for r in pages_rects if r != (x0, y0, x1, y1))
        right_inner = any(r[0] >= x1 and r[0] - x1 <= g + 2 for r in pages_rects if r != (x0, y0, x1, y1))
        hl_left = inner_ln if left_inner else ln
        hl_right = inner_ln if right_inner else ln
        if opts.marks in ("corners", "both", "through"):
            # t371: saddle - у сгиба (внутренние кромки у центра) коротких меток нет, остаётся только пунктир сгиба
            sad_in = _sewn(opts)
            for cx, side in ((L, -1), (R, 1)):
                if sad_in and (left_inner if side < 0 else right_inner):
                    continue
                vx0 = cx if side < 0 else cx - w + 1
                # вертикальные метки: продолжение боковых краёв вверх и вниз
                line("mark", vx0, T - off - ln, vx0 + w - 1, T - off - 1)
                line("mark", vx0, B + off + 1, vx0 + w - 1, B + off + ln)
            for cy, side in ((T, -1), (B, 1)):
                hy0 = cy if side < 0 else cy - w + 1
                # горизонтальные метки: продолжение верхнего/нижнего края влево и вправо
                if not (sad_in and left_inner):
                    line("mark", L - off - hl_left, hy0, L - off - 1, hy0 + w - 1)
                if not (sad_in and right_inner):
                    line("mark", R + off + 1, hy0, R + off + hl_right, hy0 + w - 1)
        if opts.marks in ("lines", "both"):
            # тонкая рамка вплотную снаружи страницы: резать по линии
            gray = (90, 90, 90)
            for box in ((L - 1, T - 1, R + 2, T), (L - 1, B + 1, R + 2, B + 2),
                        (L - 1, T - 1, L, B + 2), (R + 1, T - 1, R + 2, B + 2)):
                d.rectangle([box[0], box[1], box[2] - 1, box[3] - 1], fill=gray)
                elements.append(("line", box))

    if draw_trim and opts.marks == "through":
        _through_lines(d, pages_rects, clip, elements, w, skip_v=(GC - GG, GC + GG - w) if glue else ())
    if glue:
        if _sewn(opts):  # сгиб и проколы: по умолчанию только лист 1 тетради
            if _fold_marks_on_sheet(opts, idx, sheet_label):
                if _fold_line_here(opts, back_side):
                    _dash_line(d, "v", GC - w // 2, clip[1], clip[3], w, pages_rects, elements, fill=(150, 150, 150), dash_mm=0.6, per_mm=2.0)
                if (not back_side) or stitch_holes_back_enabled(opts):
                    _stitch_holes(d, GC, pages_rects, opts, elements)
        else:
            _dash_line(d, "v", GC - w // 2, clip[1], clip[3], w, pages_rects, elements)
        # t372: saddle - боковых пунктиров (края зоны склейки) нет, только пунктир сгиба и точки под шитьё
        for fx in (() if cutg or _sewn(opts) else (GC - GG, GC + GG - w)):  # сгиб — точки 0,4/0,8 мм, темнее
            _dash_line(d, "v", fx, clip[1], clip[3], w, pages_rects, elements, fill=(70, 70, 70), dash_mm=0.4, per_mm=1.2)
    if _sewn(opts) and not glue and len(pages_rects) >= 2 and _fold_marks_on_sheet(opts, idx, sheet_label):
        # итоговое сшивание без клея: сгиб посередине между страницами — пунктир + точки прокола, как в черновике
        _rs = sorted(pages_rects, key=lambda r: r[0])
        fcx = (_rs[0][2] + _rs[1][0]) // 2
        if _fold_line_here(opts, back_side):
            _dash_line(d, "v", fcx - w // 2, clip[1], clip[3], w, pages_rects, elements, fill=(150, 150, 150), dash_mm=0.6, per_mm=2.0)
        if (not back_side) or stitch_holes_back_enabled(opts):
            _stitch_holes(d, fcx, pages_rects, opts, elements)
    # t314: НИКАКИХ надписей на внутренних полосах (сгиб/разрез/зазор между страницами) — только линии и метки реза;
    # подписи — на внешних полях (верх: подпись листа и номера, низ: «стр. …»)
    if opts.size != "max_a4" and opts.side_marks and _margin_style(opts) != "v2" and not (
            opts.sheet_number if opts.sheet_number is not None else _cfg_sheet_number()):
        _draw_side_mark(d, pages_rects, idx, opts, elements)
    if opts.size == "max_a4":
        pass
    elif opts.page_numbers:
        if not rot180:  # при rot180 — после поворота (иначе текст вверх ногами и занимает верхний угол)
            _draw_page_numbers(d, group, pages_rects, order, idx, total, opts, pnums or {}, elements)
    elif opts.caption:
        font = _font(mm(opts.caption_mm))
        for i, (x0, y0, x1, y1) in enumerate(pages_rects):
            if group[i].name == COVER_NAME:
                what = "обложка"
            elif "/" in names[i]:
                pre, fn = names[i].rsplit("/", 1)
                what = f"{pre} стр. {Path(fn).stem}"
            else:
                what = f"стр. {group[i].stem}"
            text = f"{chapter} · {what} · лист {idx}/{total}" + (" · RTL" if opts.rtl else "")
            tb = d.textbbox((0, 0), text, font=font)
            tw, th = tb[2] - tb[0], tb[3] - tb[1]
            tx = (x0 + x1) // 2 - tw // 2
            ty = y1 + mm(1.0)  # под страницей, за линией реза
            if ty + th > SHEET_H - mm(opts.unprintable_mm["bottom"] + opts.safety_mm):
                ty = y0 - mm(1.0) - th  # не влезло снизу — над страницей
            d.text((tx - tb[0], ty - tb[1]), text, fill=(60, 60, 60), font=font)
            elements.append(("caption", (tx, ty, tx + tw, ty + th)))

    if rot180:  # стрелка и номер листа - после поворота: край подачи тот же (правый край картинки)
        sheet = sheet.transpose(Image.ROTATE_180)
        d = ImageDraw.Draw(sheet)
        _f = lambda b: (SHEET_W - b[2], SHEET_H - b[3], SHEET_W - b[0], SHEET_H - b[1])
        pages_rects = [_f(r) for r in pages_rects]
        elements = [(k, _f(b)) for k, b in elements]
        order = order[::-1]
        opts = replace(opts, rtl=not opts.rtl, unprintable_mm=u0)
        clip = _printable(opts)
        if opts.size != "max_a4" and opts.page_numbers:
            _draw_page_numbers(d, group, pages_rects, order, idx, total, opts, pnums or {}, elements)
    if back_mirror:  # стрелка/номер листа — в той же логике, что на лице
        opts = replace(opts, rtl=not opts.rtl)
    if opts.corner_numbers if opts.corner_numbers is not None else _cfg_corner_numbers():
        _draw_corner_numbers(sheet, d, group, pages_rects, seq, pnums or {}, elements, clip, w)
    if opts.size == "max_a4" and opts.page_numbers:
        _draw_bottom_pages_text(sheet, d, group, pages_rects, idx, total, opts, pnums or {}, elements, clip, w)
    _draw_feed_arrow(sheet, d, pages_rects, idx, opts, elements, clip, w)
    _draw_sheet_number(sheet, d, pages_rects, idx, total, opts, elements, clip, w, label=sheet_label,
                       extra=chapters_text(group, pnums), force=bool(opts.side_marks))
    dpis = [round(src_sizes[i][0] / ((pages_rects[i][2] - pages_rects[i][0]) / DPI)) for i in range(len(group))]
    info = {"index": idx, "pages": names, "src_sizes": src_sizes, "page_dpi": dpis,
            "spreads": [names[i] for i in range(len(group)) if src_sizes[i][0] > src_sizes[i][1]],
            "order_left_to_right": [names[i] for i in order],
            "page_rects_px": pages_rects, "elements": elements,
            "stitch_holes_px": [((b[0] + b[2] - 1) / 2, (b[1] + b[3] - 1) / 2) for k, b in elements if k == "stitch"],
            "side": "back" if (rot180 or back_mirror) else "front"}
    if len(pages_rects) >= 2:
        _rs = sorted(pages_rects, key=lambda r: r[0])
        _fold = (_rs[0][2] + _rs[1][0]) / 2
        _t, _j, _sn = _sig_sheet_j(idx, opts, sheet_label) if _sewn(opts) else (0, 0, 0)
        info.update(fold_x_px=_fold, fold_off_mm=round((_fold - SHEET_W / 2) * 25.4 / DPI, 3),
                    outer_mm={"left": round(_rs[0][0] * 25.4 / DPI, 2), "right": round((SHEET_W - _rs[-1][2]) * 25.4 / DPI, 2)},
                    creep_mm=round(creep, 2), sig_pos={"tetrad": _t, "sheet": _j, "of": _sn},
                    debug_layout=True)
    if wc:
        _rs = sorted(pages_rects, key=lambda r: r[0])
        info.update(align=align_info, align_warn=align_warn, std_cell_w_px=wc,
                    std_cut_x_px=[_rs[0][2] - wc, _rs[1][0] + wc] if len(_rs) == 2 else [])
    if nbox:
        info.update(norm_box=nbox.to_dict(), norm_reports=norm_info)
    if lone:
        info["empty_slots"] = ["right" if not opts.rtl else "left"]  # пустой слот под генерацию
    return sheet, info


PN_GRAY = (128, 128, 128)


def _pn_prefix(label: str) -> str:
    return re.sub(r"^(гл|ch)\.\s*", r"\1. ", label.strip())


def page_number_map(pages: list[Path], labels: dict | None) -> dict:
    """{Path: (префикс главы или None, номер страницы в главе с 1)}; в склейке нумерация с 1 в каждой главе."""
    out, cnt = {}, {}
    for p in pages:
        lab = (labels or {}).get(p)
        pre = _pn_prefix(lab.rsplit("/", 1)[0]) if lab and "/" in lab else None
        cnt[pre] = cnt.get(pre, 0) + 1
        out[p] = (pre, cnt[pre])
    return out


def _draw_page_numbers(d, group, rects, order, idx, total, opts, pnums, elements):
    """Номер под каждой страницей (за линией реза) и «гл. N · стр. a-b · лист i/n» у правого края.
    Всё в поле листа: не на рисунке и не в непечатаемой зоне MP220."""
    font = _font(max(12, round(opts.page_numbers_pt / 72 * DPI)))
    u, sf = opts.unprintable_mm, opts.safety_mm
    lim_b = SHEET_H - mm(u["bottom"] + sf)
    lim_t = mm(u["top"] + sf)
    lim_l, lim_r = mm(u["left"] + sf), SHEET_W - mm(u["right"] + sf)
    # t325: кегль по высоте нижнего поля (от линии реза + 1 мм до печатаемого края), не выше LABEL_MAX_MM и не мельче прежнего
    _below = lim_b - (max(r[3] for r in rects) + mm(1.0))
    _old = max(12, round(opts.page_numbers_pt / 72 * DPI))
    if _below > 0:
        _f, _b = _fit_font(d, "стр. 000-000 · лист 00/00", min(_below - 1, mm(LABEL_MAX_MM)), round(mm(LABEL_MAX_MM) * 1.5), _old)
        if _f is not None:
            font = _f
    gap_mark = mm(opts.mark_offset_mm + opts.mark_len_mm + 0.6) if opts.marks in ("corners", "both", "through") else mm(1.0)
    boxes = []

    def put(text, cx=None, right=None, below_y=None, above_y=None):
        tb = d.textbbox((0, 0), text, font=font)
        tw, th = tb[2] - tb[0], tb[3] - tb[1]
        tx = cx - tw // 2 if cx is not None else right - tw
        tx = max(lim_l, min(tx, lim_r - tw))
        for ty in ([below_y + mm(1.0)] if below_y is not None else []) + ([above_y - mm(1.0) - th] if above_y is not None else []):
            box = (tx, ty, tx + tw, ty + th)
            if ty >= lim_t and ty + th <= lim_b and not any(_overlap(box, b) for b in boxes):
                d.text((tx - tb[0], ty - tb[1]), text, fill=PN_GRAY, font=font)
                boxes.append(box)
                elements.append(("caption", box))
                return True
        return False

    nums = []
    for i, (x0, y0, x1, y1) in enumerate(rects):
        if group[i].name in (COVER_NAME, BLANK_NAME):
            continue
        pre, n = pnums.get(group[i], (None, None))
        if n is None:
            n = group[i].stem
        nums.append((pre, n))
        put(str(n), cx=(x0 + x1) // 2, below_y=y1, above_y=y0)
    # диапазон: по порядку чтения (не зависит от RTL), с префиксом главы для склеек
    parts, seen = [], {}
    for pre, n in nums:
        seen.setdefault(pre, []).append(n)
    for pre, ns in seen.items():
        rng = f"{ns[0]}" if len(ns) == 1 else f"{ns[0]}-{ns[-1]}"
        parts.append((f"{pre} · " if pre else "") + f"стр. {rng}")
    text = " / ".join(parts) if parts else "обложка"
    text += f" · лист {idx}/{total}"
    right_edge = max(r[2] for r in rects)
    top_edge, bot_edge = min(r[1] for r in rects), max(r[3] for r in rects)
    # у правого края блока, отступив от угловых меток; не влезло — у левого края, затем сверху
    if not put(text, right=right_edge - gap_mark, below_y=bot_edge, above_y=top_edge):
        left_edge = min(r[0] for r in rects)
        tb = d.textbbox((0, 0), text, font=font)
        put(text, right=left_edge + gap_mark + (tb[2] - tb[0]), below_y=bot_edge, above_y=top_edge)


# ---------- размер страницы и «сквозные линии» реза ----------
SIZES = ("standard", "max_a4", "book")
BOOK_FORMATS = {"145x205": (145.0, 205.0), "a5": (148.0, 210.0)}
MARK_MODES = ("through", "corners", "lines", "both", "none")
BOOK_W, BOOK_H = SHEET_H, SHEET_W  # A4 книжный 2480×3508
THROUGH_GRAY = (140, 140, 140)


def apply_size(opts, log=None):
    """«максимум A4»: поля до предела MP220 (3–5,6 мм), зазор 3 мм; «книжный»: 1 страница на A4 книжный."""
    size = opts.size if opts.size in SIZES else "standard"
    opts.size = size
    if opts.book_format not in BOOK_FORMATS:
        opts.book_format = "145x205"
    ly = _cfg_layout_safe()
    # настройки панели (config.json "layout"): применяются, только если заданы - иначе прежние умолчания
    for k in ("mark_len_mm", "mark_offset_mm", "caption_mm", "safety_mm", "paper_mm", "page_numbers_pt"):
        if isinstance(ly.get(k), (int, float)):
            setattr(opts, k, float(ly[k]))
    # Глобальное значение — только запас, если у сборки своё число листов ещё не задано.
    # Иначе config.layout.signature_sheets затирает выбор главы (3 листа становились 4).
    if opts.signature_sheets is None and isinstance(ly.get("signature_sheets"), (int, float)):
        opts.signature_sheets = max(1, min(20, int(ly["signature_sheets"])))
    n = int(getattr(opts, "signature_sheets", None) or 0) or _cfg_signature_sheets()
    opts.creep_ladder_mm = _normalize_creep_ladder(ly.get("creep_ladder_mm") if getattr(opts, "creep_ladder_mm", None) is None else opts.creep_ladder_mm, n)
    if size == "standard":
        if isinstance(ly.get("margin_mm"), (int, float)):
            opts.margin_mm = float(ly["margin_mm"])
        if isinstance(ly.get("gap_mm"), (int, float)):
            opts.gap_mm = float(ly["gap_mm"])
    bf = ly.get("book_formats")
    if isinstance(bf, dict):
        for k, v in bf.items():
            if isinstance(v, (list, tuple)) and len(v) == 2:
                BOOK_FORMATS[str(k)] = (float(v[0]), float(v[1]))
    if size == "max_a4":
        if opts.glue_mm is None:  # «для сшивания» (saddle): свой отступ у сгиба, config layout.saddle_glue_mm (2 мм/сторона)
            opts.glue_mm = _cfg_saddle_glue_mm() if _sewn(opts) else _cfg_glue_mm()
        opts.margin_mm = float(ly.get("max_a4_margin_mm", 3.0))
        opts.gap_mm = 2 * opts.glue_mm if opts.glue_mm > 0 else float(ly.get("max_a4_gap_mm", 3.0))
    if opts.imposition == "cut" and opts.cut_gap_mm is None:
        opts.cut_gap_mm = _cfg_cut_gap_mm()
    if log:
        log("  размер: " + {"standard": "стандарт", "max_a4": "максимум A4",
                            "book": "книжный " + opts.book_format.replace("x", "×").replace("a5", "A5 148×210")}[size])
    return opts


def default_print_opts() -> Options:
    """Типовые опции панели: «максимум A4», развороты в паре (не отдельно).
    Поля и склейка — как apply_size читает из config.json (max_a4_margin_mm=3, glue_mm)."""
    return apply_size(replace(Options(), size="max_a4", spreads_alone=False))


def slot_px(w: int, h: int, opts: Options | None = None) -> tuple[int, int, str]:
    """Размер слота страницы на листе (px @ 300 dpi) и тип: half | full | book.

    Совпадает с логикой render_sheet: портрет и разворот в паре занимают половину листа
    (с учётом склейки/зазора); разворот отдельно (spreads_alone) — всю ширину между полями;
    книжный формат — обрезной прямоугольник book_rect."""
    opts = apply_size(replace(opts if opts is not None else Options()))
    if opts.size == "book":
        br = book_rect(opts)
        return br[2] - br[0], br[3] - br[1], "book"
    ml, mr, mt, mb = _margins(opts)
    ch = SHEET_H - mt - mb
    alone = (w > h) and bool(opts.spreads_alone)
    if alone:
        return SHEET_W - ml - mr, ch, "full"
    g = mm(opts.gap_mm)
    cw = (SHEET_W - ml - mr - g) // 2
    glue = opts.size == "max_a4" and (opts.glue_mm or 0) > 0
    cutg = opts.imposition == "cut"
    if cutg:
        GC, GG = SHEET_W // 2, mm((opts.cut_gap_mm if opts.cut_gap_mm is not None else _cfg_cut_gap_mm()) / 2)
        cw = min(GC - GG - ml, SHEET_W - mr - GC - GG)
    elif glue:
        GC, GG = SHEET_W // 2, mm(opts.glue_mm)
        cw = min(GC - GG - ml, SHEET_W - mr - GC - GG)
    return int(cw), int(ch), "half"


def page_sheet_dpi(w: int, h: int, opts: Options | None = None, *, worst_spread: bool = True) -> int:
    """Фактический dpi страницы на листе: DPI / scale, где scale = min(cw/w, ch/h).
    Как в render_sheet: dpis = round(src_w / (placed_w / DPI)).

    Для разворотов (w>h) по умолчанию берётся меньший dpi из двух раскладок: в паре (половина
    листа) и отдельно (весь лист). Так апскейл не пропустит широкий разворот, даже если
    «развороты отдельно» включат позже."""
    if w <= 0 or h <= 0:
        return 0
    opts = apply_size(replace(opts if opts is not None else Options()))
    cw, ch, _kind = slot_px(w, h, opts)
    if cw <= 0 or ch <= 0:
        return 0
    s = min(cw / w, ch / h)
    if s <= 0:
        return 0
    dpi = int(round(DPI / s))
    if worst_spread and w > h and opts.size != "book" and not opts.spreads_alone:
        dpi2 = page_sheet_dpi(w, h, replace(opts, spreads_alone=True), worst_spread=False)
        if dpi2:
            dpi = min(dpi, dpi2)
    return dpi


def _cfg_threads(explicit=None) -> int:
    """config.json "layout": {"threads": 1} - сколько листов одного тайтла рендерить параллельно (1 = последовательно)."""
    v = explicit if explicit else _cfg_layout_safe().get("threads", 1)
    try:
        return max(1, min(32, int(v)))
    except (TypeError, ValueError):
        return 1


def _opt_flag(opts, name: str, cfg_key: str, default: bool) -> bool:
    """Поле Options, если задано; иначе config.json layout.<cfg_key>; иначе default."""
    v = getattr(opts, name, None) if opts is not None else None
    if v is None:
        raw = _cfg_layout_safe().get(cfg_key, default)
        if isinstance(raw, str):
            return raw.strip().lower() not in ("0", "false", "no", "off", "")
        return default if raw is None else bool(raw)
    return bool(v)


def _fold_lines_on(opts) -> bool:
    """Пунктир линии сгиба. По умолчанию включён. Точки прокола от этого не зависят."""
    return _opt_flag(opts, "fold_lines", "fold_lines", True)


def _fold_line_back_on(opts) -> bool:
    """Пунктир сгиба на обороте. По умолчанию включён. Лицевая линия не зависит от этого."""
    return _opt_flag(opts, "fold_line_back", "fold_line_back", True)


def _fold_line_here(opts, back: bool) -> bool:
    if not _fold_lines_on(opts):
        return False
    if back and not _fold_line_back_on(opts):
        return False
    return True


def _fold_first_sheet_only(opts) -> bool:
    """Сгиб и проколы только на первом листе тетради. Ключа нет — включено."""
    return _opt_flag(opts, "fold_first_sheet_only", "fold_first_sheet_only", True)


def _fold_marks_on_sheet(opts, idx: int, sheet_label: str | None) -> bool:
    """Лист тетради, на котором вообще можно рисовать сгиб и проколы. Переключатели оборота применяются отдельно."""
    if not _fold_first_sheet_only(opts):
        return True
    _t, j, _sn = _sig_sheet_j(idx, opts, sheet_label)
    return j == 1


def _edge_trim_marks_on(opts) -> bool:
    """Краевые метки реза (верх, низ, бока). По умолчанию включены."""
    return _opt_flag(opts, "edge_trim_marks", "edge_trim_marks", True)


def _trim_outer_only(opts) -> bool:
    """Линии среза только на лице внешнего листа тетради. По умолчанию выключено — метки на каждом листе."""
    return _opt_flag(opts, "trim_outer_only", "trim_outer_only", False)


def _cfg_layout_safe() -> dict:
    import json as _j
    try:
        return (_j.loads((Path(__file__).parent / "config.json").read_text(encoding="utf-8-sig")).get("layout") or {})
    except Exception:
        return {}


def _cfg_cut_gap_mm() -> float:
    """config.json "layout": {"cut_gap_mm": 4} - под разрез: промежуток между половинами (по 2 мм от линии разреза)."""
    try:
        import json as _j
        v = (_j.loads((Path(__file__).parent / "config.json").read_text(encoding="utf-8-sig")).get("layout") or {}).get("cut_gap_mm", 4.0)
        return min(30.0, max(0.0, float(v)))
    except Exception:
        return 4.0


def _cfg_saddle_glue_mm() -> float:
    """config.json "layout": {"saddle_glue_mm": 2} - «для сшивания»: отступ от сгиба до страницы с каждой стороны (промежуток = 2x)."""
    try:
        import json as _j
        v = (_j.loads((Path(__file__).parent / "config.json").read_text(encoding="utf-8-sig")).get("layout") or {}).get("saddle_glue_mm", 2.0)
        return min(30.0, max(0.0, float(v)))
    except Exception:
        return 2.0


def _cfg_glue_mm() -> float:
    """config.json → "layout": {"glue_mm": 5} — ширина полосы склейки на каждую сторону от линии реза."""
    try:
        import json as _j
        v = (_j.loads((Path(__file__).parent / "config.json").read_text(encoding="utf-8-sig")).get("layout") or {}).get("glue_mm", 5.0)
        return max(0.0, float(v))
    except Exception:
        return 5.0


def _cfg_feed_arrow() -> bool:
    """config.json → "layout": {"feed_arrow": true} — стрелка края подачи на полях листа."""
    try:
        import json as _j
        v = (_j.loads((Path(__file__).parent / "config.json").read_text(encoding="utf-8-sig")).get("layout") or {}).get("feed_arrow", True)
        return bool(v)
    except Exception:
        return True


FEED_GRAY = (110, 110, 110)


FEED_TEXT_FRONT = "подача: этим краем в принтер первым"
FEED_TEXT_BACK = "оборот: лист перевёрнут вокруг длинного края, этот край снова первым, печатью от себя"
FEED_EDGES = ("top", "bottom", "left", "right")
FEED_DIRS = ("right", "left", "up", "down")


def _cfg_layout() -> dict:
    try:
        return json.loads((Path(__file__).parent / "config.json").read_text(encoding="utf-8-sig")).get("layout") or {}
    except Exception:
        return {}


def _arrow(d, x0, y0, x1, y1, direction, lw, fill):
    """Стрелка в прямоугольнике (x0,y0)-(x1,y1), остриём в сторону direction."""
    cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
    if direction in ("right", "left"):
        hl = min(y1 - y0, (x1 - x0) // 2) // 2 * 2
        if direction == "right":
            d.rectangle([x0, cy - lw // 2, x1 - hl // 2, cy + lw // 2], fill=fill)
            d.polygon([(x1, cy), (x1 - hl // 2 - 2, cy - hl // 2), (x1 - hl // 2 - 2, cy + hl // 2)], fill=fill)
        else:
            d.rectangle([x0 + hl // 2, cy - lw // 2, x1, cy + lw // 2], fill=fill)
            d.polygon([(x0, cy), (x0 + hl // 2 + 2, cy - hl // 2), (x0 + hl // 2 + 2, cy + hl // 2)], fill=fill)
    else:
        hl = min(x1 - x0, (y1 - y0) // 2) // 2 * 2
        if direction == "down":
            d.rectangle([cx - lw // 2, y0, cx + lw // 2, y1 - hl // 2], fill=fill)
            d.polygon([(cx, y1), (cx - hl // 2, y1 - hl // 2 - 2), (cx + hl // 2, y1 - hl // 2 - 2)], fill=fill)
        else:
            d.rectangle([cx - lw // 2, y0 + hl // 2, cx + lw // 2, y1], fill=fill)
            d.polygon([(cx, y0), (cx - hl // 2, y0 + hl // 2 + 2), (cx + hl // 2, y0 + hl // 2 + 2)], fill=fill)


def _draw_feed_arrow(sheet, d, rects, idx, opts, elements, clip, w):
    """Стрелка подачи с подсказкой на поле листа. По умолчанию — верхнее поле у правого края, «подача →»
    (драйвер MP220 поворачивает альбомный лист на 270°, первым в принтер входит ПРАВЫЙ край картинки).
    config.json layout: feed_arrow (вкл/выкл), feed_arrow_edge top|bottom|left|right (на каком поле),
    feed_arrow_dir right|left|up|down (куда указывает), feed_arrow_text_front / _back (текст подсказки).
    Только в пустом месте: не на странице, не на метках реза (проверка по пикселям), иначе не рисуется."""
    cfg = _cfg_layout()
    fa = opts.feed_arrow if opts.feed_arrow is not None else _cfg_feed_arrow()
    if not fa or not rects:
        return
    edge = cfg.get("feed_arrow_edge") if cfg.get("feed_arrow_edge") in FEED_EDGES else "top"
    direction = cfg.get("feed_arrow_dir") if cfg.get("feed_arrow_dir") in FEED_DIRS else "right"
    leaf, side = side_of(idx)
    text = str(cfg.get("feed_arrow_text_front" if side == 1 else "feed_arrow_text_back") or "").strip() or \
        (FEED_TEXT_FRONT if side == 1 else FEED_TEXT_BACK)
    gap = w + mm(0.6)
    L, T = min(r[0] for r in rects), min(r[1] for r in rects)
    R, B = max(r[2] for r in rects), max(r[3] for r in rects)
    horiz = edge in ("top", "bottom")
    if horiz:  # полоса поля: вдоль длинной стороны
        a0, a1 = (clip[1], T - gap) if edge == "top" else (B + gap, clip[3])
        lo, hi = L + mm(4), R - mm(7)   # t311: у правого угла поля — номер страницы
        # t325: номер в углу крупнее и может быть шире 7 мм — стрелка отступает от него
        for _k, _b in elements:
            if _k == "caption" and _b[3] <= a1 + gap and _b[1] >= a0 - 1 and _b[0] > (L + R) // 2:
                hi = min(hi, _b[0] - mm(1.2))
    else:
        a0, a1 = (clip[0], L - gap) if edge == "left" else (R + gap, clip[2])
        lo, hi = T + mm(4), B - mm(4)
    h = a1 - a0
    if h < 18:
        return
    px = min(h, mm(2.6))
    font = _font(px)
    tb = d.textbbox((0, 0), text, font=font)
    tw, th = tb[2] - tb[0], tb[3] - tb[1]
    aw = mm(7) if direction in (("right", "left") if horiz else ("up", "down")) else px  # стрелка вдоль полосы — длинная
    need = aw + mm(1.5) + tw
    if hi - need < lo:
        return
    lw = max(3, px // 6)
    if horiz:
        xr = hi
        xl = xr - need
        box = (xl, a0, xr + 1, a1)
    else:
        yt = lo
        box = (a0, yt, a1, yt + need + 1)
    crop = sheet.crop(box).convert("L")
    if crop.getextrema()[0] < 250:                 # что-то уже нарисовано — не перекрываем
        return
    timg = Image.new("L", (tw + 2, th + 2), 0)
    ImageDraw.Draw(timg).text((1 - tb[0], 1 - tb[1]), text, fill=255, font=font)
    if horiz:
        ty = a0 + (h - th) // 2
        sheet.paste(FEED_GRAY, (xl, ty), timg)
        ac = a0 + h // 2
        _arrow(d, xr - aw, ac - px // 2, xr, ac + px // 2, direction, lw, FEED_GRAY)
    else:  # боковое поле: текст повёрнут (снизу вверх), стрелка у верхнего конца
        rimg = timg.rotate(90, expand=True)
        tx = a0 + (h - rimg.width) // 2
        sheet.paste(FEED_GRAY, (tx, yt + aw + mm(1.5)), rimg)
        ac = a0 + h // 2
        _arrow(d, ac - px // 2, yt, ac + px // 2, yt + aw, direction, lw, FEED_GRAY)
    elements.append(("feed_arrow", box))


def _cfg_back_rotate_180() -> bool:
    """config.json layout.back_rotate_180: поворачивать оборот cut/saddle на 180° (по умолч. false —
    при перевороте вокруг длинного края тем же краем подачи вперёд оборот выходит правильно без поворота)."""
    try:
        return bool((json.loads((Path(__file__).parent / "config.json").read_text(encoding="utf-8-sig")).get("layout") or {}).get("back_rotate_180", False))
    except Exception:
        return False


def _cfg_signature_sheets() -> int:
    try:
        v = (json.loads((Path(__file__).parent / "config.json").read_text(encoding="utf-8-sig")).get("layout") or {}).get("signature_sheets", 5)
        return max(1, min(20, int(v)))
    except Exception:
        return 5


def _cfg_paper_mm() -> float:
    try:
        v = _cfg_layout().get("paper_mm")
        return 0.1 if v is None else max(0.0, min(2.0, float(v)))
    except (TypeError, ValueError):
        return 0.1


def _normalize_creep_ladder(raw, n: int | None = None) -> list[float]:
    """Список мм на позицию листа (индекс 0 = внешний). Длина n (= листов в тетради), значения 0..10."""
    n = max(1, int(n if n else (_cfg_signature_sheets())))
    out = []
    if isinstance(raw, (list, tuple)):
        out = list(raw)
    elif raw not in (None, ""):
        try:
            out = [raw]
        except Exception:
            out = []
    vals = []
    for i in range(n):
        try:
            v = float(out[i]) if i < len(out) else 0.0
        except (TypeError, ValueError, IndexError):
            v = 0.0
        vals.append(max(0.0, min(10.0, round(v, 2))))
    return vals


def auto_creep_ladder(n: int | None = None, paper_mm: float | None = None) -> list[float]:
    """Линейная лесенка: внешний 0, каждый следующий лист +(толщина)."""
    n = max(1, int(n if n else _cfg_signature_sheets()))
    t = _cfg_paper_mm() if paper_mm is None else max(0.0, min(2.0, float(paper_mm)))
    return [round(i * t, 2) for i in range(n)]


def _cfg_creep_ladder(n: int | None = None) -> list[float]:
    try:
        raw = _cfg_layout().get("creep_ladder_mm")
    except Exception:
        raw = None
    return _normalize_creep_ladder(raw, n)


def _sig_sheet_j(idx: int, opts=None, sheet_label: str | None = None) -> tuple[int, int, int]:
    """Позиция бумажного листа в тетради: (тетрадь, j, sn), j=1 внешний, sn=листов в этой тетради."""
    if sheet_label:
        m = re.search(r"тетр\.?\s*(\d+)\s*·\s*лист\s*(\d+)\s*из\s*(\d+)", str(sheet_label))
        if m:
            return int(m.group(1)), int(m.group(2)), int(m.group(3))
    S = 0
    if opts is not None:
        S = int(getattr(opts, "signature_sheets", None) or 0)
    S = S or _cfg_signature_sheets()
    leaf = (int(idx) + 1) // 2
    tno = (leaf - 1) // S + 1
    j = (leaf - 1) % S + 1
    return tno, j, S


def _creep_mm(opts, idx: int, sheet_label: str | None = None) -> float:
    if not _sewn(opts):
        return 0.0
    t, j, sn = _sig_sheet_j(idx, opts, sheet_label)
    raw = getattr(opts, "creep_ladder_mm", None)
    ladder = _normalize_creep_ladder(raw if raw is not None else _cfg_creep_ladder(sn), sn)
    if j < 1:
        return 0.0
    return ladder[min(j, len(ladder)) - 1]


def _shift_toward_spine(cell: Image.Image, creep_px: int, spine_on_right: bool) -> Image.Image:
    """t404: сдвиг содержимого ячейки к сгибу; слот не двигается. Лишнее у корешка обрезается, у торца — белое."""
    if creep_px <= 0 or cell is None:
        return cell
    out = Image.new("RGB", cell.size, "white")
    dx = int(creep_px) if spine_on_right else -int(creep_px)
    out.paste(cell, (dx, 0))
    return out


# t281: версия кода сборки = хеш файлов, которые рисуют пиксели листов (не mtime).
# Панель (server.py, library.py, duplex.py, printing.py, bottasks.py) листы не рисует:
# подпись главы и имя склейки уже в отпечатке листа (sheet_src_fp), настройки — в options и cfg_fp.
# Входит в ключ кеша и в manifest ("code_ver").
CODE_VER_FILES = ("layout.py", "draft.py", "cover.py", "cover_art.py", "cover_sheet.py", "cover_case.py",
                  "reading.py", "pdf.py", "normalize.py", "dither.py", "descreen.py",
                  "pipeline.py", "pipe_layout.py", "upscale.py")


def _calc_code_ver() -> str:
    import hashlib
    h = hashlib.sha1()
    here = Path(__file__).parent
    for f in CODE_VER_FILES:
        p = here / f
        if p.is_file():
            h.update(f.encode("utf-8"))
            h.update(hashlib.sha1(p.read_bytes()).digest())
    return h.hexdigest()[:10]


CODE_VER = _calc_code_ver()  # считается при запуске: соответствует коду, который реально загружен


def cfg_fp() -> str:
    """Отпечаток настроек config.json "layout" (без threads) - входит в ключ кеша и manifest."""
    import hashlib
    try:
        ly = json.loads((Path(__file__).parent / "config.json").read_text(encoding="utf-8-sig")).get("layout") or {}
    except Exception:  # noqa: BLE001
        ly = {}
    ly = {k: v for k, v in ly.items() if k != "threads"}
    return hashlib.sha1(json.dumps(ly, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()[:10]


def saddle_fp(opts=None) -> dict:
    """Отпечаток параметров «для сшивания» (пишется в manifest): отступ у сгиба и шаги меток прокола."""
    g = getattr(opts, "glue_mm", None) if opts is not None else None
    n = int(getattr(opts, "signature_sheets", None) or 0) if opts is not None else 0
    n = n or _cfg_signature_sheets()
    raw = getattr(opts, "creep_ladder_mm", None) if opts is not None else None
    return {"glue_mm": float(g if g is not None else _cfg_saddle_glue_mm()), "stitch_marks_mm": _cfg_stitch_marks_mm(),
            "creep_ladder_mm": _normalize_creep_ladder(raw if raw is not None else _cfg_creep_ladder(n), n),
            "paper_mm": float(getattr(opts, "paper_mm", None) or _cfg_paper_mm()) if opts is not None else _cfg_paper_mm()}


def _cfg_stitch_marks_mm() -> list:
    """config.json "layout": {"stitch_marks_mm": [20, 30, 30]} - шаги меток прокола от края страницы (накопительно)."""
    try:
        import json as _j
        v = (_j.loads((Path(__file__).parent / "config.json").read_text(encoding="utf-8-sig")).get("layout") or {}).get("stitch_marks_mm")
        v = [float(x) for x in v if float(x) > 0] if isinstance(v, list) else None
        return v or [20.0, 30.0, 30.0]
    except Exception:
        return [20.0, 30.0, 30.0]


def _cfg_stitch_holes_back() -> bool:
    """config.json layout.stitch_holes_back: ставить метки прокола и на обороте. По умолчанию true (t450)."""
    try:
        v = _cfg_layout().get("stitch_holes_back")
        return True if v is None else bool(v)
    except Exception:
        return True


def stitch_holes_back_enabled(opts=None) -> bool:
    """Включаемая настройка: метки прокола на обороте. По умолчанию включено."""
    if opts is not None:
        v = getattr(opts, "stitch_holes_back", None)
        if v is not None:
            return bool(v)
    return _cfg_stitch_holes_back()


def stitch_mark_ys(top: int, bot: int, steps=None) -> tuple:
    """Y меток прокола: от верхнего и нижнего края СТРАНИЦЫ шагами steps (накопительно: 20, +30, +30 -> 20/50/80 мм).
    Возвращает (ys, overlap): пересекающиеся сверху/снизу (ближе 5 мм или за серединой) отбрасываются."""
    steps = steps or _cfg_stitch_marks_mm()
    offs, acc = [], 0.0
    for s_ in steps:
        acc += s_
        offs.append(acc)
    mid = (top + bot) / 2
    t = [top + mm(o) for o in offs]
    b = [bot - mm(o) for o in offs]
    overlap = any(y >= mid for y in t) or any(y <= mid for y in b) or (t and b and max(t) > min(b) - mm(5))
    ys = sorted(set([y for y in t if y < mid - mm(2.5)] + [y for y in b if y > mid + mm(2.5)]))
    return ys, bool(overlap)


def _stitch_holes(d, cx, rects, opts, elements):
    """saddle: метки прокола на линии сгиба от краёв страницы, шаги config layout.stitch_marks_mm ([20,30,30])."""
    top, bot = min(r[1] for r in rects), max(r[3] for r in rects)
    ys, overlap = stitch_mark_ys(top, bot)
    if overlap:
        print(f"[stitch] метки сверху и снизу пересекаются (страница {round((bot - top) * 25.4 / 300, 1)} мм) - лишние убраны", flush=True)
    r = mm(0.9)
    for y in ys:
        d.ellipse([cx - r, y - r, cx + r, y + r], fill=(60, 60, 60))
        elements.append(("stitch", (cx - r, y - r, cx + r + 1, y + r + 1)))


def _cfg_sheet_number() -> bool:
    try:
        import json as _j
        v = (_j.loads((Path(__file__).parent / "config.json").read_text(encoding="utf-8-sig")).get("layout") or {}).get("sheet_number", True)
        return bool(v)
    except Exception:
        return True


SHEETNUM_INK = (40, 40, 40)
V2_INK = (20, 20, 20)


def _margin_style(opts) -> str:
    v = opts.margin_style if getattr(opts, "margin_style", None) else None
    if not v:
        try:
            import json as _j
            v = (_j.loads((Path(__file__).parent / "config.json").read_text(encoding="utf-8-sig")).get("layout") or {}).get("margin_style")
        except Exception:
            v = None
    return "v2" if v == "v2" else "v1"


def _font_bold(px: int):
    for name in ("arialbd.ttf", "segoeuib.ttf", "DejaVuSans-Bold.ttf"):
        for base in ("C:/Windows/Fonts/", ""):
            try:
                return ImageFont.truetype(base + name, px)
            except OSError:
                pass
    return _font(px)


def _strip_text(sheet, d, text, font, xl, y0, y1, elements, kind, align="left", xr_lim=None):
    """Текст в горизонтальной полосе поля [y0,y1): только если место пустое. Возвращает box или None."""
    tb = d.textbbox((0, 0), text, font=font)
    tw, th = tb[2] - tb[0], tb[3] - tb[1]
    if align == "right":
        xl = xr_lim - tw
    box = (xl, y0, xl + tw + 1, y1)
    if xr_lim is not None and box[2] > xr_lim + 1:
        return None
    if sheet.crop(box).convert("L").getextrema()[0] < 250:
        return None
    d.text((xl - tb[0], y0 + (y1 - y0 - th) // 2 - tb[1]), text, fill=V2_INK, font=font)
    elements.append((kind, box))
    return box


def _draw_margins_v2(sheet, d, rects, idx, total, opts, elements, clip, w, label=None, extra=""):
    """v2: верхнее и нижнее поле над/под ЛЕВОЙ страницей — крупно «ЛИСТ N/M · ЛИЦО|ОБОРОТ» (жирный, во всю
    высоту поля); нижнее поле у правого края — стрелки ▼▼ «низ печати» (низ листа и после переворота)."""
    if not rects:
        return
    leaf, side = side_of(idx)
    face = "ЛИЦО" if side == 1 else "ОБОРОТ"
    text = (label.upper() + f" · {face}") if label else sheet_caption(idx, total, extra).upper()
    left_page = min(rects, key=lambda r: r[0])
    right_page = max(rects, key=lambda r: r[2])
    gap = w + mm(0.6)
    T, B = min(r[1] for r in rects), max(r[3] for r in rects)
    bands = [(max(clip[1], T - gap - TALL_STRIP), T - gap), (B + gap, min(clip[3], B + gap + TALL_STRIP))]
    for y0, y1 in bands:
        h = y1 - y0
        if h < 18:
            continue
        font = _font_bold(min(h, mm(4.2)))
        _strip_text(sheet, d, text, font, max(clip[0], left_page[0] + mm(CAPTION_SHIFT_MM)), y0, y1, elements, "sheet_number",
                    xr_lim=left_page[2] - mm(4))
    y0, y1 = bands[1]
    h = y1 - y0
    if h >= 18:
        px = min(h, mm(3.2))
        font = _font_bold(px)
        txt = "низ печати — и после переворота" if side == 1 else "низ печати"
        xr = right_page[2] - mm(4)
        aw = px                                   # два треугольника остриём вниз у правого края
        box = (xr - 2 * aw - mm(1), y0, xr + 1, y1)
        if sheet.crop(box).convert("L").getextrema()[0] >= 250:
            for k in range(2):
                x = xr - aw - k * (aw + mm(1))
                yt = y0 + (h - aw) // 2
                d.polygon([(x, yt), (x + aw, yt), (x + aw // 2, yt + aw)], fill=V2_INK)
            elements.append(("flip_arrow", box))
            _strip_text(sheet, d, txt, font, 0, y0, y1, elements, "flip_arrow", align="right", xr_lim=box[0] - mm(1.5))


def _draw_sheet_number(sheet, d, rects, idx, total, opts, elements, clip, w, label=None, extra="", force=False):
    """Крупный «лист N из M» (N - бумажный лист, side_of) на верхнем поле над ЛЕВОЙ страницей
    (стрелка подачи - над правой). Не заходит на линии реза / склейку: внутри левой страницы по x с отступом 4 мм,
    по y - между печатаемым краем и горизонтальной линией; если место занято - не рисует."""
    if _margin_style(opts) == "v2":
        return _draw_margins_v2(sheet, d, rects, idx, total, opts, elements, clip, w, label=label, extra=extra)
    sn = opts.sheet_number if opts.sheet_number is not None else _cfg_sheet_number()
    if (not sn and not force) or not rects:
        return
    leaf, side = side_of(idx)
    m_total = (total + 1) // 2
    text = sheet_caption(idx, total, extra)
    if label:
        text = label + " · " + ("лицо" if side == 1 else "оборот") + (f" · {extra}" if extra else "")
    left_page = min(rects, key=lambda r: r[0])
    for top_side in (True, False):
        if top_side:
            y0, y1 = clip[1], left_page[1] - w - mm(EDGE_CLEAR_MM)
        else:
            y0, y1 = left_page[3] + w + mm(EDGE_CLEAR_MM), clip[3]
        h = y1 - y0
        if h < 18:
            continue
        xl = max(clip[0], left_page[0] + mm(CAPTION_SHIFT_MM))
        # t325: кегль по высоте поля (знаки целиком от печатаемого края до линии реза, не выше LABEL_MAX_MM) и по длине
        # подписи (до правого края левой страницы минус 4 мм); не получилось — прежний кегль min(поле, 3,2 мм)
        font, tb = _fit_font(d, text, min(h - 1, mm(LABEL_MAX_MM)), round(mm(LABEL_MAX_MM) * 1.5), min(h, mm(3.2)),
                             w_px=left_page[2] - mm(4) - xl)
        if font is None:
            font = _font(min(h, mm(3.2)))
            tb = d.textbbox((0, 0), text, font=font)
        tw, th = tb[2] - tb[0], tb[3] - tb[1]
        xr = xl + tw
        if xr > left_page[2] - mm(4):
            continue
        box = (xl, y0, xr + 1, y1)
        if sheet.crop(box).convert("L").getextrema()[0] < 250:
            continue
        if h > TALL_STRIP:
            y0, h = (y1 - mm(6), mm(6)) if top_side else (y0, mm(6))
        d.text((xl - tb[0], y0 + (h - th) // 2 - tb[1]), text, fill=SHEETNUM_INK, font=font)
        elements.append(("sheet_number", box))
        return


CORNER_PX_MAX_MM, CORNER_PX_MIN_MM = 3.0, 2.0   # прежний кегль номера в углу, мм (теперь нижняя граница подбора по полю)
LABEL_MAX_MM = 4.0       # t325: метки на полях (номера в углах, «Лист N из M», «стр. …») растут до такой ВЫСОТЫ знаков, мм, если поле позволяет
EDGE_CLEAR_MM = 0.4      # t325: зазор от метки до линии реза (край страницы); раньше 0,6 мм
LABEL_STRIP_PX = 38  # t314: высота полосы под метки между непечатаемым краем и страницей («максимум A4»), px @300 dpi
CORNER_INSET_MM = 1.2                            # отступ цифры от наружного края страницы (одинаков слева и справа)
TALL_STRIP = mm(6)                               # поле выше 6 мм: метки прижимаем к линии реза, а не центрируем
CAPTION_SHIFT_MM = 9.0                           # подпись листа сдвинута вправо от края страницы: угол поля свободен
CORNER_W_MM = CAPTION_SHIFT_MM - CORNER_INSET_MM - 0.8   # t325: ширина номера в углу не больше: до подписи листа минус отступ и зазор


def _fit_font(d, text, h_px, cap_px, min_px, bold=False, w_px=None):
    """t325: самый крупный кегль (px, от cap_px вниз до min_px), при котором ВЫСОТА знаков текста (textbbox) <= h_px
    и ширина <= w_px. Возвращает (font, bbox) или (None, None)."""
    texts = [text] if isinstance(text, str) else list(text)   # несколько текстов: должны влезть все
    for px in range(int(cap_px), int(min_px) - 1, -1):
        f = _font_bold(px) if bold else _font(px)
        bs = [d.textbbox((0, 0), t, font=f) for t in texts]
        if all(b[3] - b[1] <= h_px and (w_px is None or b[2] - b[0] <= w_px) for b in bs):
            return f, bs[0]
    return None, None


def _cfg_corner_numbers() -> bool:
    return bool(_cfg_layout().get("corner_numbers", True))


def corner_seq_map(pages: list[Path]) -> dict:
    """{Path: сквозной номер страницы в сборке с 1} (обложка и пустые добивки номера не получают)."""
    return {p: i + 1 for i, p in enumerate(pages)}


def _draw_corner_numbers(sheet, d, group, rects, seq, pnums, elements, clip, w, sides=None):
    """t311: номер страницы (сквозной в сборке) на СРЕЗАЕМОМ поле над линией реза, у верхнего наружного угла
    страницы: у левой страницы — слева, у правой — справа, отступ от наружного края один и тот же. Внутри печатаемой
    зоны MP220 по высоте (поле от непечатаемого края до линии реза) и по ширине (в пределах страницы), не на рисунке.
    Кегль 2,0–3,0 мм: подбирается по высоте поля, не помещается — не рисуем."""
    gap = w + mm(EDGE_CLEAR_MM)
    items = []
    for k, (p, r) in enumerate(zip(group, rects)):
        if p.name in (COVER_NAME, BLANK_NAME):
            continue
        n = (seq or {}).get(p)
        if n is None:
            n = (pnums or {}).get(p, (None, None))[1]
        if n is None:
            continue
        items.append((k, r, str(n), r[1] - gap - clip[1]))
    if not items:
        return
    # t325: один кегль на все номера листа: самый крупный, при котором самый длинный номер влезает по высоте поля
    # (от непечатаемого края до линии реза) и по ширине (не доходит до подписи листа, сдвинутой на 9 мм), но не выше LABEL_MAX_MM
    wide = sorted({t for _k, _r, t, _h in items}, key=lambda t: -len(t))   # все номера листа (самый длинный первым)
    hmin = min(h for _k, _r, _t, h in items)
    hcap = min(hmin - 1, mm(LABEL_MAX_MM))
    top_px = round(mm(LABEL_MAX_MM) * 1.5)
    font, _b = _fit_font(d, wide, hcap, top_px, mm(CORNER_PX_MIN_MM), bold=True, w_px=mm(CORNER_W_MM))
    if font is None:   # по ширине не получилось — как раньше: только по высоте поля
        font, _b = _fit_font(d, wide, hcap, top_px, mm(CORNER_PX_MIN_MM), bold=True)
    if font is None:
        return
    for k, r, text, h in items:
        y0, y1 = clip[1], r[1] - gap
        tb = d.textbbox((0, 0), text, font=font)
        tw, th = tb[2] - tb[0], tb[3] - tb[1]
        left = (sides[k] == "left") if sides and sides[k] else (r[0] + r[2]) / 2 < SHEET_W / 2
        ins = mm(CORNER_INSET_MM)
        x = r[0] + ins if left else r[2] - ins - tw
        x = max(clip[0], min(x, clip[2] - tw))
        ty = y0 + (h - th) // 2 if h <= TALL_STRIP else y1 - th - mm(1.5)   # высокое поле (книжный): у линии реза
        box = (x, ty, x + tw + 1, ty + th + 1)
        d.text((x - tb[0], ty - tb[1]), text, fill=V2_INK, font=font)
        elements.append(("caption", box))


def _draw_bottom_pages_text(sheet, d, group, rects, idx, total, opts, pnums, elements, clip, w):
    """t314: «стр. a, b» («гл. N · стр. …») на НИЖНЕМ внешнем поле, с того же отступа вправо, что подпись листа сверху;
    раньше это стояло вертикально в зазоре между страницами. Не влезает или место занято — не рисуется."""
    if not rects:
        return
    # t325: номера страниц перечисляются СЛЕВА НАПРАВО, как страницы стоят на листе (и как номера в углах);
    # раньше шли в порядке чтения: при чтении справа налево подпись «стр. 1, 2» стояла под парой «2 | 1»
    ltr = [group[i] for i in sorted(range(len(group)), key=lambda i: rects[i][0])]
    text = _num_text(ltr, idx, total, pnums, with_sheet=False)
    y0, y1 = max(r[3] for r in rects) + w + mm(EDGE_CLEAR_MM), clip[3]
    h = y1 - y0
    if h < 14:
        return
    font = tb = None
    old_px = max(12, round(opts.page_numbers_pt / 72 * DPI))
    for cap_px, hh in ((round(mm(LABEL_MAX_MM) * 1.5), min(h - 1, mm(LABEL_MAX_MM))), (old_px, h - 2)):  # t325: крупно по полю, иначе как раньше
        font, tb = _fit_font(d, text, hh, cap_px, 12)
        if font is not None:
            break
    if font is None:
        return
    tw, th = tb[2] - tb[0], tb[3] - tb[1]
    lp = min(rects, key=lambda r: r[0])
    xl = max(clip[0], lp[0] + mm(CAPTION_SHIFT_MM))
    ty = y0 + (h - th) // 2
    box = (xl, ty, xl + tw + 1, ty + th + 1)
    if box[2] > clip[2] or sheet.crop(box).convert("L").getextrema()[0] < 250:
        return
    d.text((xl - tb[0], ty - tb[1]), text, fill=PN_GRAY, font=font)
    elements.append(("caption", box))


STRETCH_MAX = 1.02  # допустимое искажение пропорций при подгонке страницы под общую ячейку (2%)

ALIGN_CAP_MM = 12.0       # t363: белое поле шире - не рамка, а пустое место страницы: не сдвигаем
ALIGN_INNER_PAD_MM = 0.3  # t363: у корешка белое срезаем не до самого контента
ALIGN_WARN_MM = 0.3       # t363: контент зашёл за линию реза больше чем на столько - предупреждение
CONTENT_DARK = 225        # t363: пиксель темнее - контент
CONTENT_COLS = 0.003      # t363: столбец - контент, если тёмных пикселей в нём не меньше 0,3% высоты


def _cfg_align_outer() -> bool:
    val = _cfg_layout().get("align_outer")
    return True if val is None else bool(val)


def _frame_white_mm(opts) -> float:
    """Белое с обеих сторон шире этого — рамка страницы, содержимое по центру. Ключа нет — 3 мм."""
    v = getattr(opts, "frame_white_mm", None) if opts is not None else None
    if v is None:
        raw = _cfg_layout_safe().get("frame_white_mm", 3.0)
        try:
            v = float(raw)
        except (TypeError, ValueError):
            v = 3.0
    try:
        return max(0.0, min(30.0, float(v)))
    except (TypeError, ValueError):
        return 3.0


def _cfg_outer_pad_mm() -> float:
    try:
        val = _cfg_layout().get("outer_pad_mm")
        return 0.5 if val is None else max(0.0, min(5.0, float(val)))
    except (TypeError, ValueError):
        return 0.5


_DARK_LUT = [255 if _lv < CONTENT_DARK else 0 for _lv in range(256)]


def content_cols(im) -> tuple[int, int]:
    """(левое, правое) белое поле картинки в px по горизонтали: до первого/последнего столбца с контентом
    (тёмных пикселей >= 0,3% высоты). Пустая страница -> (0, 0)."""
    g = im.convert("L").point(_DARK_LUT)
    col = list(g.resize((im.width, 1), Image.BOX).getdata())
    need = max(1, int(CONTENT_COLS * 255 + 0.5))
    idx = [i for i, c_ in enumerate(col) if c_ >= need]
    if not idx:
        return 0, 0
    return idx[0], im.width - 1 - idx[-1]


def align_shift_mm(opts, label: str) -> float:
    """Ручная поправка для страницы (мм, + = наружу): вся сборка + глава (префикс метки до «/») + сама страница."""
    sh = getattr(opts, "align_shift", None) or {}
    if not isinstance(sh, dict):
        return 0.0
    def _f(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return 0.0
    tot = _f(sh.get("all"))
    if "/" in label:
        tot += _f((sh.get("chapters") or {}).get(label.rsplit("/", 1)[0]))
    tot += _f((sh.get("pages") or {}).get(label))
    return max(-30.0, min(30.0, tot))


def std_ratio_of(pages: list[Path]) -> float | None:
    """Типовое отношение ширина/высота книжных страниц (медиана): ширина общей ячейки для выравнивания."""
    import statistics
    rs = []
    for p in pages:
        if p.name in (COVER_NAME, BLANK_NAME):
            continue
        try:
            with Image.open(p) as im:
                w, h = im.size
        except Exception:  # noqa: BLE001
            continue
        if 0 < w <= h:
            rs.append(w / h)
    return round(statistics.median(rs), 5) if rs else None


def _align_page(im, wc: int, hc: int, m_out: int, m_in: int, a_px: int, outer_left: bool):
    """Ячейка wc x hc: картинка (уже масштабирована под высоту/ширину) вплотную к внешнему краю, сдвинута наружу на a_px
    (белое снаружи срезается, при a_px < 0 - добавляется), лишнее белое у корешка срезается, иначе уменьшаем.
    Возвращает (ячейка, масштаб f, зашло_контента_наружу_px, зашло_контента_внутрь_px)."""
    if not outer_left:
        im = im.transpose(Image.FLIP_LEFT_RIGHT)
    wi, hi = im.size
    f, crop_in = 1.0, 0
    if a_px == 0:
        sx, sy = wc / wi, hc / hi
        if max(sx, sy) / min(sx, sy) <= STRETCH_MAX:  # как раньше: небольшая разница пропорций - растягиваем до ячейки
            out = im.resize((wc, hc), Image.LANCZOS) if im.size != (wc, hc) else im
            return (out if outer_left else out.transpose(Image.FLIP_LEFT_RIGHT)), 1.0, 0, 0
    over = (wi - a_px) - wc
    if over > 0:
        crop_in = int(min(over, max(0, m_in - mm(ALIGN_INNER_PAD_MM))))
        if over - crop_in > 1:
            f = wc / (wi - a_px - crop_in)
    if f != 1.0:
        im = im.resize((max(1, round(wi * f)), max(1, round(hi * f))), Image.LANCZOS)
        a_px = round(a_px * f)
        m_out, m_in = round(m_out * f), round(m_in * f)
    cell = Image.new("RGB", (wc, hc), "white")
    cell.paste(im, (-a_px, (hc - im.height) // 2))
    cut_out = max(0, a_px - m_out)
    cut_in = max(0, (im.width - m_in - a_px) - wc)
    return (cell if outer_left else cell.transpose(Image.FLIP_LEFT_RIGHT)), f, cut_out, cut_in



def _common_cell(imgs, slot_w: int | None = None, slot_h: int | None = None):
    """t391: ячейка фиксированного размера на всю раскладку (slot_w x slot_h), иначе — max по переданным imgs.
    Линии реза совпадают на всех листах. Пропорции: <=2% — растянуть; иначе contain по центру."""
    if len(imgs) < 1:
        return imgs
    cw = int(slot_w) if slot_w else max(i.width for i in imgs)
    ch = int(slot_h) if slot_h else max(i.height for i in imgs)
    out = []
    for im in imgs:
        if im.size != (cw, ch):
            sx, sy = cw / im.width, ch / im.height
            if max(sx, sy) / min(sx, sy) <= STRETCH_MAX:
                im = im.resize((cw, ch), Image.LANCZOS)
            else:
                sc = min(sx, sy)
                fit = im.resize((max(1, round(im.width * sc)), max(1, round(im.height * sc))), Image.LANCZOS)
                im = Image.new("RGB", (cw, ch), "white")
                im.paste(fit, ((cw - fit.width) // 2, (ch - fit.height) // 2))
        out.append(im)
    return out


def _printable(opts, sheet=(None, None)):
    u, sf = opts.unprintable_mm, opts.safety_mm
    W, H = sheet[0] or SHEET_W, sheet[1] or SHEET_H
    return mm(u["left"] + sf), mm(u["top"] + sf), W - mm(u["right"] + sf), H - mm(u["bottom"] + sf)


def _dash_line(d, axis, band, lo, hi, w, avoid, elements=None, fill=THROUGH_GRAY, dash_mm=2.0, per_mm=3.0):
    """Штриховая линия 2/1 мм: axis 'v' — x∈[band, band+w), y∈[lo, hi); 'h' — наоборот. Куски над avoid
    (страницы) пропускаются. Возвращает нарисованные отрезки."""
    iv = [(lo, hi)]
    for (x0, y0, x1, y1) in avoid:
        if axis == "v":
            if not (band < x1 and x0 < band + w):
                continue
            a, b = y0, y1
        else:
            if not (band < y1 and y0 < band + w):
                continue
            a, b = x0, x1
        nxt = []
        for (s, e) in iv:
            if b <= s or a >= e:
                nxt.append((s, e)); continue
            if s < a:
                nxt.append((s, a))
            if b < e:
                nxt.append((b, e))
        iv = nxt
    dash, per = mm(dash_mm), mm(per_mm)
    runs = [(s, e) for s, e in iv if e - s >= mm(1.0)]
    for s, e in runs:
        k = s - s % per
        while k < e:
            a, b = max(k, s), min(k + dash, e)
            if b > a:
                box = (band, a, band + w, b) if axis == "v" else (a, band, b, band + w)
                d.rectangle([box[0], box[1], box[2] - 1, box[3] - 1], fill=fill)
            k += per
        if elements is not None:
            elements.append(("line", (band, s, band + w, e) if axis == "v" else (s, band, e, band + w)))
    return runs


def _through_lines(d, rects, clip, elements, w, skip_v=()):
    """Линия реза по каждому краю страницы — вплотную снаружи, по всей длине до края печатаемой зоны.
    Режешь по ней — она уходит; линии остальных сторон остаются целиком."""
    cx0, cy0, cx1, cy1 = clip
    seen = set()
    for (x0, y0, x1, y1) in rects:
        for bx in (x0 - w, x1):
            if bx not in skip_v and ("v", bx) not in seen and cx0 <= bx and bx + w <= cx1:
                seen.add(("v", bx))
                _dash_line(d, "v", bx, cy0, cy1, w, rects, elements)
        for by in (y0 - w, y1):
            if ("h", by) not in seen and cy0 <= by and by + w <= cy1:
                seen.add(("h", by))
                _dash_line(d, "h", by, cx0, cx1, w, rects, elements)


def _paste_rot(img, d, text, font, cx, y_from, y_to, anchor, elements, fill=None):
    """Подпись, повёрнутая на 90° (читается снизу вверх), в узкой колонке (зазор/отступ у сгиба)."""
    tb = d.textbbox((0, 0), text, font=font)
    tw, th = tb[2] - tb[0], tb[3] - tb[1]
    m = Image.new("L", (tw + 2, th + 2), 0)
    ImageDraw.Draw(m).text((1 - tb[0], 1 - tb[1]), text, fill=255, font=font)
    m = m.rotate(90, expand=True)
    if m.height > y_to - y_from:
        return False
    x = cx - m.width // 2
    y = y_from if anchor == "top" else y_to - m.height
    img.paste(Image.new("RGB", m.size, fill or PN_GRAY), (x, y), m)
    elements.append(("caption", (x, y, x + m.width, y + m.height)))
    return True


def _text_w(d, text, font) -> int:
    tb = d.textbbox((0, 0), text, font=font)
    return tb[2] - tb[0]


def chapters_text(group, pnums) -> str:
    """t303: номера глав на листе для подписи («гл. 125, 126»); у одиночной главы (без префикса) - пусто."""
    pres = []
    for p in group or []:
        if p.name in (COVER_NAME, BLANK_NAME):
            continue
        pre = (pnums or {}).get(p, (None, None))[0]
        if pre and pre not in pres:
            pres.append(pre)
    if not pres:
        return ""
    import re as _re
    nums = [_re.fullmatch(r"гл\.\s*(.+)", x) for x in pres]
    if all(nums):
        return "гл. " + ", ".join(m.group(1) for m in nums)
    return ", ".join(pres)


def sheet_caption(idx: int, total: int, chapters: str = "", short: bool = False) -> str:
    """t303: подпись листа словами. Лист = физический двусторонний; M считается в рамках этой сборки (задания печати).
    «Лист 1 из 12 · лицо» / «Лист 1 из 12 · оборот» (+ « · гл. …»). Номеров страниц здесь нет."""
    leaf, side = side_of(idx)
    m = (total + 1) // 2
    face = "лицо" if side == 1 else "оборот"
    if short:
        return f"Л. {leaf}/{m} · {face}"
    return f"Лист {leaf} из {m} · {face}" + (f" · {chapters}" if chapters else "")


def _num_text(group, idx, total, pnums, with_sheet=True):
    seen = {}
    for p in group:
        if p.name in (COVER_NAME, BLANK_NAME):
            continue
        pre, n = pnums.get(p, (None, None))
        seen.setdefault(pre, []).append(p.stem if n is None else n)
    parts = [(f"{pre} · " if pre else "") + f"стр. {', '.join(str(x) for x in ns)}"
             for pre, ns in seen.items()]
    return (" / ".join(parts) if parts else "обложка") + (f" · лист {idx}/{total}" if with_sheet else "")


def _draw_gap_labels(sheet, d, group, rects, idx, total, opts, pnums, elements, clip, w):
    """«максимум A4»: полей почти нет — «л.N · 1/2» и «стр. a-b · лист i/n» вертикально в зазоре между
    страницами (у одиночной страницы — в более широком боковом поле). В страницу не заходят."""
    rs = sorted(rects, key=lambda r: r[0])
    top, bot = min(r[1] for r in rects), max(r[3] for r in rects)
    if len(rs) >= 2:
        a, b = rs[0][2] + w + 2, rs[1][0] - w - 2
    else:
        lw, rw = rs[0][0] - w - 2 - clip[0], clip[2] - (rs[0][2] + w + 2)
        a, b = (clip[0], rs[0][0] - w - 2) if lw >= rw else (rs[0][2] + w + 2, clip[2])
    px = min(round(opts.page_numbers_pt / 72 * DPI), b - a - 4)
    if px < 14:
        return
    font = _font(px)
    cx, pad = (a + b) // 2, mm(5)
    cx1 = cx2 = cx
    if len(rs) >= 2 and (opts.glue_mm or 0) > 0:  # зона склейки: по центру линия реза — подписи по обе стороны
        C = SHEET_W // 2
        cx1, cx2 = (a + C - w) // 2, (C + w + b) // 2
        px = min(px, (C - w - a) - 4)
        if px < 14:
            return
        font = _font(px)
    if _margin_style(opts) == "v2":
        # v2, в зазоре у каждой половинки (после разреза подписи остаются на своей половине):
        #   сверху — крупно «ЛИСТ N/M · ЛИЦО|ОБОРОТ» (жирный), снизу — ▼ (низ печати, и после переворота) и «стр. N/всего»
        leaf, side = side_of(idx)
        lab = sheet_caption(idx, total, chapters_text(group, pnums)).upper()
        nums = [n for (_pre, n) in pnums.values() if isinstance(n, int)]
        tot = max(nums) if nums else None
        order = sorted(range(len(group)), key=lambda i: rects[i][0])
        if len(rs) >= 2 and cx1 != cx2:
            cols = [(cx1, (C - w) - a), (cx2, b - (C + w))]
        else:
            cols = [(cx, b - a)]
        for ci, (col, cw) in enumerate(cols):
            big = min(mm(3.6), cw - 6)
            if big < 14:
                continue
            fb, fn = _font_bold(big), _font_bold(min(mm(3.0), big))
            y_top, y_bot = top + pad, bot - pad
            _paste_rot(sheet, d, lab, fb, col, y_top, y_bot, "top", elements, fill=V2_INK)
            tri = min(big, mm(3.2))                       # ▼ низ печати
            ty = y_bot - tri
            d.polygon([(col - tri // 2, ty), (col + tri // 2, ty), (col, ty + tri)], fill=V2_INK)
            elements.append(("flip_arrow", (col - tri // 2, ty, col + tri // 2 + 1, ty + tri + 1)))
            fs = _font_bold(max(14, round(big * 0.6)))
            _paste_rot(sheet, d, "низ", fs, col, y_top, ty - mm(1), "bottom", elements, fill=V2_INK)
            low = ty - mm(1) - _text_w(d, "низ", fs) - mm(3)
            if not opts.page_numbers:
                continue
            pages_here = [order[ci]] if len(cols) > 1 else order
            for k, i in enumerate(pages_here):
                p = group[i]
                if p.name == BLANK_NAME:
                    continue
                if p.name == COVER_NAME:
                    t = "обложка"
                else:
                    pre, n = pnums.get(p, (None, None))
                    t = (f"{pre} · " if pre else "") + f"стр. {p.stem if n is None else n}" + (f"/{tot}" if tot and n is not None else "")
                _paste_rot(sheet, d, t, fn, col, y_top, low, "bottom", elements, fill=V2_INK)
                low -= _text_w(d, t, fn) + mm(4)
        return
    if opts.side_marks:
        # t303: «Лист 1 из 12 · лицо» жирно и тёмно (читается и в ч/б), + номера глав; не влезает - короче
        colw = ((C - w) - a) if (len(rs) >= 2 and cx1 != cx2) else (b - a)
        fpx = max(14, min(mm(3.4), colw - 6))
        fb = _font_bold(fpx)
        ch = chapters_text(group, pnums)
        for cap in (sheet_caption(idx, total, ch), sheet_caption(idx, total), sheet_caption(idx, total, short=True)):
            if _paste_rot(sheet, d, cap, fb, cx1, top + pad, bot - pad, "top", elements, fill=V2_INK):
                break
    if opts.page_numbers:
        _paste_rot(sheet, d, _num_text(group, idx, total, pnums, with_sheet=not opts.side_marks), font, cx2, top + pad, bot - pad, "bottom", elements)


def book_rect(opts):
    """Обрезной формат книги на A4 книжном, по центру (чётные размеры -> оборот совпадает с лицом до пикселя)."""
    fw, fh = BOOK_FORMATS.get(opts.book_format) or BOOK_FORMATS["145x205"]
    pw, ph = 2 * round(fw * DPI / 25.4 / 2), 2 * round(fh * DPI / 25.4 / 2)
    x0, y0 = (BOOK_W - pw) // 2, (BOOK_H - ph) // 2
    return (x0, y0, x0 + pw, y0 + ph)


def book_mirror_check(opts) -> dict:
    """Оборот при перевороте листа: прямоугольник формата зеркально по ширине и (поворот 180°) по высоте."""
    x0, y0, x1, y1 = book_rect(opts)
    mir = (BOOK_W - x1, y0, BOOK_W - x0, y1)
    rot = (BOOK_W - x1, BOOK_H - y1, BOOK_W - x0, BOOK_H - y0)
    return {"front": [x0, y0, x1, y1], "back_mirrored": list(mir), "back_rot180": list(rot),
            "ok": mir == (x0, y0, x1, y1) and rot == (x0, y0, x1, y1)}


def render_book_sheet(chapter, group, idx, total, opts, labels=None, pnums=None, seq=None):
    """Книжный формат: одна страница на сторону A4 книжного, по центру обрезного формата (145×205 / A5)."""
    p = group[0]
    nm = (labels or {}).get(p) or p.name
    sheet = Image.new("RGB", (BOOK_W, BOOK_H), "white")
    d = ImageDraw.Draw(sheet)
    F = book_rect(opts)
    fw, fh = F[2] - F[0], F[3] - F[1]
    im = Image.open(p)
    im.load()
    im = im.convert("RGB")
    im = _maybe_descreen(im, opts)  # t384
    src = im.size
    s = min(fw / im.width, fh / im.height)
    im = im.resize((max(1, int(im.width * s)), max(1, int(im.height * s))), Image.LANCZOS)
    x, y = F[0] + (fw - im.width) // 2, F[1] + (fh - im.height) // 2
    sheet.paste(im, (x, y))
    img_rect = (x, y, x + im.width, y + im.height)
    u, sf = opts.unprintable_mm, opts.safety_mm
    e = mm(max(u.values()) + sf)  # лист поворачивается при печати — берём худшую сторону
    clip = (e, e, BOOK_W - e, BOOK_H - e)
    elements, w = [], opts.mark_px
    if opts.marks in ("through", "corners", "both"):
        off, ln = mm(opts.mark_offset_mm), mm(opts.mark_len_mm)
        L, T, R, Bm = F[0], F[1], F[2] - 1, F[3] - 1

        def stub(a, b, c, dd):
            box = (min(a, c), min(b, dd), max(a, c) + 1, max(b, dd) + 1)
            d.rectangle([box[0], box[1], box[2] - 1, box[3] - 1], fill=(0, 0, 0))
            elements.append(("mark", box))
        for vx in (L, R - w + 1):
            stub(vx, T - off - ln, vx + w - 1, T - off - 1)
            stub(vx, Bm + off + 1, vx + w - 1, Bm + off + ln)
        for hy in (T, Bm - w + 1):
            stub(L - off - ln, hy, L - off - 1, hy + w - 1)
            stub(R + off + 1, hy, R + off + ln, hy + w - 1)
    if opts.marks in ("lines", "both"):
        for box in ((F[0] - 1, F[1] - 1, F[2] + 1, F[1]), (F[0] - 1, F[3], F[2] + 1, F[3] + 1),
                    (F[0] - 1, F[1] - 1, F[0], F[3] + 1), (F[2], F[1] - 1, F[2] + 1, F[3] + 1)):
            d.rectangle([box[0], box[1], box[2] - 1, box[3] - 1], fill=(90, 90, 90))
            elements.append(("line", box))
    if opts.marks == "through":
        _through_lines(d, [F], clip, elements, w)
    font = _font(max(12, round(opts.page_numbers_pt / 72 * DPI)))
    gapm = mm(opts.mark_offset_mm + opts.mark_len_mm + 1.5)
    # t325: кегль подписи под страницей — по высоте нижнего поля, не выше LABEL_MAX_MM и не мельче прежнего
    _f, _b = _fit_font(d, "стр. 000-000 · лист 00/00", min(clip[3] - (F[3] + gapm) - 1, mm(LABEL_MAX_MM)),
                       round(mm(LABEL_MAX_MM) * 1.5), max(12, round(opts.page_numbers_pt / 72 * DPI)))
    if _f is not None:
        font = _f

    def put(text, ty=None, below=None):
        tb = d.textbbox((0, 0), text, font=font)
        tw, th = tb[2] - tb[0], tb[3] - tb[1]
        tx = (F[0] + F[2]) // 2 - tw // 2
        ty = ty if ty is not None else below - th
        d.text((tx - tb[0], ty - tb[1]), text, fill=PN_GRAY, font=font)
        elements.append(("caption", (tx, ty, tx + tw, ty + th)))
    if opts.page_numbers:
        put(_num_text(group, idx, total, pnums or {}), ty=F[3] + gapm)
    # t313: те же метки, что в остальных раскладках: сквозной номер у верхнего НАРУЖНОГО угла (лицо = нечётная
    # страница: снаружи справа, при чтении справа налево слева; оборот — наоборот), подпись листа сдвинута вправо
    leaf, side = side_of(idx)
    if opts.corner_numbers if opts.corner_numbers is not None else _cfg_corner_numbers():
        outer = "right" if (side == 1) != bool(opts.rtl) else "left"
        _draw_corner_numbers(sheet, d, group, [F], seq, pnums or {}, elements, clip, w, sides=[outer])
    n0 = len(elements)
    _draw_sheet_number(sheet, d, [F], idx, total, opts, elements, clip, w, extra=chapters_text(group, pnums))
    if opts.side_marks and len(elements) == n0:
        put(f"л.{leaf} · {side}", below=F[1] - gapm)
    dpi = round(src[0] / ((img_rect[2] - img_rect[0]) / DPI))
    info = {"index": idx, "pages": [nm], "src_sizes": [src], "page_dpi": [dpi],
            "spreads": [nm] if src[0] > src[1] else [], "order_left_to_right": [nm],
            "page_rects_px": [F], "image_rect_px": img_rect, "elements": elements,
            "printable_px": clip, "sheet_px": (BOOK_W, BOOK_H)}
    return sheet, info


def size_info(opts, sheets_meta) -> dict:
    """Для отчёта сборки: режим, поля, фактический размер типичной страницы на бумаге, мм."""
    px = lambda v: round(v * 25.4 / DPI, 1)
    info = {"mode": opts.size, "margins_mm": None, "gap_mm": opts.gap_mm}
    if opts.size == "max_a4" and (opts.glue_mm or 0) > 0:
        info["glue_mm"] = opts.glue_mm
    for s in sheets_meta:  # фактические внешние поля по листу с 2 страницами (с зоной склейки они симметричны)
        rr = s.get("page_rects_px") or []
        if len(rr) == 2:
            xs = sorted(rr)
            info["outer_mm"] = {"left": px(xs[0][0]), "right": px(SHEET_W - xs[1][2]),
                                "top": px(min(r[1] for r in rr)), "bottom": px(SHEET_H - max(r[3] for r in rr))}
            info["center_gap_mm"] = [px(xs[0][2]), px(xs[1][0])]
            break
    if opts.size == "book":
        r = book_rect(opts)
        info.update(book_format=opts.book_format, format_mm=[px(r[2] - r[0]), px(r[3] - r[1])],
                    duplex=book_mirror_check(opts))
    else:
        info["margins_mm"] = [px(v) for v in _margins(opts)]
    for s in sheets_meta:
        rr = s.get("image_rects_px") or s["page_rects_px"]
        for nm, r in zip(s["pages"], rr):
            if nm != COVER_NAME and (r[2] - r[0]) < (r[3] - r[1]):
                info["page_mm"] = [px(r[2] - r[0]), px(r[3] - r[1])]
                return info
    return info


def _draw_cut_preview(pv, info: dict, full_w: int) -> None:
    """t363: на превью листа - линия реза по внешнему краю (стандартная позиция) и красная рамка у страниц с предупреждением."""
    d = ImageDraw.Draw(pv)
    k = pv.width / full_w
    rects = info["page_rects_px"]
    y0 = min(r[1] for r in rects) * k - 6
    y1 = max(r[3] for r in rects) * k + 6
    for x in info["std_cut_x_px"]:
        xx = round(x * k)
        d.line([(xx, y0), (xx, y1)], fill=(230, 20, 20), width=1)
    bad = {n for n, _ in info.get("align_warn") or []}
    for nm, r in zip(info["pages"], rects):
        if nm in bad:
            d.rectangle([r[0] * k, r[1] * k, r[2] * k - 1, r[3] * k - 1], outline=(230, 20, 20), width=2)


def _draw_layout_debug(pv, info: dict, full_w: int) -> None:
    """t404: на превью — центр листа, сгиб, поля слева/справа (мм) и лесенка сдвига. В печатный PNG не попадает."""
    if len(info.get("page_rects_px") or []) < 2:
        return
    d = ImageDraw.Draw(pv)
    k = pv.width / full_w
    rs = sorted(info["page_rects_px"], key=lambda r: r[0])
    y0 = min(r[1] for r in rs) * k
    y1 = max(r[3] for r in rs) * k
    cx = (SHEET_W / 2) * k
    fold = float(info.get("fold_x_px") or (rs[0][2] + rs[1][0]) / 2) * k
    d.line([(cx, max(0, y0 - 8)), (cx, min(pv.height - 1, y1 + 8))], fill=(30, 90, 220), width=1)
    if abs(fold - cx) > 0.6:
        d.line([(fold, y0), (fold, y1)], fill=(200, 40, 40), width=1)
    om = info.get("outer_mm") or {}
    font = _font(max(11, int(13 * k * 2)))  # preview is ~800px wide; keep labels readable
    # smaller
    font = _font(14)
    L = om.get("left"); R = om.get("right")
    creep = info.get("creep_mm") or 0
    pos = info.get("sig_pos") or {}
    bits = []
    if L is not None and R is not None:
        bits.append(f"поля {L} | {R} мм")
    off = info.get("fold_off_mm")
    if off is not None:
        bits.append("сгиб=центр" if abs(float(off)) < 0.05 else f"сгиб {float(off):+.2f} мм")
    if pos.get("sheet"):
        bits.append(f"лист {pos['sheet']}/{pos['of']}")
    if creep:
        bits.append(f"лесенка {creep} мм → сгиб")
    text = " · ".join(bits)
    if text:
        tb = d.textbbox((0, 0), text, font=font)
        tw, th = tb[2] - tb[0], tb[3] - tb[1]
        tx, ty = 6, max(2, int(y0) - th - 2)
        d.rectangle([tx - 2, ty - 1, tx + tw + 3, ty + th + 1], fill=(255, 255, 255))
        d.text((tx - tb[0], ty - tb[1]), text, fill=(20, 20, 80), font=font)


def side_of(idx: int) -> tuple[int, int]:
    """Лист PDF idx (1-based) -> (бумажный лист, сторона). Печать идёт листами PDF по порядку (printing.py,
    без автодуплекса): при ручной двусторонней печати нечётные листы — лицевая сторона (1), чётные — оборот (2)."""
    return (idx + 1) // 2, 1 if idx % 2 else 2


def _draw_side_mark(d, rects, idx, opts, elements):
    """«л.3 · 1» в верхнем поле у левого края блока страниц (номера страниц — внизу справа, не пересекаются)."""
    leaf, side = side_of(idx)
    text = f"л.{leaf} · {side}"
    font = _font(max(12, round(opts.page_numbers_pt / 72 * DPI)))
    u, sf = opts.unprintable_mm, opts.safety_mm
    gap_mark = mm(opts.mark_offset_mm + opts.mark_len_mm + 0.6) if opts.marks in ("corners", "both", "through") else mm(1.0)
    tb = d.textbbox((0, 0), text, font=font)
    tw, th = tb[2] - tb[0], tb[3] - tb[1]
    left, top, bot = min(r[0] for r in rects), min(r[1] for r in rects), max(r[3] for r in rects)
    tx = max(mm(u["left"] + sf), left + gap_mark)
    ty = top - mm(1.0) - th
    if ty < mm(u["top"] + sf):  # сверху места нет — внизу слева
        ty = bot + mm(1.0)
    if ty + th > SHEET_H - mm(u["bottom"] + sf):
        return
    d.text((tx - tb[0], ty - tb[1]), text, fill=PN_GRAY, font=font)
    elements.append(("caption", (tx, ty, tx + tw, ty + th)))


def _overlap(a, b) -> bool:
    return a[0] < b[2] + 8 and b[0] < a[2] + 8 and a[1] < b[3] and b[1] < a[3]


COVER_NAME = "cover.png"
BLANK_NAME = "_blank.png"  # пустая страница-добивка до кратности 4 (imposition=cut); у Фудживания ещё по одной перед первой и после последней


def check_sheet(info: dict, opts: Options) -> list[str]:
    """Проверки: элементы не заходят на страницы и не уходят в непечатаемую зону MP220."""
    errs = []
    u = opts.unprintable_mm
    sx0, sy0, sx1, sy1 = info.get("printable_px") or _printable(opts)
    SW, SH = info.get("sheet_px") or (SHEET_W, SHEET_H)
    rects = info["page_rects_px"]
    for a in range(len(rects)):
        for b in range(a + 1, len(rects)):
            ra, rb = rects[a], rects[b]
            if ra[0] < rb[2] and rb[0] < ra[2] and ra[1] < rb[3] and rb[1] < ra[3]:
                errs.append("страницы перекрываются")
    for kind, (x0, y0, x1, y1) in info["elements"]:
        for r in rects:
            if x0 < r[2] and r[0] < x1 and y0 < r[3] and r[1] < y1:
                errs.append(f"{kind} {x0},{y0},{x1},{y1} заходит на страницу {r}")
        if x0 < sx0 or y0 < sy0 or x1 > sx1 or y1 > sy1:
            errs.append(f"{kind} {x0},{y0},{x1},{y1} в непечатаемой зоне")
    for r in rects:
        if r[0] < 0 or r[1] < 0 or r[2] > SW or r[3] > SH:
            errs.append(f"страница {r} за листом")
    return errs


LOW_DPI = 150
_NORM_GEOM = ("dpi", "page_px", "page_mm", "margins_mm", "center_gap_mm", "equal_margins")


def _canon_json(obj) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str)


def _norm_geom(man: dict | None) -> dict | None:
    n = (man or {}).get("normalize") or {}
    if "page_mm" not in n:
        return None
    return {k: n[k] for k in _NORM_GEOM if k in n}


def _load_layout_manifest(reuse_from) -> tuple[dict | None, Path | None]:
    if not reuse_from:
        return None, None
    folder = Path(reuse_from)
    mf = folder / "manifest.json"
    if not mf.is_file():
        return None, None
    try:
        return json.loads(mf.read_text(encoding="utf-8")), folder
    except (OSError, json.JSONDecodeError):
        return None, None


def _sheet_warnings(prev: dict | None) -> dict[int, list[str]]:
    out: dict[int, list[str]] = {}
    for w in (prev or {}).get("warnings") or []:
        if not isinstance(w, str) or not w.startswith("лист "):
            continue
        num = w.split(":", 1)[0].rsplit(" ", 1)[-1]
        if num.isdigit():
            out.setdefault(int(num), []).append(w)
    return out


def sheet_src_fp(group: list[Path], seq: dict | None, labels: dict | None, sheet_label: str | None) -> dict:
    """Отпечаток листа: те же файлы, тот же порядок, те же номера и подпись — картинку можно не рисовать заново.

    Пустая добивка сравнивается по размеру (файл каждый раз новый). Обложка — по содержимому файла.
    """
    import hashlib
    labels = labels or {}
    seq = seq or {}
    pages = []
    for p in group:
        p = Path(p)
        shown = labels.get(p) or p.name
        if p.name == BLANK_NAME:
            with Image.open(p) as im:
                pages.append(["blank", int(im.size[0]), int(im.size[1]), shown])
            continue
        if p.name == COVER_NAME:
            pages.append(["cover", hashlib.sha1(p.read_bytes()).hexdigest()[:16], shown])
            continue
        st = p.stat()
        pages.append([str(p.resolve()), int(st.st_size), int(st.st_mtime_ns), seq.get(p), shown])
    return {"label": sheet_label, "pages": pages}


def layout_reuse_plan(prev: dict | None, prev_dir: Path | None, src_fps: list, opts, *,
                      kind: str, pipeline_fp: dict | None = None) -> list:
    """Прежний лист на ту же позицию, если число листов и параметры те же, а страницы листа не менялись.

    Число листов другое, другой код или другие настройки — пустой план: сборка с нуля.
    Старый manifest без src_fp тоже не переиспользуется.
    """
    n = len(src_fps)
    blank = [None] * n
    if not prev or prev_dir is None or len(prev.get("sheet_list") or []) != n:
        return blank
    if prev.get("code_ver") != CODE_VER or prev.get("cfg_fp") != cfg_fp():
        return blank
    if ("pipeline" if prev.get("pipeline") else "classic") != kind:
        return blank
    old_opts = dict(prev.get("options") or {})
    old_opts.pop("reading_info", None)
    cur_opts = asdict(opts)
    cur_opts.pop("reading_info", None)
    if _canon_json(old_opts) != _canon_json(cur_opts):
        return blank
    if _sewn(opts) and _canon_json(prev.get("saddle_fp")) != _canon_json(saddle_fp(opts)):
        return blank
    if kind == "pipeline" and _canon_json(prev.get("pipeline") or {}) != _canon_json(pipeline_fp or {}):
        return blank
    prev_dir = Path(prev_dir)
    out = []
    for fp, meta in zip(src_fps, prev["sheet_list"]):
        if not isinstance(meta, dict) or meta.get("src_fp") != fp:
            out.append(None)
            continue
        png, preview = meta.get("png"), meta.get("preview")
        if not png or not preview or not (prev_dir / png).is_file() or not (prev_dir / preview).is_file():
            out.append(None)
            continue
        out.append(meta)
    return out


def copy_reused_sheet(prev_dir: Path, out: Path, meta: dict) -> Image.Image:
    """Скопировать готовый лист и его превью. Картинка нужна, чтобы заново собрать PDF."""
    import shutil
    prev_dir, out = Path(prev_dir), Path(out)
    for key in ("png", "preview"):
        src = prev_dir / meta[key]
        dst = out / meta[key]
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.resolve() != dst.resolve():
            shutil.copy2(src, dst)
    im = Image.open(out / meta["png"])
    im.load()
    return im


def _norm_raw(reports: list[dict]) -> list[dict]:
    keys = ("page", "mode", "scale", "squeeze", "crop_in_px", "spine_white_px")
    return [{k: r[k] for k in keys if k in r} for r in reports]


def build_chapter(chapter_dir: Path, out_root: Path, opts: Options | None = None, log=print,
                  progress=None, *, pages: list[Path] | None = None, name: str | None = None,
                  labels: dict | None = None, cover_meta: dict | None = None,
                  extra_manifest: dict | None = None, threads: int | None = None,
                  reuse_from: Path | None = None, replace_dir: Path | None = None) -> dict:
    """Собрать главу. Для склейки (build_bundle) передаются свои pages/name/labels/cover_meta: исходники
    берутся прямо из downloads/<глава>, ничего не копируется."""
    opts = opts or Options()
    chapter_dir, out_root = Path(chapter_dir), Path(out_root)
    name = name or chapter_dir.name
    extra_manifest = dict(extra_manifest or {})
    pre_warnings = list(extra_manifest.pop("pre_warnings", None) or [])  # t348: предупреждения склейки (пропущенные главы)
    pages = list(pages) if pages is not None else list_pages(chapter_dir)
    if not pages:
        raise ValueError(f"В {chapter_dir} нет картинок ({', '.join(sorted(IMAGE_EXT))})")
    out = out_root / name
    # Направление чтения определяется по папкам ИСХОДНЫХ страниц (там лежит .source.json) и до конвейера:
    # конвейер подменяет pages файлами из своего кеша, по ним сайт уже не узнать (выходило «не указано» -> LTR).
    from .reading import apply as _apply_reading
    opts = _apply_reading(replace(opts), [d for d in dict.fromkeys(upscale.orig_dir(p.parent) for p in pages) if d != out], log)
    try:
        from .pipeline import is_active, try_build_chapter
        if is_active():
            built = try_build_chapter(chapter_dir, out_root, pages, opts, log=log, progress=progress,
                                      name=name, labels=labels, extra_manifest=extra_manifest,
                                      reuse_from=reuse_from, cover_meta=cover_meta, replace_dir=replace_dir)
            if isinstance(built, dict) and built.get("delegate"):
                pages = built.get("pages") or pages
                labels = built.get("labels") or labels
            elif built is not None:
                return built
    except Exception as e:
        log(f"  pipeline: не удалось собрать новым путём ({e}). Сборка остановлена, старый путь не подмешиваю.")
        raise
    opts = apply_size(opts, log)
    if opts.imposition == "draft-saddle":  # черновик — отдельной сборкой рядом, обычная не трогается
        from .draft import build_draft
        return build_draft(name, chapter_dir, pages, out / "draft", opts, labels=labels, log=log, progress=progress,
                           extra_manifest=extra_manifest, replace_dir=replace_dir)
    (out / "sheets").mkdir(parents=True, exist_ok=True)
    (out / "previews").mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    sheets_meta, pdf_imgs, problems = [], [], []
    warnings = list(pre_warnings)
    cover_info = None
    if opts.cover not in COVER_MODES:
        raise ValueError(f"--cover: {' | '.join(COVER_MODES)}")
    if opts.cover != "none":
        from .cover import make_cover
        if progress:
            progress("cover", 0, 1)
        cover_info = make_cover(chapter_dir, pages, out, cover_size(pages, opts), opts.cover_style,
                                opts.cover_page, opts.cover_art, online=opts.cover_online, log=log,
                                art_region=opts.cover_crop, meta_extra=cover_meta)
        cover_info["path"] = COVER_NAME
        if cover_info["unsafe_text"]:
            problems.append(f"обложка: текст ближе {cover_info['text_safe_mm']} мм к линии реза")
        cpath = out / COVER_NAME
        with Image.open(cpath) as im:
            im.resize((600, round(600 * im.height / im.width)), Image.LANCZOS).save(out / "previews" / "cover.jpg", quality=88)
        log(f"  обложка: {cpath} ({opts.cover_style}, {'первая страница' if opts.cover == 'first' else 'отдельный лист'})")
    book = opts.size == "book"
    keep_pairs = _keep_spread_pairs(opts)
    spread_stats = {"pairs": 0, "aligned": 0, "blanks": 0, "failed": 0}
    flow = [out / COVER_NAME] + list(pages) if cover_info and opts.cover == "first" else list(pages)
    # Тетрадь выравнивается ниже, уже после пустой страницы Фудживания: она сдвигает чётность.
    if keep_pairs and not _sewn(opts):
        flow, spread_stats = align_spread_halves(
            flow, labels, mode="none" if book else "sheet", signature_sheets=1, blank_dir=out,
            reset_wide=bool(opts.spreads_alone) and not book and opts.imposition != "cut",
            per_sheet=4, frozen_head=_structural_head(flow), replace_dir=replace_dir)
    if cover_info and opts.cover == "first":
        groups = _group(flow, opts)
        expected = math.ceil(len(flow) / 2)
    elif cover_info:
        groups = [[out / COVER_NAME]] + _group(flow, opts)
        expected = 1 + math.ceil(len(flow) / 2)
    else:
        groups = _group(flow, opts)
        expected = math.ceil(len(flow) / 2)
    if book:  # одна страница на сторону листа
        groups = [[p] for grp in groups for p in grp]
        expected = len(groups)
    cut = opts.imposition == "cut" and not book
    if cut:  # под разрез: бумажный лист k = лицо [4k-3 | 4k-1] + оборот [4k-2 | 4k] (повёрнут на 180)
        flat = [p for grp in groups for p in grp]
        if len(flat) % 4:
            with Image.open(flat[-1]) as _im:
                Image.new("RGB", _im.size, "white").save(out / BLANK_NAME)
            flat += [out / BLANK_NAME] * (4 - len(flat) % 4)
        groups = _groups_cut(flat, labels, keep_pairs)
        expected = len(groups)
    saddle = _sewn(opts) and not book
    slabels = {}
    if saddle:  # тетрадки по S листов (4S стр.), последняя - уменьшена до нужного числа листов
        S = opts.signature_sheets or _cfg_signature_sheets()
        flat = [p for grp in groups for p in grp]
        if opts.imposition == "fuji":  # одна пустая страница перед первой и одна после последней, того же формата
            blank = out / BLANK_NAME
            if not blank.is_file():
                with Image.open(flat[-1]) as _im:
                    Image.new("RGB", _im.size, "white").save(blank)
            flat = [blank, *flat, blank]
        if keep_pairs:
            flat, spread_stats = align_spread_halves(
                flat, labels, mode="facing", signature_sheets=S, blank_dir=out, per_sheet=4,
                frozen_head=_structural_head(flat),
                frozen_tail=1 if opts.imposition == "fuji" and _structural_head(flat) < len(flat) else 0,
                replace_dir=replace_dir)
        if len(flat) % 4:
            if not (out / BLANK_NAME).is_file():
                with Image.open(flat[-1]) as _im:
                    Image.new("RGB", _im.size, "white").save(out / BLANK_NAME)
            flat += [out / BLANK_NAME] * (4 - len(flat) % 4)
        groups, base, t = [], 0, 0
        while base < len(flat):
            sn = min(S, (len(flat) - base) // 4); P = 4 * sn; t += 1
            for j in range(1, sn + 1):
                f = lambda n: flat[base + n - 1]
                groups += [[f(P - 2 * j + 2), f(2 * j - 1)], [f(P - 2 * j + 1), f(2 * j)]]
                slabels[len(groups) - 1] = slabels[len(groups)] = f"тетр. {t} · лист {j} из {sn}"
            base += P
        expected = len(groups)
    for msg in spread_pair_warnings(spread_stats):
        warnings.append(msg)
        log(f"  {msg}")
    if saddle:  # t363: типовая ширина страницы сборки - основа общей ячейки и стандартной линии реза
        opts = replace(opts, std_ratio=std_ratio_of(pages),
                       align_outer=opts.align_outer if opts.align_outer is not None else _cfg_align_outer(),
                       outer_pad_mm=opts.outer_pad_mm if opts.outer_pad_mm is not None else _cfg_outer_pad_mm())
    # Нормализация страниц: типовая пропорция считается один раз на сборку - формат одинаков на всех листах.
    nset = normalize.config_settings()
    nratio = (opts.std_ratio or std_ratio_of(pages)) if nset["on"] and not book else None
    pnums = page_number_map(pages, labels)
    seq = corner_seq_map(pages)
    back_rot = _cfg_back_rotate_180()
    src_fps = [sheet_src_fp(grp, seq, labels, slabels.get(i)) for i, grp in enumerate(groups, 1)]
    prev_man, prev_dir = _load_layout_manifest(reuse_from)
    plan = layout_reuse_plan(prev_man, prev_dir, src_fps, opts, kind="classic")
    # Общий формат страницы зависит от пропорций всех кадров. Сменилась медиана — старые листы уже другого размера.
    old_norm = (prev_man or {}).get("normalize") or {}
    if "ratio" in old_norm and old_norm.get("ratio") != nratio:
        plan = [None] * len(groups)
    prev_warns = _sheet_warnings(prev_man)

    def _one(i, grp):
        sheet, info = (render_book_sheet(name, grp, i, len(groups), opts, labels, pnums, seq) if book else
                       render_sheet(name, grp, i, len(groups), opts, labels, pnums, rot180=(cut or saddle) and i % 2 == 0 and back_rot,
                                    back_mirror=(cut or saddle) and i % 2 == 0 and not back_rot, sheet_label=slabels.get(i), seq=seq,
                                    norm=nset, norm_ratio=nratio))
        png = out / "sheets" / f"{name}_sheet{i:02d}_A4.png"
        sheet.save(png, dpi=(DPI, DPI), optimize=False)
        prev = out / "previews" / f"sheet{i:02d}.jpg"
        pv = sheet.resize((800, round(800 * sheet.height / sheet.width)), Image.LANCZOS)
        if info.get("std_cut_x_px") or info.get("debug_layout"):  # t363 cut + t404 fold/margins/creep — только превью
            if info.get("std_cut_x_px"):
                _draw_cut_preview(pv, info, sheet.width)
            if info.get("debug_layout"):
                _draw_layout_debug(pv, info, sheet.width)
        pv.save(prev, quality=85)
        return sheet, info, png, prev

    def _take_align(rows):
        for a_ in rows or []:
            if a_["shift_mm"] or a_["scale"] != 1.0:
                al_stat["shifted"] += 1 if a_["shift_mm"] else 0
                al_stat["scaled"] += 1 if a_["scale"] < 0.999 else 0
                al_stat["max_shift"] = max(al_stat["max_shift"], abs(a_["shift_mm"]))

    pending = []
    reused_img = {}
    for i, grp in enumerate(groups, 1):
        old = plan[i - 1]
        if old is None:
            pending.append((i, grp))
            continue
        try:
            reused_img[i] = copy_reused_sheet(prev_dir, out, old)
        except OSError as e:
            log(f"  лист {i}: прежний файл не прочитался ({e}), рисую заново")
            pending.append((i, grp))
    nthr = _cfg_threads(threads)
    fresh = {}
    if pending and nthr > 1 and len(pending) > 1:  # параллельно только листы, которые нельзя взять из прежней раскладки
        from concurrent.futures import ThreadPoolExecutor
        import threading as _th
        done = [len(reused_img)]
        tstat, tlock = {}, _th.Lock()
        per = max(1, -(-len(pending) // nthr))
        tcb = getattr(progress, "threads", None)  # прогресс по каждому потоку (панель заданий)
        def _job(a):
            me = _th.current_thread().name
            with tlock:
                st = tstat.setdefault(me, {"name": str(len(tstat) + 1), "done": 0, "total": per, "sheet": None})
                st["sheet"] = a[0]
                if tcb:
                    tcb([dict(v) for v in tstat.values()])
            r = _one(*a)
            with tlock:
                done[0] += 1
                st["done"] += 1
                st["sheet"] = None
                if tcb:
                    tcb([dict(v) for v in tstat.values()])
            if progress:
                progress("layout", done[0], len(groups))
            return a[0], r
        with ThreadPoolExecutor(max_workers=nthr) as ex:
            for i, r in ex.map(_job, pending):
                fresh[i] = r
    else:
        for n, (i, grp) in enumerate(pending, 1):
            if progress:
                progress("layout", len(reused_img) + n - 1, len(groups))
            fresh[i] = _one(i, grp)
    al_stat = {"shifted": 0, "scaled": 0, "max_shift": 0.0}
    norm_reports, norm_box, norm_rects = [], None, []
    reused_n = 0
    for i, grp in enumerate(groups, 1):
        if i in reused_img:
            reused_n += 1
            sheet = reused_img[i]
            meta = dict(plan[i - 1])
            meta["index"] = i
            meta["src_fp"] = src_fps[i - 1]
            errs = list(meta.get("problems") or [])
            problems += [f"лист {i}: {e}" for e in errs]
            warnings.extend(prev_warns.get(i, []))
            _take_align(meta.get("align"))
            pdf_imgs.append(sheet)
            sheets_meta.append(meta)
            if meta.get("norm_raw"):
                norm_box = norm_box or _norm_geom(prev_man)
                norm_reports += meta["norm_raw"]
                norm_rects.append((i, meta.get("page_rects_px") or []))
            log(f"  лист {i}/{len(groups)}: из прежней раскладки")
            continue
        sheet, info, png, prev = fresh[i]
        errs = check_sheet(info, opts)
        problems += [f"лист {i}: {e}" for e in errs]
        for nm, txt in info.get("align_warn") or []:
            warnings.append(f"лист {i}: {nm} — {txt}")
        _take_align(info.get("align"))
        for nm in info["spreads"]:
            warnings.append(f"лист {i}: {nm} — разворот (ширина > высоты)" +
                            ("" if opts.spreads_alone else ", на половине листа будет мелким; см. «развороты отдельно»"))
        for nm, dpi, (w, h) in zip(info["pages"], info["page_dpi"], info["src_sizes"]):
            if dpi < LOW_DPI and nm not in (COVER_NAME, BLANK_NAME):
                warnings.append(f"лист {i}: {nm} — низкое разрешение {w}×{h}, ~{dpi} dpi на листе")
            if h > WEBTOON_RATIO * w:
                warnings.append(f"лист {i}: {nm} — очень длинный кадр {w}×{h} (вебтун)")
        pdf_imgs.append(sheet)
        meta = {"index": i, "pages": info["pages"], "left_to_right": info["order_left_to_right"],
                "png": str(png.relative_to(out)).replace("\\", "/"),
                "preview": str(prev.relative_to(out)).replace("\\", "/"),
                "page_rects_px": info["page_rects_px"], "page_dpi": info["page_dpi"],
                "src_sizes": info["src_sizes"], "spreads": info["spreads"], "problems": errs,
                "src_fp": src_fps[i - 1],
                **({"align": info["align"]} if info.get("align") else {}),
                **({"image_rects_px": [info["image_rect_px"]]} if info.get("image_rect_px") else {}),
                **({"normalize": [{"page": r["page"], **normalize.report_mm(r, DPI)} for r in info["norm_reports"]]}
                   if info.get("norm_box") else {}),
                **({"norm_raw": _norm_raw(info["norm_reports"])} if info.get("norm_box") else {})}
        sheets_meta.append(meta)
        if info.get("norm_box"):
            norm_box = norm_box or info["norm_box"]
            norm_reports += info["norm_reports"]
            norm_rects.append((i, info["page_rects_px"]))
        log(f"  лист {i}/{len(groups)}: {', '.join(info['order_left_to_right'])}" + (f"  !! {errs}" if errs else ""))
    if reused_n:
        log(f"  из прежней раскладки {reused_n} лист., заново {len(groups) - reused_n}")
    if saddle and opts.align_outer:
        thr_mm = _frame_white_mm(opts)
        thr_px = mm(thr_mm)
        centered_n = sum(1 for r in norm_reports if r.get("mode") == "center")
        still_n = sum(1 for r in norm_reports
                      if r.get("mode") != "center" and r.get("spine_white_px", 0) > thr_px)
        if not norm_reports:
            centered_n = sum(1 for row in (s.get("align") or [] for s in sheets_meta) for a_ in row if a_.get("centered"))
        if centered_n or still_n:
            warnings.append(
                f"рамка страницы: по центру {centered_n} стр.; "
                f"пустая полоса у корешка больше {thr_mm:.1f} мм ещё у {still_n} стр.")
    if saddle and opts.align_outer and (al_stat["shifted"] or al_stat["scaled"]):
        warnings.append(f"выравнивание по внешнему краю: сдвинуто страниц {al_stat['shifted']} (до {al_stat['max_shift']:.1f} мм), "
                        f"уменьшено {al_stat['scaled']} (шире типовой страницы)")
    norm_man = None
    if norm_box:  # итог нормализации: формат, что сделано со страницами, и проверка «все листы одинаковы» по готовым прямоугольникам
        summ = normalize.summarize(norm_reports, DPI)
        bad = normalize.check_uniform(norm_rects, SHEET_W, SHEET_H)
        problems += [f"нормализация: {e}" for e in bad]
        txt = normalize.summary_text(summ)
        if txt:
            warnings.append(txt)
        norm_man = {**norm_box, "ratio": nratio, "settings": nset, "sheets": len(norm_rects), "uniform": not bad, **summ}
        log(f"  формат страницы {norm_box['page_mm'][0]}×{norm_box['page_mm'][1]} мм на всех листах, поля "
            f"{norm_box['margins_mm']['left']} / {norm_box['margins_mm']['top']} мм (бок / верх-низ)")
    if opts.imposition == "fuji" and saddle:
        warnings.append("Фудживание: перед первой и после последней страницы стоит пустая страница того же формата. На листе она занимает одну половину, как обычная страница.")
    elif opts.imposition == "fuji" and book:
        warnings.append("Фудживание: в книжном формате пустая страница перед первой и после последней не добавляется.")
    pdf = out / f"{name}_A4.pdf"
    write_pdf(pdf, pdf_imgs, *((210.0, 297.0) if book else (297.0, 210.0)), title=name)
    contact = contact_sheet([out / s["preview"] for s in sheets_meta], out / f"{name}_contact.jpg",
                            f"{name} · {len(pages)} стр. · {len(groups)} лист. A4" + (" · RTL" if opts.rtl else "")
                            + (" · с обложкой" if cover_info else ""))
    manifest = {"chapter": name, "source": str(chapter_dir), **(extra_manifest or {}),
                "pages": len(pages), "sheets": len(groups),
                "expected_sheets": expected, "cover": cover_info, "sheet_px": [BOOK_W, BOOK_H] if book else [SHEET_W, SHEET_H], "dpi": DPI,
                "size": size_info(opts, sheets_meta),
                "pdf": pdf.name, "contact": contact.name, "warnings": warnings, "options": asdict(opts), "reading": opts.reading_info, "problems": problems,
                **({"replace_slots": spread_stats.get("slots") or []} if spread_stats.get("slots") else {}),
                "built_at": time.strftime("%Y-%m-%d %H:%M:%S"), "seconds": round(time.time() - t0, 1),
                "sheet_list": sheets_meta, "reused_sheets": reused_n, "code_ver": CODE_VER, "cfg_fp": cfg_fp(), "upscale": upscale.pages_fp(pages),
                **({"normalize": norm_man} if norm_man else {}),
                **({"saddle_fp": saddle_fp(opts)} if _sewn(opts) else {})}
    from .jsonstore import write_json
    write_json(out / "manifest.json", manifest, backups=False)
    if progress:
        progress("layout", len(groups), len(groups))
    log(f"  PDF: {pdf}  ({len(groups)} листов, проблем: {len(problems)})")
    return manifest


def empty_chapter_reason(d: Path) -> str:
    """Почему в главе нет страниц для сборки (только чтение, ничего не меняет)."""
    d = Path(d)
    if not d.is_dir():
        return "папки главы нет (удалена или перенесена)"
    try:
        allp = [p for p in d.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXT]
    except OSError as e:
        return f"папка недоступна: {e}"
    if allp:
        return f"все {len(allp)} стр. исключены из сборки (верните их кнопкой «Вернуть»)"
    dd = d / "_deleted"
    n = len([p for p in dd.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXT]) if dd.is_dir() else 0
    if n:
        return f"все страницы удалены ({n} шт. лежат в корзине главы _deleted — можно вернуть кнопкой «Удалённые»)"
    return "в папке нет картинок (глава не докачана или пустая)"


def build_bundle(chapter_dirs: list[Path], out_root: Path, name: str, opts: Options | None = None, log=print,
                 progress=None, chapter_labels: list[str] | None = None, cover_meta: dict | None = None,
                 extra_manifest: dict | None = None, extra_pages: list | None = None,
                 chapter_covers: list | None = None, reuse_from: Path | None = None,
                 replace_dir: Path | None = None) -> dict:
    """Склейка: несколько глав подряд -> одна сборка print_out/a4/<name>/ с общей обложкой и сквозной
    нумерацией листов. Исходники читаются из downloads/<глава>/ (без копирования)."""
    dirs = [Path(d) for d in chapter_dirs]
    pages, labels, parts, skipped = [], {}, [], []
    for i, d in enumerate(dirs):
        lab = (chapter_labels[i] if chapter_labels and i < len(chapter_labels) else d.name)
        ps = list_pages(d) if d.is_dir() else []
        if not ps:
            # t348: пустая глава (все страницы удалены/исключены, не докачана, папки нет) не роняет всю склейку -
            # пропускается с понятным предупреждением (какая глава и почему), данные главы не трогаются
            why = empty_chapter_reason(d)
            skipped.append({"chapter": d.name, "label": lab, "reason": why})
            log(f"  ⚠ глава {lab} ({d.name}) пропущена: {why}")
            continue
        start = len(pages) + 1
        cvp = chapter_covers[i] if chapter_covers and i < len(chapter_covers) else None
        if cvp:  # t303 п.9: обложка главы перед главой (по выбору пользователя); принадлежит главе
            labels[Path(cvp)] = f"{lab}/обложка"
            pages.append(Path(cvp))
        for p in ps:
            labels[p] = f"{lab}/{p.name}"
        pages += ps
        parts.append({"chapter": d.name, "label": lab, "pages": len(ps) + (1 if cvp else 0), "first_page": start,
                      "last_page": len(pages), "source": str(d), "chapter_cover": bool(cvp)})
    if not parts:
        raise ValueError("В склейке нет ни одной главы с картинками: " + "; ".join(f"{x['label']} — {x['reason']}" for x in skipped))
    log(f"склейка {name}: " + " + ".join(f"{p['label']} ({p['pages']} стр.)" for p in parts))
    extra = [Path(p) for p in (extra_pages or [])]
    for p in extra:
        labels[p] = f"доп./{p.name}"
    pages += extra
    man_extra = {"bundle": {"chapters": parts, "extra_pages": [p.name for p in extra], "skipped": skipped}, **(extra_manifest or {})}
    if skipped:
        man_extra["pre_warnings"] = [f"глава {x['label']} ({x['chapter']}) пропущена в склейке: {x['reason']}" for x in skipped]
    man = build_chapter(Path(parts[0]["source"]), out_root, opts, log=log, progress=progress, pages=pages, name=name,
                        labels=labels, cover_meta=cover_meta, extra_manifest=man_extra, reuse_from=reuse_from,
                        replace_dir=replace_dir)
    return man
