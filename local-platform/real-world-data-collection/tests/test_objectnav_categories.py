"""Taxonomy deployment failures must not masquerade as missing recordings."""
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import objectnav_categories as taxonomy
from qc_workflow import QCWorkflow


class ObjectNavTaxonomyTests(unittest.TestCase):
    def setUp(self):
        taxonomy.categories.cache_clear()
        self.addCleanup(taxonomy.categories.cache_clear)

    def test_missing_taxonomy_has_specific_value_error(self):
        with patch.object(Path, "read_text", side_effect=FileNotFoundError("taxonomy asset missing")):
            with self.assertRaises(taxonomy.ObjectNavTaxonomyUnavailable) as raised:
                taxonomy.normalize_category({"category_id": 135})
        self.assertIsInstance(raised.exception, ValueError)
        self.assertNotIsInstance(raised.exception, OSError)
        self.assertIn("物体类别配置", str(raised.exception))
        self.assertIn("保留当前草稿", str(raised.exception))
        self.assertIsInstance(raised.exception.__cause__, FileNotFoundError)

    def test_unreadable_taxonomy_is_also_specific(self):
        with patch.object(Path, "read_text", side_effect=PermissionError("denied")):
            with self.assertRaises(taxonomy.ObjectNavTaxonomyUnavailable):
                taxonomy.categories()

    def test_invalid_json_is_reported_as_configuration_failure(self):
        with patch.object(Path, "read_text", return_value="not json"):
            with self.assertRaisesRegex(taxonomy.ObjectNavTaxonomyUnavailable, "配置损坏"):
                taxonomy.categories()

    def test_asset_repair_retries_without_restart(self):
        with patch.object(Path, "read_text", side_effect=FileNotFoundError()):
            with self.assertRaises(taxonomy.ObjectNavTaxonomyUnavailable):
                taxonomy.categories()
        # lru_cache must cache successful results only; repaired assets work on
        # the next call with no process restart or category substitution.
        self.assertEqual(len(taxonomy.categories()), 137)
        self.assertEqual(taxonomy.normalize_category({"category_id": 135})["category"], "SnackRack")
        self.assertEqual(taxonomy.normalize_category({"category_id": 136})["category"], "Trash")

    def test_unknown_ids_still_rejected(self):
        with self.assertRaisesRegex(ValueError, "unsupported ObjectNav category ID"):
            taxonomy.normalize_category({"category_id": 999})

    def test_custom_category_does_not_require_taxonomy_asset(self):
        with patch.object(Path, "read_text", side_effect=FileNotFoundError()) as read:
            row = taxonomy.normalize_category({"category_is_custom": True, "object_category_custom": "custom object"})
        self.assertEqual(row["category"], "custom object")
        self.assertTrue(row["category_is_custom"])
        read.assert_not_called()

    def test_complete_keeps_taxonomy_diagnostic_and_does_not_reconcile(self):
        workflow = QCWorkflow.__new__(QCWorkflow)
        workflow.qc = SimpleNamespace(complete_review=lambda *_: taxonomy.normalize_category({"category_id": 135}))
        workflow.reconcile = Mock()
        with patch.object(Path, "read_text", side_effect=FileNotFoundError()):
            with self.assertRaisesRegex(ValueError, "物体类别配置") as raised:
                workflow.complete("fixture", {}, {})
        self.assertNotIn("无法读取原始录制", str(raised.exception))
        workflow.reconcile.assert_not_called()

    def test_real_source_oserror_remains_blocked(self):
        workflow = QCWorkflow.__new__(QCWorkflow)
        workflow.qc = SimpleNamespace(complete_review=Mock(side_effect=FileNotFoundError("source.mcap missing")))
        workflow.reconcile = Mock()
        with self.assertRaisesRegex(ValueError, "无法读取原始录制"):
            workflow.complete("fixture", {}, {})
        workflow.reconcile.assert_not_called()


if __name__ == "__main__":
    unittest.main()
