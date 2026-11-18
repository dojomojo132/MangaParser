"""print.printer и остальные ключи print.* переживают чтение и запись настроек.

    python -m unittest print_layout.tests.print_settings_test
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from print_layout import duplex, fscache, jsonstore, pipeline, printing, server, site_requests, upscale


PRINT = {
    "printer": "p-live",
    "quality": "high",
    "mono": True,
    "descreen": False,
    "duplex": "manual",
    "back_order": "forward",
    "back_rotate": False,
    "offset_mm": {"x": 1.5, "y": -0.5},
    "back_offset_mm": {"x": 0.0, "y": 0.25},
    "auto_duplex_ok": True,
    "note": "не стирать",
}


def _cfg(tmp: Path) -> dict:
    return {
        "bot_webhook_url": "http://example.invalid/hook",
        "print": dict(PRINT),
        "pipeline": {"active_preset": "samsung-laser", "backend": "local"},
        "upscale": {"factor": 1.5},
        "layout": {"signature_sheets": 4},
    }


class PrintSettingsRoundtrip(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = self.root / "config.json"
        self.cfg.write_text(json.dumps(_cfg(self.root), ensure_ascii=False, indent=1), encoding="utf-8")
        self.old_config = site_requests.CONFIG
        self.old_pipe = pipeline.CFG_PATH
        self.old_up = upscale._cfg_path
        site_requests.CONFIG = self.cfg
        pipeline.CFG_PATH = self.cfg
        upscale._cfg_path = lambda: self.cfg
        fscache.clear()

    def tearDown(self) -> None:
        site_requests.CONFIG = self.old_config
        pipeline.CFG_PATH = self.old_pipe
        upscale._cfg_path = self.old_up
        fscache.clear()
        self.tmp.cleanup()

    def _disk(self) -> dict:
        fscache.invalidate(self.cfg)
        return json.loads(self.cfg.read_text(encoding="utf-8-sig"))

    def test_saves_keep_printer_and_other_print_keys(self) -> None:
        duplex.save_settings({"quality": "standard", "mono": False})
        pipeline.save_active_preset("gray-600")
        upscale.save_settings({"factor": 1.25})
        data = self._disk()
        pr = data["print"]
        self.assertEqual(pr["printer"], "p-live")
        self.assertEqual(pr["quality"], "standard")
        self.assertIs(pr["mono"], False)
        self.assertEqual(pr["offset_mm"], {"x": 1.5, "y": -0.5})
        self.assertEqual(pr["back_offset_mm"], {"x": 0.0, "y": 0.25})
        self.assertIs(pr["auto_duplex_ok"], True)
        self.assertEqual(pr["note"], "не стирать")
        self.assertEqual(pr["descreen"], False)
        self.assertEqual(data["bot_webhook_url"], "http://example.invalid/hook")
        self.assertEqual(data["pipeline"]["active_preset"], "gray-600")
        self.assertEqual(data["pipeline"]["backend"], "local")
        self.assertEqual(data["layout"]["signature_sheets"], 4)
        self.assertEqual(data["upscale"]["factor"], 1.25)
        self.assertEqual(duplex.settings()["printer"], "p-live")

    def test_bom_file_is_not_replaced_by_an_older_backup(self) -> None:
        body = json.dumps({"print": dict(PRINT)}, ensure_ascii=False).encode("utf-8")
        path = self.root / "panel.json"
        path.write_bytes(b"\xef\xbb\xbf" + body)
        bak = path.with_name(path.name + ".bak.1")
        bak.write_text(json.dumps({"print": {"quality": "standard"}}), encoding="utf-8")
        fscache.clear()
        data, warn, blocked = jsonstore.read_resilient(path)
        self.assertFalse(blocked)
        self.assertEqual(warn, "")
        self.assertEqual(data["print"]["printer"], "p-live")
        self.assertEqual(data["print"]["note"], "не стирать")
        disk = json.loads(path.read_text(encoding="utf-8-sig"))
        self.assertEqual(disk["print"]["printer"], "p-live")

    def test_pick_printer_uses_saved_id_and_does_not_guess(self) -> None:
        real = printing.list_printers
        printing.list_printers = lambda: [
            {"id": "p-live", "label": "Live", "name": "Live Printer", "available": True, "default": False},
            {"id": "p-other", "label": "Other", "name": "Other Printer", "available": True, "default": True},
        ]
        try:
            self.assertEqual(server.pick_printer({}), "Live Printer")
            self.assertEqual(server.pick_printer({"printer": "p-other"}), "Other Printer")
            with self.assertRaises(ValueError) as missing:
                server.pick_printer({"printer": "no-such"})
            self.assertIn("недоступен", str(missing.exception))
            duplex.save_settings({"printer": ""})
            with self.assertRaises(ValueError) as empty:
                server.pick_printer({})
            self.assertIn("не выбран", str(empty.exception))
            self.assertEqual(self._disk()["print"]["note"], "не стирать")
            self.assertNotIn("printer", self._disk()["print"])
        finally:
            printing.list_printers = real

    def test_broken_config_is_not_replaced_by_upscale_settings(self) -> None:
        self.cfg.write_text("{обрезано", encoding="utf-8")
        with self.assertRaises(ValueError):
            upscale.save_settings({"factor": 2})
        self.assertEqual(self.cfg.read_text(encoding="utf-8"), "{обрезано")


if __name__ == "__main__":
    unittest.main()
