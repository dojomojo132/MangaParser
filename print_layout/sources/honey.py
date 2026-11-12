"""honey-manga.com.ua: открытый JSON API data.api.honey-manga.com.ua, CDN BunnyCDN.

Вход (для платных/донатных глав): сайт на Firebase Auth (проект ridnamanga), API принимает
`Authorization: Bearer <Firebase ID token>`. ID token живёт 1 час, поэтому в print_layout/auth/honey-manga.com.ua.json
лучше класть refresh_token (или email+password аккаунта) — свежий ID token получаем сами через
securetoken.googleapis.com / identitytoolkit.googleapis.com. Публичный web API key Firebase берём из JS сайта
(только в памяти, не сохраняем и не выводим).
"""
from __future__ import annotations

import base64
import json
import re
import time
from urllib.parse import urlencode, urlparse

from .. import auth
from .base import (Adapter, AuthRequired, ChapterMeta, HttpError, NeedChapter, PageRef, PaidChapter, SourceError, http_post,
                   http_text, in_spec, num, parse_spec, reading_for, slugify)

DOMAIN = "honey-manga.com.ua"
AUTH_HINT = ("Нужен вход аккаунтом, у которого эта глава открыта (донат/покупка). Варианты: "
             "1) refresh token Firebase: на honey-manga.com.ua войдите, DevTools → Application → IndexedDB → "
             "firebaseLocalStorageDb → значение stsTokenManager.refreshToken; "
             "2) или email и пароль аккаунта (бот сам получит токен); "
             "3) или разовый ID token (заголовок Authorization: Bearer … из DevTools → Network, живёт 1 час).")
_FB = {"key": None, "at": 0.0}

API = "https://data.api.honey-manga.com.ua"
CDNS = ["https://hmvolumestorage.b-cdn.net", "https://honeymangastorage-nocache.b-cdn.net"]
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
HDR = {"Origin": "https://honey-manga.com.ua", "Referer": "https://honey-manga.com.ua/",
       "Accept": "application/json"}


def _jwt_exp(tok: str) -> float:
    try:
        part = tok.split(".")[1]
        return float(json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))).get("exp", 0))
    except Exception:
        return 0.0


def _firebase_key() -> str:
    """Публичный web API key Firebase из JS сайта (в памяти на 6 ч)."""
    if _FB["key"] and time.time() - _FB["at"] < 6 * 3600:
        return _FB["key"]
    page = http_text("https://honey-manga.com.ua/", {"Accept": "text/html"}, timeout=20)
    for src in dict.fromkeys(re.findall(r'src="(/_next/static/[^"]+\.js)"', page)):
        try:
            js = http_text("https://honey-manga.com.ua" + src, {"Referer": "https://honey-manga.com.ua/"}, timeout=20)
        except Exception:
            continue
        m = re.search(r"AIza[0-9A-Za-z_-]{35}", js)
        if m and "firebase" in js.lower():
            _FB.update(key=m.group(0), at=time.time())
            return _FB["key"]
    raise SourceError("honey-manga: не нашёл ключ Firebase в JS сайта (сайт поменялся?)")


