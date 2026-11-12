"""Корзина панели: «удаление» глав, склеек и отдельных листов A4 без потери данных.

Ничего не стирается: файлы переносятся в print_out/_trash/<ГГГГММДД-ЧЧММСС>/, рядом manifest.json
с тем, что и откуда унесено (папки глав из downloads, сборки из print_out, миниатюры, записи
library.json и print_marks.json). Восстановление возвращает всё на место (restore).
Удаление листов: выбранные листы убираются из сборки, PDF и обзорный лист пересобираются без них;
прежние manifest/PDF/обзор и файлы листов лежат в корзине.
"""
from __future__ import annotations

import json
import shutil
import threading
import time
from pathlib import Path

from . import library, printed

_LOCK = threading.RLock()


def trash_root(out_root: Path) -> Path:
    return Path(out_root).parent / "_trash"


def _new_dir(out_root: Path) -> Path:
    base = time.strftime("%Y%m%d-%H%M%S")
    d, n = trash_root(out_root) / base, 2
    while d.exists():
        d, n = trash_root(out_root) / f"{base}-{n}", n + 1
    d.mkdir(parents=True)
    return d


def _move(src: Path, dst: Path, files: list, root: str) -> None:
    if not src.exists():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    files.append({"from": str(src), "to": str(dst), "root": root})


def _write(d: Path, man: dict) -> None:
    (d / "manifest.json").write_text(json.dumps(man, ensure_ascii=False, indent=1), encoding="utf-8")


