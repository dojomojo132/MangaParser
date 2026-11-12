"""zenko.online (украинский сайт манги/манхв/комиксов, открытый JSON API без авторизации).

Страница тайтла: https://zenko.online/titles/<id>; глава: https://zenko.online/titles/<id>/<chapterId>
(Next.js SPA, данные берутся с api.zenko.online).
API:
  GET https://api.zenko.online/titles/<id>            -> name, originalName, category (MANGA|MANGA_UA|MANHVA|MANHUA|WESTERN_COMICS|COMICS|RANOBE|OTHER),
                                                         ageLimit (0|16|18), coverImg, status, teams[], writers[], painters[], chaptersCount
  GET https://api.zenko.online/titles/<id>/chapters   -> [{id, name, isPublished, ...}]; name кодируется как "<том>@#%&;№%#&**#!@<глава>[@#%&;№%#&**#!@<название>]"
                                                         (2 части = том+глава, 3 = том+глава+название, 1 = только название)
  GET https://api.zenko.online/chapters/<id>          -> {pages:[{content:<uuid>, order}]}; 401/403 = нужен вход/платная глава
Картинки: https://storage.zenko.online/<content> (оригинал, jpeg/webp; без ?optimizer=...).
Направление чтения сайт не отдаёт -> по category через base.reading_for (MANGA -> rtl, MANHVA/MANHUA -> vertical, комиксы -> ltr).
Ссылка на тайтл без главы -> NeedChapter со списком глав; ссылка на главу -> эта глава.
"""
from __future__ import annotations

import html as _html
import json
import re
from urllib.parse import quote, urlparse

from .base import (Adapter, AuthRequired, ChapterMeta, HttpError, NeedChapter, NotManga, PageRef, PaidChapter,
                   SourceError, http_text, in_spec, num, parse_spec, reading_for, slugify)

DOMAIN = "zenko.online"
BASE = "https://zenko.online"
API = "https://api.zenko.online"
STORAGE = "https://storage.zenko.online"
HDR = {"Referer": BASE + "/", "Origin": BASE, "Accept-Language": "uk,ru;q=0.8,en;q=0.6"}
SEP = "@#%&;№%#&**#!@"
# category сайта -> слово для base.reading_for
_CAT = {"MANGA": "manga", "MANGA_UA": "manga", "MANHVA": "manhwa", "MANHUA": "manhua",
        "WESTERN_COMICS": "comics", "COMICS": "comics", "RANOBE": "", "OTHER": ""}


def _get(path: str):
    url = path if path.startswith("http") else API + path
    try:
        return json.loads(http_text(url, dict(HDR, Accept="application/json"), timeout=40))
    except HttpError as e:
        if e.status == 404:
            raise SourceError(f"zenko: не найдено (404): {url}") from None
        if e.status in (401, 403):
            raise AuthRequired(f"zenko: доступ закрыт (HTTP {e.status}) — глава платная или нужен вход", DOMAIN, "token",
                               "login", "Нужен аккаунт zenko.online (JWT accessToken из localStorage).", BASE) from None
        raise SourceError(f"zenko: HTTP {e.status}: {url}") from None
    except ValueError:
        raise SourceError(f"zenko: API вернул не JSON: {url}") from None


def _parse(url: str) -> tuple[str, str | None]:
    """-> (title_id, chapter_id|None)."""
    m = re.match(r"^/titles/(\d+)(?:/(\d+))?/?$", urlparse(url).path)
    if not m:
        raise SourceError("zenko: ожидается ссылка вида https://zenko.online/titles/<id> или /titles/<id>/<глава>")
    return m.group(1), m.group(2)


def _decode(name: str) -> dict:
    parts = (name or "").split(SEP)
    if len(parts) == 3:
        return {"volume": parts[0].strip(), "chapter": parts[1].strip(), "name": parts[2].strip()}
    if len(parts) == 2:
        return {"volume": parts[0].strip(), "chapter": parts[1].strip(), "name": ""}
    return {"volume": "", "chapter": "", "name": (parts[0] if parts else "").strip()}


def _title(tid: str) -> dict:
    d = _get(f"/titles/{tid}")
    if not isinstance(d, dict) or not d.get("id"):
        raise SourceError(f"zenko: тайтл {tid} не найден")
    if d.get("category") == "RANOBE":
        raise NotManga(f"zenko: «{d.get('name')}» — ранобэ (текст), не манга")
    return d


def _chapters(tid: str) -> list[dict]:
    raw = _get(f"/titles/{tid}/chapters")
    out = []
    for c in raw if isinstance(raw, list) else []:
        if not c.get("isPublished", True):
            continue
        dc = _decode(c.get("name") or "")
        vol = num(dc["volume"]) if re.fullmatch(r"\d+(?:[.,]\d+)?", dc["volume"] or "") and float(dc["volume"].replace(",", ".")) else None
        ch = num(dc["chapter"].replace(",", ".")) if re.fullmatch(r"\d+(?:[.,]\d+)?", dc["chapter"] or "") else ""
        out.append({"id": c["id"], "volume": vol, "chapter": ch, "title": dc["name"], "paid": False,
                    "url": f"{BASE}/titles/{tid}/{c['id']}", "created": c.get("createdAt") or 0,
                    "team": (c.get("publisher") or {}).get("name") or ""})
    out.sort(key=lambda c: (float(c["volume"] or 0), float(c["chapter"] or 0), c["created"], c["id"]))
    for i, c in enumerate(out, 1):
        if not c["chapter"]:
            c["chapter"] = str(i)
    return out


