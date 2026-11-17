# Адаптеры сайтов (print_layout/sources)

Один сайт = один файл `sources/<site>.py`. Регистрация автоматическая: при импорте пакета находятся все
классы-наследники `Adapter` с непустым `domains` (файлы на `_`, `base.py`, `download.py` пропускаются).
**Без перезапуска:** `get_adapter()` при промахе вызывает `reload_adapters()` — новый файл импортируется, изменённый
(по mtime) перечитывается; ошибка импорта одного адаптера не роняет остальные (`sources.LOAD_ERRORS`). Сервер
интерфейса раз в 10 с проверяет открытые заявки и переводит их в `done`.

Ссылка до адаптера уже нормализована (`normalize_url`: всегда `https://`, хост в нижнем регистре), `match()` тоже
нормализует сам — в адаптере не нужно разбирать `hitomi.la/…` без схемы.

## Интерфейс (`base.py`)
| метод | что делает |
|---|---|
| `domains = ("site.com",)` | домены (поддомены тоже подходят) |
| `match(url) -> bool` | по умолчанию — по `domains` |
| `resolve(url, chapter=None) -> [ChapterMeta]` | метаданные: `folder` (`<slug>-<часть>`), `title`, `reading`, `pause_s`, `extra`, `warnings` |
| `list_pages(meta) -> [PageRef]` | `index` (1…), `url`, `headers`, `fallback_urls`, `ext`, `size`, `width/height` |
| `refresh(meta, page, status) -> PageRef \| None` | необязательно: перевыпустить ссылку после 403/404 |
| `parse_url(url) -> dict` | разбор ссылки для панели: `{"title_url", "volume", "chapter", "kind": "chapter"\|"title"\|"oneshot"}` |
| `title_info(url) -> dict` | карточка тайтла для «+ проект»: `{"title", "title_url", "poster_url", "poster_headers", "author", "chapters", "volumes", "kind", "adult", "extra"}` |

**`parse_url`.** При вставке ссылки панель зовёт `GET /api/parse?url=…` (CLI: `run <url> --parse`) → `parse_url()`
адаптера. Для ссылки на главу (`kind="chapter"`) панель ставит в поле ссылки `title_url`, а поля «Том»/«Глава» заполняет
`volume`/`chapter` (подсвечены зелёным; есть «вернуть ссылку на главу»). Ваншот/галерея: `kind="oneshot"`,
`title_url=None` — поля не трогаются (очищаются). Без скачивания; допустим один лёгкий запрос (honey-manga узнаёт
том/номер по API). По умолчанию (`base.Adapter`) ничего не распознаётся. Поэтому **`resolve(url, chapter=None,
volume=None)`** должен уметь собрать главу из ссылки на тайтл + том + глава (поля панели = `--volume`/`--chapter`),
а для ссылки на главу — если поля указаны, они перекрывают ссылку. Только `volume` (без `chapter`) или диапазоны —
вернуть **все** подходящие главы списком `ChapterMeta` (с заполненным `volume`: по нему run собирает склейку тома
`--merge-volume`). Если нет ни тома, ни главы — `NeedChapter(available)` с `volume` у каждой главы: панель
сгруппирует выбор по томам. Помощники: `parse_spec("1-3,5")`, `in_spec(v, ranges)`.
Сейчас: mangabuff — `/manga/<slug>/<том>/<глава>` → `/manga/<slug>` + том + глава (с томом ссылка строится без
запросов; иначе — по полному списку глав: страница тайтла даёт csrf и `data-id`, затем `POST /chapters/load
{manga_id}` с `X-CSRF-TOKEN` → HTML всех глав; только том/диапазон = все главы тома); honey — `/read/<гл>/<тайтл>` →
`/book/<тайтл>` + том + глава (по API), `/book/` + только том = весь том; hitomi, hentaiukr — ваншоты.

`ChapterMeta` для библиотеки (пишется в `.source.json`): `series` (название тайтла), `volume` (строка или `None` —
без тома), `number` (номер главы), `kind` (`chapter` | `oneshot` | `doujinshi` | `gallery`), `source_id`
(стабильный id главы на сайте, `"<сайт>:<id>"` — по нему ищутся дубли папок). Заполняйте их в `resolve()`.

