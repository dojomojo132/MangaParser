"""Библиотека: Проект (тайтл) → Тома → Главы, плюс склейки (сборки из нескольких глав).

Файл: print_out/library.json (рядом с print_out/a4). Исходники глав не копируются: главы — это папки downloads/<глава>,
склейка собирается из них в print_out/a4/<id склейки>/ той же раскладкой, что и обычная глава.

{
 "version": 2,
 "projects": {"<pid>": {"id", "title", "title_auto": bool, "keys": ["vetrolom"], "site", "created_at",
                        "volumes": [{"id": "v17", "title": "Том 17", "number": "17"}]}},
 "chapters": {"<папка>": {"project": pid, "volume": vid|null, "title": "Глава 142", "title_auto": bool,
                         "number": "142", "kind": "chapter|oneshot|doujinshi|gallery", "source_id": "...",
                         "site": "...", "manual": bool, "hidden": bool, "duplicate_of": "<папка>"|null,
                         "missing": bool, "added_at"}},
 "bundles": {"<sb-…>": {"id", "project", "title", "chapters": ["папка", …], "created_at", "updated_at"}}
}
Автопривязка: по названию тайтла (slug) и тому из адаптера (.source.json: series/volume/chapter/kind), для старых
папок — из cover_meta.json и имени папки. Ваншоты/додзинси — в проект без тома. Одна глава — один chapter_id
(source_id или ссылка тайтла + номер). Повторное скачивание — версия (папка). В каталоге видна текущая версия.
Папки *.bak / *.bak-* и служебные (_…, .…) в дерево не попадают, но могут быть прошлой версией. Склейки
по-прежнему хранят имена папок. Ничего на диске не удаляется. Ручные перенос/переименование не перетираются.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path

from .layout import IMAGE_EXT, is_service_folder, list_chapters, list_pages, natural_key
from .sources.base import slugify

_LOCK = threading.RLock()
NO_VOLUME_KINDS = ("oneshot", "doujinshi", "gallery", "manga_oneshot", "artistcg", "gamecg", "imageset")
KIND_LABEL = {"doujinshi": "Додзинси", "oneshot": "Ваншот", "gallery": "Галерея", "manga": "Манга"}


def lib_path(out_root: Path) -> Path:
    return Path(out_root).parent / "library.json"


def _empty() -> dict:
    return {"version": 1, "projects": {}, "chapters": {}, "bundles": {}}


def load(out_root: Path) -> dict:
    p = lib_path(out_root)
    if not p.is_file():
        return _empty()
    try:
        from .fscache import read_text
        text = read_text(p)
        if text is None:
            text = p.read_text(encoding="utf-8")
        data = json.loads(text)
    except ValueError:
        # битый файл не затираем: откладываем копию рядом и начинаем заново
        p.replace(p.with_name(p.name + f".broken-{time.strftime('%Y%m%d%H%M%S')}"))
        return _empty()
    for k, v in _empty().items():
        data.setdefault(k, v)
    data.setdefault("chapter_entities", {})
    data.setdefault("folder_index", {})
    _ensure_bundle_nums(data)
    return data


def _ensure_bundle_nums(lib: dict) -> None:
    """Постоянные короткие номера склеек С-1, С-2... (по дате создания; новым - следующий, номера не переиспользуются)."""
    bs = lib.get("bundles") or {}
    seq = max([int(lib.get("bundle_seq") or 0)] + [int(b.get("num") or 0) for b in bs.values()])
    for b in sorted((b for b in bs.values() if not b.get("num")),
                    key=lambda b: (b.get("created_at") or "", b.get("id") or "")):
        seq += 1
        b["num"] = seq
    lib["bundle_seq"] = seq
    for b in bs.values():
        b["code"] = f"С-{b['num']}"


def bundle_extra_dir(out_root: Path, bid: str) -> Path:
    """Доп. страницы склейки (в конец): print_out/bundle_extras/<id>/; порядок - поле extra_pages записи склейки."""
    return Path(out_root).parent / "bundle_extras" / bid


def bundle_extra_pages(out_root: Path, rec: dict, include_excluded: bool = False) -> list:
    names = rec.get("extra_pages") or []
    d = bundle_extra_dir(out_root, rec["id"])
    if not names or not d.is_dir():
        return []
    from .layout import excluded_names
    ex = set() if include_excluded else excluded_names(d)
    return [d / n for n in names if (d / n).is_file() and n not in ex]


def set_bundle_extra_pages(out_root: Path, bid: str, names: list) -> dict:
    with _LOCK:
        lib = load(out_root)
        rec = lib["bundles"][bid]
        rec["extra_pages"] = [str(n) for n in names]
        rec["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        save(out_root, lib)
        return rec


CHCOV = "chcov"
_IMG_OK = (".png", ".jpg", ".jpeg", ".webp")


def _safe_name(n: str) -> str:
    return re.sub(r"[^0-9A-Za-z._-]+", "_", str(n))[:80] or "x"


def chapter_cover_dir(out_root: Path, bid: str) -> Path:
    """t303 п.9: обложки глав внутри склейки (по одной на главу): print_out/bundle_extras/<id>/chcov/<глава>.<ext>."""
    return bundle_extra_dir(out_root, bid) / CHCOV


def chapter_cover_own(out_root: Path, bid: str, chapter: str):
    d = chapter_cover_dir(out_root, bid)
    sf = _safe_name(chapter)
    for ext in _IMG_OK:
        p = d / (sf + ext)
        if p.is_file():
            return p
    return None


def chapter_label(lib: dict, name: str) -> str:
    c = (lib.get("chapters") or {}).get(name, {})
    return f"гл.{c['number']}" if c.get("number") else (c.get("title") or name)


def _placeholder(path: Path, size: tuple, label: str, title: str) -> None:
    """Серый заполнитель-страница с названием главы (без изображений и лиц); заменяется загруженной картинкой."""
    from PIL import Image, ImageDraw
    from .layout import _font_bold
    w, h = size
    k = min(1.0, 1400 / max(w, h))
    w, h = max(200, int(w * k)), max(300, int(h * k))
    im = Image.new("RGB", (w, h), (238, 238, 238))
    d = ImageDraw.Draw(im)
    b = max(4, w // 90)
    d.rectangle([b * 3, b * 3, w - b * 3, h - b * 3], outline=(0, 0, 0), width=b)
    f1, f2 = _font_bold(max(20, w // 7)), _font_bold(max(14, w // 20))
    d.text((w // 2, int(h * 0.42)), label, font=f1, fill=(0, 0, 0), anchor="mm")
    d.text((w // 2, int(h * 0.55)), (title or "")[:60], font=f2, fill=(60, 60, 60), anchor="mm")
    d.text((w // 2, int(h * 0.88)), "заполнитель: обложка главы (загрузите картинку)", font=f2, fill=(110, 110, 110), anchor="mm")
    path.parent.mkdir(parents=True, exist_ok=True)
    im.save(path)


def bundle_chapter_covers(out_root: Path, input_root: Path, rec: dict, include_excluded: bool = False) -> list:
    """Список по главам склейки: путь картинки-обложки главы (своя загруженная или заполнитель) либо None
    (переключатель выключен / глава пустая / обложка исключена)."""
    names = rec.get("chapters") or []
    if not rec.get("chapter_covers"):
        return [None] * len(names)
    from .layout import excluded_names
    lib = None
    out = []
    for n in names:
        d = Path(input_root) / n
        pg = list_pages(d, True) if d.is_dir() else []
        if not pg:
            out.append(None)
            continue
        p = chapter_cover_own(out_root, rec["id"], n)
        if p is None:
            p = chapter_cover_dir(out_root, rec["id"]) / f"_ph_{_safe_name(n)}.png"
            if not p.is_file():
                lib = lib or load(out_root)
                from PIL import Image
                with Image.open(pg[0]) as im0:
                    sz = im0.size
                _placeholder(p, sz, chapter_label(lib, n), (lib.get("chapters", {}).get(n) or {}).get("title") or "")
        if not include_excluded and p.name in excluded_names(p.parent):
            out.append(None)
        else:
            out.append(p)
    return out


def set_chapter_covers(out_root: Path, bid: str, on: bool) -> dict:
    with _LOCK:
        lib = load(out_root)
        rec = lib["bundles"][bid]
        rec["chapter_covers"] = bool(on)
        rec["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        save(out_root, lib)
        return rec


def set_project_flag(out_root: Path, pid: str, key: str, val) -> None:
    """t306: булев флаг тайтла (например upscale) в library.json."""
    with _LOCK:
        lib = load(out_root)
        if pid in lib["projects"]:
            lib["projects"][pid][key] = val
            save(out_root, lib)


def save_chapter_cover(out_root: Path, bid: str, chapter: str, filename: str, raw: bytes) -> Path:
    ext = Path(filename or "x.png").suffix.lower()
    if ext not in _IMG_OK:
        ext = ".png"
    from PIL import Image
    import io
    with Image.open(io.BytesIO(raw)) as im:
        im.verify()
    d = chapter_cover_dir(out_root, bid)
    d.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d%H%M%S")
    for e in _IMG_OK:  # прежняя версия остаётся рядом (.old-…), не удаляется
        old = d / (_safe_name(chapter) + e)
        if old.is_file():
            old.rename(old.with_name(old.name + ".old-" + stamp))
    p = d / (_safe_name(chapter) + ext)
    p.write_bytes(raw)
    return p


def save(out_root: Path, lib: dict) -> None:
    p = lib_path(out_root)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".part")
    tmp.write_text(json.dumps(lib, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)
    from .fscache import invalidate
    invalidate(p)


def _json(p: Path) -> dict:
    from .fscache import read_json
    try:
        data = read_json(p)
    except OSError:
        return {}
    if data is None:
        return {}
    return data


def _numkey(v) -> tuple:
    try:
        return (0, float(str(v).replace(",", ".")), str(v))
    except (TypeError, ValueError):
        return (1, 0.0, str(v or ""))


SERIES_SPLIT = re.compile(r"\s+[—–-]\s+(?:том|розділ|глава|vol|chapter)\b", re.I)


def facts(chapter_dir: Path, out_root: Path) -> dict:
    """Что известно о главе: series, volume, number, kind, site, source_id, url, downloaded_at."""
    d = Path(chapter_dir)
    src = _json(d / ".source.json")
    cm = _json(Path(out_root) / d.name / "cover_meta.json")
    site = src.get("site") or ("mangabuff" if re.match(r"^vetrolom-\d", d.name) else "")
    url = src.get("url") or ""
    series = src.get("series") or (SERIES_SPLIT.split(src.get("title") or "")[0].strip()) or cm.get("series") or ""
    if site == "mangabuff" and cm.get("series") and (not src.get("series") or src.get("series", "").istitle()):
        series = cm["series"]  # человеческое название с сайта (h1), а не slug из ссылки
    vol, num = src.get("volume"), src.get("chapter")
    if vol is None and num is None and site in ("mangabuff", "honey-manga", ""):
        m = re.match(r"^(?P<slug>.+?)-(?P<vol>\d+(?:\.\d+)?)-(?P<ch>\d+(?:\.\d+)?)$", d.name)
        if m:
            vol, num = m["vol"], m["ch"]
            if not series:
                series = m["slug"].replace("-", " ").title()
    if site == "mangabuff" and not series:
        parts = [p for p in re.sub(r"^https?://[^/]+", "", url).split("/") if p]
        if len(parts) > 1:
            series = parts[1].replace("-", " ").title()
    kind = src.get("kind") or ""
    if not kind:
        if site == "hitomi":
            kind = (cm.get("type") or "gallery").lower().replace(" ", "")
        elif site == "hentaiukr":
            kind = "oneshot"
        elif vol is not None or num is not None:
            kind = "chapter"
        else:
            kind = "oneshot"
    sid = src.get("source_id") or ""
    if not sid:
        if site == "hitomi":
            m = re.search(r"(\d+)\.html", url) or re.search(r"-(\d+)$", d.name)
            sid = f"hitomi:{m.group(1)}" if m else ""
        elif site == "honey-manga":
            m = re.search(r"/read/([0-9a-f-]{36})", url)
            sid = f"honey:{m.group(1)}" if m else ""
        elif site == "hentaiukr":
            m = re.search(r"/(\d+)_", url)
            sid = f"hentaiukr:{m.group(1)}" if m else ""
        elif site == "mangabuff" and url:
            sid = "mangabuff:" + "/".join(p for p in re.sub(r"^https?://[^/]+/manga/", "", url).split("/") if p)
    if not series:
        series = re.sub(r"-\d+(?:-\d+)*$", "", d.name).replace("-", " ").strip().title() or d.name
    if kind in NO_VOLUME_KINDS:
        vol = None
    return {"series": series, "volume": None if vol in (None, "", "0", "None") else str(vol),
            "number": None if num in (None, "", "None") else str(num), "kind": kind, "site": site,
            "source_id": sid, "url": url, "downloaded_at": src.get("downloaded_at") or "",
            "pages": len(list_pages(d, include_excluded=True)), "has_source": bool(src)}


def _series_key(series: str) -> str:
    base = series.split("|")[0] if "|" in series else series  # «EN | UA» — ключ по первой части
    return slugify(base, 60) or slugify(series, 60) or "untitled"


def _pid(lib, key: str) -> str:
    pid, n = key[:50] or "project", 2
    while pid in lib["projects"]:
        pid, n = f"{key[:46]}-{n}", n + 1
    return pid


def _nice_title(series: str) -> str:
    return series.strip() or "Без названия"


def _project_for(lib, f: dict) -> str:
    key = _series_key(f["series"])
    ck = url_key(title_url_from(f.get("url") or "", f.get("kind") or ""))
    if ck:  # проект, созданный по ссылке (+ проект), ловит свои главы по ссылке тайтла
        for pid, p in lib["projects"].items():
            if p.get("url") and url_key(p["url"]) == ck and not p.get("duplicate_of"):
                if key not in p.setdefault("keys", []):
                    p["keys"].append(key)
                return pid
    for pid, p in lib["projects"].items():
        if key in p.get("keys", []):
            if p.get("title_auto") and not p.get("title_from_site") and _better_title(f["series"], p["title"]):
                p["title"] = _nice_title(f["series"])
            return pid
    pid = _pid(lib, key)
    lib["projects"][pid] = {"id": pid, "title": _nice_title(f["series"]), "title_auto": True, "keys": [key],
                            "site": f["site"], "created_at": time.strftime("%Y-%m-%d %H:%M:%S"), "volumes": []}
    tu = title_url_from(f.get("url") or "", f.get("kind") or "")
    if tu:
        lib["projects"][pid].update(url=tu, url_auto=True)
    return pid


ONESHOT_KINDS = ("oneshot", "doujinshi", "gallery", "manga", "artistcg", "gamecg", "imageset", "anthology")


def chapter_id_of(facts: dict, folder: str = "") -> str:
    """Стабильный id главы. source_id важнее ссылки. Имя папки — только запасной ключ без источника.

    Сайт входит в ключ: одинаковый source_id с другого сайта не склеивается.
    """
    site = str((facts or {}).get("site") or "").strip().lower() or "src"
    sid = str((facts or {}).get("source_id") or "").strip()
    if sid:
        return f"{site}:{sid}"
    url = str((facts or {}).get("url") or "")
    tu = title_url_from(url, (facts or {}).get("kind") or "") if url else ""
    uk = url_key(tu or url)
    num = (facts or {}).get("number")
    if uk and num not in (None, ""):
        return f"{site}:{uk}#{num}"
    if uk:
        return f"{site}:{uk}"
    return f"folder:{folder or 'unknown'}"


def versions_of(lib: dict, chapter_id: str) -> dict:
    ent = (lib.get("chapter_entities") or {}).get(chapter_id) or {}
    return dict(ent.get("versions") or {})


def current_folder(lib: dict, chapter_id: str) -> str | None:
    ent = (lib.get("chapter_entities") or {}).get(chapter_id) or {}
    vid = ent.get("current")
    ver = (ent.get("versions") or {}).get(vid) or {}
    folder = ver.get("folder") or vid
    return str(folder) if folder else None


def resolve_folder(lib: dict, name: str) -> tuple:
    """Имя папки -> (chapter_id, version_id, folder этой версии). Нет в индексе — (None, None, name)."""
    idx = (lib.get("folder_index") or {}).get(name)
    if not idx:
        return (None, None, name)
    cid = idx.get("chapter_id")
    vid = idx.get("version_id")
    ent = (lib.get("chapter_entities") or {}).get(cid) or {}
    ver = (ent.get("versions") or {}).get(vid) or {}
    return (cid, vid, ver.get("folder") or name)


def bundle_chapter_dir(lib: dict, input_root: Path, name: str) -> Path:
    """Папка главы склейки: как записана, если лежит на диске. Иначе текущая версия того же id.

    Список bundles[].chapters не переписывается.
    """
    root = Path(input_root)
    direct = root / name
    if name and direct.is_dir():
        return direct
    cid, _vid, folder = resolve_folder(lib or {}, name)
    if folder and (root / folder).is_dir():
        return root / folder
    cur = current_folder(lib or {}, cid) if cid else None
    if cur and (root / cur).is_dir():
        return root / cur
    return direct


def visible_names(lib: dict) -> set[str]:
    """Папки, которые каталог показывает: одна текущая версия на главу, без служебных."""
    ents = lib.get("chapter_entities") or {}
    if not ents:
        return {n for n, c in (lib.get("chapters") or {}).items()
                if not c.get("missing") and not is_service_folder(n)}
    out = set()
    for ent in ents.values():
        folder = current_folder(lib, ent.get("id") or "")
        if not folder or is_service_folder(folder):
            folder = _catalog_folder(ent)
        if not folder or is_service_folder(folder):
            continue
        c = (lib.get("chapters") or {}).get(folder) or {}
        if not c.get("missing"):
            out.add(folder)
    indexed = set(lib.get("folder_index") or {})
    for n, c in (lib.get("chapters") or {}).items():
        if n in indexed or n in out or c.get("missing") or is_service_folder(n):
            continue
        out.add(n)
    return out


def _catalog_folder(ent: dict) -> str | None:
    """Если текущая версия служебная — ближайшая обычная папка той же главы."""
    versions = ent.get("versions") or {}
    plain = [v for v in versions.values() if v.get("folder") and not is_service_folder(v["folder"])]
    if not plain:
        return None
    best = max(plain, key=lambda v: (v.get("downloaded_at") or "", v.get("folder") or ""))
    return best.get("folder")


def _pick_version(versions: dict) -> str:
    """Текущая версия: самый новый downloaded_at из .source.json.

    При равном времени побеждает не-.bak. Если и это одинаково — папка со страницами,
    а не пустая (копия .source.json без картинок не забирает место в каталоге).
    Последний шаг — меньшее имя папки: более длинное не прячет главу, как раньше прятал .bak.
    """
    def rank(vid: str):
        v = versions[vid]
        folder = str(v.get("folder") or vid)
        try:
            pages = int(v.get("pages") or 0)
        except (TypeError, ValueError):
            pages = 0
        return (v.get("downloaded_at") or "", 0 if is_service_folder(folder) else 1, 1 if pages > 0 else 0)

    best = max(rank(vid) for vid in versions)
    tied = [vid for vid in versions if rank(vid) == best]
    return min(tied, key=lambda vid: str(versions[vid].get("folder") or vid))


def url_key(url: str) -> str:
    """Канонический ключ ссылки на тайтл для сравнения (схема/www/слеш/регистр не важны; галереи — по id)."""
    if not url:
        return ""
    u = re.sub(r"^https?://(www\.)?", "", str(url).strip().lower()).split("#")[0].split("?")[0].rstrip("/")
    m = re.search(r"hitomi\.la/.*?(\d+)\.html$", u)
    if m:
        return f"hitomi:{m.group(1)}"
    m = re.search(r"hentaiukr\.com/[a-z]+/(\d+)_", u)
    if m:
        return f"hentaiukr:{m.group(1)}"
    return u


def find_project_by_url(lib: dict, url: str) -> str | None:
    k = url_key(title_url_from(url) or url)
    if not k:
        return None
    for pid, p in lib["projects"].items():
        if p.get("url") and url_key(p["url"]) == k:
            return pid
    return None


def projects_dir(out_root: Path) -> Path:
    return Path(out_root).parent / "projects"


def poster_path(out_root: Path, pid: str) -> Path:
    return projects_dir(out_root) / pid / "poster.jpg"


def fetch_poster(info: dict, dest: Path) -> Path:
    """Скачать обложку тайтла (с poster_headers, запасные CDN) и сохранить JPEG (≤900 px по высоте).
    Прежний poster.jpg не затирается — переименовывается в poster-<время>.jpg."""
    from io import BytesIO

    from PIL import Image

    from .sources.base import http_get
    urls = [u for u in [info.get("poster_url")] + list(info.get("poster_fallback_urls") or []) if u]
    if not urls:
        raise ValueError("сайт не отдал обложку")
    err = None
    for u in urls:
        try:
            data, _ = http_get(u, info.get("poster_headers") or {}, timeout=40, limit=30 * 2**20)
            im = Image.open(BytesIO(data))
            im.load()
            break
        except Exception as e:  # noqa: BLE001
            err = e
    else:
        raise ValueError(f"обложка не скачалась: {err}")
    im = im.convert("RGB")
    if im.height > 900:
        im = im.resize((round(im.width * 900 / im.height), 900), Image.LANCZOS)
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file():
        dest.replace(dest.with_name(f"poster-{time.strftime('%Y%m%d-%H%M%S')}.jpg"))
    tmp = dest.with_suffix(".part")
    im.save(tmp, "JPEG", quality=88)
    tmp.replace(dest)
    return dest


def poster_from_page(chapter_dir: Path, dest: Path) -> Path | None:
    """Запасной вариант для ваншота: первая страница скачанной главы."""
    from PIL import Image
    pages = list_pages(Path(chapter_dir))
    if not pages:
        return None
    with Image.open(pages[0]) as im:
        im = im.convert("RGB")
        if im.height > 900:
            im = im.resize((round(im.width * 900 / im.height), 900), Image.LANCZOS)
        dest.parent.mkdir(parents=True, exist_ok=True)
        im.save(dest, "JPEG", quality=88)
    return dest


META_KEYS = ("author", "chapters", "volumes", "kind", "adult", "extra", "poster_url")


def apply_title_info(p: dict, info: dict, keep_manual_title: bool = True) -> None:
    p["meta"] = dict({k: info.get(k) for k in META_KEYS}, fetched_at=time.strftime("%Y-%m-%d %H:%M:%S"))
    if info.get("title_url") and not p.get("url"):
        p.update(url=info["title_url"], url_auto=True)
    if info.get("title") and (p.get("title_auto") or not keep_manual_title):
        p["title"] = info["title"].strip()
        p["title_from_site"] = True


def create_project(out_root: Path, title: str, url: str, info: dict, poster_tmp: Path | None = None) -> dict:
    """«+ проект» по ссылке: проект с названием (можно правленым), ссылкой, метаданными и обложкой."""
    with _LOCK:
        lib = load(out_root)
        dup = find_project_by_url(lib, info.get("title_url") or url)
        if dup:
            raise FileExistsError(dup)
        title = (title or info.get("title") or "Новый проект").strip()
        pid = _pid(lib, _series_key(info.get("title") or title))
        keys = list(dict.fromkeys(k for k in (_series_key(title), _series_key(info.get("title") or ""),
                                              _series_key(re.sub(r"[-_]", " ", (info.get("title_url") or "").rstrip("/").rsplit("/", 1)[-1])))
                                  if k and k != "untitled"))
        p = {"id": pid, "title": title, "title_auto": title == (info.get("title") or "").strip(), "keys": keys,
             "manual": True,
             "site": info.get("site") or "", "created_at": time.strftime("%Y-%m-%d %H:%M:%S"), "volumes": [],
             "url": info.get("title_url") or url, "url_auto": False}
        apply_title_info(p, info)
        lib["projects"][pid] = p
        save(out_root, lib)
    dest = poster_path(out_root, pid)
    if poster_tmp and Path(poster_tmp).is_file():
        import shutil
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(poster_tmp, dest)
    else:
        try:
            fetch_poster(info, dest)
        except Exception:  # noqa: BLE001 — проект создаём и без обложки
            pass
    return p


def enrich(out_root: Path, input_root: Path, pid: str, log=print, force_poster: bool = False) -> dict:
    """Дополнить проект данными с сайта: метаданные, обложка; автоназвание — настоящим (ручное не трогаем)."""
    from .sources import get_adapter
    lib = load(out_root)
    p = lib["projects"][pid]
    if not p.get("url"):
        raise ValueError(f"у проекта {pid} нет ссылки на тайтл")
    a = get_adapter(p["url"])
    info = dict(a.title_info(p["url"]), site=a.name)
    with _LOCK:
        lib = load(out_root)
        p = lib["projects"][pid]
        old = p["title"]
        apply_title_info(p, info)
        if p["title"] != old:  # авто-названия склеек томов — вслед за проектом
            for b in lib["bundles"].values():
                if b.get("project") == pid and b.get("volume_bundle") and b.get("title", "").startswith(old + ":"):
                    b["title"] = f"{p['title']}: Том {b['volume_bundle']}"
        save(out_root, lib)
    dest = poster_path(out_root, pid)
    got = "есть"
    if force_poster or not dest.is_file():
        try:
            fetch_poster(info, dest)
            got = "скачана"
        except Exception as e:  # noqa: BLE001
            got = f"не скачалась ({e})"
            if info.get("kind") == "oneshot":
                first = next((n for n, c in lib["chapters"].items() if c["project"] == pid and not c.get("missing")), None)
                if first and poster_from_page(Path(input_root) / first, dest):
                    got = "первая страница"
    log(f"{pid}: «{old}» -> «{p['title']}», обложка {got}, глав {info.get('chapters')}, томов {info.get('volumes')}")
    return {"id": pid, "title": p["title"], "old_title": old, "poster": got, "meta": p["meta"]}


def title_url_from(url: str, kind: str = "") -> str:
    """Ссылка на тайтл из ссылки на главу без сети (для mangabuff/honey — по шаблону ссылки).
    Ваншот/галерея — сама ссылка (у «тайтла» одна глава)."""
    if not url:
        return ""
    m = re.match(r"^https?://(?:www\.)?mangabuff\.ru/manga/([^/?#]+)", url)
    if m:
        return f"https://mangabuff.ru/manga/{m.group(1)}"
    m = re.match(r"^https?://(?:www\.)?honey-manga\.com\.ua/(?:read/[0-9a-f-]{36}/|book/)([0-9a-f-]{36})", url)
    if m:
        return f"https://honey-manga.com.ua/book/{m.group(1)}"
    if kind in ONESHOT_KINDS or "hitomi.la" in url or "hentaiukr" in url:
        return url
    try:
        from .sources import get_adapter
        a = get_adapter(url)
        return (a.parse_url(url) or {}).get("title_url") or "" if a else ""
    except Exception:  # noqa: BLE001
        return ""


def _fill_project_urls(lib, input_root: Path) -> None:
    """Существующим проектам без ссылки — ссылка на тайтл из .source.json скачанных глав."""
    for pid, p in lib["projects"].items():
        if p.get("url"):
            continue
        for name, c in lib["chapters"].items():
            if c["project"] != pid or c.get("missing"):
                continue
            u = c.get("url") or _json(Path(input_root) / name / ".source.json").get("url") or ""
            if not u and re.match(r"^vetrolom-\d", name):
                u = "https://mangabuff.ru/manga/vetrolom"
            tu = title_url_from(u, c.get("kind") or "")
            if tu:
                p.update(url=tu, url_auto=True)
                break


def _better_title(new: str, old: str) -> bool:
    """Кириллица/регистр с сайта лучше, чем «Vetrolom» из slug."""
    cyr = re.compile(r"[А-Яа-яЁёІіЇїЄєҐґ]")
    return bool(new) and new != old and ((cyr.search(new) and not cyr.search(old)) or (old.istitle() and not new.istitle()))


def _volume_for(lib, pid: str, vol: str | None, vols: list | None = None) -> str | None:
    if vol is None:
        return None
    vl = lib["projects"][pid]["volumes"] if vols is None else vols
    vid = "v" + re.sub(r"[^0-9a-z.]+", "-", str(vol).lower())
    if not any(v["id"] == vid for v in vl):
        vl.append({"id": vid, "title": f"Том {vol}", "number": str(vol)})
        vl.sort(key=lambda v: _numkey(v.get("number")))
    return vid


def _chapter_title(f: dict) -> str:
    if f["number"] is not None:
        return f"Глава {f['number']}"
    lab = KIND_LABEL.get(f["kind"], "Ваншот")
    return f"{lab} · {f['pages']} стр."


def _assign(lib, name: str, f: dict) -> dict:
    pid = _project_for(lib, f)
    src, prev = pid, None
    seen = set()
    while lib["projects"][pid].get("merged_into") in lib["projects"] and pid not in seen:  # объединённый проект
        seen.add(pid)
        pid = lib["projects"][pid]["merged_into"]
    tp = lib["projects"][pid]
    if src in (tp.get("merged_from") or []):
        prev = {"project": src, "volume": _volume_for(lib, src, f["volume"], src_volumes(lib, src))}
        vid = "m-" + src
    else:
        vid = _volume_for(lib, pid, f["volume"])
    rec = {"project": pid, "volume": vid, "title": _chapter_title(f), "title_auto": True, "number": f["number"],
           "kind": f["kind"], "source_id": f["source_id"], "site": f["site"], "manual": False, "hidden": False,
           "series_key": _series_key(f["series"]), "url": f.get("url") or "",
           "duplicate_of": None, "missing": False, "downloaded_at": f["downloaded_at"],
           "added_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    if not f.get("has_source"):
        rec["provisional"] = True  # папка ещё качается (нет .source.json) — перепривяжем, когда появится
    if prev:
        rec["merge_prev"] = prev
    lib["chapters"][name] = rec
    return rec


def _has_page_file(path: Path) -> bool:
    try:
        with os.scandir(path) as it:
            for entry in it:
                try:
                    if entry.is_file() and os.path.splitext(entry.name)[1].lower() in IMAGE_EXT:
                        return True
                except OSError:
                    continue
    except OSError:
        return False
    return False


def collect_download_dirs(input_root: Path) -> dict[str, Path]:
    """Папки скачивания для версий, включая *.bak-* и папку с .source.json без картинок.

    Каталог (list_chapters) такие пустые и служебные не показывает. В индексе они есть,
    пока папка лежит на диске: иначе склейка считает главу пропавшей.
    Служебные без страниц и без .source.json пропускаются.
    """
    root = Path(input_root)
    out: dict[str, Path] = {}
    if not root.is_dir():
        return out
    try:
        with os.scandir(root) as it:
            for entry in it:
                try:
                    if not entry.is_dir():
                        continue
                except OSError:
                    continue
                p = root / entry.name
                if (p / ".source.json").is_file() or _has_page_file(p):
                    out[entry.name] = p
    except OSError:
        return out
    return out


def _backup_pre_chapter_ids(out_root: Path) -> None:
    """Один раз перед первой миграцией. Уже лежащий bak не перезаписывается и не удаляется."""
    p = lib_path(out_root)
    if not p.is_file():
        return
    dest = p.with_name(p.name + f".bak-{time.strftime('%Y%m%d-%H%M')}-pre-chapter-ids")
    if dest.exists():
        return
    import shutil
    shutil.copy2(p, dest)


def _version_facts(path: Path, out_root: Path, row: dict | None) -> tuple[dict, str, int]:
    row = row or {}
    if path.is_dir():
        f = facts(path, out_root)
        at = f.get("downloaded_at") or row.get("downloaded_at") or ""
        pages = int(f.get("pages") or 0)
        return f, at, pages
    f = {"series": "", "volume": None, "number": row.get("number"), "kind": row.get("kind") or "chapter",
         "site": row.get("site") or "", "source_id": row.get("source_id") or "", "url": row.get("url") or "",
         "downloaded_at": row.get("downloaded_at") or "", "pages": 0, "has_source": False}
    return f, f["downloaded_at"], 0


def _apply_current_flags(lib: dict, ent: dict, best: str) -> None:
    for vid, ver in (ent.get("versions") or {}).items():
        name = ver.get("folder") or vid
        ver["status"] = "current" if vid == best else "superseded"
        row = lib["chapters"].get(name)
        if not row:
            continue
        if name == best:
            row["duplicate_of"] = None
            if not row.get("user_hidden"):
                row["hidden"] = False
        elif not row.get("user_unhidden"):
            row["duplicate_of"] = best
            row["hidden"] = True


def rebuild_chapter_entities(lib: dict, dirs: dict[str, Path], out_root: Path) -> dict:
    """Собрать chapter_entities и folder_index. Строки chapters не удаляются. version становится 2."""
    groups: dict[str, list] = {}
    seen = set(dirs)
    for name, path in dirs.items():
        row = (lib.get("chapters") or {}).get(name)
        f, at, pages = _version_facts(path, out_root, row)
        cid = chapter_id_of(f, name)
        groups.setdefault(cid, []).append((name, f, at, pages))
    for name, row in list((lib.get("chapters") or {}).items()):
        if name in seen:
            continue
        f, at, pages = _version_facts(Path(dirs.get(name, Path("__missing__"))), out_root, row)
        if name not in dirs:
            f = {"series": "", "volume": None, "number": row.get("number"), "kind": row.get("kind") or "chapter",
                 "site": row.get("site") or "", "source_id": row.get("source_id") or "", "url": row.get("url") or "",
                 "downloaded_at": row.get("downloaded_at") or "", "pages": 0, "has_source": False}
            at, pages = f["downloaded_at"], 0
        cid = chapter_id_of(f, name)
        groups.setdefault(cid, []).append((name, f, at, pages))

    entities: dict = {}
    index: dict = {}
    for cid, items in groups.items():
        versions = {}
        for name, f, at, pages in items:
            versions[name] = {"id": name, "folder": name, "downloaded_at": at, "pages": pages,
                              "added_at": ((lib.get("chapters") or {}).get(name) or {}).get("added_at") or "",
                              "status": "superseded"}
        best = _pick_version(versions)
        best_f = next(f for name, f, _at, _pages in items if name == best)
        best_row = (lib.get("chapters") or {}).get(best)
        if best_row is None and best in dirs:
            best_row = _assign(lib, best, best_f)
        if best_row is None:
            continue
        if best_f.get("downloaded_at"):
            best_row["downloaded_at"] = best_f["downloaded_at"]
        if best_f.get("source_id") and not best_row.get("source_id"):
            best_row["source_id"] = best_f["source_id"]
        if best_f.get("site") and not best_row.get("site"):
            best_row["site"] = best_f["site"]
        if best in dirs:
            best_row["missing"] = False
        ent = {"id": cid, "project": best_row.get("project"), "volume": best_row.get("volume"),
               "title": best_row.get("title") or _chapter_title(best_f), "number": best_row.get("number"),
               "kind": best_row.get("kind") or best_f.get("kind") or "chapter",
               "site": best_row.get("site") or best_f.get("site") or "",
               "source_id": best_row.get("source_id") or best_f.get("source_id") or "",
               "current": best, "versions": versions}
        for name, f, at, pages in items:
            if name == best:
                versions[name]["added_at"] = best_row.get("added_at") or versions[name]["added_at"]
                continue
            row = lib["chapters"].get(name)
            if row is None:
                lib["chapters"][name] = {
                    "project": best_row.get("project"), "volume": best_row.get("volume"),
                    "title": best_row.get("title"), "title_auto": True, "number": best_row.get("number"),
                    "kind": best_row.get("kind"), "source_id": f.get("source_id") or best_row.get("source_id") or "",
                    "site": f.get("site") or best_row.get("site") or "", "manual": False, "hidden": True,
                    "series_key": best_row.get("series_key"), "url": f.get("url") or "",
                    "duplicate_of": best, "missing": name not in dirs,
                    "downloaded_at": at, "added_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                }
            else:
                if at:
                    row["downloaded_at"] = at
                row["missing"] = name not in dirs
            versions[name]["added_at"] = lib["chapters"][name].get("added_at") or ""
            index[name] = {"chapter_id": cid, "version_id": name}
        versions[best]["added_at"] = lib["chapters"][best].get("added_at") or versions[best]["added_at"]
        index[best] = {"chapter_id": cid, "version_id": best}
        _apply_current_flags(lib, ent, best)
        entities[cid] = ent
    lib["chapter_entities"] = entities
    lib["folder_index"] = index
    lib["version"] = 2
    return lib


def migrate_chapter_entities(lib: dict, input_root: Path, out_root: Path, *, backup: bool = False) -> dict:
    """Привести библиотеку к version 2. Повторный вызов только обновляет версии, проекты и склейки не трогает."""
    if backup and int(lib.get("version") or 1) < 2:
        _backup_pre_chapter_ids(out_root)
    dirs = collect_download_dirs(input_root)
    return rebuild_chapter_entities(lib, dirs, out_root)


def _dedupe(lib) -> None:
    """Совместимость: версии одной главы, а не две строки каталога. Текущая — по downloaded_at из источника."""
    dirs = {}
    for name in list(lib.get("chapters") or {}):
        dirs[name] = Path("__missing__") / name
    rebuild_chapter_entities(lib, dirs, Path("."))


def _needs_rebind(c: dict, d: Path) -> bool:
    """Запись создана по недокачанной папке (без .source.json), а теперь источник известен."""
    return (c.get("provisional") or (not c.get("site") and not c.get("source_id"))) and not c.get("manual") \
        and (Path(d) / ".source.json").is_file()


def _rebind(lib, name: str, d: Path, out_root: Path) -> dict:
    old = lib["chapters"].pop(name)
    op = lib["projects"].get(old["project"])
    empty_auto = bool(op) and not op.get("manual") and not op.get("duplicate_of") \
        and not any(c["project"] == old["project"] for c in lib["chapters"].values()) \
        and not any(b["project"] == old["project"] for b in lib["bundles"].values())
    if empty_auto:
        op["duplicate_of"] = "__pending"  # чтобы привязка по ссылке не выбрала этот же автопроект-дубль
    rec = _assign(lib, name, facts(d, out_root))
    rec["added_at"] = old.get("added_at") or rec["added_at"]
    if empty_auto:
        if rec["project"] != old["project"]:
            op["duplicate_of"] = rec["project"]  # пустой автопроект-дубль: скрыт, не удалён
        else:
            op.pop("duplicate_of", None)
    return rec


def _stat_sig(path: Path):
    from .fscache import cached_stat
    st = cached_stat(path)
    if st is None:
        return None
    return (st.st_mtime_ns, st.st_size)


def _facts_sig(chapter_dir: Path, out_root: Path) -> tuple:
    """Входы facts(): папка, .source.json, cover_meta.json. Тот же набор — тот же разбор."""
    d = Path(chapter_dir)
    return (_stat_sig(d), _stat_sig(d / ".source.json"), _stat_sig(Path(out_root) / d.name / "cover_meta.json"))


_TITLE_SIG: dict[tuple, tuple] = {}


def _mtime_sum(root: Path) -> tuple[int, int]:
    """Сумма mtime корня и непосредственных подпапок и их число. Без чтения файлов."""
    root = Path(root)
    total, n = 0, 0
    try:
        total += root.stat().st_mtime_ns
    except OSError:
        return 0, 0
    try:
        with os.scandir(root) as it:
            for entry in it:
                try:
                    if not entry.is_dir():
                        continue
                    total += entry.stat().st_mtime_ns
                    n += 1
                except OSError:
                    continue
    except OSError:
        pass
    return total, n


def cheap_rev(input_root: Path, out_root: Path) -> str:
    """Отпечаток без обхода страниц: mtime library.json, папок загрузок и папок сборок.

    Папка сборки меняет mtime, когда появляются manifest.json / prints.json, поэтому готовая
    сборка и отметка печати двигают rev так же, как новая глава в downloads.
    """
    lib_m = 0
    try:
        lib_m = lib_path(out_root).stat().st_mtime_ns
    except OSError:
        pass
    din, nin = _mtime_sum(Path(input_root))
    dout, nout = _mtime_sum(Path(out_root))
    return f"{lib_m:x}.{din:x}.{nin:x}.{dout:x}.{nout:x}"


def sync(input_root: Path, out_root: Path, save_file: bool = True, present: dict | None = None) -> dict:
    """Привязать новые папки downloads к проектам, отметить пропавшие, скрыть дубли, подтянуть названия.

    present — уже собранный {имя: папка}, чтобы /api/chapters не обходил downloads второй раз.
    """
    with _LOCK:
        lib = load(out_root)
        upgrading = int(lib.get("version") or 1) < 2
        if present is None:
            present = {d.name: d for d in list_chapters(input_root)}
        before = json.dumps(lib, sort_keys=True, ensure_ascii=False)
        for name, d in present.items():
            c = lib["chapters"].get(name)
            if c is None:
                if not (d / ".source.json").is_file() and time.time() - d.stat().st_mtime < 600:
                    continue  # глава ещё качается: без .source.json проект не угадать — ждём register()
                _assign(lib, name, facts(d, out_root))
            elif _needs_rebind(c, d):
                _rebind(lib, name, d, out_root)
            else:
                c["missing"] = False
                src = _json(Path(d) / ".source.json")
                if src.get("downloaded_at"):
                    c["downloaded_at"] = src["downloaded_at"]
                if src.get("source_id") and not c.get("source_id"):
                    c["source_id"] = src["source_id"]
                if c.get("title_auto") or not c.get("manual"):
                    p = lib["projects"].get(c["project"])
                    if p and p.get("title_auto") and not p.get("title_from_site"):
                        sig = _facts_sig(d, out_root)
                        key = (str(Path(out_root)), name)
                        if _TITLE_SIG.get(key) != sig:
                            f = facts(d, out_root)
                            _TITLE_SIG[key] = sig
                            if _better_title(f["series"], p["title"]):
                                p["title"] = _nice_title(f["series"])
        for name, c in lib["chapters"].items():
            if name not in present:
                c["missing"] = True
        for c in lib["chapters"].values():  # глава ссылается на пропавший проект — вернуть в «Без проекта»
            if c["project"] not in lib["projects"]:
                lib["projects"][c["project"]] = {"id": c["project"], "title": c["project"], "title_auto": True,
                                                 "keys": [], "site": c.get("site", ""), "volumes": [],
                                                 "created_at": time.strftime("%Y-%m-%d %H:%M:%S")}
        migrate_chapter_entities(lib, input_root, out_root, backup=upgrading)
        _fill_project_urls(lib, input_root)
        if save_file and json.dumps(lib, sort_keys=True, ensure_ascii=False) != before:
            save(out_root, lib)
        return lib


def register(chapter_dir: Path, out_root: Path) -> dict:
    """Новая скачанная глава -> проект/том (вызывается из run.py после скачивания)."""
    with _LOCK:
        d = Path(chapter_dir)
        lib = load(out_root)
        upgrading = int(lib.get("version") or 1) < 2
        c = lib["chapters"].get(d.name)
        if c is None:
            c = _assign(lib, d.name, facts(d, out_root))
        elif _needs_rebind(c, d):
            c = _rebind(lib, d.name, d, out_root)
        c["missing"] = False
        if not c.get("url"):
            c["url"] = _json(d / ".source.json").get("url") or ""
        if not lib["projects"][c["project"]].get("url"):
            tu = title_url_from(c["url"], c.get("kind") or "")
            if tu:
                lib["projects"][c["project"]].update(url=tu, url_auto=True)
        src = _json(d / ".source.json")
        if src.get("downloaded_at"):
            c["downloaded_at"] = src["downloaded_at"]
        if src.get("source_id"):
            c["source_id"] = src["source_id"]
        migrate_chapter_entities(lib, d.parent, out_root, backup=upgrading)
        c = lib["chapters"].get(d.name, c)
        save(out_root, lib)
        p = lib["projects"][c["project"]]
        vol = next((v for v in p["volumes"] if v["id"] == c["volume"]), None)
        return {"project": p["id"], "project_title": p["title"], "volume": c["volume"],
                "volume_title": vol["title"] if vol else None, "hidden": c.get("hidden", False),
                "duplicate_of": c.get("duplicate_of")}


# ---------- ручные операции ----------
def _project_arg(lib, project: str) -> str:
    if project.startswith("new:"):
        title = project[4:].strip() or "Новый проект"
        pid = _pid(lib, _series_key(title))
        lib["projects"][pid] = {"id": pid, "title": title, "title_auto": False, "keys": [_series_key(title)],
                                "site": "", "created_at": time.strftime("%Y-%m-%d %H:%M:%S"), "volumes": [],
                                "manual": True}
        return pid
    if project not in lib["projects"]:
        raise KeyError(f"нет проекта {project}")
    return project


def _volume_arg(lib, pid: str, volume) -> str | None:
    if volume in (None, "", "none", "null"):
        return None
    volume = str(volume)
    p = lib["projects"][pid]
    if volume.startswith("new:"):
        title = volume[4:].strip() or "Новый том"
        m = re.search(r"\d+(?:[.,]\d+)?", title)
        number = m.group(0).replace(",", ".") if m else None
        base = "v" + (number or slugify(title, 20) or "x")
        vid, n = base, 2
        while any(v["id"] == vid for v in p["volumes"]):
            vid, n = f"{base}-{n}", n + 1
        p["volumes"].append({"id": vid, "title": title if not title.isdigit() else f"Том {title}", "number": number})
        p["volumes"].sort(key=lambda v: _numkey(v.get("number")))
        return vid
    if not any(v["id"] == volume for v in p["volumes"]):
        raise KeyError(f"нет тома {volume} в проекте {pid}")
    return volume


def move(out_root: Path, chapters: list[str], project: str, volume=None) -> dict:
    with _LOCK:
        lib = load(out_root)
        pid = _project_arg(lib, project)
        vid = _volume_arg(lib, pid, volume)
        olds = {lib["chapters"][n]["project"] for n in chapters if n in lib["chapters"]}
        lib["projects"][pid].pop("merged_into", None)  # в проект снова переносят главы — он не дубль
        for name in chapters:
            c = lib["chapters"].get(name)
            if not c:
                raise KeyError(f"нет главы {name}")
            old = c["project"]
            c.update(project=pid, volume=vid, manual=True)
            # следующие главы этого тайтла пойдут в новый проект сами: ключ серии переезжает за главами
            key = c.get("series_key")
            if key and old != pid:
                if key not in lib["projects"][pid]["keys"]:
                    lib["projects"][pid]["keys"].append(key)
                left = [x for x in lib["chapters"].values() if x["project"] == old and x.get("series_key") == key]
                if not left and old in lib["projects"] and key in lib["projects"][old].get("keys", []):
                    lib["projects"][old]["keys"].remove(key)
        # автопроект, из которого перенесли все главы, — явно помеченный дубль (скрывается); ручные не трогаем
        for old in olds - {pid}:
            op = lib["projects"].get(old)
            if op and op.get("title_auto") and not op.get("manual") and \
                    not any(x["project"] == old for x in lib["chapters"].values()):
                op["merged_into"] = pid
        save(out_root, lib)
        return lib


def rename(out_root: Path, kind: str, ident: str, title: str, project: str | None = None) -> dict:
    title = (title or "").strip()
    if not title:
        raise ValueError("пустое название")
    with _LOCK:
        lib = load(out_root)
        if kind == "project":
            lib["projects"][ident].update(title=title, title_auto=False)
        elif kind == "volume":
            p = lib["projects"][project]
            v = next((v for v in p["volumes"] if v["id"] == ident), None)
            if not v:
                raise KeyError(f"нет тома {ident}")
            v["title"] = title
            m = re.search(r"\d+(?:[.,]\d+)?", title)
            if m:
                v["number"] = m.group(0).replace(",", ".")
                p["volumes"].sort(key=lambda x: _numkey(x.get("number")))
        elif kind == "chapter":
            lib["chapters"][ident].update(title=title, title_auto=False, manual=True)
        elif kind == "bundle":
            lib["bundles"][ident].update(title=title, updated_at=time.strftime("%Y-%m-%d %H:%M:%S"))
        else:
            raise ValueError(f"что переименовать: project|volume|chapter|bundle, а не {kind}")
        save(out_root, lib)
        return lib


def set_project(out_root: Path, project: str, title: str | None = None, url: str | None = None) -> dict:
    """Настройки проекта: название и ссылка на тайтл (нормализуется и сводится к тайтлу через parse_url)."""
    tu = None
    if url is not None and str(url).strip():
        from .sources import get_adapter, normalize_url
        u = normalize_url(str(url))
        a = get_adapter(u)
        if not a:
            raise ValueError(f"сайт не поддерживается: {u}")
        try:
            tu = (a.parse_url(u) or {}).get("title_url") or u
        except Exception:  # noqa: BLE001
            tu = title_url_from(u) or u
    with _LOCK:
        lib = load(out_root)
        if project not in lib["projects"]:
            raise KeyError(f"нет проекта {project}")
        p = lib["projects"][project]
        if title is not None and str(title).strip():
            p.update(title=str(title).strip(), title_auto=False)
        if url is not None:
            if tu:
                p.update(url=tu, url_auto=False)
            else:
                p.pop("url", None)  # пустое поле — ссылку забыть (только поле в library.json)
                p["url_auto"] = False
        save(out_root, lib)
        return p


def add_volume(out_root: Path, project: str, title: str) -> str:
    with _LOCK:
        lib = load(out_root)
        vid = _volume_arg(lib, project, "new:" + title)
        save(out_root, lib)
        return vid


def add_project(out_root: Path, title: str) -> str:
    with _LOCK:
        lib = load(out_root)
        pid = _project_arg(lib, "new:" + title)
        save(out_root, lib)
        return pid


def set_hidden(out_root: Path, chapter: str, hidden: bool) -> dict:
    with _LOCK:
        lib = load(out_root)
        c = lib["chapters"][chapter]
        c["hidden"] = bool(hidden)
        c["user_hidden" if hidden else "user_unhidden"] = True
        c.pop("user_unhidden" if hidden else "user_hidden", None)
        save(out_root, lib)
        return c


def chapter_sort_key(lib, name: str):
    c = lib["chapters"][name]
    p = lib["projects"].get(c["project"], {"volumes": []})
    vi = next((i for i, v in enumerate(p["volumes"]) if v["id"] == c.get("volume")), 10 ** 6)
    return (vi, _numkey(c.get("number")), natural_key(name))


def bundle_id(lib, pid: str, chapters: list[str]) -> str:
    nums = [lib["chapters"][n].get("number") or str(i + 1) for i, n in enumerate(chapters)]
    base = f"sb-{pid[:30]}-{nums[0]}-{nums[-1]}".replace(".", "_")
    base = re.sub(r"[^a-zA-Z0-9_-]+", "-", base)
    bid, n = base, 2
    while bid in lib["bundles"] and lib["bundles"][bid]["chapters"] != chapters:
        bid, n = f"{base}-{n}", n + 1
    return bid


def make_bundle(out_root: Path, chapters: list[str], title: str | None = None, volume: str | None = None) -> dict:
    """Склейка выбранных глав (порядок — по тому/номеру главы). -> запись склейки."""
    with _LOCK:
        lib = load(out_root)
        names = [n for n in dict.fromkeys(chapters) if n in lib["chapters"]]
        if len(names) < 2:
            raise ValueError("для склейки выберите минимум 2 главы")
        missing = [n for n in names if lib["chapters"][n].get("missing")]
        if missing:
            raise ValueError(f"нет папок: {', '.join(missing)}")
        projects = {lib["chapters"][n]["project"] for n in names}
        if len(projects) > 1:
            raise ValueError("склеивать можно главы одного проекта (перенесите их сначала в один проект)")
        names.sort(key=lambda n: chapter_sort_key(lib, n))
        pid = projects.pop()
        bid = bundle_id(lib, pid, names) if not volume else \
            re.sub(r"[^a-zA-Z0-9_-]+", "-", f"sb-{pid[:30]}-tom-{volume}".replace(".", "_"))
        nums = [lib["chapters"][n].get("number") for n in names]
        auto = f"{lib['projects'][pid]['title']}: " + (f"Том {volume}" if volume else
                                                       f"главы {nums[0]}–{nums[-1]}" if all(nums) else f"{len(names)} глав")
        warn = []
        try:
            fl = [float(x) for x in nums]
            gaps = [f"{a:g}→{b:g}" for a, b in zip(fl, fl[1:]) if b - a > 1.001]
            if gaps:
                warn.append("главы идут не подряд: " + ", ".join(gaps))
        except (TypeError, ValueError):
            pass
        rec = lib["bundles"].get(bid) or {"id": bid, "created_at": time.strftime("%Y-%m-%d %H:%M:%S")}
        rec.update(project=pid, chapters=names, title=title or (auto if volume else rec.get("title") or auto),
                   warnings=warn, updated_at=time.strftime("%Y-%m-%d %H:%M:%S"))
        if volume:
            rec["volume_bundle"] = str(volume)
        lib["bundles"][bid] = rec
        _ensure_bundle_nums(lib)
        save(out_root, lib)
        # Настройки печати склейки (отметки 👎, листы в тетради) лежат в папке сборки.
        # Раскладка сама пишет листы в _cache, папку под настройки нужно завести сразу.
        (Path(out_root) / bid).mkdir(parents=True, exist_ok=True)
        return rec


def collection_suggest(lib, chapters: list[str]) -> str:
    ps = [lib["projects"].get(lib["chapters"][n]["project"], {}).get("title") for n in chapters if n in lib["chapters"]]
    ps = [t for t in dict.fromkeys(ps) if t]
    return "Сборник: " + (" + ".join(ps[:3]) + (" и др." if len(ps) > 3 else "") if ps else f"{len(chapters)} глав")


def make_collection(out_root: Path, chapters: list[str], title: str | None = None) -> dict:
    """Сборник: равноправное объединение глав/страниц разных тайтлов в один упорядоченный массив (порядок - как задан).
    Становится отдельным проектом со своим именем; внутри без разделения по исходным проектам. Главы не переносятся."""
    with _LOCK:
        lib = load(out_root)
        names = [n for n in dict.fromkeys(chapters) if n in lib["chapters"]]
        if len(names) < 2:
            raise ValueError("для сборника выберите минимум 2 главы")
        missing = [n for n in names if lib["chapters"][n].get("missing")]
        if missing:
            raise ValueError(f"нет папок: {', '.join(missing)}")
        title = (title or "").strip() or collection_suggest(lib, names)
        pid = _project_arg(lib, "new:" + title)
        p = lib["projects"][pid]
        p.update(collection=True, manual=True)
        import hashlib as _h
        bid = "col-" + re.sub(r"[^a-zA-Z0-9_-]+", "-", pid[:30]) + "-" + _h.sha1("|".join(names).encode()).hexdigest()[:6]
        rec = {"id": bid, "created_at": time.strftime("%Y-%m-%d %H:%M:%S"), "project": pid, "chapters": names,
               "title": title, "collection": True, "warnings": [], "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
               "sources": [lib["chapters"][n]["project"] for n in names]}
        lib["bundles"][bid] = rec
        _ensure_bundle_nums(lib)
        save(out_root, lib)
        return rec


def bundle_cover_meta(lib, rec: dict) -> dict:
    """Плашка обложки склейки: «Том 17–20 · Гл. 142, 182» и т. п."""
    vols, nums = [], []
    for n in rec["chapters"]:
        c = lib["chapters"].get(n) or {}
        p = lib.get("projects", {}).get(c.get("project"), {"volumes": []})
        v = next((v for v in p["volumes"] if v["id"] == c.get("volume")), None)
        if v and v.get("number") and v["number"] not in vols:
            vols.append(v["number"])
        if c.get("number"):
            nums.append(c["number"])

    def span(xs):
        if not xs:
            return None
        if len(xs) == 1:
            return xs[0]
        try:
            fl = [float(x) for x in xs]
            if all(b - a <= 1.001 for a, b in zip(fl, fl[1:])):
                return f"{xs[0]}–{xs[-1]}"
        except ValueError:
            pass
        return ", ".join(xs) if len(xs) <= 4 else f"{xs[0]}–{xs[-1]}"
    p = lib["projects"][rec["project"]]
    if rec.get("volume_bundle"):  # склейка тома: обложка «Том N» без списка глав
        return {"volume": rec["volume_bundle"], "chapter": None, "series": p["title"]}
    meta = {"volume": span(vols), "chapter": span(nums)}
    if not p.get("title_auto") or p["title"]:
        meta["series"] = p["title"]
    return meta


_OUT_FOR_POSTERS: list = []  # out_root, известный tree() (ставит сервер)


def _poster_ver(pid: str):
    if not _OUT_FOR_POSTERS:
        return None
    f = poster_path(_OUT_FOR_POSTERS[0], pid)
    return int(f.stat().st_mtime) if f.is_file() else None


def tree(lib: dict, info_fn=None, show_hidden: bool = False) -> list[dict]:
    """Дерево для UI: проекты → тома (+ «без тома») → главы; склейки проекта отдельно."""
    out = []
    for pid, p in lib["projects"].items():
        shown = visible_names(lib)
        chs = [n for n, c in lib["chapters"].items() if c["project"] == pid and n in shown
               and (show_hidden or not c.get("hidden"))]
        hidden = [n for n, c in lib["chapters"].items() if c["project"] == pid and c.get("hidden")
                  and not c.get("missing")]
        chs.sort(key=lambda n: chapter_sort_key(lib, n))

        def node(n):
            c = lib["chapters"][n]
            d = {"name": n, "title": c["title"], "number": c.get("number"), "kind": c.get("kind"),
                 "hidden": c.get("hidden", False), "duplicate_of": c.get("duplicate_of")}
            if info_fn:
                d.update(info_fn(n))
            return d
        vols = [{"id": v["id"], "title": v["title"], "number": v.get("number"),
                 "source_project": v.get("source_project"), "url": v.get("url") or "",
                 "chapters": [node(n) for n in chs if lib["chapters"][n].get("volume") == v["id"]]}
                for v in p["volumes"]]
        loose = [node(n) for n in chs if not lib["chapters"][n].get("volume")]
        bundles = [dict(b, **(info_fn(b["id"]) if info_fn else {})) for b in lib["bundles"].values()
                   if b["project"] == pid]
        if (p.get("merged_into") or p.get("duplicate_of")) and not chs and not bundles and not hidden:
            continue  # скрываем только явно помеченные дубли (автопроект, слитый с другим); пустые проекты видны
        out.append({"id": pid, "title": p["title"], "site": p.get("site"), "url": p.get("url") or "",
                    "manual": bool(p.get("manual")), "created_at": p.get("created_at"),
                    "url_auto": p.get("url_auto", False), "last_update": p.get("last_update"), "meta": p.get("meta"),
                    "title_auto": p.get("title_auto", False), "collection": bool(p.get("collection")), "poster": _poster_ver(pid), "volumes": vols, "chapters": loose,
                    "bundles": bundles, "hidden_count": len(hidden), "count": len(chs),
                    "merged_from": p.get("merged_from"), "merged_at": p.get("merged_at"),
                    "folder": p.get("folder") if p.get("folder") in lib.get("folders", {}) else None})
    out.sort(key=lambda x: x["title"].lower())
    return out


def build_bundle_rec(rec: dict, input_root: Path, out_root: Path, opts=None, log=print, progress=None,
                     lib_root: Path | None = None, reuse_from: Path | None = None,
                     replace_dir: Path | None = None) -> dict:
    """Собрать склейку (запись library.bundles) общей раскладкой. -> manifest."""
    from .layout import build_bundle
    # библиотека лежит рядом с основным out (print_out/library.json), а не рядом с кэшем раскладки
    # (_cache/<склейка>/<key>) - иначе пустая библиотека и KeyError по главе склейки
    lib = load(lib_root or out_root)
    labels = []
    for n in rec["chapters"]:
        c = lib["chapters"].get(n, {})
        labels.append(f"гл.{c['number']}" if c.get("number") else (c.get("title") or n))
    return build_bundle([Path(input_root) / n for n in rec["chapters"]], out_root, rec["id"], opts, log=log,
                        progress=progress, chapter_labels=labels, cover_meta=bundle_cover_meta(lib, rec),
                        extra_pages=bundle_extra_pages(lib_root or out_root, rec),
                        chapter_covers=bundle_chapter_covers(lib_root or out_root, input_root, rec),
                        extra_manifest={"bundle_title": rec.get("title"), "project": rec["project"],
                                        "volume_bundle": rec.get("volume_bundle")},
                        reuse_from=reuse_from, replace_dir=replace_dir)


def volume_bundles(out_root: Path, chapter_names: list[str], input_root: Path, opts=None, log=print,
                   progress=None) -> list[dict]:
    """После скачивания тома(ов): по каждому тому, где ≥2 глав, — склейка «Том N» и её сборка."""
    lib = load(out_root)
    groups: dict = {}
    for n in chapter_names:
        c = lib["chapters"].get(n)
        if not c:
            continue
        p = lib["projects"].get(c["project"], {"volumes": []})
        v = next((v for v in p["volumes"] if v["id"] == c.get("volume")), None)
        if v:
            groups.setdefault((c["project"], v.get("number") or v["title"]), []).append(n)
    out = []
    for (_pid, vol), names in groups.items():
        if len(names) < 2:
            continue
        rec = make_bundle(out_root, names, volume=str(vol))
        log(f"склейка тома {vol}: {len(names)} гл. -> {rec['id']}")
        man = build_bundle_rec(rec, input_root, out_root, opts, log=log, progress=progress)
        out.append({"id": rec["id"], "title": rec["title"], "chapters": rec["chapters"], "sheets": man["sheets"],
                    "problems": man["problems"], "pdf": str(Path(out_root) / rec["id"] / man["pdf"]),
                    "cover": str(Path(out_root) / rec["id"] / (man.get("cover") or {}).get("path", "")) if man.get("cover") else None})
    return out


# ---------- объединение проектов ----------
def src_owner(c: dict) -> str:
    """Исходный проект главы (до объединения проектов)."""
    return (c.get("merge_prev") or {}).get("project") or c["project"]


def src_volume(c: dict):
    return (c["merge_prev"] or {}).get("volume") if c.get("merge_prev") else c.get("volume")


def src_volumes(lib: dict, pid: str) -> list:
    """Тома исходного проекта: у итогового проекта, который сам был среди объединённых, — сохранённые."""
    p = lib["projects"][pid]
    if pid in (p.get("merged_from") or []):
        return p.setdefault("merge_backup", {}).setdefault("volumes", [])
    return p["volumes"]


def merge_plan(lib: dict, pids: list[str], target: str) -> dict:
    pids = list(dict.fromkeys(pids))
    if len(pids) < 2:
        raise ValueError("выберите минимум 2 проекта")
    for pid in pids:
        p = lib["projects"].get(pid)
        if not p:
            raise KeyError(f"нет проекта {pid}")
        if p.get("merged_into"):
            raise ValueError(f"«{p['title']}» уже объединён")
        if p.get("merged_from"):
            raise ValueError(f"«{p['title']}» уже итог объединения — сначала «Разъединить»")
    if not target.startswith("new:") and target not in pids:
        raise ValueError("итоговый проект — новый или один из выбранных")
    vols = []
    for pid in pids:
        p = lib["projects"][pid]
        shown = visible_names(lib)
        chs = sorted([n for n, c in lib["chapters"].items() if c["project"] == pid and n in shown],
                     key=lambda n: chapter_sort_key(lib, n))
        vols.append({"id": "m-" + pid, "project": pid, "title": p["title"], "url": p.get("url") or "",
                     "chapters": [{"name": n, "title": lib["chapters"][n]["title"]} for n in chs],
                     "bundles": [b for b, r in lib["bundles"].items() if r["project"] == pid]})
    return {"target": target, "volumes": vols}


def merge_projects(out_root: Path, pids: list[str], target: str, title: str | None = None) -> dict:
    """Каждый проект -> том итогового проекта (название тома = название проекта), его главы -> главы тома.
    Исходники не удаляются: merged_into (скрыты), ссылки/ключи остаются у них — новые главы по ссылке
    попадают в нужный том итогового. Откат — unmerge_projects."""
    with _LOCK:
        lib = load(out_root)
        pl = merge_plan(lib, pids, target)
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        if target.startswith("new:"):
            tid = _project_arg(lib, "new:" + (title or target[4:]).strip())
            lib["projects"][tid]["created_by_merge"] = True
            f0 = lib["projects"][pids[0]].get("folder")
            if f0:
                lib["projects"][tid]["folder"] = f0  # новый объединённый проект — в папку первого исходного
        else:
            tid = target
        T = lib["projects"][tid]
        T["merge_backup"] = {"volumes": T.get("volumes") or [], "title": T["title"], "title_auto": T.get("title_auto")}
        if title and title.strip():
            T["title"], T["title_auto"] = title.strip(), False
        T["volumes"] = [{"id": v["id"], "title": v["title"], "number": None, "source_project": v["project"],
                         "url": v["url"]} for v in pl["volumes"]]
        T["merged_from"] = [v["project"] for v in pl["volumes"]]
        T["merged_at"] = now
        for v in pl["volumes"]:
            src = v["project"]
            for n, c in lib["chapters"].items():
                if c["project"] == src:
                    c["merge_prev"] = {"project": src, "volume": c.get("volume")}
                    c["project"], c["volume"] = tid, v["id"]
            for b, r in lib["bundles"].items():
                if r["project"] == src:
                    r["merge_prev"] = {"project": src}
                    r["project"] = tid
            if src != tid:
                lib["projects"][src]["merged_into"] = tid
        save(out_root, lib)
        return {"ok": True, "project": tid, "title": T["title"], "volumes": [v["title"] for v in T["volumes"]]}


def unmerge_projects(out_root: Path, tid: str) -> dict:
    with _LOCK:
        lib = load(out_root)
        T = lib["projects"].get(tid)
        if not T or not T.get("merged_from"):
            raise ValueError("это не объединённый проект")
        for c in lib["chapters"].values():
            mp = c.get("merge_prev")
            if c["project"] == tid and mp:
                c["project"], c["volume"] = mp["project"], mp.get("volume")
                del c["merge_prev"]
        for r in lib["bundles"].values():
            mp = r.get("merge_prev")
            if r["project"] == tid and mp:
                r["project"] = mp["project"]
                del r["merge_prev"]
        srcs = T.pop("merged_from")
        for s in srcs:
            if s != tid and s in lib["projects"]:
                lib["projects"][s].pop("merged_into", None)
        bk = T.pop("merge_backup", {})
        T["volumes"] = bk.get("volumes") or []
        if tid in srcs:
            T["title"], T["title_auto"] = bk.get("title", T["title"]), bk.get("title_auto", T.get("title_auto"))
        T.pop("merged_at", None)
        if T.get("created_by_merge") and not any(c["project"] == tid for c in lib["chapters"].values()):
            T["merged_into"] = srcs[0]  # пустой проект от объединения прячем (не удаляем)
            T["unmerged"] = True
        save(out_root, lib)
        return {"ok": True, "projects": srcs}


# ---------- пользовательские папки проектов ----------
def folders_view(lib: dict) -> list:
    return sorted(lib.get("folders", {}).values(), key=lambda f: (f.get("order", 0), f["title"].lower()))


def _fparent_ok(fs: dict, fid: str, parent) -> bool:
    while parent:
        if parent == fid:
            return False
        parent = (fs.get(parent) or {}).get("parent")
    return True


def folder_op(out_root: Path, op: str, body: dict) -> dict:
    """op: create {title,parent} | rename {id,title} | delete {id,confirm} | move {projects,folder} | parent {id,parent}."""
    with _LOCK:
        lib = load(out_root)
        fs = lib.setdefault("folders", {})
        res = {"ok": True}
        if op == "create":
            t = str(body.get("title") or "").strip()
            if not t:
                raise ValueError("пустое название")
            parent = body.get("parent") or None
            if parent and parent not in fs:
                raise KeyError("нет папки-родителя")
            # t303: защита от дубля (двойной клик / Enter+клик / повторный запрос): та же папка с тем же названием
            # (без учёта регистра) в том же родителе - не создаём вторую, отдаём существующую
            for _k, _f in fs.items():
                if (_f.get("parent") or None) == parent and str(_f.get("title") or "").strip().casefold() == t.casefold():
                    res["id"], res["existing"] = _k, True
                    return res
            base = "f-" + (slugify(t, 30) or "folder")
            fid, n = base, 2
            while fid in fs:
                fid, n = f"{base}-{n}", n + 1
            fs[fid] = {"id": fid, "title": t, "parent": parent, "order": len(fs),
                       "created_at": time.strftime("%Y-%m-%d %H:%M:%S")}
            res["id"] = fid
        elif op == "rename":
            t = str(body.get("title") or "").strip()
            if not t:
                raise ValueError("пустое название")
            fs[body["id"]]["title"] = t
        elif op == "parent":
            fid, parent = body["id"], body.get("parent") or None
            if parent and (parent not in fs or not _fparent_ok(fs, fid, parent)):
                raise ValueError("нельзя вложить папку саму в себя")
            fs[fid]["parent"] = parent
        elif op == "delete":
            fid = body["id"]
            f = fs[fid]
            projs = [pid for pid, p in lib["projects"].items() if p.get("folder") == fid]
            subs = [k for k, x in fs.items() if x.get("parent") == fid]
            if (projs or subs) and body.get("confirm") is not True:
                return {"ok": False, "need_confirm": True, "projects": len(projs), "folders": len(subs)}
            for pid in projs:  # проекты не удаляются — уходят на уровень выше (в корень, если папка верхняя)
                lib["projects"][pid]["folder"] = f.get("parent")
                if not f.get("parent"):
                    lib["projects"][pid].pop("folder", None)
            for k in subs:
                fs[k]["parent"] = f.get("parent")
            del fs[fid]
            res.update(projects=len(projs), folders=len(subs))
        elif op == "move":
            folder = body.get("folder") or None
            if folder and folder not in fs:
                raise KeyError("нет папки")
            n = 0
            for pid in body.get("projects") or []:
                p = lib["projects"].get(pid)
                if not p:
                    continue
                if folder:
                    p["folder"] = folder
                else:
                    p.pop("folder", None)
                n += 1
            res["moved"] = n
        else:
            raise ValueError("неизвестная операция")
        save(out_root, lib)
        return res


# Устойчивая запись подменяет save/load ниже. Тела выше не трогаем: их же меняет ускорение библиотеки.
_BLOCKED: set[str] = set()
_WARN = {"text": "", "path": ""}


def last_warning() -> str:
    return _WARN["text"]


def _load_resilient(out_root: Path) -> dict:
    p = lib_path(out_root)
    if not p.is_file():
        _BLOCKED.discard(str(p))
        if _WARN["path"] == str(p):
            _WARN.update(text="", path="")
        return _empty()
    from .jsonstore import read_resilient
    data, warn, blocked = read_resilient(p)
    if blocked:
        _BLOCKED.add(str(p))
    else:
        _BLOCKED.discard(str(p))
    if warn:
        _WARN.update(text=warn, path=str(p))
    elif _WARN["path"] == str(p):
        _WARN.update(text="", path="")
    if not isinstance(data, dict):
        _BLOCKED.add(str(p))
        _WARN.update(text=f"Файл {p.name} не похож на библиотеку. Не перезаписываю.", path=str(p))
        data = _empty()
    for key, value in _empty().items():
        data.setdefault(key, value)
    _ensure_bundle_nums(data)
    return data


def _save_resilient(out_root: Path, lib: dict) -> None:
    from .jsonstore import write_json
    p = lib_path(out_root)
    if str(p) in _BLOCKED:
        return
    clean = {key: value for key, value in lib.items() if not str(key).startswith("_")}
    write_json(p, clean, backups=True)


load = _load_resilient
save = _save_resilient
