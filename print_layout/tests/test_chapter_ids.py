"""Пилот: глава — стабильный id, каждое скачивание — версия. Склейки остаются списком папок."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from print_layout import library
from print_layout.layout import list_chapters


def _touch_pages(folder: Path, n: int) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for i in range(1, n + 1):
        (folder / f"{i:03d}.png").write_bytes(b"")


def _source(folder: Path, *, at: str, sid: str, url: str, chapter: str, pages: int) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / ".source.json").write_text(json.dumps({
        "site": "hentailib", "series": "Три сестры", "title": "Три сестры",
        "volume": "1", "chapter": chapter, "kind": "chapter", "source_id": sid,
        "url": url, "downloaded_at": at, "pages": pages,
    }, ensure_ascii=False), encoding="utf-8")


class ListChaptersTests(unittest.TestCase):
    def test_skips_bak_and_service_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _touch_pages(root / "slug-1-3", 1)
            _touch_pages(root / "slug-1-3.bak-20261124", 1)
            _touch_pages(root / "_something", 1)
            _touch_pages(root / "slug-1-3" / "_deleted", 1)
            names = [p.name for p in list_chapters(root)]
        self.assertEqual(names, ["slug-1-3"])


class ThreeSistersTests(unittest.TestCase):
    SID = "hlib:boku-3"
    URL = "https://hentailib.me/ru/1--boku/read/v1/c3"
    NEW = "boku-ni-shika-furenai-succubus-sanshimai-1-3"
    BAK = "boku-ni-shika-furenai-succubus-sanshimai-1-3.bak-20261124"

    def _build(self, root: Path):
        new = root / "downloads" / self.NEW
        bak = root / "downloads" / self.BAK
        _touch_pages(new, 111)
        _touch_pages(bak, 111)
        _source(new, at="2026-11-24 14:44:46", sid=self.SID, url=self.URL, chapter="3", pages=111)
        _source(bak, at="2026-11-24 10:29:39", sid=self.SID, url=self.URL, chapter="3", pages=111)
        out = root / "print_out" / "a4"
        out.mkdir(parents=True)
        lib = {
            "version": 1,
            "projects": {"tri": {"id": "tri", "title": "Три сестры", "title_auto": True, "keys": ["tri"],
                                 "site": "hentailib", "volumes": [{"id": "v1", "title": "Том 1", "number": "1"}],
                                 "created_at": "2026-11-24 10:00:00"}},
            "chapters": {self.NEW: {
                "project": "tri", "volume": "v1", "title": "Глава 3", "title_auto": True, "number": "3",
                "kind": "chapter", "source_id": self.SID, "site": "hentailib", "manual": False,
                "hidden": False, "duplicate_of": None, "missing": False,
                "downloaded_at": "2026-11-24 10:29:39", "added_at": "2026-11-24 10:29:39", "url": self.URL,
            }},
            "bundles": {"sb-ystoryia-o-trekh-sestrakh-1-4": {
                "id": "sb-ystoryia-o-trekh-sestrakh-1-4", "project": "tri", "title": "Том 1",
                "chapters": [
                    "boku-ni-shika-furenai-succubus-sanshimai-1-1",
                    "boku-ni-shika-furenai-succubus-sanshimai-1-2",
                    self.NEW,
                    "boku-ni-shika-furenai-succubus-sanshimai-1-4",
                ],
                "created_at": "2026-11-24 11:00:00", "updated_at": "2026-11-24 11:00:00",
            }},
        }
        library.save(out, lib)
        return out

    def test_sync_one_entity_current_is_new_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = self._build(root)
            lib = library.sync(root / "downloads", out)
            ent_id = library.chapter_id_of({"site": "hentailib", "source_id": self.SID, "url": self.URL, "number": "3"})
            ent = lib["chapter_entities"][ent_id]
            self.assertEqual(set(ent["versions"]), {self.NEW, self.BAK})
            self.assertEqual(ent["current"], self.NEW)
            self.assertEqual(library.current_folder(lib, ent_id), self.NEW)
            self.assertEqual(lib["folder_index"][self.NEW]["chapter_id"], ent_id)
            self.assertEqual(lib["folder_index"][self.BAK]["chapter_id"], ent_id)
            self.assertEqual(lib["folder_index"][self.NEW]["version_id"], self.NEW)
            nodes = []
            for proj in library.tree(lib):
                for vol in proj["volumes"]:
                    nodes.extend(vol["chapters"])
                nodes.extend(proj["chapters"])
            titles = [n for n in nodes if n["title"] == "Глава 3"]
            self.assertEqual(len(titles), 1)
            self.assertEqual(titles[0]["name"], self.NEW)
            self.assertNotIn(self.BAK, {n["name"] for n in nodes})
            bundle = lib["bundles"]["sb-ystoryia-o-trekh-sestrakh-1-4"]["chapters"]
            self.assertEqual(bundle[2], self.NEW)
            resolved = library.bundle_chapter_dir(lib, root / "downloads", self.NEW)
            self.assertEqual(resolved.name, self.NEW)
            bak_path = root / "downloads" / self.BAK
            self.assertTrue(bak_path.is_dir())
            self.assertTrue((out.parent / "library.json").is_file())
            backups = list((out.parent).glob("library.json.bak-*-pre-chapter-ids"))
            self.assertEqual(len(backups), 1)
            lib2 = library.sync(root / "downloads", out)
            self.assertEqual(len(list(out.parent.glob("library.json.bak-*-pre-chapter-ids"))), 1)
            self.assertEqual(lib2["chapter_entities"][ent_id]["current"], self.NEW)


class RegisterTests(unittest.TestCase):
    def test_reregister_adds_version_and_keeps_old_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dl = root / "downloads"
            out = root / "print_out" / "a4"
            out.mkdir(parents=True)
            old = dl / "title-1-3"
            new = dl / "title-1-3-again"
            sid = "same-source"
            url = "https://hentailib.me/ru/9--title/read/v1/c3"
            _touch_pages(old, 2)
            _touch_pages(new, 2)
            _source(old, at="2026-11-01 10:00:00", sid=sid, url=url, chapter="3", pages=2)
            _source(new, at="2026-11-24 14:44:46", sid=sid, url=url, chapter="3", pages=2)
            library.register(old, out)
            library.register(new, out)
            lib = library.load(out)
            cid = library.chapter_id_of({"site": "hentailib", "source_id": sid, "number": "3"})
            vers = library.versions_of(lib, cid)
            self.assertEqual(set(vers), {"title-1-3", "title-1-3-again"})
            self.assertEqual(library.current_folder(lib, cid), "title-1-3-again")
            self.assertIn("title-1-3", lib["chapters"])
            self.assertTrue((dl / "title-1-3").is_dir())

    def test_chapter_without_source_id_still_appears(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dl = root / "downloads"
            out = root / "print_out" / "a4"
            out.mkdir(parents=True)
            folder = dl / "loose-chapter"
            _touch_pages(folder, 1)
            os.utime(folder, (1, 1))
            lib = library.sync(dl, out)
            self.assertIn("loose-chapter", library.visible_names(lib))
            nodes = [c for p in library.tree(lib) for c in p["chapters"]]
            self.assertTrue(any(n["name"] == "loose-chapter" for n in nodes))

    def test_pageless_copy_does_not_become_current(self):
        """Та же ссылка без страниц и с именем позже по алфавиту не занимает место главы в каталоге."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dl = root / "downloads"
            out = root / "print_out" / "a4"
            out.mkdir(parents=True)
            real = dl / "synth-title-1-1"
            empty = dl / "t348-empty"
            _touch_pages(real, 4)
            _source(real, at="", sid="", url="http://example.invalid/synth/1", chapter="1", pages=4)
            empty.mkdir(parents=True)
            (empty / "_deleted").mkdir()
            (empty / "_deleted" / "001.png").write_bytes(b"")
            (empty / ".source.json").write_text((real / ".source.json").read_text(encoding="utf-8"), encoding="utf-8")
            library.register(real, out)
            library.register(empty, out)
            lib = library.load(out)
            self.assertIn("synth-title-1-1", library.visible_names(lib))
            self.assertNotIn("t348-empty", library.visible_names(lib))
            nodes = [c["name"] for p in library.tree(lib) for c in p["chapters"]]
            nodes += [c["name"] for p in library.tree(lib) for v in p["volumes"] for c in v["chapters"]]
            self.assertIn("synth-title-1-1", nodes)
            self.assertNotIn("t348-empty", nodes)
            cid = library.chapter_id_of(library.facts(real, out), real.name)
            self.assertEqual(library.current_folder(lib, cid), "synth-title-1-1")
            self.assertIn("t348-empty", library.versions_of(lib, cid))
            self.assertFalse(lib["chapters"]["t348-empty"].get("missing"))


