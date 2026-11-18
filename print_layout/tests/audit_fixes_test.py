"""Счётчик кеша, сборка A4, library.json и ключ страницы склейки.

    python print_layout/tests/audit_fixes_test.py
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from PIL import Image

from print_layout import jsonstore, library, pipeline
from print_layout.layout import Options
from print_layout.pipe_layout import geometry


def _png(path: Path, w: int, h: int, color: int = 40) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("L", (w, h), color).save(path)


def _reset_memo() -> None:
    pipeline._SRC_MEMO.clear()
    pipeline._SRC_MEMO_ROOT[0] = None
    pipeline._SRC_MEMO_DIRTY[0] = 0


def _units(group: list[dict]) -> list[str]:
    out = []
    for rec in group:
        name = Path(rec["src"]).name
        if not out or out[-1] != name:
            out.append(name)
    return out


class CacheCounterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cache = pipeline.PipelineCache(self.root / "cache")
        os.environ["MANGAPARSER_PIPELINE_CACHE"] = str(self.cache.root)
        _reset_memo()

    def tearDown(self) -> None:
        os.environ.pop("MANGAPARSER_PIPELINE_CACHE", None)
        _reset_memo()
        self.tmp.cleanup()

    def _ready(self, src: Path) -> str:
        cfg = pipeline.proc_cfg()
        preset = pipeline.get_preset(cfg, "samsung-laser")
        steps = pipeline.page_steps_fp(preset, cfg)
        digest = pipeline.src_sha1(self.cache, src)
        blob = self.root / "final" / (src.parent.name + "-" + src.name)
        _png(blob, 8, 12, 20)
        rec = {
            "src": str(src), "final_path": str(blob), "page_key": "legacy/" + src.name,
            "page_id": src.stem, "side": None, "cache": {"index": "hit"},
        }
        self.cache.write_index(pipeline.index_key(digest, steps), [rec], src_hash=digest, steps_fp=steps)
        return digest

    def test_hash_is_on_disk_before_the_job_ends(self) -> None:
        src = self.root / "ch1" / "001.png"
        _png(src, 10, 16)
        digest = pipeline.src_sha1(self.cache, src)
        memo_path = self.cache.root / "index" / "_src_sha1.json"
        self.assertTrue(memo_path.is_file(), "индекс пути должен писаться сразу, не в конце задания")
        saved = json.loads(memo_path.read_text(encoding="utf-8"))
        self.assertEqual(saved[str(src)]["sha1"], digest)
        _reset_memo()
        self.assertEqual(pipeline.src_sha1(self.cache, src, compute=False), digest)

    def test_mtime_change_does_not_zero_the_counter(self) -> None:
        a = self.root / "ch1" / "001.png"
        b = self.root / "ch2" / "001.png"
        _png(a, 10, 16, 10)
        _png(b, 10, 16, 200)
        self._ready(a)
        later = time.time() + 3600
        os.utime(a, (later, later))
        _reset_memo()
        status = pipeline.pages_status([a, b], chapter="bundle-1", preset="samsung-laser")
        self.assertEqual(status["total"], 2)
        self.assertEqual(status["done"], 1, status)
        self.assertIn("ch2/001.png", status["missing"])

    def test_two_chapters_do_not_share_a_processed_flag(self) -> None:
        a = self.root / "ch1" / "001.png"
        b = self.root / "ch2" / "001.png"
        _png(a, 10, 16, 10)
        _png(b, 12, 18, 200)
        self._ready(a)
        self._ready(b)
        _reset_memo()
        both = pipeline.pages_status([a, b], chapter="bundle-1", preset="samsung-laser")
        self.assertEqual(both["done"], 2)
        only = pipeline.pages_status([b], chapter="bundle-1", preset="samsung-laser")
        self.assertEqual(only["done"], 1)


class SheetPlanTest(unittest.TestCase):
    def _rec(self, src: Path, *, side: str | None, hit: bool) -> dict:
        return {
            "src": str(src),
            "final_path": str(src if not hit else src.with_name(src.stem + "-final.png")),
            "page_id": src.stem + (f"_{side}" if side else ""),
            "side": side,
            "src_size": [20, 10] if side else [10, 16],
            "cache": {"index": "hit"} if hit else {"index": "miss", "skipped": "cache_only"},
        }

    def test_cover_and_spread_follow_the_ordinary_rules(self) -> None:
        cover = Path("book/cover.png")
        wide = Path("ch/002.png")
        p1 = Path("ch/001.png")
        p2 = Path("ch/003.png")
        recs = [self._rec(wide, side="L", hit=True), self._rec(wide, side="R", hit=True),
                self._rec(p1, side=None, hit=True), self._rec(p2, side=None, hit=True)]
        opts = Options(spreads_alone=True, cover="first")
        groups = pipeline.plan_a4_sheets([cover, p1, wide, p2], recs, opts)
        self.assertEqual(_units(groups[0])[0], "cover.png")
        self.assertEqual([_units(g) for g in groups], [["cover.png", "001.png"], ["002.png"], ["003.png"]])
        alone = pipeline.plan_a4_sheets([p1, wide, p2], recs, Options(spreads_alone=True, cover="none"))
        self.assertEqual([_units(g) for g in alone], [["001.png"], ["002.png"], ["003.png"]])
        paired = pipeline.plan_a4_sheets([p1, wide, p2], recs, Options(spreads_alone=False, cover="none"))
        self.assertEqual([_units(g) for g in paired], [["001.png", "002.png"], ["003.png"]])

    def test_incomplete_cache_does_not_build_a_shifted_pair(self) -> None:
        wide = Path("ch/002.png")
        nxt = Path("ch/003.png")
        recs = [self._rec(wide, side="L", hit=True), self._rec(wide, side="R", hit=True),
                self._rec(nxt, side=None, hit=False)]
        with self.assertRaises(pipeline.CacheIncomplete) as caught:
            pipeline.plan_a4_sheets([wide, nxt], recs, Options(spreads_alone=True))
        self.assertIn("003.png", str(caught.exception))
        self.assertIn("Обработать", str(caught.exception))

    def test_try_build_stops_before_a_manifest(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            chapter = root / "ch"
            page = chapter / "001.png"
            _png(page, 8, 12)
            orig = pipeline.process_files

            def fake(files, **_k):
                return [self._rec(Path(p), side=None, hit=False) for p in files]

            pipeline.process_files = fake
            try:
                with self.assertRaises(pipeline.CacheIncomplete):
                    pipeline.try_build_chapter(
                        chapter, root / "out", [page],
                        Options(size="max_a4", imposition="normal", cover="none"),
                        log=lambda *_a, **_k: None,
                    )
            finally:
                pipeline.process_files = orig
            self.assertFalse((root / "out" / chapter.name / "manifest.json").exists())
        finally:
            tmp.cleanup()

    def test_geometry_reads_panel_glue_and_margin(self) -> None:
        base = geometry(600)
        moved = geometry(600, glue_mm=9, margin_mm=12)
        self.assertNotEqual(base.gg, moved.gg)
        self.assertNotEqual(base.ml, moved.ml)
        opts = Options(size="max_a4", glue_mm=9, margin_mm=12)
        got = pipeline.sheet_geometry(opts, dpi=600)
        self.assertEqual(got.gg, moved.gg)
        self.assertEqual(got.ml, moved.ml)


class LibraryStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name) / "print_out" / "a4"
        self.out.mkdir(parents=True)
        library._BLOCKED.clear()
        library._WARN.update(text="", path="")

    def tearDown(self) -> None:
        library._BLOCKED.clear()
        library._WARN.update(text="", path="")
        self.tmp.cleanup()

    def _lib(self, title: str, bundle: str) -> dict:
        return {
            "version": 1,
            "projects": {"p": {"id": "p", "title": title, "volumes": []}},
            "chapters": {},
            "bundles": {"b": {"id": "b", "title": bundle, "chapters": ["ch1"]}},
        }

    def test_corrupt_file_restores_backup_and_keeps_the_broken_copy(self) -> None:
        library.save(self.out, self._lib("Старый", "С-1"))
        library.save(self.out, self._lib("Новый", "С-2"))
        path = library.lib_path(self.out)
        path.write_text("{обрезано", encoding="utf-8")
        loaded = library.load(self.out)
        self.assertEqual(loaded["projects"]["p"]["title"], "Старый")
        self.assertEqual(loaded["bundles"]["b"]["title"], "С-1")
        broken = list(path.parent.glob("library.json.broken-*"))
        self.assertTrue(broken, "битый файл должен остаться рядом")
        self.assertTrue(broken[0].is_file())
        self.assertIn("поврежд", library.last_warning())
        self.assertIn("projects", json.loads(path.read_text(encoding="utf-8")))

    def test_corrupt_without_backup_is_not_replaced_by_empty(self) -> None:
        path = library.lib_path(self.out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{обрезано", encoding="utf-8")
        loaded = library.load(self.out)
        self.assertEqual(loaded["bundles"], {})
        self.assertEqual(path.read_text(encoding="utf-8"), "{обрезано")
        library.save(self.out, loaded)
        self.assertEqual(path.read_text(encoding="utf-8"), "{обрезано")
        self.assertTrue(library.last_warning())

    def test_several_backups_and_atomic_replace(self) -> None:
        path = library.lib_path(self.out)
        for i in range(7):
            library.save(self.out, self._lib(f"T{i}", f"B{i}"))
        self.assertFalse(path.with_name(path.name + ".part").exists())
        names = sorted(p.name for p in path.parent.glob("library.json.bak.*"))
        self.assertEqual(names, [f"library.json.bak.{i}" for i in range(1, 6)])
        prev = json.loads((path.parent / "library.json.bak.1").read_text(encoding="utf-8"))
        self.assertEqual(prev["projects"]["p"]["title"], "T5")
        path.write_text("не json", encoding="utf-8")
        loaded = library.load(self.out)
        self.assertEqual(loaded["projects"]["p"]["title"], "T5")


class PageKeyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cache = pipeline.PipelineCache(self.root / "cache")
        os.environ["MANGAPARSER_PIPELINE_CACHE"] = str(self.cache.root)
        _reset_memo()

    def tearDown(self) -> None:
        os.environ.pop("MANGAPARSER_PIPELINE_CACHE", None)
        _reset_memo()
        self.tmp.cleanup()

    def test_bundle_pages_with_the_same_name_do_not_share_a_key(self) -> None:
        a = self.root / "ch1" / "001.png"
        b = self.root / "ch2" / "001.png"
        _png(a, 8, 12, 1)
        _png(b, 8, 12, 2)
        ka = pipeline.page_key_of("bundle", a.name, a)
        kb = pipeline.page_key_of("bundle", b.name, b)
        self.assertEqual(ka, "ch1/001.png")
        self.assertEqual(kb, "ch2/001.png")
        self.assertNotEqual(
            pipeline.claim_path(self.cache, "bundle", "001.png", src=a),
            pipeline.claim_path(self.cache, "bundle", "001.png", src=b),
        )
        self.cache.set_page_preset("ch1/001.png", "gray-600")
        self.cache.set_page_preset("bundle/001.png", "gray-600")
        self.assertEqual(pipeline.page_preset_for(a, "bundle", "samsung-laser", self.cache), "gray-600")
        self.assertEqual(pipeline.page_preset_for(b, "bundle", "samsung-laser", self.cache), "samsung-laser")

    def test_old_content_hash_still_counts_after_the_key_change(self) -> None:
        src = self.root / "ch1" / "001.png"
        _png(src, 10, 16, 30)
        cfg = pipeline.proc_cfg()
        preset = pipeline.get_preset(cfg, "samsung-laser")
        steps = pipeline.page_steps_fp(preset, cfg)
        digest = pipeline.sha1_file(src)
        blob = self.root / "blob.png"
        _png(blob, 8, 8, 5)
        self.cache.write_index(
            pipeline.index_key(digest, steps),
            [{"src": str(src), "final_path": str(blob), "page_key": "bundle/001.png", "page_id": "001"}],
            src_hash=digest, steps_fp=steps,
        )
        memo = self.cache.root / "index" / "_src_sha1.json"
        memo.parent.mkdir(parents=True, exist_ok=True)
        size = src.stat().st_size
        memo.write_text(json.dumps({str(src): {"sig": f"{size}|1", "sha1": digest}}), encoding="utf-8")
        os.utime(src, (time.time() + 5000, time.time() + 5000))
        _reset_memo()
        status = pipeline.pages_status([src], chapter="bundle", preset="samsung-laser")
        self.assertEqual(status["done"], 1, status)
        got = pipeline.process_source(
            src, preset_name="samsung-laser", cfg=cfg, cache=self.cache, chapter="bundle",
            page_key=pipeline.page_key_of("bundle", src.name, src), cache_only=True,
        )
        self.assertEqual(got[0]["cache"].get("index"), "hit")
        self.assertEqual(got[0]["page_key"], "ch1/001.png")

    def test_dead_claim_on_this_machine_is_free_immediately(self) -> None:
        src = self.root / "ch1" / "001.png"
        _png(src, 8, 12)
        path = pipeline.claim_path(self.cache, "bundle", "001.png", src=src)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "host": socket.gethostname(), "pid": 2**30, "at": time.time(),
        }), encoding="utf-8")
        legacy = pipeline.legacy_claim_path(self.cache, "bundle", "001.png")
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_text(json.dumps({
            "host": socket.gethostname(), "pid": 2**30, "at": time.time(),
        }), encoding="utf-8")
        t0 = time.time()
        self.assertTrue(pipeline.try_claim(self.cache, "bundle", "001.png", src=src))
        self.assertLess(time.time() - t0, 2.0)
        self.assertFalse(legacy.is_file())

    def test_live_other_process_keeps_the_claim(self) -> None:
        src = self.root / "ch1" / "001.png"
        _png(src, 8, 12)
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            path = pipeline.claim_path(self.cache, "ch1", "001.png", src=src)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({
                "host": socket.gethostname(), "pid": proc.pid, "at": time.time(),
            }), encoding="utf-8")
            self.assertFalse(pipeline.try_claim(self.cache, "ch1", "001.png", src=src))
        finally:
            proc.kill()
            proc.wait(timeout=5)
        self.assertTrue(pipeline.try_claim(self.cache, "ch1", "001.png", src=src))


class SummaryJsonTest(unittest.TestCase):
    def test_session_and_memo_survive_a_torn_write(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            session = root / ".print_session.json"
            jsonstore.write_json(session, {"active": {"sheet": 4}, "history": [1]})
            jsonstore.write_json(session, {"active": {"sheet": 5}, "history": [1, 2]})
            session.write_text("{", encoding="utf-8")
            data, warn, blocked = jsonstore.read_resilient(session)
            self.assertEqual(data["active"]["sheet"], 4)
            self.assertFalse(blocked)
            self.assertTrue(warn)
            self.assertTrue(list(root.glob(".print_session.json.broken-*")))
            fresh = root / "empty.json"
            fresh.write_text("{", encoding="utf-8")
            data, warn, blocked = jsonstore.read_resilient(fresh)
            self.assertIsNone(data)
            self.assertTrue(blocked)
            self.assertEqual(fresh.read_text(encoding="utf-8"), "{")
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