Ошибки для пользователя: `SourceError` (общая), `NotManga`, `NeedChapter(msg, chapters)`,
**`AuthRequired(msg, domain, kind="cookie"|"token", reason="login"|"paid"|"expired", hint, signup_url)`** — нужен вход
(статус `auth_required`, код выхода 6), `PaidChapter(msg, domain, kind, hint, signup_url)` — то же с `reason="paid"`.
Вход берите из хранилища: `from .. import auth` → `auth.load(DOMAIN)` (`cookie`, `token`, `refresh_token`, `email`,
`password`) или `auth.headers(DOMAIN)`; если сайт отверг сохранённое — `auth.mark_invalid(DOMAIN)` и `AuthRequired(...,
reason="expired")`. Значения никогда не печатать и не класть в `meta.warnings`/исключения. Общий загрузчик сам
превращает HTTP 401 на `list_pages()` в `AuthRequired`.
HTTP: `http_get` / `http_text` (UA браузера, gzip, лимит размера). Имена папок: `slugify()` (укр/рус → латиница).

Скачивание общее (`download.py`): по порядку с паузой `pause_s`, 4 повтора с нарастающей паузой на
сеть/429/5xx, запасные URL, `refresh()` при 403/404, проверка, что это картинка, запись через `.part`,
**пропуск уже скачанных** `NNN.*` (если `size` известен — с проверкой размера), `.source.json` в папке главы.

Необязательно: `cover_info(source)` — по `.source.json` главы вернуть dict для обложки
(`series`, `volume`, `chapter`, `team`, `authors`, `language` = uk|ru|en). Может ходить в сеть; результат кэшируется
в `print_out\a4\<глава>\cover_meta.json`, ошибки не ломают сборку (тогда данные берутся из имени папки).

## Как проверить новый адаптер
```
cd D:\Git\MangaParser
python -m print_layout.run <ссылка> --probe --json   # 1) метаданные + первые URL, ничего не качает
python -m print_layout.run <ссылка> --no-build       # 2) скачать
python -m print_layout.run <ссылка> --json           # 3) скачать (повторно — всё «skipped») и собрать A4
```
Готово, если: `status: ok`, `pages` = числу страниц на сайте, `problems` пуст, контакт-лист выглядит верно.

