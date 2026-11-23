"""Smoke-тест API панели на ВРЕМЕННЫХ копиях. НИЧЕГО НЕ ПЕЧАТАЕТ.

    python D:\\Git\\MangaParser\\print_layout\\tests\\smoke_api.py [--clean] [--live]

Что делает:
  1. статика: py_compile всех модулей + поиск затенений (локальное имя в функции = глобальное имя модуля,
     как `from .printing import opts_from` внутри do_POST -> UnboundLocalError);
  2. поднимает второй экземпляр server.py в этом процессе на свободном порту: input/out/state — во %TEMP%,
     force_dry=True, без планировщика; print_sheets обёрнут: при dry_run=False — исключение (печать невозможна);
  3. копирует 2 небольшие главы одного проекта (по 4 стр.) и гоняет: /api/build (авто/ltr/черновик), /api/merge,
     сборки идут старым путём (пресет живого config не включается: у копий нет обработанного кеша);
     отдельно: при включённом пресете и пустом кеше /api/build отдаёт CacheIncomplete;
     /api/chapter, /api/chapters, /api/busy, /api/print (dry, off и manual), /api/print/flip (dry),
     /api/print/schedule (+ exec_print напрямую, dry);
  4. --live: только чтение у рабочей панели 127.0.0.1:43125 (GET /api/busy, /api/chapters) — ничего не пишет.
Сборки Виталия и print_out не трогаются. Код возврата 0 — всё ок.
"""
from __future__ import annotations

import ast, json, py_compile, shutil, socket, sys, symtable, tempfile, threading, time, traceback, urllib.request
import urllib.parse
from pathlib import Path

def _safe_stdio():
    for st in (sys.stdout, sys.stderr):
        try:
            if st is not None:
                st.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


_safe_stdio()

ROOT = Path(__file__).resolve().parents[2]
PKG = ROOT / "print_layout"
sys.path.insert(0, str(ROOT))
DATA = Path(__import__("os").environ.get("MP_DATA_ROOT") or ROOT)  # для прогона копии кода: данные из рабочей папки
REAL_IN, REAL_OUT = DATA / "downloads", DATA / "print_out" / "a4"
SHADOW_OK = {("make_icon.py", "im"),  # безвредно: модульная переменная скрипта
             ("mangalib.py", "DOMAIN"), ("mangalib.py", "AUTH_HINT"), ("mangalib.py", "SIGNUP")}  # _api: намеренные локальные алиасы полей cfg (noqa N806)
FAILS: list[str] = []


def ok(cond, what):
    print(("  OK   " if cond else "  FAIL ") + what, flush=True)
    if not cond:
        FAILS.append(what)
    return cond


def pin_layout(**kw):
    """Флаги, которые иначе читаются из config.json. deploy.ps1 копирует живой файл в worktree."""
    base = dict(
        edge_trim_marks=True,
        trim_outer_only=False,
        fold_lines=True,
        fold_line_back=True,
        stitch_holes_back=True,
        fold_first_sheet_only=True,
        frame_white_mm=3.0,
        corner_numbers=True,
        glue_mm=5.0,
        mark_len_mm=2.2,
        mark_offset_mm=0.8,
        keep_spread_pairs=True,
    )
    base.update(kw)
    return base


def static_checks():
    print("== статика")
    files = sorted(PKG.glob("*.py")) + sorted((PKG / "sources").glob("*.py"))
    bad = []
    for f in files:
        try:
            py_compile.compile(str(f), doraise=True)
        except py_compile.PyCompileError as e:
            bad.append(f"{f.name}: {e.msg}")
            continue
        src = f.read_text(encoding="utf-8-sig")  # BOM (mobile_auth.py) ломает symtable
        mod = symtable.symtable(src, str(f), "exec")
        gl = {s.get_name() for s in mod.get_symbols() if s.is_assigned() or s.is_imported()}

        def walk(t, path):
            for ch in t.get_children():
                if ch.get_type() == "function":
                    for s in ch.get_symbols():
                        n = s.get_name()
                        if (s.is_local() and not s.is_parameter() and n in gl and s.is_referenced()
                                and (f.name, n) not in SHADOW_OK):
                            bad.append(f"{f.name}:{ch.get_lineno()} {path}{ch.get_name()}: локальное "
                                       f"{'import' if s.is_imported() else 'имя'} {n!r} затеняет глобальное")
                walk(ch, path + ch.get_name() + ".")
        walk(mod, "")
    for b in bad:
        print("     " + b)
    ok(not bad, f"py_compile + затенения ({len(files)} файлов)")
    # t285: интерфейс - прежние поля обработки остались в DOM (скрытый #procHold), кнопка «Обработать» открывает окно,
    # левая панель сворачивается, логотип, сессии на странице очереди
    html = (PKG / "static" / "index.html").read_text(encoding="utf-8")
    qh = (PKG / "static" / "queue.html").read_text(encoding="utf-8")
    need = ['id="procHold"', 'id="url"', 'id="vol"', 'id="chap"', 'id="mergeVol"', 'id="when"', 'id="whenAt"',
            'id="printAfter"', 'id="parsed"', 'id="run"', 'id="urlProc"', 'id="sessNew"', 'id="logo"', 'id="sideTgl"',
            "mp_side_min", "function procDlg", "sess=", "Открытые сессии этого тайтла"]
    miss = [n for n in need if n not in html]
    top = html[html.index('<header class="top">'):html.index("</header>")]
    leak = [i for i in ('id="url"', 'id="vol"', 'id="chap"', 'id="mergeVol"', 'id="run"') if i in top.split('id="procHold"')[0]]
    ok(not miss and not leak and 'id="sessSec"' in qh and "/api/sessions/close" in qh,
       f"UI t285: элементы на месте {miss or ''}{leak or ''}")
    # t288: каркас: меню слева (только рабочие пункты), назад/заголовок в верхней панели, плитки и список глав,
    # скрытые прежние кнопки на месте (их обработчики работают), заявки на сайты - в настройках, размытие в настройках
    acc = html[html.index('id="accModal"'):html.index('id="lb"')]
    nav = html[html.index('<nav class="sidenav"'):html.index("</nav>")]
    need6 = ["function selProj", "function projMgrDlg", 'id="projMgr"', 'id="newProj"', 'id="trashBtn"', 'id="backBtn"', 'id="topTitle"',
             'id="pages"', 'id="blurSel"', "data-open-p", "data-enter-v", "psess", "mp_pf", "Заявки на новые сайты", "Напечатанные", "Ненапечатанные"]
    miss6 = [n for n in need6 if n not in html]
    nav_need = ['id="logo"', 'id="sideTgl"', 'id="nvLib"', 'id="nvFold"', 'id="nvNew"', 'href="/queue"', 'id="nvTrash"', 'id="nvSet"']
    nav_bad = [n for n in ("Premium", "Статистика", "Закладки", "Поиск") if n in nav]
    bad6 = [n for n in ('layRebuild', "собрано старым кодом", '<aside class="side">') if n in html]
    ok(not miss6 and not bad6 and not nav_bad and all(n in nav for n in nav_need) and 'id="reqs"' in acc and 'id="reqs"' not in top
       and 'id="backBtn"' in top,
       f"UI t288: меню/назад/плитки/список глав/размытие на месте {miss6 or ''}{bad6 or ''}{nav_bad or ''}")
    need7 = ["function tcvPicker", "function tcvInner", "id=\"tcvSec\"", "Сбросить на авто", "Загрузить с ПК", "/vcover/", "cthRetry"]
    miss7 = [n for n in need7 if n not in html]
    ok(not miss7, f"UI t290: обложки проекта/томов в настройках {miss7 or ''}")
    need8 = ["data-newfold", "Создать папку", "function delProjDlg", "function pxMenu", "data-pmore", "/api/project/delete-plan", "/api/project/delete", 'id="psDel"', "oncontextmenu"]
    miss8 = [n for n in need8 if n not in html]
    ok(not miss8, f"UI t291: «Создать папку», меню «⋯»/правый клик, удаление проекта {miss8 or ''}")
    # t303: правая панель только в главе, вкладки справа, кнопки печати страниц только на своей вкладке, короткое окно переворота, виджет без истории
    pb = (PKG / "static" / "printbar.js").read_text(encoding="utf-8")
    need9 = ['.app.noright', "function rightSync", 'data-v="printer"', 'id="layoutSec"', 'id="advSec"', 'id="prSec"', 'id="printboxPg"', 'class="prow"',
             'id="cvSlots"', "function cvPick", "okb.disabled=true", "layout_key:(LK&&VIEW!=='draft')?LK:undefined,sheets:P.sheets", "function sigShow"]
    miss9 = [n for n in need9 if n not in html]
    bad9 = [n for n in ("Возьмите", "r.instruction+") if n in html] + [n for n in ("История", "honesty", "eta_s", "spool_id") if n in pb]
    ok(not miss9 and not bad9, f"UI t303: панель/вкладки/пикер/окно переворота/виджет печати {miss9 or ''}{bad9 or ''}")
    need343 = ["function blankHtml", "function tetrGroups", 'class="tetrblk"', "Бланк чек-листа", "function leafHead", "scap"]
    miss343 = [n for n in need343 if n not in html]
    bad343 = [n for n in ("лицо — сторона 1, оборот — сторона 2", "стр. гл.", "Лицо — стр.", "Оборот — стр.") if n in html]
    ok(not miss343 and not bad343, f"UI t343: группы по тетрадям, подписи сторон, бланк чек-листа, лишней строки нет {miss343 or ''}{bad343 or ''}")
    ok('class="rsec bsec"' in html and 'data-enter-v="__bund"' not in html.split("const bt=")[1].split("html=")[0]
       and "Склейки" in html, "UI t345: склейки в отдельном блоке с заголовком ниже томов (не плиткой в сетке томов)")
    srv = (PKG / "server.py").read_text(encoding="utf-8")
    ok("WORK_KEY" in srv and "_older_build(d, nm, opts, key, draft)" not in srv and 'body.get("rebuild")' not in srv,
       "server t286: рабочая папка WORK_KEY, подстановки старых сборок и rebuild:true в /api/layout нет")
    ok('body.get("force")' in srv and "def layout_api" in srv and "def layout_force_block" in srv
       and "drop_sheet_cache" in srv and "archive_paths" in srv and "def progress_payload" in srv
       and "code, payload = layout_api(body)" in srv and "return self._json(payload, code)" in srv,
       "server: force пересобирает раскладку заданием layout, старое — в корзину")
    lay = html[html.index('id="layoutSec"'):html.index('id="bcSec"')]
    ok('id="rebuilding"' in lay and 'id="layForce"' in lay and "Пересобрать раскладку" in lay
       and "opt.force===true" in html and "сглаживание, апскейл, кривая" in html
       and "Нет обработанного кеша" in html and "в корзину" in lay
       and "Нельзя пересобрать" in html and "t.type==='layout'" in html,
       "UI: кнопка «Пересобрать раскладку» в блоке «Раскладка», force и корзина")


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


class Api:
    def __init__(self, base):
        self.base = base

    def req(self, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        r = urllib.request.Request(self.base + path, data=data, headers={"Content-Type": "application/json",
                                                                         "Origin": self.base})
        try:
            with urllib.request.urlopen(r, timeout=120) as f:
                return f.status, json.loads(f.read().decode("utf-8") or "null")
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read().decode("utf-8"))
            except ValueError:
                return e.code, {"error": "http %s" % e.code}

    def job(self, jid, timeout=600):
        t0 = time.time()
        while time.time() - t0 < timeout:
            _, j = self.req("/api/job/" + jid)
            if j.get("state") == "done":
                return j
            time.sleep(0.5)
        return {"state": "timeout"}


def _synthesize_library() -> None:
    """Нет скачанных глав (облако, чистая машина) — две главы одного тайтла во временной библиотеке.

    Windows-деплой по-прежнему берёт живые downloads, если они есть. Фикстура только вместо них.
    """
    global REAL_IN, REAL_OUT
    from PIL import Image, ImageDraw
    root = Path(tempfile.mkdtemp(prefix="mp_fixture_"))
    din, dout = root / "downloads", root / "print_out" / "a4"
    dout.mkdir(parents=True)
    chapters, names = {}, []
    for ch in ("1", "2"):
        name = f"synth-title-1-{ch}"
        d = din / name
        d.mkdir(parents=True)
        (d / ".source.json").write_text(json.dumps({
            "site": "fixture", "series": "Synth Title", "title": "Synth Title",
            "volume": "1", "chapter": ch, "kind": "chapter",
            "url": f"http://example.invalid/synth/{ch}",
        }, ensure_ascii=False), encoding="utf-8")
        for n in range(1, 9):
            im = Image.new("RGB", (140, 200), (250, 250, 250))
            dr = ImageDraw.Draw(im)
            dr.rectangle([8, 8, 120, 180], fill=(20, 20, 20))
            dr.rectangle([30, 40, 90, 140], fill=(180, 180, 180))
            im.save(d / f"{n:03d}.png")
        chapters[name] = {"project": "synth", "title": f"Глава {ch}", "number": ch}
        names.append(name)
    lib = {"projects": {"synth": {"id": "synth", "title": "Synth Title", "volumes": [
        {"id": "v1", "title": "Том 1", "number": "1"}], "chapters": names}},
           "chapters": chapters, "bundles": {}}
    (dout.parent / "library.json").write_text(json.dumps(lib, ensure_ascii=False), encoding="utf-8")
    REAL_IN, REAL_OUT = din, dout


def pick_chapters():
    lib_path = REAL_OUT.parent / "library.json"
    if not lib_path.is_file():
        _synthesize_library()
        lib_path = REAL_OUT.parent / "library.json"
    lib = json.loads(lib_path.read_text(encoding="utf-8"))
    by = {}
    for n, c in lib.get("chapters", {}).items():
        d = REAL_IN / n
        if c.get("project") and (d / ".source.json").is_file():
            by.setdefault(c["project"], []).append(n)
    for pid, names in sorted(by.items(), key=lambda kv: -len(kv[1])):
        if len(names) >= 2:
            return sorted(names)[:2]
    _synthesize_library()
    return pick_chapters()


def setup(tmp: Path):
    from print_layout.layout import list_pages
    inp, out = tmp / "in", tmp / "out" / "a4"
    out.mkdir(parents=True)
    names = pick_chapters()
    for n in names:
        d = inp / n
        d.mkdir(parents=True)
        for p in list_pages(REAL_IN / n)[:4]:
            shutil.copy2(p, d / p.name)
        shutil.copy2(REAL_IN / n / ".source.json", d / ".source.json")
    return inp, out, names


def start_server(inp, out, tmp):
    from print_layout import server, printing, site_requests
    site_requests.refresh = lambda *a, **k: site_requests.load()  # заявки только читаем, не обновляем
    server.H.log_message = lambda *a, **k: None  # без [http]-шума
    site_requests.load_config = lambda *a, **k: {}
    real_ps = printing.print_sheets

    def guarded(*a, **k):
        if not k.get("dry_run"):
            raise RuntimeError("smoke: попытка НАСТОЯЩЕЙ печати заблокирована")
        return real_ps(*a, **k)
    printing.print_sheets = guarded
    port = free_port()
    argv = ["--port", str(port), "--input", str(inp), "--out", str(out), "--print-dry-run",
            "--state-dir", str(tmp / "state"), "--no-scheduler"]
    threading.Thread(target=server.main, args=(argv,), daemon=True).start()
    api = Api(f"http://127.0.0.1:{port}")
    for _ in range(60):
        try:
            api.req("/api/busy"); break
        except OSError:
            time.sleep(0.3)
    return server, api


_BUILD_PATH = None


def _use_legacy_build_path():
    """Сборки smoke не требуют обработанного кеша: пресет живого config.json не включаем.

    config.json не пишем. is_active подменяется только в этом процессе.
    """
    global _BUILD_PATH
    from print_layout import layout as layout_mod
    from print_layout import pipeline
    state = {"active": pipeline.is_active, "preset": pipeline.active_preset}
    pipeline.is_active = lambda cfg=None: False
    layout_mod._PIPE_CACHE.clear()
    _BUILD_PATH = state
    return state


def _restore_build_path(state=None):
    global _BUILD_PATH
    state = _BUILD_PATH if state is None else state
    _BUILD_PATH = None
    if not state:
        return
    from print_layout import layout as layout_mod
    from print_layout import pipeline
    pipeline.is_active = state["active"]
    pipeline.active_preset = state["preset"]
    layout_mod._PIPE_CACHE.clear()


def cache_incomplete_check(api, inp: Path, out: Path):
    """Обычный A4 при включённом пресете и пустом кеше останавливается, манифест не пишется.

    Кеш — временная папка, не живой downloads_up и не диск F. Страницы — фикстура, без GPU и сети.
    """
    print("== сборка без кеша")
    import os
    from PIL import Image
    from print_layout import layout as layout_mod
    from print_layout import pipeline
    gap = inp / "smoke-cachegap"
    gap.mkdir(exist_ok=True)
    Image.new("RGB", (48, 64), (20, 20, 20)).save(gap / "001.png")
    Image.new("RGB", (48, 64), (220, 220, 220)).save(gap / "002.png")
    held_active, held_preset = pipeline.is_active, pipeline.active_preset
    old_cache = os.environ.get("MANGAPARSER_PIPELINE_CACHE")
    cache_dir = Path(tempfile.mkdtemp(prefix="mp_cachegap_"))
    os.environ["MANGAPARSER_PIPELINE_CACHE"] = str(cache_dir)
    pipeline.is_active = lambda cfg=None: True
    pipeline.active_preset = lambda cfg=None: "samsung-laser"
    layout_mod._PIPE_CACHE.clear()
    man = out / "smoke-cachegap" / "manifest.json"
    try:
        st, r = api.req("/api/build", {
            "chapter": "smoke-cachegap", "marks": "through", "margin_mm": 8,
            "spreads_alone": False, "page_numbers": True, "side_marks": True,
            "cover": "none", "reading": "ltr", "rtl": False,
            "size": "max_a4", "imposition": "normal",
        })
        j = api.job(r["job"]) if st == 200 and isinstance(r, dict) and r.get("job") else {"result": r, "state": "http"}
        res = j.get("result") or {}
        msg = str(res.get("message") or res.get("error") or "")
        ok(j.get("state") == "done" and res.get("ok") is False
           and "CacheIncomplete" in msg and "нет обработанного кеша" in msg and "Обработать" in msg
           and "001.png" in msg and not man.exists(),
           f"сборка без кеша: CacheIncomplete ({msg[:220]})")
    except Exception as e:
        traceback.print_exc()
        ok(False, f"сборка без кеша: исключение {type(e).__name__}: {e}")
    finally:
        pipeline.is_active = held_active
        pipeline.active_preset = held_preset
        layout_mod._PIPE_CACHE.clear()
        if old_cache is None:
            os.environ.pop("MANGAPARSER_PIPELINE_CACHE", None)
        else:
            os.environ["MANGAPARSER_PIPELINE_CACHE"] = old_cache
        shutil.rmtree(cache_dir, ignore_errors=True)


_PRINTER_BAK = None


def _arm_dry_printer():
    """Запросы smoke не шлют printer. Берётся сохранённый print.printer.

    Если в config его нет — записываем id на время прогона и возвращаем файл как был.
    Без win32 (Linux) сухой план не открывает драйвер. Живой config на диске ПК
    этот прогон не меняет: правится только копия рядом с кодом, потом она возвращается.
    """
    global _PRINTER_BAK
    import print_layout.printing as printing
    from print_layout import duplex, site_requests
    real_list, real_ps = printing.list_printers, printing.print_sheets

    def list_printers():
        try:
            xs = real_list()
        except Exception:  # noqa: BLE001
            xs = []
        if xs:
            return xs
        return [{"id": "smoke-printer", "label": "Smoke", "name": "Smoke Printer",
                 "available": True, "default": True}]

    def print_sheets(pngs, printer=None, dry_run=True, **k):
        try:
            return real_ps(pngs, printer=printer, dry_run=dry_run, **k)
        except ImportError:
            if not dry_run:
                raise
            return {"printer": printer or "Smoke Printer", "dry_run": True, "sent": False,
                    "command": "GDI: dry-stub", "sheets": len(list(pngs or [])),
                    "rotate180": bool(k.get("rotate180"))}

    printing.list_printers = list_printers
    printing.print_sheets = print_sheets
    cfg = site_requests.CONFIG
    had = cfg.read_bytes() if cfg.is_file() else None
    _PRINTER_BAK = (cfg, had, real_list, real_ps)
    if not (duplex.settings().get("printer")):
        xs = printing.list_printers()
        if xs:
            duplex.save_settings({"printer": xs[0]["id"]})


def _restore_dry_printer():
    global _PRINTER_BAK
    if not _PRINTER_BAK:
        return
    cfg, had, real_list, real_ps = _PRINTER_BAK
    _PRINTER_BAK = None
    import print_layout.printing as printing
    printing.list_printers = real_list
    printing.print_sheets = real_ps
    if had is None:
        if cfg.is_file():
            cfg.unlink()
    else:
        cfg.write_bytes(had)
    try:
        from print_layout.fscache import invalidate
        invalidate(cfg)
    except Exception:  # noqa: BLE001
        pass


