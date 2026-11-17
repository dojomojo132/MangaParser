"""Общий интерфейс адаптеров сайтов.

Адаптер = класс с полями name/domains и методами:
  match(url) -> bool                 подходит ли ссылка
  resolve(url, chapter=None) -> list[ChapterMeta]   что это за глава(ы); папка, заголовок
  list_pages(meta) -> list[PageRef]  ссылки на страницы по порядку
  refresh(meta, page, status) -> PageRef | None   (необязательно) новая ссылка после 403/404
Ошибки для пользователя — SourceError и наследники (текст сразу понятен Виталию).
"""
from __future__ import annotations

import gzip
import re
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from urllib.parse import urlparse

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")


class SourceError(Exception):
    """Понятная ошибка источника (выводится как есть)."""
    code = "source_error"


class NotManga(SourceError):
    code = "not_manga"


class NeedChapter(SourceError):
    """Ссылка на тайтл: нужно выбрать главу (--chapter N или диапазон)."""
    code = "need_chapter"

    def __init__(self, msg: str, chapters: list[dict]):
        super().__init__(msg)
        self.chapters = chapters


class UnsupportedSite(SourceError):
    code = "unsupported_site"


class AuthRequired(SourceError):
    """Глава/сайт требуют входа. Отдельный статус auth_required (код выхода 6), а не общий source_error.

    domain  — ключ хранилища print_layout/auth/<domain>.json
    kind    — что вставлять: "cookie" | "token" (можно оба, через запятую)
    reason  — "login" (нужен вход) | "paid" (платная/донатная глава: вход + покупка) | "expired" (сохранённый вход
              протух/не подошёл)
    hint    — как достать cookie/токен (показывается в UI и CLI)
    """
    code = "auth_required"

    def __init__(self, msg: str, domain: str = "", kind: str = "cookie", reason: str = "login", hint: str = "",
                 signup_url: str = ""):
        super().__init__(msg)
        self.domain, self.kind, self.reason, self.hint, self.signup_url = domain, kind, reason, hint, signup_url

    def info(self) -> dict:
        from .. import auth as _auth  # ленивый импорт: base не зависит от хранилища при загрузке
        return {"domain": self.domain, "kind": self.kind, "reason": self.reason, "hint": self.hint,
                "signup_url": self.signup_url, "saved": _auth.status(self.domain)}


class PaidChapter(AuthRequired):
    """Платная (донатная) глава: нужен вход аккаунтом, у которого глава открыта."""

    def __init__(self, msg: str, domain: str = "", kind: str = "token", hint: str = "", signup_url: str = ""):
        super().__init__(msg, domain, kind, "paid", hint, signup_url)


@dataclass
class PageRef:
    index: int                  # 1, 2, 3… -> 001.ext
    url: str
    headers: dict = field(default_factory=dict)
    fallback_urls: list = field(default_factory=list)
    ext: str | None = None      # ожидаемое расширение, если известно
    size: int | None = None     # ожидаемый размер в байтах, если известен
    width: int | None = None
    height: int | None = None


@dataclass
class ChapterMeta:
    site: str
    url: str                    # исходная ссылка
    folder: str                 # имя папки в downloads/  (<slug>-<часть>)
    title: str = ""
    reading: str = "ltr"        # ltr | rtl | vertical — по reading_for(); раскладка «авто» берёт порядок страниц отсюда
    pause_s: float = 0.4        # пауза между картинками
    extra: dict = field(default_factory=dict)
    warnings: list = field(default_factory=list)
    # для библиотеки (проект → том → глава); пишутся в .source.json
    series: str = ""            # название тайтла как на сайте
    volume: str | None = None   # номер тома строкой; None — без тома (ваншот/додзинси)
    number: str | None = None   # номер главы строкой
    kind: str = ""              # chapter | oneshot | doujinshi | gallery
    source_id: str = ""         # стабильный id главы на сайте (для поиска дублей папок)


