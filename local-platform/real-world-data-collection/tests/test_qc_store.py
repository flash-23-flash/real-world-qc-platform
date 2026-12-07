import tempfile
import unittest
from pathlib import Path

from qc_store import QCConflict, QCStore, validate_segment
from objectnav_categories import categories


class QCStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.dataset, self.cache, self.qc = root / "dataset", root / "cache", root / "qc"
        self.dataset.mkdir(); self.cache.mkdir()
        self.store = QCStore(self.qc, self.dataset, self.cache)
        self.ref = {"episode_id": "e", "run_id": "run", "robot_id": "robot", "source_ref": "raw/r/d/run", "source_episode_sha256": "sha"}

    def tearDown(self):
        self.temp.cleanup()

    def test_optimistic_document_and_publish(self):
        first = self.store.save_document("run", {"expected_version": 0, "status": "approved", "segments": [{"id": "s", "task_type": "ObjectNav", "nav_start": 0, "nav_stop": 2, "object_category": "cup", "quality": "normal", "status": "approved"}]}, self.ref)
        self.assertEqual(first["version"], 1)
        with self.assertRaises(QCConflict):
            self.store.save_document("run", {"expected_version": 0, "segments": []}, self.ref)
        report = {"overall_status": "pass", "mode": "full", "checks": [], "manual_checks": []}
        manifest = self.store.publish("run", self.ref, report, "test")
        self.assertEqual(manifest["label"], "test")
        self.assertTrue((self.qc / "versions" / manifest["version_id"] / "manifest.json").is_file())

    def test_browser_object_and_person_fields_roundtrip(self):
        object_segment = validate_segment({"task_type": "ObjectNav", "stop_object_visible": True,
                                           "stop_reachable": True})
        self.assertTrue(object_segment["object_visible"])
        self.assertTrue(object_segment["object_reachable"])
        person = validate_segment({"task_type": "PersonFollowing", "person_target_id": "person-01",
                                   "person_upper": "yellow shirt", "person_lower": "black trousers"})
        self.assertEqual(person["person"]["target_id"], "person-01")
        self.assertEqual(person["person_target_id"], "person-01")

    def test_office_and_corridor_room_types_persist(self):
        for room in ("office", "corridor"):
            for canonical in (False, True):
                with self.subTest(room_type=room, canonical=canonical):
                    segment = {"id": "nav", "task_type": "PointNav"}
                    segment.update({"tags": {"room_types": [room]}} if canonical else {"room_type": room})
                    sid = f"{room}-{canonical}"
                    saved = self.store.save_document(sid, {"expected_version": 0,
                                                          "status": "draft", "segments": [segment]}, self.ref)
                    loaded = self.store.document(sid, self.ref)
                    self.assertEqual(saved["version"], loaded["version"])
                    restored = loaded["document"]["segments"][0]
                    self.assertEqual(restored["room_type"], room)
                    self.assertEqual(restored["tags"]["room_types"], [room])

    def test_full_objectnav_taxonomy_roundtrip(self):
        rows = categories()
        self.assertEqual(list(rows), list(range(137)))
        self.assertEqual(rows[131]["en"], "Airpurifier")
        self.assertEqual(rows[134]["zh"], "充电桩")
        self.assertEqual(rows[135], {"id": 135, "en": "SnackRack", "zh": "零食架"})
        self.assertEqual(rows[136], {"id": 136, "en": "Trash", "zh": "垃圾"})
        self.assertEqual(rows[129], {"id": 129, "en": "Litter", "zh": "散落垃圾"})
        for category_id, entry in rows.items():
            with self.subTest(category_id=category_id):
                segment = {"task_type": "ObjectNav", "category_id": category_id, "category": entry["en"]}
                value = validate_segment(segment)
                self.assertEqual(value["category"], entry["en"])
                self.assertEqual(value["object_category_id"], category_id)
                self.assertEqual(value["category_en"], entry["en"])
                self.assertEqual(value["category_zh"], entry["zh"])
                self.assertFalse(value["category_is_custom"])
                self.assertEqual(validate_segment(value), value)
        saved = self.store.save_document("taxonomy", {"expected_version": 0, "segments": [
            {"task_type": "ObjectNav", "object_category_id": 7, "object_category": "椅子"}]}, self.ref)
        self.assertEqual(saved["segments"][0]["category"], "Chair")
        self.assertEqual(self.store.document("taxonomy", self.ref)["document"]["segments"], saved["segments"])

    def test_legacy_categories_remain_free_text_and_custom_survives(self):
        for name in ("chair", "Chair", "紫色多边形展台"):
            value = validate_segment({"task_type": "ObjectNav", "object_category": name})
            self.assertEqual(value["category"], name)
            self.assertIsNone(value["category_id"])
            self.assertTrue(value["category_is_custom"])
            self.assertEqual(value["object_category_custom"], name)
            self.assertEqual(validate_segment(value), value)
        switched = validate_segment({"task_type": "ObjectNav", "category_id": 7,
                                     "object_category_custom": "紫色多边形展台"})
        self.assertEqual(switched["object_category_custom"], "紫色多边形展台")
        self.assertEqual(switched["category"], "Chair")

    def test_trash_category_persists_as_distinct_taxonomy_entry(self):
        saved = self.store.save_document("trash", {"expected_version": 0, "segments": [
            {"id": "nav", "task_type": "ObjectNav", "object_category_id": 136,
             "object_category": "垃圾", "instruction": "导航到垃圾前"}]}, self.ref)
        restored = self.store.document("trash", self.ref)["document"]["segments"][0]
        self.assertEqual(restored["category_id"], 136)
        self.assertEqual(restored["category"], "Trash")
        self.assertEqual(restored["category_zh"], "垃圾")
        self.assertFalse(restored["category_is_custom"])
        self.assertEqual(restored, saved["segments"][0])

    def test_separate_manipulation_instruction_persists_across_task_switch(self):
        segment = {"id": "nav", "task_type": "ObjectNav", "category_id": 135,
                   "instruction": "导航到零食架前", "manipulation_instruction": " 从零食架拿一包饼干放入篮子 "}
        saved = self.store.save_document("snack", {"expected_version": 0, "segments": [segment]}, self.ref)
        restored = self.store.document("snack", self.ref)["document"]["segments"][0]
        self.assertEqual(restored["instruction"], "导航到零食架前")
        self.assertEqual(restored["manipulation_instruction"], "从零食架拿一包饼干放入篮子")
        self.assertEqual(restored["category"], "SnackRack")
        restored["task_type"] = "PointNav"
        saved = self.store.save_document("snack", {"expected_version": saved["version"], "segments": [restored]}, self.ref)
        restored = self.store.document("snack", self.ref)["document"]["segments"][0]
        self.assertEqual(restored["manipulation_instruction"], "从零食架拿一包饼干放入篮子")
        self.assertEqual(validate_segment(restored), restored)

    def test_manipulation_instruction_optional_never_inferred_and_validated(self):
        for task in ("ObjectNav", "PointNav", "PersonFollowing"):
            with self.subTest(task=task):
                result = validate_segment({"task_type": task, "instruction": "导航后拿起杯子"})
                self.assertEqual(result["manipulation_instruction"], "")
        for value in (42, {}, ["pick"], "x" * 16001, "pick\x00cup"):
            with self.subTest(value=repr(value)[:30]), self.assertRaisesRegex(ValueError, "manipulation_instruction"):
                validate_segment({"task_type": "ObjectNav", "manipulation_instruction": value})

    def test_legacy_operation_marker_order_is_preserved_without_blocking_draft(self):
        for index, markers in enumerate((
                {"Nav_Start": 3, "Nav_Stop": 9, "Manu_Start": 0, "Manu_Stop": 0},
                {"Nav_Start": 3, "Nav_Stop": 9, "Manu_Start": 5, "Manu_Stop": 4},
                {"Nav_Start": 3, "Nav_Stop": 9, "Manu_Start": None, "Manu_Stop": 2})):
            with self.subTest(markers=markers):
                sid = f"operation-{index}"
                saved = self.store.save_document(sid, {"expected_version": 0, "segments": [
                    {"id": "nav", "task_type": "PointNav", "markers": markers}]}, self.ref)
                restored = self.store.document(sid, self.ref)["document"]["segments"][0]
                self.assertEqual(restored["markers"], markers)
                self.assertEqual(restored["manu_start"], markers["Manu_Start"])
                self.assertEqual(restored["manu_stop"], markers["Manu_Stop"])
                self.assertEqual(saved["segments"][0], restored)

    def test_marker_numbers_are_still_finite_and_nonnegative(self):
        for marker in ("Nav_Start", "Nav_Stop", "Manu_Start", "Manu_Stop"):
            for value in (-1, float("nan"), float("inf"), float("-inf")):
                with self.subTest(marker=marker, value=value), self.assertRaises(ValueError):
                    validate_segment({"task_type": "PointNav", "markers": {marker: value}})

    def test_optional_obstacle_counts_remain_unknown_not_zero(self):
        for fields in ({"dynamic_obstacle_count": None, "static_obstacle_count": None},
                       {"tags": {"dynamic_obstacles": None, "static_obstacles": None}}):
            with self.subTest(fields=fields):
                segment = validate_segment({"task_type": "PointNav", **fields})
                self.assertIsNone(segment["tags"]["dynamic_obstacles"])
                self.assertIsNone(segment["tags"]["static_obstacles"])
                self.assertIsNone(segment["dynamic_obstacle_count"])
                self.assertEqual(validate_segment(segment), segment)

    def test_store_never_accepts_client_supplied_relaxed_policy(self):
        saved = self.store.save_document("forged-policy", {"expected_version": 0,
            "review_policy": "human-confirm-v2", "status": "approved", "operator": "client",
            "segments": [{"id": "nav", "task_type": "PointNav", "quality": "pending",
                          "nav_start": 1, "nav_stop": 2, "status": "approved"}]}, self.ref)
        self.assertNotEqual(saved.get("review_policy"), "human-confirm-v2")

    def test_objectnav_id_name_validation(self):
        invalid = [{"category_id": 999}, {"category_id": True}, {"category_id": "7"},
                   {"category_id": 7, "object_category_id": 8},
                   {"category_id": 7, "object_category": "Table"},
                   {"category_id": 7, "category_en": "chair"},
                   {"category_id": 7, "category_zh": "桌子"},
                   {"category_id": 7, "category_is_custom": True},
                   {"object_category": "cup", "category": "chair"}]
        for row in invalid:
            with self.subTest(row=row), self.assertRaises(ValueError):
                validate_segment({"task_type": "ObjectNav", **row})

    def test_custom_empty_is_draft_only_and_unset_can_keep_last_custom_text(self):
        empty = {"task_type": "ObjectNav", "category_is_custom": True, "object_category_custom": ""}
        self.assertEqual(validate_segment(empty)["category"], "")
        with self.assertRaises(ValueError):
            validate_segment({**empty, "status": "approved"})
        with self.assertRaises(ValueError):
            self.store.save_document("empty", {"expected_version": 0, "status": "approved",
                                              "segments": [empty]}, self.ref)
        unset = validate_segment({"task_type": "ObjectNav", "category_is_custom": False,
                                  "category": "", "object_category_custom": "保留的旧类别"})
        self.assertEqual(unset["category"], "")
        self.assertEqual(unset["object_category_custom"], "保留的旧类别")
        self.assertEqual(validate_segment(unset), unset)

    def test_report_review_revision_and_rescan_protection(self):
        first = self.store.save_report("run", {"mode": "full", "overall_status": "needs_review",
                                               "checks": [{"status": "pass"}], "manual_checks": []})
        request = {"reviewer": "reviewer", "approved": True, "expected_revision": first["report_revision"]}
        second = self.store.save_report("run", {"mode": "full", "overall_status": "running", "checks": []})
        with self.assertRaises(ValueError):
            self.store.review_report("run", request)
        self.assertEqual(self.store.report("run")["report_revision"], second["report_revision"])
        third = self.store.save_report("run", {"mode": "full", "overall_status": "needs_review",
                                               "checks": [{"status": "pass"}], "manual_checks": []})
        with self.assertRaises(QCConflict):
            self.store.review_report("run", request)
        request["expected_revision"] = third["report_revision"]
        self.assertEqual(self.store.review_report("run", request)["overall_status"], "pass")


if __name__ == "__main__":
    unittest.main()