## Текущие адаптеры
- `hitomi.py` — hitomi.la: `ltn.<CDN_DOMAIN>/galleries/<id>.js` + `gg.js` (перечитывается при 404), Referer, webp, пауза 1 с.
- `honey.py` — honey-manga.com.ua: API `data.api…/v3/chapters/{id}/frames`, CDN hmvolumestorage → nocache; `/book/` требует `--chapter`; платные — `PaidChapter`.
- `hentaiukr.py` — hentaiukr.com: `/(manga|korean|ecchi)/<id>_slug/reader.html`; eroge/video/hanime — `NotManga`.
- `mangabuff.py` — mangabuff.ru: порт `lib/reader.ts`, cookie из `session.txt` (если есть).
- `mangashelter.py` — mangashelter.com (укр., 18+): страницы — JSON `GET /api/manga-pages/<slug>/?offset=&limit=50` (листается по `next_offset`), картинки s3.mangashelter.com (webp). Ваншот `/manga/<slug>/` качается сразу; в серии каждая глава — свой slug (`<корень>`, `<корень>-1`…, список `ul.chapters-list`): страница корня = тайтл → `NeedChapter`/`--chapter`, `/manga/read/<slug>` или страница не первой главы = глава. Входа не нужно.
- `mangainua.py` — manga.in.ua (DLE, укр.): список глав `POST engine/ajax/controller.php?mod=load_chapters`, картинки `GET …?mod=load_chapters_image&news_id=<id главы>` — оба с `user_hash` (= `site_login_hash` страницы) в той же сессии (PHPSESSID). Тайтл `/mangas/<жанр>/<id>-….html` → `NeedChapter`/`--chapter`/`--volume`; глава `/chapters/<id>-….html` — сразу. Пауза 0,8 с между запросами + повтор при HTTP 429 (сайт быстро режет частоту). AJAX бывает пустым для части сетей (из дата-центра — пусто, с домашнего ПК — работает). Входа не нужно (cookie из `auth/manga.in.ua.json` подставляется, если есть).
- `mangalib.py` — mangalib.me (сеть lib.social, рус.): API `api.cdnlibs.org/api` (запасной `api2.mangalib.me`), заголовки `Referer` + `Site-Id: 1`; `/manga/<slug_url>` (карточка), `/chapters` (список), `/chapter?volume=&number=[&branch_id=]` (страницы); CDN из `/constants?fields[]=imageServers`: оригиналы img2.imglib.info (для части сетей 403), запасной ужатый img3.cdnlibs.org (~2000 px) — первый рабочий сервер выбирается пробой. Тайтл `/ru/manga/<id>--<slug>` → `NeedChapter`; глава `/ru/<id>--<slug>/read/v<том>/c<глава>[?bid=]`. Вход не нужен (18+ hideout открыт); 401/403 API → `AuthRequired`/`PaidChapter` (токен Bearer в `auth/mangalib.me.json`, signup_url mangalib.me).
- `hentailib.py` — hentailib.me (сеть lib.social, 18+): тот же код, что mangalib (`LibSite` в `mangalib.py`), `Site-Id: 4`, CDN img2h/img3h.hentaicdn.org. Карточка и список глав открыты (тайтл → `NeedChapter`), а страницы главы гостю API не отдаёт (404 «Not Found») → `AuthRequired` (kind token, signup_url hentailib.me). Токен Bearer — `auth/hentailib.me.json`, если его нет — берётся `auth/mangalib.me.json` (аккаунт в сети общий). Проверено 26.10.2026 с токеном: Private Bunny т.1 гл.1 — 34 стр., 18 листов, RTL; `check_auth` — GET `/api/auth/me`. Ещё один сайт сети = новый `LibSite` + подкласс `MangaLib` (Site-Id см. `/api/constants?fields[]=imageServers`).
- `seimanga.py` — seimanga.me (Grouple, зеркала `1.seimanga.me` и дальше): тайтл `/<slug>`, глава `/<slug>/vol<том>/<глава>`. Список глав в таблице `#chapters-list`. Страницы — `rm_h.readerInit`; у картинок на `one-way.work` query `?t=&h=` отрезается (с ним сайт отвечает чужой картинкой), нужен Referer. `?mtr=true` снимает плашку 18+. Если вместо читалки страница входа — `AuthRequired`, cookie в `auth/seimanga.me.json` (или `auth/<зеркало>.json`).
- `zenko.py` — zenko.online (украинский сайт манги/манхв/комиксов, Next.js SPA, открытый JSON API без авторизации): `GET api.zenko.online/titles/<id>` (name, category MANGA|MANGA_UA|MANHVA|MANHUA|WESTERN_COMICS|COMICS|RANOBE|OTHER, ageLimit 0/16/18, coverImg, teams, writers/painters), `GET /titles/<id>/chapters` (имя главы кодируется `<том>@#%&;№%#&**#!@<глава>[@#%&;№%#&**#!@<название>]`), `GET /chapters/<id>` (`pages[].content` uuid + `order`; 401/403 → `AuthRequired`). Картинки — оригиналы `https://storage.zenko.online/<uuid>` (jpeg/webp, Referer zenko.online; без `?optimizer=…`). Ссылка `/titles/<id>` → `NeedChapter` со списком глав, `/titles/<id>/<chapterId>` → эта глава (`--chapter`/`--volume` тоже работают). RANOBE → `NotManga`. Проверено 29.10.2026 на «Мій хлопець — кіт, якого я прихистив» (тайтл 4318, том 1 гл.1): 16 стр., 9 листов, RTL, ok; `ageLimit>=18` → `adult=True`.

- `mangabuff.py` вход: cookie из `auth/mangabuff.ru.json`, иначе `session.txt`; закрытая глава → `AuthRequired`.
- `honey.py` вход: Firebase ID token (`Authorization: Bearer`), обновление через `refresh_token` или email+пароль.