class Adapter:
    name = "base"
    domains: tuple = ()
    needs_account = False  # True — страницы главы только с cookie/токеном аккаунта: без второго адреса и без параллели

    def match(self, url: str) -> bool:
        host = (urlparse(normalize_url(url)).hostname or "").lower()
        return any(host == d or host.endswith("." + d) for d in self.domains)

    def resolve(self, url: str, chapter: str | None = None, volume: str | None = None) -> list[ChapterMeta]:
        """chapter — номер/диапазон главы (поле «Глава», --chapter), volume — номер тома (поле «Том», --volume).
        Оба необязательны: для ссылки на главу берутся из самой ссылки."""
        raise NotImplementedError

    def parse_url(self, url: str) -> dict:
        """Разбор ссылки для панели (без скачивания; можно один лёгкий запрос к API):
        {"title_url": ссылка на тайтл | None, "volume": "17" | None, "chapter": "142" | None,
         "kind": "chapter" | "title" | "oneshot"}.
        Панель при вставке ссылки на главу ставит в поле ссылки title_url и заполняет «Том»/«Глава»;
        ваншоты (kind="oneshot", title_url=None) поля не заполняют. По умолчанию — ничего не распознано."""
        return {"title_url": None, "volume": None, "chapter": None, "kind": "unknown"}

    def title_info(self, url: str) -> dict:
        """Карточка тайтла для «+ проект» (сеть разрешена, без скачивания страниц):
        {"title": название, "title_url": ссылка на тайтл, "poster_url": обложка | None,
         "poster_headers": {...} (Referer и т.п. для скачивания обложки), "author": str | None,
         "chapters": int | None, "volumes": int | None, "kind": "title" | "oneshot",
         "adult": bool (обложка может быть откровенной), "extra": {type, status, year, alt_titles, pages …}}.
        По умолчанию — только то, что даёт parse_url (без названия и обложки)."""
        p = self.parse_url(url) or {}
        return {"title": None, "title_url": p.get("title_url") or url, "poster_url": None, "poster_headers": {},
                "author": None, "chapters": None, "volumes": None, "kind": p.get("kind") or "unknown",
                "adult": False, "extra": {}}

    def check_auth(self) -> dict | None:
        """Проверить, принимает ли сайт сохранённый вход: {"ok": bool, "message": str} (без значений) или None,
        если сайт входа не требует/проверка не реализована. Вызывается после «Сохранить» в карточке «Нужен вход»."""
        return None

    def list_pages(self, meta: ChapterMeta) -> list[PageRef]:
        raise NotImplementedError

    def refresh(self, meta: ChapterMeta, page: PageRef, status: int) -> PageRef | None:
        return None

    def cover_info(self, source: dict) -> dict:
        """(необязательно) Данные для обложки по .source.json главы: series, volume, chapter, team,
        authors, language (uk|ru|en). Может ходить в сеть; ошибки ловит вызывающий."""
        return {}


# ---------- ссылки ----------
_ZW = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"), None)
_SCHEME_JUNK = re.compile(r"^(?:h?t?t?ps?|hxxps?)?:?/{2,}", re.I)   # //x, ttps://x, https//x, https:///x
_SCHEME_HALF = re.compile(r"^(?:h?t?tps?|hxxps?):/?(?=[^/])", re.I)  # https:/x, http:x
_HOSTLIKE = re.compile(r"^(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]+(?::\d+)?(?:[/?#]|$)", re.I)


