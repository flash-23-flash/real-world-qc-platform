import json
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from collection_tasks import generate_plan, canonical_plan, operator_name, DIMENSIONS


class CollectionTaskTests(unittest.TestCase):
    def test_dagger_has_no_instruction_or_navigation_constraints(self):
        plan = generate_plan("dagger")
        self.assertEqual(plan["instruction"], "")
        self.assertEqual(plan["task_type"], "DAgger")
        self.assertEqual(plan["dimensions"], {})
        self.assertEqual(canonical_plan({**plan, "instruction": "forged",
                                         "dimensions": {"path_shape": "L"}}), plan)

    def test_navigation_coverage_and_canonical_roundtrip(self):
        seen = {key: set() for key in DIMENSIONS}
        rng = random.Random(431)
        for _ in range(1000):
            plan = generate_plan('navigation', rng=rng)
            self.assertEqual(canonical_plan(json.loads(json.dumps(plan))), plan)
            self.assertEqual(plan['task_type'], 'PointNav')
            self.assertIn('最短可行路径', plan['instruction'])
            for key, value in plan['dimensions'].items():
                seen[key].add(value)
        self.assertEqual(seen, {key: set(values) for key, values in DIMENSIONS.items()})

    def test_manual_text_cannot_override_generated_instruction(self):
        for action in ('pick_trash', 'take_snack'):
            plan = generate_plan('manipulation', action)
            original = plan['instruction']
            plan['instruction'] = 'forged'
            self.assertEqual(canonical_plan(plan)['instruction'], original)
        for raw in (None, {}, {'version': 1, 'category': 'invalid'},
                    {'version': 1, 'category': 'manipulation', 'action': []},
                    {'version': 1, 'category': 'navigation', 'dimensions': {}}):
            with self.assertRaises(RuntimeError):
                canonical_plan(raw)

    def test_name_required(self):
        self.assertEqual(operator_name('  张三  '), '张三')
        for value in (None, '', ' ', '???', 'a\nb', 'x' * 81):
            with self.assertRaises(RuntimeError):
                operator_name(value)
