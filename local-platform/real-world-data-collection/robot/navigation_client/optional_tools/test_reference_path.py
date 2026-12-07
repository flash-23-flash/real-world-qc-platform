import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from reference_path import normalize_path_points, sample_reference_path


class ReferencePathTest(unittest.TestCase):
    def test_fixed_count_selects_only_existing_vertices_and_goal(self):
        points = [[float(i), float(i % 3), 0.0] for i in range(12)]
        result = sample_reference_path(points, "fixed_count", 5, 3.0)
        self.assertEqual(5, len(result))
        self.assertEqual(points[-1], result[-1])
        self.assertTrue(all(point in points for point in result))
        self.assertNotIn(points[0], result)

    def test_short_path_uses_available_vertices(self):
        points = [[0, 0, 0], [1, 0, 0], [2, 0, 0]]
        result = sample_reference_path(points, "fixed_count", 5, 3.0)
        self.assertEqual([[1.0, 0.0, 0.0], [2.0, 0.0, 0.0]], result)

    def test_single_point_is_supported(self):
        self.assertEqual(
            [[2.0, 1.0, 0.0]],
            sample_reference_path([[2, 1]], "fixed_count", 5, 3.0),
        )

    def test_spacing_selects_vertices_and_keeps_goal(self):
        points = [[0, 0, 0], [0.7, 0, 0], [1.9, 0, 0], [3.2, 0, 0], [5.0, 0, 0]]
        result = sample_reference_path(points, "spacing", 5, 1.5)
        self.assertEqual(points[-1], result[-1])
        self.assertTrue(all(point in points for point in result))

    def test_normalize_rejects_non_finite(self):
        with self.assertRaises(ValueError):
            normalize_path_points([[0, 0], [float("nan"), 1]])


if __name__ == "__main__":
    unittest.main()