def normalize_url(raw) -> str:
    """Чинит ссылку, скопированную «как попало», до подбора адаптера.

    ' hitomi.la/reader/1.html ' -> 'https://hitomi.la/reader/1.html'; '//site/x' -> 'https://site/x';
    'www.honey-manga.com.ua/…' -> 'https://www.honey-manga.com.ua/…'; 'http://…' -> 'https://…' (все наши сайты на https);
    '<https://…>', "'…'", 'ttps://…', 'https//…' тоже. Хост — в нижнем регистре. Если на ссылку не похоже —
    возвращает очищенную строку как есть (тогда адаптер скажет, что не так).
    """
    s = str(raw or "").translate(_ZW).strip()
    s = s.strip("<>\"'`«»“”‘’ \t\r\n")
    if not s:
        return ""
    s = s.split()[0] if re.match(r"^\S+\s+\S", s) and "://" in s.split()[0] else re.sub(r"\s+", "", s)
    s = s.rstrip(".,;!")
    s = s.replace("\\", "/") if s.lower().startswith(("http:\\", "https:\\")) else s
    low = s.lower()
    if low.startswith(("http://", "https://")):
        rest = s.split("://", 1)[1]
    elif _SCHEME_JUNK.match(s):
        rest = _SCHEME_JUNK.sub("", s, count=1)
    elif _SCHEME_HALF.match(s):
        rest = _SCHEME_HALF.sub("", s, count=1)
    elif _HOSTLIKE.match(s):
        rest = s
    else:
        return s
    rest = rest.lstrip("/")
    host, sep, tail = re.match(r"^([^/?#]*)([/?#]?)(.*)$", rest, re.S).groups()
    host = host.lower().rstrip(".")
    if "@" in host:  # user:pass@host — не наш случай, отрезаем
        host = host.rsplit("@", 1)[1]
    return f"https://{host}{sep}{tail}" if host else s


