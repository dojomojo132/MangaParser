"""Допечатка по выбранным сторонам: обе стороны идут обычным дуплексом, одна — только она.

back_order только читается. Настройка печати не записывается.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from print_layout.duplex import selection_plan, settings, _cfg_path


class SelectionPlanTests(unittest.TestCase):
    def test_empty_is_an_error(self):
        with self.assertRaises(ValueError):
            selection_plan([])

    def test_only_fronts(self):
        plan = selection_plan([1, 5, 3], "reverse")
        self.assertEqual(plan["kind"], "front")
        self.assertEqual(plan["front_leaves"], [1, 2, 3])
        self.assertEqual(plan["back_leaves"], [])
        self.assertEqual(plan["paper"], 3)
        self.assertIn("только лица", plan["summary"])
        self.assertIn("1, 2, 3", plan["summary"])
        self.assertNotIn("переворот", plan["summary"])
        self.assertIsNone(plan["split"])

    def test_only_backs_follow_back_order_in_the_text(self):
        fwd = selection_plan([2, 6], "forward")
        rev = selection_plan([2, 6], "reverse")
        self.assertEqual(fwd["kind"], "back")
        self.assertEqual(fwd["back_leaves"], [1, 3])
        self.assertIn("только обороты", fwd["summary"])
        self.assertIn("прямом порядке", fwd["summary"])
        self.assertIn("последнего", rev["summary"])
        self.assertEqual(rev["back_order"], "reverse")

    def test_both_sides_use_duplex_split_and_keep_back_order(self):
        fwd = selection_plan([1, 2, 3, 4], "forward")
        rev = selection_plan([1, 2, 3, 4], "reverse")
        self.assertEqual(fwd["kind"], "both")
        self.assertEqual(fwd["paper"], 2)
        self.assertIn("сначала лица", fwd["summary"])
        self.assertIn("переворота", fwd["summary"])
        self.assertIn("в порядке лиц", fwd["summary"])
        self.assertEqual(fwd["split"]["fronts"], [1, 3])
        self.assertEqual(fwd["split"]["backs"], [2, 4])
        self.assertEqual(rev["split"]["backs"], [4, 2])
        self.assertIn("последнего", rev["summary"])
        self.assertEqual(fwd["back_order"], "forward")

    def test_one_missing_side_does_not_invent_a_print(self):
        plan = selection_plan([1, 2, 3], "forward")
        self.assertEqual(plan["kind"], "both")
        self.assertEqual(plan["leaves"], [1, 2])
        self.assertEqual(plan["paper"], 2)
        self.assertEqual(plan["split"]["fronts"], [1, 3])
        self.assertEqual(plan["split"]["backs"], [2])
        self.assertTrue(plan["notes"])

    def test_words(self):
        self.assertIn("1 лист", selection_plan([1])["summary"])
        self.assertIn("2 листа", selection_plan([1, 3])["summary"])
        self.assertIn("5 листов", selection_plan([1, 3, 5, 7, 9])["summary"])

    def test_back_order_setting_is_not_written(self):
        path = _cfg_path()
        existed = path.is_file()
        before = settings().get("back_order")
        selection_plan([1, 2, 4], "reverse")
        self.assertEqual(settings().get("back_order"), before)
        self.assertEqual(path.is_file(), existed)
        self.assertNotEqual(selection_plan([2], "reverse")["back_order"], "written")


if __name__ == "__main__":
    unittest.main()