class MigrationTests(unittest.TestCase):
    def test_six_hundred_seventeen_keeps_membership_and_bundles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "print_out" / "a4"
            dl = root / "downloads"
            out.mkdir(parents=True)
            dl.mkdir()
            projects = {}
            chapters = {}
            for p in range(3):
                pid = f"p{p}"
                projects[pid] = {"id": pid, "title": f"Тайтл {p}", "title_auto": True, "keys": [pid],
                                 "site": "hentailib", "volumes": [{"id": "v1", "title": "Том 1", "number": "1"}],
                                 "created_at": "2026-01-01 00:00:00"}
            names = []
            for i in range(617):
                pid = f"p{i % 3}"
                name = f"ch-{i}"
                names.append(name)
                chapters[name] = {
                    "project": pid, "volume": "v1", "title": f"Глава {i}", "number": str(i),
                    "kind": "chapter", "source_id": f"sid-{i}", "site": "hentailib", "manual": False,
                    "hidden": False, "missing": False, "downloaded_at": "2026-11-01 00:00:00",
                    "added_at": "2026-11-01 00:00:00", "url": f"https://hentailib.me/ru/{i}--t/read/v1/c{i}",
                }
                folder = dl / name
                _touch_pages(folder, 1)
                _source(folder, at="2026-11-01 00:00:00", sid=f"sid-{i}", url=chapters[name]["url"],
                        chapter=str(i), pages=1)
            bundle_names = names[:4]
            lib = {"version": 1, "projects": projects, "chapters": chapters,
                   "bundles": {"sb-keep": {"id": "sb-keep", "project": "p0", "title": "Том",
                                           "chapters": list(bundle_names),
                                           "created_at": "2026-01-02 00:00:00", "updated_at": "2026-01-02 00:00:00"}}}
            library.save(out, lib)
            got = library.migrate_chapter_entities(library.load(out), dl, out, backup=True)
            self.assertEqual(got["version"], 2)
            self.assertEqual(set(got["projects"]), set(projects))
            for name, row in chapters.items():
                self.assertEqual(got["chapters"][name]["project"], row["project"])
                self.assertEqual(got["chapters"][name]["volume"], row["volume"])
                self.assertIn(name, got["folder_index"])
            self.assertEqual(got["bundles"]["sb-keep"]["chapters"], bundle_names)
            self.assertLessEqual(len(got["chapter_entities"]), len(got["chapters"]))
            self.assertEqual(len(got["chapter_entities"]), 617)
            again = library.migrate_chapter_entities(got, dl, out, backup=False)
            self.assertEqual(again["bundles"]["sb-keep"]["chapters"], bundle_names)
            backups = list((out.parent).glob("library.json.bak-*-pre-chapter-ids"))
            self.assertEqual(len(backups), 1)

    def test_load_pre_migration_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "a4"
            out.mkdir()
            raw = {"version": 1, "projects": {"p": {"id": "p", "title": "Т", "volumes": []}},
                   "chapters": {"only": {"project": "p", "volume": None, "title": "Глава 1", "number": "1",
                                         "missing": False, "hidden": False}},
                   "bundles": {"b": {"id": "b", "project": "p", "chapters": ["only"]}}}
            library.save(out, raw)
            loaded = library.load(out)
            self.assertEqual(loaded["version"], 1)
            self.assertIn("only", loaded["chapters"])
            self.assertEqual(loaded["bundles"]["b"]["chapters"], ["only"])
            loaded["version"] = 2
            loaded["chapter_entities"] = {"folder:only": {"id": "folder:only", "current": "only", "versions": {}}}
            loaded["folder_index"] = {"only": {"chapter_id": "folder:only", "version_id": "only"}}
            loaded["extra_future"] = {"keep": True}
            library.save(out, loaded)
            again = library.load(out)
            self.assertIn("only", again["chapters"])
            self.assertEqual(again["bundles"]["b"]["chapters"], ["only"])
            self.assertEqual(again["chapter_entities"]["folder:only"]["current"], "only")


if __name__ == "__main__":
    unittest.main()
