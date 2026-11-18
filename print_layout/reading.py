"""Направление чтения: авто (по .source.json главы / большинству глав склейки) | ltr | rtl."""
from __future__ import annotations

from pathlib import Path

MODES = ("auto", "ltr", "rtl")
NAMES = {"rtl": "справа налево", "ltr": "слева направо"}
SOURCES = {"site": "с сайта", "majority": "по большинству глав", "manual": "вручную",
           "default": "на сайте не указано — по умолчанию"}


def norm_mode(v, legacy_rtl: bool = False) -> str:
    v = str(v or "").strip().lower()
    if v in MODES:
        return v
    return "rtl" if legacy_rtl else "auto"


def site_reading(d: Path) -> str | None:
    """'rtl' | 'ltr' | None (нет .source.json / поле пустое). vertical считается ltr."""
    try:
        from .fscache import read_json
        data = read_json(Path(d) / ".source.json")
        r = data.get("reading") if isinstance(data, dict) else None
    except (OSError, ValueError, AttributeError):
        return None
    r = str(r or "").strip().lower()
    if not r:
        return None
    return "rtl" if r == "rtl" else "ltr"


def site_summary(dirs) -> dict:
    dirs = list(dict.fromkeys(Path(x) for x in dirs))
    c = {"rtl": 0, "ltr": 0, "unknown": 0}
    for d in dirs:
        c[site_reading(d) or "unknown"] += 1
    known = c["rtl"] + c["ltr"]
    site = None if not known else ("rtl" if c["rtl"] > c["ltr"] + c["unknown"] else "ltr")
    return {"site": site, "counts": c, "chapters": len(dirs)}


def resolve(mode: str, dirs) -> tuple[bool, dict]:
    s = site_summary(dirs)
    if mode in ("ltr", "rtl"):
        direction, source = mode, "manual"
    else:
        mode = "auto"
        direction = s["site"] or "ltr"
        if s["site"] is None:
            source = "default"
        elif s["chapters"] > 1 and s["counts"]["rtl"] and s["counts"]["ltr"] + s["counts"]["unknown"]:
            source = "majority"
        else:
            source = "site"
    info = {"mode": mode, "direction": direction, "source": source, "site": s["site"], "counts": s["counts"],
            "chapters": s["chapters"]}
    info["label"] = label(info)
    return direction == "rtl", info


def label(info: dict) -> str:
    t = f"{NAMES[info['direction']]} — {SOURCES.get(info['source'], info['source'])}"
    c = info.get("counts") or {}
    if info.get("source") == "majority":
        t += f" (RTL {c.get('rtl', 0)} из {info.get('chapters')})"
    if info.get("source") == "manual" and info.get("site"):
        t += f" (сайт: {NAMES[info['site']]})"
    return t


def apply(opts, dirs, log=None):
    """Разрешить opts.reading в opts.rtl + opts.reading_info (opts меняется на месте — передавайте копию)."""
    mode = norm_mode(getattr(opts, "reading", ""), bool(opts.rtl))
    rtl, info = resolve(mode, dirs)
    opts.reading, opts.rtl, opts.reading_info = mode, rtl, info
    if log:
        log(f"  направление: {info['label']}")
    return opts


def check(man: dict | None, summary: dict) -> dict | None:
    """Сборка против сайта -> None (совпадает/нет данных) или {level: warn|manual|neutral, text}."""
    if not man or not summary or not summary.get("site"):
        return None
    o = man.get("options") or {}
    built = "rtl" if o.get("rtl") else "ltr"
    site = summary["site"]
    if built == site:
        return None
    info = o.get("reading_info") or man.get("reading")
    S, Bt = site.upper(), built.upper()
    old = "" if info else " · старая сборка, выбор не записан"
    if (info and info.get("source") == "manual") or (not info and built == "rtl"):
        # до режима «авто» RTL ставился только руками
        return {"level": "manual", "site": site, "built": built, "text": f"выбрано вручную: {Bt} (сайт: {S}){old}"}
    if site == "rtl":
        return {"level": "warn", "site": site, "built": built, "text": f"сайт говорит {S}, собрано {Bt}{old}"}
    return {"level": "neutral", "site": site, "built": built, "text": f"не совпадает с сайтом: сайт {S}, собрано {Bt}{old}"}
