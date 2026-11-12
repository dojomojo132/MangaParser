# MangaParser

Локальный инструмент Виталия: скачивание манги с сайтов, обработка страниц
(descreen, апскейл, кривые, дизеринг), раскладка на листы A4 (тетради, буклеты,
ручной дуплекс) и печать через локальную веб-панель на Windows.

## Состав

- `print_layout/` — основная часть на Python: веб-панель, библиотека проектов,
  адаптеры сайтов (`sources/`), конвейер обработки (`pipeline.py`), раскладка
  (`layout.py`, `pipe_layout.py`), печать и дуплекс (`printing.py`, `duplex.py`).
  Подробная документация — `print_layout/README.md`, адаптеры — `print_layout/sources/ADAPTERS.md`.
- `app/`, `lib/`, `components/` — старый загрузчик на Next.js (порт 43123, `npm install && npm run dev`).
- `extension/`, `extension-firefox/` — расширения браузера для передачи сессии.

## Запуск панели

```bash
pip install -r requirements.txt
python -m print_layout.server
```

Панель открывается на http://127.0.0.1:43125. На ПК Виталия есть `print-ui.bat`,
`open-print-ui.ps1` и `restart-ui.ps1` (перезапуск только когда `/api/busy` свободен).

Печать (`win32print`, `pywin32`) и апскейл (`realesrgan-ncnn-vulkan.exe`,
`D:\Tools\upscale\resrgan`) работают только на Windows-ПК. Дизеринг Jarvis:
`print_layout/jarvis.c` (собранный `jarvis.exe` лежит рядом).

Тесты: `python print_layout/tests/smoke_api.py` (smoke API панели).

## Где данные

Данных в репозитории нет — только код. На ПК тяжёлые папки вынесены на диск F
и подключены в проект через junction:

- `downloads` → `F:\MangaParser_data\downloads` (скачанные главы)
- `downloads_up` → `F:\MangaParser_data\downloads_up` (кеш конвейера)
- `print_out\...` (листы A4, очередь, библиотека) — локально/на F

Не коммитить: `print_layout/auth/`, `print_layout/config.json`,
`print_layout/site_requests.json`, учётные файлы сайтов, `.mobile_pin`, cookies,
токены. Всё это перечислено в `.gitignore`.

## Порядок правок

Правки делаются в репозитории, а на ПК переносятся через `_wip_`-копии и smoke,
с бэкапами `.bak-<дата>`, и подменяются в живой панели только после подтверждения.

## Старый загрузчик MangaBuff (Next.js)


Одна локальная страница: поле для ссылки на главу и кнопка «Скачать». Картинки ридера сохраняются по порядку в папку `downloads/<глава>/` файлами `001`, `002` и дальше, с расширением самой картинки.

## Запуск

```bash
npm install
npm run dev
```

Откройте адрес, который напечатает сервер (порт 43123). Вставьте ссылку, например `https://mangabuff.ru/manga/vetrolom/20/182`, и нажмите «Скачать».

Перед скачиванием приложение само читает cookie `mangabuff.ru` из Chrome, Edge, Яндекс Браузера или Chromium на Windows и записывает их в `session.txt`. Браузер для этого не запускается. Достаточно одие раз войти на сайт в одном из этих браузеров.

Если таких cookie нет, страница просит войти и не создаёт пустую папку. `session.txt` и `downloads/` в git не попадают.

Картинки берутся из HTML главы: теги `img` внутри ридера (`.reader__item`, `.reader-item`, `.reader__pages`) в порядке разметки. Адрес страницы — `data-src`, а если его нет — `src`.

Расшифровка cookie проверяется фикстурой, без живого браузера:

```bash
npm test
```

Читаются cookie формата v10: ключ из `Local State` снимается через DPAPI, значение — AES-GCM. Защиту Chrome v20 (app-bound) приложение не открывает и к браузеру не подключается.