def _token(force_refresh: bool = False) -> str | None:
    """Действующий ID token из auth-хранилища: как есть, через refresh_token или через email+password."""
    data = auth.load(DOMAIN)
    if not data:
        return None
    tok = data.get("token") or ""
    if tok and not force_refresh and _jwt_exp(tok) - 120 > time.time():
        return tok
    form = None
    if data.get("refresh_token"):
        try:
            r = json.loads(http_post(f"https://securetoken.googleapis.com/v1/token?key={_firebase_key()}",
                                     urlencode({"grant_type": "refresh_token",
                                                "refresh_token": data["refresh_token"]}).encode(),
                                     {"Content-Type": "application/x-www-form-urlencoded"}))
            form = {"token": r.get("id_token"), "refresh_token": r.get("refresh_token")}
        except HttpError:
            form = None
    if form is None and data.get("email") and data.get("password"):
        try:
            r = json.loads(http_post(
                f"https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key={_firebase_key()}",
                json.dumps({"email": data["email"], "password": data["password"], "returnSecureToken": True}).encode(),
                {"Content-Type": "application/json"}))
            form = {"token": r.get("idToken"), "refresh_token": r.get("refreshToken")}
        except HttpError:
            form = None
    if form and form.get("token"):
        auth.update_fields(DOMAIN, **form)
        return form["token"]
    if tok and _jwt_exp(tok) == 0:  # не JWT — отдаём как есть, пусть решает API
        return tok
    if tok or data.get("refresh_token") or data.get("email"):
        auth.mark_invalid(DOMAIN)
        raise AuthRequired("honey-manga: сохранённый вход протух или не подошёл — вставьте новый refresh token "
                           "или email/пароль.", DOMAIN, "token", "expired", AUTH_HINT, "https://honey-manga.com.ua/")
    return None


def _api(path, _retry=True):
    h = dict(HDR)
    stale = None
    try:
        tok = _token()
    except AuthRequired as e:  # вход протух: бесплатные главы качаем без него, о входе скажем только если нужен
        tok, stale = None, e
    except (SourceError, OSError):
        tok = None
    if tok:
        h["Authorization"] = f"Bearer {tok}"
    try:
        return json.loads(http_text(API + path, h))
    except HttpError as e:
        if e.status in (401, 403) and (b"SIGN_IN" in e.body or e.status == 401):
            if tok and _retry and e.status == 401:
                _token(force_refresh=True)
                return _api(path, _retry=False)
            if stale is not None:
                raise stale from None
            if tok:
                raise PaidChapter("honey-manga: вход есть, но глава всё равно закрыта — у этого аккаунта она не "
                                  "открыта (нужен донат/покупка), либо токен не подошёл.", DOMAIN, "token",
                                  AUTH_HINT, "https://honey-manga.com.ua/") from None
            raise PaidChapter("honey-manga: платная глава — открывается только после входа и доната. "
                              "Без входа её скачать нельзя.", DOMAIN, "token", AUTH_HINT,
                              "https://honey-manga.com.ua/") from None
        raise


_parse_spec = parse_spec  # совместимость


def _chnum(ch) -> str:
    cn = num(ch.get("chapterNum"))
    if ch.get("subChapterNum"):
        cn += f".{ch['subChapterNum']}"
    return cn