Коды выхода `run`: 0 ок · 1 проблемы раскладки · 2 ошибка источника/сети · 3 сайт не поддерживается (заявка) ·
4 вебтун · 5 нужна глава · 6 нужен вход (`auth_required`).

## Направление чтения (`reading`)

`ChapterMeta.reading` (`ltr` | `rtl` | `vertical`) пишется в `.source.json`; раскладка в режиме «авто» берёт из него
порядок страниц на листе. Общие функции в `base.py`:

- `reading_for(тип, site_reading=None)` — если сайт сам отдаёт направление (`site_reading`), верим ему; иначе по типу:
  - манхва / маньхуа / маньхва / вебтун / вебкомикс (manhwa, manhua, webtoon) → `vertical`;
  - комикс (в т.ч. западный), OEL-манга, руманга, мальопис, графический роман, артбук, новелла, artistcg/gamecg/imageset → `ltr`;
  - манга / манґа / додзинси / доджінші (manga, doujinshi — японские, в т.ч. в переводе) → `rtl`;
  - пустой или неизвестный тип → `ltr`.
- `reading_by_pages(reading, [(w, h), …])` — уточнение, если сайт отдаёт размеры страниц (≥3; при 1–2 — только если все ≥ 3:1): медиана h/w ≥ 2 →
  `vertical`; тип «вертикальный», но медиана < 1.6 и ни одной страницы длиннее 2:1 → `ltr` (с пояснением в `warnings`).

По адаптерам (ни один из сайтов направление явно не отдаёт):

| адаптер | признак | дальше |
|---|---|---|
| mangabuff | тип со страницы тайтла (`.manga__middle-link` → /types/…: Манга, Манхва, Маньхуа…), кэш на процесс; на быстром пути (том+глава в ссылке) — один запрос за типом; не узнал → `ltr` + warning | `reading_for` |
| honey | `type` тайтла (Манґа, Манхва, Маньхва, Вебкомікс, Мальопис, Графічний роман, Артбук, Новела) | `reading_for` |
| hitomi | `type` галереи (doujinshi/manga → rtl независимо от языка перевода; artistcg/gamecg/imageset/anime → ltr), тег `webtoon` → vertical | + `reading_by_pages` по `files[].width/height` (в resolve) |
| hentaiukr | раздел ссылки: `/manga/` (Манґа) и `/ecchi/` → rtl, `/korean/` («Веб», вебтуны) → vertical | `reading_for` |
| mangashelter | `data-type` читалки (manga, manhwa, manhua, comic) | `reading_for` |
| manga.in.ua | тип в карточке (МАНҐА, МАНХВА, МАНЬХУА, …) | `reading_for` |
| mangalib | `type.label` из API (Манга, OEL-манга, Манхва, Маньхуа, Руманга, Комикс западный) | + `reading_by_pages` по размерам страниц (в `list_pages`) |
| hentailib | как mangalib (`type.label`) | как mangalib |
| zenko | `category` тайтла в API (MANGA, MANGA_UA → manga; MANHVA/MANHUA → вебтун; WESTERN_COMICS/COMICS → комикс) | `reading_for` |
| seimanga | категория `/list/category/…` (Манга, Манхва, …), иначе `data-type` списка глав | + `reading_by_pages` по ширине/высоте из `readerInit` |

Новый адаптер: брать тип/поле направления сайта и звать `reading_for`; если API даёт размеры страниц — ещё `reading_by_pages`.
Уточнение в `list_pages` попадает в `.source.json`, но не в `reading_hint` у `--probe` (тот снимается до `list_pages`).

