"""mangalib.me (сеть lib.social): открытый JSON API api.cdnlibs.org (запасной хост api2.mangalib.me).

Тайтл:  https://mangalib.me/ru/manga/<slug_url>            (slug_url = "<id>--<slug>", напр. 3332--hideout)
Глава:  https://mangalib.me/ru/<slug_url>/read/v<том>/c<глава>[?bid=<ветка перевода>]
API (нужен непустой Referer и Site-Id: 1 — иначе WAF 403 / «Not Found»):
  GET /api/manga/<slug_url>?fields[]=…              карточка (rus_name, cover, authors, ageRestriction …)
  GET /api/manga/<slug_url>/chapters                 все главы (volume, number, branches[])
  GET /api/manga/<slug_url>/chapter?volume=&number=[&branch_id=]   pages[].url = "//manga/…/x.jpg"
  GET /api/constants?fields[]=imageServers           CDN картинок: main/secondary (оригинал), compress (ужатый ~2000px)
Вход: для обычных (и, как проверено, многих 18+) глав не нужен. Если API отвечает 401/403 — AuthRequired /
PaidChapter; токен (Authorization: Bearer) берётся из print_layout/auth/mangalib.me.json (поле token).
Сайты сети (hentailib.me и т.п.) — тот же код с другим LibSite (Site-Id, домен, CDN); см. hentailib.py.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
import re
import time
from urllib.parse import parse_qs, urlencode, urlparse

from .. import auth
from .base import (Adapter, AuthRequired, ChapterMeta, HttpError, NeedChapter, PageRef, PaidChapter, SourceError,
                   http_get, http_text, in_spec, num, parse_spec, reading_by_pages, reading_for, slugify)

# Без avif: img2h.hentaicdn.org на *.jpg отвечает image/avif с чёрной правой частью.
IMAGE_ACCEPT = "image/webp,image/jpeg,image/*;q=0.8"

DOMAIN = "mangalib.me"
SITE = "https://mangalib.me"
APIS = ["https://api.cdnlibs.org/api", "https://api2.mangalib.me/api"]
SITE_ID = "1"
FALLBACK_SERVERS = {"main": "https://img2.imglib.info", "secondary": "https://img2.mixlib.me",
                    "compress": "https://img3.cdnlibs.org"}
TITLE_FIELDS = ["eng_name", "otherNames", "summary", "releaseDate", "authors", "artists", "teams", "genres",
                "status_id", "manga_status_id", "close_view"]
AUTH_HINT = ("Войдите на mangalib.me (кнопка «Войти» в шапке; аккаунт общий для сети lib.social), затем "
             "F12 → Application (Приложение) → Local Storage → https://mangalib.me → ключ auth → значение "
             "token.access_token — вставьте его как токен. Либо F12 → Network → любой запрос к api.cdnlibs.org → "
             "заголовок Authorization: Bearer … (без слова Bearer).")
SIGNUP = "https://mangalib.me/"
SLUG_URL = r"\d+--[^/?#]+"


@dataclass(frozen=True)
class LibSite:
    """Сайт сети lib.social: один API, разные Site-Id/домен/CDN."""
    name: str                          # имя адаптера (в сообщениях и ChapterMeta.site)
    domain: str                        # домен для auth/<домен>.json
    site: str                          # https://<домен>
    site_id: str                       # заголовок Site-Id
    fallback_servers: dict
    auth_hint: str
    signup: str
    token_domains: tuple = ()          # где ещё искать токен (аккаунт общий для сети)
    guest_404_is_auth: bool = False    # гостю API отвечает на главу 404 «Not Found» (18+ скрыто) -> AuthRequired


MANGALIB = LibSite("mangalib", DOMAIN, SITE, SITE_ID, FALLBACK_SERVERS, AUTH_HINT, SIGNUP)
_SERVERS: dict = {}                    # site_id -> {"at", "list"}


def _token(cfg: LibSite) -> tuple[str, str]:
    """-> (токен, домен, где он сохранён). Сначала свой домен, потом token_domains."""
    for d in (cfg.domain,) + tuple(cfg.token_domains):
        tok = (auth.load(d).get("token") or "").strip()
        if tok:
            return tok, d
    return "", cfg.domain


def _headers(json_: bool = True, cfg: LibSite = MANGALIB) -> dict:
    h = {"Referer": cfg.site + "/", "Origin": cfg.site, "Site-Id": cfg.site_id}
    if json_:
        h["Accept"] = "application/json"
    tok, _d = _token(cfg)
    if tok:
        h["Authorization"] = "Bearer " + (tok[7:] if tok.lower().startswith("bearer ") else tok)
    return h


def _api(path: str, what: str = "", cfg: LibSite = MANGALIB) -> dict:
    """GET API c перебором хостов. 401/403 -> AuthRequired/PaidChapter, 404 -> SourceError
    (у сайтов с guest_404_is_auth глава без входа -> AuthRequired)."""
    last = None
    tok, tok_domain = _token(cfg)
    has_tok = bool(tok)
    name, DOMAIN, AUTH_HINT, SIGNUP = cfg.name, cfg.domain, cfg.auth_hint, cfg.signup  # noqa: N806
    for base in APIS:
        try:
            d = json.loads(http_text(base + path, _headers(cfg=cfg), timeout=40))
            return d.get("data", d) if isinstance(d, dict) else d
        except HttpError as e:
            body = (e.body or b"").decode("utf-8", "replace")
            if e.status in (401, 403) and "<html" not in body.lower()[:200]:
                if has_tok:
                    auth.mark_invalid(tok_domain)
                if re.search(r"куп|оплат|подписк|paid|purchase|donat|платн", body, re.I):
                    raise PaidChapter(f"{name}: {what or 'глава'} платная/по подписке — нужен вход аккаунтом, у "
                                      "которого она открыта.", DOMAIN, "token", AUTH_HINT, SIGNUP) from None
                raise AuthRequired(f"{name}: {what or 'контент'} доступен только после входа (HTTP {e.status})"
                                   + (" — сохранённый токен не подошёл" if has_tok else ""), DOMAIN, "token",
                                   "expired" if has_tok else "login", AUTH_HINT, SIGNUP) from None
            if e.status == 404:
                if cfg.guest_404_is_auth and what.startswith("глава"):
                    if has_tok:
                        raise AuthRequired(f"{name}: {what} не отдаётся и с сохранённым токеном (404) — токен устарел "
                                           "или у аккаунта нет доступа 18+", DOMAIN, "token", "expired", AUTH_HINT,
                                           SIGNUP) from None
                    raise AuthRequired(f"{name}: {what} без входа не отдаётся (API гостю отвечает 404 «Not Found», "
                                       "контент 18+ скрыт) — нужен токен аккаунта lib.social", DOMAIN, "token",
                                       "login", AUTH_HINT, SIGNUP) from None
                raise SourceError(f"{name}: {what or 'объект'} не найден (404) — проверьте ссылку") from None
            if e.status == 422:
                raise SourceError(f"{name}: API не принял запрос (422): {body[:200]}") from None
            last = e
        except (OSError, ValueError) as e:
            last = e
    raise SourceError(f"{name}: API недоступен ({last})")


def _servers(cfg: LibSite = MANGALIB) -> list[str]:
    """Хосты картинок: оригинал (main, secondary), затем ужатый (compress). Кэш на 6 ч."""
    c = _SERVERS.setdefault(cfg.site_id, {"at": 0.0, "list": None})
    if c["list"] and time.time() - c["at"] < 6 * 3600:
        return c["list"]
    by_id = {}
    try:
        for s in _api("/constants?fields[]=imageServers", "список серверов", cfg).get("imageServers") or []:
            if cfg.site_id in [str(x) for x in s.get("site_ids") or []] and s.get("url"):
                by_id.setdefault(s["id"], s["url"].rstrip("/"))
    except SourceError:
        pass
    order = []
    for k in ("main", "secondary", "compress", "download"):
        u = by_id.get(k) or cfg.fallback_servers.get(k)
        if u and u not in order:
            order.append(u)
    c.update(at=time.time(), list=order)
    return order


def _prefer_img3h(servers: list[str]) -> list[str]:
    """img3h отдаёт целый JPEG того же размера. img2h на *.jpg часто отдаёт битый AVIF — не первым."""
    def rank(pair: tuple[int, str]) -> tuple[int, int]:
        i, url = pair
        host = url.lower()
        if "img3h" in host:
            group = 0
        elif "img2h" in host:
            group = 2
        else:
            group = 1
        return (group, i)
    return [url for _, url in sorted(enumerate(servers), key=rank)]


def _parts(url: str, cfg: LibSite = MANGALIB) -> tuple[str, str | None, str | None, str | None]:
    """-> (slug_url, том, глава, branch_id) из ссылки на тайтл или ридер."""
    u = urlparse(url)
    path = u.path
    bid = (parse_qs(u.query).get("bid") or [None])[0]
    m = re.match(rf"^(?:/[a-z]{{2}})?/({SLUG_URL})/read/v([\d.]+)/c([\d.]+)", path) or \
        re.match(rf"^(?:/[a-z]{{2}})?/({SLUG_URL})/v([\d.]+)/c([\d.]+)", path)
    if m:
        return m.group(1), m.group(2), m.group(3), bid
    m = re.match(rf"^(?:/[a-z]{{2}})?/(?:manga/)?({SLUG_URL})/?", path)
    if m:
        return m.group(1), None, None, bid
    raise SourceError(f"{cfg.name}: нужна ссылка вида {cfg.site}/ru/manga/<id>--<назва> "
                      f"или {cfg.site}/ru/<id>--<назва>/read/v<том>/c<глава>")


def _title(slug_url: str, cfg: LibSite = MANGALIB) -> dict:
    return _api(f"/manga/{slug_url}?" + "&".join(f"fields[]={f}" for f in TITLE_FIELDS), "тайтл", cfg)


def _chapters(slug_url: str, cfg: LibSite = MANGALIB) -> list[dict]:
    d = _api(f"/manga/{slug_url}/chapters", "список глав", cfg)
    return d if isinstance(d, list) else []


def _names(lst) -> str:
    return ", ".join(x.get("rus_name") or x.get("name") or "" for x in lst or [] if isinstance(x, dict)).strip(", ")


def _reader_url(slug_url, vol, ch, bid=None, cfg: LibSite = MANGALIB) -> str:
    return f"{cfg.site}/ru/{slug_url}/read/v{vol}/c{ch}" + (f"?bid={bid}" if bid else "")


class MangaLib(Adapter):
    name = "mangalib"
    domains = ("mangalib.me", "mangalib.org")
    cfg = MANGALIB

    def parse_url(self, url):
        slug_url, vol, ch, _bid = _parts(url, self.cfg)
        return {"title_url": f"{self.cfg.site}/ru/manga/{slug_url}", "volume": num(vol) if vol else None,
                "chapter": num(ch) if ch else None, "kind": "chapter" if ch else "title"}

    def title_info(self, url):
        slug_url, _v, _c, _b = _parts(url, self.cfg)
        t = _title(slug_url, self.cfg)
        try:
            chs = _chapters(slug_url, self.cfg)
        except SourceError:
            chs = None
        cover = t.get("cover") or {}
        typ = (t.get("type") or {}).get("label") or ""
        age = (t.get("ageRestriction") or {}).get("label") or ""
        return {"title": t.get("rus_name") or t.get("name") or slug_url, "title_url": f"{self.cfg.site}/ru/manga/{slug_url}",
                "poster_url": cover.get("default") or cover.get("md") or cover.get("thumbnail"),
                "poster_fallback_urls": [u for u in (cover.get("md"), cover.get("thumbnail")) if u and u != cover.get("default")],
                "poster_headers": {"Referer": self.cfg.site + "/"},
                "author": _names(t.get("authors")) or _names(t.get("artists")) or None,
                "chapters": len(chs) if chs is not None else (t.get("items_count") or {}).get("uploaded"),
                "volumes": len({c.get("volume") for c in chs or []}) or None, "kind": "title",
                "adult": age.startswith("18"),
                "extra": {"type": typ, "status": (t.get("status") or {}).get("label") or "",
                          "translation_status": (t.get("scanlateStatus") or {}).get("label") or "",
                          "year": t.get("releaseDate") or "", "age": age,
                          "alt_titles": [x for x in [t.get("name"), t.get("eng_name")] + list(t.get("otherNames") or []) if x],
                          "team": _names(t.get("teams")), "genres": [g.get("name") for g in t.get("genres") or []],
                          "listing_full": chs is not None}}

    def _meta(self, slug_url: str, t: dict, c: dict, bid) -> ChapterMeta:
        series = t.get("rus_name") or t.get("name") or slug_url
        vol, ch = num(c["volume"]), num(c["number"])
        typ = (t.get("type") or {}).get("label") or ""
        teams = ""
        for b in c.get("branches") or []:
            if bid is None or str(b.get("branch_id")) == str(bid):
                teams = _names(b.get("teams"))
                bid = b.get("branch_id") if bid is None else bid
                break
        slug = slugify(t.get("slug") or slug_url.split("--", 1)[-1], 40) or slug_url.split("--")[0]
        meta = ChapterMeta(site=self.name, url=_reader_url(slug_url, vol, ch, bid, self.cfg), folder=f"{slug}-{vol}-{ch}",
                           title=f"{series} — том {vol}, глава {ch}" + (f" «{c['name']}»" if c.get("name") else ""),
                           reading=reading_for(typ), pause_s=0.3,
                           extra={"slug_url": slug_url, "volume": c["volume"], "number": c["number"],
                                  "branch_id": bid, "chapter_id": c.get("id"), "type": typ, "team": teams},
                           series=series, volume=vol, number=ch, kind="chapter",
                           source_id=f"{self.name}:{c.get('id') or f'{slug_url}/{vol}/{ch}'}" + (f"@{bid}" if bid else ""))
        if meta.reading == "vertical":
            meta.warnings.append(f"тип «{typ}» — возможен вебтун")
        if len(c.get("branches") or []) > 1 and not c.get("_bid_from_url"):
            meta.warnings.append(f"у главы {ch} {len(c['branches'])} перевода — взят «{teams or 'первый'}» "
                                 "(другой: ссылка на главу с ?bid=…)")
        return meta

    def resolve(self, url, chapter=None, volume=None):
        slug_url, uvol, uch, bid = _parts(url, self.cfg)
        ch = str(chapter).strip() if chapter not in (None, "") else (uch if volume in (None, "") else None)
        vol = str(volume).strip() if volume not in (None, "") else (uvol if chapter in (None, "") or chapter == uch else None)
        t = _title(slug_url, self.cfg)
        chs = _chapters(slug_url, self.cfg)
        listing = [{"volume": num(c.get("volume")), "chapter": num(c.get("number")), "title": c.get("name") or "",
                    "paid": False, "url": _reader_url(slug_url, num(c.get("volume")), num(c.get("number")), None, self.cfg)}
                   for c in chs]
        if not ch and not vol:
            raise NeedChapter(f"Это тайтл «{t.get('rus_name') or t.get('name')}» ({len(chs)} глав, томов "
                              f"{len({c.get('volume') for c in chs})}). Укажите главу и/или том: поля «Глава»/«Том» "
                              "или --chapter N (диапазон 1-3) / --volume N.", listing)
        cr = parse_spec(ch) if ch else None
        vr = parse_spec(vol) if vol else None
        sel = [c for c in chs if (cr is None or in_spec(c.get("number"), cr)) and (vr is None or in_spec(c.get("volume"), vr))]
        if not sel:
            what = (f"глав {ch}" if ch else "глав") + (f" в томе {vol}" if vol else "")
            raise NeedChapter(f"{self.name}: {what} нет в «{t.get('rus_name') or t.get('name')}» ({len(chs)} глав).", listing)
        url_bid = bid if (uch and ch == uch) else None
        out = []
        for c in sel:
            if url_bid:
                c = dict(c, _bid_from_url=True)
            out.append(self._meta(slug_url, t, c, url_bid))
        return out

    def check_auth(self):
        """Принимает ли API сохранённый токен: GET /auth/me (значения не выводятся)."""
        tok, where = _token(self.cfg)
        if not tok:
            return {"ok": False, "message": f"токен не сохранён (auth/{self.cfg.domain}.json)"}
        try:
            me = _api("/auth/me", "профиль", self.cfg)
        except AuthRequired:
            return {"ok": False, "message": f"токен из auth/{where}.json не принят (401/403) — войдите заново"}
        except SourceError as e:
            return {"ok": False, "message": f"проверка не удалась: {e}"}
        ok = isinstance(me, dict) and bool(me.get("id"))
        return {"ok": ok, "message": ("вход принят" if ok else "API не вернул профиль") + f" (токен из auth/{where}.json)"}

    def _chapter(self, meta) -> dict:
        e = meta.extra
        q = {"volume": e["volume"], "number": e["number"]}
        if e.get("branch_id"):
            q["branch_id"] = e["branch_id"]
        return _api(f"/manga/{e['slug_url']}/chapter?{urlencode(q)}", f"глава {meta.number}", self.cfg)

    def list_pages(self, meta):
        d = self._chapter(meta)
        pages = sorted(d.get("pages") or [], key=lambda p: (int(p.get("slug") or 0), p.get("id") or 0))
        if not pages:
            if d.get("expired_type") or d.get("bundle") or d.get("restricted_view"):
                raise PaidChapter(f"{self.name}: глава {meta.number} закрыта (платная/ранний доступ) — нужен вход аккаунтом, "
                                  "у которого она открыта.", self.cfg.domain, "token", self.cfg.auth_hint, self.cfg.signup)
            raise SourceError(f"{self.name}: у главы {meta.number} нет страниц в API")
        # тип даёт reading в resolve; API отдаёт размеры страниц — уточняем (лента/обычные страницы)
        meta.reading, why = reading_by_pages(meta.reading, [(p.get("width"), p.get("height")) for p in pages])
        if why:
            meta.warnings.append(why)
        servers = self._working_servers(pages[0].get("url") or "")
        out = []
        for i, p in enumerate(pages, 1):
            path = "/" + (p.get("url") or "").lstrip("/")
            if (p.get("url") or "").startswith("http"):
                urls = [p["url"]]
            else:
                urls = [s + path for s in servers]
            ext = path.rsplit(".", 1)[-1].lower() if "." in path.rsplit("/", 1)[-1] else None
            out.append(PageRef(i, urls[0], {"Referer": self.cfg.site + "/", "Accept": IMAGE_ACCEPT},
                               fallback_urls=urls[1:], ext=ext if ext in ("jpg", "jpeg", "png", "webp", "gif", "avif") else None,
                               width=p.get("width"), height=p.get("height")))
        compress = (self.cfg.fallback_servers or {}).get("compress")
        originals = {self.cfg.fallback_servers.get("main"), self.cfg.fallback_servers.get("secondary")} - {None, ""}
        # img3h у hentailib — и secondary, и compress, и как раз отдаёт целые JPEG. Это не «ужатый запасной».
        if servers and compress and servers[0] == compress and compress not in originals:
            meta.warnings.append("серверы оригиналов недоступны — качаю ужатые картинки (compress, ~2000 px)")
        return out

    def _working_servers(self, sample: str) -> list[str]:
        """Порядок серверов: первый, что отдал пробную страницу, но img3h раньше img2h.

        Проба в 1 КБ не декодирует кадр. AVIF (ftypavif / image/avif) пропускается:
        у img2h это HTTP 200, а картинка с чёрной правой частью.
        """
        servers = _prefer_img3h(_servers(self.cfg))
        if not sample or sample.startswith("http"):
            return servers
        path = "/" + sample.lstrip("/")
        headers = {"Referer": self.cfg.site + "/", "Range": "bytes=0-1023", "Accept": IMAGE_ACCEPT}
        for i, s in enumerate(servers):
            try:
                data, ct = http_get(s + path, headers, timeout=20, limit=4 * 2**20)
                ct = (ct or "").split(";")[0].strip().lower()
                if ct == "image/avif" or b"ftypavif" in data[:64] or b"ftypavis" in data[:64]:
                    continue
                if ct.startswith("image/") or ct in ("application/octet-stream", ""):
                    return _prefer_img3h(servers[i:] + servers[:i])
            except (HttpError, OSError, SourceError):
                continue
        return servers

    def cover_info(self, source):
        res = {"language": "ru"}
        try:
            slug_url, vol, ch, bid = _parts(source.get("url", ""), self.cfg)
        except SourceError:
            return res
        res.update(volume=num(vol) if vol else source.get("volume"), chapter=num(ch) if ch else source.get("chapter"))
        t = _title(slug_url, self.cfg)
        res["series"] = t.get("rus_name") or t.get("name") or ""
        a = _names(t.get("authors")) or _names(t.get("artists"))
        if a:
            res["authors"] = a
        team = _names(t.get("teams"))
        if team:
            res["team"] = team
        return res