class HoneyManga(Adapter):
    name = "honey-manga"
    domains = ("honey-manga.com.ua",)

    def _chapters(self, manga_id):
        res, page = [], 1
        while True:
            d = _api(f"/v3/comics/{manga_id}/chapters?page={page}&pageSize=100&sortOrder=ASC")
            res += d.get("data", [])
            if not d.get("data") or len(res) >= d.get("total", 0):
                return res
            page += 1

    def _meta(self, url, manga, ch):
        title = manga.get("title") or ""
        slug = slugify(title, 40) or manga["id"][:8]
        cn = num(ch.get("chapterNum"))
        if ch.get("subChapterNum"):
            cn += f".{ch['subChapterNum']}"
        folder = f"{slug}-{num(ch.get('volume'))}-{cn}"
        typ = (manga.get("type") or "")
        meta = ChapterMeta(site=self.name, url=url, folder=folder,
                           title=f"{title} — том {num(ch.get('volume'))}, розділ {cn}",
                           reading=reading_for(typ), pause_s=0.4,
                           extra={"chapter_id": ch["id"], "manga_id": manga["id"], "type": typ,
                                  "paid": bool(ch.get("isMonetized"))},
                           series=title, volume=num(ch.get("volume")) if ch.get("volume") not in (None, "", 0) else None,
                           number=cn, kind="chapter", source_id=f"honey:{ch['id']}")
        if meta.reading == "vertical":
            meta.warnings.append(f"тип «{typ}» — возможен вебтун")
        return meta

    def parse_url(self, url):
        path = urlparse(url).path
        m_read = re.search(rf"/read/({UUID})/({UUID})", path)
        m_book = re.search(rf"/book/({UUID})", path)
        if m_read:
            ch = _api(f"/v3/chapters/{m_read.group(1)}")
            ch = ch.get("data", ch) if isinstance(ch, dict) else ch
            mid = ch.get("mangaId") or m_read.group(2)
            vol = ch.get("volume")
            return {"title_url": f"https://honey-manga.com.ua/book/{mid}",
                    "volume": num(vol) if vol not in (None, "", 0) else None, "chapter": _chnum(ch), "kind": "chapter"}
        if m_book:
            return {"title_url": f"https://honey-manga.com.ua/book/{m_book.group(1)}", "volume": None,
                    "chapter": None, "kind": "title"}
        return super().parse_url(url)

    def title_info(self, url):
        """С токеном из хранилища (как скачивание). Закрытый без входа тайтл -> AuthRequired (login/expired),
        а не «нет ссылки»; 404 с действующим входом -> ссылки нет."""
        has_tok = bool(auth.load(DOMAIN).get("token") or auth.load(DOMAIN).get("refresh_token"))
        try:
            return self._title_info(url)
        except PaidChapter as e:
            raise AuthRequired("honey-manga: тайтл открывается только после входа" +
                               (" — сохранённый вход не подошёл" if has_tok else ""), DOMAIN, "token",
                               "expired" if has_tok else "login", AUTH_HINT, "https://honey-manga.com.ua/") from e
        except HttpError as e:
            if e.status in (401, 403, 404) and not has_tok:
                raise AuthRequired(f"honey-manga: без входа тайтл не найден (HTTP {e.status}) — возможно, он 18+ "
                                   "и виден только вошедшим, или ссылки нет", DOMAIN, "token", "login", AUTH_HINT,
                                   "https://honey-manga.com.ua/") from None
            if e.status == 404:
                raise SourceError("honey-manga: тайтла нет (404 и с входом) — проверьте ссылку") from None
            raise

    def check_auth(self) -> dict:
        try:
            tok = _token()
        except AuthRequired as e:
            return {"ok": False, "message": f"не принято: {e}"}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "message": f"не проверил: {type(e).__name__}"}
        ok = bool(tok)
        auth.set_check(DOMAIN, ok, "токен действует" if ok else "токена нет")
        return {"ok": ok, "message": "вход работает (токен действует)" if ok else "токен не сохранён"}

    def _title_info(self, url):
        p = self.parse_url(url)
        m = re.search(rf"/book/({UUID})", p.get("title_url") or "")
        if not m:
            return super().title_info(url)
        manga = _api(f"/manga/{m.group(1)}")
        chs = self._chapters(manga["id"])
        lst = lambda v: ", ".join(v) if isinstance(v, list) else (v or "")  # noqa: E731
        poster = manga.get("posterId") or manga.get("posterUrl")
        return {"title": manga.get("title") or "", "title_url": f"https://honey-manga.com.ua/book/{manga['id']}",
                "poster_url": f"{CDNS[0]}/public-resources/{poster}" if poster else None,
                "poster_fallback_urls": [f"{c}/public-resources/{poster}" for c in CDNS[1:]] if poster else [],
                "poster_headers": {"Referer": "https://honey-manga.com.ua/"},
                "author": lst(manga.get("authors")) or lst(manga.get("artists")) or None,
                "chapters": len(chs), "volumes": len({c.get("volume") for c in chs if c.get("volume") not in (None, "", 0)}) or None,
                "kind": "title", "adult": bool(manga.get("isAdultCover")) or manga.get("adult") not in (None, "NONE"),
                "extra": {"type": manga.get("type") or "", "status": manga.get("titleStatus") or "",
                          "alt_titles": [manga["alternativeTitle"]] if manga.get("alternativeTitle") else [],
                          "paid_chapters": sum(1 for c in chs if c.get("isMonetized"))}}

    def resolve(self, url, chapter=None, volume=None):
        path = urlparse(url).path
        m_read = re.search(rf"/read/({UUID})/({UUID})", path)
        m_book = re.search(rf"/book/({UUID})", path)
        if m_read and (chapter or volume):
            # ссылка на главу, но в полях указан другой том/глава — ищем по тайтлу
            m_book = re.search(rf"({UUID})$", m_read.group(2))
            m_read = None
        if m_read:
            ch_id, manga_id = m_read.groups()
            ch = _api(f"/v3/chapters/{ch_id}")
            ch = ch.get("data", ch) if isinstance(ch, dict) else ch
            manga = _api(f"/manga/{ch.get('mangaId') or manga_id}")
            return [self._meta(url, manga, ch)]
        if m_book:
            manga = _api(f"/manga/{m_book.group(1)}")
            chs = self._chapters(manga["id"])
            listing = [{"volume": c.get("volume"), "chapter": num(c.get("chapterNum")) +
                        (f".{c['subChapterNum']}" if c.get("subChapterNum") else ""),
                        "title": c.get("title") or "", "paid": bool(c.get("isMonetized")),
                        "url": f"https://honey-manga.com.ua/read/{c['id']}/{manga['id']}"} for c in chs]
            if not chapter and volume:
                chapter = "0-100000"  # весь том
            if not chapter:
                raise NeedChapter(f"Это тайтл «{manga.get('title')}» ({len(chs)} глав). Укажите главу: "
                                  f"--chapter N или диапазон --chapter 1-3.", listing)
            ranges = parse_spec(chapter)
            sel = [c for c in chs if (in_spec(_chnum(c), ranges) or in_spec(c.get("chapterNum"), ranges))
                   and (not volume or in_spec(c.get("volume"), parse_spec(volume)))]
            if not sel:
                raise NeedChapter(f"Глав {chapter}{f' в томе {volume}' if volume else ''} нет в «{manga.get('title')}».",
                                  listing)
            return [self._meta(f"https://honey-manga.com.ua/read/{c['id']}/{manga['id']}", manga, c) for c in sel]
        raise SourceError("honey-manga: нужна ссылка /read/<глава>/<тайтл> или /book/<тайтл>")

    def list_pages(self, meta):
        # платная (isMonetized): всё равно спрашиваем API — с сохранённым входом отдаст, иначе PaidChapter
        frames = _api(f"/v3/chapters/{meta.extra['chapter_id']}/frames")
        frames = frames.get("data", frames) if isinstance(frames, dict) else frames
        if not frames:
            raise SourceError("honey-manga: у главы нет страниц")
        frames = sorted(frames, key=lambda f: f.get("frameIndex", 0))
        pages = []
        for i, f in enumerate(frames, 1):
            du = f["dataUrl"].lstrip("/")
            ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}.get(f.get("contentType"))
            pages.append(PageRef(i, f"{CDNS[0]}/{du}", {"Referer": "https://honey-manga.com.ua/"},
                                 fallback_urls=[f"{c}/{du}" for c in CDNS[1:]], ext=ext, size=f.get("bytes")))
        return pages

    def cover_info(self, source):
        m = re.search(rf"/read/({UUID})/({UUID})", urlparse(source.get("url", "")).path)
        if not m:
            return {"language": "uk"}
        ch = _api(f"/v3/chapters/{m.group(1)}")
        manga = _api(f"/manga/{ch.get('mangaId') or m.group(2)}")
        cn = num(ch.get("chapterNum"))
        if ch.get("subChapterNum"):
            cn += f".{ch['subChapterNum']}"
        return {"language": "uk", "series": manga.get("title") or "", "volume": num(ch.get("volume")),
                "chapter": cn, "authors": ", ".join(manga.get("authors") or []) if isinstance(manga.get("authors"), list)
                else manga.get("authors") or "", "type": manga.get("type") or ""}
