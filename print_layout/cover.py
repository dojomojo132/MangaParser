"""Обложка главы для печати (вариант 1, без ИИ): арт из самой главы + типографика танкобона.

Размер = размер страницы в ячейке листа (как 001), 300 dpi. Стили: classic | frame | minimal.
Свой арт (задел под ИИ-обложку): cover_art=<путь к картинке> — на него ложатся та же типографика и метки.
Важный текст не ближе SAFE_MM к линии реза. Всё рассчитано и на ч/б печать: текст чисто чёрный/белый.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .cover_art import choose_art

DPI = 300
SAFE_MM = 5.0          # текст не ближе 5 мм к линии реза (требование ≥ ~3 мм)
STYLES = ("classic", "frame", "minimal", "page")
FONT_DIRS = [os.environ.get("PRINT_LAYOUT_FONTS", ""), "C:/Windows/Fonts", str(Path.home() / "AppData/Local/Microsoft/Windows/Fonts"),
             "/usr/share/fonts/truetype/dejavu"]
FONTS = {
    "heavy": ["seguibl.ttf", "ariblk.ttf", "impact.ttf", "segoeuib.ttf", "DejaVuSans-Bold.ttf"],
    "bold": ["segoeuib.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf"],
    "semibold": ["seguisb.ttf", "segoeuib.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf"],
    "regular": ["segoeui.ttf", "arial.ttf", "DejaVuSans.ttf"],
}
SITE_DOMAIN = {"mangabuff": "mangabuff.ru", "honey-manga": "honey-manga.com.ua", "hentaiukr": "hentaiukr.com",
               "hitomi": "hitomi.la"}
L10N = {
    "ru": {"vol": "Том", "ch": "Глава", "pages": "стр.", "tr": "перевод", "auth": "автор", "src": "источник"},
    "uk": {"vol": "Том", "ch": "Розділ", "pages": "стор.", "tr": "переклад", "auth": "автор", "src": "джерело"},
    "en": {"vol": "Vol.", "ch": "Ch.", "pages": "pp.", "tr": "tl", "auth": "art", "src": "source"},
}
# тип галереи (hitomi: type) → плашка для ваншотов без тома/главы
KIND = {
    "doujinshi": {"uk": "Додзінсі", "ru": "Додзинси", "en": "Doujinshi"},
    "manga": {"uk": "Манґа", "ru": "Манга", "en": "Manga"},
    "artistcg": {"uk": "Артбук", "ru": "Артбук", "en": "Artist CG"},
    "gamecg": {"uk": "Game CG", "ru": "Game CG", "en": "Game CG"},
    "imageset": {"uk": "Добірка", "ru": "Подборка", "en": "Image set"},
    "oneshot": {"uk": "Ваншот", "ru": "Ваншот", "en": "One-shot"},
}
CYR = re.compile(r"[А-Яа-яЁёІіЇїЄєҐґ]")


def mm(v: float) -> int:
    return int(round(v * DPI / 25.4))


# ---------------- шрифты ----------------
_font_cache: dict = {}


def _font_file(name: str) -> str | None:
    for d in FONT_DIRS:
        if d and Path(d, name).is_file():
            return str(Path(d, name))
    return None


def covers_text(path: str, text: str) -> bool:
    f = ImageFont.truetype(path, 40)
    miss = bytes(f.getmask("\U000F0000"))
    return all(ch.isspace() or bytes(f.getmask(ch)) != miss for ch in set(text))


def font(role: str, size: int, text: str = "") -> ImageFont.FreeTypeFont:
    """Первый шрифт роли, у которого есть все глифы text (кириллица, іїєґ)."""
    for name in FONTS[role]:
        p = _font_file(name)
        if not p:
            continue
        key = (p, text)
        if key not in _font_cache:
            _font_cache[key] = covers_text(p, text) if text else True
        if _font_cache[key]:
            return ImageFont.truetype(p, size)
    return ImageFont.load_default(size)


def fit_lines(draw, text, role, max_w, max_h, max_lines=2, max_size=400, min_size=40, spacing=0.06):
    """Подбор кегля: текст по словам в ≤ max_lines строк, влезающих в max_w × max_h."""
    words = []
    for wd in text.split():
        # короткие слова (з, в, і, та, не…) не оставлять в конце строки — привязать к следующему
        if words and len(words[-1]) <= 2 and words[-1][-1].isalpha():
            words[-1] += " " + wd
        else:
            words.append(wd)
    for size in range(max_size, min_size - 1, -4):
        f = font(role, size, text)
        lines, cur = [], ""
        for wd in words:
            t = (cur + " " + wd).strip()
            if draw.textlength(t, font=f) <= max_w or not cur:
                cur = t
            else:
                lines.append(cur); cur = wd
        lines.append(cur)
        if len(lines) > max_lines or any(draw.textlength(l, font=f) > max_w for l in lines):
            continue
        asc, desc = f.getmetrics()
        lh = int((asc + desc) * (1 + spacing))
        if lh * len(lines) <= max_h:
            return f, lines, lh
    f = font(role, min_size, text)
    asc, desc = f.getmetrics()
    return f, [text], int((asc + desc) * (1 + spacing))


def text_box(draw, xy, text, f):
    """Реальный bbox надписи (для проверок безопасной зоны)."""
    return draw.textbbox(xy, text, font=f)


# ---------------- метаданные ----------------
def _parse_folder(name: str) -> dict:
    m = re.match(r"^(?P<slug>.+?)-(?P<vol>\d+(?:\.\d+)?)-(?P<ch>\d+(?:\.\d+)?)$", name)
    if m:
        return {"series": m["slug"].replace("-", " ").title(), "volume": m["vol"], "chapter": m["ch"]}
    m = re.match(r"^(?P<slug>.+?)-(?P<ch>\d+)$", name)
    if m:
        return {"series": m["slug"].replace("-", " ").title()}
    return {"series": name.replace("-", " ").title()}


def cover_meta(chapter_dir: Path, out_dir: Path, pages: int, online: bool = True, log=print) -> dict:
    """series/volume/chapter/team/authors/language/source/pages. Кэш: out_dir/cover_meta.json."""
    chapter_dir, out_dir = Path(chapter_dir), Path(out_dir)
    src = {}
    sj = chapter_dir / ".source.json"
    if sj.is_file():
        try:
            src = json.loads(sj.read_text(encoding="utf-8"))
        except ValueError:
            src = {}
    meta = _parse_folder(chapter_dir.name)
    if src.get("title"):
        meta["series"] = re.split(r"\s+[—–-]\s+(?:том|розділ|глава|vol)", src["title"], flags=re.I)[0].strip()
    site = src.get("site") or ("mangabuff" if re.match(r"^vetrolom-\d", chapter_dir.name) else "")
    if site and not src.get("url") and site == "mangabuff":
        m = re.match(r"^(.+)-(\d+)-(\d+)$", chapter_dir.name)
        if m:
            src["url"] = f"https://mangabuff.ru/manga/{m[1]}/{m[2]}/{m[3]}"
    meta.update(site=site, source=SITE_DOMAIN.get(site, ""), language="uk" if site in ("honey-manga", "hentaiukr") else "ru")
    cache = out_dir / "cover_meta.json"
    cached = None
    if cache.is_file():
        try:
            cached = json.loads(cache.read_text(encoding="utf-8"))
        except ValueError:
            cached = None
    if cached and cached.get("_url") == src.get("url"):
        meta.update({k: v for k, v in cached.items() if not k.startswith("_") and v})
    elif online and site and src.get("url"):
        try:
            from .sources import ADAPTERS
            ad = next((a for a in ADAPTERS if a.name == site), None)
            info = ad.cover_info(src) if ad else {}
            meta.update({k: v for k, v in info.items() if v})
            out_dir.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(dict(info, _url=src.get("url"), _at=time.strftime("%Y-%m-%d %H:%M:%S")),
                                        ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception as e:
            log(f"  обложка: метаданные с сайта не получены ({e}); беру из папки")
    meta["pages"] = pages
    meta.update(split_title(meta.get("series", ""), meta.get("language", "ru")))
    for k in ("volume", "chapter"):
        if meta.get(k) is not None:
            meta[k] = str(meta[k])
    return meta


def split_title(title: str, language: str) -> dict:
    """Двуязычное название «Original | Переклад» → крупный заголовок на языке главы + подзаголовок."""
    parts = [p.strip() for p in re.split(r"\s+\|\s+|\s*｜\s*", title or "") if p.strip()]
    if len(parts) < 2:
        return {"series": (title or "").strip()}
    if language in ("uk", "ru"):
        main = next((p for p in parts if CYR.search(p)), parts[0])
    else:
        main = next((p for p in parts if not CYR.search(p)), parts[0])
    return {"series": main, "subtitle": " · ".join(p for p in parts if p != main)}


def _txt(v) -> str:
    return ", ".join(map(str, v)) if isinstance(v, (list, tuple)) else str(v or "")


def _labels(meta: dict):
    L = L10N.get(meta.get("language"), L10N["ru"])
    meta = dict(meta, team=_txt(meta.get("team")), authors=_txt(meta.get("authors")))
    plaque = []
    if meta.get("volume") and meta.get("volume") not in ("0", "None"):
        plaque.append(f"{L['vol']} {meta['volume']}")
    if meta.get("chapter"):
        plaque.append(f"{L['ch']} {meta['chapter']}")
    kind_plaque = False
    if not plaque:
        # ваншот/додзинси: вместо пустых «Том · Глава» — тип издания и объём
        kind = KIND.get(str(meta.get("type") or "").lower().replace(" ", ""), {}).get(meta.get("language") or "ru")
        if kind:
            plaque = [kind, f"{meta.get('pages', 0)} {L['pages']}"]
            kind_plaque = True
    small = []
    if meta.get("source"):
        small.append(meta["source"])
    if meta.get("team"):
        small.append(f"{L['tr']}: {meta['team']}")
    if meta.get("authors"):
        circle = _txt(meta.get("circle"))
        small.append(f"{L['auth']}: {meta['authors']}" + (f" ({circle})" if circle else ""))
    elif meta.get("circle"):
        small.append(_txt(meta["circle"]))
    if not kind_plaque:
        small.append(f"{meta.get('pages', 0)} {L['pages']}")
    return " · ".join(plaque), " · ".join(small)


# ---------------- арт ----------------
def _art(pages, rect_w, rect_h, page_index, art_path, log, region=None):
    aspect = rect_w / rect_h
    if art_path:
        im = Image.open(art_path); im.load()
        im = ImageOps.fit(im.convert("RGB"), (rect_w, rect_h), Image.LANCZOS, centering=(0.5, 0.4))
        return im, {"art": str(art_path), "reason": "свой арт (--cover-art)"}
    ch = choose_art(pages, aspect, page_index=page_index, min_src_w=int(rect_w / 2.2), region=region)
    with Image.open(ch.page) as src:
        crop = src.convert("RGB").crop(ch.box)
    # без растяжения пропорций: окно уже в нужной пропорции, только масштаб
    crop = ImageOps.fit(crop, (rect_w, rect_h), Image.LANCZOS)
    log(f"  обложка: арт {ch.reason}")
    return crop, {"art_page": ch.page.name, "art_box": list(ch.box), "reason": ch.reason}


def _bw_safe(im: Image.Image) -> Image.Image:
    """Чуть поднять контраст, чтобы арт не «серел» на ч/б печати."""
    return ImageOps.autocontrast(im, cutoff=0.6)


# ---------------- стили ----------------
def _style_classic(W, H, pages, meta, page_index, art_path, log):
    S = mm(SAFE_MM)
    title, (plaque, small) = meta["series"].upper(), _labels(meta)
    band_h = int(H * 0.22)
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    art, info = _art(pages, W, H - band_h, page_index, art_path, log, meta.get("_region"))
    img.paste(_bw_safe(art), (0, band_h))
    # белая плашка с названием сверху + толстая чёрная линия
    d.rectangle([0, band_h - mm(1.2), W, band_h], fill="black")
    sub_h = mm(7) if meta.get("subtitle") else 0
    f, lines, lh = fit_lines(d, title, "heavy", W - 2 * S - mm(2), band_h - S - mm(5) - sub_h, max_lines=2, max_size=int(H * 0.085), spacing=-0.1)
    total = lh * len(lines) + sub_h
    y = S + (band_h - mm(1.2) - S - mm(3) - total) // 2 + mm(1)
    boxes = []
    for ln in lines:
        x = (W - d.textlength(ln, font=f)) // 2
        d.text((x, y), ln, font=f, fill="black")
        boxes.append(text_box(d, (x, y), ln, f))
        y += lh
    _subtitle(d, meta, 0, y + mm(0.8), W - 2 * S, (40, 40, 40), boxes, size_mm=4.8, center_w=W)
    # нижняя полоса с мелкой информацией + чёрная плашка «Том · Глава» над ней
    fs = font("semibold", mm(2.4), small)
    strip_h = mm(SAFE_MM + 5.6)
    d.rectangle([0, H - strip_h, W, H], fill="white")
    d.rectangle([0, H - strip_h, W, H - strip_h + mm(0.6)], fill="black")
    sy = H - strip_h + mm(1.9)
    sm = _ellipsize(d, small, fs, W - 2 * S)
    d.text((S, sy), sm, font=fs, fill="black")
    boxes.append(text_box(d, (S, sy), sm, fs))
    if plaque:
        fp = font("bold", mm(4.6), plaque)
        tw = d.textlength(plaque, font=fp)
        ph = mm(8.5)
        px0, py1 = S, H - strip_h - mm(3)
        d.rectangle([px0, py1 - ph, px0 + tw + mm(7), py1], fill="black")
        d.rectangle([px0 + mm(0.8), py1 - ph + mm(0.8), px0 + tw + mm(7) - mm(0.8), py1 - mm(0.8)], outline="white", width=mm(0.35))
        asc, desc = fp.getmetrics()
        ty = py1 - ph + (ph - (asc + desc)) // 2 + mm(0.3)
        d.text((px0 + mm(3.5), ty), plaque, font=fp, fill="white")
        boxes.append(text_box(d, (px0 + mm(3.5), ty), plaque, fp))
    return img, info, boxes


def _style_frame(W, H, pages, meta, page_index, art_path, log):
    S = mm(SAFE_MM)
    title, (plaque, small) = meta["series"].upper(), _labels(meta)
    img = Image.new("RGB", (W, H), "black")
    d = ImageDraw.Draw(img)
    m = S + mm(2)
    art_w, art_h = W - 2 * m, int(H * 0.60)
    art, info = _art(pages, art_w, art_h, page_index, art_path, log, meta.get("_region"))
    d.rectangle([m - mm(1.2), m - mm(1.2), m + art_w + mm(1.2) - 1, m + art_h + mm(1.2) - 1], fill="white")
    img.paste(_bw_safe(art), (m, m))
    boxes = []
    y0 = m + art_h + mm(7)
    # плашка «Том · Глава» — белая, чёрный текст
    if plaque:
        fp = font("bold", mm(4.4), plaque)
        tw = d.textlength(plaque, font=fp)
        ph = mm(8)
        d.rectangle([m, y0, m + tw + mm(6), y0 + ph], fill="white")
        asc, desc = fp.getmetrics()
        ty = y0 + (ph - (asc + desc)) // 2 + mm(0.3)
        d.text((m + mm(3), ty), plaque, font=fp, fill="black")
        boxes.append(text_box(d, (m + mm(3), ty), plaque, fp))
        y0 += ph + mm(4)
    fs = font("semibold", mm(2.4), small)
    small_y = H - S - mm(3.2)
    sub_h = mm(7) if meta.get("subtitle") else 0
    f, lines, lh = fit_lines(d, title, "heavy", art_w, small_y - mm(4) - y0 - sub_h, max_lines=3, max_size=int(H * 0.075), spacing=-0.1)
    y = y0
    for ln in lines:
        d.text((m, y), ln, font=f, fill="white")
        boxes.append(text_box(d, (m, y), ln, f))
        y += lh
    _subtitle(d, meta, m, y + mm(1), art_w, (215, 215, 215), boxes)
    d.rectangle([m, small_y - mm(2.2), m + mm(18), small_y - mm(1.6)], fill="white")
    sm = _ellipsize(d, small, fs, art_w)
    d.text((m, small_y), sm, font=fs, fill=(225, 225, 225))
    boxes.append(text_box(d, (m, small_y), sm, fs))
    return img, info, boxes


def _style_minimal(W, H, pages, meta, page_index, art_path, log):
    S = mm(SAFE_MM)
    title, (plaque, small) = meta["series"], _labels(meta)
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    m = S + mm(3)
    boxes = []
    # сверху: том/глава мелко капсом, ниже крупное название
    fp = font("semibold", mm(3.4), plaque.upper() or " ")
    if plaque:
        d.text((m, m), plaque.upper(), font=fp, fill="black")
        boxes.append(text_box(d, (m, m), plaque.upper(), fp))
    ty0 = m + mm(7)
    f, lines, lh = fit_lines(d, title, "heavy", W - 2 * m, int(H * 0.2), max_lines=3, max_size=int(H * 0.07), spacing=-0.1)
    y = ty0
    for ln in lines:
        d.text((m, y), ln, font=f, fill="black")
        boxes.append(text_box(d, (m, y), ln, f))
        y += lh
    y = _subtitle(d, meta, m, y + mm(1), W - 2 * m, (60, 60, 60), boxes, size_mm=3.8)
    art_top = max(y + mm(6), int(H * 0.24))
    fs = font("regular", mm(2.4), small)
    small_y = H - S - mm(3.4)
    art_h = small_y - mm(8) - art_top
    art_w = W - 2 * m
    art, info = _art(pages, art_w, art_h, page_index, art_path, log, meta.get("_region"))
    img.paste(_bw_safe(art), (m, art_top))
    d.rectangle([m, art_top, m + art_w - 1, art_top + art_h - 1], outline="black", width=mm(0.5))
    d.rectangle([m, small_y - mm(3.5), W - m, small_y - mm(3.2)], fill="black")
    sm = _ellipsize(d, small, fs, W - 2 * m)
    d.text((m, small_y), sm, font=fs, fill="black")
    boxes.append(text_box(d, (m, small_y), sm, fs))
    return img, info, boxes


def _subtitle(d, meta, x, y, max_w, fill, boxes, size_mm=4.2, center_w=None):
    """Подзаголовок (оригинальное название). Возвращает y под ним."""
    sub = meta.get("subtitle")
    if not sub:
        return y
    fsub = font("semibold", mm(size_mm), sub)
    while d.textlength(sub, font=fsub) > max_w and fsub.size > mm(2.6):
        fsub = font("semibold", fsub.size - 4, sub)
    sub = _ellipsize(d, sub, fsub, max_w)
    if center_w:
        x = (center_w - d.textlength(sub, font=fsub)) // 2
    d.text((x, y), sub, font=fsub, fill=fill)
    boxes.append(text_box(d, (x, y), sub, fsub))
    asc, desc = fsub.getmetrics()
    return y + asc + desc


def _ellipsize(d, text, f, max_w):
    if d.textlength(text, font=f) <= max_w:
        return text
    while text and d.textlength(text + "…", font=f) > max_w:
        text = text[:-1]
    return text.rstrip(" ·") + "…"


def _style_page(W, H, pages, meta, page_index, art_path, log):
    """t266: титульная = выбранная страница главы (или своя картинка) как есть, без надписей и без случайного выбора."""
    src = Path(art_path) if art_path else pages[(page_index or 1) - 1]
    with Image.open(src) as im:
        img = ImageOps.contain(im.convert("RGB"), (W, H), Image.LANCZOS)
    bg = Image.new("RGB", (W, H), "white"); bg.paste(img, ((W - img.width) // 2, (H - img.height) // 2))
    log(f"  титульная: {src.name} как есть")
    return bg, {"art_page": src.name, "reason": "выбрана вручную (как есть)"}, []


RENDER = {"classic": _style_classic, "frame": _style_frame, "minimal": _style_minimal, "page": _style_page}


def make_cover(chapter_dir: Path, pages: list[Path], out_dir: Path, size: tuple[int, int], style: str = "classic",
               page_index: int | None = None, art_path: str | None = None, online: bool = True, log=print,
               art_region: tuple | None = None, meta_extra: dict | None = None) -> dict:
    """Рисует out_dir/cover.png (size = (W, H) px @300 dpi) и возвращает описание.
    meta_extra — поверх метаданных главы (для склейки: series/volume/chapter всего диапазона)."""
    if style not in RENDER:
        raise ValueError(f"стиль обложки: {', '.join(STYLES)}")
    if page_index and not (1 <= page_index <= len(pages)):
        raise ValueError(f"--cover-page {page_index}: в главе {len(pages)} стр.")
    W, H = size
    meta = cover_meta(chapter_dir, out_dir, len(pages), online=online, log=log)
    if meta_extra:
        meta.update({k: v for k, v in meta_extra.items() if v not in (None, "")})
        for k in ("volume", "chapter"):
            if k in meta_extra and meta_extra[k] in (None, ""):
                meta.pop(k, None)
        meta.update(split_title(meta.get("series", ""), meta.get("language", "ru")))
    if art_region:
        meta["_region"] = tuple(art_region)
    img, info, boxes = RENDER[style](W, H, pages, meta, page_index, art_path, log)
    meta.pop("_region", None)
    S = mm(SAFE_MM) - 2
    unsafe = [b for b in boxes if b[0] < S or b[1] < S or b[2] > W - S or b[3] > H - S]
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "cover.png"
    img.save(path, dpi=(DPI, DPI))
    res = {"path": str(path), "style": style, "size_px": [W, H], "meta": meta, "text_boxes": boxes,
           "text_safe_mm": SAFE_MM, "unsafe_text": unsafe, **info}
    return res


def add_cover_args(ap) -> None:
    """Общие флаги обложки для CLI (__main__, run)."""
    ap.add_argument("--cover", choices=["none", "first", "separate"], default="none",
                    help="титульная страница: none — без (по умолчанию); first — первой страницей (лист 1 = обложка + 001); "
                         "separate — отдельным листом")
    ap.add_argument("--cover-page", type=int, metavar="N", help="страница главы для арта обложки (по умолчанию авто из первых 4)")
    ap.add_argument("--cover-style", choices=list(STYLES), default="classic", help="стиль обложки (по умолчанию classic)")
    ap.add_argument("--cover-crop", metavar="X0,Y0,X1,Y1", help="с --cover-page: область кадра на этой странице "
                    "(px исходника); окно с нужной пропорцией ищется только внутри неё")
    ap.add_argument("--cover-art", metavar="PATH", help="свой арт для обложки (картинка); типографика и метки те же")
    ap.add_argument("--cover-offline", action="store_true", help="не ходить на сайт за названием/переводчиком")


def cover_kwargs(a) -> dict:
    if a.cover_art and not Path(a.cover_art).is_file():
        raise SystemExit(f"--cover-art: нет файла {a.cover_art}")
    crop = parse_crop(a.cover_crop) if a.cover_crop else None
    if crop and not a.cover_page:
        raise SystemExit("--cover-crop нужен вместе с --cover-page N")
    return {"cover": a.cover, "cover_page": a.cover_page, "cover_style": a.cover_style, "cover_art": a.cover_art,
            "cover_online": not a.cover_offline, "cover_crop": crop}


def parse_crop(v) -> list[int] | None:
    if v in (None, "", []):
        return None
    vals = [int(float(x)) for x in (re.split(r"[,\s]+", v.strip()) if isinstance(v, str) else v)]
    if len(vals) != 4 or vals[2] <= vals[0] or vals[3] <= vals[1]:
        raise ValueError(f"--cover-crop: нужно X0,Y0,X1,Y1 с X1>X0, Y1>Y0 (получено {v})")
    return vals
