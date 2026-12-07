"""Required annotation tags preserve legacy conversion inputs and approvals."""
from contextlib import closing
import copy
import json
import unittest

from qc_store import ANNOTATION_TAG_SCHEMA, validate_annotation_tags
from qc_conversion_worker import run_job
import test_qc_complete as completion_fixtures
import test_qc_workflow as workflow_fixtures


class RequiredTagTests(unittest.TestCase):
    setUp = workflow_fixtures.WorkflowTest.setUp
    tearDown = workflow_fixtures.WorkflowTest.tearDown
    request_body = completion_fixtures.CompletionTests.request_body

    def assert_not_submitted(self, body, report, message=None):
        with self.assertRaises(ValueError) as raised:
            self.workflow.complete("run1", body, self.reference)
        if message:
            self.assertIn(message, str(raised.exception))
        self.assertEqual(self.qc.document("run1", self.reference)["version"], 0)
        self.assertEqual(self.qc.report("run1"), report)
        self.assertIsNone(self.workflow.claim("must-stay-empty"))
        with closing(self.workflow._connect()) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)

    def test_profile_has_server_owned_complete_schema(self):
        schema = self.qc.profile()["annotation_tag_schema"]
        self.assertEqual(schema["version"], 1)
        self.assertEqual(len(schema["fields"]), 13)
        self.assertTrue(all(field["required"] for field in schema["fields"]))
        fields = {field["key"]: field for field in schema["fields"]}
        self.assertEqual(fields["scene_type"]["options"], [
            {"value": "xuehua_7f", "label": "雪花7F"},
            {"value": "xuehua_9f", "label": "雪花9F"},
            {"value": "home", "label": "家庭场景"}])
        self.assertEqual([item["value"] for item in fields["robot_type"]["options"]], ["EX001", "EX002"])
        schema["fields"].clear()
        self.assertEqual(len(self.qc.profile()["annotation_tag_schema"]["fields"]), 13)
        self.qc.profile_path.write_text(json.dumps({"name": "local", "annotation_tag_schema": {"version": 9}}))
        self.assertEqual(self.qc.profile()["annotation_tag_schema"], ANNOTATION_TAG_SCHEMA)

    def test_draft_can_be_incomplete_and_roundtrips_without_invented_no_answers(self):
        body = self.request_body()
        segment = body["document"]["segments"][0]
        segment["tags"] = {"turning_level": "  少量转弯  ", "difficult_obstacles": ["other"]}
        saved = self.qc.save_document("run1", {**body["document"], "expected_version": 0}, self.reference)
        reloaded = self.qc.document("run1", self.reference)["document"]
        self.assertEqual(saved, reloaded)
        self.assertEqual(reloaded["tag_schema_version"], 1)
        tags = reloaded["segments"][0]["tags"]
        self.assertEqual(tags["turning_level"], "少量转弯")
        for key in ("narrow_passage", "cross_room", "occlusion"):
            self.assertIsNone(tags[key])
        self.assertEqual(tags["difficult_obstacles_other"], "")
        self.assertEqual(reloaded["segments"][0]["instruction"], segment["instruction"])
        empty = copy.deepcopy(body["document"])
        empty["segments"][0]["tags"] = {}
        saved = self.qc.save_document("run1", {**empty, "expected_version": 1}, self.reference)
        self.assertIsNone(saved["segments"][0]["tags"]["narrow_passage"])
        self.assertIsNone(saved["segments"][0]["tags"]["cross_room"])

    def test_missing_each_required_tag_cannot_approve_or_enqueue(self):
        baseline = self.request_body()
        report = self.qc.report("run1")
        for field in ANNOTATION_TAG_SCHEMA["fields"]:
            with self.subTest(field=field["key"]):
                body = copy.deepcopy(baseline)
                del body["document"]["segments"][0]["tags"][field["key"]]
                self.assert_not_submitted(body, report, field["label"])

    def test_missing_or_invalid_schema_requires_refresh_without_approval(self):
        baseline = self.request_body()
        report = self.qc.report("run1")
        for value in (None, 0, 2, True, "1"):
            with self.subTest(value=value):
                body = copy.deepcopy(baseline)
                body["document"]["tag_schema_version"] = value
                self.assert_not_submitted(body, report, "刷新")

    def test_blank_or_invalid_values_cannot_approve_or_enqueue(self):
        baseline = self.request_body()
        report = self.qc.report("run1")
        invalid = {"trajectory_length": ["0–5m", ""], "trajectory_type": ["T"],
                   "turning_level": ["   "], "obstacle_count": ["\n\t"],
                   "scene_type": ["office", "雪花7F"], "task_label": ["   "],
                   "robot_type": ["381", "EX003"], "lighting": ["unknown", "自然光"],
                   "brightness": ["unknown", "mixed"], "narrow_passage": ["否", 0],
                   "cross_room": ["false", 1], "occlusion": ["是", 0],
                   "difficult_obstacles": [[], ["none", "carpet"], ["unknown"], ["carpet", "carpet"], "none"]}
        for key, values in invalid.items():
            for value in values:
                with self.subTest(field=key, value=value):
                    body = copy.deepcopy(baseline)
                    body["document"]["segments"][0]["tags"][key] = value
                    self.assert_not_submitted(body, report)

    def test_other_obstacle_requires_text_and_multiselect_is_preserved(self):
        body = self.request_body()
        tags = body["document"]["segments"][0]["tags"]
        tags["difficult_obstacles"] = ["carpet", "other"]
        tags["difficult_obstacles_other"] = "   "
        self.assert_not_submitted(body, self.qc.report("run1"), "其他困难障碍物")
        tags["difficult_obstacles_other"] = "  透明隔断  "
        result = self.workflow.complete("run1", body, self.reference)
        self.assertEqual(result["workflow"]["status"], "queued")
        actual = result["document"]["segments"][0]["tags"]
        self.assertEqual(actual["difficult_obstacles"], ["carpet", "other"])
        self.assertEqual(actual["difficult_obstacles_other"], "透明隔断")

    def test_false_zero_and_reflection_complete_preserve_conversion_inputs(self):
        body = self.request_body()
        segment = body["document"]["segments"][0]
        segment["tags"].update(brightness="mixed_reflection", task_label="接近目标并观察")
        original = copy.deepcopy(segment)
        result = self.workflow.complete("run1", body, self.reference)
        self.assertTrue(result["qc_completed"])
        saved = result["document"]["segments"][0]
        for key in ("instruction", "markers", "task_type", "quality"):
            self.assertEqual(saved[key], original[key], key)
        for key, value in original["review"].items():
            self.assertEqual(saved["review"][key], value, key)
        for key in ("narrow_passage", "cross_room", "occlusion"):
            self.assertIs(saved["tags"][key], False)
        self.assertEqual(saved["tags"]["obstacle_count"], "0")
        payload = self.workflow._payload("run1", self.reference)
        self.assertEqual(payload["segments"][0]["tags"], saved["tags"])
        self.assertEqual(self.qc.document("run1", self.reference)["document"], result["document"])

    def test_qualification_revalidates_current_tags_without_relaxing_navigation(self):
        result = self.workflow.complete("run1", self.request_body(), self.reference)
        doc = copy.deepcopy(result["document"])
        del doc["segments"][0]["tags"]["occlusion"]
        with self.assertRaisesRegex(ValueError, "视线是否遮挡"):
            self.workflow._qualification("run1", self.reference, doc, result["report"])
        for field, value in (("instruction", ""), ("task_type", "PersonFollowing")):
            doc = copy.deepcopy(result["document"])
            doc["segments"][0][field] = value
            with self.assertRaises(ValueError):
                self.workflow._qualification("run1", self.reference, doc, result["report"])

    def test_legacy_approved_and_converted_records_remain_valid_without_new_tags(self):
        document = workflow_fixtures.WorkflowTest.approve(self)
        self.assertNotIn("tag_schema_version", document)
        self.assertNotIn("trajectory_length", document["segments"][0]["tags"])
        state = self.workflow.reconcile("run1", self.reference)
        self.assertEqual(state["status"], "queued")
        job = self.workflow.claim("legacy-worker")
        self.assertTrue(run_job(self.workflow, job, runner=lambda *args, **kw: workflow_fixtures.WorkflowTest.fake_runner(self, *args, **kw)))
        self.assertEqual(self.workflow.reconcile("run1", self.reference)["status"], "succeeded")
        self.assertTrue(self.workflow.completion_state("run1")["qc_completed"])


if __name__ == "__main__":
    unittest.main()