## Заявки на новый сайт (для бота)
Неподдерживаемый домен → запись в `print_layout/site_requests.json` и (если в `print_layout/config.json` задан
`bot_webhook_url`) POST `Content-Type: application/json; charset=utf-8`:
```json
{
 "type": "manga_site_adapter_request",
 "version": 1,
 "request": {"id": "sr-20261019-031500-mangadex-org", "url": "https://mangadex.org/chapter/…",
             "domain": "mangadex.org", "urls": ["https://mangadex.org/chapter/…"],
             "created_at": "2026-10-19T03:15:00+03:00", "status": "new", "message": "Сайт mangadex.org пока не поддерживается…"},
 "project": {"path": "D:\\Git\\MangaParser", "adapters_dir": "D:\\Git\\MangaParser\\print_layout\\sources",
             "template": "…\\sources\\_template.py", "docs": "…\\sources\\ADAPTERS.md",
             "supported_domains": ["hentaiukr.com", "hitomi.la", "honey-manga.com.ua", "mangabuff.ru"],
             "probe_command": "python -m print_layout.run \"https://mangadex.org/chapter/…\" --probe --json",
             "status_command": "python -m print_layout.site_requests set sr-… in_progress|failed"},
 "machine": "DESKTOP-9M6CN5F",
 "sent_at": "2026-10-19T03:15:01+03:00"
}
```
Ответ 2xx = доставлено (`webhook.sent: true`), иначе ошибка пишется в заявку, повтор — кнопкой в панели или
`python -m print_layout.site_requests resend <id>`. Порядок работы бота: `set <id> in_progress` → адаптер по
`_template.py` → `run … --probe --json` → файл в `sources/` → заявка сама станет `done` (или `set <id> failed --message`).


## title_info: «+ проект» по ссылке

`title_info(url)` вызывается панелью (`GET /api/title-info?url=…`) при создании проекта: пользователь вставляет
ссылку на тайтл или любую главу (можно без https), панель показывает название (редактируемое), обложку, автора,
число глав и томов. Можно ходить в сеть (страница тайтла/API), страницы глав не качать. Поля:

| поле | что |
|---|---|
| `title` | название тайтла с сайта |
| `title_url` | каноническая ссылка на тайтл (её сохраняет проект, по ней работает «Обновить» и поиск дублей) |
| `poster_url`, `poster_fallback_urls`, `poster_headers` | обложка; панель скачивает её сама в `print_out/projects/<id>/poster.jpg` |
| `author` | автор(ы) строкой или `None` |
| `chapters`, `volumes` | число глав и томов (`None`, если неизвестно) |
| `kind` | `title` или `oneshot` |
| `adult` | `True`, если обложка может быть откровенной (сохраняется локально как обычно; флаг для показа) |
| `extra` | тип, статус, год, альтернативные названия, страниц (ваншот), переводчики — что есть |

Реализовано: mangabuff — страница тайтла (`h1.manga__name`, `og:image`, тип/год/статус) + полный список глав
(`/chapters/load`), автора сайт не показывает; honey — API `/manga/<id>` (`posterId` → CDN `public-resources`,
`authors`) + список глав; hitomi — `galleries/<id>.js` (обложка = первая страница, `artists`); hentaiukr —
страница тайтла (`og:image` → `thumbnail/full.webp`, `#author`, `#team`, `#year`) + число страниц из
`reader.html`. По умолчанию (`base.Adapter`) — только `title_url` из `parse_url`, без названия и обложки.
Пример — `_template.py`.


## Вход для title_info/списка глав, check_auth

Всё, что ходит на сайт (`title_info`, `parse_url`, список глав в `resolve`, `list_pages`, `cover_info`), должно
брать сохранённый вход из `auth.load(<домен>)` (заголовок — через `auth.header_cookie()`, он выбрасывает обрезанные
«…» пары). Если без входа сайт отвечает 401/403/404/419, редиректом на вход или заглушкой — `raise AuthRequired(...,
reason="login")` (входа нет) или `reason="expired"` (вход сохранён, но сайт видит гостя); `SourceError` «нет ссылки» —
только если страницы нет и с действующим входом. Если сайт обновляет cookie (`Set-Cookie`), сохраняйте их:
`auth.merge_cookie(домен, {имя: значение})` (пример — `MBSession` в `mangabuff.py`). Метод `check_auth() ->
{"ok", "message"}` (необязательный) проверяет, принимает ли сайт вход; вызывается после сохранения в карточке
«Нужен вход». Значения cookie/токенов нигде не выводить.
