"""hentailib.me — сайт сети lib.social (как mangalib): тот же API api.cdnlibs.org, но Site-Id: 4,
свой CDN картинок (img2h/img3h.hentaicdn.org). Весь код — в mangalib.py (LibSite), здесь только настройки.

Тайтл:  https://hentailib.me/ru/manga/<id>--<slug>[?ui=…]
Глава:  https://hentailib.me/ru/<id>--<slug>/read/v<том>/c<глава>
Вход: карточка и список глав открыты, а страницы главы гостю API не отдаёт (404 «Not Found») — нужен токен
аккаунта lib.social (Authorization: Bearer). Хранится в print_layout/auth/hentailib.me.json (поле token);
если его нет, берётся токен mangalib.me (аккаунт в сети общий).
"""
from __future__ import annotations

import importlib

from . import mangalib as _ml

# горячая перезагрузка идёт по алфавиту: hentailib грузится раньше mangalib, и в работающем сервере в sys.modules
# может лежать старый mangalib без LibSite — тогда перечитываем его сами
if not hasattr(_ml, "LibSite"):
    _ml = importlib.reload(_ml)
LibSite, MangaLib = _ml.LibSite, _ml.MangaLib

AUTH_HINT = ("Войдите на hentailib.me (кнопка «Войти»; аккаунт общий для сети lib.social — тот же, что на mangalib), "
             "подтвердите возраст 18+, затем F12 → Application (Приложение) → Local Storage → https://hentailib.me → "
             "ключ auth → значение token.access_token — вставьте его как токен. Либо F12 → Network → любой запрос к "
             "api.cdnlibs.org → заголовок Authorization: Bearer … (без слова Bearer).")

HENTAILIB = LibSite(
    name="hentailib", domain="hentailib.me", site="https://hentailib.me", site_id="4",
    fallback_servers={"main": "https://img2h.hentaicdn.org", "secondary": "https://img3h.hentaicdn.org",
                      "compress": "https://img3h.hentaicdn.org"},
    auth_hint=AUTH_HINT, signup="https://hentailib.me/", token_domains=("mangalib.me",), guest_404_is_auth=True)


class HentaiLib(MangaLib):
    name = "hentailib"
    domains = ("hentailib.me",)
    needs_account = True
    cfg = HENTAILIB