def _save_marks(out_root: Path, m: dict) -> None:
    p = printed.marks_path(out_root)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(m, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def plan(out_root: Path, names: list[str]) -> dict:
    """Что именно уйдёт в корзину: выбранные главы/склейки + склейки, где есть удаляемые главы."""
    lib = library.load(out_root)
    chapters = [n for n in dict.fromkeys(names) if n in lib["chapters"]]
    bundles = [n for n in dict.fromkeys(names) if n in lib["bundles"]]
    unknown = [n for n in names if n not in chapters and n not in bundles]
    extra = [b for b, r in lib["bundles"].items() if b not in bundles and set(r["chapters"]) & set(chapters)]

    def title(n):
        r = lib["chapters"].get(n) or lib["bundles"].get(n) or {}
        p = lib["projects"].get(r.get("project"), {})
        return {"name": n, "title": r.get("title") or n, "project": r.get("project"), "project_title": p.get("title")}
    return {"chapters": [title(n) for n in chapters], "bundles": [title(n) for n in bundles],
            "bundles_auto": [title(n) | {"reason": "в склейке есть удаляемые главы"} for n in extra],
            "unknown": unknown}


def delete_items(input_root: Path, out_root: Path, names: list[str], note: str = "", project: str | None = None) -> dict:
    with _LOCK, library._LOCK:
        pl = plan(out_root, names)
        chapters = [x["name"] for x in pl["chapters"]]
        bundles = [x["name"] for x in pl["bundles"] + pl["bundles_auto"]]
        if not chapters and not bundles and not project:
            raise ValueError("нечего удалять")
        d = _new_dir(out_root)
        lib = library.load(out_root)
        marks = printed.load_marks(out_root)
        files: list = []
        man = {"id": d.name, "type": "items", "created_at": time.strftime("%Y-%m-%d %H:%M:%S"), "note": note,
               "plan": pl, "library": {"chapters": {}, "bundles": {}}, "marks": {}, "files": files}
        for n in chapters:
            _move(Path(input_root) / n, d / "downloads" / n, files, "input")
            _move(Path(out_root) / n, d / "print_out" / n, files, "out")
            _move(Path(out_root) / "_thumbs" / f"{n}.jpg", d / "thumbs" / f"{n}.jpg", files, "out")
            man["library"]["chapters"][n] = lib["chapters"].pop(n)
        for b in bundles:
            _move(Path(out_root) / b, d / "print_out" / b, files, "out")
            man["library"]["bundles"][b] = lib["bundles"].pop(b)
        if project:  # t291: удаление проекта целиком: запись проекта + папка projects/<id> (постер, свои обложки)
            pr = lib["projects"].pop(project, None)
            if pr is None:
                raise KeyError(f"нет проекта {project}")
            man["library"]["projects"] = {project: pr}
            man["project"] = {"id": project, "title": pr.get("title")}
            _move(library.projects_dir(out_root) / project, d / "projects" / project, files, "proj")
        for n in chapters + bundles:
            if n in marks:
                man["marks"][n] = marks.pop(n)
        _write(d, man)
        library.save(out_root, lib)
        _save_marks(out_root, marks)
        return {"ok": True, "trash": d.name, "path": str(d), "chapters": chapters, "bundles": bundles}


def delete_sheets(out_root: Path, name: str, sheets: list[int]) -> dict:
    """Убрать листы из сборки главы/склейки и пересобрать PDF/обзор без них."""
    from PIL import Image
    from .layout import contact_sheet
    from .pdf import write_pdf
    with _LOCK:
        out = Path(out_root) / name
        mp = out / "manifest.json"
        m = json.loads(mp.read_text(encoding="utf-8"))
        rm = {int(s) for s in sheets}
        keep = [s for s in m["sheet_list"] if s["index"] not in rm]
        gone = [s for s in m["sheet_list"] if s["index"] in rm]
        if not gone:
            raise ValueError("не выбрано ни одного листа")
        if not keep:
            raise ValueError("нельзя убрать все листы — удалите главу/склейку целиком")
        d = _new_dir(out_root)
        files: list = []
        saved = d / "print_out" / name
        saved.mkdir(parents=True)
        for f in ("manifest.json", m.get("pdf"), m.get("contact")):  # копии прежней сборки (оригиналы перепишем)
            if f and (out / f).is_file():
                shutil.copy2(out / f, saved / f)
                files.append({"from": str(out / f), "to": str(saved / f), "root": "out", "copy": True})
        for s in gone:
            for k in ("png", "preview"):
                if s.get(k):
                    _move(out / s[k], saved / s[k], files, "out")
        old_index = {}
        for i, s in enumerate(keep, 1):
            old_index[i] = s["index"]
            s["index"] = i
        imgs = []
        for s in keep:
            with Image.open(out / s["png"]) as im:
                imgs.append(im.convert("RGB"))
        write_pdf(out / m["pdf"], imgs, title=name)
        imgs.clear()
        if m.get("contact"):
            contact_sheet([out / s["preview"] for s in keep], out / m["contact"], name)
        m.update(sheet_list=keep, sheets=len(keep), edited_at=time.strftime("%Y-%m-%d %H:%M:%S"))
        m.setdefault("removed_sheets", []).append({"at": m["edited_at"], "trash": d.name,
                                                   "sheets": sorted(x["index"] for x in gone)})
        m["built_at"] = m["edited_at"]  # сбросить кэш превью в панели
        tmp = mp.with_name("manifest.json.part")
        tmp.write_text(json.dumps(m, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(mp)
        _write(d, {"id": d.name, "type": "sheets", "created_at": m["edited_at"], "name": name,
                   "sheets": sorted(x["index"] for x in gone), "old_index": old_index, "files": files,
                   "plan": {"sheets": [{"index": x["index"], "pages": x.get("left_to_right")} for x in gone]}})
        return {"ok": True, "trash": d.name, "sheets": len(keep), "removed": sorted(x["index"] for x in gone)}


def archive_paths(out_root: Path, paths: list, *, note: str = "", chapter: str = "") -> dict:
    """Перенести существующие файлы/папки в корзину. Ничего не стирается.

    Для принудительной пересборки раскладки: прежняя сборка и кеш листов конвейера
    уезжают в print_out/_trash, а не удаляются.
    """
    srcs = [Path(p) for p in paths if Path(p).exists()]
    if not srcs:
        return {"ok": True, "trash": None, "files": []}
    with _LOCK:
        d = _new_dir(out_root)
        files: list = []
        for i, src in enumerate(srcs):
            _move(src, d / "moved" / f"{i:02d}-{src.name}", files, "layout")
        man = {"id": d.name, "type": "layout", "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
               "note": note, "name": chapter or (srcs[0].name if srcs else ""), "chapter": chapter,
               "sheets": [], "files": files}
        _write(d, man)
        return {"ok": True, "trash": d.name, "path": str(d), "files": files}


def list_trash(out_root: Path) -> list:
    out = []
    root = trash_root(out_root)
    if not root.is_dir():
        return out
    for d in sorted(root.iterdir(), reverse=True):
        p = d / "manifest.json"
        if not p.is_file():
            continue
        try:
            m = json.loads(p.read_text(encoding="utf-8"))
        except ValueError:
            continue
        if m.get("restored_at"):
            continue
        it = {"id": d.name, "type": m["type"], "created_at": m["created_at"], "path": str(d)}
        if m["type"] == "items":
            lb = m["library"]
            it["chapters"] = [{"name": n, "title": r.get("title")} for n, r in lb["chapters"].items()]
            it["bundles"] = [{"name": n, "title": r.get("title")} for n, r in lb["bundles"].items()]
            if m.get("project"):
                it["project"] = m["project"]
        elif m.get("type") == "layout":
            it["name"] = m.get("chapter") or m.get("name") or ""
            it["chapter"] = it["name"]
            it["note"] = m.get("note") or ""
            it["sheets"] = []
        else:
            it["name"], it["sheets"] = m["name"], m["sheets"]
        out.append(it)
    return out


def restore(input_root: Path, out_root: Path, tid: str) -> dict:
    with _LOCK, library._LOCK:
        d = trash_root(out_root) / tid
        p = d / "manifest.json"
        if not p.is_file() or "/" in tid or "\\" in tid or ".." in tid:
            raise KeyError(f"нет записи корзины {tid}")
        m = json.loads(p.read_text(encoding="utf-8"))
        if m.get("restored_at"):
            raise ValueError("уже восстановлено")
        if m["type"] == "layout":
            busy = [f["from"] for f in m["files"] if Path(f["from"]).exists()]
            if busy:
                raise ValueError("на старом месте уже есть сборка — восстановить поверх нельзя")
            for f in m["files"]:
                Path(f["from"]).parent.mkdir(parents=True, exist_ok=True)
                shutil.move(f["to"], f["from"])
        elif m["type"] == "items":
            for pid_ in (m["library"].get("projects") or {}):
                if pid_ in library.load(out_root)["projects"]:
                    raise ValueError(f"проект {pid_} уже есть в библиотеке — восстановить нельзя")
            busy = [f["from"] for f in m["files"] if Path(f["from"]).exists()]
            if busy:
                raise ValueError("на старом месте уже есть файлы: " + ", ".join(busy[:3]))
            for f in m["files"]:
                Path(f["from"]).parent.mkdir(parents=True, exist_ok=True)
                shutil.move(f["to"], f["from"])
            lib = library.load(out_root)
            lib["projects"].update(m["library"].get("projects") or {})
            lib["chapters"].update(m["library"]["chapters"])
            lib["bundles"].update(m["library"]["bundles"])
            library.save(out_root, lib)
            if m["marks"]:
                marks = printed.load_marks(out_root)
                marks.update(m["marks"])
                _save_marks(out_root, marks)
        else:
            out = Path(out_root) / m["name"]
            cur = d / "replaced"  # текущую (урезанную) сборку не теряем
            cur.mkdir(exist_ok=True)
            for f in m["files"]:
                if f.get("copy") and Path(f["from"]).is_file():
                    shutil.copy2(f["from"], cur / Path(f["from"]).name)
            for f in m["files"]:
                Path(f["from"]).parent.mkdir(parents=True, exist_ok=True)
                if f.get("copy"):
                    shutil.copy2(f["to"], f["from"])
                else:
                    shutil.move(f["to"], f["from"])
            _ = out
        m["restored_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _write(d, m)
        return {"ok": True, "id": tid, "type": m["type"]}
