"""Обновление проекта: полный список глав по ссылке тайтла -> докачать недостающие -> склейки томов.

    python -m print_layout.update <проект> [--volume 1-3] [--plan] [--json] [--all]

<проект> — id из library.json или часть названия. Сначала всегда план (--plan — только он): новых глав N
(по томам), ~страниц, ~листов, какие склейки томов соберутся/пересоберутся. Без --volume и при >40 новых главах
скачивание не начнётся без --all (чтобы случайно не качать 200 глав). Уже скачанное не качается повторно
(глава считается скачанной, когда есть .source.json — он пишется в конце; недокачанная глава докачивается
по страницам). Платные/донатные и требующие входа главы пропускаются и перечисляются в итоге.
Старая склейка тома при пересборке с другим составом глав не удаляется: папка переезжает в
print_out/a4/_versions/<id>@<время>/, новая собирается на прежнем месте. Ничего не печатает.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import threading
import time
from pathlib import Path

from . import library
from .__main__ import DEFAULT_IN, DEFAULT_OUT
from .layout import Options, list_pages
from .sources import AuthRequired, NeedChapter, SourceError, get_adapter
from .sources.base import in_spec, parse_spec

BIG = 40           # больше стольких новых глав без явного выбора томов не качаем
DEFAULT_PAGES = 25  # оценка страниц в главе, если у проекта ещё нет скачанных


def nk(x) -> str | None:
    """Нормализованный номер тома/главы: '01' -> '1', '1.50' -> '1.5', 0/None/'' -> None (для тома)."""
    if x in (None, "", "None"):
        return None
    try:
        f = float(str(x).replace(",", "."))
        return str(int(f)) if f == int(f) else repr(f).rstrip("0").rstrip(".")
    except ValueError:
        return str(x).strip()


def vkey(v) -> str:
    return nk(v) if nk(v) not in (None, "0") else "—"


def _vsort(k: str):
    try:
        return (0, float(k))
    except ValueError:
        return (1, 0.0)


def find_project(lib: dict, query: str) -> str:
    if query in lib["projects"]:
        return query
    q = query.lower().strip()
    hits = [pid for pid, p in lib["projects"].items() if q in p["title"].lower() or q in pid.lower()]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise KeyError(f"нет проекта «{query}». Есть: " + ", ".join(f"{pid} ({p['title']})" for pid, p in lib["projects"].items()))
    exact = [pid for pid in hits if lib["projects"][pid]["title"].lower() == q]
    if len(exact) == 1:
        return exact[0]
    raise KeyError(f"«{query}» подходит к нескольким проектам: " + ", ".join(hits))


def site_listing(url: str) -> tuple[list[dict], bool]:
    """Все главы тайтла: [{volume, chapter, url, paid, title}], полный ли список."""
    a = get_adapter(url)
    if not a:
        raise SourceError(f"сайт не поддерживается: {url}")
    try:
        metas = a.resolve(url)
    except NeedChapter as e:
        return list(e.chapters), getattr(a, "_last_listing_full", True)
    return [{"volume": m.volume, "chapter": m.number, "url": m.url, "title": m.title,
             "paid": bool((m.extra or {}).get("paid")), "folder": m.folder} for m in metas], True


def _complete(input_root: Path, out_root: Path, name: str) -> bool:
    d = Path(input_root) / name
    return (d / ".source.json").is_file() or (Path(out_root) / name / "manifest.json").is_file()


def _have(lib: dict, pid: str, input_root: Path, out_root: Path) -> dict:
    """(том, глава) -> имя папки для полностью скачанных глав проекта."""
    p = lib["projects"][pid]
    vnum = {v["id"]: v.get("number") for v in library.src_volumes(lib, pid)}
    have = {}
    shown = library.visible_names(lib)
    for name, c in lib["chapters"].items():
        if name not in shown or library.src_owner(c) != pid or c.get("missing") or not _complete(input_root, out_root, name):
            continue
        have[(vkey(vnum.get(c.get("volume"))), nk(c.get("number")) or name)] = name
    return have


def _volume_chapters(lib: dict, pid: str, vk: str) -> list[str]:
    p = lib["projects"][pid]
    vids = {v["id"] for v in library.src_volumes(lib, pid) if vkey(v.get("number")) == vk}
    names = [n for n, c in lib["chapters"].items() if library.src_owner(c) == pid and library.src_volume(c) in vids
             and not c.get("missing") and not c.get("hidden")]
    return sorted(names, key=lambda n: library.chapter_sort_key(lib, n))


def unbuilt_chapters(lib: dict, pid: str, input_root: Path, out_root: Path) -> list[str]:
    """Скачанные главы проекта без сборки A4, не входящие в собранную склейку (ваншоты, одиночные главы)."""
    in_built = {n for b, r in lib["bundles"].items() if (Path(out_root) / b / "manifest.json").is_file()
                for n in r.get("chapters", [])}
    names = [n for n, c in lib["chapters"].items()
             if (c["project"] == pid or library.src_owner(c) == pid) and not c.get("missing") and not c.get("hidden")
             and n not in in_built and (Path(input_root) / n).is_dir() and list_pages(Path(input_root) / n)
             and not (Path(out_root) / n / "manifest.json").is_file()]
    return sorted(names, key=lambda n: library.chapter_sort_key(lib, n))


def volume_bundle_id(pid: str, vk: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "-", f"sb-{pid[:30]}-tom-{vk}".replace(".", "_"))


def make_plan(project: str, input_root: Path = DEFAULT_IN, out_root: Path = DEFAULT_OUT, volume: str | None = None,
              log=print) -> dict:
    lib = library.sync(input_root, out_root)
    pid = find_project(lib, project)
    p = lib["projects"][pid]
    if not p.get("url"):
        raise SourceError(f"у проекта «{p['title']}» нет ссылки на тайтл — задайте её в настройках проекта "
                          "(шестерёнка) или скачайте главу по ссылке")
    log(f"«{p['title']}»: беру список глав {p['url']}")
    listing, full = site_listing(p["url"])
    have = _have(lib, pid, input_root, out_root)
    have_nums: dict = {}
    for (vk, ck), n in have.items():
        have_nums.setdefault(ck, []).append(vk)
    sizes = [len(list_pages(Path(input_root) / n)) for n in have.values()]
    avg = round(sum(sizes) / len(sizes)) if sizes else DEFAULT_PAGES
    vols: dict = {}
    new, unavailable = [], []
    for e in listing:
        vk, ck = vkey(e.get("volume")), nk(e.get("chapter"))
        V = vols.setdefault(vk, {"volume": vk, "total": 0, "have": 0, "new": 0, "paid": 0, "chapters_new": []})
        V["total"] += 1
        # скачана: тот же том+глава; или глава без тома в библиотеке/на сайте с тем же номером
        if (vk, ck) in have or (ck in have_nums and ("—" in have_nums[ck] or vk == "—")):
            V["have"] += 1
            continue
        item = {"volume": vk, "chapter": ck, "url": e["url"], "title": e.get("title") or ""}
        if e.get("paid"):
            V["paid"] += 1
            unavailable.append(dict(item, reason="платная/донат"))
            continue
        V["new"] += 1
        V["chapters_new"].append(ck)
        new.append(item)
    for vk, V in vols.items():
        bid = volume_bundle_id(pid, vk)
        rec = lib["bundles"].get(bid)
        cur = _volume_chapters(lib, pid, vk) if vk != "—" else []
        built = (Path(out_root) / bid / "manifest.json").is_file()
        will = len(cur) + V["new"]
        if vk == "—" or will < 2:
            action = None
        elif not rec or not built:
            action = "build"
        elif V["new"] or sorted(rec.get("chapters", [])) != sorted(cur):
            action = "rebuild"
        else:
            action = None
        V.update(bundle_id=bid, bundle_exists=bool(rec and built), bundle_action=action,
                 pages_est=V["new"] * avg, sheets_est=(V["new"] * avg + 1) // 2 if V["new"] else 0)
    order = sorted(vols, key=_vsort)
    todo = [vk for vk in order if vols[vk]["new"] or vols[vk]["bundle_action"]]
    total_new = sum(vols[v]["new"] for v in order)
    default = todo if total_new <= BIG else []
    if volume:
        rng = parse_spec(volume)
        default = [vk for vk in todo if vk != "—" and in_spec(vk, rng)] + (["—"] if volume.strip() in ("—", "none") and "—" in todo else [])
    plan = {"project": pid, "title": p["title"], "url": p["url"], "site": p.get("site"), "listing_full": full,
            "listing_total": len(listing), "have_total": sum(vols[v]["have"] for v in order),
            "new_total": total_new, "avg_pages": avg, "unavailable": unavailable,
            "volumes": [vols[v] for v in order], "todo_volumes": todo, "default_volumes": default,
            "big": total_new > BIG, "new": new, "unbuilt": unbuilt_chapters(lib, pid, input_root, out_root)}
    plan["summary"] = summarize(plan, default)
    return plan


def summarize(plan: dict, volumes: list[str]) -> dict:
    sel = [V for V in plan["volumes"] if V["volume"] in volumes]
    n = sum(V["new"] for V in sel)
    pages = sum(V["pages_est"] for V in sel)
    reb = [V["volume"] for V in sel if V["bundle_action"]]
    return {"volumes": [V["volume"] for V in sel if V["new"]], "new": n, "pages_est": pages,
            "sheets_est": (pages + 1) // 2 + len(reb), "bundles": reb}


def _keep_old_bundle(out_root: Path, bid: str, log) -> str | None:
    """Старую сборку не теряем: папку целиком — в _versions/<id>@<время>/ (переименование, не удаление)."""
    d = Path(out_root) / bid
    if not d.is_dir():
        return None
    dst = Path(out_root) / "_versions" / f"{bid}@{time.strftime('%Y%m%d-%H%M%S')}"
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(d), str(dst))
    log(f"  прежняя склейка сохранена: {dst}")
    return str(dst)


def execute(project: str, volumes: list[str] | None = None, input_root: Path = DEFAULT_IN,
            out_root: Path = DEFAULT_OUT, opts: Options | None = None, log=print, progress=None,
            chapter_progress=None, assemble: bool = True) -> dict:
    """Докачать новые главы выбранных томов.

    assemble=True (CLI): после скачивания собрать/пересобрать склейки томов и A4 одиночных глав.
    assemble=False (панель): только картинки в downloads, без раскладки и без конвейера.
    """
    from .sources.download import download_chapter
    plan = make_plan(project, input_root, out_root, log=log)
    pid = plan["project"]
    vols = plan["default_volumes"] if volumes is None else [vkey(v) if v not in ("—",) else "—" for v in volumes]
    todo = [e for e in plan["new"] if e["volume"] in vols]
    res = {"project": pid, "title": plan["title"], "volumes": vols, "planned": len(todo), "downloaded": [],
           "skipped": [], "failed": [], "bundles": [], "unavailable": [u for u in plan["unavailable"] if u["volume"] in vols],
           "listing_total": plan["listing_total"]}
    adapter = get_adapter(plan["url"])
    from . import pace
    slots = pace.chapter_slots(adapter.name)
    if slots > 1 and len(todo) > 1:
        log(f"скорость: {pace.LABEL['chapters']} ({adapter.name})")
    box = threading.Lock()

    def one(item):
        i, e = item
        lab = f"том {e['volume']} гл. {e['chapter']}"
        log(f"глава {i} из {len(todo)}: {lab}")
        if chapter_progress:
            chapter_progress(i, len(todo), lab)
        try:
            metas = adapter.resolve(e["url"])
            for meta in metas[:1]:
                dl = download_chapter(adapter, meta, input_root, log=log, progress=progress, out_root=out_root)
                library.register(Path(dl["folder"]), out_root)
                n_pages = len(list_pages(Path(dl["folder"]))) if Path(dl["folder"]).is_dir() else 0
                if not n_pages:  # честно: глава без страниц — не «скачано»
                    msg = "скачано 0 страниц (вход/донат/сайт не отдал картинки)"
                    if dl.get("missing"):
                        msg += "; " + (dl.get("incomplete_message") or "глава скачана не полностью")
                    with box:
                        res["failed"].append(dict(e, folder=meta.folder, message=msg, missing_pages=dl.get("missing") or []))
                    log("  0 страниц — считаю ошибкой")
                    continue
                entry = dict(e, folder=meta.folder, pages=dl["pages"], got=dl["downloaded"],
                             skipped_pages=dl["skipped"])
                if dl.get("missing"):
                    entry["incomplete"] = True
                    entry["missing_pages"] = dl["missing"]
                    entry["message"] = dl.get("incomplete_message") or "глава скачана не полностью"
                with box:
                    res["downloaded"].append(entry)
        except AuthRequired as ex:
            info = ex.info() if hasattr(ex, "info") else {}
            why = "платная/донат" if info.get("reason") == "paid" else "нужен вход"
            with box:
                res["skipped"].append(dict(e, reason=why, message=str(ex)))
            log(f"  пропуск: {why}")
        except Exception as ex:  # noqa: BLE001 — одна глава не валит всё обновление
            with box:
                res["failed"].append(dict(e, message=f"{type(ex).__name__}: {ex}"))
            log(f"  ошибка: {ex}")

    pace.run_limited(list(enumerate(todo, 1)), one, slots)
    if assemble:
        if chapter_progress:
            chapter_progress(len(todo), len(todo), "склейки томов")
    # склейки: тома, где что-то поменялось или склейки ещё нет. Панель (assemble=False) этот блок пропускает.
    lib = library.sync(input_root, out_root)
    if not assemble:
        with library._LOCK:
            l3 = library.load(out_root)
            if pid in l3["projects"]:
                l3["projects"][pid]["last_update"] = {"at": time.strftime("%Y-%m-%d %H:%M:%S"),
                                                      "downloaded": len(res["downloaded"]), "skipped": len(res["skipped"]),
                                                      "failed": len(res["failed"]), "bundles": []}
                library.save(out_root, l3)
        res["built"] = []
        res["ok"] = not res["failed"]
        return res
    changed = {e["volume"] for e in res["downloaded"]}
    for V in plan["volumes"]:
        vk = V["volume"]
        if vk not in vols or vk == "—":
            continue
        names = _volume_chapters(lib, pid, vk)
        bid = volume_bundle_id(pid, vk)
        rec = lib["bundles"].get(bid)
        built = (Path(out_root) / bid / "manifest.json").is_file()
        same = bool(rec) and sorted(rec.get("chapters", [])) == sorted(names)
        if len(names) < 2 or (vk not in changed and same and built):
            continue
        kept = _keep_old_bundle(out_root, bid, log) if (built and not same) else None
        rec = library.make_bundle(out_root, names, volume=vk)
        if kept:
            with library._LOCK:
                l2 = library.load(out_root)
                l2["bundles"][rec["id"]].setdefault("versions", []).append(kept)
                library.save(out_root, l2)
        log(f"склейка тома {vk}: {len(names)} гл. -> {rec['id']}")
        try:
            man = library.build_bundle_rec(rec, input_root, out_root, opts, log=log, progress=progress)
            res["bundles"].append({"id": rec["id"], "title": rec["title"], "volume": vk, "chapters": len(names),
                                   "sheets": man["sheets"], "problems": man["problems"], "previous": kept,
                                   "action": "rebuild" if (rec and kept) or V["bundle_exists"] else "build",
                                   "pdf": str(Path(out_root) / rec["id"] / man["pdf"])})
        except Exception as ex:  # noqa: BLE001
            res["failed"].append({"volume": vk, "chapter": None, "message": f"склейка: {type(ex).__name__}: {ex}"})
    # главы без склейки (ваншот/одиночная) и без сборки — собрать A4 («Докачать и собрать»)
    from .layout import build_chapter
    res["built"] = []
    lib = library.load(out_root)
    for n in unbuilt_chapters(lib, pid, input_root, out_root):
        log(f"сборка A4: {n}")
        try:
            man = build_chapter(Path(input_root) / n, out_root, opts, log=log, progress=progress)
            res["built"].append({"chapter": n, "sheets": man["sheets"], "problems": man["problems"]})
        except Exception as ex:  # noqa: BLE001
            res["failed"].append({"volume": "—", "chapter": n, "message": f"сборка A4: {type(ex).__name__}: {ex}"})
    with library._LOCK:
        l3 = library.load(out_root)
        if pid in l3["projects"]:
            l3["projects"][pid]["last_update"] = {"at": time.strftime("%Y-%m-%d %H:%M:%S"),
                                                  "downloaded": len(res["downloaded"]), "skipped": len(res["skipped"]),
                                                  "failed": len(res["failed"]), "bundles": [b["id"] for b in res["bundles"]]}
            library.save(out_root, l3)
    res["ok"] = not res["failed"]
    return res


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m print_layout.update", description=__doc__.split("\n\n")[0])
    ap.add_argument("project", help="id проекта из library.json или часть названия")
    ap.add_argument("--volume", help="тома для обновления: 2, 1-3, 1,4 (по умолчанию все, где есть новое)")
    ap.add_argument("--plan", action="store_true", help="только план, ничего не качать и не собирать")
    ap.add_argument("--all", action="store_true", help=f"разрешить докачку больше {BIG} глав без --volume")
    ap.add_argument("--reading", choices=["auto", "ltr", "rtl"], default=None, help="направление: auto (по сайту), ltr, rtl")
    ap.add_argument("--rtl", action="store_true", help="синоним --reading rtl")
    ap.add_argument("--json", action="store_true", help="вывод JSON")
    ap.add_argument("--input", type=Path, default=DEFAULT_IN)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    a = ap.parse_args(argv)
    quiet = a.json
    log = (lambda *x: print(*x, file=sys.stderr, flush=True)) if quiet else (lambda *x: print(*x, flush=True))
    try:
        plan = make_plan(a.project, a.input, a.out, volume=a.volume, log=log)
    except (KeyError, SourceError) as e:
        print(json.dumps({"ok": False, "error": str(e).strip("'\"")}, ensure_ascii=False) if quiet else f"ОШИБКА: {e}")
        return 2
    vols = plan["default_volumes"]
    if a.volume is None and plan["big"]:
        vols = plan["todo_volumes"] if a.all else []
    s = summarize(plan, vols)
    if not quiet:
        print(f"\n«{plan['title']}» {plan['url']}\nна сайте глав: {plan['listing_total']}"
              f"{'' if plan['listing_full'] else ' (список неполный)'}, скачано: {plan['have_total']}, "
              f"новых: {plan['new_total']}, недоступно (платные/донат): {len(plan['unavailable'])}")
        for V in plan["volumes"]:
            if V["new"] or V["bundle_action"] or V["paid"]:
                act = {"build": "соберётся склейка", "rebuild": "пересоберётся склейка"}.get(V["bundle_action"], "")
                mark = "x" if V["volume"] in vols else " "
                print(f"  [{mark}] том {V['volume']}: на сайте {V['total']}, скачано {V['have']}, новых {V['new']}"
                      f"{', платных ' + str(V['paid']) if V['paid'] else ''}{'; ' + act if act else ''}")
        print(f"план: новых глав {s['new']} (тома {', '.join(s['volumes']) or '—'}), ~{s['pages_est']} стр., "
              f"~{s['sheets_est']} лист.; склейки томов: {', '.join(s['bundles']) or 'нет'}")
        if a.volume is None and plan["big"] and not a.all:
            print(f"новых глав больше {BIG}: укажите --volume (или --all), без этого ничего не качаю")
    if a.plan or not vols or (a.volume is None and plan["big"] and not a.all):
        if quiet:
            print(json.dumps({"ok": True, "plan": plan, "selected": vols, "summary": s}, ensure_ascii=False, indent=1))
        return 0
    res = execute(plan["project"], vols, a.input, a.out, Options(rtl=(a.reading or ("rtl" if a.rtl else "auto")) == "rtl", reading=a.reading or ("rtl" if a.rtl else "auto")), log=log)
    if quiet:
        print(json.dumps({"ok": res["ok"], "plan_summary": s, "result": res}, ensure_ascii=False, indent=1))
    else:
        print(f"\nскачано глав: {len(res['downloaded'])} из {res['planned']}")
        for x in res["skipped"]:
            print(f"  пропущено: том {x['volume']} гл. {x['chapter']} — {x['reason']}")
        for x in res["unavailable"]:
            print(f"  недоступно: том {x['volume']} гл. {x['chapter']} — {x['reason']}")
        for x in res["failed"]:
            print(f"  ошибка: том {x.get('volume')} гл. {x.get('chapter')} — {x['message']}")
        for b in res["bundles"]:
            print(f"  склейка {b['id']} ({b['title']}): {b['sheets']} лист., проблем {len(b['problems'])}"
                  f"{'; прежняя → ' + b['previous'] if b.get('previous') else ''}\n    pdf: {b['pdf']}")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
