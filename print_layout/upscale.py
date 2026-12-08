"""t306/t320: постобработка страниц (Real-ESRGAN ncnn-vulkan + «доводка») -> downloads_up/<вариант>/<глава>/.

Режимы главы: off «Без обработки» | up15 «Апскейл 1,5x» (движок x2 -> Lanczos до factor) | up2f «Апскейл 2x + доводка»
(движок x2 без уменьшения, потом доводка) | fin «Только доводка» (оригинальный размер, без движка).
Доводка: градации серого, уровни (чёрная точка / белая точка / гамма) и нерезкая маска; сила задаётся двумя пресетами
(tone - тени, sharp - резкость), по умолчанию «мягко».
Оригиналы в downloads/<глава>/ НЕ меняются. Результат каждого варианта (режим + сила) лежит в своей подпапке
downloads_up/<вариант>/<глава>/ под теми же именами файлов (так .excluded.json, ключи кеша и подписи в UI остаются
прежними; родитель страницы по-прежнему называется как глава). Состояние главы - downloads_up/<глава>/.upscale.json
(выбранный режим + кеш каждого варианта). layout.list_pages подставляет страницы варианта вместо оригиналов, только
если режим выбран и вариант обработан целиком. Старое состояние t306 (enabled + файлы прямо в downloads_up/<глава>)
переносится в вариант up15 (migrate). Модуль самодостаточен: из layout импортирует лениво, чтобы не было циклов."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

STATE_FILE = ".upscale.json"
UP_ROOT: list = []  # [Path] - заполняется сервером (downloads_up рядом с downloads); пусто = апскейл не подключён

DEFAULTS = {
    "exe": r"D:\Tools\upscale\resrgan\realesrgan-ncnn-vulkan.exe",
    "models": r"D:\Tools\upscale\resrgan\models",
    "model": "realesr-animevideov3-x2",
    "factor": 1.5,       # потолок масштаба для up15 (движок делает x2, потом Lanczos до min(factor, порог dpi))
    "max_width": 1600,   # устарело (t413): порог пропуска — min_dpi на листе; поле читается, но не используется
    "min_dpi": 400,      # апскейл, если фактический dpi страницы на листе ниже этого (развороты тоже)
    "tile": 0,           # -t для realesrgan-ncnn-vulkan; 0 = авто под ~6 ГБ VRAM (GTX 1060). В облаке 0 = тайл сервера
    "quality": 95,       # JPEG/WEBP
    "chunk": 8,          # страниц за один запуск движка (модель грузится заново на каждый запуск)
    "autosplit": 0,      # t353: 1 = после обработки автоматически делить широкие страницы (разворота); 0 = выключено (по умолчанию)
    "backend": "local",  # local — ncnn на этой машине; cloud — Modal L4 (manga-upscale-api), локальный exe не вызывается
    "cloud_model": "MangaJaNai-2x",  # модель облака; локальное поле model при переключении не затирается
}
NATIVE_SCALE = 2
MODES = ("off", "up15", "up2f", "fin")
ENGINE_MODES = ("up15", "up2f")
FINISH_MODES = ("up2f", "fin")
MODE_NAMES = {"off": "Без обработки", "up15": "Апскейл 1,5x", "up2f": "Апскейл 2x + доводка", "fin": "Только доводка"}
# доводка: чёрная/белая точка и гамма (>1 осветляет полутона); «сильно» = параметры теста t316 (14/244, без гаммы)
TONES = {"soft": {"black": 3, "white": 246, "gamma": 1.12},
         "mid": {"black": 8, "white": 245, "gamma": 1.06},
         "strong": {"black": 14, "white": 244, "gamma": 1.0}}
# резкость: нерезкая маска, радиус 1,0, порог 3, сила в процентах («сильно» = 60 как в t316)
SHARPS = {"off": None,
          "soft": {"radius": 1.0, "percent": 30, "threshold": 3},
          "mid": {"radius": 1.0, "percent": 45, "threshold": 3},
          "strong": {"radius": 1.0, "percent": 60, "threshold": 3}}
DEF_TONE, DEF_SHARP = "soft", "soft"
_IMG_EXT = (".jpg", ".jpeg", ".png", ".webp", ".avif")
_LK = threading.RLock()
# Один процесс realesrgan на видеокарту. Вторая сборка может идти на процессоре,
# но второй запуск движка ждёт, пока этот не закончится.
ENGINE_LOCK = threading.Lock()
_CFG_CACHE: dict = {}
_ST_CACHE: dict = {}


SRC_ROOT: list = []  # [Path] - downloads (оригиналы)


def set_root(p, src=None) -> None:
    UP_ROOT[:] = [Path(p)]
    SRC_ROOT[:] = [Path(src)] if src else []
    try:
        migrate()  # t320: состояние t306 -> вариант up15 (включённая глава = «Апскейл 1,5x»)
    except Exception:  # noqa: BLE001
        pass


def orig_dir(d) -> Path:
    """Папка-оригинал для папки из downloads_up (.excluded.json, .source.json лежат только у оригинала)."""
    d = Path(d)
    if UP_ROOT and SRC_ROOT and (d.parent == UP_ROOT[0] or d.parent.parent == UP_ROOT[0]):
        return SRC_ROOT[0] / d.name
    return d


def root() -> Path | None:
    return UP_ROOT[0] if UP_ROOT else None


def _cfg_path() -> Path:
    return Path(__file__).parent / "config.json"


def cfg() -> dict:
    """Настройки из config.json["upscale"] поверх DEFAULTS (кеш по mtime)."""
    p = _cfg_path()
    try:
        s = p.stat()
        key = (s.st_mtime_ns, s.st_size)
    except OSError:
        key = None
    hit = _CFG_CACHE.get("v")
    if hit and hit[0] == key:
        return dict(hit[1])
    raw = {}
    if key is not None:
        try:
            raw = json.loads(p.read_text(encoding="utf-8-sig")).get("upscale") or {}
        except Exception:  # noqa: BLE001
            raw = {}
    c = dict(DEFAULTS)
    for k, v in raw.items():
        if k in DEFAULTS and v not in (None, ""):
            c[k] = v
    try:
        c["factor"] = min(2.0, max(1.0, float(c["factor"])))
    except (TypeError, ValueError):
        c["factor"] = DEFAULTS["factor"]
    c["autosplit"] = 1 if str(c.get("autosplit")).strip().lower() in ("1", "true", "on", "yes") else 0
    c["backend"] = "cloud" if str(c.get("backend") or "local").strip().lower() in ("cloud", "modal") else "local"
    c["cloud_model"] = str(c.get("cloud_model") or "MangaJaNai-2x").strip() or "MangaJaNai-2x"
    for k, lo, hi in (("max_width", 100, 20000), ("quality", 50, 100), ("chunk", 1, 64),
                      ("min_dpi", 72, 600), ("tile", 0, 1024)):
        try:
            c[k] = min(hi, max(lo, int(c[k])))
        except (TypeError, ValueError):
            c[k] = DEFAULTS[k]
    _CFG_CACHE["v"] = (key, c)
    return dict(c)


def save_settings(values: dict) -> dict:
    """Записать настройки в config.json["upscale"] (остальные разделы файла не трогаем). Возвращает итоговые."""
    p = _cfg_path()
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
        except ValueError:
            raise ValueError("config.json повреждён — не перезаписываю")
        if not isinstance(data, dict):
            raise ValueError("config.json повреждён — не перезаписываю")
    else:
        data = {}
    cur = dict(data.get("upscale") or {})
    for k, v in (values or {}).items():
        if k not in DEFAULTS:
            continue
        if k in ("exe", "models", "model"):
            v = str(v).strip()
            if not v:
                cur.pop(k, None)
                continue
        elif k == "backend":
            v = str(v).strip().lower()
            if v in ("cloud", "modal"):
                v = "cloud"
            elif v in ("local", "ncnn"):
                v = "local"
            else:
                raise ValueError("Способ апскейла: local (эта машина) или cloud (Modal)")
        elif k == "cloud_model":
            v = str(v).strip()
            if not v:
                cur.pop(k, None)
                continue
            from .cloud_upscale import canonical_model
            v, _scale = canonical_model(v)
        elif k == "autosplit":
            v = 1 if (v is True or str(v).strip().lower() in ("1", "true", "on", "yes")) else 0
        elif k == "factor":
            v = float(v)
            if not 1.0 <= v <= 2.0:
                raise ValueError("Масштаб должен быть от 1,0 до 2,0")
        elif k == "min_dpi":
            v = int(v)
            if not 72 <= v <= 600:
                raise ValueError("Порог dpi должен быть от 72 до 600")
        elif k == "tile":
            v = int(v)
            if not 0 <= v <= 1024:
                raise ValueError("Тайл GPU должен быть от 0 (авто) до 1024")
        else:
            v = int(v)
        cur[k] = v
    data["upscale"] = cur
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)
    _CFG_CACHE.clear()
    try:
        from .fscache import invalidate
        invalidate(p)
    except Exception:  # noqa: BLE001
        pass
    return cfg()


# ---------------------------------------------------------------- выбор режима и варианты
def norm_mode(m, default: str = "off") -> str:
    m = str(m or "").strip()
    return m if m in MODES else default


def norm_tone(t) -> str:
    t = str(t or "").strip()
    return t if t in TONES else DEF_TONE


def norm_sharp(s) -> str:
    s = str(s or "").strip()
    return s if s in SHARPS else DEF_SHARP


def norm_levels(v) -> str:
    """both — уровни и резкость (как раньше, если поля нет). sharp — только резкость."""
    s = str(v or "").strip().lower()
    if s in ("sharp", "sharp_only", "only_sharp"):
        return "sharp"
    return "both"


def levels_on(v) -> bool:
    return norm_levels(v) != "sharp"


def chapter_levels(chapter: str) -> str:
    return norm_levels(load_state(chapter).get("levels"))


def vkey(mode: str, tone: str = DEF_TONE, sharp: str = DEF_SHARP, levels: str = "both") -> str | None:
    """Имя варианта = подпапка downloads_up. None - без обработки.

    «уровни + резкость» оставляет прежнее имя (fin_soft_soft). «только резкость» добавляет _sharp,
    чтобы старый кеш не подставился.
    """
    if mode == "up15":
        return "up15"
    if mode in FINISH_MODES:
        base = f"{mode}_{norm_tone(tone)}_{norm_sharp(sharp)}"
        return base if levels_on(levels) else base + "_sharp"
    return None


def finish_sig(tone: str, sharp: str, levels: str = "both") -> str:
    payload = [TONES[norm_tone(tone)], SHARPS[norm_sharp(sharp)]]
    if not levels_on(levels):
        payload.append({"levels": "sharp"})
    return json.dumps(payload, sort_keys=True)


def backend_of(c: dict | None = None) -> str:
    """local — ncnn на этой машине; cloud — Modal. Пустое и неизвестное значение = local."""
    c = c or {}
    return "cloud" if str(c.get("backend") or "local").strip().lower() in ("cloud", "modal") else "local"


def _cloud_identity(c: dict) -> tuple[str, int]:
    from .cloud_upscale import canonical_model
    return canonical_model(c.get("cloud_model") or "MangaJaNai-2x")


def cfg_fp(c: dict | None = None, mode: str = "up15", tone: str = DEF_TONE, sharp: str = DEF_SHARP,
           levels: str = "both") -> str:
    """Отпечаток настроек варианта. t413: вместо max_width — min_dpi (старый кеш с пропуском по ширине сбрасывается).

    Локальный отпечаток не меняется от появления поля backend. Облако — отдельная строка,
    чтобы кеш ncnn не подставился вместо L4 и наоборот.
    """
    c = c or cfg()
    md = int(c.get("min_dpi") or DEFAULTS["min_dpi"])
    if mode == "fin":
        s = f"fin|{c['quality']}|{finish_sig(tone, sharp, levels)}"
    elif backend_of(c) == "cloud":
        name, scale = _cloud_identity(c)
        if mode == "up2f":
            s = f"cloud|{name}|{scale}|2.0|{md}|{c['quality']}|up2f|{finish_sig(tone, sharp, levels)}"
        else:
            s = f"cloud|{name}|{scale}|{c['factor']}|{md}|{c['quality']}"
    elif mode == "up2f":
        s = f"{c['model']}|2.0|{md}|{c['quality']}|{NATIVE_SCALE}|up2f|{finish_sig(tone, sharp, levels)}"
    else:
        s = f"{c['model']}|{c['factor']}|{md}|{c['quality']}|{NATIVE_SCALE}"
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:8]


def engine_problem(c: dict | None = None) -> str | None:
    """None - движок на месте; иначе текст, что не найдено. Облако не требует локальный exe."""
    c = c or cfg()
    if backend_of(c) == "cloud":
        from .cloud_upscale import cloud_problem
        try:
            _cloud_identity(c)
        except ValueError as e:
            return str(e)
        return cloud_problem()
    if not Path(c["exe"]).is_file():
        return f"не найден движок: {c['exe']}"
    m = Path(c["models"])
    for ext in (".param", ".bin"):
        if not (m / (c["model"] + ext)).is_file():
            return f"не найдена модель: {m / (c['model'] + ext)}"
    return None


def mode_problem(mode: str, c: dict | None = None) -> str | None:
    """Проблема для режима: движок нужен только апскейлу; «Только доводка» работает без него."""
    return engine_problem(c) if mode in ENGINE_MODES else None


# ---------------------------------------------------------------- состояние главы
def state_path(chapter: str) -> Path | None:
    r = root()
    return (r / chapter / STATE_FILE) if r else None


def load_state(chapter: str) -> dict:
    p = state_path(chapter)
    if p is None:
        return {}
    try:
        s = p.stat()
    except OSError:
        return {}
    key = (s.st_mtime_ns, s.st_size)
    hit = _ST_CACHE.get(str(p))
    if hit and hit[0] == key:
        return hit[1]
    try:
        d = json.loads(p.read_text(encoding="utf-8-sig"))
        if not isinstance(d, dict):
            d = {}
    except Exception:  # noqa: BLE001
        d = {}
    _ST_CACHE[str(p)] = (key, d)
    return d


def _write_state(chapter: str, st: dict) -> None:
    p = state_path(chapter)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(STATE_FILE + ".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)
    _ST_CACHE.pop(str(p), None)


def _copy(st: dict) -> dict:
    return json.loads(json.dumps(st))


def selection(chapter: str) -> tuple:
    """(режим, тени, резкость) главы. Старое состояние t306: enabled -> up15."""
    st = load_state(chapter)
    mode = st.get("mode")
    if mode not in MODES:
        mode = "up15" if st.get("enabled") else "off"
    return mode, norm_tone(st.get("tone")), norm_sharp(st.get("sharp"))


def is_enabled(chapter: str) -> bool:
    return selection(chapter)[0] != "off"


def vstate(chapter: str, key: str | None = None) -> dict:
    """Состояние варианта (по умолчанию - выбранного): done, cfg_fp, pages, updated, ..."""
    if key is None:
        mode, tone, sharp = selection(chapter)
        key = vkey(mode, tone, sharp, chapter_levels(chapter))
    return dict((load_state(chapter).get("variants") or {}).get(key) or {}) if key else {}


def set_mode(chapter: str, mode: str, tone: str | None = None, sharp: str | None = None,
             levels: str | None = None) -> dict:
    mode = norm_mode(mode)
    with _LK:
        st = _copy(load_state(chapter))
        m0, t0, s0 = selection(chapter)
        if m0 != "off":
            st["last_mode"] = m0
        st["mode"] = mode
        st["enabled"] = mode != "off"
        st["tone"] = norm_tone(tone) if tone else t0
        st["sharp"] = norm_sharp(sharp) if sharp else s0
        if levels is not None:
            st["levels"] = norm_levels(levels)
        st.setdefault("variants", {})
        st.pop("error", None) if mode == "off" else None
        _write_state(chapter, st)
        return st


def set_enabled(chapter: str, on: bool) -> dict:
    """Совместимость с t306: тумблер вкл/выкл = последний выбранный режим (по умолчанию «Апскейл 1,5x») / «Без обработки»."""
    st = load_state(chapter)
    m = norm_mode(st.get("last_mode"), "up15")
    if m == "off":
        m = "up15"
    cur = selection(chapter)[0]
    return set_mode(chapter, (cur if cur != "off" else m) if on else "off")


def set_error(chapter: str, msg: str) -> None:
    with _LK:
        st = _copy(load_state(chapter))
        st["error"] = msg
        _write_state(chapter, st)


def current_fp(chapter: str) -> str:
    mode, tone, sharp = selection(chapter)
    return cfg_fp(None, mode, tone, sharp, chapter_levels(chapter))


def is_ready(chapter: str) -> bool:
    """Вариант выбранного режима обработан целиком с текущими настройками (подставлять можно)."""
    mode, tone, sharp = selection(chapter)
    if mode == "off":
        return False
    v = vstate(chapter)
    return bool(v.get("done") and v.get("cfg_fp") == cfg_fp(None, mode, tone, sharp, chapter_levels(chapter)))


def is_active(chapter: str) -> bool:
    """Страницы главы подменяются: режим выбран, вариант обработан целиком, настройки те же."""
    return is_ready(chapter)


def vdir(chapter: str, key: str) -> Path:
    return root() / key / chapter


def pop_page_entries(chapter: str, name: str) -> dict:
    """t321: убрать запись страницы из состояния всех вариантов главы (страницу удалили из главы).
    -> {ключ варианта: запись} (нужна, чтобы при возврате страницы кеш снова подошёл)."""
    with _LK:
        st = _copy(load_state(chapter))
        got = {}
        for vk, vs in (st.get("variants") or {}).items():
            e = (vs.get("pages") or {}).pop(name, None) if isinstance(vs, dict) else None
            if e is not None:
                got[vk] = e
        if got:
            _write_state(chapter, st)
        return got


def put_page_entries(chapter: str, name: str, entries: dict) -> None:
    """t321: вернуть записи страницы в состояние вариантов (после восстановления из _deleted)."""
    if not entries:
        return
    with _LK:
        st = _copy(load_state(chapter))
        ok = False
        for vk, e in entries.items():
            vs = (st.get("variants") or {}).get(vk)
            if isinstance(vs, dict):
                vs.setdefault("pages", {})[name] = e
                ok = True
        if ok:
            _write_state(chapter, st)


def substitute(chapter_dir, files: list, pipe_on=None) -> list:
    """layout.list_pages: заменить оригиналы обработанными копиями (если есть и исходник не менялся).

    pipe_on=True — конвейер уже включён, подмены нет. False — вызывающий уже знает, что конвейер
    выключен, и config.json второй раз не читается. None — проверить здесь.
    """
    if pipe_on is True:
        return files
    if pipe_on is None:
        try:
            from .pipeline import is_active as _pipe_on
            if _pipe_on():  # t449: не подставлять старые up15/up2f в новый конвейер
                return files
        except Exception:
            pass
    r = root()
    if r is None or not files:
        return files
    d = Path(chapter_dir)
    if d.parent == r or d.parent.parent == r or not is_active(d.name):
        return files
    mode, tone, sharp = selection(d.name)
    key = vkey(mode, tone, sharp, chapter_levels(d.name))
    pages = vstate(d.name).get("pages") or {}
    out = []
    for p in files:
        e = pages.get(p.name)
        q = r / key / d.name / p.name
        try:
            if e and e.get("up") and q.is_file():
                s = p.stat()
                if e.get("src_size") == s.st_size and e.get("src_mtime") == s.st_mtime_ns:
                    out.append(q)
                    continue
        except OSError:
            pass
        out.append(p)
    return out


def fingerprint(chapter: str) -> str:
    """Для ключа сборки: пусто, если страницы не подменяются. Включает режим и силу доводки."""
    try:
        from .pipeline import is_active as _pipe_on, fingerprint as _pipe_fp
        if _pipe_on():
            return "pipe:" + _pipe_fp()
    except Exception:
        pass
    if root() is None or not is_active(chapter):
        return ""
    mode, tone, sharp = selection(chapter)
    v = vstate(chapter)
    if mode == "up15":
        return f"{v.get('cfg_fp')}:{v.get('updated')}"
    return f"{vkey(mode, tone, sharp, chapter_levels(chapter))}:{v.get('cfg_fp')}:{v.get('updated')}"


def pages_fp(pages) -> str:
    """Отпечаток обработки по списку страниц сборки (для manifest): по папкам downloads_up/<вариант>/<глава>."""
    r = root()
    if r is None:
        return ""
    names = sorted({Path(p).parent.name for p in pages if Path(p).parent.parent.parent == r})
    return "|".join(f"{n}={fingerprint(n)}" for n in names) if names else ""


def status(chapter: str, src_dir) -> dict:
    """Сводка по главе для UI."""
    st = load_state(chapter)
    c = cfg()
    mode, tone, sharp = selection(chapter)
    lv = chapter_levels(chapter)
    v = vstate(chapter)
    pages = v.get("pages") or {}
    total = 0
    try:
        from .layout import IMAGE_EXT
        total = sum(1 for p in Path(src_dir).iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXT)
    except OSError:
        pass
    up = sum(1 for e in pages.values() if e.get("up"))
    skipped = sum(1 for e in pages.values() if e.get("skip"))
    key = vkey(mode, tone, sharp, lv)
    ready = is_ready(chapter)
    other = sorted(k for k, x in (st.get("variants") or {}).items() if x.get("done") and k != key)
    mismatch = mode != "off" and not ready and bool(other)
    skip_reasons: dict = {}
    page_errors = []
    for name, e in pages.items():
        if not isinstance(e, dict):
            continue
        if e.get("skip") == "error":
            page_errors.append({"file": name, "error": e.get("error") or "ошибка движка"})
        elif e.get("skip"):
            skip_reasons[e["skip"]] = skip_reasons.get(e["skip"], 0) + 1
    warnings = []
    if mismatch:
        warnings.append("апскейл не в выбранном режиме")
    nerr = int(v.get("errors") or 0) or len(page_errors)
    err = st.get("error")
    if nerr and not err:
        err = f"ошибка движка: {nerr} стр."
        if page_errors:
            err += " — " + "; ".join(f"{x['file']}: {x['error']}" for x in page_errors[:3])
    if nerr:
        warnings.append(err)
    return {"chapter": chapter, "enabled": mode != "off", "mode": mode, "tone": tone, "sharp": sharp,
            "levels": lv, "variant": key,
            "done": bool(v.get("done")), "fresh": bool(key) and v.get("cfg_fp") == cfg_fp(c, mode, tone, sharp, lv),
            "active": is_active(chapter), "ready": ready, "total": total, "upscaled": up, "skipped": skipped,
            "errors": int(v.get("errors") or 0), "factor": v.get("factor"), "model": v.get("model"),
            "updated": v.get("updated"), "seconds": v.get("seconds"), "error": err,
            "variants": sorted(k for k, x in (st.get("variants") or {}).items() if x.get("done")),
            "mode_mismatch": mismatch, "other_variants": other, "skip_reasons": skip_reasons,
            "page_errors": page_errors[:20], "warnings": warnings, "min_dpi": c.get("min_dpi")}


def migrate() -> list:
    """t320: состояние t306 (enabled + страницы прямо в downloads_up/<глава>) -> вариант up15 в downloads_up/up15/<глава>.
    Включённая глава становится «Апскейл 1,5x». Файлы переносятся (os.replace в пределах диска), ничего не удаляется."""
    r = root()
    done: list = []
    if r is None or not r.is_dir():
        return done
    legacy = ("done", "cfg_fp", "model", "factor", "max_width", "pages", "errors", "updated", "seconds", "source", "stats")
    for d in sorted(r.iterdir()):
        sf = d / STATE_FILE
        if not d.is_dir() or not sf.is_file():
            continue
        try:
            st = json.loads(sf.read_text(encoding="utf-8-sig"))
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(st, dict) or "variants" in st:
            continue
        try:
            dst = r / "up15" / d.name
            moved = 0
            if st.get("pages"):
                dst.mkdir(parents=True, exist_ok=True)
                for f in sorted(d.iterdir()):
                    if f.is_file() and not f.name.startswith(".") and f.suffix.lower() in _IMG_EXT:
                        os.replace(f, dst / f.name)
                        moved += 1
            v = {k: st.pop(k) for k in legacy if k in st}
            st["variants"] = {"up15": v} if v else {}
            st["mode"] = "up15" if st.get("enabled") else "off"
            st["last_mode"] = "up15"
            st["tone"], st["sharp"] = DEF_TONE, DEF_SHARP
            st["migrated"] = f"t320: {moved} файл(ов) -> up15/{d.name}"
            with _LK:
                _write_state(d.name, st)
            done.append(d.name)
        except OSError:
            continue
    return done


# ---------------------------------------------------------------- доводка
def _flatten(im):
    from PIL import Image
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.getchannel("A"))
        return bg
    return im


def tone_lut(tone: str) -> list:
    t = TONES[norm_tone(tone)]
    lo, hi, g = float(t["black"]), float(t["white"]), float(t["gamma"])
    lut = []
    for v in range(256):
        x = min(1.0, max(0.0, (v - lo) / (hi - lo)))
        lut.append(int(round(255.0 * (x ** (1.0 / g)))))
    return lut


def finish_image(im, tone: str = DEF_TONE, sharp: str = DEF_SHARP, levels: str = "both"):
    """Доводка: градации серого, затем уровни/гамма (если не «только резкость») и нерезкая маска.

    levels пустой или both — как раньше. sharp — та же маска, без подтяжки чёрного.
    """
    from PIL import ImageFilter
    g = _flatten(im).convert("L")
    if levels_on(levels):
        g = g.point(tone_lut(tone))
    s = SHARPS[norm_sharp(sharp)]
    if s:
        g = g.filter(ImageFilter.UnsharpMask(radius=s["radius"], percent=s["percent"], threshold=s["threshold"]))
    return g


# ---------------------------------------------------------------- обработка

def auto_tile(w: int, h: int, c: dict | None = None) -> int:
    """Размер тайла -t для realesrgan-ncnn-vulkan под ~6 ГБ VRAM (GTX 1060). 0 = без нарезки."""
    c = c or cfg()
    try:
        t = int(c.get("tile") or 0)
    except (TypeError, ValueError):
        t = 0
    if t > 0:
        return t
    px = max(0, int(w) * int(h))
    side = max(int(w), int(h))
    if px >= 8_000_000 or side >= 3000:
        return 200
    if px >= 1_500_000 or side >= 1600:
        return 400
    return 0


def decide_page(w: int, h: int, mode: str, c: dict | None = None, opts=None) -> dict:
    """Решение по странице: нужна ли обработка и какой итоговый масштаб (не выше порога dpi и не выше режима)."""
    c = c or cfg()
    mode = norm_mode(mode, "off") or "off"
    try:
        from .layout import page_sheet_dpi, slot_px
        dpi = page_sheet_dpi(w, h, opts)
        sw, sh, sk = slot_px(w, h, opts)
    except Exception:  # noqa: BLE001
        dpi, sw, sh, sk = 0, 0, 0, "?"
    min_dpi = int(c.get("min_dpi") or DEFAULTS["min_dpi"])
    if mode == "up15":
        cap = float(c["factor"])
    elif mode == "up2f":
        cap = float(NATIVE_SCALE)
    else:
        cap = 1.0
    if mode == "off":
        action, need, out = "none", 1.0, 1.0
    elif mode == "fin":
        action, need, out = "finish", 1.0, 1.0
    elif dpi <= 0:
        action, need, out = "engine", cap, cap
    elif dpi >= min_dpi:
        action, need, out = ("finish" if mode == "up2f" else "skip_dpi"), 1.0, 1.0
    else:
        need = min_dpi / dpi
        out = min(max(need, 1.0), cap)
        action = "engine"
    return {"sheet_dpi": dpi, "min_dpi": min_dpi, "need_scale": need, "out_scale": out, "cap": cap,
            "action": action, "slot_w": sw, "slot_h": sh, "slot": sk, "tile": auto_tile(w, h, c)}


def dest_for(out_dir: Path, name: str) -> Path:
    """Путь результата: AVIF пишется как <имя>.avif.png (оригинал AVIF не трогаем, движок PNG не пишет)."""
    if Path(name).suffix.lower() == ".avif":
        return out_dir / (name + ".png")
    return out_dir / name


def engine_png(src: Path, dest: Path) -> None:
    """Конвертация страницы во временный PNG для движка (AVIF/WebP/JPEG). Оригинал не меняется."""
    from PIL import Image
    dest.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src) as im:
        im.load()
        im = _flatten(im)
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        im.save(dest, "PNG")


def catchup_names(statuses, running=(), already=()) -> list:
    """Главы, у которых выбранный режим не готов, но есть другой готовый вариант — на догоняющую очередь."""
    skip = set(running) | set(already)
    out = []
    for s in statuses or []:
        n = s.get("chapter")
        if not n or n in skip:
            continue
        if s.get("mode") not in (None, "off") and s.get("mode_mismatch") and not s.get("ready"):
            out.append(n)
    return out


def page_hash(p: Path, c: dict, mode: str = "up15", tone: str = DEF_TONE, sharp: str = DEF_SHARP,
              levels: str = "both") -> str:
    h = hashlib.sha1()
    md = int(c.get("min_dpi") or DEFAULTS["min_dpi"])
    if mode == "fin":
        h.update(f"fin|{c['quality']}|{finish_sig(tone, sharp, levels)}|".encode("utf-8"))
    elif backend_of(c) == "cloud":
        name, scale = _cloud_identity(c)
        if mode == "up2f":
            h.update(f"cloud|{name}|{scale}|2.0|{md}|{c['quality']}|up2f|{finish_sig(tone, sharp, levels)}|".encode("utf-8"))
        else:
            h.update(f"cloud|{name}|{scale}|{c['factor']}|{md}|{c['quality']}|".encode("utf-8"))
    elif mode == "up15":
        h.update(f"{c['model']}|{c['factor']}|{md}|{c['quality']}|{NATIVE_SCALE}|".encode("utf-8"))
    else:
        h.update(f"{c['model']}|2.0|{md}|{c['quality']}|{NATIVE_SCALE}|up2f|{finish_sig(tone, sharp, levels)}|".encode("utf-8"))
    with open(p, "rb") as f:
        for blk in iter(lambda: f.read(1 << 20), b""):
            h.update(blk)
    return h.hexdigest()


def _save_like(im, dest: Path, c: dict) -> bool:
    """Сохранить в формате оригинала под его именем. False - формат не поддержан (страница остаётся оригиналом)."""
    ext = dest.suffix.lower()
    im = _flatten(im)
    if im.mode not in ("RGB", "L"):
        im = im.convert("RGB")
    tmp = dest.with_name(dest.name + ".part")
    try:
        if ext in (".jpg", ".jpeg"):
            im.save(tmp, "JPEG", quality=int(c["quality"]), subsampling=0, optimize=True)
        elif ext == ".png":
            im.save(tmp, "PNG")
        elif ext == ".webp":
            im.save(tmp, "WEBP", quality=int(c["quality"]), method=4)
        else:
            return False
        os.replace(tmp, dest)
        return True
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _run_engine(c: dict, src: Path, dst: Path, log, cancelled, on_count, tile: int = 0, engine_fn=None) -> None:
    if engine_fn is not None:
        engine_fn(c, src, dst, log, cancelled, on_count, tile)
        return
    if backend_of(c) == "cloud":
        _run_engine_cloud(c, src, dst, log, cancelled, on_count)
        return
    with ENGINE_LOCK:
        _run_engine_locked(c, src, dst, log, cancelled, on_count, tile)


def _run_engine_cloud(c: dict, src: Path, dst: Path, log, cancelled, on_count) -> None:
    """Папка временных PNG → starmap на L4. Тайл ncnn (авто 200/400) в облако не передаём."""
    from .cloud_upscale import upscale_directory
    name, scale = _cloud_identity(c)
    try:
        raw = int(c.get("tile") or 0)
    except (TypeError, ValueError):
        raw = 0
    tile = raw if raw > 0 else None
    log(f"облако {name} ×{scale}" + (f", tile={tile}" if tile else ", tile сервера"))
    info = upscale_directory(src, dst, name, tile=tile, log=log, cancelled=cancelled,
                             on_count=on_count, caller=c.get("_cloud_fn"))
    if info["ok"] == 0 and info["failed"]:
        raise RuntimeError("облачный апскейл: " + "; ".join(info["errors"]))


def _run_engine_locked(c: dict, src: Path, dst: Path, log, cancelled, on_count, tile: int = 0) -> None:
    cmd = [c["exe"], "-i", str(src), "-o", str(dst), "-n", c["model"], "-s", str(NATIVE_SCALE),
           "-m", c["models"], "-f", "png"]
    if tile and int(tile) > 0:
        cmd += ["-t", str(int(tile))]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    errf = dst.parent / "engine.log"
    with open(errf, "wb") as ef:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=ef, creationflags=flags)
        t0 = time.time()
        try:
            while proc.poll() is None:
                if cancelled():
                    proc.terminate()
                    raise RuntimeError("отменено")
                if time.time() - t0 > 900:
                    proc.terminate()
                    raise RuntimeError("движок завис (>15 мин)")
                try:
                    on_count(sum(1 for _ in dst.glob("*.png")))
                except OSError:
                    pass
                time.sleep(0.3)
        finally:
            if proc.poll() is None:
                proc.kill()
    if proc.returncode != 0:
        try:
            tail = errf.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-3:]
        except OSError:
            tail = []
        raise RuntimeError(f"движок завершился с кодом {proc.returncode} " + " | ".join(tail))


def process_chapter(src_dir, on_progress=None, log=None, cancelled=lambda: False, mode=None, tone=None, sharp=None,
                    engine_fn=None) -> dict:
    """Обработка одной главы downloads/<глава> -> downloads_up/<вариант>/<глава> в выбранном режиме (или заданном).
    Кеш по хешу страницы: уже обработанное (то же содержимое, режим, сила и настройки) повторно не гоняется.
    Оригиналы не трогаются; другие варианты главы не затрагиваются.
    t413: порог по dpi на листе вместо max_width; AVIF/WebP перед движком — временный PNG; ошибка движка
    пишется в состояние и не затирается; engine_fn — подмена движка для тестов без GPU."""
    from PIL import Image
    from .layout import IMAGE_EXT, natural_key
    log = log or (lambda *a: None)
    r = root()
    if r is None:
        raise RuntimeError("апскейл не подключён (нет папки downloads_up)")
    d = Path(src_dir)
    m0, t0_, s0_ = selection(d.name)
    mode = norm_mode(mode, m0) if mode else m0
    tone = norm_tone(tone) if tone else t0_
    sharp = norm_sharp(sharp) if sharp else s0_
    lv = chapter_levels(d.name)
    if mode == "off":
        return {"total": 0, "cached": 0, "skipped": 0, "processed": 0, "errors": 0, "seconds": 0, "upscaled": 0}
    c = cfg()
    if engine_fn is None:
        prob = mode_problem(mode, c)
        if prob:
            raise RuntimeError(prob)
    key = vkey(mode, tone, sharp, lv)
    t0 = time.time()
    files = sorted([p for p in d.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXT],
                   key=lambda p: natural_key(p.name))
    out_dir = r / key / d.name
    out_dir.mkdir(parents=True, exist_ok=True)
    old = dict(vstate(d.name, key).get("pages") or {})
    fp = cfg_fp(c, mode, tone, sharp, lv)
    engine_mode = mode in ENGINE_MODES
    new: dict = {}
    todo_engine: list = []
    todo_finish: list = []
    res = {"total": len(files), "cached": 0, "skipped": 0, "processed": 0, "errors": 0}
    for p in files:
        s = p.stat()
        try:
            with Image.open(p) as im:
                w, h = im.size
        except Exception as e:  # noqa: BLE001
            new[p.name] = {"up": False, "skip": "unreadable", "error": str(e),
                           "src_size": s.st_size, "src_mtime": s.st_mtime_ns}
            res["errors"] += 1
            log(f"{p.name}: не открыть ({e})")
            continue
        dec = decide_page(w, h, mode, c)
        e = {"src_size": s.st_size, "src_mtime": s.st_mtime_ns, "w": w, "h": h, "up": False,
             "sheet_dpi": dec["sheet_dpi"], "min_dpi": dec["min_dpi"], "scale": dec["out_scale"],
             "slot": dec["slot"]}
        dest = dest_for(out_dir, p.name)
        if dec["action"] == "skip_dpi":
            e["skip"] = "dpi"
            res["skipped"] += 1
            new[p.name] = e
            continue
        e["hash"] = page_hash(p, c, mode, tone, sharp, lv)
        o = old.get(p.name)
        if o and o.get("hash") == e["hash"] and o.get("up") and dest.is_file():
            e.update(up=True, out_w=o.get("out_w"), out_h=o.get("out_h"))
            if dest.name != p.name:
                e["out"] = dest.name
            res["cached"] += 1
            new[p.name] = e
            continue
        if dec["action"] == "finish":
            todo_finish.append(p)
        else:
            todo_engine.append(p)
        new[p.name] = e
    need = res["cached"] + len(todo_engine) + len(todo_finish)
    done0 = res["cached"]
    if on_progress:
        on_progress(done0, need)
    scratch = out_dir / "_tmp"

    def finish_page(p: Path, im) -> None:
        e = new[p.name]
        dest = dest_for(out_dir, p.name)
        try:
            sc = float(e.get("scale") or 1.0)
            if mode == "fin":
                tw, th = e["w"], e["h"]
                im = finish_image(im, tone, sharp, lv)
            elif mode == "up15":
                tw, th = max(1, round(e["w"] * sc)), max(1, round(e["h"] * sc))
                if im.size != (tw, th):
                    im = im.resize((tw, th), Image.LANCZOS)
            else:  # up2f: при необходимости уменьшаем до порога dpi, затем доводка
                tw, th = max(1, round(e["w"] * sc)), max(1, round(e["h"] * sc))
                if im.size != (tw, th):
                    im = im.resize((tw, th), Image.LANCZOS)
                im = finish_image(im, tone, sharp, lv)
            if _save_like(im, dest, c):
                e.update(up=True, out_w=tw, out_h=th)
                if dest.name != p.name:
                    e["out"] = dest.name
            else:
                e["skip"] = "format"
                e["error"] = f"формат не сохранён: {dest.suffix}"
        except Exception as ex:  # noqa: BLE001
            res["errors"] += 1
            e["skip"] = "error"
            e["error"] = str(ex)
            log(f"{p.name}: {ex}")
        res["processed"] += 1
        if on_progress:
            on_progress(done0 + res["processed"], need)

    try:
        for p in todo_finish:
            if cancelled():
                raise RuntimeError("отменено")
            try:
                with Image.open(p) as im:
                    im.load()
                    finish_page(p, im)
            except Exception as ex:  # noqa: BLE001
                res["errors"] += 1
                new[p.name]["skip"] = "error"
                new[p.name]["error"] = str(ex)
                res["processed"] += 1
                log(f"{p.name}: {ex}")
        for i in range(0, len(todo_engine), c["chunk"]):
            part = todo_engine[i:i + c["chunk"]]
            if cancelled():
                raise RuntimeError("отменено")
            if scratch.exists():
                shutil.rmtree(scratch, ignore_errors=True)
            sin, sout = scratch / "in", scratch / "out"
            sin.mkdir(parents=True)
            sout.mkdir(parents=True)
            for k, p in enumerate(part):
                try:
                    engine_png(p, sin / f"{k:05d}.png")
                except Exception as ex:  # noqa: BLE001
                    res["errors"] += 1
                    new[p.name]["skip"] = "error"
                    new[p.name]["error"] = f"конвертация во временный PNG: {ex}"
                    res["processed"] += 1
                    log(f"{p.name}: конвертация во временный PNG: {ex}")
            conv_ok = [p for p in part if new[p.name].get("skip") != "error"]
            if not conv_ok:
                continue
            tile = max((auto_tile(new[p.name]["w"], new[p.name]["h"], c) for p in conv_ok), default=0)
            base = done0 + res["processed"]
            try:
                _run_engine(c, sin, sout, log, cancelled,
                            lambda n, b=base: on_progress and on_progress(b + n, need),
                            tile=tile, engine_fn=engine_fn)
            except Exception as ex:  # noqa: BLE001
                if "отменено" in str(ex):
                    raise
                # ошибка на весь чанк: помечаем каждую страницу, не откатываем молча
                msg = str(ex)
                log(f"движок (тайл {tile}): {msg}")
                for p in conv_ok:
                    new[p.name]["skip"] = "error"
                    new[p.name]["error"] = msg
                    res["errors"] += 1
                    res["processed"] += 1
                if on_progress:
                    on_progress(done0 + res["processed"], need)
                continue
            for k, p in enumerate(part):
                if new[p.name].get("skip") == "error":
                    continue
                op = sout / f"{k:05d}.png"
                try:
                    with Image.open(op) as im:
                        im.load()
                        finish_page(p, im)
                except Exception as ex:  # noqa: BLE001
                    res["errors"] += 1
                    new[p.name]["skip"] = "error"
                    new[p.name]["error"] = str(ex)
                    res["processed"] += 1
                    log(f"{p.name}: {ex}")
    finally:
        if scratch.exists():
            shutil.rmtree(scratch, ignore_errors=True)
    with _LK:
        st = _copy(load_state(d.name))
        v = {"done": res["errors"] == 0, "cfg_fp": fp, "mode": mode, "tone": tone, "sharp": sharp,
             "model": (_cloud_identity(c)[0] if backend_of(c) == "cloud" else c["model"]) if engine_mode else None,
             "factor": (c["factor"] if mode == "up15" else (2.0 if mode == "up2f" else 1.0)),
             "min_dpi": c.get("min_dpi"), "max_width": c.get("max_width"),
             "pages": new, "errors": res["errors"],
             "updated": time.strftime("%Y-%m-%d %H:%M:%S"), "seconds": round(time.time() - t0, 1),
             "source": str(d), "stats": res}
        st.setdefault("variants", {})[key] = v
        st.setdefault("mode", m0)
        st.setdefault("enabled", m0 != "off")
        if res["errors"]:
            samples = []
            for name, e in new.items():
                if isinstance(e, dict) and e.get("skip") == "error":
                    samples.append(f"{name}: {e.get('error') or 'ошибка'}")
            st["error"] = f"ошибка движка: {res['errors']} стр." + ((" — " + "; ".join(samples[:3])) if samples else "")
            st["error_pages"] = res["errors"]
        else:
            st.pop("error", None)
            st.pop("error_pages", None)
        _write_state(d.name, st)
    return {**res, "seconds": v["seconds"], "upscaled": sum(1 for e in new.values() if e.get("up")),
            "error": st.get("error")}
