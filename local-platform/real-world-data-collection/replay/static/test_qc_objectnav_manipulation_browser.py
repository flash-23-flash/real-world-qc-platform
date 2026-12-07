"""Mock-only regression tests for separate ObjectNav manipulation language."""
import unittest

from playwright.sync_api import expect
import test_qc_collaboration_browser as fixtures


class ObjectNavManipulationBrowserTest(unittest.TestCase):
    # Reuse the isolated API/static fixture without inheriting its test methods.
    setUpClass = classmethod(fixtures.SharedQCFrontendTest.setUpClass.__func__)
    tearDownClass = classmethod(fixtures.SharedQCFrontendTest.tearDownClass.__func__)
    setUp = fixtures.SharedQCFrontendTest.setUp
    tearDown = fixtures.SharedQCFrontendTest.tearDown
    route = fixtures.SharedQCFrontendTest.route
    fill_valid_unsaved_pointnav = fixtures.SharedQCFrontendTest.fill_valid_unsaved_pointnav
    reload_draft = fixtures.SharedQCFrontendTest.reload_draft

    def test_snackrack_and_separate_language_server_roundtrip(self):
        self.page.locator("#qc-add-segment").click()
        picker = self.page.locator('[data-key="object_category_choice"]')
        expect(picker.locator("option")).to_have_count(139)
        expect(picker.locator('option[value="134"]')).to_have_text("134 · ChargingPile · 充电桩")
        expect(picker.locator('option[value="135"]')).to_have_text("135 · SnackRack · 零食架")
        expect(picker.locator('option[value="136"]')).to_have_text("136 · Trash · 垃圾")
        picker.select_option("135")
        self.page.locator('[data-key="instruction"]').fill("导航到零食架前")
        manipulation = self.page.locator('[data-key="manipulation_instruction"]')
        expect(manipulation).to_be_visible()
        expect(manipulation).to_have_value("")
        manipulation.fill("从零食架拿一包饼干放入篮子")
        self.page.locator("#qc-save").click()
        expect(self.page.locator("#qc-doc-meta")).to_contain_text("已保存")
        segment = self.document["segments"][0]
        self.assertEqual(segment["category_id"], 135)
        self.assertEqual(segment["category"], "SnackRack")
        self.assertEqual(segment["instruction"], "导航到零食架前")
        self.assertEqual(segment["manipulation_instruction"], "从零食架拿一包饼干放入篮子")
        self.reload_draft()
        expect(manipulation).to_have_value("从零食架拿一包饼干放入篮子")
        expect(picker).to_have_value("135")

    def test_trash_category_restores_local_draft_and_server_roundtrip(self):
        self.fill_valid_unsaved_pointnav()
        self.page.locator('[data-key="task_type"]').select_option("ObjectNav")
        picker = self.page.locator('[data-key="object_category_choice"]')
        expect(picker.locator('option[value="129"]')).to_have_text("129 · Litter · 散落垃圾")
        expect(picker.locator('option[value="135"]')).to_have_text("135 · SnackRack · 零食架")
        expect(picker.locator('option[value="136"]')).to_have_text("136 · Trash · 垃圾")
        picker.select_option("136")
        self.page.locator('[data-key="instruction"]').fill("导航到垃圾旁边")
        self.page.locator('[data-key="manipulation_instruction"]').fill("拾起垃圾放入垃圾桶")
        self.reload_draft()
        expect(self.page.locator('[data-key="task_type"]')).to_have_value("ObjectNav")
        expect(picker).to_have_value("136")
        expect(self.page.locator('[data-key="instruction"]')).to_have_value("导航到垃圾旁边")
        expect(self.page.locator('[data-key="manipulation_instruction"]')).to_have_value("拾起垃圾放入垃圾桶")
        self.assertEqual([], self.mutations)
        self.page.locator("#qc-save").click()
        expect(self.page.locator("#qc-doc-meta")).to_contain_text("已保存")
        segment = self.document["segments"][0]
        self.assertEqual(segment["category_id"], 136)
        self.assertEqual(segment["object_category_id"], 136)
        self.assertEqual(segment["category"], "Trash")
        self.assertEqual(segment["category_zh"], "垃圾")
        self.assertFalse(segment["category_is_custom"])
        self.reload_draft()
        expect(picker).to_have_value("136")
        expect(self.page.locator('[data-key="instruction"]')).to_have_value("导航到垃圾旁边")

    def test_manipulation_local_draft_survives_refresh_and_task_switch(self):
        self.fill_valid_unsaved_pointnav()
        manipulation = self.page.locator('[data-key="manipulation_instruction"]')
        expect(manipulation).not_to_be_visible()
        task = self.page.locator('[data-key="task_type"]')
        task.select_option("ObjectNav")
        expect(manipulation).to_be_visible()
        manipulation.fill("拿起杯子")
        task.select_option("PointNav")
        expect(manipulation).not_to_be_visible()
        self.reload_draft()
        expect(task).to_have_value("PointNav")
        expect(manipulation).to_have_value("拿起杯子")
        expect(manipulation).not_to_be_visible()
        task.select_option("ObjectNav")
        expect(manipulation).to_have_value("拿起杯子")
        expect(self.page.locator('[data-key="instruction"]')).to_have_value("导航到办公区门口")
        self.assertEqual([], self.mutations)

    def test_objectnav_completion_does_not_require_or_invent_manipulation_text(self):
        self.fill_valid_unsaved_pointnav()
        self.page.locator('[data-key="task_type"]').select_option("ObjectNav")
        self.page.locator('[data-key="object_category_choice"]').select_option("135")
        self.page.locator('[data-key="stop_object_visible"]').check()
        self.page.locator('[data-key="stop_reachable"]').check()
        self.page.locator("#qc-approve").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("质检完成")
        self.assertEqual(1, len(self.mutations))
        self.assertEqual("", self.mutations[0][1]["document"]["segments"][0]["manipulation_instruction"])


if __name__ == "__main__":
    unittest.main()