def url_domain(url: str) -> str:
    """Домен без www. для ключей (auth/<домен>.json, заявки на адаптер)."""
    host = (urlparse(normalize_url(url)).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


# ---------- HTTP ----------
class HttpError(Exception):
    def __init__(self, status: int, url: str, body: bytes = b""):
        super().__init__(f"HTTP {status}: {url}")
        self.status, self.url, self.body = status, url, body


def http_get(url: str, headers: dict | None = None, timeout: float = 60, limit: int = 80 * 1024 * 1024):
    """GET -> (bytes, content_type). HttpError для 4xx/5xx, OSError для сети."""
    h = {"User-Agent": UA, "Accept": "*/*", "Accept-Language": "uk,ru;q=0.9,en;q=0.8",
         "Accept-Encoding": "gzip"}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read(limit + 1)
            if len(data) > limit:
                raise SourceError(f"Ответ больше {limit // 2**20} МБ: {url}")
            if r.headers.get("Content-Encoding") == "gzip":
                data = gzip.decompress(data)
            return data, (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    except urllib.error.HTTPError as e:
        try:
            body = e.read(20000)
        except Exception:
            body = b""
        raise HttpError(e.code, url, body) from None
    except (urllib.error.URLError, socket.timeout, ConnectionError) as e:
        raise OSError(f"сеть: {getattr(e, 'reason', e)} ({urlparse(url).hostname})") from None


def http_post(url: str, data: bytes, headers: dict | None = None, timeout: float = 30) -> bytes:
    """POST -> bytes. HttpError при 4xx/5xx. Тело запроса и ответа не логируется."""
    h = {"User-Agent": UA, "Accept": "*/*"}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read(5 * 1024 * 1024)
    except urllib.error.HTTPError as e:
        try:
            body = e.read(20000)
        except Exception:
            body = b""
        raise HttpError(e.code, url.split("?", 1)[0], body) from None
    except (urllib.error.URLError, socket.timeout, ConnectionError) as e:
        raise OSError(f"сеть: {getattr(e, 'reason', e)} ({urlparse(url).hostname})") from None


def http_text(url: str, headers: dict | None = None, timeout: float = 60) -> str:
    data, _ = http_get(url, headers, timeout)
    return data.decode("utf-8", "replace")


def parse_spec(spec) -> list[tuple[float, float]]:
    """'5' | '1-3' | '1,4,7-9' -> [(lo, hi)]"""
    out = []
    for part in str(spec).replace(" ", "").split(","):
        if not part:
            continue
        lo, _, hi = part.partition("-")
        out.append((float(lo), float(hi or lo)))
    return out


def in_spec(value, ranges) -> bool:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return False
    return any(lo <= v <= hi for lo, hi in ranges)


# ---------- направление чтения ----------
# Правило (см. ADAPTERS.md «Направление чтения»): если сайт сам отдаёт направление — верим ему; иначе по типу:
# японская манга/додзинси -> rtl; манхва/маньхуа/вебтун/вебкомикс -> vertical (если страницы не лента — ltr);
# комиксы, OEL, руманга, мальопис, артбуки и всё прочее -> ltr.
READINGS = ("ltr", "rtl", "vertical")
_RD_VERT = re.compile(r"манхв|маньхв|маньху|манху|manhwa|manhua|manxva|manxua|webtoon|вебтун|веб-?комікс|"
                      r"веб-?комикс|webcomic", re.I)
_RD_LTR = re.compile(r"\boel\b|oel-|руманга|rumanga|комикс|комікс|comic|мальопис|maliopys|графічн|графическ|"
                     r"артбук|artbook|western|новел|ранобэ|novel|artistcg|gamecg|imageset", re.I)
_RD_RTL = re.compile(r"манга|manga|додзинси|додзінсі|доджінш|доджинс|doujin|dojin|dōjin", re.I)


def reading_for(kind=None, site_reading=None, default: str = "ltr") -> str:
    """Направление чтения по типу тайтла с сайта ('Манга', 'Манхва', 'manhwa', 'Комикс западный', 'doujinshi' …).
    site_reading — направление, если сайт отдаёт его сам ('rtl'|'ltr'|'vertical' или 'right_to_left' и т.п.):
    ему верим. Неизвестный/пустой тип -> default."""
    sr = str(site_reading or "").strip().lower().replace("-", "_")
    if sr:
        if sr in READINGS:
            return sr
        if sr in ("right_to_left", "righttoleft", "r2l", "rl", "japanese"):
            return "rtl"
        if sr in ("left_to_right", "lefttoright", "l2r", "lr"):
            return "ltr"
        if sr in ("vertical", "webtoon", "scroll", "top_to_bottom", "ttb"):
            return "vertical"
    s = str(kind or "").strip().lower().replace("ґ", "г")
    if not s:
        return default
    if _RD_VERT.search(s):
        return "vertical"
    if _RD_LTR.search(s):
        return "ltr"
    if _RD_RTL.search(s):
        return "rtl"
    return default


def reading_by_pages(reading: str, sizes) -> tuple[str, str | None]:
    """Уточнить по размерам страниц [(w, h), …] (если сайт их отдаёт): длинная лента (медиана h/w >= 2) ->
    vertical; «вертикальный» тип, но все страницы обычные (медиана < 1.6 и ни одной длиннее 2:1) -> ltr.
    -> (reading, пояснение | None). 1–2 страницы — только «все ≥ 3:1» -> vertical."""
    r = [h / w for w, h in sizes or [] if w and h]
    if not r:
        return reading, None
    if len(r) < 3:  # глава из 1–2 картинок: лентой считаем, только если все они явно длинные (≥ 3:1)
        if reading != "vertical" and min(r) >= 3.0:
            return "vertical", f"страницы — длинная лента (h/w ≈ {min(r):.1f}) → vertical"
        return reading, None
    med = sorted(r)[len(r) // 2]
    if reading != "vertical" and med >= 2.0:
        return "vertical", f"страницы — длинная лента (h/w ≈ {med:.1f}) → vertical"
    if reading == "vertical" and med < 1.6 and max(r) < 2.0:
        return "ltr", f"тип вебтун, но страницы обычные (h/w ≈ {med:.1f}) → ltr"
    return reading, None


# ---------- имена папок ----------
_TR = dict(zip("абвгґдеєжзиіїйклмнопрстуфхцчшщьюяыэёъ",
               ["a", "b", "v", "h", "g", "d", "e", "ie", "zh", "z", "y", "i", "i", "i", "k", "l", "m", "n", "o",
                "p", "r", "s", "t", "u", "f", "kh", "ts", "ch", "sh", "shch", "", "iu", "ia", "y", "e", "e", ""]))


def slugify(text: str, maxlen: int = 50) -> str:
    out = "".join(_TR.get(c, c) for c in text.lower())
    out = re.sub(r"[^a-z0-9]+", "-", out).strip("-")
    return out[:maxlen].strip("-")


def num(v) -> str:
    """5 -> '5', 5.5 -> '5.5'"""
    try:
        f = float(v)
        return str(int(f)) if f == int(f) else str(f)
    except (TypeError, ValueError):
        return str(v)