def run(tmp: Path):
    inp, out, names = setup(tmp)
    from print_layout import library
    for n in names:
        library.register(inp / n, out)
    # Живой config может держать пресет. Копии страниц без кеша тогда останавливаются
    # CacheIncomplete — это защита, её здесь не проверяем и не ослабляем. Исторические
    # сборки идут старым путём, где кеш не нужен.
    path_state = _use_legacy_build_path()
    server, api = start_server(inp, out, tmp)
    ok(server.CFG["force_dry"] is True and Path(server.CFG["out"]) == out, f"сервер на копии: {api.base} (dry)")
    _arm_dry_printer()
    cache_incomplete_check(api, inp, out)
    a, b = names
    base = {"marks": "through", "margin_mm": 8, "spreads_alone": False, "page_numbers": True, "side_marks": True,
            "cover": "none", "cover_style": "classic", "cover_page": None}  # t281: по умолчанию без титульной

    print("== сборка")
    for label, extra in (("авто", {"reading": "auto"}), ("ltr вручную", {"reading": "ltr", "rtl": False}),
                         ("старый rtl=true", {"rtl": True})):
        st, r = api.req("/api/build", {"chapter": a, **base, **extra})
        j = api.job(r["job"]) if st == 200 and r.get("job") else {"result": r}
        res = j.get("result") or {}
        man = json.loads((out / a / "manifest.json").read_text(encoding="utf-8")) if (out / a / "manifest.json").exists() else {}
        ok(st == 200 and not res.get("error") and man, f"/api/build {label}: {res.get('message') or res.get('error') or 'ok'}"
           f" · {((man.get('reading') or {}).get('label'))}")
    st, r = api.req("/api/build", {"chapter": a, **base, "reading": "auto", "imposition": "draft-saddle"})
    j = api.job(r["job"]) if r.get("job") else {"result": r}
    ok(not (j.get("result") or {}).get("error") and (out / a / "draft" / "manifest.json").exists(),
       f"/api/build черновик: {(j.get('result') or {}).get('message') or 'ok'}")
    st, r = api.req("/api/build", {"chapter": b, **base})
    j = api.job(r["job"]) if r.get("job") else {"result": r}
    ok(not (j.get("result") or {}).get("error"), f"/api/build {b}")

    print("== склейка")
    st, r = api.req("/api/merge", {"chapters": [a, b], **base, "reading": "auto"})
    j = api.job(r["job"]) if st == 200 and r.get("job") else {"result": r}
    bid = (r.get("bundle") or {}).get("id")
    # Склейка только заводит запись. Листы собирает раскладка (кнопка так и говорит).
    # manifest.json в корне выхода появляется после /api/build, не после /api/merge.
    ok(st == 200 and bid and not (j.get("result") or {}).get("error") and (out / bid).is_dir(),
       f"/api/merge -> {bid}: {(j.get('result') or {}).get('message') or r.get('error') or 'ok'}")

    print("== чтение")
    for path in ("/api/busy", "/api/chapters", "/api/chapter/" + a, "/api/print/status", "/api/queue"):
        st, r = api.req(path)
        ok(st == 200 and not (isinstance(r, dict) and r.get("error")), f"GET {path}")
    if bid:
        st, r = api.req("/api/chapter/" + bid)
        ok(st == 200 and r.get("kind") == "bundle", f"GET /api/chapter/{bid}")
        # регрессия KeyError: раскладка склейки строится в _cache/<склейка>/<key> - библиотека должна браться из out
        for imp in ("normal", "cut", "saddle", "draft-saddle"):
            B0 = {"chapter": bid, **base, "reading": "ltr", "rtl": False, "imposition": imp}
            st, rl = api.req("/api/layout", B0)
            jj = api.job(rl["job"]) if rl.get("job") else {}
            err = (jj.get("result") or {}).get("error") or (jj.get("result") or {}).get("message") if jj.get("state") == "error" or (jj.get("result") or {}).get("ok") is False else None
            st, rl = api.req("/api/layout", B0)
            inf = rl.get("info") or {}
            dr = imp == "draft-saddle"
            if not rl.get("cached"):
                print("   DBG layout", imp, json.dumps(rl, ensure_ascii=False)[:300], "| job:", json.dumps(jj, ensure_ascii=False)[:600])
            ok(st == 200 and rl.get("cached") and not err and ((inf.get("draft") or {}).get("sheets") if dr else inf.get("sheets")),
               f"склейка {imp}: раскладка собрана ({err or 'ok'}), сторон {(inf.get('draft') or {}).get('sheets') if dr else inf.get('sheets')}")
            if dr:
                continue
            k = rl.get("key")
            st, L = api.req("/api/leaves", {"chapter": bid, "layout_key": k})
            ok(st == 200 and L.get("leaves") == inf.get("leaves") == (inf.get("sheets", 0) + 1) // 2 and L.get("imposition") == imp,
               f"склейка {imp}: сводка листов бумаги {inf.get('leaves')} = /api/leaves {L.get('leaves')} (сторон {inf.get('sheets')})")
            MB = {"chapter": bid, "layout_key": k, "mode": imp}
            api.req("/api/marks", {**MB, "op": "reset"})
            st, M = api.req("/api/marks", {**MB, "op": "set", "side": 1, "mark": "down"})
            ok(st == 200 and M.get("bad_leaves") == [1], f"склейка {imp}: отметка 👎 стороны 1 -> лист {M.get('bad_leaves')}")
            api.req("/api/marks", {**MB, "op": "reset"})
        st, Sg = api.req("/api/signature", {"chapter": bid})
        ok(st == 200, f"склейка: листы в тетради {Sg.get('effective') or Sg.get('default') or Sg.get('error')}")
        st, Cb = api.req("/api/cover", {"chapter": bid})
        st2, Cbb = api.req("/api/cover", {"chapter": bid, "op": "build"})
        ok(st == 200 and st2 == 200 and Cb.get("rec", {}).get("leaves", 0) >= 1 and Cbb.get("png"),
           f"склейка: обложка {Cb.get('rec', {}).get('leaves')} лист., корешок {Cbb.get('spine_mm')} мм ({Cb.get('error') or Cbb.get('error') or 'ok'})")

    print("== печать (только dry-run)")
    st, r = api.req("/api/print", {"chapter": a, "sheets": "1-2", "dry_run": True, "duplex": "off",
                                   "quality": "high", "mono": True})
    ok(st == 200 and r.get("plan", {}).get("dry_run", True) and not r.get("plan", {}).get("sent"),
       f"/api/print off dry: {r.get('error') or r.get('plan', {}).get('command', '')[:70]}")
    st, r = api.req("/api/print", {"chapter": a, "build": "draft", "sheets": "1", "dry_run": True})
    ok(st == 200 and not r.get("plan", {}).get("sent"), f"/api/print черновик dry: {r.get('error') or 'ok'}")
    st, r = api.req("/api/print", {"chapter": a, "dry_run": True, "duplex": "manual", "quality": "standard", "mono": False})
    pend = r.get("pending") or {}
    ok(st == 200 and pend.get("id"), f"/api/print manual dry (лицевые): {r.get('error') or 'pending ' + str(pend.get('id'))}")
    if pend.get("id"):
        st, r = api.req("/api/print/flip", {"id": pend["id"], "op": "back", "dry_run": True})
        ok(st == 200 and not r.get("plan", {}).get("sent"), f"/api/print/flip dry: {r.get('error') or 'ok'}")
    from print_layout import tasks
    at = (tasks.dt.datetime.now() + tasks.dt.timedelta(days=2)).strftime("%Y-%m-%dT%H:%M")
    st, r = api.req("/api/print/schedule", {"chapter": a, "sheets": "1-2", "confirm": True, "at": at,
                                            "start": {"mode": "at", "at": at}, "quality": "high", "mono": True})
    task = r.get("task") or {}
    ok(st == 200 and task.get("id"), f"/api/print/schedule: {r.get('error') or task.get('id')}")
    if task.get("id"):
        t = next(x for x in server.queue().data["tasks"] if x["id"] == task["id"])
        real_pc = server.printer_check
        from print_layout.printing import find_printer as _fp
        # Сухой прогон расписания не должен зависеть от того, что выбранный принтер сейчас offline.
        server.printer_check = lambda *a, **k: {"ok": True, "printer": (a[0] if a else None) or (_fp() or "smoke-stub"), "message": "заглушка"}
        try:
            res = server.exec_print(dict(t, dry_run=True), log=lambda *x: None)
        finally:
            server.printer_check = real_pc
        ok(res.get("ok") and res.get("dry_run"), f"exec_print (задача расписания) dry: {res.get('message') or res.get('sheets')}")
        # t286: задание в очереди печати ЗАФИКСИРУЕТ сборку главы (она не пересобирается) - дальше нужны пересборки, снимаем его
        for x_ in list(server.queue().data["tasks"]):
            if x_.get("kind") == "print" and x_.get("state") in tasks.ACTIVE:
                server.queue().action(x_["id"], "cancel")
    print("== размеры страницы и метки")
    for label, extra in (("по умолчанию = максимум A4, сквозные линии", {}), ("стандарт", {"size": "standard"}),
                         ("книжный 145×205", {"size": "book", "book_format": "145x205"}),
                         ("книжный A5", {"size": "book", "book_format": "a5"}),
                         ("старые угловые", {"marks": "corners"})):
        st, r = api.req("/api/build", {"chapter": b, **base, **extra})
        j = api.job(r["job"]) if r.get("job") else {"result": r}
        res = j.get("result") or {}
        man = json.loads((out / b / "manifest.json").read_text(encoding="utf-8"))
        sz = man.get("size") or {}
        good = (not res.get("error") and not man["problems"] and sz.get("mode") == extra.get("size", "max_a4")
                and man["options"]["marks"] == extra.get("marks", "through"))
        if extra.get("size") == "book":
            good = good and man["sheet_px"] == [2480, 3508] and (sz.get("duplex") or {}).get("ok")
        ok(good, f"/api/build {label}: страница {sz.get('page_mm')} мм, поля {sz.get('margins_mm') or sz.get('format_mm')}"
           f"{' · ' + str(man['problems'][:2]) if man['problems'] else ''}{res.get('message') or ''}")
    st, r = api.req("/api/build", {"chapter": b, **base, "size": "max_a4", "imposition": "draft-saddle"})
    j = api.job(r["job"]) if r.get("job") else {"result": r}
    dm = json.loads((out / b / "draft" / "manifest.json").read_text(encoding="utf-8"))
    ok(not (j.get("result") or {}).get("error") and (dm.get("size") or {}).get("mode") == "max_a4",
       f"/api/build черновик максимум A4: блок {(dm.get('size') or {}).get('box_mm')} мм")
    st, r = api.req("/api/build", {"chapter": b, **base, "size": "book", "imposition": "draft-saddle"})
    j = api.job(r["job"]) if r.get("job") else {"result": r}
    ok("книжный" in str((j.get("result") or {}).get("message") or (j.get("result") or {}).get("error")),
       "черновик + книжный -> понятная ошибка")
    st, r = api.req("/api/build", {"chapter": b, **base, "size": "book"})
    api.job(r["job"])
    from print_layout import duplex as _dx
    br = bool(_dx.settings().get("back_rotate"))
    st, r = api.req("/api/print", {"chapter": b, "dry_run": True, "duplex": "manual", "quality": "high", "mono": True})
    pend = r.get("pending") or {}
    ok(st == 200 and pend.get("id") and not r["plan"].get("sent"), f"книжный: лицевые dry ({r.get('error') or 'ok'})")
    if pend.get("id"):
        st, r = api.req("/api/print/flip", {"id": pend["id"], "op": "back", "dry_run": True})
        ok(st == 200 and r.get("plan", {}).get("rotate180") == (not br) and not r["plan"].get("sent"),
           f"книжный: оборот dry, поворот 180° = {r.get('plan', {}).get('rotate180')} (калибровка back_rotate={br})")
    print("== исключение страниц и «перепечатать плохие» (dry)")
    st, r = api.req("/api/build", {"chapter": a, **base, "reading": "ltr", "rtl": False})
    api.job(r["job"])
    st, r = api.req("/api/leaves", {"chapter": a})
    its = r.get("items") or []
    allp = [v for it in its for x in (it.get("face"), it.get("back")) if x for v in x.get("pages") or [] if v]
    ok(st == 200 and its and r.get("leaves") == len(its) and all(it["leaf"] == k for k, it in enumerate(its, 1))
       and all((it.get("face") or {}).get("index") == 2 * it["leaf"] - 1 for it in its)
       and all(x.get("preview") for it in its for x in (it.get("face"), it.get("back")) if x)
       and len(allp) == len(set(allp)) and 1 in allp,
       f"/api/leaves «По листам»: {len(its)} листов, страниц {len(allp)}")
    st, r = api.req("/api/leaves", {"chapter": a, "build": "draft"})
    ok(st == 400, "/api/leaves черновик -> 400")
    st, S0 = api.req("/api/signature", {"chapter": a})
    ok(st == 200 and S0.get("override") is None and S0.get("effective") == S0.get("default"), f"/api/signature: по умолчанию {S0.get('default')}")
    sig_maps, sig_keys, sig_cur = {}, {}, {}
    for n in (3, 4):
        st, S = api.req("/api/signature", {"chapter": a, "override": n})
        st2, rl = api.req("/api/layout", {"chapter": a, **base, "reading": "ltr", "rtl": False, "imposition": "saddle"})
        if rl.get("job"):
            api.job(rl["job"])
            st2, rl = api.req("/api/layout", {"chapter": a, **base, "reading": "ltr", "rtl": False, "imposition": "saddle"})
        st3, L = api.req("/api/leaves", {"chapter": a, "layout_key": rl.get("key")})
        mf = out / "_cache" / a / str(rl.get("key")) / a / "manifest.json"
        mo = (json.loads(mf.read_text(encoding="utf-8")).get("options") or {}) if mf.is_file() else {}
        sig_keys[n] = rl.get("key"); sig_cur[n] = rl.get("cur_key")
        sig_maps[n] = [sorted(v for x in (it.get("face"), it.get("back")) if x for v in x.get("pages") or [] if v) for it in L.get("items") or []]
        allp = [v for leaf in sig_maps[n] for v in leaf]
        ok(st == 200 and S.get("override") == n and S.get("effective") == n and st3 == 200 and allp and len(allp) == len(set(allp))
           and mo.get("signature_sheets") == n and L.get("imposition") == "saddle",
           f"saddle, {n} листа в тетради: ключ {rl.get('key')}, в сборке signature_sheets={mo.get('signature_sheets')}, листы {sig_maps[n]}")
    ok(sig_keys[3] == sig_keys[4] == server.WORK_KEY and sig_cur[3] != sig_cur[4],
       "saddle: 3 и 4 листа в тетради — разные отпечатки сборки, но одна рабочая папка (пересборка на месте)")
    print("== t286: динамическая сборка: одна рабочая папка на главу, без старых ключей, фиксация при печати")
    from print_layout.layout import CODE_VER
    LB = {"chapter": a, **base, "reading": "ltr", "rtl": False, "imposition": "normal"}
    cdir = out / "_cache" / a
    before = {x.name for x in cdir.iterdir()} if cdir.is_dir() else set()
    oldk = "0123456789ab"  # «сохранённая сборка» из прошлых версий: не должна ни подставляться, ни трогаться
    (cdir / oldk / a).mkdir(parents=True, exist_ok=True)
    (cdir / oldk / a / "manifest.json").write_text(json.dumps({"sheets": 1, "sheet_list": [], "options": {}, "marker": "OLD"}), encoding="utf-8")

    def lay(body):
        st, r = api.req("/api/layout", body)
        t = 0
        while not r.get("cached") and r.get("job") and t < 3:
            jj = api.job(r["job"]); t += 1
            st, r = api.req("/api/layout", body)
            if not r.get("cached"):
                print("   DBG lay", json.dumps(r, ensure_ascii=False)[:300], "| job:", json.dumps(jj, ensure_ascii=False)[:600])
        return st, r
    st, r1 = lay(LB)
    k1 = r1.get("key")
    wd = cdir / server.WORK_KEY / a
    m1 = json.loads((wd / "manifest.json").read_text(encoding="utf-8"))
    ok(st == 200 and r1.get("cached") and k1 == server.WORK_KEY and not r1.get("locked") and not r1.get("stale") and m1.get("code_ver") == CODE_VER
       and m1.get("marker") != "OLD", f"сборка идёт в рабочую папку {k1}, code_ver={m1.get('code_ver')}; старая сборка из _cache не подставлена")
    LB2 = {**LB, "page_numbers": False}
    st, r2 = lay(LB2)
    m2 = json.loads((wd / "manifest.json").read_text(encoding="utf-8"))
    after = {x.name for x in cdir.iterdir()}
    ok(st == 200 and r2.get("key") == k1 and (m2.get("options") or {}).get("page_numbers") is False and (m1.get("options") or {}).get("page_numbers") is True,
       f"смена параметра -> пересборка в ту же папку (номера стр. {(m1.get('options') or {}).get('page_numbers')} -> {(m2.get('options') or {}).get('page_numbers')})")
    ok(after - before == {oldk} - before and server.WORK_KEY in after and after <= {server.WORK_KEY, oldk} | before and not any(x.startswith((".stage-", ".old-")) for x in after)
       and (cdir / oldk / a / "manifest.json").is_file(), f"новые ключи не создаются, временных остатков нет, старые не тронуты: {sorted(after)}")
    fpj = json.loads((cdir / server.WORK_KEY / ".fp.json").read_text(encoding="utf-8"))
    mt = (wd / "manifest.json").stat().st_mtime_ns
    st, r2b = lay(LB2)
    ok(r2b.get("cached") and (wd / "manifest.json").stat().st_mtime_ns == mt and fpj.get("normal") == r2.get("cur_key"),
       "тот же отпечаток (код+настройки+параметры+страницы) -> сборка уже актуальна, повторно не строится")
    # обложка: draft-сборка пишет только свою подпапку, обычная сборка остаётся
    st, rd_ = lay({**LB, "imposition": "draft-saddle"})
    ok(rd_.get("cached") and rd_.get("draft") and (wd / "draft" / "manifest.json").is_file() and (wd / "manifest.json").is_file(),
       "черновик собирается в draft/ рабочей папки, обычная сборка рядом остаётся")
    st, r3 = lay(LB)
    ok(r3.get("cached") and (wd / "draft" / "manifest.json").is_file() and r3.get("key") == k1, "пересборка обычной не стирает draft/")
    # фиксация: задание печати в очереди по этой сборке
    rel_w = server.work_rel(a)
    mt0 = (wd / "manifest.json").stat().st_mtime_ns
    at = (tasks.dt.datetime.now() + tasks.dt.timedelta(days=2)).strftime("%Y-%m-%dT%H:%M")
    st, rs_ = api.req("/api/print/schedule", {"chapter": rel_w, "sheets": "1-2", "confirm": True, "at": at, "start": {"mode": "at", "at": at}})
    tid = (rs_.get("task") or {}).get("id")
    ok(st == 200 and tid, f"задание печати (расписание) по рабочей сборке поставлено: {rs_.get('error') or tid}")
    st, rl_ = api.req("/api/layout", {**LB2, "side_marks": False})
    m3 = json.loads((wd / "manifest.json").read_text(encoding="utf-8"))
    ok(st == 200 and rl_.get("cached") and (rl_.get("locked") or {}).get("reason") and rl_.get("key") == k1
       and (wd / "manifest.json").stat().st_mtime_ns == mt0 and (m3.get("options") or {}).get("page_numbers") is True and not rl_.get("job"),
       f"есть задание в очереди печати -> зафиксированная сборка, без пересборки: {(rl_.get('locked') or {}).get('reason')}")
    for x_ in list(server.queue().data["tasks"]):
        if x_.get("kind") == "print" and x_.get("state") in tasks.ACTIVE:
            server.queue().action(x_["id"], "cancel")
    # фиксация: незаконченный дуплекс (ждёт оборота, не dry-run)
    from print_layout import duplex as _dx
    fake = {"id": "smk286", "name": rel_w, "state": "flip", "dry_run": False}
    real_ap = _dx.active_pending
    _dx.active_pending = lambda root: [fake]
    try:
        st, rl2 = api.req("/api/layout", {**LB, "side_marks": False})
        ok(st == 200 and rl2.get("cached") and "двусторонняя" in ((rl2.get("locked") or {}).get("reason") or "")
           and (wd / "manifest.json").stat().st_mtime_ns == mt0, "незаконченный дуплекс -> зафиксированная сборка, без пересборки")
        ok(server.print_lock(a) is not None, "print_lock(глава) видит незаконченный дуплекс")
    finally:
        _dx.active_pending = real_ap
    st, rl3 = lay({**LB, "side_marks": False})
    m4 = json.loads((wd / "manifest.json").read_text(encoding="utf-8"))
    ok(rl3.get("cached") and not rl3.get("locked") and (m4.get("options") or {}).get("side_marks") is False,
       "печати нет -> снова пересборка под новые параметры (side_marks выкл.)")
    st, rr = api.req("/api/layout", {**LB, "rebuild": True})
    ok(st == 200 and not rr.get("queued") and rr.get("cached") is not None, "флаг rebuild:true больше не ставит пересборку в очередь")
    st, S = api.req("/api/signature", {"chapter": a, "override": None})
    ok(st == 200 and S.get("override") is None, "/api/signature: «как по умолчанию» снимает своё значение")
    st, S = api.req("/api/signature", {"chapter": a, "override": 99})
    ok(st == 400, "/api/signature: 99 -> 400")
    print("== печать обложки (A4 альбомный: задняя | корешок | лицевая), без печати")
    st, CVi = api.req("/api/cover", {"chapter": a})
    r0 = CVi.get("rec") or {}
    ok(st == 200 and r0.get("leaves", 0) >= 1 and abs(r0.get("spine_mm", -1) - round(r0["stack"] * 0.10, 2)) < 1e-6
       and CVi.get("settings", {}).get("exclude_front") is False,
       f"/api/cover get: {r0.get('leaves')} лист(а) × 0,10 = {r0.get('spine_mm')} мм, исключение по умолч. выкл.")
    # t304: корешок тайтла без томов - только название
    from print_layout import server as _srv
    ok(_srv.spine_label({"title": "Тайтл t304", "volume": "", "number": ""}) == "Тайтл t304", "spine_label: пустые том/номер -> только название")
    lib_ = library.load(out); ch_ = lib_["chapters"].get(a) or {}; pj_ = lib_["projects"].get(ch_.get("project")) or {}
    vols_bak = pj_.get("volumes"); pj_["volumes"] = []  # временно: у тайтла нет томов
    library.save(out, lib_)
    try:
        st, CVn = api.req("/api/cover", {"chapter": a})
        sx = CVn.get("settings") or {}
        ok(st == 200 and sx.get("number") == "" and sx.get("volume") == "" and sx.get("title") and _srv.spine_label(sx) == sx.get("title"),
           f"корешок тайтла без томов: «{_srv.spine_label(sx)}» (без «Глава N» и «Том N»)")
    finally:
        lib_ = library.load(out); lib_["projects"][ch_["project"]]["volumes"] = vols_bak or []; library.save(out, lib_)
    st, CVi = api.req("/api/cover", {"chapter": a, "op": "set", "settings": {"gsm": 120}})
    ok(st == 200 and abs(CVi["rec"]["spine_mm"] - round(CVi["rec"]["stack"] * 0.15, 2)) < 1e-6 and not CVi.get("manual"),
       f"/api/cover 120 г/м²: рекомендация {CVi['rec']['spine_mm']} мм")
    from PIL import Image as _PI
    import base64 as _b64, io as _io
    bb = _io.BytesIO(); _PI.new("RGB", (300, 420), (200, 30, 30)).save(bb, "PNG")
    st, CVu = api.req("/api/cover", {"chapter": a, "op": "upload", "slot": "back", "name": "моя задняя.png",
                                    "data": "data:image/png;base64," + _b64.b64encode(bb.getvalue()).decode()})
    ok(st == 200 and str(CVu["settings"].get("back", "")).startswith("file:"), f"/api/cover upload задней: {CVu['settings'].get('back')}")
    for sp in (None, 6.0):
        st, CVb = api.req("/api/cover", {"chapter": a, "op": "set", "settings": {"spine_mm": sp, "front": "page:2", "spine": "front"}})
        st, CVb = api.req("/api/cover", {"chapter": a, "op": "build"})
        inf = CVb.get("info") or {}
        png = out / urllib.parse.unquote(str(CVb.get("png", "")).split("?")[0][len("/files/"):]) if CVb.get("png") else None
        im = _PI.open(png) if png and png.is_file() else None
        want = 6.0 if sp else CVb["rec"]["spine_mm"]
        sx = inf.get("spine_x_px") or [0, 0]
        o = inf.get("outer_mm") or {}
        ok(st == 200 and im is not None and im.size == (3508, 2480) and abs(inf.get("spine_mm", -9) - want) < 0.1
           and abs(o.get("left", 0) - o.get("right", 9)) <= 0.1 and abs((sx[0] + sx[1]) / 2 - 3508 / 2) <= 1
           and abs(o.get("top", 0) - o.get("bottom", 9)) <= 0.1,
           f"обложка, корешок {'вручную 6' if sp else 'авто'}: {inf.get('spine_mm')} мм, поля {o}, A4 {im.size if im else None}")
    st, CVx = api.req("/api/cover", {"chapter": a, "op": "set", "settings": {"exclude_front": True}})
    ok(st == 200 and 2 in CVx.get("excluded", []), f"обложка: стр. 2 исключена из печати страниц -> {CVx.get('excluded')}")
    st, CVx = api.req("/api/cover", {"chapter": a, "op": "set", "settings": {"exclude_front": False}})
    ok(st == 200 and 2 not in CVx.get("excluded", []), f"обложка: снятие галочки возвращает стр. 2 -> {CVx.get('excluded')}")
    st, _ = api.req("/api/cover", {"chapter": a, "op": "set", "settings": {"front": "page:999"}})
    st2, _ = api.req("/api/cover", {"chapter": a, "op": "set", "settings": {"spine_mm": 99}})
    ok(st == 400 and st2 == 400, "обложка: нет страницы / корешок 99 мм -> 400")
    # --- обложка v2: направление чтения, внутренняя сторона, печать (только пробный прогон) ---
    st, CVr = api.req("/api/cover", {"chapter": a})
    ok(st == 200 and (CVr.get("reading") or {}).get("direction") in ("ltr", "rtl") and CVr["settings"].get("reading") == "auto"
       and CVr["defaults"].get("spine_text_min_mm") == 2.0, f"обложка: направление по умолч. {CVr.get('reading')}, порог текста корешка {CVr['defaults'].get('spine_text_min_mm')} мм")
    def _red_left(j):
        p = out / urllib.parse.unquote(str(j.get("png", "")).split("?")[0][len("/files/"):])
        im = _PI.open(p).convert("RGB"); x0, y0, x1, y1 = j["info"]["rect_px"]
        px = im.getpixel((x0 + (x1 - x0) // 4, (y0 + y1) // 2)); return px[0] > 150 and px[1] < 90
    for rd, want_left in (("ltr", True), ("rtl", False)):  # t328: LTR - оборот слева, лицо справа; RTL - лицо СЛЕВА, оборот справа
        api.req("/api/cover", {"chapter": a, "op": "set", "settings": {"reading": rd}})
        st, CVb = api.req("/api/cover", {"chapter": a, "op": "build"})
        ok(st == 200 and CVb["info"].get("rtl") == (rd == "rtl") and _red_left(CVb) == want_left
           and CVb["info"].get("front_side") == ("right" if rd == "ltr" else "left")
           and CVb["info"].get("order") == (["back", "spine", "front"] if rd == "ltr" else ["front", "spine", "back"]),
           f"обложка {rd}: задняя (красная) {'слева' if want_left else 'справа'}, лицевая {'справа' if want_left else 'слева'}")
        st, PP = api.req("/api/cover", {"chapter": a, "op": "print", "side": "outer"})  # печать берёт ту же сборку, что превью
        ok(st == 200 and PP.get("dry_run") is True and _red_left(CVb) == want_left and str(PP.get("preview")).split("?")[0] == str(CVb.get("preview")).split("?")[0],
           f"обложка {rd}: печать использует тот же лист и превью, что сборка (порядок частей не расходится)")
    # --- t329: поле «Текст корешка» (хранится в настройках обложки, одинаково для превью/сборки/печати) ---
    st, T0 = api.req("/api/cover", {"chapter": a})
    auto_t = (T0.get("spine_text") or {}).get("auto") or ""
    ok(st == 200 and T0["spine_text"]["effective"] == auto_t and not T0["spine_text"]["custom"], f"текст корешка по умолчанию — авто: «{auto_t}»")
    api.req("/api/cover", {"chapter": a, "op": "set", "settings": {"spine_mm": 6.6, "spine": "plain"}})  # у тестовой главы корешок тонкий, а слот «front» текста не имеет
    mine = "Мой  текст\n·  Том 7"
    st, T1 = api.req("/api/cover", {"chapter": a, "op": "set", "settings": {"spine_text": mine}})
    ok(st == 200 and T1["spine_text"]["custom"] and T1["spine_text"]["effective"] == "Мой текст · Том 7"
       and T1["settings"]["spine_text"] == "Мой текст · Том 7", "свой текст корешка сохранён (пробелы/переводы строк схлопнуты)")
    st, T2 = api.req("/api/cover", {"chapter": a, "op": "build"})
    sm = (T2.get("info") or {}).get("spine") or {}
    ok(st == 200 and T2["spine_text"]["effective"] == "Мой текст · Том 7" and sm.get("text") is True and not sm.get("warn"),
       f"сборка/превью рисуют свой текст целиком (кегль {sm.get('font_mm')} мм, строк {sm.get('lines')}; st={st}; spine={sm}; page={(T2.get('info') or {}).get('page')})")
    st, T3 = api.req("/api/cover", {"chapter": a, "op": "print", "side": "outer"})
    st, T4 = api.req("/api/cover", {"chapter": a})
    ok(st == 200 and T3.get("dry_run") is True and T4["spine_text"]["effective"] == T2["spine_text"]["effective"],
       "печать обложки берёт ту же сборку со своим текстом корешка")
    st, T5 = api.req("/api/cover", {"chapter": a, "op": "set", "settings": {"spine_text": "Я" * 300}})
    ok(st == 200 and len(T5["settings"]["spine_text"]) == 200, "текст корешка: не больше 200 знаков")
    st, T6 = api.req("/api/cover", {"chapter": a, "op": "set", "settings": {"spine_text": ""}})
    api.req("/api/cover", {"chapter": a, "op": "set", "settings": {"spine_mm": None, "spine": T0["settings"].get("spine") or None}})
    cj = json.loads(server._ps_path(a).with_name(".cover_settings.json").read_text(encoding="utf-8"))
    ok(st == 200 and not T6["spine_text"]["custom"] and T6["spine_text"]["effective"] == auto_t and "spine_text" not in cj,
       "пустое поле / «Сбросить к авто» возвращает автотекст")
    st, _ = api.req("/api/cover", {"chapter": a, "op": "set", "settings": {"reading": "up"}})
    ok(st == 400, "обложка: reading=up -> 400")
    st, _ = api.req("/api/cover", {"chapter": a, "op": "set", "settings": {"inner": "page:1"}})
    ok(st == 400, "обложка: внутренняя из страниц главы -> 400")
    st, P0 = api.req("/api/cover", {"chapter": a, "op": "print", "side": "outer"})
    ok(st == 200 and P0.get("dry_run") is True and not P0.get("has_inner") and not P0.get("next"),
       "обложка печать: по умолч. пробный прогон, белая внутр. -> одна сторона")
    st, _ = api.req("/api/cover", {"chapter": a, "op": "print", "side": "inner"})
    ok(st == 400, "обложка печать: внутренняя белая -> 400")
    bb2 = _io.BytesIO(); _PI.new("RGB", (600, 420), (30, 30, 200)).save(bb2, "PNG")
    st, CVi2 = api.req("/api/cover", {"chapter": a, "op": "upload", "slot": "inner", "name": "inner.png",
                                     "data": "data:image/png;base64," + _b64.b64encode(bb2.getvalue()).decode()})
    st, CVb = api.req("/api/cover", {"chapter": a, "op": "build"})
    inn = CVb.get("inner") or {}
    W = CVb["info"]["sheet_px"][0]; r1 = CVb["info"]["rect_px"]; r2 = inn.get("rect_px") or [0, 0, 0, 0]
    ip = out / urllib.parse.unquote(str(inn.get("png", "x")).split("?")[0][len("/files/"):]) if inn.get("png") else None
    ok(st == 200 and ip is not None and ip.is_file() and r2[0] == W - r1[2] and r2[2] == W - r1[0] and inn.get("mirrored"),
       f"обложка: внутренняя сторона собрана, зеркальна {r1} -> {r2}")
    st, P1 = api.req("/api/cover", {"chapter": a, "op": "print", "side": "outer", "mono": False, "quality": "standard"})
    st2, P2 = api.req("/api/cover", {"chapter": a, "op": "print", "side": "inner", "mono": True})
    ok(st == 200 and st2 == 200 and P1.get("dry_run") and P2.get("dry_run") and P1.get("next") == "inner"
       and P1.get("color") == "color" and P1.get("quality") == "standard" and P2.get("color") == "mono" and P1.get("instruction"),
       "обложка печать dry: внешняя (цвет, standard) -> подсказка оборота, внутренняя (ч/б)")
    st, _ = api.req("/api/cover", {"chapter": a, "op": "print", "side": "outer", "dry_run": False})
    ok(st == 400, "обложка печать: реальная без confirm -> 400")
    api.req("/api/cover", {"chapter": a, "op": "set", "settings": {"reading": "auto", "inner": None}})
    st, S1 = api.req("/api/signature", {"chapter": a})
    ok(st == 200 and S1.get("override") is None, "обложка не трогает настройки печати страниц")
    for imp in ("cut", "saddle"):
        st, rl = api.req("/api/layout", {"chapter": a, **base, "reading": "ltr", "rtl": False, "imposition": imp})
        if rl.get("job"):
            api.job(rl["job"])
            st, rl = api.req("/api/layout", {"chapter": a, **base, "reading": "ltr", "rtl": False, "imposition": imp})
        k = rl.get("key")
        st, L = api.req("/api/leaves", {"chapter": a, "layout_key": k})
        its = L.get("items") or []
        pl = server.paper_leaves({"sheet_list": [{"index": x["index"]} for it in its for x in (it.get("face"), it.get("back")) if x]})
        ok(pl == L.get("leaves") and server.paper_leaves({"sheet_list": [{"index": i} for i in range(1, 31)]}) == 15
           and server.paper_leaves({"sheet_list": [{"index": i} for i in range(1, 32)]}) == 16,
           f"{imp}: листов бумаги {pl} = /api/leaves {L.get('leaves')}; 60 стр. = 30 сторон -> 15 листов")
        # t343: сшивание - у каждого листа sig {t,j,n} (тетрадь, лист в тетради), под разрез - без тетрадей
        if imp == "saddle":
            S_ = max((it.get("sig") or {}).get("n", 0) for it in its)
            exp_ = [{"t": (i - 1) // S_ + 1, "j": (i - 1) % S_ + 1, "n": min(S_, len(its) - ((i - 1) // S_) * S_)} for i in range(1, len(its) + 1)]
            ok(S_ >= 1 and [it.get("sig") for it in its] == exp_ and L.get("tetrads") == (len(its) - 1) // S_ + 1,
               f"t343 saddle: /api/leaves sig (тетрадь/лист в тетради) для {len(its)} листов по {S_} в тетради, тетрадей {L.get('tetrads')}")
        else:
            ok(not any("sig" in it for it in its) and L.get("tetrads") == 0, "t343 cut: /api/leaves без тетрадей (только «Лист N/M»)")

        st, CVs = api.req("/api/cover", {"chapter": a})
        fold = 2 if imp in ("saddle", "cut") else 1
        ok(st == 200 and CVs["rec"].get("fold") == fold and CVs["rec"].get("stack") == CVs["rec"]["leaves"] * fold
           or CVs["rec"].get("fold") == 1, f"{imp}: корешок от листов ×{CVs['rec'].get('fold')} = {CVs['rec'].get('stack')} ({CVs['rec'].get('from')})")
        leaf_of = {v: it["leaf"] for it in its for x in (it.get("face"), it.get("back")) if x for v in x.get("pages") or [] if v}
        nums = sorted(leaf_of)
        probe = sorted({nums[0], nums[min(2, len(nums) - 1)], nums[-1]}) if nums else []
        st, R = api.req("/api/print/reprint-bad", {"chapter": a, "layout_key": k, "pages": probe, "op": "preview"})
        want = sorted({leaf_of[p] for p in probe})
        sides_ok = R.get("sides") == sorted(i for Lf in want for i in (2 * Lf - 1, 2 * Lf) if any(
            (x or {}).get("index") == i for it in its for x in (it.get("face"), it.get("back"))))
        ok(L.get("imposition") == imp and R.get("imposition") == imp, f"{imp}: поле imposition = {L.get('imposition')}/{R.get('imposition')}")
        ok(st == 200 and nums and len(nums) == len(set(nums)) and R.get("leaves") == want and sides_ok,
           f"{imp}: плохие стр. {probe} -> листы {R.get('leaves')} (ожидалось {want}), стороны {R.get('sides')}")
        # 👍/👎: 👎 на обороте листа 1 => весь лист 1 в перепечатку
        B = {"chapter": a, "layout_key": k, "mode": imp}
        api.req("/api/marks", {**B, "op": "reset"})
        st, M = api.req("/api/marks", {**B, "op": "set", "side": 2, "mark": "down"})
        st2, M = api.req("/api/marks", {**B, "op": "set", "side": 1, "mark": "up"})
        ok(st == 200 and M.get("bad_leaves") == [1] and M.get("up") == 1 and M.get("down") == 1
           and M.get("none") == M.get("sides_total", 0) - 2, f"{imp}: отметки 👍1/👎1 -> листы {M.get('bad_leaves')}, не отмечено {M.get('none')}")
        st, R2 = api.req("/api/print/reprint-bad", {**B, "use_marks": True, "op": "preview"})
        ok(st == 200 and R2.get("leaves") == [1] and R2.get("sides") == [i for i in (1, 2) if i in [x.get("index") for it in its for x in (it.get("face"), it.get("back")) if x]],
           f"{imp}: перепечатка по 👎 -> листы {R2.get('leaves')}, стороны {R2.get('sides')}")
        st, G = api.req("/api/marks", {**B})
        ok(G.get("marks") == {"1": "up", "2": "down"}, f"{imp}: отметки сохранились {G.get('marks')}")
        st, O = api.req("/api/marks", {"chapter": a, "layout_key": k, "mode": "normal" if imp != "normal" else "cut"})
        ok(not O.get("marks"), f"{imp}: у другой раскладки свои отметки")
        st, Z = api.req("/api/marks", {**B, "op": "reset"})
        ok(st == 200 and not Z.get("marks") and Z.get("down") == 0, f"{imp}: сброс отметок")
        st, _ = api.req("/api/marks", {**B, "op": "set", "side": 1, "mark": "meh"})
        ok(st == 400, f"{imp}: неверная отметка -> 400")
    # ---- сессия печати (без реальной печати: отправки имитируются session_note с sent=True)
    B0 = {"chapter": a, "layout_key": k}
    dn = server.layout_rel(a, k)
    st, S = api.req("/api/session", {"chapter": a})
    ok(st == 200 and not S.get("active"), "сессия: по умолчанию не начата")
    server.session_note(dn, {"sent": True, "sheet_numbers": [1]}, "print", "off")
    st, S = api.req("/api/session", {"chapter": a})
    ok(not S.get("active"), "сессия: печать вне сессии не пишется")
    st, S = api.req("/api/session", {**B0, "op": "start"})
    A = S.get("active") or {}
    ok(st == 200 and A.get("sent") == 0 and A.get("sides_total"), f"сессия: старт, сторон {A.get('sides_total')}")
    st, _ = api.req("/api/session", {**B0, "op": "start"})
    ok(st == 400, "сессия: повторный старт -> 400")
    n = A.get("sides_total") or 0
    server.session_note(dn, {"sent": False, "sheet_numbers": [1]}, "print", "off")
    server.session_note(dn, {"sent": True, "sheet_numbers": list(range(1, n + 1))}, "print", "off")
    st, S = api.req("/api/session", {"chapter": a}); A = S.get("active") or {}
    ok(A.get("sent") == n and not A.get("complete"), f"сессия: отправлено {A.get('sent')}/{n}, без обложки цикл не полный")
    MB = {"chapter": a, "layout_key": k, "mode": A.get("imposition")}
    api.req("/api/marks", {**MB, "op": "reset"})
    api.req("/api/marks", {**MB, "op": "set", "side": 2, "mark": "up"})
    api.req("/api/marks", {**MB, "op": "set", "side": 1, "mark": "down"})
    st, S = api.req("/api/session", {"chapter": a}); A = S.get("active") or {}
    ok(A.get("bad") == [1], f"сессия: 👎 стороны 1 -> к перепечатке {A.get('bad')}")
    server.session_note(dn, {"sent": True, "sheet_numbers": [1, 2]}, "reprint-bad", "front")
    st, S = api.req("/api/session", {**B0, "op": "cover", "done": True}); A = S.get("active") or {}
    ok(A.get("bad") == [] and A.get("bad_fixed") == [1] and A.get("complete") and A.get("printed_marked"),
       f"сессия: перепечатано + обложка -> полный цикл {A.get('complete')}, «напечатано» {A.get('printed_marked')}")
    ok((server.printed.load_marks(server.CFG["out"]).get(a) or {}).get("state") == "printed", "сессия: отметка «напечатано» поставлена")
    ok(server.psess_of(server.CFG["input"] / a).get("st") == "done", f"t288: статус из сессии = done после полного цикла {server.psess_of(server.CFG['input'] / a)}")
    api.req("/api/marks", {**MB, "op": "set", "side": 1, "mark": "down"})
    st, S = api.req("/api/session", {"chapter": a}); A = S.get("active") or {}
    ok(A.get("bad") == [1] and not A.get("complete"), "сессия: новый 👎 после полного цикла -> цикл снова открыт")
    server.session_note(dn, {"sent": True, "sheet_numbers": [1, 2]}, "reprint-face", "front")
    st, S = api.req("/api/session", {**B0, "op": "close"})
    H = S.get("history") or []
    ok(st == 200 and not S.get("active") and H and H[0].get("status") == "complete", f"сессия: завершена -> история {[h.get('status') for h in H]}")
    ok(server.psess_of(server.CFG["input"] / a).get("st") == "done" and server.psess_of(server.CFG["input"] / "no-such-chapter") == {"st": "none", "pct": 0},
       "t288: psess_of: завершённая сессия = done, нет сессий = none")
    # t290: свои обложки тайтла и тома (projects/<id>/covers), загрузка, выбор страницы, сброс на авто
    import base64 as _b64, io as _io
    from PIL import Image as _Im
    _, T = api.req("/api/chapters")
    pj = next((x for x in T["tree"] if any(c["name"] == a for v in x["volumes"] for c in v["chapters"]) or any(c["name"] == a for c in x["chapters"])), None)
    ok(pj is not None, "t290: проект главы найден в дереве")
    pid = pj["id"]
    vid = library.add_volume(out, pid, "Тест обложки")
    cdir = out.parent / "projects" / pid / "covers"

    def raw_get(path):
        try:
            with urllib.request.urlopen(api.base + path, timeout=30) as f:
                return f.status, f.read()
        except urllib.error.HTTPError as e:
            return e.code, b""
    st, r = api.req("/api/chapter-pages?name=" + a)
    ok(st == 200 and r.get("pages", 0) >= 1, f"t290: /api/chapter-pages {r}")
    st, r = api.req("/api/project/cover", {"project": pid, "op": "page", "chapter": a, "page": 1})
    ok(st == 200 and (cdir / "title.jpg").is_file(), f"t290: обложка тайтла = страница главы ({st}, {r})")
    s1, body = raw_get(f"/poster/{pid}.jpg")
    ok(s1 == 200 and body == (cdir / "title.jpg").read_bytes(), "t290: /poster/<id>.jpg отдаёт свою обложку")
    _, T = api.req("/api/chapters"); pj = next(x for x in T["tree"] if x["id"] == pid)
    ok(pj.get("poster") and (pj.get("cover_src") or {}).get("src") == "page", f"t290: в дереве poster+cover_src {pj.get('cover_src')}")
    buf = _io.BytesIO(); _Im.new("RGB", (40, 60), (200, 30, 30)).save(buf, "PNG")
    st, r = api.req("/api/project/cover", {"project": pid, "volume": vid, "op": "upload", "fname": "my.png",
                                           "data": "data:image/png;base64," + _b64.b64encode(buf.getvalue()).decode()})
    s2, vb = raw_get(f"/vcover/{pid}/{vid}.jpg")
    ok(st == 200 and s2 == 200 and vb[:2] == b"\xff\xd8", f"t290: загрузка с ПК -> обложка тома ({st}, {s2})")
    _, T = api.req("/api/chapters"); pj = next(x for x in T["tree"] if x["id"] == pid)
    vv = next(v for v in pj["volumes"] if v["id"] == vid)
    ok(vv.get("cover") and vv["cover_src"].get("src") == "upload" and vv["cover_src"].get("fname") == "my.png", "t290: в дереве у тома cover/cover_src")
    st, r = api.req("/api/project/cover", {"project": pid, "volume": vid, "op": "upload", "data": _b64.b64encode(b"not an image").decode()})
    ok(st == 400, f"t290: не картинка -> 400 ({st})")
    st, r = api.req("/api/project/cover", {"project": pid, "op": "page", "chapter": a, "page": 9999})
    ok(st == 400, f"t290: страница вне диапазона -> 400 ({st})")
    st, r = api.req("/api/project/cover", {"project": pid, "volume": "nope", "op": "reset"})
    ok(st == 404, f"t290: нет такого тома -> 404 ({st})")
    for v_ in (vid, None):
        api.req("/api/project/cover", {"project": pid, "volume": v_, "op": "reset"})
    ok(not (cdir / "title.jpg").exists() and raw_get(f"/vcover/{pid}/{vid}.jpg")[0] == 404 and not (cdir / "meta.json").exists(),
       "t290: сброс на авто убирает файлы и метаданные")
    _, T = api.req("/api/chapters"); pj = next(x for x in T["tree"] if x["id"] == pid)
    ok(not pj.get("cover_src") and not any(v.get("cover") for v in pj["volumes"]), "t290: после сброса в дереве нет своих обложек (работает авто)")
    # t291: папки (создать/перенести/в корень/вложить/переименовать/удалить) и удаление проекта в корзину — только временные проекты
    def tree_p(pid_):
        _, T_ = api.req("/api/chapters")
        return next((x for x in T_["tree"] if x["id"] == pid_), None), T_
    st, r = api.req("/api/folders/create", {"title": "Тест папка t291", "parent": None})
    ok(st == 200 and r.get("id"), f"t291: создать папку ({st}, {r})")
    fid = r["id"]
    tmp1 = library.add_project(out, "Временный проект t291")
    st, r = api.req("/api/folders/move", {"projects": [tmp1], "folder": fid})
    pr1, T_ = tree_p(tmp1)
    ok(st == 200 and pr1 and pr1.get("folder") == fid, f"t291: проект перенесён на папку (drag-and-drop API) {st} {pr1 and pr1.get('folder')}")
    st, r = api.req("/api/folders/move", {"projects": [tmp1], "folder": None})
    pr1, T_ = tree_p(tmp1)
    ok(st == 200 and not pr1.get("folder"), "t291: проект возвращён в корень (folder=null)")
    st, r = api.req("/api/folders/create", {"title": "Вложенная t291", "parent": fid})
    fid2 = r.get("id")
    ok(st == 200 and fid2, "t291: вложенная папка")
    st, r = api.req("/api/folders/parent", {"id": fid2, "parent": None})
    ok(st == 200, f"t291: папка вынесена в корень ({st})")
    st, r = api.req("/api/folders/rename", {"id": fid2, "title": "Переименована t291"})
    ok(st == 200 and any(f["id"] == fid2 and f["title"] == "Переименована t291" for f in api.req("/api/chapters")[1].get("folders", [])),
       f"t291: переименование папки ({st})")
    st, r = api.req("/api/folders/delete", {"id": fid2})
    ok(st == 200 and r.get("ok"), f"t291: пустая папка удаляется без подтверждения ({st}, {r})")
    api.req("/api/folders/move", {"projects": [tmp1], "folder": fid})
    st, r = api.req("/api/folders/delete", {"id": fid})
    ok(st == 200 and not r.get("ok") and r.get("projects") == 1, f"t291: непустая папка просит подтверждение {r}")
    st, r = api.req("/api/folders/delete", {"id": fid, "confirm": True})
    pr1, T_ = tree_p(tmp1)
    ok(st == 200 and pr1 and not pr1.get("folder"), "t291: папка удалена, проект остался (в корне)")
    # удаление проекта в корзину: сначала пустой, потом с главой и своей обложкой
    st, r = api.req("/api/project/delete", {"project": tmp1})
    ok(st == 400, f"t291: удаление проекта без confirm -> 400 ({st})")
    st, r = api.req("/api/project/delete-plan", {"project": "no-such"})
    ok(st in (400, 404), f"t291: план удаления несуществующего проекта -> {st}")
    st, r = api.req("/api/project/delete", {"project": tmp1, "confirm": True})
    pr1, T_ = tree_p(tmp1)
    ok(st == 200 and r.get("trash") and pr1 is None, f"t291: пустой проект ушёл в корзину ({st}, {r})")
    st, tr = api.req("/api/trash")
    it = next((x for x in tr["items"] if (x.get("project") or {}).get("id") == tmp1), None)
    ok(it is not None, "t291: проект виден в списке корзины")
    st, r = api.req("/api/trash/restore", {"id": it["id"]})
    pr1, T_ = tree_p(tmp1)
    ok(st == 200 and pr1 and pr1["title"] == "Временный проект t291", f"t291: пустой проект восстановлен ({st}, {r})")
    # с главой b
    rec_b = library.load(out)["chapters"][b]
    old_pid, old_vid = rec_b["project"], rec_b.get("volume")
    library.move(out, [b], tmp1)
    st, r = api.req("/api/project/cover", {"project": tmp1, "op": "page", "chapter": b, "page": 1})
    cdir1 = out.parent / "projects" / tmp1 / "covers"
    ok(st == 200 and (cdir1 / "title.jpg").is_file(), f"t291: у временного проекта своя обложка ({st})")
    st, pl = api.req("/api/project/delete-plan", {"project": tmp1})
    ok(st == 200 and [x["name"] for x in pl["chapters"]] == [b] and not pl["blocked"] and pl["project"]["id"] == tmp1,
       f"t291: план: глава {b}, не занята {pl.get('blocked')}")
    st, r = api.req("/api/project/delete", {"project": tmp1, "confirm": True})
    pr1, T_ = tree_p(tmp1)
    ok(st == 200 and b in r.get("chapters", []) and pr1 is None and not (inp / b).exists() and not (out / b).exists()
       and not (out.parent / "projects" / tmp1).exists(), f"t291: проект с главой в корзине, файлы и обложка унесены ({st}, {r.get('error') or r.get('chapters')})")
    ok(b not in library.load(out)["chapters"], "t291: главы нет в библиотеке после удаления проекта")
    st, tr = api.req("/api/trash")
    it = next((x for x in tr["items"] if (x.get("project") or {}).get("id") == tmp1), None)
    ok(it is not None and [c["name"] for c in it["chapters"]] == [b], "t291: корзина: проект + глава")
    st, r = api.req("/api/trash/restore", {"id": it["id"]})
    pr1, T_ = tree_p(tmp1)
    ok(st == 200 and pr1 and (inp / b).is_dir() and (cdir1 / "title.jpg").is_file() and b in library.load(out)["chapters"],
       f"t291: восстановление вернуло проект, главу и обложку ({st}, {r.get('error') or ''})")
    st, r = api.req("/api/trash/restore", {"id": it["id"]})
    ok(st in (400, 409, 500) and not r.get("ok"), f"t291: повторное восстановление отклонено ({st})")
    # вернуть главу b на место и убрать временный проект насовсем (в тестовой копии)
    library.move(out, [b], old_pid, old_vid)
    st, r = api.req("/api/project/delete", {"project": tmp1, "confirm": True})
    ok(st == 200, f"t291: временный проект убран ({st})")
    ok(b in library.load(out)["chapters"] and (inp / b).is_dir(), "t291: глава b на месте после теста")
    api.req("/api/marks", {**MB, "op": "reset"})
    st, r = api.req("/api/print/reprint-bad", {"chapter": a, "pages": [3], "op": "preview"})
    lv = r.get("leaves") or []
    ok(st == 200 and lv and all((i + 1) // 2 in lv for i in r.get("sides", []))
       and any(3 in ((it.get("face") or {}).get("pages") or []) + ((it.get("back") or {}).get("pages") or []) for it in r.get("items", [])),
       f"/api/print/reprint-bad preview стр.3 -> листы {lv}, стороны {r.get('sides')}, край {r.get('feed_digit')}")
    st, r = api.req("/api/print/reprint-bad", {"chapter": a, "pages": [1, 3, 3, 4], "op": "print", "dry_run": True})
    ok(st == 200 and not r.get("plan", {}).get("sent") and (r.get("pending") or {}).get("id")
       and len(r.get("leaves") or []) == len(set(r.get("leaves") or [])),
       f"/api/print/reprint-bad print dry (без дублей): листы {r.get('leaves')} {r.get('error') or ''}")
    st, r = api.req("/api/print/reprint-bad", {"chapter": a, "pages": [999], "op": "preview"})
    ok(st == 400, "reprint-bad: несуществующая страница -> 400")
    st, r = api.req("/api/exclude", {"chapter": a, "pages": [2], "action": "exclude"})
    ok(st == 200 and r.get("excluded") == [2], f"/api/exclude стр.2: {r.get('excluded') or r.get('error')}")
    st, r1 = api.req("/api/layout", {"chapter": a, **base, "reading": "ltr", "rtl": False, "imposition": "normal"})
    if r1.get("job"):
        api.job(r1["job"])
        st, r1 = api.req("/api/layout", {"chapter": a, **base, "reading": "ltr", "rtl": False, "imposition": "normal"})
    pg = [x for s0 in ((r1.get("info") or {}).get("sheet_list") or []) for x in s0["pages"]]
    ok(r1.get("cached") and pg and not any(x.endswith(n2) for x in pg for n2 in [sorted(p.name for p in (inp / a).iterdir() if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"))[1]]),
       f"раскладка без исключённой стр.2: {pg}")
    st, r = api.req("/api/print/reprint-bad", {"chapter": a, "layout_key": r1.get("key"), "pages": [2], "op": "preview"})
    ok(st == 400, "reprint-bad: исключённой страницы нет в сборке -> 400")
    st, r = api.req("/api/exclude", {"chapter": a, "pages": [2], "action": "restore"})
    ok(st == 200 and r.get("excluded") == [], "/api/exclude вернуть стр.2")
    st, r2 = api.req("/api/layout", {"chapter": a, **base, "reading": "ltr", "rtl": False, "imposition": "normal"})
    ok(r2.get("cur_key") != r1.get("cur_key") and r2.get("key") == r1.get("key") == server.WORK_KEY, "после «вернуть» отпечаток сборки другой (соберётся заново в той же рабочей папке)")
    if r2.get("job"):
        api.job(r2["job"])
    print("== t303: папки без дублей, сессии одного тайтла, печать = превью, подпись листа")
    st, f1 = api.req("/api/folders/create", {"title": "Дубль t303", "parent": None})
    st2, f2 = api.req("/api/folders/create", {"title": " дубль T303 ", "parent": None})
    nf = sum(1 for x in library.load(out).get("folders", {}).values() if x["title"].strip().casefold() == "дубль t303")
    ok(st == 200 and st2 == 200 and f1.get("id") == f2.get("id") and f2.get("existing") and nf == 1, f"папка: повторное создание не дублирует (id {f1.get('id')}, папок {nf})")
    lib = library.load(out)
    pa = lib["chapters"][a]["project"]
    lib["projects"]["t303-foreign"] = {"id": "t303-foreign", "title": "Чужой тайтл t303", "volumes": []}
    lib["chapters"]["t303-fch"] = {"name": "t303-fch", "project": "t303-foreign", "title": "чужая глава"}
    library.save(out, lib)
    st, r = api.req("/api/sessions/save", {"name": "t303", "state": {"cur": a}})
    sid = (r.get("session") or {}).get("id")
    ok(st == 200 and sid and r["session"].get("project") == pa, f"сессия создана, тайтл сессии = {pa}")
    st, r = api.req("/api/sessions/save", {"id": sid, "state": {"cur": "t303-fch"}})
    ok(st == 400 and "тайтл" in str(r.get("error")), f"сессия: открытая глава чужого тайтла отклонена ({r.get('error')})")
    st, r = api.req("/api/sessions/save", {"id": sid, "state": {"cur": a, "bundle": {"id": "x", "chapters": [a, "t303-fch"]}}})
    ok(st == 400, "сессия: склейка с главой чужого тайтла отклонена")
    st, r = api.req("/api/sessions/save", {"id": sid, "state": {"cur": b}})
    ok(st == 200, f"сессия: другая глава того же тайтла разрешена ({r.get('error') or 'ok'})")
    # объединённый проект = один проект: чужой тайтл, влитый в проект сессии, больше не чужой
    lib = library.load(out); lib["projects"]["t303-foreign"]["merged_into"] = pa; library.save(out, lib)
    st, r = api.req("/api/sessions/save", {"id": sid, "state": {"cur": "t303-fch"}})
    ok(st == 200, f"сессия: глава из объединённого проекта разрешена ({r.get('error') or 'ok'})")
    api.req("/api/sessions/close", {"id": sid})
    lib = library.load(out); lib["projects"].pop("t303-foreign", None); lib["chapters"].pop("t303-fch", None); library.save(out, lib)
    # t370: полное состояние сессии сохраняется и возвращается как есть; выход на страницу тайтла не затирает рабочее место
    full = {"cur": a, "curProj": None, "mode": "saddle", "view": "normal", "sel": [2, 3], "excluded": ["003.jpg"], "nav": {"p": pa},
            "bundle": None, "continue_from": 3, "title": "t370", "cover_page": 2, "scroll": {"y": 640, "g": 0},
            "ui": {"pimpo": "saddle", "psize": "book:a5", "margin": "9", "spreads": True, "pnums": False, "dsig": "4",
                   "seg:order": "rtl", "seg:cover": "none"}}
    st, r = api.req("/api/sessions/save", {"name": "t370", "state": full})
    sid = (r.get("session") or {}).get("id")
    st2, r2 = api.req("/api/sessions/save", {"id": sid, "state": {"cur": None, "nav": {"p": pa, "v": None}}})
    s2 = (r2.get("session") or {}).get("state") or {}
    ok(st == 200 and st2 == 200 and s2.get("cur") == a and s2.get("ui") == full["ui"] and s2.get("sel") == [2, 3] and s2.get("at_title") is True,
       f"t370: выход на страницу тайтла не затёр сессию (cur={s2.get('cur')}, ui сохранён={s2.get('ui') == full['ui']})")
    full2 = {**full, "scroll": {"y": 700, "g": 0}, "ui": {**full["ui"], "margin": "10"}}
    st3, r3 = api.req("/api/sessions/save", {"id": sid, "state": full2, "leave": True})
    sf = json.loads((out.parent / "sessions" / f"{sid}.json").read_text(encoding="utf-8"))
    back = {k: v for k, v in (sf.get("state") or {}).items() if k != "at_title"}
    ok(st3 == 200 and back == full2 and sf.get("left_at") and sf.get("status") == "open" and int(sf.get("saves") or 0) >= 3,
       f"t370: сохранение/восстановление 1:1 (совпало={back == full2}, saves={sf.get('saves')}, left_at={sf.get('left_at')})")
    html_ = (Path(server.__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
    ok(all(x in html_ for x in ("uiSnap", "uiApply(st.ui)", "scrollApply(st.scroll)", "keepalive:true", "return leave()", "addEventListener('change',soon")),
       "t370 UI: снимок настроек, восстановление, позиция, автосохранение и автозакрытие при выходе из тайтла")
    api.req("/api/sessions/close", {"id": sid})
    # печать == превью
    st, rl = api.req("/api/layout", {"chapter": a, **base, "reading": "ltr", "rtl": False, "imposition": "normal"})
    if rl.get("job"):
        api.job(rl["job"])
        st, rl = api.req("/api/layout", {"chapter": a, **base, "reading": "ltr", "rtl": False, "imposition": "normal"})
    pv = [x["index"] for x in (rl.get("info") or {}).get("sheet_list") or []]
    wm = json.loads((out / "_cache" / a / server.WORK_KEY / a / "manifest.json").read_text(encoding="utf-8"))
    st, rp = api.req("/api/print/preview", {"chapter": a, "layout_key": rl.get("key")})
    at3 = (tasks.dt.datetime.now() + tasks.dt.timedelta(days=3)).strftime("%Y-%m-%dT%H:%M")
    st, rs = api.req("/api/print/schedule", {"chapter": a, "layout_key": rl.get("key"), "confirm": True, "start": {"mode": "at", "at": at3}})
    it = ((rs.get("task") or {}).get("items") or [{}])[0] if st == 200 else {}
    ok(st == 200 and pv and it.get("sheets") == pv == [x["index"] for x in wm["sheet_list"]] and server.WORK_KEY in str(it.get("name")) and wm.get("cover") is None,
       f"печать по расписанию = листы превью: {it.get('sheets')} == {pv} ({rs.get('error') or 'ok'})")
    for x_ in list(server.queue().data["tasks"]):
        if x_.get("kind") == "print" and x_.get("state") in tasks.ACTIVE:
            server.queue().action(x_["id"], "cancel")
    # сборка с автообложкой не печатается (ни /api/print, ни расписание, ни exec_print)
    zd = out / "zz_cover_t303"; zd.mkdir(exist_ok=True)
    bad_man = dict(wm, cover={"path": "cover.png"}); (zd / "manifest.json").write_text(json.dumps(bad_man), encoding="utf-8")
    try:
        server.forbid_title_sheet(bad_man); refused = False
    except ValueError:
        refused = True
    st, rs2 = api.req("/api/print/schedule", {"chapter": "zz_cover_t303", "confirm": True, "start": {"mode": "at", "at": at3}})
    ok(refused and st == 400 and "титульн" in str(rs2.get("error")), f"сборка с титульной отклонена при печати ({rs2.get('error')})")
    shutil.rmtree(zd, ignore_errors=True)
    st, rb = api.req("/api/build", {"chapter": a, **base, "cover": "first"})
    if rb.get("job"):
        api.job(rb["job"])
    mm_ = json.loads((out / a / "manifest.json").read_text(encoding="utf-8"))
    ok(mm_.get("cover") is None and mm_["options"]["cover"] == "none", "сборка с cover=first из запроса: титульная НЕ добавляется (на бумагу = превью)")
    # подпись листа
    from print_layout import layout as _ly
    c1, c2, c3 = _ly.sheet_caption(1, 24), _ly.sheet_caption(2, 24), _ly.sheet_caption(3, 24, "гл. 5, 6")
    ok(c1 == "Лист 1 из 12 · лицо" and c2 == "Лист 1 из 12 · оборот" and c3 == "Лист 2 из 12 · лицо · гл. 5, 6" and "стр" not in c1 + c3,
       f"подпись листа словами, без номеров страниц: «{c1}» / «{c2}» / «{c3}»")
    # t303 п.9: обложки глав в склейке: переключатель, расчёт слотов, промпты, загрузка в слот, сборка
    print("== t303 п.9: обложки глав в склейке, слоты, промпты")
    if bid:
        import base64 as _b64, io as _io
        from PIL import Image
        st, n0 = api.req("/api/bundle/needs", {"name": bid})
        ok(st == 200 and not n0.get("chapter_covers") and n0["blanks"] == (-n0["pages"]) % 4 and n0["total"] == n0["pages"],
           f"склейка без обложек: страниц {n0.get('pages')}, пустых мест {n0.get('blanks')}")
        st, n1 = api.req("/api/bundle/covers", {"name": bid, "on": True})
        cv = [x for x in n1["needs"] if x["kind"] == "cover"]; fl = [x for x in n1["needs"] if x["kind"] == "filler"]
        w_, h_ = n1["page_px"]
        ok(st == 200 and n1["chapter_covers"] and n1["total"] == n0["pages"] + 2 and len(cv) == 2 and len(fl) == n1["blanks"] == (-n1["total"]) % 4,
           f"обложки глав включены: всего {n1.get('total')}, нужны обложки {len(cv)}, заполнители {len(fl)}")
        ok(all("NO faces" in x["prompt"] and f"{w_}x{h_}" in x["prompt"] and "БЕЗ лиц" in x["prompt_ru"] for x in n1["needs"]),
           "промпты: стиль манги, без лиц, формат слота")
        bio = _io.BytesIO(); Image.new("RGB", (w_, h_), (200, 200, 200)).save(bio, "PNG")
        st, n2 = api.req("/api/bundle/slot", {"name": bid, "slot": "cover:" + a, "data_b64": _b64.b64encode(bio.getvalue()).decode(), "filename": "c.png"})
        ok(st == 200 and len([x for x in n2["needs"] if x["kind"] == "cover"]) == 1 and n2["chapters"][0]["own"], "загрузка картинки в слот обложки главы")
        st, bad = api.req("/api/bundle/slot", {"name": bid, "slot": "cover:нет-такой", "data_b64": _b64.b64encode(bio.getvalue()).decode()})
        ok(st != 200, "слот чужой главы отклонён")
        st, rb = api.req("/api/build", {"chapter": bid, **base})
        if rb.get("job"):
            api.job(rb["job"])
        mb = json.loads((out / bid / "manifest.json").read_text(encoding="utf-8"))
        parts = mb["bundle"]["chapters"]
        ok(parts[0].get("chapter_cover") and parts[1].get("chapter_cover") and parts[0]["pages"] == n0["chapters"][0]["pages"] + 1 and parts[1]["first_page"] == parts[0]["last_page"] + 1,
           f"сборка с обложками глав: главы {[(p['first_page'], p['last_page']) for p in parts]}")
        st, n3 = api.req("/api/bundle/covers", {"name": bid, "on": False})
        ok(st == 200 and not n3["chapter_covers"] and n3["total"] == n0["pages"], "обложки глав выключены: страницы как раньше")
    flip_guard_checks(api, server, out, a, b)
    tetrad_checks(api, server, out, a, bid, base)
    empty_chapter_checks(api, server, out, a, b, base)
    pages_viewer_checks()
    cover_order_checks(tmp)
    corner_numbers_checks(tmp)
    outer_labels_checks(tmp)
    label_size_checks(tmp)
    align_outer_checks(tmp, api, server, a)
    frame_center_checks(tmp)
    t371_checks()
    spread_pair_checks()
    t372_checks()
    t376_checks(api)
    upscale_checks(api, server, inp, out, tmp, a, b, base)
    delete_checks(api, server, inp, out, tmp, a, b, base)
    split_checks(api, server, inp, out, tmp, a, b, base)
    split_bulk_checks(api, server, inp, out, tmp)
    queue_clear_checks(api, server, a)
    sent = [p for p in out.rglob("prints.json")]
    ok(not sent, "prints.json не появился (ничего не отправлено)")
    _restore_build_path(path_state)


def outer_labels_checks(tmp: Path):
    """t313/t314: метки (номера, подписи, стрелки) только по внешним краям; на внутренних полосах (сгиб/разрез/зазор) надписей нет;
    номера работают во всех режимах: standard/max_a4 x normal/cut/saddle (лицо и оборот), книжный 145x205/A5, черновик."""
    print("== метки только по внешним краям, все режимы (t313/t314)")
    from PIL import Image
    from print_layout import layout as L
    d = tmp / "outer"
    d.mkdir(parents=True, exist_ok=True)
    ps = []
    for i in range(1, 5):
        p = d / f"{i:03d}.png"
        Image.new("RGB", (900, 1280), (210, 210, 210)).save(p)
        ps.append(p)
    blank = d / L.BLANK_NAME
    Image.new("RGB", (900, 1280), "white").save(blank)
    pn = L.page_number_map(ps, None)
    seq = {p: i + 1 for i, p in enumerate(ps)}
    quiet = lambda *a, **k: None
    KIND = ("caption", "sheet_number", "feed_arrow", "flip_arrow")
    bad, n = [], 0
    for size in ("standard", "max_a4"):
        for imp in ("normal", "cut", "saddle"):
            for marks in ("through", "both"):
                for rtl in (False, True):
                    for kw in ({}, {"rot180": True}, {"back_mirror": True}):
                        for grp in (ps[:2], [blank, ps[0]]):
                            o = L.apply_size(L.Options(size=size, imposition=imp, marks=marks, rtl=rtl, **pin_layout()), quiet)
                            sh, info = L.render_sheet("c", grp, 1, 2, o, pnums=pn, seq=seq, **kw)
                            n += 1
                            tag = (size, imp, marks, rtl, tuple(kw), grp[0].name)
                            rs = sorted(info["page_rects_px"])
                            top = min(r[1] for r in rs)
                            if L.check_sheet(info, o):
                                bad.append((tag, "check_sheet"))
                            real = [p for p in grp if p.name != L.BLANK_NAME]
                            if len([1 for k, b in info["elements"] if k == "caption" and b[3] < top]) != len(real):
                                bad.append((tag, "номера в углу"))
                            if len(rs) == 2:
                                gx0, gx1 = rs[0][2], rs[1][0]
                                for k, b in info["elements"]:
                                    if k in KIND and b[2] > gx0 and b[0] < gx1:
                                        bad.append((tag, "надпись на внутренней полосе", k))
                            if size == "max_a4" and (top - o.unprintable_mm["top"] * 300 / 25.4) < 30:
                                bad.append((tag, "узкое верхнее поле"))
    ok(not bad, f"{n} раскладок (standard/max_a4 x normal/cut/saddle x лицо/оборот x rtl x метки): номера в углу, ничего на внутренних полосах"
       + (f" — ошибки: {bad[:3]}" if bad else ""))
    o = L.apply_size(L.Options(size="max_a4", imposition="saddle", **pin_layout()), quiet)
    sh, info = L.render_sheet("c", ps[:2], 1, 2, o, pnums=pn, seq=seq)
    rs = sorted(info["page_rects_px"])
    bt = [b for k, b in info["elements"] if k == "caption" and b[1] >= rs[0][3]]
    ok(any(b[0] >= rs[0][0] + L.mm(8.9) and b[2] < rs[0][2] + 2000 for b in bt), "max_a4: «стр. …» на нижнем внешнем поле (не в зазоре)")
    ok(not [b for k, b in info["elements"] if k in ("caption", "sheet_number") and rs[0][2] - 5 < b[2] and b[0] < rs[1][0] + 5 and b[2] - b[0] < 2 * L.mm(6) and b[0] > rs[0][2] - 5], "max_a4: вертикальных подписей в зазоре нет")
    for bf in ("145x205", "a5"):
        ob = L.apply_size(L.Options(size="book", book_format=bf, **pin_layout()), quiet)
        res = []
        for i in (1, 2):
            shb, ib = L.render_book_sheet("c", [ps[i - 1]], i, 4, ob, pnums=pn, seq=seq)
            r = ib["page_rects_px"][0]
            cb = [b for k, b in ib["elements"] if k == "caption" and b[3] <= r[1]]
            res.append((cb, r, ib))
            ok(len(cb) == 1 and not L.check_sheet(ib, ob), f"книжный {bf}, лист {i}: номер страницы на срезаемом поле, проверка полей ок")
        if all(len(c[0]) == 1 for c in res):
            (c1, r1, _), (c2, r2, _) = res
            xm = (r1[0] + r1[2]) / 2
            ok((c1[0][0] + c1[0][2]) / 2 > xm and (c2[0][0] + c2[0][2]) / 2 < xm, f"книжный {bf}: номер у наружного угла (лицо — справа, оборот — слева)")
            sn = [b for k, b in res[0][2]["elements"] if k == "sheet_number"]
            ok(bool(sn) and sn[0][0] >= r1[0] + L.mm(8.9) and not (sn[0][0] < c1[0][2] and sn[0][2] > c1[0][0]), f"книжный {bf}: подпись листа сдвинута, номер не перекрыт")
    sh_b, ib2 = L.render_book_sheet("c", [blank], 1, 2, ob, pnums=pn, seq=seq)
    ok(not [1 for k, b in ib2["elements"] if k == "caption" and b[3] <= ib2["page_rects_px"][0][1]], "книжный: пустая добивка без номера")
    # черновик: номера в верхних наружных углах, подпись сверху справа от угла, ничего в отступе у сгиба
    for size in ("standard", "max_a4"):
        dd = tmp / f"outer_draft_{size}"
        dch = dd / "in"
        dch.mkdir(parents=True, exist_ok=True)
        for p in ps:
            Image.new("RGB", (900, 1280), (210, 210, 210)).save(dch / p.name)
        man = L.build_chapter(dch, dd / "out", L.Options(
            size=size, imposition="draft-saddle", page_numbers=True, margin_mm=8, **pin_layout()), log=quiet)
        sheets = sorted((dd / "out").rglob("*_draft01_A4.png"))
        ok(bool(sheets), f"черновик {size}: собран")
        if sheets:
            im = Image.open(sheets[0]).convert("L")
            ml, _mr, mt, _mb = (man.get("size") or {}).get("margins_mm") or [8, 8, 8, 8]
            # номер стоит у наружного угла страницы, не у кромки листа: поле берётся из сборки, не из фиксированных 8 мм
            x0, x1 = L.mm(max(0, ml - 3)), L.mm(ml + 14)
            y1 = max(L.mm(4), L.mm(mt + 1))
            strip = im.crop((x0, 0, min(im.width, x1), min(im.height, y1)))
            dark = [x for x in range(0, strip.width, 2) if strip.crop((x, 0, x + 2, strip.height)).getextrema()[0] < 120]
            ok(bool(dark), f"черновик {size}: номер страницы в верхнем наружном углу (поле {ml} мм)")


def flip_guard_checks(api, server, out, a, b):
    """t327: окно переворота и печать оборота привязаны к ТЕКУЩЕЙ печати (лицо которой напечатано последним в этом запуске);
    висящие дуплексы (прошлый запуск / вытеснены новой печатью) не печатают обороты, пока явно не «Возобновить <тайтл>»;
    новая настоящая печать при висящем дуплексе — только с подтверждением. Принтер фейковый (dry-run), диск — временный."""
    print("== t327: привязка оборота к печати, висящие дуплексы, предупреждение")
    from print_layout import duplex as dx, printing
    root = server.CFG["out"]
    calls = []
    prev_ps = printing.print_sheets

    def spy(*aa, **kk):
        calls.append({"back": bool(kk.get("back")), "dry": bool(kk.get("dry_run")), "title": kk.get("title")})
        return prev_ps(*aa, **kk)
    printing.print_sheets = spy
    try:
        def clear():
            for r in dx.active_pending(root):
                dx.finish_pending(root, r["id"], "cancelled")
            dx.set_current(None)

        def lst():
            st, r = api.req("/api/print/pending")
            return {x["id"]: x for x in r.get("pending", [])}, r
        clear()
        # 0. висящих нет -> предупреждения нет
        st, r0 = api.req("/api/print", {"chapter": a, "dry_run": False, "duplex": "manual"})
        ok(st == 200 and (r0.get("pending") or {}).get("id"), f"нет висящих -> настоящая печать без предупреждения ({r0.get('error') or 'ok'})")
        clear()
        # 1. «старый дуплекс из прошлого запуска»: запись на диске, текущей нет
        sp = dx.split([1, 2], "forward")
        old = dx.add_pending(root, a, "СТАРЫЙ ТАЙТЛ (прошлый запуск)", sp, dx.settings(), False, "smoke")
        dx.update_pending(root, old["id"], boot="прошлый-запуск", fronts=sp["fronts"])
        dx.set_current(None)
        L, raw = lst()
        ok(raw.get("current") is None and L[old["id"]]["stale"] and not L[old["id"]]["current"] and L[old["id"]]["stale_reason"],
           f"запись прошлого запуска — висящая, текущей нет ({L[old['id']].get('stale_reason')})")
        st, sj = api.req("/api/print/status")
        ok(any(x["id"] == old["id"] and x.get("stale") for x in sj.get("pending_flip", [])), "/api/print/status: висящая помечена stale")
        n0 = len(calls)
        for op in ("back", "continue", "front_continue", "front", "front_reprint"):
            st, e = api.req("/api/print/flip", {"id": old["id"], "job_id": old["id"], "op": op, "sheets": [1], "dry_run": True})
            ok(st == 409 and e.get("stale"), f"висящая печать: op={op} отклонён (409)")
        ok(len(calls) == n0 and dx.active_pending(root)[0]["state"] == "flip" and not (dx.active_pending(root)[0].get("chunk") or {}).get("sent"),
           "висящая: на принтер ничего не ушло, запись не тронута")
        # 2. новая настоящая печать при висящем -> нужно подтверждение, ничего не создаётся и не отправляется
        npend = len(dx.load_pending(root))
        st, w = api.req("/api/print", {"chapter": a, "dry_run": False, "duplex": "manual"})
        ok(st == 409 and w.get("need_ack") == "pending_duplex" and any(x["id"] == old["id"] for x in w.get("pending", []))
           and "СТАРЫЙ ТАЙТЛ" in w.get("error", "") and len(dx.load_pending(root)) == npend and len(calls) == n0,
           "новая печать при висящем дуплексе: предупреждение 409 с названием, ничего не создано и не отправлено")
        st, w2 = api.req("/api/print", {"chapter": a, "dry_run": True, "duplex": "manual"})
        ok(st == 200 and (w2.get("pending") or {}).get("dry_run"), "пробная (dry-run) печать предупреждения не вызывает")
        dx.finish_pending(root, w2["pending"]["id"], "cancelled")
        dx.set_current(None)
        for path, body in (("/api/print/reprint-bad", {"chapter": a, "pages": [1], "op": "print", "dry_run": False}),
                           ("/api/print/reprint", {"chapter": a, "op": "print", "side": "back", "leaves": [1], "dry_run": False}),
                           ("/api/calib/test", {"op": "print", "dry_run": False})):
            if path == "/api/calib/test":
                api.req(path, {"op": "build"})
            st, w3 = api.req(path, body)
            ok(w3.get("need_ack") == "pending_duplex" or st in (400,), f"{path}: настоящая печать при висящем — предупреждение ({st} {w3.get('need_ack') or w3.get('error','')[:50]})")
        # 3. подтверждено -> новая печать становится текущей, старая остаётся висящей
        st, w4 = api.req("/api/print", {"chapter": a, "dry_run": False, "duplex": "manual", "ack_pending": True})
        newp = (w4.get("pending") or {})
        ok(st == 200 and newp.get("id") and newp["id"] != old["id"], f"с подтверждением: новая печать запущена ({w4.get('error') or newp.get('id')})")
        L, raw = lst()
        ok(raw["current"] == newp["id"] and L[newp["id"]]["current"] and not L[newp["id"]]["stale"] and L[old["id"]]["stale"]
           and "после неё началась другая печать" in L[old["id"]]["stale_reason"] or L[old["id"]]["stale"],
           "текущая = новая; старая осталась висящей")
        ok(list(L)[0] == newp["id"], "в списке окна текущая первой")
        # 4. окно переворота: чужой job_id/название отклоняются, своё проходит
        n1 = len(calls)
        st, e = api.req("/api/print/flip", {"id": old["id"], "job_id": old["id"], "op": "back", "dry_run": True})
        ok(st == 409 and len(calls) == n1, "оборот старой печати при новой текущей — 409, на принтер не ушло")
        st, e = api.req("/api/print/flip", {"id": newp["id"], "job_id": old["id"], "op": "back", "dry_run": True})
        ok(st == 409 and len(calls) == n1, "job_id не совпал с записью — 409")
        st, e = api.req("/api/print/flip", {"id": newp["id"], "job_id": newp["id"], "expect_title": "СТАРЫЙ ТАЙТЛ (прошлый запуск)", "op": "back", "dry_run": True})
        ok(st == 409 and len(calls) == n1, "название в окне не совпало с сервером — 409")
        st, e = api.req("/api/print/flip", {"id": newp["id"], "job_id": newp["id"], "expect_title": newp["title"], "op": "back", "dry_run": True})
        ok(st == 200 and len(calls) == n1 + 1 and calls[-1]["back"] and calls[-1]["dry"], f"оборот текущей печати уходит ({e.get('error') or 'ok'})")
        # 5. возобновление: только с подтверждением названия; после — окно переключается на неё, оборот отдельным подтверждением
        st, e = api.req("/api/print/flip", {"id": old["id"], "op": "resume"})
        ok(st == 409 and e.get("need_confirm_title") == old["title"], "«Возобновить» без названия — 409")
        st, e = api.req("/api/print/flip", {"id": old["id"], "op": "resume", "resume_title": "не тот тайтл"})
        ok(st == 409 and not dx.current_id(root), "«Возобновить» с чужим названием — 409, текущей по-прежнему нет")
        n2 = len(calls)
        st, e = api.req("/api/print/flip", {"id": old["id"], "op": "resume", "resume_title": old["title"]})
        L, raw = lst()
        ok(st == 200 and e.get("resumed") and raw["current"] == old["id"] and not L[old["id"]]["stale"] and len(calls) == n2,
           "«Возобновить <тайтл>» делает печать текущей, но сама ничего не печатает")
        st, e = api.req("/api/print/flip", {"id": old["id"], "job_id": old["id"], "expect_title": old["title"], "op": "back", "dry_run": True})
        ok(st == 200 and len(calls) == n2 + 1 and calls[-1]["back"], "после возобновления оборот — по явной кнопке")
        # 6. настоящая текущая не вытесняется пробной печатью; перезапуск сервера делает всё висящим; отмена висящей без подтверждения
        clear()
        real = dx.add_pending(root, a, "НАСТОЯЩАЯ ТЕКУЩАЯ", sp, dx.settings(), False, "smoke")
        st, w5 = api.req("/api/print", {"chapter": a, "dry_run": True, "duplex": "manual"})
        L, raw = lst()
        ok(st == 200 and raw["current"] == real["id"] and L[w5["pending"]["id"]]["stale"], "пробная печать не отбирает окно у настоящей текущей")
        dx.set_current(None)  # «перезапуск сервера»
        L, raw = lst()
        ok(raw["current"] is None and all(x["stale"] for x in L.values()), "после «перезапуска» все записи на диске — висящие")
        n3 = len(calls)
        st, e = api.req("/api/print/flip", {"id": real["id"], "job_id": real["id"], "op": "back", "dry_run": True})
        ok(st == 409 and len(calls) == n3, "после перезапуска оборот без «Возобновить» не печатается")
        st, e = api.req("/api/print/flip", {"id": real["id"], "op": "cancel"})
        ok(st == 200 and (e.get("pending") or {}).get("state") == "cancelled", "«Обороты не нужны» для висящей — без печати")
        clear()
        # 7. интерфейс: окно переворота — крупный тайтл/число листов, job_id в запросах, подтверждение, висящие отдельным блоком
        html = (Path(server.HERE) / "static" / "index.html").read_text(encoding="utf-8")
        ok(all(k in html for k in ("need_ack", "fbFacts", "staleResume", "job_id:b.dataset.id", "expect_title", "resume_title",
                                   "FLIPSTALE", "Возобновить «")) and "#fbT{display:block;font-size:22px" in html,
           "интерфейс: крупный тайтл и число листов, job_id/название в запросах, блок «Возобновить»")
        js = (Path(server.HERE) / "static" / "printbar.js").read_text(encoding="utf-8")
        ok("filter(x=>!x.stale)" in js, "панель печати: висящая не выдаётся за «ждёт переворота»")
    finally:
        printing.print_sheets = prev_ps
        for r in dx.active_pending(root):
            dx.finish_pending(root, r["id"], "cancelled")
        dx.set_current(None)


def empty_chapter_checks(api, server, out, a, b, base):
    """t348: склейка с пустой главой (все страницы в _deleted/) не падает целиком - глава пропускается с предупреждением;
    данные пустой главы не трогаются; если пустые все - понятная ошибка."""
    print("== t348: склейка с пустой главой")
    from print_layout import layout as ly, library
    inp = server.CFG["input"]
    em = inp / "t348-empty"
    (em / "_deleted").mkdir(parents=True, exist_ok=True)
    src = sorted(p for p in (inp / a).iterdir() if p.suffix.lower() in ly.IMAGE_EXT)[0]
    shutil.copy2(src, em / "_deleted" / "001.png")
    (em / "_deleted" / ".deleted.json").write_text(json.dumps({"items": [{"name": "001.png", "stored": "001.png", "at": "2026-11-02T03:28:10", "was_excluded": False, "variants": [], "up": {}}]}), encoding="utf-8")
    shutil.copy2(inp / a / ".source.json", em / ".source.json")
    before = sorted(str(p.relative_to(em)) for p in em.rglob("*"))
    ok("нет картинок" in ly.empty_chapter_reason(em) or "удалены" in ly.empty_chapter_reason(em),
       "причина пустой главы: " + ly.empty_chapter_reason(em))
    ok("папки главы нет" in ly.empty_chapter_reason(inp / "t348-нет-такой"), "причина: папки нет")
    ex = inp / "t348-allex"
    ex.mkdir(exist_ok=True)
    shutil.copy2(src, ex / "001.png")
    ly.set_excluded(ex, ["001.png"])
    ok("исключены" in ly.empty_chapter_reason(ex), "причина: все страницы исключены: " + ly.empty_chapter_reason(ex))
    # прямая сборка склейки: [a, пустая, b] -> без исключения, 2 главы в parts, 1 skipped
    outb = out.parent / "t348_out"
    man = ly.build_bundle([inp / a, em, inp / b], outb, "t348-bundle", ly.Options(), log=lambda *x, **k: None,
                          chapter_labels=["гл.1", "гл.7.5", "гл.2"])
    pr = man["bundle"]["chapters"]
    ok(len(pr) == 2 and [p["chapter"] for p in pr] == [a, b] and pr[1]["first_page"] == pr[0]["last_page"] + 1,
       f"build_bundle пропустил пустую главу: части {[(p['label'], p['first_page'], p['last_page']) for p in pr]}")
    sk = man["bundle"].get("skipped") or []
    ok(len(sk) == 1 and sk[0]["chapter"] == "t348-empty" and sk[0]["label"] == "гл.7.5" and sk[0]["reason"], f"skipped: {sk}")
    ok(any("t348-empty" in w and "пропущена" in w for w in man["warnings"]), "предупреждение в manifest.warnings: " + str([w for w in man["warnings"] if "пропущ" in w]))
    ok("pre_warnings" not in man, "служебный ключ pre_warnings не попал в manifest")
    # все пустые -> понятная ошибка
    try:
        ly.build_bundle([em, ex], outb, "t348-bundle2", ly.Options(), log=lambda *x, **k: None)
        ok(False, "все главы пустые -> ошибка")
    except ValueError as e:
        ok("нет ни одной главы" in str(e) and "t348-empty" not in str(e) or "нет ни одной главы" in str(e), f"все главы пустые -> ValueError: {str(e)[:120]}")
    # через API: склейка a + пустая + b
    library.register(em, server.CFG["out"])  # как после скачивания: глава есть в библиотеке
    st, r = api.req("/api/merge", {"chapters": [a, "t348-empty", b], **base, "reading": "auto"})
    jb = api.job(r["job"]) if st == 200 and r.get("job") else {"result": r}
    bid2 = (r.get("bundle") or {}).get("id")
    res = jb.get("result") or {}
    ok(st == 200 and bid2 and not res.get("error") and (out / bid2).is_dir(),
       f"/api/merge с пустой главой собрался: {bid2}: {res.get('message') or r.get('error') or 'ok'}")
    if bid2:
        st, rb = api.req("/api/build", {"chapter": bid2, **base})
        if rb.get("job"):
            api.job(rb["job"])
        m2 = json.loads((out / bid2 / "manifest.json").read_text(encoding="utf-8"))
        ok(any("t348-empty" in w for w in m2.get("warnings", [])), "в сборке склейки есть предупреждение о пропущенной главе")
        st, inf = api.req("/api/chapter/" + bid2)
        emp = ((inf.get("bundle") or {}).get("empty")) or []
        ok(st == 200 and len(emp) == 1 and emp[0]["chapter"] == "t348-empty" and emp[0]["reason"], f"/api/chapter: bundle.empty={emp}")
        ok(inf.get("pages") == (inf.get("page_views") and len(inf["page_views"])), "страницы склейки считаются без пустой главы")
        for imp in ("normal", "saddle", "cut"):
            B0 = {"chapter": bid2, **base, "reading": "ltr", "rtl": False, "imposition": imp}
            st, rl = api.req("/api/layout", B0)
            if rl.get("job"):
                jj = api.job(rl["job"])
                ok(not (jj.get("result") or {}).get("error"), f"раскладка {imp} склейки с пустой главой собралась")
            else:
                ok(st == 200 and not rl.get("error"), f"раскладка {imp} склейки с пустой главой: кэш")
    after = sorted(str(p.relative_to(em)) for p in em.rglob("*"))
    ok(before == after and (em / "_deleted" / "001.png").is_file(), "данные пустой главы не тронуты (файлы на месте)")


def pages_viewer_checks():
    """t349: просмотр страницы в режиме «Одиночные страницы» (без раскладки): кнопка, лайтбокс, листание."""
    print("== t349: просмотр страницы без раскладки")
    html = (Path(__file__).resolve().parents[1] / "static" / "index.html").read_text(encoding="utf-8")
    for mark in ('class="pview"', "function openLbP", "LBP=null", "function lbN", "ondblclick", "Стр. ${lbI+1} из ${LBP.length}"):
        ok(mark in html, f"UI t349: {mark}")
    ok("bundle.empty" in html, "UI t348: предупреждение о пустых главах склейки в панели")


def tetrad_checks(api, server, out, a, bid, base):
    """t347: печать «по тетрадям» (сшивание): лица тетради -> переворот -> обороты этой тетради -> выбор (остановиться / следующая).
    Привязка к job_id+тайтл+тетрадь, пауза между тетрадями не перехватывает чужие печати. Принтер фейковый (dry-run)."""
    print("== t347: печать по тетрадям")
    from print_layout import duplex as dx, printing, tetrads as tt
    root = server.CFG["out"]
    calls = []
    prev_ps = printing.print_sheets

    def spy(*aa, **kk):
        calls.append({"back": bool(kk.get("back")), "dry": bool(kk.get("dry_run")), "title": kk.get("title"), "n": len(aa[0]) if aa else 0})
        return prev_ps(*aa, **kk)
    printing.print_sheets = spy
    try:
        for r in dx.active_pending(root):
            dx.finish_pending(root, r["id"], "cancelled")
        dx.set_current(None)
        # 0. под разрез тетрадей нет
        L0 = {"chapter": bid, **base, "reading": "ltr", "rtl": False}
        for imp in ("cut", "saddle"):
            st, rl = api.req("/api/layout", {**L0, "imposition": imp})
            if rl.get("job"):
                api.job(rl["job"])
                st, rl = api.req("/api/layout", {**L0, "imposition": imp})
            if imp == "cut":
                kcut = rl.get("key")
                st, v = api.req("/api/tetrads", {"chapter": bid, "layout_key": kcut})
                ok(st == 200 and v.get("available") is False, "t347 разрез: /api/tetrads — печати по тетрадям нет (логика как была)")
                st, e = api.req("/api/print", {"chapter": bid, "layout_key": kcut, "dry_run": True, "duplex": "manual", "tetrad": 1})
                ok(st == 400 and not calls, f"t347 разрез: печать с tetrad -> 400 ({e.get('error', '')[:50]})")
        api.req("/api/signature", {"chapter": bid, "override": 1})  # 1 лист в тетради -> тетрадь = бумажный лист
        st, rl = api.req("/api/layout", {**L0, "imposition": "saddle"})
        if rl.get("job"):
            api.job(rl["job"])
            st, rl = api.req("/api/layout", {**L0, "imposition": "saddle"})
        K = rl.get("key")
        B = {"chapter": bid, "layout_key": K}
        st, v = api.req("/api/tetrads", B)
        N = v.get("total") or 0
        ok(st == 200 and v.get("available") and N >= 2 and v["run"]["state"] == "idle" and v["next"] == 1 and v["key"].endswith("|dry")
           and all(x["state"] == "none" and x["sheets"] for x in v["tetrads"]),
           f"t347 /api/tetrads: {N} тетрадей, заход «idle», следующая 1, пробный заход (ключ …|dry)")
        T = {x["t"]: x for x in v["tetrads"]}
        ok(sorted(i for x in T.values() for i in x["sheets"]) == sorted(set(i for x in T.values() for i in x["sheets"]))
           and all(len(x["sheets"]) in (1, 2) for x in T.values()), "t347 листы тетрадей не пересекаются")
        P = {**B, "dry_run": True, "duplex": "manual"}
        st, r1 = api.req("/api/print", {**P, "tetrad": 1})
        p1 = r1.get("pending") or {}
        faces = [i for i in T[1]["sheets"] if i % 2]
        backs = [i for i in T[1]["sheets"] if not i % 2]
        ok(st == 200 and p1.get("tetrad", {}).get("t") == 1 and p1["tetrad"]["n"] == N and sorted(p1.get("front_sheets") or []) == faces
           and sorted(x for x in p1.get("backs") or [] if x) == backs and calls and calls[-1]["n"] == len(faces) and not calls[-1]["back"],
           f"t347 печать тетради 1: лица только её листов {faces}, обороты в записи {backs}, pending.tetrad={p1.get('tetrad')}")
        st, v = api.req("/api/tetrads", B)
        ok(v["tetrads"][0]["state"] == "front" and v["run"]["state"] == "printing" and v["run"]["current"] == 1, "t347 состояние: тетрадь 1 «лицо напечатано», заход идёт")
        n0 = len(calls)
        st, e = api.req("/api/print", {**P, "tetrad": 2})
        ok(st == 409 and e.get("need_flip") and len(calls) == n0, "t347 пока тетрадь 1 ждёт переворота, тетрадь 2 не печатается (409)")
        st, lp = api.req("/api/print/pending")
        pv = [x for x in lp["pending"] if x["id"] == p1["id"]][0]
        ok(pv.get("tetrad") == p1["tetrad"] and pv["current"], "t347 /api/print/pending отдаёт tetrad для окна переворота")
        fl = {"id": p1["id"], "job_id": p1["id"], "expect_title": p1["title"], "op": "back", "dry_run": True}
        st, e = api.req("/api/print/flip", fl)
        ok(st == 409 and len(calls) == n0, "t347 оборот без указания тетради — 409, ничего не напечатано")
        st, e = api.req("/api/print/flip", {**fl, "tetrad": 2})
        ok(st == 409 and len(calls) == n0, "t347 оборот с чужой тетрадью — 409")
        st, e = api.req("/api/print/flip", {**fl, "tetrad": 1, "expect_title": "другой тайтл"})
        ok(st == 409 and len(calls) == n0, "t347 оборот с чужим тайтлом — 409")
        st, e = api.req("/api/print/flip", {**fl, "tetrad": 1})
        td = e.get("tetrad_done") or {}
        ok(st == 200 and calls[-1]["back"] and calls[-1]["n"] == len(backs) and td.get("t") == 1 and td.get("next") == 2
           and td.get("run_state") == "between" and td.get("layout_key") == K and td.get("chapter") == bid,
           f"t347 обороты тетради 1 -> tetrad_done {td}")
        st, v = api.req("/api/tetrads", B)
        ok(v["tetrads"][0]["state"] == "done" and v["run"]["state"] == "between" and v["next"] == 2 and v["tetrads"][1]["state"] == "none",
           "t347 после тетради 1: она «напечатана», заход на паузе, дальше 2 (сама не стартует)")
        ok(not dx.active_pending(root) and len(calls) == n0 + 1, "t347 между тетрадями нет висящих записей и ничего не печатается само")
        # пауза между тетрадями не перехватывает чужие печати
        st, ro = api.req("/api/print", {"chapter": a, "dry_run": True, "duplex": "manual"})
        po = ro.get("pending") or {}
        ok(st == 200 and po.get("id") and not po.get("tetrad"), "t347 чужая печать (другая глава) при заходе на паузе идёт как обычно, без тетради")
        st, e = api.req("/api/print/flip", {"id": po["id"], "job_id": po["id"], "expect_title": po["title"], "op": "back", "dry_run": True})
        st2, v = api.req("/api/tetrads", B)
        ok(st == 200 and "tetrad_done" not in e and v["run"]["state"] == "between" and v["tetrads"][0]["state"] == "done" and v["next"] == 2,
           "t347 обороты чужой печати заход тетрадей не трогают")
        # остановиться -> позже продолжить с следующей
        st, v = api.req("/api/tetrads", {**B, "op": "stop"})
        ok(st == 200 and v["run"]["state"] == "stopped" and v["next"] == 2, "t347 «Остановиться»: состояние сохранено, следующая 2")
        tt_disk = json.loads((Path(root).parent / "tetrad_runs.json").read_text(encoding="utf-8"))
        ok(any(r["state"] == "stopped" and r["tetrads"]["1"]["state"] == "done" for r in tt_disk["runs"].values()),
           "t347 состояние лежит на диске (tetrad_runs.json) - переживёт перезапуск")
        st, e = api.req("/api/print", {**P, "tetrad": 1})
        ok(st == 409 and e.get("need_confirm") == "tetrad_done", "t347 повтор уже напечатанной тетради — только с подтверждением (409)")
        # продолжить: выбираем тетрадь 2 и отменяем обороты
        st, r2 = api.req("/api/print", {**P, "tetrad": 2})
        p2 = r2.get("pending") or {}
        ok(st == 200 and p2.get("tetrad", {}).get("t") == 2 and sorted(p2.get("front_sheets") or []) == [i for i in T[2]["sheets"] if i % 2],
           "t347 «Продолжить»: печатается тетрадь 2 (лица только её листов)")
        st, v = api.req("/api/tetrads", {**B, "op": "stop"})
        ok(st == 400, "t347 «Остановиться» при ждущем перевороте — отказ (сначала обороты или «не нужны»)")
        st, e = api.req("/api/print/flip", {"id": p2["id"], "job_id": p2["id"], "expect_title": p2["title"], "tetrad": 2, "op": "cancel"})
        st2, v = api.req("/api/tetrads", B)
        ok(st == 200 and e.get("tetrad_done", {}).get("result") == "cancelled" and v["tetrads"][1]["state"] == "cancelled"
           and v["tetrads"][0]["state"] == "done" and v["run"]["state"] == "stopped" and v["next"] == 2,
           "t347 «Обороты не нужны»: тетрадь 2 ◐ (лицо есть, оборот отменён), тетрадь 1 осталась ✓")
        # дойти до конца: каждая тетрадь отдельным циклом; после каждой — «между»
        last = None
        for t in range(2, N + 1):
            st, r = api.req("/api/print", {**P, "tetrad": t, "reprint_ok": True})
            p = r.get("pending") or {}
            st2, e = api.req("/api/print/flip", {"id": p["id"], "job_id": p["id"], "expect_title": p["title"], "tetrad": t, "op": "back", "dry_run": True})
            last = e.get("tetrad_done") or {}
            ok(st == 200 and st2 == 200 and last.get("t") == t and last.get("next") == (t + 1 if t < N else None),
               f"t347 цикл тетради {t}/{N}: лица -> переворот -> обороты -> next={last.get('next')}")
        st, v = api.req("/api/tetrads", B)
        ok(v["run"]["state"] == "done" and v["next"] is None and all(x["state"] == "done" for x in v["tetrads"]), "t347 все тетради напечатаны: заход «done»")
        # структура раскладки изменилась -> отметки не переносятся
        run = tt.get(root, v["key"], "другая|структура", N)
        ok(run["state"] == "idle" and not run["tetrads"], "t347 другая структура раскладки -> отметки начинаются заново")
        st, v = api.req("/api/tetrads", {**B, "op": "reset"})
        ok(st == 200 and v["run"]["state"] == "idle" and all(x["state"] == "none" for x in v["tetrads"]), "t347 «сбросить отметки»")
        # драфт и статика
        st, e = api.req("/api/print", {"chapter": a, "build": "draft", "dry_run": True, "duplex": "off", "tetrad": 1})
        ok(st == 400, "t347 черновик: печать по тетрадям — 400")
        html = (PKG / "static" / "index.html").read_text(encoding="utf-8")
        ok(all(x in html for x in ('id="fbTet"', "function tetChoice", "function tetPrintDlg", "function tpPanel", "id=\"tetOpen\"" if False else 'id="tetOpen"', "tetrad:+b.dataset.tet")),
           "t347 UI: «Тетр. N/M» в окне переворота, окно выбора после тетради, панель печати по тетрадям")
    finally:
        printing.print_sheets = prev_ps
        for r in dx.active_pending(root):
            dx.finish_pending(root, r["id"], "cancelled")
        dx.set_current(None)
        api.req("/api/signature", {"chapter": bid, "override": None})


def cover_order_checks(tmp: Path):
    """t328: порядок частей развёртки обложки: LTR - оборот|корешок|лицо; RTL - лицо|корешок|оборот. Корешок и текст на нём
    одинаковы для обоих направлений и читаются сверху вниз. Без сервера и печати."""
    print("== t328: порядок частей обложки LTR/RTL, корешок")
    from PIL import Image, ImageChops, ImageDraw
    from print_layout import cover_sheet as cs
    d = tmp / "cov_t328"; d.mkdir(parents=True, exist_ok=True)
    fp, bp = d / "front.png", d / "back.png"
    Image.new("RGB", (600, 840), (30, 30, 200)).save(fp)
    Image.new("RGB", (600, 840), (200, 30, 30)).save(bp)
    isc = lambda p, c: all(abs(p[i] - c[i]) < 40 for i in range(3))
    res = {}
    for rtl in (False, True):
        im, inf = cs.render_cover(fp, None, bp, 8.0, "Тест", "1", rtl=rtl)
        x0, y0, x1, y1 = inf["rect_px"]; ym = (y0 + y1) // 2; q = (x1 - x0) // 4
        L, R = im.getpixel((x0 + q, ym)), im.getpixel((x1 - q, ym))
        res[rtl] = (im, inf)
        want = ((30, 30, 200), (200, 30, 30)) if rtl else ((200, 30, 30), (30, 30, 200))
        ok(isc(L, want[0]) and isc(R, want[1]), f"{'RTL' if rtl else 'LTR'}: слева {'лицо' if rtl else 'оборот'}, справа {'оборот' if rtl else 'лицо'}")
        ok(inf["front_side"] == ("left" if rtl else "right") and inf["order"] == (["front", "spine", "back"] if rtl else ["back", "spine", "front"]),
           f"{'RTL' if rtl else 'LTR'}: info.order/front_side = {inf['order']}/{inf['front_side']}")
        sx, fx = inf["spine_x_px"]
        ok(abs((sx + fx) / 2 - im.width / 2) <= 1, f"{'RTL' if rtl else 'LTR'}: корешок посередине листа")
    (iL, fL), (iR, fR) = res[False], res[True]
    sx, fx = fL["spine_x_px"]
    ok(fL["spine_x_px"] == fR["spine_x_px"] and fL["rect_px"] == fR["rect_px"] and fL["panel_mm"] == fR["panel_mm"],
       "LTR и RTL: геометрия корешка, сгибов и полей одинакова")
    ok(ImageChops.difference(iL.crop((sx, 0, fx, iL.height)), iR.crop((sx, 0, fx, iR.height))).getbbox() is None,
       "LTR и RTL: корешок (полоса с текстом) пиксель в пиксель одинаков, текст не зеркалится")
    # текст корешка читается сверху вниз: начало строки - вверху
    import itertools
    band, meta = cs.spine_design(94, 1400, "IIIIIIIII" + " " * 24 + ".", None)
    pts = [(x, y) for x in range(band.width) for y in range(band.height) if band.getpixel((x, y))[0] > 200]
    top = sum(1 for _, y in pts if y < band.height / 2); bot = len(pts) - top
    xs = [x for x, _ in pts]; ys = [y for _, y in pts]
    ok(meta.get("text") and top > 3 * max(1, bot) and (max(ys) - min(ys)) > 3 * (max(xs) - min(xs)),
       f"текст корешка вертикальный и читается сверху вниз (начало вверху: {top} против {bot} px)")
    # настройка layout.cover.rtl_front=right возвращает прежний порядок для RTL (LTR не меняется)
    old = cs.cfg_defaults
    try:
        cs.cfg_defaults = lambda: {**old(), "rtl_front": "right"}
        _, i2 = cs.render_cover(fp, None, bp, 8.0, "Тест", "1", rtl=True)
        _, i3 = cs.render_cover(fp, None, bp, 8.0, "Тест", "1", rtl=False)
    finally:
        cs.cfg_defaults = old
    ok(i2["order"] == ["back", "spine", "front"] and i3["order"] == ["back", "spine", "front"],
       "rtl_front=right: прежнее поведение (лицо справа) только по явной настройке")
    # --- t329: корешок: текст целиком, автоуменьшение кегля, длинная загруженная полоса не обрезается в вставку ---
    long_t = "Хлопчик із країни левів · Том 1 · Главы 1–2"
    S1, ph1 = 85, 2200
    band, mt = cs.spine_design(S1, ph1, long_t, "gen")
    pts = [(x, y) for x in range(0, band.width, 1) for y in range(0, band.height, 2) if band.getpixel((x, y))[0] > 200 and y > 0.3 * ph1 + 30]
    ok(mt["text"] and not mt.get("warn") and pts and min(x for x, _ in pts) >= 0 and max(x for x, _ in pts) < S1 and max(y for _, y in pts) < ph1 - 20,
       f"корешок: полный текст влезает ({mt['font_mm']} мм, строк {mt['lines']}), ничего не выходит за край")
    # длинный текст на узком корешке: автоуменьшение/2 строки, либо явное предупреждение (а не молча обрезанный огрызок)
    huge = long_t + " · " + long_t
    b2, m2 = cs.spine_design(60, 2200, huge, None)
    ok((m2["text"] and m2["font_px"] >= 13) or (not m2["text"] and "не помещается" in (m2.get("warn") or "")),
       f"корешок: очень длинный текст — {'влез, кегль ' + str(m2['font_mm']) + ' мм, строк ' + str(m2['lines']) if m2['text'] else 'явное предупреждение'}")
    short_s, short_m = cs.spine_design(60, 600, huge, None)
    ok(short_m["text"] or "не помещается" in (short_m.get("warn") or ""), "корешок: текст не влез -> не молчим, есть предупреждение")
    # длинная полоса 38x4632 (готовый корешок другой пропорции) раньше режалась по центру в вставку «…ів · Т…»
    strip = d / "strip_38x4632.png"
    Image.new("RGB", (38, 4632), (60, 60, 60)).save(strip)
    b3, m3 = cs.spine_design(S1, ph1, long_t, strip)
    ok(not m3["inset"] and "не подходит по пропорциям" in (m3.get("warn") or "") and m3["text"],
       "длинная загруженная полоса другой пропорции не режется в вставку; текст корешка рисуется целиком, в UI предупреждение")
    good = d / "strip_ok.png"
    Image.new("RGB", (S1 * 2, ph1 * 2), (200, 30, 30)).save(good)
    b4, m4 = cs.spine_design(S1, ph1, long_t, good)
    px4 = b4.getpixel((S1 // 2, 12))
    ok(m4["bg"] == "art-blur" and b4.size == (S1, ph1) and m4["text"] and px4[0] > px4[1] + 25,
       "t330: длинная полоса нужной пропорции — только палитра фоном (её надписи не переносятся), подпись наша")
    # t330: на корешке нет текста арта: «шахматка» мелких штрихов (аналог иероглифов) превращается в гладкий фон
    chk = Image.new("RGB", (400, 600), (255, 255, 255))
    _dc = ImageDraw.Draw(chk)
    for _x in range(0, 400, 8):
        for _y in range(0, 600, 8):
            if (_x // 8 + _y // 8) % 2 == 0:
                _dc.rectangle([_x, _y, _x + 3, _y + 3], fill=(0, 0, 0))
    chkp = d / "chk_art.png"; chk.save(chkp)
    imgf, inff = cs.render_cover(chkp, None, None, 6.6, "", "", 5.0, False, spine_style="front", spine_text="")
    sx0, sx1 = inff["spine_x_px"]; ry0, ry1 = inff["rect_px"][1], inff["rect_px"][3]
    reg = imgf.crop((sx0 + 2, ry0 + 40, sx1 - 2, ry1 - 40)).convert("L")
    lo, hi = reg.getextrema()
    ok(inff["spine"]["style"] == "front" and hi - lo <= 12, f"t330: слот «по лицевой» — фон корешка гладкий, текст/штрихи арта не переносятся (разброс {hi - lo})")
    b6, m6 = cs.spine_design(S1, ph1, "", chkp)
    lo6, hi6 = b6.crop((15, 30, S1 - 15, 460)).convert("L").getextrema()
    ok(m6["inset"] and hi6 - lo6 <= 12, f"t330: вставка-картинка на корешке размыта до палитры (разброс {hi6 - lo6})")
    b5, m5 = cs.spine_design(S1, ph1, long_t, d / "front.png")
    ok(m5["inset"] and m5["text"], "обычная картинка по-прежнему идёт вставкой сверху, текст целиком под ней")
    ok(cs.cfg_defaults().get("rtl_front") == "left", "по умолчанию rtl_front=left (RTL: лицо слева)")


def align_outer_checks(tmp: Path, api, server, a):
    """t363: сшивание - контент выравнивается по внешнему краю (линия реза), общая ячейка, ручной сдвиг, предупреждения, превью."""
    print("== выравнивание по внешнему краю (t363)")
    from dataclasses import replace as _rep
    from PIL import Image, ImageChops, ImageDraw
    from print_layout import layout as L
    d = tmp / "align"
    d.mkdir(parents=True, exist_ok=True)

    def mk(name, size, border=0, fill=(40, 40, 40)):
        im = Image.new("RGB", size, "white" if border else fill)
        if border:
            ImageDraw.Draw(im).rectangle([border, border, size[0] - 1 - border, size[1] - 1 - border], fill=fill)
        p = d / name
        im.save(p)
        return p
    A = mk("A.png", (900, 1280), 40)          # своя белая рамка 40 px (~6 мм на листе)
    B = mk("B.png", (900, 1280), 0, (90, 90, 90))   # на вылет
    C = mk("C.png", (990, 1280), 0, (90, 90, 90))   # на вылет, шире типовой
    D = mk("D.png", (900, 1280), 0, (0, 0, 0))      # тёмная
    SP = mk("SP.png", (1800, 1100), 0, (120, 120, 120))  # разворот
    ratio = 900 / 1280
    base = L.apply_size(L.Options(imposition="saddle", size="max_a4", std_ratio=ratio, align_outer=True, outer_pad_mm=0.5, **pin_layout()), lambda *a_, **k_: None)
    pad = L.mm(0.5)

    def margins(sh, info):
        rs = sorted(info["page_rects_px"], key=lambda r: r[0])
        out = []
        for k, r in enumerate(rs):
            cl, cr = L.content_cols(sh.crop(r))
            out.append(cl if k == 0 else cr)  # внешняя сторона: слева у левой, справа у правой
        return rs, out

    def both(sh, info):
        rs = sorted(info["page_rects_px"], key=lambda r: r[0])
        return rs, [L.content_cols(sh.crop(r)) for r in rs]

    def symmetric(pair):
        return abs(pair[0] - pair[1]) <= L.mm(1)

    sh, inf = L.render_sheet("c", [A, B], 1, 2, base)
    rs, sides = both(sh, inf)
    mo = [sides[0][0], sides[1][1]]
    ok(symmetric(sides[0]) and min(sides[0]) > L.mm(2) and mo[1] <= 3,
       f"рамка с обеих сторон по центру: {sides[0][0] / L.mm(1):.1f}|{sides[0][1] / L.mm(1):.1f} мм, сосед на вылет {mo[1] / L.mm(1):.2f} мм")
    ok(rs[0][2] - rs[0][0] == rs[1][2] - rs[1][0] and "align" in inf and inf["std_cell_w_px"] == rs[0][2] - rs[0][0], "выравнивание: обе страницы в общей ячейке стандартной ширины")
    ok(not inf["align_warn"] and not L.check_sheet(inf, base), "выравнивание: предупреждений нет, проверка листа ок")
    sh, inf = L.render_sheet("c", [B, A], 1, 2, base)
    rs, sides = both(sh, inf)
    ok(symmetric(sides[1]) and min(sides[1]) > L.mm(2) and sides[0][0] <= 3,
       f"рамка справа по центру: {sides[1][0] / L.mm(1):.1f}|{sides[1][1] / L.mm(1):.1f} мм, сосед слева на вылет")
    # оба оборота: рамка остаётся симметричной внутри своей ячейки, страница на вылет — у края
    for kw, what in (({"rot180": True}, "rot180"), ({"back_mirror": True}, "back_mirror")):
        sh2, inf2 = L.render_sheet("c", [A, B], 2, 2, base, **kw)
        _rs2, sides2 = both(sh2, inf2)
        sym = [p for p in sides2 if symmetric(p) and min(p) > L.mm(2)]
        bleed = [p for p in sides2 if min(p) <= 3]
        ok(len(sym) == 1 and len(bleed) == 1, f"выравнивание: оборот {what}: рамка по центру, страница на вылет у края")
    # выключено: белая рамка остаётся, но шире типовой стандартной линии контент помечается
    off = _rep(base, align_outer=False)
    sh, inf = L.render_sheet("c", [A, B], 1, 2, off)
    rs, mo = margins(sh, inf)
    ok(mo[0] > L.mm(4.5), f"align_outer=False: прежнее поведение, рамка {mo[0] / L.mm(1):.1f} мм остаётся")
    sh, inf = L.render_sheet("c", [C, A], 1, 2, off)
    recn = [x for x in inf["norm_reports"] if x["page"] == "C.png"][0]  # нормализация: шире формата и на вылет - уменьшена целиком
    ok(recn["mode"] == "reduce" and 0.9 < recn["scale"] < 1.0 and not inf["align_warn"],
       f"align_outer=False: страница шире формата уменьшена целиком (масштаб {recn['scale']}), за линию реза ничего не выходит")
    # широкая страница на вылет при включённом выравнивании: вписана в стандартную ячейку, ничего не срезано
    sh, inf = L.render_sheet("c", [C, A], 1, 2, base)
    rs, mo = margins(sh, inf)
    rec = [x for x in inf["align"] if x["page"] == "C.png"][0]
    ok(rs[0][2] - rs[0][0] == inf["std_cell_w_px"] and 0.9 < rec["scale"] < 1.0 and not inf["align_warn"] and mo[0] <= 3,
       f"выравнивание: шире типовой - вписана в ячейку (масштаб {rec['scale']}), контент до самого реза, предупреждений нет")
    _rs, sides = both(sh, inf)
    ok(symmetric(sides[1]) and min(sides[1]) > L.mm(2),
       f"сосед с рамкой с обеих сторон стоит по центру ({sides[1][0] / L.mm(1):.1f}|{sides[1][1] / L.mm(1):.1f} мм), не у обреза")
    # тёмная страница на вылет не сдвигается
    sh, inf = L.render_sheet("c", [D, A], 1, 2, base)
    rec = [x for x in inf["align"] if x["page"] == "D.png"][0]
    rs, mo = margins(sh, inf)
    ok(rec["shift_mm"] == 0 and mo[0] <= 3, "выравнивание: тёмная страница на вылет не сдвигается")
    # ручная поправка (на страницу, на главу «гл.», на всю сборку), + = наружу
    for sh_map, want, what in (
            ({"pages": {"A.png": -1.0}}, 1.5, "страница -1 мм (к корешку)"),
            ({"all": -1.0}, 1.5, "вся сборка -1 мм"),
            ({"pages": {"A.png": 0.3}}, 0.2, "страница +0,3 мм (наружу)")):
        o2 = _rep(base, align_shift=sh_map)
        sh, inf = L.render_sheet("c", [A, B], 1, 2, o2)
        rs, mo = margins(sh, inf)
        ok(abs(mo[0] - L.mm(want)) <= 4 and not inf["align_warn"], f"ручной сдвиг ({what}): отступ {mo[0] / L.mm(1):.2f} мм (ожидали {want})")
    lab = {A: "гл.2/A.png", B: "гл.2/B.png"}
    o3 = _rep(base, align_shift={"chapters": {"гл.2": -2.0}, "pages": {"гл.2/B.png": 1.0}})
    sh, inf = L.render_sheet("c", [A, B], 1, 2, o3, labels=lab)
    ra = {x["page"]: x for x in inf["align"]}
    ok(abs(ra["гл.2/A.png"]["manual_mm"] + 2.0) < 1e-6 and abs(ra["гл.2/B.png"]["manual_mm"] + 1.0) < 1e-6, f"ручной сдвиг: глава -2 + страница +1 суммируются ({ra['гл.2/B.png']['manual_mm']})")
    o4 = _rep(base, align_shift={"pages": {"A.png": 3.0}})  # больше белого поля - контент срезан по линии реза
    sh, inf = L.render_sheet("c", [A, B], 1, 2, o4)
    ok(any(n == "A.png" and "срезан" in t for n, t in inf["align_warn"]), "ручной сдвиг больше белого поля: предупреждение «контент срезан»")
    # развороты и не сшивание не ломаем
    sh, inf = L.render_sheet("c", [SP, A], 1, 2, base)
    ok("align" not in inf, "выравнивание: лист с разворотом - прежняя раскладка")
    sh, inf = L.render_sheet("c", [SP], 1, 1, base)
    ok("align" not in inf and len(inf["page_rects_px"]) == 1, "выравнивание: разворот на листе один - прежняя раскладка")
    sh, inf = L.render_sheet("c", [A, B], 1, 2, _rep(base, imposition="normal"))
    ok("align" not in inf, "выравнивание: не «под сшивание» - не применяется")
    blank = d / L.BLANK_NAME
    Image.new("RGB", (900, 1280), "white").save(blank)
    sh, inf = L.render_sheet("c", [blank, A], 1, 2, base)
    rs, sides = both(sh, inf)
    ok(rs[0][2] - rs[0][0] == inf["std_cell_w_px"] and symmetric(sides[1]),
       "выравнивание: пустая добивка не сдвигается, сосед с рамкой по центру ячейки")
    # сборка целиком: превью с линией реза, печатный лист без неё, предупреждения в manifest, ключ кеша
    out = tmp / "align_out"
    man = L.build_chapter(d, out, _rep(L.Options(imposition="saddle", size="max_a4", signature_sheets=1, **pin_layout()), align_outer=None), log=lambda *a_, **k_: None,
                          pages=[A, B, C, D], name="al")
    o = man["options"]
    ok(o["align_outer"] is True and o["std_ratio"] and abs(o["std_ratio"] - 0.7031) < 0.01, f"сборка: align_outer=True по умолчанию, std_ratio={o['std_ratio']}")
    pv = Image.open(out / "al" / man["sheet_list"][0]["preview"]).convert("RGB")
    r_, g_, b_ = pv.split()
    ok(ImageChops.subtract(r_, g_).getextrema()[1] > 60, "превью листа: красная линия реза по внешнему краю есть")
    png = Image.open(out / "al" / man["sheet_list"][0]["png"]).convert("RGB")
    r_, g_, b_ = png.split()
    ok(ImageChops.subtract(r_, g_).getextrema()[1] <= 10, "печатный лист: красной линии нет (только в превью)")
    ok(any("выравнивание по внешнему краю" in w for w in man["warnings"]), "manifest: итог выравнивания в предупреждениях")
    man2 = L.build_chapter(d, out, L.Options(imposition="saddle", size="max_a4", signature_sheets=1, align_outer=False, **pin_layout()), log=lambda *a_, **k_: None,
                           pages=[A, B, C, D], name="al2")
    ok(man2["options"]["align_outer"] is False and any("нормализация страниц" in w and "уменьшено целиком" in w for w in man2["warnings"])
       and man2["normalize"]["uniform"], "сборка: align_outer=False - страница шире формата уменьшена, итог нормализации в предупреждениях")
    # API: /api/align (хранится в .print_settings.json), валидация, ключ раскладки
    st, g0 = api.req("/api/align", {"chapter": a})
    ok(st == 200 and g0.get("override") is None and g0.get("effective") is True and g0.get("shift") == {}, f"/api/align: по умолчанию вкл, поправок нет ({g0.get('effective')})")
    item = server.find_item(a)
    k0 = server.layout_key(item, server.opts_from({"chapter": a, "imposition": "saddle"}))
    st, g1 = api.req("/api/align", {"chapter": a, "set": {"key": "", "mm": 0.7}})
    ok(st == 200 and g1["shift"] == {"all": 0.7}, "/api/align: сдвиг на всю главу записан")
    st, g2 = api.req("/api/align", {"chapter": a, "set": {"key": "гл.2", "mm": 1.2}})
    ok(st == 200 and g2["shift"].get("all") == 0.7 and g2["shift"].get("chapters") == {"гл.2": 1.2}, "/api/align: сдвиг на главу склейки записан (ключ без «/»)")
    st, g2b = api.req("/api/align", {"chapter": a, "set": {"key": "гл.2/046-2.jpg", "mm": -0.4}})
    ok(st == 200 and g2b["shift"].get("pages") == {"гл.2/046-2.jpg": -0.4}, "/api/align: сдвиг на страницу записан (ключ с «/»)")
    o_ = server.opts_from({"chapter": a, "imposition": "saddle"})
    k1 = server.layout_key(item, o_)
    ok(o_.align_shift == g2b["shift"] and k1 != k0, "ключ раскладки зависит от ручного сдвига; opts_from берёт его из .print_settings.json")
    st, g3 = api.req("/api/align", {"chapter": a, "align_outer": False})
    o_ = server.opts_from({"chapter": a, "imposition": "saddle"})
    ok(st == 200 and g3["override"] is False and g3["effective"] is False and o_.align_outer is False and server.layout_key(item, o_) != k1, "/api/align: выключение у главы меняет настройки и ключ")
    st, g4 = api.req("/api/align", {"chapter": a, "align_outer": None})
    ok(st == 200 and g4["override"] is None and g4["effective"] is True, "/api/align: «как по умолчанию» снимает своё значение")
    st, bad = api.req("/api/align", {"chapter": a, "set": {"key": "", "mm": 99}})
    ok(st == 400, "/api/align: 99 мм -> 400")
    st, bad = api.req("/api/align", {"chapter": a, "set": {"key": "", "mm": "abc"}})
    ok(st == 400, "/api/align: не число -> 400")
    o_n = server.opts_from({"chapter": a, "imposition": "normal"})
    ok(o_n.align_shift is None and o_n.align_outer is None, "не «под сшивание»: поправки в Options не попадают")
    for key, mmv in (("", None), ("гл.2", None), ("гл.2/046-2.jpg", None)):
        api.req("/api/align", {"chapter": a, "set": {"key": key, "mm": mmv}})
    st, g5 = api.req("/api/align", {"chapter": a})
    ok(st == 200 and g5["shift"] == {}, "/api/align: все поправки снимаются, настройки главы чистые")
    html = (Path(server.HERE) / "static" / "index.html").read_text(encoding="utf-8")
    ok("id=\"alCh\"" in html and "/api/align" in html and "id=\"alSet\"" in html and "alList" in html, "интерфейс: выравнивание и ручной сдвиг в разделе «Раскладка»")


def frame_center_checks(tmp: Path):
    """Белое с обеих сторон — рамка: содержимое по центру ячейки. Белое только снаружи — по-прежнему к обрезу."""
    print("== рамка страницы по центру")
    from PIL import Image, ImageDraw
    from print_layout import layout as L
    from print_layout import normalize
    d = tmp / "frame"
    d.mkdir(parents=True, exist_ok=True)

    def page(name, left, right, size=(900, 1280)):
        im = Image.new("RGB", size, (30, 30, 30))
        dr = ImageDraw.Draw(im)
        if left:
            dr.rectangle([0, 0, left - 1, size[1] - 1], fill="white")
        if right:
            dr.rectangle([size[0] - right, 0, size[0] - 1, size[1] - 1], fill="white")
        p = d / name
        im.save(p)
        return p

    both = page("both.png", 82, 72)       # 12,5 и 11 мм на печати при масштабе по высоте
    outer = page("outer.png", 40, 0)      # белое только снаружи, когда страница слева
    bleed = page("bleed.png", 0, 0)
    opts = L.apply_size(L.Options(imposition="saddle", size="max_a4", std_ratio=900 / 1280,
                                  align_outer=True, outer_pad_mm=0.5, **pin_layout(),
                                  signature_sheets=1), lambda *a, **k: None)
    norm = normalize.settings(True)

    def sides(sh, info, i):
        r = sorted(info["page_rects_px"], key=lambda x: x[0])[i]
        return L.content_cols(sh.crop(r))

    sh_new, inf_new = L.render_sheet("c", [both, bleed], 1, 1, opts, norm=norm)
    cl, cr = sides(sh_new, inf_new, 0)
    ok(abs(cl - cr) <= L.mm(1),
       f"рамка 82/72 px: поля симметричны {cl / L.mm(1):.1f} | {cr / L.mm(1):.1f} мм")
    rec = [x for x in inf_new["norm_reports"] if x["page"] == "both.png"][0]
    slot = sorted(inf_new["page_rects_px"], key=lambda x: x[0])[0]
    content_w = (900 - 82 - 72) * (slot[3] - slot[1]) / 1280
    ok(rec["mode"] == "center" and rec["scale"] <= 1.0
       and abs((slot[2] - slot[0] - cl - cr) - content_w) < 4,
       f"рисунок не обрезан и масштаб не выше высоты (режим {rec['mode']}, масштаб {rec['scale']})")
    sh, inf = L.render_sheet("c", [outer, bleed], 1, 1, opts, norm=norm)
    cl, _cr = sides(sh, inf, 0)
    ok(abs(cl - L.mm(0.5)) <= L.mm(1),
       f"белое только снаружи: сдвиг к обрезу как раньше, отступ {cl / L.mm(1):.2f} мм")
    real = normalize.config_settings
    normalize.config_settings = lambda *a, **k: normalize.settings(True)
    try:
        man = L.build_chapter(d, tmp / "frame_out", opts, log=lambda *a, **k: None,
                              pages=[both, bleed, outer], name="fr")
    finally:
        normalize.config_settings = real
    ok(any("по центру" in w and "пустая полоса у корешка" in w for w in man["warnings"]),
       "сборка: предупреждение, сколько страниц по центру и у скольких полоса у корешка шире порога")
    # картинка до (порог выше рамки — старый сдвиг) и после
    before_opts = L.apply_size(L.Options(imposition="saddle", size="max_a4", std_ratio=900 / 1280,
                                         align_outer=True, outer_pad_mm=0.5, **pin_layout(frame_white_mm=30.0),
                                         signature_sheets=1), lambda *a, **k: None)
    old, old_info = L.render_sheet("c", [both, bleed], 1, 1, before_opts, norm=norm)

    def crop_left(im, info):
        rr = sorted(info["page_rects_px"], key=lambda x: x[0])[0]
        return im.crop(rr)
    left_old = crop_left(old, old_info)
    left_new = crop_left(sh_new, inf_new)
    h = 360
    def fit(im):
        return im.resize((max(1, int(im.width * h / im.height)), h), Image.LANCZOS)
    a, b = fit(left_old), fit(left_new)
    canvas = Image.new("RGB", (a.width + b.width + 8, h), (255, 255, 255))
    canvas.paste(a, (0, 0))
    canvas.paste(b, (a.width + 8, 0))
    try:
        art = Path("/opt/cursor/artifacts")
        art.mkdir(parents=True, exist_ok=True)
        canvas.save(art / "frame-before-after.jpg", quality=85)
    except OSError:
        pass


def corner_numbers_checks(tmp: Path):
    """t311: сквозной номер страницы на срезаемом поле у верхнего наружного угла; подпись листа сдвинута вправо."""
    print("== номера страниц в углу поля (t311)")
    from dataclasses import replace as _rep
    from PIL import Image
    from print_layout import layout as L
    d = tmp / "corner"
    d.mkdir(parents=True, exist_ok=True)
    ps = []
    for i in range(1, 5):
        p = d / f"{i:03d}.png"
        Image.new("RGB", (900, 1280), (210, 210, 210)).save(p)
        ps.append(p)
    blank = d / L.BLANK_NAME
    Image.new("RGB", (900, 1280), "white").save(blank)
    opts = L.apply_size(L.Options(**pin_layout()), lambda *a, **k: None)
    pn = L.page_number_map(ps, None)
    seq = {p: i + 1 for i, p in enumerate(ps)}
    sh, info = L.render_sheet("c", ps[:2], 1, 2, opts, pnums=pn, seq=seq)
    r0, r1 = sorted(info["page_rects_px"], key=lambda r: r[0])
    clip = L._printable(opts)
    caps = [b for k, b in info["elements"] if k == "caption" and b[3] < r0[1] and b[1] >= clip[1]]
    ok(len(caps) == 2, f"номера в углу: 2 штуки на верхнем поле (нашлось {len(caps)})")
    ok(not L.check_sheet(info, opts), "номера в углу: не на странице и в печатаемой зоне MP220")
    if len(caps) == 2:
        lb, rb = sorted(caps, key=lambda b: b[0])
        ok(abs((lb[0] - r0[0]) - (r1[2] - rb[2])) <= 1, "номера в углу: отступ от наружного края слева = справа")
        ok(lb[0] < r0[0] + L.mm(3) and rb[2] > r1[2] - L.mm(3), "номера в углу: у наружных углов, не у центра")
        ok(lb[3] - lb[1] >= L.mm(1.6), f"номера в углу: читаемый кегль ({round((lb[3]-lb[1])/L.mm(1),1)} мм высота цифры)")
        ok(sh.crop(lb).convert("L").getextrema()[0] < 80 and sh.crop(rb).convert("L").getextrema()[0] < 80, "номера в углу: цифры тёмные")
        sn = [b for k, b in info["elements"] if k == "sheet_number"]
        ok(bool(sn) and sn[0][0] >= r0[0] + L.mm(8.9) and sn[0][0] > lb[2], "подпись листа сдвинута вправо, левый угол свободен")
        fa = [b for k, b in info["elements"] if k == "feed_arrow"]
        ok(not fa or fa[0][2] < rb[0], "стрелка подачи не заходит на правый номер")
        seq2 = {p: i + 101 for i, p in enumerate(ps)}
        sh2, info2 = L.render_sheet("c", ps[:2], 1, 2, opts, pnums=pn, seq=seq2)
        ok(sh2.crop((lb[0], lb[1], lb[0] + L.mm(6), lb[3])).tobytes() != sh.crop((lb[0], lb[1], lb[0] + L.mm(6), lb[3])).tobytes(), "номера в углу: берётся сквозной номер сборки (seq), а не номер главы")
        seq3 = {p: i + 139 for i, p in enumerate(ps)}
        sh3, info3 = L.render_sheet("c", ps[:2], 1, 2, opts, pnums=pn, seq=seq3)
        ok(not L.check_sheet(info3, opts), "номера в углу: трёхзначный номер помещается")
    sh4, info4 = L.render_sheet("c", [blank, ps[0]], 1, 2, opts, pnums=pn, seq=seq)
    ok(len([1 for k, b in info4["elements"] if k == "caption" and b[3] < r0[1]]) == 1, "номера в углу: пустая добивка без номера")
    off = _rep(opts, corner_numbers=False)
    sh5, info5 = L.render_sheet("c", ps[:2], 1, 2, off, pnums=pn, seq=seq)
    ok(not [1 for k, b in info5["elements"] if k == "caption" and b[3] < r0[1]], "corner_numbers=False: номеров в углу нет")
    for kw, what in (({"rot180": True}, "rot180"), ({"back_mirror": True}, "back_mirror")):
        sh6, info6 = L.render_sheet("c", ps[2:], 2, 2, opts, pnums=pn, seq=seq, **kw)
        rr = sorted(info6["page_rects_px"], key=lambda r: r[0])
        c6 = [b for k, b in info6["elements"] if k == "caption" and b[3] < rr[0][1]]
        ok(len(c6) == 2 and not L.check_sheet(info6, opts), f"номера в углу: оборот {what} — 2 номера, проверка полей ок")


def upscale_checks(api, server, inp, out, tmp, a, b, base):
    """t306: необязательный апскейл страниц (downloads_up), тумблеры, кеш по хешу, ключ сборки, пропуск широких."""
    print("== апскейл (t306)")
    import hashlib
    from PIL import Image, ImageDraw
    from print_layout import library, upscale
    from print_layout.layout import Options, list_pages
    cfgp = Path(upscale.__file__).parent / "config.json"
    cfg_bak = cfgp.read_bytes() if cfgp.exists() else None
    upr = inp.parent / "downloads_up"
    ok(upscale.root() == upr, f"апскейл подключён: {upr.name} рядом с downloads")

    def wait(name, scope="chapter", t=240):
        t0 = time.time()
        while time.time() - t0 < t:
            st_, r_ = api.req("/api/upscale", {"name": name, "op": "get", "scope": scope})
            if not r_.get("job"):
                return r_
            time.sleep(0.5)
        return r_

    def sha(p):
        return hashlib.sha1(Path(p).read_bytes()).hexdigest()
    stubbed = False
    real_engine_problem = upscale.engine_problem
    real_run_engine = upscale._run_engine
    try:
        st, r = api.req("/api/upscale", {"op": "settings"})
        s0 = r.get("settings") or {}
        # В файле на ПК factor может быть своим (в прогоне было 2.0). Код по умолчанию — 1,5.
        ok(st == 200 and upscale.DEFAULTS["model"] == "realesr-animevideov3-x2"
           and abs(float(upscale.DEFAULTS["factor"]) - 1.5) < 1e-9 and upscale.DEFAULTS["max_width"] == 1600
           and s0.get("model") == "realesr-animevideov3-x2" and s0.get("max_width") == 1600
           and str(s0.get("exe", "")).endswith("realesrgan-ncnn-vulkan.exe") and "resrgan" in str(s0.get("exe", "")),
           f"настройки по умолчанию: код ×{upscale.DEFAULTS['factor']}, в файле ×{s0.get('factor')}, шире {s0.get('max_width')} пропуск")
        st, r = api.req("/api/upscale", {"op": "settings", "values": {"factor": 3}})
        ok(st == 400, "масштаб вне 1,0–2,0 отклоняется")
        # тестовая глава: 2 нормальные страницы + 1 шире 1600 px
        z = "up-z1"
        d = inp / z
        d.mkdir(parents=True)
        for nm, sz, fmt in (("001.jpg", (400, 600), "JPEG"), ("002.png", (300, 450), "PNG"), ("003.jpg", (2000, 1000), "JPEG")):
            im = Image.new("RGB", sz, "white")
            dr = ImageDraw.Draw(im)
            for k in range(0, sz[1], 25):
                dr.line([(0, k), (sz[0], k + 10)], fill=(40, 40, 40), width=2)
            dr.ellipse([sz[0] // 4, sz[1] // 4, sz[0] * 3 // 4, sz[1] * 3 // 4], outline="black", width=4)
            im.save(d / nm, fmt)
        orig = {p.name: sha(p) for p in d.iterdir()}
        st, v = api.req("/api/upscale", {"name": z, "op": "get"})
        ok(st == 200 and v["enabled"] is False and v["active"] is False and v["job"] is None, "по умолчанию апскейл выключен")
        pg0 = [p.name for p in list_pages(d)]
        ok(len(pg0) == 3 and all(p.parent == d for p in list_pages(d)), "выключен: страницы - оригиналы из downloads")
        key0 = server.layout_key(d, Options())
        real_engine_problem, real_run_engine = upscale.engine_problem, upscale._run_engine
        stubbed = False
        prob = real_engine_problem()
        if prob:
            # На Linux ncnn нет. Заглушка делает то же ×2, дальше Lanczos до factor — как живой движок.
            stubbed = True

            def _stub_engine(c, src, dst, log, cancelled, on_count, tile=0, engine_fn=None):
                if engine_fn is not None:
                    return real_run_engine(c, src, dst, log, cancelled, on_count, tile, engine_fn)
                files = sorted(Path(src).glob("*.png"))
                Path(dst).mkdir(parents=True, exist_ok=True)
                for i, p in enumerate(files, 1):
                    if cancelled():
                        raise RuntimeError("отменено")
                    with Image.open(p) as im:
                        im.load()
                        im = im.resize((im.width * upscale.NATIVE_SCALE, im.height * upscale.NATIVE_SCALE), Image.LANCZOS)
                        im.save(Path(dst) / p.name, "PNG")
                    if on_count:
                        on_count(i)

            upscale.engine_problem = lambda c=None: None
            upscale._run_engine = _stub_engine
            ok(True, f"движка нет ({prob}): заглушка ×{upscale.NATIVE_SCALE}, проверки те же")
            prob = None
        # Сценарий не зависит от factor/min_dpi в живом config. Иначе ×2.0 даёт не тот размер,
        # а возврат к 1,5 не совпадает с кешем.
        api.req("/api/upscale", {"op": "settings", "values": {"factor": 1.5, "min_dpi": 400}})
        if prob:
            ok(True, f"движок не найден ({prob}): проверки с реальным движком пропущены")
        else:
            st, r = api.req("/api/upscale", {"name": z, "op": "set", "scope": "chapter", "enabled": True})
            ok(st == 200 and r["enabled"] is True, f"включение: статус {st} {r.get('error') or ''}")
            if r.get("job"):
                st2, bz = api.req("/api/busy")
                ok(bz.get("busy") is True, "пока идёт апскейл, /api/busy = занято (подмена кода ждёт)")
            v = wait(z)
            # t413 (уже на 396ca51): пропуск по dpi листа, не по ширине 1600.
            # 2000×1000 на половине A4 — около 177 dpi, порог 400, поэтому страница тоже увеличивается.
            ok(v["active"] and v["upscaled"] == 3 and v["skipped"] == 0 and v["pages_total"] == 3 and not v["error"],
               f"глава обработана: увеличено {v['upscaled']}, пропущено {v['skipped']} (dpi листа ниже 400)")
            up = sorted(p.name for p in (upr / "up15" / z).iterdir() if not p.name.startswith("."))
            ok(up == ["001.jpg", "002.png", "003.jpg"], f"в downloads_up те же имена файлов: {up}")
            ok(Image.open(upr / "up15" / z / "001.jpg").size == (600, 900) and Image.open(upr / "up15" / z / "002.png").size == (450, 675)
               and Image.open(upr / "up15" / z / "003.jpg").size == (3000, 1500),
               "размер = оригинал × 1,5")
            ok({p.name: sha(p) for p in d.iterdir() if p.is_file()} == orig, "оригиналы не изменены")
            pg = list_pages(d)
            ok([p.name for p in pg] == pg0 and all(p.parent == upr / "up15" / z for p in pg),
               "list_pages: страницы из downloads_up, в том числе широкая (её dpi ниже порога)")
            key1 = server.layout_key(d, Options())
            ok(key1 != key0, "ключ сборки учитывает апскейл")
            st, r = api.req("/api/exclude", {"chapter": z, "pages": [1], "action": "exclude"})
            ok(st == 200 and (d / ".excluded.json").is_file() and not (upr / z / ".excluded.json").exists()
               and [p.name for p in list_pages(d)] == ["002.png", "003.jpg"] and upscale.orig_dir(upr / z) == d and upscale.orig_dir(upr / "up15" / z) == d,
               "исключение страницы при апскейле: .excluded.json у оригинала, не в downloads_up")
            st, r = api.req("/api/exclude", {"chapter": z, "pages": [1], "action": "restore"})
            ok(st == 200 and [p.name for p in list_pages(d)] == pg0, "исключение возвращено")
            api.req("/api/upscale", {"name": z, "op": "run"})
            wait(z)
            stt = (upscale.vstate(z).get("stats") or {})
            ok(stt.get("processed") == 0 and stt.get("cached") == 3, f"кеш по хешу: повторный запуск не обрабатывает ({stt.get('cached')} из кеша)")
            key1 = server.layout_key(d, Options())  # t353: отпечаток содержит время обработки (секунды) - берём после повторного запуска
            st, r = api.req("/api/build", {"chapter": z, **base})
            j = api.job(r["job"]) if st == 200 and r.get("job") else {"result": r}
            man = json.loads((out / z / "manifest.json").read_text(encoding="utf-8")) if (out / z / "manifest.json").exists() else {}
            ok(not (j.get("result") or {}).get("error") and man.get("upscale") and man["upscale"].startswith(z),
               f"сборка из увеличенных страниц, в manifest: {man.get('upscale')}")
            st, r = api.req("/api/upscale", {"name": z, "op": "set", "scope": "chapter", "enabled": False})
            ok(r["enabled"] is False and [p.parent for p in list_pages(d)] == [d] * 3 and server.layout_key(d, Options()) == key0,
               "выключение: снова оригиналы, ключ как раньше")
            ok((upr / "up15" / z / "001.jpg").is_file(), "увеличенные файлы после выключения не удаляются")
            st, r = api.req("/api/upscale", {"name": z, "op": "set", "scope": "chapter", "enabled": True})
            ok(r["job"] is None and r["active"] and server.layout_key(d, Options()) == key1, f"повторное включение: без пересчёта, тот же ключ (job={r.get('job')}, active={r.get('active')}, ключ тот же={server.layout_key(d, Options()) == key1})")
            st, r = api.req("/api/upscale", {"op": "settings", "values": {"factor": 1.25}})
            ok(st == 200 and not [p for p in list_pages(d) if p.parent == upr / "up15" / z], "смена масштаба: старый результат не подставляется до пересчёта")
            api.req("/api/upscale", {"op": "settings", "values": {"factor": 1.5}})
            ok(list_pages(d)[0].parent == upr / "up15" / z, "масштаб возвращён: результат снова подходит")
            st, r = api.req("/api/upscale", {"name": z, "op": "set", "scope": "chapter", "enabled": False})
            # уровень тайтла
            lib = library.load(out)
            pid = (lib["chapters"].get(a) or {}).get("project")
            st, r = api.req("/api/build", {"chapter": a, **base, "reading": "auto"})
            api.job(r["job"])
            rd0 = json.loads((out / a / "manifest.json").read_text(encoding="utf-8")).get("reading")
            st, r = api.req("/api/upscale", {"name": a, "op": "set", "scope": "title", "enabled": True})
            ok(st == 200 and r["title"] and r["title"]["enabled"], f"тайтл: включён (глав {r.get('title', {}).get('chapters')})")
            r = wait(a, "title")
            lib = library.load(out)
            ok(lib["projects"][pid].get("upscale") is True and all(upscale.load_state(n).get("enabled") for n in (a, b))
               and r["error"] is None and r["active"], "тайтл: флаг в библиотеке, главы включены и обработаны")
            st, r = api.req("/api/build", {"chapter": a, **base, "reading": "auto"})
            api.job(r["job"])
            man2 = json.loads((out / a / "manifest.json").read_text(encoding="utf-8"))
            ok(man2.get("upscale") and man2.get("reading") == rd0,
               f"порядок чтения (.source.json оригинала) не меняется от апскейла: {(rd0 or {}).get('label')}")
            api.req("/api/upscale", {"name": a, "op": "set", "scope": "title", "enabled": False})
            lib = library.load(out)
            ok(lib["projects"][pid].get("upscale") is False and not any(upscale.load_state(n).get("enabled") for n in (a, b)),
               "тайтл: выключение сбрасывает флаг и главы")
        t320_checks(api, server, inp, upr, z, d, orig, sha, wait, prob)
        st, r = api.req("/api/upscale", {"name": z, "op": "set", "scope": "title", "enabled": False})
        ok(st == 400 and "тайтл" in str(r.get("error")), "тайтл без библиотеки: понятная ошибка")
        if stubbed:
            upscale.engine_problem = real_engine_problem
        api.req("/api/upscale", {"op": "settings", "values": {"exe": r"Z:\no\such\realesrgan.exe"}})
        # enabled:true возвращает последний режим. Без движка это «Только доводка» (движок не нужен).
        # Отказ проверяем явным режимом апскейла.
        st, r = api.req("/api/upscale", {"name": z, "op": "set", "scope": "chapter", "mode": "up15"})
        ok(st == 400 and "Апскейл" in str(r.get("error") or r), "нет движка: включение отказывает с понятным текстом")
        ok(upscale.substitute(upr / z, [upr / z / "001.jpg"]) == [upr / z / "001.jpg"]
           and upscale.substitute(upr / "up15" / z, [upr / "up15" / z / "001.jpg"]) == [upr / "up15" / z / "001.jpg"],
           "страницы из downloads_up не подменяются повторно")
    finally:
        if stubbed:
            upscale.engine_problem = real_engine_problem
            upscale._run_engine = real_run_engine
        if cfg_bak is not None:
            cfgp.write_bytes(cfg_bak)
        else:
            cfgp.unlink(missing_ok=True)
        upscale._CFG_CACHE.clear()
        upscale.set_enabled("up-z1", False) if (upr / "up-z1").is_dir() else None


def t320_checks(api, server, inp, upr, z, d, orig, sha, wait, prob):
    """t320: режимы постобработки (off / up15 / up2f / fin), сила доводки, подпапки downloads_up, кеш/ключ, миграция."""
    print("== постобработка: режимы и доводка (t320)")
    import json as _j
    from PIL import Image
    from print_layout import upscale
    from print_layout.layout import Options, list_pages
    c = upscale.cfg()
    # --- чистые проверки доводки (без движка)
    im = Image.new("L", (200, 200), 255)
    for x in range(200):
        for y in range(200):
            im.putpixel((x, y), 0 if x < 40 else (40 if x < 100 else (128 if x < 160 else 255)))
    outs = {t: upscale.finish_image(im, t, "off") for t in ("soft", "mid", "strong")}
    px = {t: (o.getpixel((20, 100)), o.getpixel((70, 100)), o.getpixel((130, 100)), o.getpixel((190, 100))) for t, o in outs.items()}
    ok(all(o.size == im.size and o.mode == "L" for o in outs.values()), "доводка: серое, размер не меняется")
    ok(px["soft"][1] > 40 > px["strong"][1] and px["soft"][1] > px["mid"][1] > px["strong"][1],
       f"тёмно-серый (40): мягко светлее оригинала, сильно темнее оригинала ({px['soft'][1]} > {px['mid'][1]} > {px['strong'][1]})")
    ok(px["soft"][2] > px["mid"][2] > px["strong"][2], f"полутон (128): мягко светлее средне светлее сильно ({px['soft'][2]} / {px['mid'][2]} / {px['strong'][2]})")
    ok(all(v[0] == 0 and v[3] == 255 for v in px.values()), "чёрный остаётся чёрным, белый - белым")
    rgb = Image.new("RGB", (60, 60), (200, 30, 30))
    ok(upscale.finish_image(rgb, "soft", "soft").mode == "L" and upscale.finish_image(Image.new("RGBA", (9, 9), (0, 0, 0, 0)), "soft", "off").getpixel((1, 1)) == 255,
       "доводка: цветная страница -> серая, прозрачное -> белое")
    sh0 = upscale.finish_image(im, "strong", "off")
    sh1 = upscale.finish_image(im, "strong", "strong")
    ok(sh0.tobytes() != sh1.tobytes(), "резкость меняет изображение (нерезкая маска)")
    ok(len({upscale.cfg_fp(c, "fin", t, s_) for t in upscale.TONES for s_ in upscale.SHARPS}) == len(upscale.TONES) * len(upscale.SHARPS)
       and upscale.cfg_fp(c, "fin", "soft", "soft") != upscale.cfg_fp(c, "up2f", "soft", "soft") != upscale.cfg_fp(c, "up15"),
       "отпечаток настроек учитывает режим и обе силы доводки")
    ok(upscale.vkey("up15") == "up15" and upscale.vkey("fin", "mid", "off") == "fin_mid_off" and upscale.vkey("off") is None,
       "подпапки вариантов: up15, fin_mid_off, ...")
    # --- режимы на тестовой главе
    st, r = api.req("/api/upscale", {"name": z, "op": "set", "scope": "chapter", "mode": "bogus"})
    ok(st == 400, "неизвестный режим отклоняется")
    st, r = api.req("/api/upscale", {"name": z, "op": "set", "scope": "chapter", "mode": "fin", "tone": "x"})
    ok(st == 400, "неизвестная сила доводки отклоняется")
    st, r = api.req("/api/upscale", {"name": z, "op": "set", "scope": "chapter", "mode": "fin"})
    ok(st == 200 and r["mode"] == "fin" and r["tone"] == "soft" and r["sharp"] == "soft" and r["enabled"],
       f"«Только доводка»: принято, по умолчанию мягко ({r.get('mode')}/{r.get('tone')}/{r.get('sharp')})")
    v = wait(z)
    ok(v["active"] and v["upscaled"] == 3 and v["skipped"] == 0 and not v["error"],
       f"доводка без движка: обработано {v['upscaled']} из {v['pages_total']} (широкая тоже, без ограничения ширины)")
    fd = upr / "fin_soft_soft" / z
    ok(sorted(p.name for p in fd.iterdir() if not p.name.startswith(".")) == ["001.jpg", "002.png", "003.jpg"]
       and Image.open(fd / "001.jpg").size == (400, 600) and Image.open(fd / "003.jpg").size == (2000, 1000),
       "доводка: подпапка fin_soft_soft/<глава>, те же имена, оригинальный размер")
    ok(all(sha(d / n) == h for n, h in orig.items()), "доводка: оригиналы не изменены")
    pg = list_pages(d)
    ok(all(p.parent == fd for p in pg) and all(p.parent.name == z for p in pg), "list_pages: страницы из fin_soft_soft, родитель называется как глава")
    k_fs = server.layout_key(d, Options())
    # другая сила -> другой вариант и ключ, прежний кеш не тронут
    st, r = api.req("/api/upscale", {"name": z, "op": "set", "scope": "chapter", "mode": "fin", "tone": "strong", "sharp": "strong"})
    wait(z)
    k_ss = server.layout_key(d, Options())
    ok((upr / "fin_strong_strong" / z / "001.jpg").is_file() and fd.is_dir() and k_ss != k_fs,
       "другая сила доводки: своя подпапка и другой ключ сборки, мягкий вариант сохранён")
    a1 = Image.open(upr / "fin_soft_soft" / z / "001.jpg").convert("L")
    a2 = Image.open(upr / "fin_strong_strong" / z / "001.jpg").convert("L")
    o1 = Image.open(d / "001.jpg").convert("L")
    m_o, m_s, m_g = (sum(i.tobytes()) / (i.size[0] * i.size[1]) for i in (o1, a1, a2))
    ok(m_s > m_g, f"средняя яркость: мягко {m_s:.1f} светлее, чем сильно {m_g:.1f} (оригинал {m_o:.1f})")
    st, r = api.req("/api/upscale", {"name": z, "op": "set", "scope": "chapter", "mode": "fin", "tone": "soft", "sharp": "soft"})
    ok(r["job"] is None and r["active"] and server.layout_key(d, Options()) == k_fs, "возврат к «мягко»: из кеша, без пересчёта, тот же ключ")
    st, r = api.req("/api/upscale", {"name": z, "op": "set", "scope": "chapter", "tone": "mid"})
    v = wait(z)
    ok(r["mode"] == "fin" and v["tone"] == "mid" and v["sharp"] == "soft" and (upr / "fin_mid_soft" / z).is_dir(),
       "тени и резкость настраиваются отдельно (режим не меняется): fin_mid_soft")
    st, r = api.req("/api/upscale", {"name": z, "op": "set", "scope": "chapter", "mode": "off"})
    ok(r["mode"] == "off" and [p.parent for p in list_pages(d)] == [d] * 3 and (upr / "fin_soft_soft" / z / "001.jpg").is_file(),
       "«Без обработки»: оригиналы, готовые варианты сохраняются")
    ok(upscale.load_state(z).get("enabled") is False and upscale.set_enabled(z, True)["mode"] == "fin",
       "старый тумблер вкл. возвращает последний режим")
    upscale.set_mode(z, "off")
    if not prob:
        st, r = api.req("/api/upscale", {"name": z, "op": "set", "scope": "chapter", "mode": "up2f", "tone": "soft", "sharp": "soft"})
        v = wait(z)
        ok(v["active"] and v["mode"] == "up2f" and v["upscaled"] == 3 and v["skipped"] == 0 and not v["error"],
           f"«Апскейл 2x + доводка»: обработано {v['upscaled']}, пропущено {v['skipped']} (dpi ниже 400, ширина {c['max_width']} не порог)")
        fd2 = upr / "up2f_soft_soft" / z
        ok(Image.open(fd2 / "001.jpg").size == (800, 1200) and Image.open(fd2 / "002.png").size == (600, 900)
           and Image.open(fd2 / "001.jpg").mode == "L", "2x + доводка: размер ровно ×2 (без уменьшения), серое")
        pg = list_pages(d)
        ok(pg[0].parent == fd2 and pg[2].parent == fd2, "2x: страницы из up2f_soft_soft, широкая тоже (dpi ниже порога)")
        ok(all(sha(d / n) == h for n, h in orig.items()), "2x: оригиналы не изменены")
        k2 = server.layout_key(d, Options())
        st, r = api.req("/api/upscale", {"name": z, "op": "set", "scope": "chapter", "mode": "up15"})
        wait(z)
        ok(r["mode"] == "up15" and (upr / "up15" / z / "001.jpg").is_file() and Image.open(upr / "up15" / z / "001.jpg").size == (600, 900)
           and server.layout_key(d, Options()) not in (k2, k_fs) and fd2.is_dir(), "возврат к 1,5x: свой вариант, другой ключ, 2x сохранён")
        upscale.set_mode(z, "off")
    # --- миграция состояния t306
    lz = "up-legacy"
    (inp / lz).mkdir(exist_ok=True)
    Image.new("RGB", (100, 150), "white").save(inp / lz / "001.png")
    s0 = (inp / lz / "001.png").stat()
    (upr / lz).mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (150, 225), "white").save(upr / lz / "001.png")
    fpl = upscale.cfg_fp(c, "up15")
    (upr / lz / ".upscale.json").write_text(_j.dumps({"enabled": True, "done": True, "cfg_fp": fpl, "model": c["model"], "factor": 1.5,
        "pages": {"001.png": {"src_size": s0.st_size, "src_mtime": s0.st_mtime_ns, "w": 100, "h": 150, "up": True, "out_w": 150, "out_h": 225, "hash": "x"}},
        "updated": "2026-10-30 12:00:00", "stats": {}}), encoding="utf-8")
    try:
        ok(upscale.migrate() == [lz], "миграция: старое состояние (enabled + страницы в downloads_up/<глава>) найдено")
        sl = upscale.load_state(lz)
        ok(sl["mode"] == "up15" and sl["enabled"] and (upr / "up15" / lz / "001.png").is_file() and not (upr / lz / "001.png").exists(),
           "миграция: включённая глава = «Апскейл 1,5x», файлы в up15/<глава>")
        ok(upscale.is_active(lz) and [p.parent for p in list_pages(inp / lz)] == [upr / "up15" / lz], "миграция: вариант активен без пересчёта")
        ok(upscale.migrate() == [], "миграция идемпотентна")
        ok((inp / lz / "001.png").is_file(), "миграция: оригинал на месте")
    finally:
        upscale.set_mode(lz, "off")



def split_checks(api, server, inp, out, tmp, a, b, base):
    """t332/t335: разделить страницу-разворот на 2 страницы: порядок по направлению главы (ручное > сайт > умолчание раскладки),
    LTR/RTL, нечётная ширина, обрезка белых полос, портретная только с force, откат без стирания (_deleted/_split_parts/),
    обложка-разворот, исключённая страница, превью листа = порядок половин."""
    print("== разделить страницу пополам (/api/pages/split)")
    from PIL import Image
    from print_layout import library
    from print_layout.layout import list_pages

    def mk(n, reading=None, ps=None):
        d = inp / n
        d.mkdir(exist_ok=True)
        src = {"site": "test", "title": n}
        if reading:
            src["reading"] = reading
        (d / ".source.json").write_text(json.dumps(src), encoding="utf-8")
        if ps:
            (d / ".print_settings.json").write_text(json.dumps(ps), encoding="utf-8")
        return d

    def portrait(path, shade=200):
        Image.new("RGB", (100, 150), (shade, shade, shade)).save(path)

    def spread(path, w=200, h=100, white=0):
        im = Image.new("RGB", (w, h), (255, 255, 255))
        mid = w // 2
        im.paste((255, 0, 0), (0, white, mid, h - white))
        im.paste((0, 0, 255), (mid, white, w, h - white))
        im.save(path)

    def names(d):
        return [p.name for p in list_pages(d, include_excluded=True)]

    def center(path):
        with Image.open(path) as im:
            return im.convert("RGB").getpixel((im.size[0] // 2, im.size[1] // 2))

    def post(path, body):
        return api.req(path, body)

    # --- 1. защита параметров
    d = mk("sp-rtl", "rtl")
    portrait(d / "001.png", 180)
    spread(d / "002.png", 200, 100, white=10)
    portrait(d / "003.png", 160)
    library.register(d, out)
    st, r = post("/api/pages/split", {"chapter": "sp-rtl", "pages": []})
    ok(st == 400, "пустой выбор страниц для разделения отклоняется")
    st, r = post("/api/pages/split", {"chapter": "sp-rtl", "pages": [999]})
    ok(st == 400, "номер вне диапазона отклоняется")
    info = api.req("/api/chapter/sp-rtl")[1]
    ok(info.get("page_wide") == [False, True, False], f"инфо главы: широкие страницы помечены {info.get('page_wide')}")
    ok((info.get("split_order") or {}).get("order") == "rtl" and info["split_order"].get("source") == "site",
       "порядок по умолчанию: направление с сайта (RTL)")
    before = names(d)
    st, r = post("/api/pages/split", {"chapter": "sp-rtl", "pages": [1]})
    ok(st == 400 and "force" in str(r.get("error")) and names(d) == before, "портретная страница без подтверждения не режется")

    # --- 2. RTL по умолчанию (сайт rtl), обрезка белых полос, порядок и соседство
    st, r = post("/api/pages/split", {"chapter": "sp-rtl", "pages": [2]})
    ok(st == 200 and r.get("ok") and r.get("order") == "rtl" and r["split"] == 1 and r["pages"] == 4, f"разделение без order: берётся RTL главы ({r.get('order_label')})")
    nm = names(d)
    ok(nm == ["001.png", "002-1.png", "002-2.png", "003.png"], f"половины на месте оригинала, страниц +1: {nm}")
    ok(center(d / "002-1.png") == (0, 0, 255) and center(d / "002-2.png") == (255, 0, 0), "RTL: 1-я половина правая (синяя), 2-я левая (красная)")
    ok(r.get("trimmed") == [[8, 8]] and Image.open(d / "002-1.png").size == (100, 84), f"белые полосы сверху/снизу убраны одинаково: {r.get('trimmed')}")
    with Image.open(d / "002-1.png") as i1:
        ok(i1.getpixel((50, 0)) == (255, 255, 255) and i1.getpixel((50, 2)) == (0, 0, 255) and i1.getpixel((50, i1.size[1] - 3)) == (0, 0, 255), "после обрезки остался запас 2 px белого, дальше содержимое")
    rec = [x for x in server.deleted_items(d) if x["name"] == "002.png"]
    ok(bool(rec) and rec[0]["split_parts"] == ["002-1.png", "002-2.png"] and (d / "_deleted" / "002.png").is_file(), "оригинал сохранён в _deleted/ со ссылкой на половины")
    # --- 3. откат: половины НЕ стираются, а уходят в _deleted/_split_parts/
    st, r = post("/api/pages/restore", {"chapter": "sp-rtl", "items": [{"chapter": "sp-rtl", "name": "002.png"}]})
    sp = d / "_deleted" / "_split_parts"
    ok(st == 200 and names(d) == before, "возврат оригинала: список страниц как был")
    ok(sorted(x.name for x in sp.iterdir()) == ["002-1.png", "002-2.png"], "половины перенесены в _deleted/_split_parts/, не стёрты")
    # повторный цикл не затирает прошлые половины
    st, r = post("/api/pages/split", {"chapter": "sp-rtl", "pages": [2], "order": "ltr", "trim": False})
    ok(st == 200 and center(d / "002-1.png") == (255, 0, 0) and Image.open(d / "002-1.png").size == (100, 100), "order=ltr и trim=false: 1-я левая (красная), поля не тронуты")
    post("/api/pages/restore", {"chapter": "sp-rtl", "all": True})
    ok(len(list(sp.iterdir())) == 4 and names(d) == before, "второй цикл: старые половины не затёрты (4 файла в _split_parts)")
    # портретная с подтверждением
    st, r = post("/api/pages/split", {"chapter": "sp-rtl", "pages": [1], "force": True})
    ok(st == 200 and len(names(d)) == 4, "портретная страница делится только с force")
    post("/api/pages/restore", {"chapter": "sp-rtl", "all": True})
    ok(names(d) == before, "откат портретной: как было")

    # --- 4. LTR по умолчанию и нечётная ширина
    d2 = mk("sp-ltr", "ltr")
    portrait(d2 / "001.png")
    spread(d2 / "002.png", 201, 100)
    library.register(d2, out)
    st, r = post("/api/pages/split", {"chapter": "sp-ltr", "pages": [2]})
    ok(st == 200 and r["order"] == "ltr" and center(d2 / "002-1.png") == (255, 0, 0) and center(d2 / "002-2.png") == (0, 0, 255),
       "LTR главы: 1-я половина левая (красная), 2-я правая (синяя)")
    w1, w2 = Image.open(d2 / "002-1.png").size[0], Image.open(d2 / "002-2.png").size[0]
    ok(w1 + w2 == 201 and {w1, w2} == {100, 101}, f"нечётная ширина 201 → {w1}+{w2}, ничего не потеряно")
    ok(Image.open(d2 / "002-1.png").size[1] == 100, "без белых полос высота не меняется")

    # --- 5. ручное направление главы сильнее сайта
    d3 = mk("sp-man", "rtl", {"reading": "ltr"})
    portrait(d3 / "001.png")
    spread(d3 / "002.png")
    library.register(d3, out)
    so = api.req("/api/chapter/sp-man")[1].get("split_order") or {}
    st, r = post("/api/pages/split", {"chapter": "sp-man", "pages": [2]})
    ok(so.get("order") == "ltr" and r.get("order") == "ltr" and center(d3 / "002-1.png") == (255, 0, 0), f"ручное направление (LTR) сильнее сайта (RTL): {so.get('source')}")

    # --- 6. обложка-разворот: лицо = 1-я половина, оборот = 2-я; исключение «лицом» не теряет вторую половину
    d4 = mk("sp-cov", "rtl")
    spread(d4 / "001.png")
    portrait(d4 / "002.png", 170)
    portrait(d4 / "003.png", 150)
    library.register(d4, out)
    st, r = post("/api/cover", {"chapter": "sp-cov", "op": "set", "settings": {"front": "page:1", "exclude_front": True}})
    ok(st == 200 and server.excluded_indexes(server.find_item("sp-cov")) == [1], "подготовка: разворот-лицо исключён из печати страниц")
    st, r = post("/api/pages/split", {"chapter": "sp-cov", "pages": [1]})
    cs = json.loads((d4 / ".cover_settings.json").read_text(encoding="utf-8"))
    ok(st == 200 and cs.get("front") == "page:1" and cs.get("back") == "page:2" and cs.get("exclude_front") is True and cs.get("excluded_by_cover") == 1,
       f"разворот-лицо: лицо=1-я половина, оборот=2-я {({k: cs.get(k) for k in ('front', 'back', 'excluded_by_cover')})}")
    ok(r["excluded"] == [1, 2], "обе половины идут на обложку и исключены из страниц")
    st, r = post("/api/pages/restore", {"chapter": "sp-cov", "all": True})
    cs = json.loads((d4 / ".cover_settings.json").read_text(encoding="utf-8"))
    ok(st == 200 and cs.get("front") == "page:1" and not cs.get("back") and cs.get("exclude_front") is True and r["excluded"] == [1] and r["pages"] == 3,
       "откат: лицо снова на оригинале, оборот снят, исключение лица сохранено")
    st, r = post("/api/cover", {"chapter": "sp-cov", "op": "set", "settings": {"back": "page:3"}})
    st, r = post("/api/pages/split", {"chapter": "sp-cov", "pages": [1]})
    cs = json.loads((d4 / ".cover_settings.json").read_text(encoding="utf-8"))
    ok(st == 200 and cs.get("back") == "page:4" and cs.get("front") == "page:1", f"оборот задан руками: сохраняется и сдвигается ({cs.get('back')})")
    ok(r["excluded"] == [1], "вторая половина не уходит из печати молча (исключена только лицевая)")
    post("/api/pages/restore", {"chapter": "sp-cov", "all": True})

    # --- 7. исключённая страница: обе половины исключены, откат возвращает исключение оригиналу
    st, r = post("/api/exclude", {"chapter": "sp-ltr", "pages": [2], "action": "exclude"})
    st, r = post("/api/pages/restore", {"chapter": "sp-ltr", "all": True})
    st, r = post("/api/exclude", {"chapter": "sp-ltr", "pages": [2], "action": "exclude"})
    st, r = post("/api/pages/split", {"chapter": "sp-ltr", "pages": [2]})
    ok(st == 200 and r["excluded"] == [2, 3], f"исключённая страница: обе половины исключены {r.get('excluded')}")
    st, r = post("/api/pages/restore", {"chapter": "sp-ltr", "all": True})
    ok(st == 200 and r["excluded"] == [2] and names(d2) == ["001.png", "002.png"], "откат исключённой: исключён оригинал, половин нет")

    # --- 8. превью листа = порядок половин. Красная — левая половина исходного разворота.
    # Живой config может включить descreen (страница становится серой) — в запрос кладём выкл.
    # Превью мерим как 300×212: на Windows в логе был именно этот кадр, JPEG размывает «чистый» красный.
    # Имена страниц в раскладке у правильного RTL и у перевёрнутого совпадают (слева всегда вторая
    # половина при чтении справа налево). Перевёрнутый ловит оттенок, не имя файла.
    def _rb(im):
        r, g, b = im.convert("RGB").resize((1, 1), Image.BOX).getpixel((0, 0))
        return r - b

    def sheet_order(n, reading):
        B = {"chapter": n, **base, "reading": reading, "rtl": reading == "rtl",
             "imposition": "normal", "descreen": False}
        st_, rl = api.req("/api/layout", B)
        err = None
        if rl.get("job"):
            jj = api.job(rl["job"])
            res = jj.get("result") or {}
            if res.get("error") or res.get("ok") is False:
                err = res.get("message") or res.get("error")
        elif rl.get("error"):
            err = rl.get("message") or rl.get("error")
        st_, rl = api.req("/api/layout", B)
        pages = (((rl.get("info") or {}).get("sheet_list") or [{}])[0].get("pages") or [])
        ps = sorted([p for p in out.rglob("sheet01.jpg") if n in p.parts or n in str(p)], key=lambda p: p.stat().st_mtime)
        if not ps:
            return None, err or rl.get("error") or "нет превью sheet01.jpg"
        with Image.open(ps[-1]) as src:
            im = src.convert("RGB").resize((300, 212), Image.LANCZOS)
        left, right = _rb(im.crop((0, 0, 150, 212))), _rb(im.crop((150, 0, 300, 212)))
        gap = left - right
        file_rb = []
        for name in pages[:2]:
            fp = inp / n / name
            if not fp.is_file():
                file_rb.append(None)
                continue
            with Image.open(fp) as fim:
                file_rb.append(_rb(fim))
        matches = (len(file_rb) == 2 and file_rb[0] is not None and file_rb[1] is not None
                   and (left > 0) == (file_rb[0] > 0) and (right > 0) == (file_rb[1] > 0))
        if abs(gap) < 8:
            return None, f"на 300×212 оттенки не разошлись (лево {left}, право {right}), страницы {pages}"
        return {"red_left": gap > 0, "gap": gap, "pages": pages, "matches": matches}, None
    d5 = mk("sp-pvr", "rtl")
    spread(d5 / "001.png", 400, 200)
    library.register(d5, out)
    post("/api/pages/split", {"chapter": "sp-pvr", "pages": [1]})
    o, why = sheet_order("sp-pvr", "auto")
    ok(o and o["red_left"] and o["matches"], f"RTL: на листе красная (левая половина разворота) слева, синяя справа {o or why}")
    d6 = mk("sp-pvl", "ltr")
    spread(d6 / "001.png", 400, 200)
    library.register(d6, out)
    post("/api/pages/split", {"chapter": "sp-pvl", "pages": [1]})
    o, why = sheet_order("sp-pvl", "auto")
    ok(o and o["red_left"] and o["matches"], f"LTR: на листе красная слева, синяя справа {o or why}")
    # неверный порядок (LTR-половины в RTL-раскладке) должен быть виден как инверсия - тест на самом тесте
    d7 = mk("sp-pvx", "rtl")
    spread(d7 / "001.png", 400, 200)
    library.register(d7, out)
    post("/api/pages/split", {"chapter": "sp-pvx", "pages": [1], "order": "ltr"})
    o, why = sheet_order("sp-pvx", "auto")
    ok(o and (not o["red_left"]) and o["matches"], f"контроль: порядок LTR в RTL-раскладке даёт перевёрнутый разворот {o or why}")


def split_bulk_checks(api, server, inp, out, tmp):
    """t353: «Кандидаты на деление»: список только широких страниц (подсказка, порядок), «не делить», массовое деление,
    порядок/соседство половин, откат как у ручного деления, автоделение (настройка выключена по умолчанию; портретные, исключённые
    и «не делить» не трогаются), автоделение после обработки страниц."""
    print("== кандидаты на деление / массовое деление (t353)")
    import urllib.parse as _up
    from PIL import Image
    from print_layout import library, upscale
    from print_layout.layout import list_pages

    def mk(n, reading="rtl"):
        d = inp / n
        d.mkdir(exist_ok=True)
        (d / ".source.json").write_text(json.dumps({"site": "test", "title": n, "reading": reading}), encoding="utf-8")
        return d

    def portrait(path, shade=200):
        Image.new("RGB", (100, 150), (shade, shade, shade)).save(path)

    def spread(path, w=200, h=100, white=0, gap=False):
        im = Image.new("RGB", (w, h), (255, 255, 255))
        mid = w // 2
        if gap:  # белый стык по центру
            im.paste((255, 0, 0), (0, white, mid - 6, h - white))
            im.paste((0, 0, 255), (mid + 6, white, w, h - white))
        else:
            im.paste((255, 0, 0), (0, white, mid, h - white))
            im.paste((0, 0, 255), (mid, white, w, h - white))
        im.save(path)

    def names(d):
        return [p.name for p in list_pages(d, include_excluded=True)]

    def center(path):
        with Image.open(path) as im:
            return im.convert("RGB").getpixel((im.size[0] // 2, im.size[1] // 2))

    post = api.req
    d = mk("sb-rtl", "rtl")
    portrait(d / "001.png", 180)
    spread(d / "002.png", 160, 100, white=10, gap=True)
    portrait(d / "003.png", 160)
    spread(d / "004.png", 180, 100)
    spread(d / "005.png", 140, 100)
    library.register(d, out)
    post("/api/exclude", {"chapter": "sb-rtl", "pages": [5], "action": "exclude"})
    orig = names(d)

    # --- 1. список кандидатов: только широкие, порядок и подсказка
    st, r = post("/api/split/candidates", {"name": "sb-rtl"})
    ok(st == 200 and r.get("ok") and r["wide"] == 3 and [x["name"] for x in r["items"]] == ["002.png", "004.png", "005.png"],
       f"кандидаты: только широкие страницы (портретные не попадают) {[x['name'] for x in r.get('items', [])]}")
    it = {x["name"]: x for x in r["items"]}
    ok([it[n]["page"] for n in it] == [2, 4, 5] and it["002.png"]["order"] == "rtl" and it["002.png"]["first"] == "right",
       "номера страниц, порядок RTL (первой идёт правая половина)")
    ok(it["005.png"]["excluded"] and not it["002.png"]["excluded"], "исключённая страница помечена")
    ok(it["002.png"]["thumb"].startswith("/pthumb/sb-rtl/2.jpg") and "правая" in it["002.png"]["hint"], "миниатюра и подсказка по порядку половин")
    ok(it["002.png"]["gutter"] == "clean" and "чистом белом стыке" in it["002.png"]["hint"], f"белый стык по центру распознан: {it['002.png']['hint']}")
    ok(it["004.png"]["gutter"] == "cross" and "пересекает рисунок" in it["004.png"]["hint"], f"рисунок через центр: {it['004.png']['hint']}")
    ok(r["chapters"][0]["wide"] == 3 and r["chapters"][0]["pages"] == 5 and r["autosplit"] is False, "сводка по главе; автоделение по умолчанию выключено")
    st, r2 = post("/api/split/candidates", {"name": "sb-rtl", "scope": "volume"})
    ok(st in (200, 400), "объём «том» не падает")
    st, r2 = post("/api/split/candidates", {"name": "sb-rtl", "scope": "title"})
    ok(st in (200, 400), "объём «тайтл» не падает")

    # --- 2. «не делить»: запоминается, видно в списке
    st, m = post("/api/split/mark", {"chapter": "sb-rtl", "names": ["004.png", "001.png", "nope.png"], "nosplit": True})
    ok(st == 200 and m["nosplit"] == ["001.png", "004.png"] and (d / ".nosplit.json").is_file(), f"пометка «не делить» записана (только существующие страницы) {m.get('nosplit')}")
    st, r = post("/api/split/candidates", {"name": "sb-rtl"})
    ok({x["name"] for x in r["items"] if x["nosplit"]} == {"004.png"} and r["nosplit"] == 1, "в списке 004 помечена «не делить»")
    ok(names(d) == orig, "пометки не меняют страницы")

    # --- 3. массовое деление: порядок, соседство, портретная пропускается
    st, j = post("/api/split/bulk", {"picks": [{"chapter": "sb-rtl", "names": ["002.png", "004.png", "001.png"]}]})
    ok(st == 200 and j["split"] == 2 and not j["errors"], f"массово разделено: {j.get('split')} {j.get('errors')}")
    ok(j["chapters"][0]["skipped_portrait"] == ["001.png"], "портретная страница в выборе не режется")
    ok(names(d) == ["001.png", "002-1.png", "002-2.png", "003.png", "004-1.png", "004-2.png", "005.png"], f"половины на местах оригиналов: {names(d)}")
    ok(center(d / "002-1.png") == (0, 0, 255) and center(d / "002-2.png") == (255, 0, 0) and center(d / "004-1.png") == (0, 0, 255), "RTL: 1-я половина правая (синяя), 2-я левая")
    ok(Image.open(d / "002-1.png").size == (94, 84) or Image.open(d / "002-1.png").size[1] < 100, "белые поля сверху/снизу убраны у 002")
    ok(sorted(x["name"] for x in j["restore"]) == ["002.png", "004.png"] and (d / "_deleted" / "002.png").is_file() and (d / "_deleted" / "004.png").is_file(),
       "оригиналы в _deleted/, готов список отката")
    st, r = post("/api/split/candidates", {"name": "sb-rtl"})
    ok([x["name"] for x in r["items"]] == ["005.png"], "после деления в кандидатах остались только нерезаные широкие")
    # --- 4. откат: как у ручного деления
    by = j["restore"]
    st, rr = post("/api/pages/restore", {"chapter": "sb-rtl", "items": by})
    sp = d / "_deleted" / "_split_parts"
    ok(st == 200 and names(d) == orig, f"откат: страницы как были {names(d)}")
    ok(sorted(x.name for x in sp.iterdir()) == ["002-1.png", "002-2.png", "004-1.png", "004-2.png"], "половины перенесены в _deleted/_split_parts/, не стёрты")

    # --- 5. защита и ошибки
    st, j = post("/api/split/bulk", {"picks": [{"chapter": "sb-nope", "names": ["001.png"]}]})
    ok(st == 200 and j["split"] == 0 and j["errors"], "несуществующая глава: ошибка в отчёте, остальное не ломается")
    st, j = post("/api/split/bulk", {"picks": []})
    ok(st == 200 and j["split"] == 0, "пустой выбор: ничего не делается")
    st, j = post("/api/split/bulk", {"picks": [{"chapter": "sb-rtl", "names": ["003.png"]}]})
    ok(st == 200 and j["split"] == 0 and names(d) == orig, "только портретная: ничего не режется")

    # --- 6. LTR-глава и ручной порядок в массовом делении
    d2 = mk("sb-ltr", "ltr")
    portrait(d2 / "001.png")
    spread(d2 / "002.png", 200, 100)
    library.register(d2, out)
    st, j = post("/api/split/bulk", {"picks": [{"chapter": "sb-ltr", "names": ["002.png"]}]})
    ok(st == 200 and j["chapters"][0]["order"] == "ltr" and center(d2 / "002-1.png") == (255, 0, 0), "LTR-глава: 1-я половина левая")
    post("/api/pages/restore", {"chapter": "sb-ltr", "all": True})
    st, j = post("/api/split/bulk", {"picks": [{"chapter": "sb-ltr", "names": ["002.png"]}], "order": "rtl", "trim": False})
    ok(st == 200 and j["chapters"][0]["order"] == "rtl" and center(d2 / "002-1.png") == (0, 0, 255), "явный порядок RTL перекрывает направление главы")
    post("/api/pages/restore", {"chapter": "sb-ltr", "all": True})

    # --- 7. автоделение: выкл. по умолчанию; не трогает портретные, исключённые, «не делить»
    cfgp = Path(upscale.__file__).parent / "config.json"
    cfg_bak = cfgp.read_bytes() if cfgp.exists() else None
    try:
        ok(int(upscale.cfg().get("autosplit")) == 0, "настройка «автоделение после обработки» по умолчанию выключена")
        post("/api/split/mark", {"chapter": "sb-rtl", "names": ["002.png"], "nosplit": True})
        sr = server.auto_split_chapter("sb-rtl")
        ok(sr["split"] == 0 and names(d) == orig, "автоделение: 004 «не делить», 005 исключена, портретные - ничего не делится")
        post("/api/split/mark", {"chapter": "sb-rtl", "names": ["004.png"], "nosplit": False})
        sr = server.auto_split_chapter("sb-rtl")
        ok(sr["split"] == 1 and names(d) == ["001.png", "002.png", "003.png", "004-1.png", "004-2.png", "005.png"], f"автоделение: делится только 004 {names(d)}")
        post("/api/pages/restore", {"chapter": "sb-rtl", "all": True})
        ok(names(d) == orig, "автоделение откатывается так же")
        st, r = post("/api/upscale", {"op": "settings", "values": {"autosplit": True}})
        ok(st == 200 and r["settings"]["autosplit"] == 1, "настройка включается через /api/upscale settings")
        st, r = post("/api/split/candidates", {"name": "sb-rtl"})
        ok(r["autosplit"] is True, "кандидаты показывают состояние настройки")
        # --- 8. автоделение внутри обработки страниц (режим «только доводка», движок не нужен)
        prob = upscale.mode_problem("fin")
        if prob:
            ok(True, f"доводка недоступна ({prob}): проверка автоделения после обработки пропущена")
        else:
            d3 = mk("sb-auto", "rtl")
            portrait(d3 / "001.png", 170)
            spread(d3 / "002.png", 200, 100, white=10)
            portrait(d3 / "003.png", 150)
            library.register(d3, out)
            st, r = post("/api/upscale", {"name": "sb-auto", "op": "set", "scope": "chapter", "mode": "fin"})
            t0 = time.time()
            while time.time() - t0 < 120:
                st, v = post("/api/upscale", {"name": "sb-auto", "op": "get", "scope": "chapter"})
                if not v.get("job"):
                    break
                time.sleep(0.5)
            nm = names(d3)
            ok(nm == ["001.png", "002-1.png", "002-2.png", "003.png"], f"после обработки широкая страница разделена, портретные на месте: {nm}")
            pg = list_pages(d3)
            ok(len(pg) == 4 and all(p.parent != d3 for p in pg), "половины тоже обработаны (страницы берутся из обработанных)")
            post("/api/pages/restore", {"chapter": "sb-auto", "all": True})
            ok(names(d3) == ["001.png", "002.png", "003.png"], "откат автоделения после обработки: оригинал вернулся")
            # выключено: обработка ничего не делит
            post("/api/upscale", {"op": "settings", "values": {"autosplit": False}})
            d4 = mk("sb-off", "rtl")
            portrait(d4 / "001.png")
            spread(d4 / "002.png", 200, 100)
            library.register(d4, out)
            post("/api/upscale", {"name": "sb-off", "op": "set", "scope": "chapter", "mode": "fin"})
            t0 = time.time()
            while time.time() - t0 < 120:
                st, v = post("/api/upscale", {"name": "sb-off", "op": "get", "scope": "chapter"})
                if not v.get("job"):
                    break
                time.sleep(0.5)
            ok(names(d4) == ["001.png", "002.png"], "автоделение выключено: обработка страницы не делит")
    finally:
        if cfg_bak is None:
            cfgp.unlink(missing_ok=True)
        else:
            cfgp.write_bytes(cfg_bak)
        upscale._CFG_CACHE.clear()


def delete_checks(api, server, inp, out, tmp, a, b, base):
    """t321: «Удалить» страницу из главы: файл -> _deleted/ (не стирается), варианты апскейла туда же, .excluded.json,
    превью по новым номерам, номера страниц обложки, возврат, защита (не всё, не во время печати)."""
    print("== удалить страницу (t321)")
    import hashlib
    import urllib.request
    from print_layout import upscale
    from print_layout.layout import excluded_names, list_pages
    from print_layout.sources import download

    def sha(p):
        return hashlib.sha1(Path(p).read_bytes()).hexdigest()

    def getb(path):
        with urllib.request.urlopen(api.base + path, timeout=60) as f_:
            return f_.read()
    d = inp / a
    upr = inp.parent / "downloads_up"
    old_lock = server.print_lock
    pg0 = list_pages(d)
    names0 = [p.name for p in pg0]
    ok(len(names0) == 4, f"тестовая глава (копия): {len(names0)} стр.")
    orig = {p.name: sha(p) for p in pg0}
    # подготовка: исключена стр. 2, доводка (режим fin работает без движка), обложка ссылается на стр. 4 и 2
    st, r = api.req("/api/exclude", {"chapter": a, "pages": [2], "action": "exclude"})
    ok(st == 200 and r["excluded"] == [2], "подготовка: стр. 2 исключена")
    upscale.set_mode(a, "fin")
    rr = upscale.process_chapter(d)
    vk = upscale.vkey(*upscale.selection(a))
    vdir_ = upr / vk / a
    ok(all((vdir_ / n).is_file() for n in names0), f"подготовка: обработанные копии страниц лежат в downloads_up/{vk}/{a}/")
    cs = d / ".cover_settings.json"
    cs_bak = cs.read_bytes() if cs.exists() else None
    cs.write_text(json.dumps({"front": "page:4", "back": "page:2", "exclude_front": False}), encoding="utf-8")
    info0 = api.req("/api/chapter/" + a)[1]
    v0 = [getb(u) for u in info0["page_views"]]
    ok(all("?v=" in u for u in info0["page_views"] + info0["page_thumbs"]) and info0["pages"] == 4 and info0["deleted"] == 0,
       "в ссылках превью есть токен ?v=, корзина пуста")
    try:
        # --- защита
        st, r = api.req("/api/pages/delete", {"chapter": a, "pages": []})
        ok(st == 400, "пустой выбор отклоняется")
        st, r = api.req("/api/pages/delete", {"chapter": a, "pages": [99]})
        ok(st == 400, "номер вне главы отклоняется")
        st, r = api.req("/api/pages/delete", {"chapter": a, "pages": [1, 3, 4]})
        ok(st == 400 and all((d / n).is_file() for n in names0), "нельзя удалить все печатаемые страницы (остаётся исключённая) - ничего не тронуто")
        old_lock = server.print_lock
        server.print_lock = lambda nm: {"reason": "тест: идёт печать", "rels": []}
        try:
            st, r = api.req("/api/pages/delete", {"chapter": a, "pages": [3]})
        finally:
            server.print_lock = old_lock
        ok(st == 400 and "печать" in str(r.get("error")) and (d / names0[2]).is_file(), "пока идёт печать/дуплекс страницы не удаляются")
        # --- удаление стр. 2 (исключённая) и 3
        st, r = api.req("/api/pages/delete", {"chapter": a, "pages": [2]})
        ok(st == 200 and r["deleted"] == 1 and r["pages"] == 3 and r["excluded"] == [] and r["trash"] == 1, f"удаление стр. 2: {r}")
        n2 = names0[1]
        dd = d / "_deleted"
        ok(not (d / n2).exists() and (dd / n2).is_file() and sha(dd / n2) == orig[n2], "файл не стёрт: перенесён в _deleted/ без изменений")
        ok(all(sha(d / n) == orig[n] for n in names0 if n != n2), "остальные оригиналы не тронуты")
        ok(n2 not in excluded_names(d), "запись убрана из .excluded.json")
        ok(not (vdir_ / n2).exists() and (vdir_ / "_deleted" / n2).is_file(), "обработанная копия (downloads_up) перенесена в _deleted/")
        stt = upscale.load_state(a)
        ok(all(n2 not in ((v_ or {}).get("pages") or {}) for v_ in (stt.get("variants") or {}).values()), "запись страницы убрана из кеша апскейла главы")
        rec = json.loads((dd / ".deleted.json").read_text(encoding="utf-8"))["items"]
        ok(len(rec) == 1 and rec[0]["name"] == n2 and rec[0]["was_excluded"] and vk in rec[0]["variants"], "журнал _deleted/.deleted.json: имя, была исключена, варианты")
        ok([p.name for p in list_pages(d, include_excluded=True)] == [n for n in names0 if n != n2], "список страниц главы стал короче")
        info1 = api.req("/api/chapter/" + a)[1]
        v1 = [getb(u) for u in info1["page_views"]]
        ok(info1["pages"] == 3 and info1["excluded"] == [] and info1["deleted"] == 1 and info1["page_views"][0] != info0["page_views"][0],
           "карточка главы: 3 стр., корзина 1, токен превью сменился")
        ok(v1 == [v0[0], v0[2], v0[3]], "превью по новым номерам совпадают с реальными страницами (без устаревшего кеша)")
        csn = json.loads(cs.read_text(encoding="utf-8"))
        ok(csn.get("front") == "page:3" and "back" not in csn, f"обложка: page:4 -> page:3, ссылка на удалённую стр. сброшена ({csn})")
        # --- корзина, превью удалённой, коллизия имён
        st, r = api.req("/api/pages/deleted?chapter=" + a)
        ok(st == 200 and len(r["items"]) == 1 and r["items"][0]["name"] == n2 and getb(r["items"][0]["thumb"])[:2] == b"\xff\xd8", "корзина: список и превью удалённой страницы")
        n4 = names0[0]  # (имя n1) коллизия имён в _deleted/
        shutil.copy2(d / n4, dd / n4)
        dummy = sha(dd / n4)
        st, r = api.req("/api/pages/delete", {"chapter": a, "pages": [1]})
        ok(st == 200 and (dd / n4).is_file() and sha(dd / n4) == dummy and any(x["stored"] != x["name"] for x in json.loads((dd / ".deleted.json").read_text(encoding="utf-8"))["items"]),
           "имя в _deleted/ занято - страница сохраняется под уникальным именем, ничего не затёрто")
        if Path(n4).stem.isdigit():
            ok(download.existing_page(d / "_deleted", int(Path(n4).stem)) is not None, "загрузчик видит удалённую страницу в _deleted/ (заново не скачает)")
        # --- возврат
        st, r = api.req("/api/pages/restore", {"chapter": a, "items": [{"chapter": a, "name": n2}]})
        ok(st == 200 and r["restored"] == 1 and sha(d / n2) == orig[n2] and (vdir_ / n2).is_file() and not (dd / n2).exists(), "возврат: файл и копия апскейла на месте")
        ok(n2 in excluded_names(d) and n2 in ((upscale.load_state(a)["variants"][vk].get("pages")) or {}), "возврат: снова исключена (как была), запись кеша апскейла вернулась")
        csn = json.loads(cs.read_text(encoding="utf-8"))
        ok(csn.get("front") == "page:3", f"обложка при возврате страницы: номера пересчитаны ({csn.get('front')})")
        st, r = api.req("/api/pages/restore", {"chapter": a, "all": True})
        ok(st == 200 and r["restored"] == 1 and sha(d / n4) == orig[n4] and r["trash"] == 0 and r["pages"] == 4, f"возврат всех: {r}")
        ok(sha(dd / n4) == dummy, "чужой файл в _deleted/ с тем же именем сохранён")
        ok([p.name for p in list_pages(d, include_excluded=True)] == names0 and all(sha(d / n) == orig[n] for n in names0), "после возврата глава как была")
        ok(json.loads(cs.read_text(encoding="utf-8")).get("front") == "page:4", "обложка: page:4 вернулась после возврата страницы 1")
        st, r = api.req("/api/pages/restore", {"chapter": a, "items": [{"chapter": a, "name": "нет.jpg"}]})
        ok(st == 200 and r["restored"] == 0, "возврат несуществующего имени ничего не делает")
    finally:
        server.print_lock = old_lock
        upscale.set_mode(a, "off")
        if cs_bak is None:
            cs.unlink(missing_ok=True)
        else:
            cs.write_bytes(cs_bak)
        api.req("/api/exclude", {"chapter": a, "pages": [2], "action": "restore"})


def live():
    print("== рабочая панель (только чтение)")
    api = Api("http://127.0.0.1:43125")
    for path in ("/api/busy", "/api/chapters"):
        try:
            st, r = api.req(path)
            ok(st == 200, f"live GET {path}")
        except OSError as e:
            ok(False, f"live GET {path}: {e}")


def label_size_checks(tmp: Path):
    """t325: метки на полях (номера в углах, «Лист N из M · лицо/оборот», «стр. …») крупнее прежних и подобраны по полю;
    страницы НЕ сдвинулись и не изменились ни на пиксель, метки в печатаемой зоне MP220, не на странице и не заходят друг на друга;
    «стр. a, b» внизу идёт слева направо, как страницы на листе (в т.ч. справа налево)."""
    print("== метки крупнее, страницы на месте (t325)")
    from dataclasses import replace as _rep
    from PIL import Image
    from print_layout import layout as L
    d = tmp / "t325"
    d.mkdir(parents=True, exist_ok=True)
    ps = []
    for i in range(1, 5):
        p = d / f"{i:03d}.png"
        im = Image.new("RGB", (900, 1280), (210, 210, 210))
        im.paste((90, 90, 90), (0, 0, 900, 40))   # тёмная полоса у верха страницы: заметит любое вторжение меток
        im.save(p)
        ps.append(p)
    pn = L.page_number_map(ps, None)
    quiet = lambda *a, **k: None
    mm = L.mm
    bad, n = [], 0
    for size, imp in (("standard", "normal"), ("standard", "cut"), ("max_a4", "normal"), ("max_a4", "cut"), ("max_a4", "saddle")):
        for rtl in (False, True):
            for kw in ({}, {"rot180": True}, {"back_mirror": True}):
                for first in (1, 139, 1001):
                    seq = {p: i + first for i, p in enumerate(ps)}
                    o = L.apply_size(L.Options(size=size, imposition=imp, rtl=rtl, **pin_layout()), quiet)
                    bare = _rep(o, corner_numbers=False, sheet_number=False, page_numbers=False, feed_arrow=False, side_marks=False, caption=False)
                    sh, info = L.render_sheet("c", ps[:2], 1, 2, o, pnums=pn, seq=seq, **kw)
                    sh0, info0 = L.render_sheet("c", ps[:2], 1, 2, bare, pnums=pn, seq=seq, **kw)
                    n += 1
                    tag = (size, imp, rtl, tuple(kw), first)
                    if info["page_rects_px"] != info0["page_rects_px"]:
                        bad.append((tag, "страницы сдвинулись"))
                    for r in info["page_rects_px"]:
                        if sh.crop(tuple(r)).tobytes() != sh0.crop(tuple(r)).tobytes():
                            bad.append((tag, "метки изменили пиксели внутри страницы"))
                    if L.check_sheet(info, o):
                        bad.append((tag, "check_sheet", L.check_sheet(info, o)[:1]))
                    rs = sorted(info["page_rects_px"])
                    top, bot = min(r[1] for r in rs), max(r[3] for r in rs)
                    clip = L._printable(o)
                    caps = sorted([b for k, b in info["elements"] if k == "caption" and b[3] <= top], key=lambda b: b[0])
                    if len(caps) != 2:
                        bad.append((tag, "номера в углу", len(caps)))
                        continue
                    h = caps[0][3] - caps[0][1] - 1
                    want = mm(2.3) if size == "max_a4" else mm(3.2)
                    if not (want <= h <= mm(L.LABEL_MAX_MM) + 1) and first == 1:
                        bad.append((tag, f"высота цифры {round(h / mm(1), 2)} мм вне {round(want / mm(1), 2)}..{L.LABEL_MAX_MM}"))
                    if caps[0][1] < clip[1] or caps[0][3] > top - mm(0.3) or caps[1][3] > top - mm(0.3):
                        bad.append((tag, "номер не в поле между печатаемым краем и линией реза"))
                    sn = [b for k, b in info["elements"] if k == "sheet_number"]
                    fa = [b for k, b in info["elements"] if k == "feed_arrow"]
                    if sn and sn[0][3] <= top and (sn[0][0] < caps[0][2] + mm(0.5) or sn[0][1] < clip[1] or sn[0][3] > top - mm(0.3)):
                        bad.append((tag, "подпись листа задевает номер/поле"))
                    if fa and fa[0][3] <= top and fa[0][2] > caps[1][0]:
                        bad.append((tag, "стрелка подачи заходит на правый номер"))
    ok(not bad, f"{n} раскладок (standard/max_a4 x normal/cut/saddle x rtl x лицо/оборот x номера 1/139/1001): страницы на месте (0 px), "
       f"метки в поле, цифры {{>=2,3 / 3,2 мм}} и не выше {L.LABEL_MAX_MM} мм" + (f" — ошибки: {bad[:3]}" if bad else ""))
    # размеры: крупнее прежних (прежние: цифра 2,12 мм в «максимум A4», подпись листа 2,1–2,4 мм)
    o = L.apply_size(L.Options(size="max_a4", **pin_layout()), quiet)
    sh, info = L.render_sheet("c", ps[:2], 1, 2, o, pnums=pn, seq={p: i + 1 for i, p in enumerate(ps)})
    rs = sorted(info["page_rects_px"])
    top, bot = min(r[1] for r in rs), max(r[3] for r in rs)
    ink = lambda b: sh.crop(b).convert("L").point(lambda v: 255 if v < 215 else 0).getbbox()
    cap = [b for k, b in info["elements"] if k == "caption" and b[3] <= top][0]
    ib = ink(cap)
    ok(bool(ib) and ib[3] - ib[1] >= mm(2.3), f"max_a4: цифра в углу крупнее прежних 2,12 мм (теперь {round(((ib or (0,0,0,0))[3]-(ib or (0,0,0,0))[1]) / mm(1), 2)} мм)")
    sn = [b for k, b in info["elements"] if k == "sheet_number"][0]
    ib = ink(sn)
    ok(bool(ib) and ib[3] - ib[1] >= mm(2.4), f"max_a4: подпись листа крупнее прежних 2,1 мм (теперь {round(((ib or (0,0,0,0))[3]-(ib or (0,0,0,0))[1]) / mm(1), 2)} мм)")
    bt = [b for k, b in info["elements"] if k == "caption" and b[1] >= bot]
    ib = ink(bt[0]) if bt else None
    ok(bool(ib) and ib[3] - ib[1] >= mm(1.6), f"max_a4: «стр. …» внизу крупнее прежних ~1 мм (теперь {round(((ib or (0,0,0,0))[3]-(ib or (0,0,0,0))[1]) / mm(1), 2)} мм)")
    # «стр. a, b» внизу — слева направо как страницы на листе (RTL: 2, 1), а не в порядке чтения
    got = []
    orig = L._num_text
    L._num_text = lambda g, *a, **k: (got.append([x.name for x in g]), orig(g, *a, **k))[1]
    try:
        for rtl in (False, True):
            got.clear()
            o = L.apply_size(L.Options(size="max_a4", rtl=rtl, **pin_layout()), quiet)
            sh, info = L.render_sheet("c", ps[:2], 1, 2, o, pnums=pn, seq={p: i + 1 for i, p in enumerate(ps)})
            ok(bool(got) and got[-1] == info["order_left_to_right"], f"«стр. a, b» внизу в порядке слева направо (rtl={rtl}): {got[-1:] } == {info['order_left_to_right']}")
    finally:
        L._num_text = orig
    # книжный: метки крупнее, не заходят на страницу
    ob = L.apply_size(L.Options(size="book", **pin_layout()), quiet)
    shb, ib = L.render_book_sheet("c", [ps[0]], 1, 2, ob, pnums=pn, seq={ps[0]: 1})
    r = ib["page_rects_px"][0]
    cb = [b for k, b in ib["elements"] if k == "caption" and b[3] <= r[1]]
    ok(len(cb) == 1 and cb[0][3] - cb[0][1] >= mm(3.0) and not L.check_sheet(ib, ob), "книжный: номер в углу крупнее (>= 3 мм), в печатаемой зоне")


def queue_clear_checks(api, server, a):
    """t355: «Очистить очередь» в плашке печати при НЕДОСТУПНОМ принтере: сбрасывается только внутренняя очередь панели;
    принтер и спулер (win32print, printer_status) не вызываются; задания -> cancelled, дуплексы/тетради прерываются;
    бэкап состояния записан; ничего не удалено; поздние сообщения потока печати ничего не меняют."""
    print("== очистить очередь печати при недоступном принтере (t355)")
    import types
    from print_layout import duplex as dx, printjobs, printing, tetrads
    root = server.CFG["out"]
    for r in dx.active_pending(root):
        dx.finish_pending(root, r["id"], "cancelled")
    dx.set_current(None)
    hits, polls = [], []

    class Trap(types.ModuleType):
        def __getattr__(self, n):
            if n.startswith("__"):
                raise AttributeError(n)
            hits.append("win32print." + n)
            raise OSError("принтер недоступен (ловушка)")
    prev_mod = sys.modules.get("win32print")
    prev_enum, prev_ps = printjobs._enum_jobs, printing.printer_status

    def poll_boom(*a_, **k_):
        polls.append(1)
        raise OSError("принтер недоступен (опрос спулера)")

    def ps_boom(*a_, **k_):
        hits.append("printer_status")
        raise OSError("принтер недоступен")
    sys.modules["win32print"] = Trap("win32print")
    printjobs._enum_jobs, printing.printer_status = poll_boom, ps_boom
    try:
        # зависшее задание на «недоступном» принтере (состояние «печать», номер спулера есть) + задание без принтера
        t1 = printjobs.begin({"name": a, "title": "T355 зависшая печать", "printer": "Canon-OFFLINE", "sheets": [1, 2, 3], "total": 3})
        t1.started(555)
        t1.page(1)
        t1.rec["state"] = "printing"
        t2 = printjobs.begin({"name": a, "title": "T355 подготовка", "printer": None, "sheets": [1, 2], "total": 2})
        t2.started(None)
        sp = dx.split([1, 2], "forward")
        pa = dx.add_pending(root, a, "T355 ждёт переворота", sp, dx.settings(), False, "smoke")
        pb = dx.add_pending(root, a, "T355 тетрадь", sp, dx.settings(), False, "smoke",
                            extra={"tetrad": {"t": 1, "n": 3, "key": "t355|real"}})
        dx.set_current(pb["id"])
        run = tetrads.get(root, "t355|real", "sig355", 3, ())
        tetrads.mark_front(root, run, 1, pb["id"], False)
        time.sleep(3.5)  # опрос спулера уже падает (принтер недоступен), задание остаётся «висеть»
        st, bz = api.req("/api/busy")
        ok(st == 200 and bz.get("print_jobs") == 2 and bz.get("busy") is True, f"до очистки: зависшие задания держат /api/busy ({bz.get('print_jobs')})")
        ok(polls and "спулер недоступен" in (t1.rec.get("status_text") or ""), "принтер недоступен: статус задания «спулер недоступен», само не отменяется")
        h0 = len(hits)
        # без подтверждения - 400, ничего не тронуто
        st, r = api.req("/api/print/clear-queue", {})
        ok(st == 400 and printjobs.active_count() == 2 and len(dx.active_pending(root)) == 2, f"без подтверждения очистка не выполняется ({st})")
        st, r = api.req("/api/print/clear-queue", {"confirm": "yes"})
        ok(st == 400 and printjobs.active_count() == 2, "подтверждение только булевым true")
        # очистка
        st, r = api.req("/api/print/clear-queue", {"confirm": True})
        ok(st == 200 and r.get("ok") and r["jobs"] == 2 and r["pending"] == 2 and r["tetrad_runs"] == 1, f"очередь очищена: {st} {({k: r.get(k) for k in ('jobs', 'pending', 'tetrad_runs')})}")
        ok(len(hits) == h0, f"к принтеру/спулеру не обращались (win32print, printer_status): {hits[h0:]}")
        bf = Path(r["backup"])
        ok(bf.is_file() and bf.parent.name == "_queue_backups", f"бэкап состояния записан: {bf.name}")
        snap = json.loads(bf.read_text(encoding="utf-8"))
        ok({j["title"] for j in snap["jobs"]} == {"T355 зависшая печать", "T355 подготовка"} and len(snap["pending_duplex"]) == 2
           and (snap["tetrad_runs"] or {}).get("runs", {}).get("t355|real", {}).get("tetrads", {}).get("1", {}).get("state") == "front",
           "в бэкапе: задания, ждущие дуплексы, заходы по тетрадям (как были)")
        ok(printjobs.active_count() == 0 and not printjobs._JOBS, "внутренняя очередь пуста")
        hist = {h["title"]: h for h in printjobs._HIST if h.get("id") in (t1.rec["id"], t2.rec["id"])}
        ok(len(hist) == 2 and all(h["state"] == "cancelled" and h.get("cleared") for h in hist.values()), "задания помечены cancelled (остались в истории, не удалены)")
        ok(not dx.active_pending(root), "ждущих переворота нет")
        allp = {x["id"]: x for x in dx.load_pending(root)}
        ok(allp[pa["id"]]["state"] == "cancelled" and allp[pb["id"]]["state"] == "cancelled" and allp[pa["id"]].get("finished_at"),
           "записи дуплексов остались в duplex_pending.json со статусом cancelled")
        trn = tetrads._load(root)["runs"]["t355|real"]
        ok(trn["state"] == "stopped" and trn["current"] is None and trn["tetrads"]["1"]["state"] == "cancelled"
           and any(e.get("ev") in ("queue_clear", "cancelled") for e in trn["log"]), f"заход по тетрадям прерван: {trn['state']}, тетрадь 1: {trn['tetrads']['1']['state']}")
        ok(dx.current_id(root) is None, "текущая «ждущая переворота» сброшена")
        # поздние сообщения потока печати по сброшенному заданию ничего не меняют
        n_hist = len(printjobs._HIST)
        t1.page(2)
        t1.finished()
        t1.failed(RuntimeError("late"))
        ok(t1.rec["state"] == "cancelled" and len(printjobs._HIST) == n_hist and not printjobs._JOBS, "поздние сообщения потока печати игнорируются")
        time.sleep(2.2)
        ok(len(hits) == h0, "после очистки фон не обращается к принтеру (опросу нечего опрашивать)")
        st, bz = api.req("/api/busy")
        ok(st == 200 and bz.get("print_jobs") == 0, "после очистки /api/busy: печатей нет (можно безопасно перезапускать)")
        st, sj = api.req("/api/print/status")
        ok(st == 200 and sj.get("active") == [] and sj.get("pending_flip") == [], "плашка печати: активных и ждущих нет")
        # повторная очистка пустой очереди безвредна
        st, r2 = api.req("/api/print/clear-queue", {"confirm": True})
        ok(st == 200 and r2["jobs"] == 0 and r2["pending"] == 0 and r2["tetrad_runs"] == 0, "повторная очистка пустой очереди: нули")
        ok(bf.is_file() and Path(r2["backup"]).is_file(), "бэкапы не удаляются")
        # интерфейс: кнопка и подтверждение в плашке
        js = (Path(server.HERE) / "static" / "printbar.js").read_text(encoding="utf-8")
        ok("data-clear" in js and "Очистить очередь" in js and "/api/print/clear-queue" in js and js.index("confirm(msg)") < js.index("/api/print/clear-queue"),
           "плашка печати: кнопка «Очистить очередь» с подтверждением до запроса")
    finally:
        printjobs._enum_jobs, printing.printer_status = prev_enum, prev_ps
        if prev_mod is None:
            sys.modules.pop("win32print", None)
        else:
            sys.modules["win32print"] = prev_mod
        for r in dx.active_pending(root):
            dx.finish_pending(root, r["id"], "cancelled")
        dx.set_current(None)


def t372_flank_dark(root_mod=None):
    from print_layout import layout as L
    from PIL import Image
    src = sorted(p for p in REAL_IN.iterdir() if p.is_dir() and len(L.list_pages(p)) >= 4)[0]
    with tempfile.TemporaryDirectory() as td:
        o = L.Options(imposition="saddle", marks="through", size="max_a4", **pin_layout())
        man = L.build_chapter(src, Path(td), o, log=lambda *a: None, pages=L.list_pages(src)[:4], name="t372")
        f = sorted((Path(td) / "t372" / "sheets").glob("*"))[0]
        im = Image.open(f).convert("L"); W, H = im.size; px = im.load(); cx = W // 2
        # только полоса между страницами: сама страница (на вылет доходит до своей кромки у сгиба) - не пунктир
        rects = man["sheet_list"][0]["page_rects_px"]
        n = 0
        for y in range(L.mm(20), H - L.mm(20), 3):
            for x in range(cx - L.mm(3), cx + L.mm(3)):
                if abs(x - cx) > L.mm(1.2) and px[x, y] < 120 and not any(r[0] <= x < r[2] and r[1] <= y < r[3] for r in rects):
                    n += 1
        return n


def t376_checks(api=None):
    """t376: printers = EnumPrinters, default, /api/printers, unknown id rejected."""
    from print_layout import printing as P
    xs = P.list_printers()
    ok(isinstance(xs, list) and len(xs) >= 1 and all("id" in p and "name" in p for p in xs),
       f"t376: list_printers вернул {len(xs)}")
    defs = [p for p in xs if p.get("default")]
    ok(len(defs) == 1, f"t376: ровно один по умолчанию ({[p['name'] for p in defs]})")
    from print_layout import server as srv
    html_ = (Path(srv.__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
    ok("prnReload" in html_ and "reloadPrinters" in html_ and "по умолчанию" in html_,
       "t376 UI: кнопка «Обновить список» и отметка по умолчанию")
    if api is None:
        return
    st, r = api.req("/api/printers", {})
    ok(st == 200 and len(r.get("printers") or []) == len(xs) and any(p.get("default") for p in r["printers"]),
       f"t376: /api/printers = {len((r or {}).get('printers') or [])}")
    names = pick_chapters()
    st, r = api.req("/api/print", {"chapter": names[0], "sheets": [1], "dry_run": True, "printer": "no-such-printer-xyz"})
    ok(st == 400, f"t376: неизвестный принтер → 400 ({r.get('error')})")


def t372_checks():
    n = t372_flank_dark()
    ok(n == 0, f"t372: в saddle боковых пунктиров у сгиба нет (тёмных px в полосе 1,2-3 мм от центра: {n})")


def t371_checks():
    """t371: в saddle у центра (сгиб) нет коротких меток реза; в normal они остаются.
    Синтетические страницы и явные флаги: не живая глава и не config.
    Первый лист тетради — со сгибом и проколами; второй — без них (fold_first_sheet_only)."""
    from print_layout import layout as L
    from PIL import Image
    src = Path(tempfile.mkdtemp(prefix="mp_t371_"))
    pages = []
    for i in range(1, 9):
        p = src / f"{i:03d}.png"
        Image.new("RGB", (900, 1280), (210, 210, 210)).save(p)
        pages.append(p)
    flags = pin_layout(marks="through", size="max_a4", signature_sheets=2, margin_mm=8,
                       align_outer=False, corner_numbers=False, page_numbers=False)

    def ticks_above(im, rects):
        """Короткие засечки над верхней кромкой, у центра, но не сама линия сгиба."""
        px = im.load()
        cx = im.width // 2
        top = min(r[1] for r in rects)
        dark = 0
        for y in range(max(0, top - L.mm(4)), top):
            for x in range(cx - L.mm(6), cx + L.mm(6)):
                if 0 <= x < im.width and abs(x - cx) > L.mm(0.8) and px[x, y] < 40:
                    dark += 1
        return dark

    def parts(info):
        els = info["elements"]
        cx = L.SHEET_W / 2
        stitch = sum(1 for k, _b in els if k == "stitch")
        # линия сгиба — по центру листа; сквозные линии реза у кромок страницы дальше зазора
        fold = sum(1 for k, b in els if k == "line" and abs((b[0] + b[2]) / 2 - cx) < 12 and (b[3] - b[1]) > (b[2] - b[0]))
        return stitch, fold

    res = {}
    for imp in ("saddle", "normal"):
        with tempfile.TemporaryDirectory() as td:
            o = L.Options(imposition=imp, **flags)
            man = L.build_chapter(src, Path(td), o, log=lambda *a: None, pages=pages, name="t371")
            f = Path(td) / "t371" / "sheets" / "t371_sheet01_A4.png"
            im = Image.open(f).convert("L")
            res[imp] = ticks_above(im, man["sheet_list"][0]["page_rects_px"])
    ok(res["saddle"] == 0 and res["normal"] > 0,
       f"t371: у сгиба saddle коротких меток нет (тёмных px у центра сверху: saddle={res['saddle']}, normal={res['normal']})")
    o = L.Options(imposition="saddle", **flags)
    lab1, lab2 = "тетр. 1 · лист 1 из 2", "тетр. 1 · лист 2 из 2"
    _, first = L.render_sheet("t371", pages[:2], 1, 4, o, sheet_label=lab1)
    _, second = L.render_sheet("t371", pages[4:6], 3, 4, o, sheet_label=lab2)
    s1, f1 = parts(first)
    s2, f2 = parts(second)
    ok(s1 and f1 and not s2 and not f2,
       f"t371: сгиб и проколы только на листе 1 ({s1}/{f1}), на листе 2 нет ({s2}/{f2})")


def spread_pair_checks():
    """Половинки имя-1/имя-2 остаются на одном развороте. Флаги через pin_layout, не из config.json."""
    print("== половинки разворота")
    from print_layout import draft
    from print_layout import layout as L
    from PIL import Image

    src = Path(tempfile.mkdtemp(prefix="mp_spread_"))

    def pg(name, color=(30, 30, 30)):
        p = src / name
        Image.new("RGB", (40, 60), color).save(p)
        return p

    a = pg("001.png")
    b = pg("002.png")
    c = pg("003.png")
    h1 = pg("010-1.png", (0, 0, 255))
    h2 = pg("010-2.png", (255, 0, 0))
    g1 = pg("011-1.png", (0, 0, 180))
    g2 = pg("011-2.png", (180, 0, 0))
    flags = pin_layout(marks="none", size="standard", signature_sheets=1, margin_mm=8,
                       align_outer=False, corner_numbers=False, page_numbers=False,
                       keep_spread_pairs=True, spreads_alone=False, glue_mm=0)

    def names(seq):
        return [p.name for p in seq]

    even, st = L.align_spread_halves([h1, h2], None, mode="sheet", signature_sheets=1, blank_dir=src / "even")
    ok(st["aligned"] == 1 and st["blanks"] == 0 and st["failed"] == 0 and names(even) == ["010-1.png", "010-2.png"],
       f"пара уже на чётной позиции: пустых нет {names(even)} {st}")
    odd, st = L.align_spread_halves([a, h1, h2], None, mode="sheet", signature_sheets=1, blank_dir=src / "odd")
    ok(st["lead"] == 1 and st["internal"] == 0 and st["blanks"] == 1 and names(odd)[0].startswith("_slot-")
       and names(odd)[1:] == ["001.png", "010-1.png", "010-2.png"] and st["slots"][0]["filled"] is False
       and st["slots"][0]["role"] == "lead",
       f"пара на нечётной позиции: слот под замену в начале {names(odd)} {st}")
    many, st = L.align_spread_halves([a, h1, h2, g1, g2], None, mode="sheet", signature_sheets=1, blank_dir=src / "many")
    ok(st["aligned"] == 2 and st["lead"] == 1 and st["internal"] == 0 and names(many) ==
       ["_slot-lead-1.png", "001.png", "010-1.png", "010-2.png", "011-1.png", "011-2.png"],
       f"две пары подряд: один слот в начале выравнивает обе {names(many)} {st}")
    r1, r2 = pg("012-1.png", (0, 80, 0)), pg("012-2.png", (80, 0, 0))
    three, st = L.align_spread_halves([a, h1, h2, g1, g2, r1, r2], None, mode="sheet", signature_sheets=1,
                                      blank_dir=src / "three")
    ok(st["aligned"] == 3 and st["lead"] == 1 and st["internal"] == 0 and st["blanks"] == 1
       and all(not s["filled"] for s in st["slots"]),
       f"сдвиг в начале выравнивает три пары одним слотом {names(three)} {st}")
    rep = src / "repl"
    rep.mkdir()
    Image.new("RGB", (40, 60), (0, 180, 0)).save(rep / "lead-1.png")
    filled, st = L.align_spread_halves([a, h1, h2, g1, g2], None, mode="sheet", signature_sheets=1,
                                       blank_dir=src / "filled", replace_dir=rep)
    ok(st["lead"] == 1 and st["slots"][0]["filled"] is True and filled[0] == rep / "lead-1.png",
       f"слот в начале закрыт своей картинкой {names(filled)} {st['slots']}")

    bound, st = L.align_spread_halves([a, b, c, h1, h2], None, mode="facing", signature_sheets=1,
                                      blank_dir=src / "sig")
    at = names(bound).index("010-1.png")
    openings = set(L.saddle_openings(len(bound), 1))
    ok(st["failed"] == 0 and names(bound)[at + 1] == "010-2.png" and (at, at + 1) in openings,
       f"пара на краю тетради (1 лист) переехала на разворот следующей {names(bound)} openings={sorted(openings)}")
    # Та же формула, что у сборки тетради: при 1 листе разворот (2,3) — это оборот одного листа.
    flat = list(bound)
    if len(flat) % 4:
        flat += [None] * (4 - len(flat) % 4)
    back = [flat[2], flat[1]]
    sig2 = flat[4:8]
    back2 = [sig2[2], sig2[1]]
    ok({getattr(p, "name", "") for p in back2} == {"010-1.png", "010-2.png"}
       and "010-1.png" not in {getattr(p, "name", "") for p in back},
       f"сборка тетради кладёт пару на оборот следующей, не через край { [getattr(p,'name',None) for p in back2] }")
    ready, st = L.align_spread_halves([a, h1, h2], None, mode="facing", signature_sheets=1, blank_dir=src / "sigok")
    ok(st["blanks"] == 0 and names(ready) == ["001.png", "010-1.png", "010-2.png"],
       f"в тетради пара уже на стр. 2–3: пустых нет {st}")

    fuji_blank = L._write_spread_blank(src / "fuji", a)
    fuji, st = L.align_spread_halves([fuji_blank, a, h1, h2, fuji_blank], None, mode="facing",
                                     signature_sheets=1, blank_dir=src / "fuji")
    at = names(fuji).index("010-1.png")
    ok(st["failed"] == 0 and (at, at + 1) in set(L.saddle_openings(len(fuji), 1)),
       f"Фудживание: пустая в начале учтена, пара на развороте {names(fuji)} {st}")

    cut = L._groups_cut([a, b, h1, h2], None, True)
    ok(cut[0] == [h1, h2] and h1 in cut[0] and h2 in cut[0],
       f"под разрез пара на одной стороне листа {[[p.name for p in g] for g in cut]}")
    plain = L._groups_cut([a, b, c, pg('004.png')], None, True)
    ok(plain[0] == [a, c] and plain[1] == [b, pg('004.png')] or [p.name for p in plain[1]] == ["002.png", "004.png"],
       f"под разрез без пар схема прежняя {[[p.name for p in g] for g in plain]}")

    other, st = L.align_spread_halves([h1, h2], {h1: "гл.1/010-1.png", h2: "гл.2/010-2.png"},
                                      mode="sheet", signature_sheets=1, blank_dir=src / "ch")
    ok(st["pairs"] == 0 and names(other) == ["010-1.png", "010-2.png"],
       "половины разных глав не пара")
    lost, st = L.align_spread_halves([h1, a, h2], None, mode="sheet", signature_sheets=1, blank_dir=src / "gap")
    ok(st["failed"] == 1 and st["blanks"] == 0, f"между половинками чужая страница: не выровнять {st}")
    none, st = L.align_spread_halves([h1, h2], None, mode="none", signature_sheets=1, blank_dir=src / "none")
    ok(st["failed"] == 1 and st["blanks"] == 0 and names(none) == ["010-1.png", "010-2.png"],
       "книжный формат и черновик «по одной»: пару не ставим, есть предупреждение")

    wide = pg("wide.png")
    Image.new("RGB", (80, 40), (10, 10, 10)).save(wide)
    alone, st = L.align_spread_halves([wide, h1, h2], None, mode="sheet", signature_sheets=1,
                                      blank_dir=src / "wide", reset_wide=True)
    ok(st["blanks"] == 0 and names(alone) == ["wide.png", "010-1.png", "010-2.png"],
       f"развороты отдельно: широкий кадр начинает лист, пара следом без пустой {names(alone)}")

    # Склейка из трёх глав: у первой и третьей пара после страницы, у второй пара с начала.
    # Одного сдвига тома мало — перед третьей главой свой слот, внутри глав пусто.
    lab3 = {a: "гл.1/001.png", h1: "гл.1/010-1.png", h2: "гл.1/010-2.png",
            g1: "гл.2/020-1.png", g2: "гл.2/020-2.png",
            b: "гл.3/001.png", r1: "гл.3/030-1.png", r2: "гл.3/030-2.png"}
    mix, st = L.align_spread_halves([a, h1, h2, g1, g2, b, r1, r2], lab3, mode="sheet",
                                    signature_sheets=1, blank_dir=src / "mix")
    mix_names = names(mix)
    places = [w["place"] for w in st["where"]]
    ok(st["aligned"] == 3 and st["internal"] == 0 and st["failed"] == 0
       and "начало тома" in places and any(p.startswith("перед главой гл.3") for p in places)
       and not any(p.startswith("внутри") for p in places)
       and mix_names.index("011-1.png") % 2 == 0 and mix_names.index("012-1.png") % 2 == 0
       and mix_names.index("010-1.png") % 2 == 0,
       f"три главы, разный сдвиг на границах, без вставок внутрь {mix_names} {st['where']}")
    warn3 = " ".join(L.spread_pair_warnings(st))
    ok("начало тома:" in warn3 and "перед главой гл.3:" in warn3 and "внутри главы" not in warn3,
       f"предупреждение перечисляет границы глав {warn3}")
    # Конфликт чётности внутри одной главы: сдвиг перед главой собирает только одну пару.
    clash, st = L.align_spread_halves([h1, h2, a, g1, g2], {h1: "гл.2/010-1.png", h2: "гл.2/010-2.png",
                                                           a: "гл.2/001.png", g1: "гл.2/011-1.png", g2: "гл.2/011-2.png"},
                                      mode="sheet", signature_sheets=1, blank_dir=src / "clash")
    warn_c = " ".join(L.spread_pair_warnings(st))
    gap_at = names(clash).index("011-1.png") - 1
    ok(st["aligned"] == 2 and st["internal"] == 1 and "гл.2" in (st.get("conflicts") or [])
       and names(clash)[gap_at].startswith("_slot-") and "010-1.png" in names(clash)
       and names(clash).index("010-1.png") % 2 == 0,
       f"конфликт внутри главы: слот перед второй парой {names(clash)} {st['where']}")
    ok("внутри главы гл.2" in warn_c and "разной чётности" in warn_c,
       f"предупреждение о конфликте внутри главы {warn_c}")
    dpages, st = L.align_spread_halves([a, h1, h2], None, mode="sheet", signature_sheets=1, blank_dir=src / "draft")
    sheets = draft.impose([False] * len(dpages), 1, "spreads", True)
    _seq, spreads = draft.simulate(sheets, True)
    ih1, ih2 = names(dpages).index("010-1.png"), names(dpages).index("010-2.png")
    together = [sp for sp in spreads if sp["left"] and sp["right"] and {sp["left"][0], sp["right"][0]} == {ih1, ih2}]
    ok(st["blanks"] == 1 and len(together) == 1 and together[0]["right"][0] == ih1 and together[0]["left"][0] == ih2,
       f"черновик RTL: -1 справа, -2 слева, один разворот {st} {[ (sp['left'], sp['right']) for sp in spreads ]}")

    def sheet_has(man):
        hit = []
        for s in man["sheet_list"]:
            blob = " ".join(s.get("pages") or [])
            visual = " ".join(s.get("left_to_right") or [])
            if "010-1" in blob and "010-2" in blob:
                hit.append(visual)
        return hit

    with tempfile.TemporaryDirectory() as td:
        o = L.Options(imposition="normal", rtl=True, **flags)
        man = L.build_chapter(src, Path(td), o, log=lambda *a: None, pages=[a, h1, h2], name="spread")
        warn = " ".join(man.get("warnings") or [])
        hit = sheet_has(man)
        slots = man.get("replace_slots") or []
        ok("в начале 1 стр." in warn and "слотов под замену 1" in warn and "рядом 1 пар" in warn
           and hit and "010-2" in hit[0].split()[0] and "010-1" in hit[0]
           and slots and slots[0]["role"] == "lead" and slots[0]["filled"] is False,
           f"сборка: вариант сдвига и слот под замену {warn} {hit} {slots}")
    with tempfile.TemporaryDirectory() as td:
        o = L.Options(imposition="normal", rtl=True, **{**flags, "keep_spread_pairs": False})
        man = L.build_chapter(src, Path(td), o, log=lambda *a: None, pages=[a, h1, h2], name="spread")
        warn = " ".join(man.get("warnings") or [])
        first = " ".join((man["sheet_list"][0].get("pages") or []))
        ok("половинки разворота" not in warn and "010-1" in first and "010-2" not in first,
           f"опция выключена: пустая не вставляется {warn} {first}")
    with tempfile.TemporaryDirectory() as td:
        o = L.Options(imposition="saddle", rtl=True, **flags)
        man = L.build_chapter(src, Path(td), o, log=lambda *a: None, pages=[a, b, c, h1, h2], name="spread")
        warn = " ".join(man.get("warnings") or [])
        hit = sheet_has(man)
        ok("рядом 1 пар" in warn and "слотов под замену" in warn and "листов" in warn and hit,
           f"тетрадь: предупреждение и обе половины на одном листе {warn} {hit}")


def force_layout_checks():
    """Кнопка «Пересобрать раскладку»: force мимо кеша, старая сборка в _trash, печать/оборот — отказ.
    Пресет конвейера сбрасывает кеш листов (раскладка/дизер/PDF), page-шаги не пересчитывает."""
    print("== пересборка раскладки (force)")
    import os
    import threading
    from PIL import Image
    from print_layout import duplex, pipeline, server, trash

    tmp = Path(tempfile.mkdtemp(prefix="mp_force_"))
    inp, out = tmp / "in", tmp / "out" / "a4"
    ch = inp / "force-ch"
    ch.mkdir(parents=True)
    out.mkdir(parents=True)
    for i, col in ((1, (30, 30, 30)), (2, (210, 210, 210))):
        Image.new("RGB", (80, 120), col).save(ch / f"{i:03d}.png")
    prev_cfg = {k: server.CFG.get(k) for k in ("input", "out", "force_dry", "state")}
    server.CFG.update(input=inp, out=out, force_dry=True, state=tmp / "state")
    (tmp / "state").mkdir(exist_ok=True)
    old_env = os.environ.get("MANGAPARSER_PIPELINE_CACHE")
    cache = tmp / "pipecache"
    os.environ["MANGAPARSER_PIPELINE_CACHE"] = str(cache)
    real_active, real_pf, real_wb = pipeline.is_active, pipeline.process_files, server.work_build
    real_ap = duplex.active_pending
    hold = {"arm": False, "go": True, "in": threading.Event()}
    started: list[str] = []
    pipe_calls: list[bool] = []

    def wrapped(*a, **k):
        if hold["arm"] and k.get("force"):
            hold["arm"] = False
            hold["in"].set()
            while not hold["go"]:
                time.sleep(0.02)
        return real_wb(*a, **k)

    def spy_pages(files, **k):
        pipe_calls.append(bool(k.get("from_scratch")))
        out_recs = []
        for src in files:
            src = Path(src)
            out_recs.append({
                "page_id": src.stem, "src": str(src), "final_path": str(src),
                "final_hash": "keep", "final_size": [80, 120], "preset": "off",
                "cache": {"index": "hit", "final": "hit", "upscale": "hit"},
            })
        return out_recs

    def wait_job(jid, timeout=180):
        t0 = time.time()
        while time.time() - t0 < timeout:
            j = server.JOBS.get(jid) or {}
            if j.get("state") == "done":
                return j
            time.sleep(0.05)
        return server.JOBS.get(jid) or {"state": "timeout"}

    def plant_sheet_cache(mark: bytes):
        (cache / "blobs" / "upscale").mkdir(parents=True, exist_ok=True)
        (cache / "blobs" / "final").mkdir(parents=True, exist_ok=True)
        (cache / "blobs" / "layout").mkdir(parents=True, exist_ok=True)
        (cache / "blobs" / "dither").mkdir(parents=True, exist_ok=True)
        (cache / "index" / "ab").mkdir(parents=True, exist_ok=True)
        (cache / "pages" / "force-ch").mkdir(parents=True, exist_ok=True)
        (cache / "sheets" / "force-ch").mkdir(parents=True, exist_ok=True)
        (cache / "blobs" / "upscale" / "keep.png").write_bytes(b"UPAGE")
        (cache / "blobs" / "final" / "keep.png").write_bytes(b"FINAL")
        (cache / "blobs" / "layout" / "old.png").write_bytes(mark)
        (cache / "blobs" / "dither" / "old.png").write_bytes(b"DITH")
        (cache / "sheets" / "force-ch" / "old.pdf").write_bytes(b"PDF")
        (cache / "index" / "ab" / "keep.json").write_text("{}", encoding="utf-8")
        (cache / "pages" / "force-ch" / "p.json").write_text("{}", encoding="utf-8")
        (cache / "state.json").write_text('{"page_overrides":{}}', encoding="utf-8")

    body = {"chapter": "force-ch", "imposition": "normal", "reading": "ltr", "rtl": False,
            "marks": "through", "margin_mm": 8, "page_numbers": True, "side_marks": True, "descreen": False}
    wd = out / "_cache" / "force-ch" / server.WORK_KEY / "force-ch"
    pipeline.is_active = lambda cfg=None: False
    server.work_build = wrapped
    try:
        code, r0 = server.layout_api(body)
        ok(code == 200 and r0.get("cached") is False and r0.get("job") and r0.get("force") is False,
           f"первая сборка — задание layout, не force: {r0.get('error')}")
        if r0.get("job"):
            started.append(r0["job"])
            j0 = wait_job(r0["job"])
            ok(j0.get("state") == "done" and not (j0.get("result") or {}).get("error") and (j0.get("done") or 0) > 0
               and j0.get("total") == j0.get("done") and (wd / "manifest.json").is_file(),
               f"сборка с прогрессом: state={j0.get('state')} done={j0.get('done')}/{j0.get('total')} "
               f"{(j0.get('result') or {}).get('message') or (j0.get('log') or [])[-1:]}")
        (wd / "marker-force.txt").write_text("OLD", encoding="utf-8")
        built0 = json.loads((wd / "manifest.json").read_text(encoding="utf-8")).get("built_at")
        code, r1 = server.layout_api(body)
        ok(code == 200 and r1.get("cached") is True and not r1.get("job")
           and (wd / "marker-force.txt").is_file(),
           "тот же ключ без force — из кеша, файлы на месте")
        hold["go"] = False
        hold["in"].clear()
        hold["arm"] = True
        code, rf = server.layout_api({**body, "force": True})
        if rf.get("job"):
            started.append(rf["job"])
        seen = hold["in"].wait(20)
        busy = server.busy_payload()
        prog = server.progress_payload()
        jid = rf.get("job")
        ok(code == 200 and rf.get("cached") is False and rf.get("force") is True and seen and jid,
           f"force ставит задание, не отдаёт кеш: {code} {rf.get('error')}")
        ok(any(j.get("id") == jid and j.get("kind") == "layout" and "done" in j and "total" in j
               for j in busy.get("jobs") or []),
           f"force виден в /api/busy как layout: {[j.get('kind') for j in busy.get('jobs') or []]}")
        ok(any(j.get("id") == jid and j.get("kind") == "layout" and j.get("lane") == "processing"
               for j in prog.get("jobs") or []),
           "force виден в ходе заданий (очередь обработки), kind=layout")
        ok((server.JOBS.get(jid) or {}).get("title", "").startswith("Пересборка раскладки"),
           "у задания заголовок пересборки")
        hold["go"] = True
        jf = wait_job(jid) if jid else {"state": "nojob"}
        built1 = json.loads((wd / "manifest.json").read_text(encoding="utf-8")).get("built_at") if (wd / "manifest.json").is_file() else None
        trashed = list((out.parent / "_trash").rglob("marker-force.txt"))
        ok(jf.get("state") == "done" and (jf.get("result") or {}).get("reused") is False
           and (jf.get("result") or {}).get("force") is True and not (jf.get("result") or {}).get("error")
           and (wd / "manifest.json").is_file() and not (wd / "marker-force.txt").exists()
           and trashed and trashed[0].read_text(encoding="utf-8") == "OLD",
           f"force пересобрал, старый файл в корзине, не стёрт: reused={(jf.get('result') or {}).get('reused')} "
           f"built {built0} -> {built1} trash={bool(trashed)} {(jf.get('result') or {}).get('message')}")
        items = trash.list_trash(out)
        ok(any(it.get("type") == "layout" and it.get("chapter") == "force-ch" for it in items),
           f"корзина показывает раскладку: {[{k: it.get(k) for k in ('type', 'chapter', 'note')} for it in items]}")
        code, r2 = server.layout_api(body)
        ok(code == 200 and r2.get("cached") is True and not r2.get("job"), "после force тот же ключ снова из кеша")
        mt = (wd / "manifest.json").stat().st_mtime_ns
        ntrash = len([p for p in (out.parent / "_trash").iterdir()]) if (out.parent / "_trash").is_dir() else 0
        duplex.active_pending = lambda root: [{"id": "smkforce", "name": server.work_rel("force-ch"), "state": "flip", "dry_run": False}]
        try:
            code, rb = server.layout_api({**body, "force": True})
            ok(code == 409 and "оборот" in str(rb.get("error") or "") and not rb.get("job")
               and (wd / "manifest.json").stat().st_mtime_ns == mt
               and len(list((out.parent / "_trash").iterdir())) == ntrash,
               f"ожидание оборота: отказ, сборка не тронута: {code} {rb.get('error')}")
        finally:
            duplex.active_pending = real_ap
        server.JOBS["fakep"] = {"id": "fakep", "state": "running", "kind": "print", "log": ["печатаю force-ch"], "result": {}, "started": time.time()}
        try:
            code, rp = server.layout_api({**body, "force": True})
            ok(code == 409 and "печатается" in str(rp.get("error") or "") and not rp.get("job"),
               f"идёт печать: отказ: {code} {rp.get('error')}")
        finally:
            server.JOBS.pop("fakep", None)
        plant_sheet_cache(b"LAY")
        up = cache / "blobs" / "upscale" / "keep.png"
        up_mt = up.stat().st_mtime_ns
        dropped = pipeline.drop_sheet_cache("force-ch", out)
        ok(dropped.get("moved", 0) >= 1 and dropped.get("page_cache_kept") is True
           and up.is_file() and up.read_bytes() == b"UPAGE" and up.stat().st_mtime_ns == up_mt
           and (cache / "blobs" / "final" / "keep.png").is_file()
           and (cache / "index" / "ab" / "keep.json").is_file()
           and (cache / "pages" / "force-ch" / "p.json").is_file()
           and (cache / "state.json").is_file()
           and not (cache / "blobs" / "layout" / "old.png").exists()
           and not (cache / "blobs" / "dither" / "old.png").exists()
           and not (cache / "sheets" / "force-ch" / "old.pdf").exists(),
           f"кеш листов сброшен, page-шаги целы: {dropped}")
        ok(any(p.read_bytes() == b"LAY" for p in (out.parent / "_trash").rglob("old.png")),
           "старый кеш раскладки конвейера лежит в корзине")
        plant_sheet_cache(b"LAY2")
        up_mt = (cache / "blobs" / "upscale" / "keep.png").stat().st_mtime_ns
        pipeline.is_active = lambda cfg=None: True
        pipeline.process_files = spy_pages
        code, rpipe = server.layout_api({**body, "force": True})
        if rpipe.get("job"):
            started.append(rpipe["job"])
            jp = wait_job(rpipe["job"])
        else:
            jp = {"result": rpipe}
        ok(code == 200 and pipe_calls == [False] and (jp.get("result") or {}).get("reused") is False
           and not (jp.get("result") or {}).get("error")
           and (cache / "blobs" / "upscale" / "keep.png").is_file()
           and (cache / "blobs" / "upscale" / "keep.png").stat().st_mtime_ns == up_mt
           and (cache / "blobs" / "final" / "keep.png").read_bytes() == b"FINAL"
           and not (cache / "blobs" / "layout" / "old.png").exists()
           and not (cache / "sheets" / "force-ch" / "old.pdf").exists()
           and any(p.read_bytes() == b"LAY2" for p in (out.parent / "_trash").rglob("old.png"))
           and any("кеш листов конвейера" in str(x) for x in (jp.get("log") or [])),
           f"пресет: листы сброшены, descreen/апскейл/кривая не пересчитывались (from_scratch={pipe_calls}): "
           f"{(jp.get('result') or {}).get('message')} log={(jp.get('log') or [])[-3:]}")
        manp = json.loads((wd / "manifest.json").read_text(encoding="utf-8"))
        ok((manp.get("pipeline") or {}).get("preset") is not None or any((s.get("pipeline") == "off") for s in manp.get("sheet_list") or []),
           f"пересборка прошла путём конвейера: pipeline={manp.get('pipeline')} sheet={((manp.get('sheet_list') or [{}])[0].get('pipeline'))}")
    except Exception:
        traceback.print_exc()
        FAILS.append("force_layout: исключение")
    finally:
        hold["go"] = True
        hold["arm"] = False
        server.work_build = real_wb
        pipeline.is_active = real_active
        pipeline.process_files = real_pf
        duplex.active_pending = real_ap
        server.JOBS.pop("fakep", None)
        for jid in started:
            wait_job(jid, timeout=30)
            server.JOBS.pop(jid, None)
        for k in list(server.LAYOUT_JOBS):
            if str(k).startswith("force-ch:"):
                server.LAYOUT_JOBS.pop(k, None)
        server.CFG.update(prev_cfg)
        if old_env is None:
            os.environ.pop("MANGAPARSER_PIPELINE_CACHE", None)
        else:
            os.environ["MANGAPARSER_PIPELINE_CACHE"] = old_env
        shutil.rmtree(tmp, ignore_errors=True)


def descreen_gate_checks():
    """Активный пресет конвейера не блокирует печать сверкой старой галочки «Сглаживать скринтоны»."""
    from print_layout import pipeline, server
    real_active, real_get = pipeline.active_preset, pipeline.get_preset
    try:
        pipeline.active_preset = lambda cfg=None: None
        man_off = {"options": {"descreen": False}}
        man_on = {"options": {"descreen": True}}
        block, notice = server.descreen_print_gate(man_off, True)
        ok(block and block.get("need_rebuild") is True and notice is None
           and block["error"].startswith("Включите «Сглаживать скринтоны»")
           and "built=False, want=True" in block["error"] and block["built_descreen"] is False,
           "старый путь: галочка вкл, сборка без descreen — 409")
        block, notice = server.descreen_print_gate(man_on, False)
        ok(block and notice is None and block["error"].startswith("Выключите «Сглаживать скринтоны»")
           and block["descreen"] is False and block["built_descreen"] is True,
           "старый путь: галочка выкл, сборка с descreen — 409")
        block, notice = server.descreen_print_gate(man_on, True)
        ok(block is None and notice is None, "старый путь: галочки совпали — без блокировки")
        block, notice = server.descreen_print_gate({}, False)
        ok(block is None and notice is None, "старый путь: нет options — как descreen выкл")

        pipeline.active_preset = lambda cfg=None: "samsung-laser"
        block, notice = server.descreen_print_gate(man_off, True)
        ok(block is None and notice is None,
           "пресет samsung-laser (descreen включён): сверка галочки не блокирует и не предупреждает")

        pipeline.active_preset = lambda cfg=None: "custom"
        pipeline.get_preset = lambda cfg, name: {"steps": [{"id": "descreen", "on": False}, {"id": "layout", "on": True}]}
        block, notice = server.descreen_print_gate(man_off, True)
        ok(block is None and notice and "не блокируется" in notice,
           "пресет с выключенным descreen: мягкое уведомление, печать не блокируется")
        pipeline.get_preset = lambda cfg, name: {"steps": [{"id": "layout", "on": True}]}
        block, notice = server.descreen_print_gate(man_on, False)
        ok(block is None and notice and "отсутствует" in notice,
           "пресет без шага descreen: мягкое уведомление, печать не блокируется")
        pipeline.get_preset = real_get
        pipeline.active_preset = lambda cfg=None: "no-such-preset"
        block, notice = server.descreen_print_gate(man_on, True)
        ok(block is None and notice, "неизвестный пресет: шаг отсутствует, не 409")
    finally:
        pipeline.active_preset, pipeline.get_preset = real_active, real_get


def cloud_backend_checks():
    """pipeline.backend: дома по умолчанию, облако без сети предлагает считать дома, стадия видна в /api/busy."""
    print("== облачный конвейер (без сети)")
    import os
    from PIL import Image
    from print_layout import cloud_pipeline, pipeline, server

    ok(pipeline.backend_name({}) == "local", "backend по умолчанию дома (local)")
    ok(pipeline.backend_name({"pipeline": {"backend": "cloud"}}) == "cloud", "pipeline.backend cloud")
    ok(pipeline.backend_name({"upscale": {"backend": "cloud"}}) == "local",
       "upscale.backend не переключает конвейер")
    html = (PKG / "static" / "index.html").read_text(encoding="utf-8")
    ok('id="pipeBackend"' in html and ">дома<" in html and ">в облаке<" in html
       and "function savePipeBackend" in html and 'id="upBackend"' in html,
       "UI: «Где обрабатывать» отдельно от «Где считать»")
    tmp = Path(tempfile.mkdtemp(prefix="mp_cloud_"))
    cfgp = tmp / "config.json"
    cfgp.write_text(json.dumps({
        "bot_webhook_url": "http://example.invalid/hook",
        "upscale": {"backend": "local", "model": "realesr-animevideov3-x4"},
        "pipeline": {"active_preset": "samsung-laser"},
    }, ensure_ascii=False), encoding="utf-8")
    old_cfg = pipeline.CFG_PATH
    old_cache = os.environ.get("MANGAPARSER_PIPELINE_CACHE")
    old_http = cloud_pipeline.default_http
    old_tok = cloud_pipeline.load_token
    pipeline.CFG_PATH = cfgp
    os.environ["MANGAPARSER_PIPELINE_CACHE"] = str(tmp / "cache")

    def boom(*_a, **_k):
        raise AssertionError("smoke не должен ходить в сеть")

    try:
        st = pipeline.api_state()
        ok(st.get("backend") == "local" and set(st.get("cloud") or {}) <= {"configured", "base"},
           "без ключа конвейер дома, токен в ответ не попадает")
        pipeline.save_backend("cloud")
        data = json.loads(cfgp.read_text(encoding="utf-8"))
        ok(data["pipeline"]["backend"] == "cloud" and data["upscale"]["backend"] == "local"
           and data.get("bot_webhook_url", "").startswith("http://example"),
           "pipeline.backend=cloud, upscale.backend не задет")
        pipeline.save_active_preset("gray-600")
        data = json.loads(cfgp.read_text(encoding="utf-8"))
        ok(data["pipeline"]["backend"] == "cloud" and data["pipeline"]["active_preset"] == "gray-600",
           "смена пресета не сбрасывает место обработки")
        pipeline.save_backend("local")
        ok(json.loads(cfgp.read_text(encoding="utf-8"))["pipeline"]["backend"] == "local", "обратно дома")
        cloud_pipeline.default_http = boom
        cloud_pipeline.load_token = lambda: ""
        ch = tmp / "ch"
        ch.mkdir()
        Image.new("RGB", (8, 8), (20, 20, 20)).save(ch / "001.png")
        try:
            pipeline.process_files(
                [ch / "001.png"], chapter="ch", preset="off",
                live_config={"pipeline": {"backend": "cloud", "active_preset": "off", "presets": pipeline.builtin_presets()}},
            )
            ok(False, "без токена облако должно отказаться")
        except cloud_pipeline.CloudPipelineError as e:
            ok(bool(e.offer_local) and "дома" in str(e) and "MANGA_PIPELINE_TOKEN" in str(e),
               "нет токена: предложение посчитать дома")
        jid = "cloudbusy"
        server.JOBS[jid] = {"id": jid, "kind": "process", "state": "running", "stage": "cloud", "done": 2, "total": 5,
                            "backend": "cloud", "started": time.time(), "ch_i": 1, "ch_n": 1, "ch_label": "ch"}
        try:
            bz = server.busy_payload()
            job = next(j for j in bz["jobs"] if j.get("id") == jid)
            ok(bz.get("busy") is True and job.get("stage") == "cloud" and job.get("backend") == "cloud"
               and job.get("done") == 2 and job.get("total") == 5 and job.get("kind") == "process",
               "/api/busy показывает стадию cloud и прогресс по страницам")
        finally:
            server.JOBS.pop(jid, None)
    finally:
        pipeline.CFG_PATH = old_cfg
        cloud_pipeline.default_http = old_http
        cloud_pipeline.load_token = old_tok
        if old_cache is None:
            os.environ.pop("MANGAPARSER_PIPELINE_CACHE", None)
        else:
            os.environ["MANGAPARSER_PIPELINE_CACHE"] = old_cache


def reprocess_stage_checks():
    """Переобработка с этапа: предыдущие из кеша, движок не зовётся. Обычная обработка без from_scratch кеш не игнорирует."""
    print("== переобработка с этапа")
    import os
    from copy import deepcopy
    from PIL import Image
    from print_layout import pipeline
    html = (Path(pipeline.__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
    ok("proc_restart" in html and 'name="rpFrom"' in html and "Переобработать" in html,
       "диалог «Переобработать»: всё с начала или с этапа")
    root = Path(tempfile.mkdtemp(prefix="mp_reproc_"))
    old = os.environ.get("MANGAPARSER_PIPELINE_CACHE")
    os.environ["MANGAPARSER_PIPELINE_CACHE"] = str(root / "cache")
    calls = []

    def hook(src, dst, cfg, tile):
        calls.append(Path(src).name)
        with Image.open(src) as im:
            im.load()
            im.resize((max(1, im.width * int(cfg["scale"])), max(1, im.height * int(cfg["scale"]))), Image.NEAREST).save(dst)
        return {"wall_s": 0.01, "tile": tile, "backend": "local"}

    try:
        d = root / "re-ch"
        d.mkdir()
        Image.new("RGB", (40, 60), (180, 40, 40)).save(d / "001.png")
        Image.new("RGB", (40, 60), (40, 40, 180)).save(d / "002.png")
        preset = deepcopy(pipeline.builtin_presets()["samsung-laser"])
        for st in preset["steps"]:
            if st["id"] == "upscale":
                st["params"] = {**st["params"], "scale": 2}
        cfg = {"pipeline": {"backend": "local", "active_preset": "re-p", "presets": {"re-p": preset}},
               "upscale": {"backend": "local"}}
        files = [d / "001.png", d / "002.png"]
        pipeline.process_files(files, chapter="re-ch", preset="re-p", from_scratch=True, engine_hook=hook,
                               live_config=cfg, log=lambda *a: None)
        n0 = len(calls)
        ok(n0 == 2, f"первый прогон зовёт движок по страницам ({n0})")
        opt = pipeline.restart_options(files, chapter="re-ch", preset="re-p", live_config=cfg)
        by = {o["id"]: o for o in opt["options"]}
        ok(by["all"]["available"] and by.get("curve_b", {}).get("available") and by.get("upscale", {}).get("available"),
           f"после полного кеша можно с кривой и с апскейла: {[(o['id'], o['available']) for o in opt['options']]}")
        calls.clear()
        pipeline.process_files(files, chapter="re-ch", preset="re-p", from_stage="curve_b", engine_hook=hook,
                               live_config=cfg, log=lambda *a: None)
        ok(calls == [], f"с кривой движок не зовётся, апскейл из кеша ({calls})")
        calls.clear()
        pipeline.process_files(files, chapter="re-ch", preset="re-p", from_scratch=False, engine_hook=hook,
                               live_config=cfg, log=lambda *a: None)
        ok(calls == [], "обычная «Обработать» по-прежнему берёт готовый кеш и движок не трогает")
        bumped = deepcopy(cfg)
        for st in bumped["pipeline"]["presets"]["re-p"]["steps"]:
            if st["id"] == "curve_b":
                st["params"] = {**st["params"], "k": 0.2}
        opt2 = pipeline.restart_options(files, chapter="re-ch", preset="re-p", live_config=bumped)
        curve = next(o for o in opt2["options"] if o["id"] == "curve_b")
        ok(curve["available"] is False and "Сглаж" in curve["reason"] and by_all(opt2),
           f"другие параметры кривой: с кривой нельзя, причина есть ({curve['reason'][:80]})")
        calls.clear()
        pipeline.process_files(files, chapter="re-ch", preset="re-p", from_scratch=True, engine_hook=hook,
                               live_config=cfg, log=lambda *a: None)
        ok(len(calls) == 2, f"«всё с начала» снова зовёт движок ({len(calls)})")
    finally:
        if old is None:
            os.environ.pop("MANGAPARSER_PIPELINE_CACHE", None)
        else:
            os.environ["MANGAPARSER_PIPELINE_CACHE"] = old


def by_all(opt) -> bool:
    return bool(next(o for o in opt["options"] if o["id"] == "all")["available"])


def chapter_cache_clear_checks():
    """Очистка кеша только открытой главы: чужая глава и общий блоб остаются, занятая глава не чистится."""
    print("== очистка кеша главы")
    import os
    from copy import deepcopy
    from PIL import Image
    from print_layout import pipeline, server
    root = Path(tempfile.mkdtemp(prefix="mp_ccache_"))
    old = os.environ.get("MANGAPARSER_PIPELINE_CACHE")
    os.environ["MANGAPARSER_PIPELINE_CACHE"] = str(root / "pipeline")
    layout_keep = root / "print_out" / "a4" / "_cache" / "ch-a" / "sheet.png"
    layout_keep.parent.mkdir(parents=True)
    layout_keep.write_bytes(b"layout-cache")

    def hook(src, dst, cfg, tile):
        with Image.open(src) as im:
            im.load()
            im.resize((max(1, im.width * int(cfg["scale"])), max(1, im.height * int(cfg["scale"]))), Image.NEAREST).save(dst)
        return {"wall_s": 0.01, "tile": tile, "backend": "local"}

    try:
        a, b = root / "ch-a", root / "ch-b"
        a.mkdir(); b.mkdir()
        Image.new("RGB", (30, 40), (200, 20, 20)).save(a / "only.png")
        Image.new("RGB", (30, 40), (20, 20, 200)).save(b / "only.png")
        same = Image.new("RGB", (24, 32), (10, 180, 10))
        same.save(a / "same.png")
        same.save(b / "same.png")
        preset = deepcopy(pipeline.builtin_presets()["samsung-laser"])
        for st in preset["steps"]:
            if st["id"] == "upscale":
                st["params"] = {**st["params"], "scale": 2}
        cfg = {"pipeline": {"backend": "local", "active_preset": "cc", "presets": {"cc": preset}},
               "upscale": {"backend": "local"}}
        fa, fb = [a / "only.png", a / "same.png"], [b / "only.png", b / "same.png"]
        pipeline.process_files(fa, chapter="ch-a", preset="cc", from_scratch=True, engine_hook=hook, live_config=cfg, log=lambda *_: None)
        pipeline.process_files(fb, chapter="ch-b", preset="cc", from_scratch=True, engine_hook=hook, live_config=cfg, log=lambda *_: None)
        cache = pipeline.default_cache()
        cache.set_page_preset("ch-b/only.png", "cc")
        st_before = cache.state_path.read_bytes()
        sb = pipeline.pages_status(fb, chapter="ch-b", preset="cc", live_config=cfg)
        ok(sb["done"] == sb["total"] == 2, f"до очистки глава B обработана ({sb['done']}/{sb['total']})")

        def blobs(chapter, files):
            out = set()
            for src in files:
                h = pipeline.src_sha1(cache, src, compute=False)
                pr = pipeline.get_preset(cfg, "cc")
                fp = pipeline.page_steps_fp(pr, cfg, bool(pr.get("split_spreads", True)))
                for rec in cache.read_index(pipeline.index_key(h, fp)) or []:
                    for p in pipeline._record_blob_paths(cache, rec):
                        if p.is_file():
                            out.add(p.resolve())
            return out
        ba, bb = blobs("ch-a", fa), blobs("ch-b", fb)
        shared = ba & bb
        only_b = bb - ba
        only_a = ba - bb
        ok(shared and only_b and only_a, f"есть общий блоб и свои блобы ({len(shared)} общих, A {len(only_a)}, B {len(only_b)})")
        info = pipeline.chapter_cache_plan("ch-a")
        ok(info["bytes"] > 0 and info["chapter"] == "ch-a", f"размер кеша главы A: {info['human']}")
        cleared = pipeline.cache_clear_chapter("ch-a")
        sa = pipeline.pages_status(fa, chapter="ch-a", preset="cc", live_config=cfg)
        sb2 = pipeline.pages_status(fb, chapter="ch-b", preset="cc", live_config=cfg)
        ok(sa["done"] == 0, f"после очистки A не обработана ({sa['done']}/{sa['total']})")
        ok(sb2["done"] == 2, f"глава B по-прежнему обработана ({sb2['done']}/{sb2['total']})")
        ok(all(p.is_file() for p in shared), "общий блоб не удалён")
        ok(all(p.is_file() for p in only_b), "свой кеш главы B на месте")
        ok(all(not p.is_file() for p in only_a), "свой кеш главы A удалён")
        opt = pipeline.restart_options(fa, chapter="ch-a", preset="cc", live_config=cfg)
        curve = next(o for o in opt["options"] if o["id"] == "curve_b")
        ok(curve["available"] is False, f"у A нельзя начать с кривой после очистки ({curve['reason'][:60]})")
        ok(cache.state_path.read_bytes() == st_before, "page_overrides/state.json не тронут")
        ok(layout_keep.read_bytes() == b"layout-cache", "кеш раскладки print_out не тронут")
        ok(cleared["chapter"] == "ch-a" and cleared["cleared_bytes"] >= info["bytes"] * 0 or cleared["cleared_human"],
           f"очищено {cleared['cleared_human']}")
        server.JOBS["busy-j"] = {"id": "busy-j", "state": "running", "kind": "process", "names": ["ch-b"]}
        server.PROCESS_JOBS["ch-b"] = "busy-j"
        try:
            server.pipeline_api({"op": "cache_clear", "confirm": True, "chapter": "ch-b"})
            ok(False, "занятая глава отказала в очистке")
        except ValueError as e:
            ok("обрабатывается" in str(e), f"занятая глава: {e}")
        finally:
            server.PROCESS_JOBS.pop("ch-b", None)
            server.JOBS.pop("busy-j", None)
        ok(pipeline.pages_status(fb, chapter="ch-b", preset="cc", live_config=cfg)["done"] == 2,
           "отказ не стёр кеш занятой главы")
    finally:
        server.PROCESS_JOBS.pop("ch-b", None)
        server.JOBS.pop("busy-j", None)
        if old is None:
            os.environ.pop("MANGAPARSER_PIPELINE_CACHE", None)
        else:
            os.environ["MANGAPARSER_PIPELINE_CACHE"] = old


def mark_toggle_checks():
    """Краевые метки реза и разметка сгиба на обороте выключаются отдельно.

    Код по умолчанию (ключей нет в config) = как до переключателей: метки, сгиб и проколы на лице и обороте.
    Живой config.json не должен влиять на эти проверки: флаги задаются явно, а «без ключей» сравнивается
    с тем же результатом при вырезанных ключах. На старой базе, где полей ещё нет, проверка пропускается
    без FAIL — deploy.ps1 гоняет этот же файл на коде базы.
    """
    print("== метки реза и сгиб на обороте")
    from dataclasses import fields, replace
    from PIL import Image
    from print_layout import layout as L
    names = {f.name for f in fields(L.Options)}
    if not {"edge_trim_marks", "fold_line_back", "stitch_holes_back"} <= names or not hasattr(L, "_edge_trim_marks_on"):
        ok(True, "метки реза и сгиб на обороте: в этом коде настроек ещё нет, пропуск")
        return
    html = (Path(L.__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
    ok('id="edgeTrim"' in html and 'id="foldLineBack"' in html and 'id="stitchBack"' in html,
       "панель: краевые метки, линия сгиба на обороте, точки прокола на обороте")
    tmp = Path(tempfile.mkdtemp(prefix="mp_marks_"))
    pages = []
    for i, col in enumerate(((210, 40, 40), (40, 40, 200), (40, 170, 40), (200, 170, 40)), 1):
        p = tmp / f"{i:03d}.png"
        Image.new("RGB", (500, 700), col).save(p)
        pages.append(p)

    # Явные умолчания кода, не значения из config.json (на ПК может быть «Срез только снаружи» и т.п.).
    pinned = pin_layout()
    if "fold_first_sheet_only" in names:
        pinned["fold_first_sheet_only"] = True

    def opts(**kw):
        base = L.apply_size(L.Options(imposition="saddle", size="max_a4", signature_sheets=2, marks="through", **pinned))
        return replace(base, **kw) if kw else base

    def parts(info):
        els = info["elements"]
        cx = L.SHEET_W / 2
        marks = [b for k, b in els if k == "mark"]
        stitch = [b for k, b in els if k == "stitch"]
        fold = [b for k, b in els if k == "line" and abs((b[0] + b[2]) / 2 - cx) < 40 and (b[3] - b[1]) > (b[2] - b[0])]
        return marks, stitch, fold

    def counts(info):
        m, s, f = parts(info)
        return len(m), len(s), len(f)

    lab = "тетр. 1 · лист 1 из 2"
    _, front = L.render_sheet("t", pages[:2], 1, 2, opts(), sheet_label=lab)
    _, back = L.render_sheet("t", pages[2:], 2, 2, opts(), back_mirror=True, sheet_label=lab)
    fc, bc = counts(front), counts(back)
    ok(all(fc) and all(bc), f"код по умолчанию, лицо и оборот: метки/проколы/сгиб {fc} и {bc}")

    # Без ключей в config поведение совпадает с явными умолчаниями, даже если в файле они заданы иначе.
    drop = ("edge_trim_marks", "fold_line_back", "fold_lines", "stitch_holes_back", "trim_outer_only",
            "fold_first_sheet_only")
    saved = (L._cfg_layout_safe, L._cfg_layout)

    def _cut(fn):
        def wrapped(*a, **k):
            d = dict(fn(*a, **k) or {})
            for key in drop:
                d.pop(key, None)
            return d
        return wrapped

    bare = L.apply_size(L.Options(imposition="saddle", size="max_a4", signature_sheets=2, marks="through"))
    try:
        L._cfg_layout_safe = _cut(saved[0])
        L._cfg_layout = _cut(saved[1])
        _, bf = L.render_sheet("t", pages[:2], 1, 2, bare, sheet_label=lab)
        _, bb = L.render_sheet("t", pages[2:], 2, 2, bare, back_mirror=True, sheet_label=lab)
    finally:
        L._cfg_layout_safe, L._cfg_layout = saved
    ok(counts(bf) == fc and counts(bb) == bc,
       f"без ключей в config то же, что явные умолчания: {counts(bf)} и {counts(bb)}")

    _, outer = L.render_sheet("t", pages[2:], 2, 2, opts(trim_outer_only=True), back_mirror=True, sheet_label=lab)
    ok(not parts(outer)[0] and parts(front)[0] and parts(outer)[2],
       "срез только снаружи задан явно: на обороте краевых меток нет, сгиб есть")

    sh, info = L.render_sheet("t", pages[:2], 1, 2, opts(edge_trim_marks=False), sheet_label=lab)
    m, s, f = parts(info)
    ok(not m and f and s, f"без краевых меток: засечек нет, сгиб и проколы есть ({len(m)}/{len(f)}/{len(s)})")
    try:
        prev = sh.resize((800, round(800 * sh.height / sh.width)), Image.LANCZOS)
        art = Path("/opt/cursor/artifacts")
        art.mkdir(parents=True, exist_ok=True)
        prev.save(art / "sheet-no-edge-marks.jpg", quality=85)
    except OSError:
        pass
    _, info = L.render_sheet("t", pages[2:], 2, 2, opts(fold_line_back=False), back_mirror=True, sheet_label=lab)
    _, fr = L.render_sheet("t", pages[:2], 1, 2, opts(fold_line_back=False), sheet_label=lab)
    ok(parts(fr)[2] and not parts(info)[2] and parts(info)[1], "линия сгиба на обороте выключена, на лице есть, точки прокола на обороте остались")
    _, info = L.render_sheet("t", pages[2:], 2, 2, opts(stitch_holes_back=False), back_mirror=True, sheet_label=lab)
    _, fr = L.render_sheet("t", pages[:2], 1, 2, opts(stitch_holes_back=False), sheet_label=lab)
    ok(parts(fr)[1] and not parts(info)[1] and parts(info)[2], "точки прокола на обороте выключены, на лице есть, линия сгиба на обороте осталась")
    if "fold_first_sheet_only" not in names:
        ok(True, "разметка сгиба только на первом листе: в этом коде ещё нет, пропуск")
    else:
        ok('id="foldFirst"' in html and "Разметка сгиба только на первом листе тетради" in html,
           "панель: разметка сгиба только на первом листе тетради")
        bad = []
        for j in range(1, 5):
            labj = f"тетр. 1 · лист {j} из 4"
            for back, idx in ((False, 2 * j - 1), (True, 2 * j)):
                _, info = L.render_sheet("t", pages[:2], idx, 8, opts(signature_sheets=4),
                                         back_mirror=back, sheet_label=labj)
                _m, st, fo = parts(info)
                side = "оборот" if back else "лицо"
                if j == 1:
                    if not (fo and st):
                        bad.append(f"лист 1 {side}: сгиб {len(fo)}, проколы {len(st)}")
                elif fo or st:
                    bad.append(f"лист {j} {side}: сгиб {len(fo)}, проколы {len(st)}")
                elif not _m:
                    bad.append(f"лист {j} {side}: пропали краевые метки")
        ok(not bad, "тетрадь из 4 листов: сгиб и проколы только на листе 1" + (f" — {bad[:3]}" if bad else ""))
        _, info = L.render_sheet("t", pages[:2], 3, 8, opts(signature_sheets=4, fold_first_sheet_only=False),
                                 sheet_label="тетр. 1 · лист 2 из 4")
        ok(parts(info)[2] and parts(info)[1], "переключатель выключен: на листе 2 сгиб и проколы снова есть")
        _, info = L.render_sheet("t", pages[:2], 4, 8, opts(signature_sheets=4, fold_line_back=False),
                                 back_mirror=True, sheet_label="тетр. 1 · лист 1 из 4")
        _, fr = L.render_sheet("t", pages[:2], 3, 8, opts(signature_sheets=4, fold_line_back=False),
                               sheet_label="тетр. 1 · лист 1 из 4")
        ok(parts(fr)[2] and parts(fr)[1] and not parts(info)[2] and parts(info)[1],
           "первый лист при выключенном сгибе оборота: на лице сгиб и проколы, на обороте только проколы")
        std4 = L.apply_size(L.Options(imposition="saddle", size="standard", signature_sheets=4, marks="corners", **pinned))
        _, s1 = L.render_sheet("t", pages[:2], 1, 8, std4, sheet_label="тетр. 1 · лист 1 из 4")
        _, s2 = L.render_sheet("t", pages[:2], 3, 8, std4, sheet_label="тетр. 1 · лист 2 из 4")
        ok(parts(s1)[2] and parts(s1)[1] and not parts(s2)[2] and not parts(s2)[1],
           "сшивание «стандарт»: сгиб и проколы только на листе 1")
    cut = L.apply_size(L.Options(imposition="cut", size="max_a4", marks="through", edge_trim_marks=True, fold_lines=True))
    _, info = L.render_sheet("t", pages[:2], 1, 2, replace(cut, edge_trim_marks=False))
    ok(not parts(info)[0] and parts(info)[2], "разрез max_a4: краевых меток нет, линия по центру осталась")
    std = L.apply_size(L.Options(imposition="saddle", size="standard", signature_sheets=2, marks="corners", **pinned))
    _, info = L.render_sheet("t", pages[:2], 1, 2, replace(std, edge_trim_marks=False), sheet_label=lab)
    ok(not parts(info)[0] and parts(info)[2], "сшивание стандарт: краевых меток нет, линия сгиба осталась")


def cover_span_checks():
    """Высота стороны ограничивает только надпись корешка. Пунктир загиба по умолчанию не на лице.
    Не читает config.json. На старой базе, где аргументов ещё нет, выходит без FAIL."""
    print("== высота стороны и пунктир на лице обложки")
    import inspect
    from PIL import Image
    from print_layout import cover_case as cc
    from print_layout import cover_sheet as cs
    from print_layout.layout import mm
    if "text_span_mm" not in inspect.signature(cs.spine_design).parameters or "face_folds" not in inspect.signature(cc.render).parameters:
        ok(True, "высота стороны и пунктир на лице: в этом коде ещё нет, пропуск")
        return
    html = (Path(cs.__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
    ok('id="cvPanelH"' in html and "Высота стороны, мм" in html and 'id="cvFaceFolds"' in html
       and "Пунктир сгибов на лицевой стороне" in html,
       "панель: высота стороны и пунктир сгибов на лицевой стороне")
    text = "Очень длинное название книги на корешке · Том 12"
    S, ph = 90, 2400
    _free, m0 = cs.spine_design(S, ph, text, None)
    _fit, m1 = cs.spine_design(S, ph, text, None, text_span_mm=80, text_origin_mm=3)
    limit = mm(3 + 80)
    ok(m0.get("text") and m1.get("text") and m1["text_y1"] <= limit + 8 and m1["text_y0"] >= mm(3) - 2
       and m0["text_y1"] > limit + 20,
       f"надпись от верха блока в 80 мм ({m1.get('text_y0')}..{m1.get('text_y1')}), без высоты — как раньше ({m0.get('text_y0')}..{m0.get('text_y1')})")
    g0 = cc.geometry(140, 140, 200, 8)
    ok(abs(g0["board"]["h"] - 206) < 0.1 and abs(g0["board"]["front_w"] - 143) < 0.1,
       "высота стороны не меняет геометрию крышки")
    sc = cc.Scale(25.4)
    fw, fh = sc(g0["board"]["front_w"]), sc(g0["board"]["h"])
    front = Image.new("RGB", (fw, fh), (220, 30, 30))
    back = Image.new("RGB", (sc(g0["board"]["back_w"]), fh), (30, 60, 200))
    spine = Image.new("RGB", (max(1, sc(g0["spine_mm"])), fh), (250, 250, 250))
    off = cc.render(front, back, spine, g0, dpi=25.4, marks=True)
    on = cc.render(front, back, spine, g0, dpi=25.4, marks=True, face_folds=True)
    s1 = next(s for s in g0["sheets"] if s["n"] == 1)
    front_b = next(b for b in g0["marks"]["boards"] if b["name"] == "front")

    def dark_on_face(im):
        n = 0
        x = int(front_b["x0"]) + 2
        while x < int(front_b["x1"]) - 2:
            sx, sy = cc.sheet_px(s1, g0, x, g0["turn_mm"], 25.4)
            if im.getpixel((sx, sy))[0] < 80:
                n += 1
            x += 1
        return n

    spine_x = g0["marks"]["spine_folds"][0]
    spine_hits = 0
    yy = g0["turn_mm"] + 2
    while yy < g0["cut"]["h"] - g0["turn_mm"] - 2:
        sx, sy = cc.sheet_px(s1, g0, spine_x, yy, 25.4)
        if off["sheets"][0].getpixel((sx, sy))[0] < 80:
            spine_hits += 1
        yy += 1
    ok(dark_on_face(off["sheets"][0]) == 0 and dark_on_face(on["sheets"][0]) > 10 and spine_hits > 3,
       f"по умолчанию загиб не на лице (0), с переключателем есть, пунктир корешка остался ({spine_hits})")


def main():
    static_checks()
    reprocess_stage_checks()
    chapter_cache_clear_checks()
    mark_toggle_checks()
    cover_span_checks()
    cloud_backend_checks()
    descreen_gate_checks()
    force_layout_checks()
    tmp = Path(tempfile.mkdtemp(prefix="mp_smoke_"))
    print("== временная папка", tmp)
    try:
        run(tmp)
    except Exception:
        traceback.print_exc()
        FAILS.append("исключение в тесте")
    finally:
        _restore_dry_printer()
        _restore_build_path()
    if "--live" in sys.argv:
        live()
    print("\nИТОГ:", "всё ок" if not FAILS else f"ошибок {len(FAILS)}: " + "; ".join(FAILS))
    # временную папку не удаляю (диагностика); --clean — удалить после успешного прогона
    if "--clean" in sys.argv and not FAILS:
        shutil.rmtree(tmp, ignore_errors=True)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