def _people(d: dict) -> str:
    names = []
    for k in ("writers", "painters"):
        for p in d.get(k) or []:
            n = (p.get("name") or "").strip()
            if n and n not in names:
                names.append(n)
    return ", ".join(names)


def _cover_url(d: dict) -> str | None:
    return f"{STORAGE}/{d['coverImg']}" if d.get("coverImg") else None


class Zenko(Adapter):
    name = "zenko"
    domains = ("zenko.online",)

    def parse_url(self, url):
        tid, cid = _parse(url)
        if not cid:
            return {"title_url": f"{BASE}/titles/{tid}", "volume": None, "chapter": None, "kind": "title"}
        ch = next((c for c in _chapters(tid) if str(c["id"]) == cid), None)
        return {"title_url": f"{BASE}/titles/{tid}", "volume": ch["volume"] if ch else None,
                "chapter": ch["chapter"] if ch else None, "kind": "chapter"}

    def title_info(self, url):
        tid, _c = _parse(url)
        d = _title(tid)
        chs = _chapters(tid)
        team = ", ".join(t.get("name", "") for t in d.get("teams") or [] if t.get("name"))
        return {"title": d["name"], "title_url": f"{BASE}/titles/{tid}",
                "poster_url": _cover_url(d), "poster_headers": dict(HDR),
                "author": _people(d) or None, "chapters": len(chs) or d.get("chaptersCount"),
                "volumes": len({c["volume"] for c in chs if c["volume"]}) or None, "kind": "title",
                "adult": int(d.get("ageLimit") or 0) >= 18,
                "extra": {"originalName": d.get("originalName"), "category": d.get("category"), "team": team,
                          "status": d.get("status"), "translationStatus": d.get("translationStatus"),
                          "ageLimit": d.get("ageLimit"), "year": d.get("releaseYear"),
                          "genres": [g.get("name") for g in d.get("genres") or []]}}

    def _meta(self, d: dict, c: dict) -> ChapterMeta:
        tid = str(d["id"])
        base = slugify(d["name"], 40) or f"zenko-{tid}"
        cat = d.get("category") or ""
        typ = _CAT.get(cat, "")
        label = f"Розділ {c['chapter']}" + (f": {c['title']}" if c["title"] else "")
        meta = ChapterMeta(site=self.name, url=c["url"], folder=f"{base}-{c['volume'] or 0}-{c['chapter']}",
                           title=f"{d['name']} — {label}", reading=reading_for(typ), pause_s=0.3,
                           extra={"title_id": tid, "chapter_id": c["id"], "category": cat, "team": c.get("team", "")},
                           series=d["name"], volume=c["volume"], number=c["chapter"], kind="chapter",
                           source_id=f"zenko:{c['id']}")
        if meta.reading == "vertical":
            meta.warnings.append(f"тип {cat} — обычно вертикальный (вебтун)")
        return meta

    def resolve(self, url, chapter=None, volume=None):
        tid, cid = _parse(url)
        d = _title(tid)
        chs = _chapters(tid)
        if not chs:
            raise SourceError(f"zenko: у «{d['name']}» нет опубликованных глав")
        listing = [{k: c[k] for k in ("volume", "chapter", "title", "paid", "url")} for c in chs]
        if cid and chapter in (None, "") and volume in (None, ""):
            c = next((x for x in chs if str(x["id"]) == cid), None)
            if not c:
                raise NeedChapter(f"zenko: глава {cid} не найдена в «{d['name']}» ({len(chs)} глав).", listing)
            sel = [c]
        elif chapter in (None, "") and volume in (None, ""):
            raise NeedChapter(f"Это тайтл «{d['name']}» ({len(chs)} глав). Укажите главу: ссылку на главу "
                              "или --chapter N (допустимо 1-3) / --volume N.", listing)
        else:
            cr = parse_spec(chapter) if chapter not in (None, "") else None
            vr = parse_spec(volume) if volume not in (None, "") else None
            sel = [c for c in chs if (cr is None or in_spec(c["chapter"], cr)) and (vr is None or in_spec(c["volume"] or 0, vr))]
            if not sel:
                raise NeedChapter(f"zenko: глава {chapter or ''} {('том ' + str(volume)) if volume else ''} "
                                  f"не найдена в «{d['name']}» ({len(chs)} глав).", listing)
        return [self._meta(d, c) for c in sel]

    def list_pages(self, meta):
        cid = meta.extra["chapter_id"]
        d = _get(f"/chapters/{cid}")
        pages = [p for p in d.get("pages") or [] if isinstance(p, dict) and p.get("content")]
        if not pages:
            raise SourceError("zenko: в главе нет страниц (API вернул пусто)")
        pages.sort(key=lambda p: int(p.get("order") or 0))
        out = []
        for i, p in enumerate(pages, 1):
            u = p["content"]
            if not u.startswith("http"):
                u = f"{STORAGE}/{quote(u.lstrip('/'))}"
            out.append(PageRef(i, u, {"Referer": BASE + "/", "Accept": "image/avif,image/webp,image/*,*/*;q=0.8"}))
        return out

    def cover_info(self, source):
        tid = (source.get("extra") or {}).get("title_id")
        if not tid:
            try:
                tid, _c = _parse(source.get("url", ""))
            except SourceError:
                return {"language": "uk"}
        d = _title(str(tid))
        team = (source.get("extra") or {}).get("team") or ", ".join(t.get("name", "") for t in d.get("teams") or [])
        res = {"language": "uk", "series": d["name"], "authors": _people(d), "team": team}
        if source.get("volume"):
            res["volume"] = source["volume"]
        if source.get("number"):
            res["chapter"] = source["number"]
        return res
