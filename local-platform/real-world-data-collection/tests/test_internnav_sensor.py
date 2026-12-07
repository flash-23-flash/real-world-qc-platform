import io
import struct
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

from internnav_sensor import (StaticTFGraph, compressed_depth_mm, raw_depth_mm,
                              register_depth_to_rgb, rgb_jpeg, stamp_ns,
                              world_point_from_rgb_pixel)


def png(array):
    buffer = io.BytesIO()
    Image.fromarray(np.asarray(array)).save(buffer, format="PNG")
    return buffer.getvalue()


def image_message(array, encoding, big=False, padding=0):
    array = np.asarray(array)
    height, width = array.shape[:2]
    if array.dtype.itemsize > 1:
        array = array.astype(array.dtype.newbyteorder(">" if big else "<"))
    rows = [array[row].tobytes() + bytes([249]) * padding for row in range(height)]
    return {"encoding": encoding, "is_bigendian": int(big), "width": width,
            "height": height, "step": len(rows[0]), "data": b"".join(rows)}


def edge(parent, child, translation=(0, 0, 0), quaternion=(0, 0, 0, 1)):
    return {"header": {"frame_id": parent}, "child_frame_id": child,
            "transform": {"translation": dict(zip("xyz", translation)),
                          "rotation": dict(zip("xyzw", quaternion))}}


def info(width, height, fx=1, fy=1, cx=0, cy=0, distortion=()):
    return {"width": width, "height": height, "k": [fx, 0, cx, 0, fy, cy, 0, 0, 1],
            "d": list(distortion), "distortion_model": "plumb_bob"}


class StampAndDepthTest(unittest.TestCase):
    def test_header_stamp_and_fallback(self):
        self.assertEqual(stamp_ns({"header": {"stamp": {"sec": 2, "nanosec": 3}}}, 5), 2_000_000_003)
        for stamp in ({"sec": 0, "nanosec": 0}, {"sec": -1, "nanosec": 0},
                      {"sec": 2, "nanosec": 1_000_000_000}, {"sec": True, "nanosec": 1},
                      {"sec": 2.5, "nanosec": 1}, {"sec": 2, "nanosec": -1}, {}):
            self.assertEqual(stamp_ns({"header": {"stamp": stamp}}, 17), 17)
        self.assertEqual(stamp_ns({}, 7), 7)
        with self.assertRaises(ValueError):
            stamp_ns({}, -1)

    def test_raw_u16_both_endian_with_odd_padding(self):
        source = np.array([[0, 1, 256], [1000, 4000, 65535]], dtype=np.uint16)
        for big in (False, True):
            result = raw_depth_mm(image_message(source, "16UC1", big, 3))
            self.assertEqual(result.dtype, np.uint16)
            np.testing.assert_array_equal(result, source)

    def test_raw_float_metres_invalid_overflow_and_padding(self):
        source = np.array([[1.234, -1, np.nan, np.inf], [0, 65.536, 2.5, -np.inf]], dtype=np.float32)
        expected = [[1234, 0, 0, 0], [0, 0, 2500, 0]]
        for big in (False, True):
            np.testing.assert_array_equal(raw_depth_mm(image_message(source, "32FC1", big, 5)), expected)

    def test_raw_rejects_bad_layout_and_encoding(self):
        source = image_message(np.ones((2, 2), dtype=np.uint16), "16UC1")
        for changes in ({"width": 0}, {"step": 3}, {"data": b"bad"}, {"encoding": "mono16"}, {"is_bigendian": 3}):
            with self.assertRaises(ValueError):
                raw_depth_mm(dict(source, **changes))

    def test_compressed_u16_png_with_and_without_ros_header(self):
        source = np.array([[0, 2000], [256, 65535]], dtype=np.uint16)
        blob = png(source)
        for format_text, prefix in (("16UC1; png", b""), ("16UC1; compressedDepth png", struct.pack("<iff", 0, 0, 0)),
                                    ("16UC1", struct.pack("<iff", 0, 0, 0))):
            np.testing.assert_array_equal(compressed_depth_mm({"format": format_text, "data": prefix + blob}), source)

    def test_compressed_float_inverse_depth_ab(self):
        inverse = np.array([[0, 101], [201, 11]], dtype=np.uint16)
        data = struct.pack("<iff", 0, 100.0, 1.0) + png(inverse)
        result = compressed_depth_mm({"format": "32FC1; compressedDepth png", "data": data})
        np.testing.assert_array_equal(result, [[0, 1000], [500, 10000]])

    def test_compressed_float_negative_denominator_overflow_and_header(self):
        inverse = np.array([[0, 1, 2, 3]], dtype=np.uint16)
        data = struct.pack("<iff", 0, 100, 2) + png(inverse)
        np.testing.assert_array_equal(compressed_depth_mm({"format": "32FC1; compressedDepth", "data": data}), [[0, 0, 0, 0]])
        for blob in (png(inverse), struct.pack("<iff", 1, 100, 2) + png(inverse),
                     struct.pack("<iff", 0, np.nan, 2) + png(inverse)):
            with self.assertRaises(ValueError):
                compressed_depth_mm({"format": "32FC1; compressedDepth png", "data": blob})

    def test_compressed_rejects_unknown_and_non_u16_png(self):
        for format_text, blob in (("png", png(np.ones((2, 2), dtype=np.uint16))),
                                  ("16UC1; compressedDepth rvl", b"bad"),
                                  ("16UC1; compressedDepth png", png(np.ones((2, 2), dtype=np.uint8))),
                                  ("16UC1; png", b"bad"),
                                  ("64FC1; png", b"bad")):
            with self.assertRaises(ValueError):
                compressed_depth_mm({"format": format_text, "data": blob})


class RGBTest(unittest.TestCase):
    def test_jpeg_is_verified_and_preserved_byte_for_byte(self):
        buffer = io.BytesIO()
        Image.new("RGB", (16, 8), "red").save(buffer, format="JPEG")
        data = buffer.getvalue()
        self.assertEqual(rgb_jpeg({"data": data, "format": "jpeg"}, "sensor_msgs/msg/CompressedImage"), data)
        for broken in (data[:50], data[:-50]):
            with self.assertRaises(ValueError):
                rgb_jpeg({"data": broken, "format": "jpeg"}, "sensor_msgs/msg/CompressedImage")

    def test_raw_rgb_bgr_padding_preserve_colour(self):
        rgb = np.zeros((8, 16, 3), dtype=np.uint8)
        rgb[:] = [240, 12, 30]
        for encoding, array in (("rgb8", rgb), ("bgr8", rgb[..., ::-1])):
            result = rgb_jpeg(image_message(array, encoding, padding=7), "sensor_msgs/msg/Image")
            decoded = np.asarray(Image.open(io.BytesIO(result)))
            self.assertEqual(decoded.shape, (8, 16, 3))
            np.testing.assert_allclose(decoded.mean(axis=(0, 1)), [240, 12, 30], atol=3)

    def test_png_reencoded_and_bad_raw_refused(self):
        data = png(np.full((8, 8, 3), 90, dtype=np.uint8))
        output = rgb_jpeg({"data": data, "format": "rgb8; png compressed bgr8"}, "sensor_msgs/msg/CompressedImage")
        self.assertTrue(output.startswith(b"\xff\xd8"))
        with self.assertRaises(ValueError):
            rgb_jpeg(image_message(np.zeros((2, 2), dtype=np.uint16), "16UC1"), "sensor_msgs/msg/Image")


class StaticTFTest(unittest.TestCase):
    def test_composition_inverse_and_quaternion_sign(self):
        q = (0, 0, np.sqrt(0.5), np.sqrt(0.5))
        graph = StaticTFGraph().add({"transforms": [edge("base", "joint", (1, 0, 0), q), edge("joint", "cam", (2, 0, 0))]})
        graph.add({"transforms": [edge("base", "joint", (1, 0, 0), tuple(-v for v in q))]})
        transform = graph.resolve("base", "cam")
        np.testing.assert_allclose(transform[:3, 3], [1, 2, 0], atol=1e-12)
        np.testing.assert_allclose(graph.resolve("cam", "base") @ transform, np.eye(4), atol=1e-12)
        self.assertAlmostEqual(np.linalg.det(transform[:3, :3]), 1)

    def test_conflicts_refuse_affected_chain_not_unrelated_chassis(self):
        graph = StaticTFGraph().add({"transforms": [edge("base", "chassis", (0.2, 0, 0)), edge("base", "head"), edge("head", "rgb")]})
        graph.add({"transforms": [edge("another_parent", "rgb")]})
        with self.assertRaisesRegex(ValueError, "unambiguous"):
            graph.resolve("base", "rgb")
        np.testing.assert_allclose(graph.resolve("base", "chassis")[:3, 3], [0.2, 0, 0])
        graph.add({"transforms": [edge("base", "head", (0, 0, 0.01))]})
        with self.assertRaises(ValueError):
            graph.resolve("base", "head")
        self.assertIn("head", graph.conflicts)

    def test_invalid_quaternion_missing_path_and_cycles(self):
        graph = StaticTFGraph().add({"transforms": [edge("base", "bad", quaternion=(0, 0, 0, 0))]})
        with self.assertRaises(ValueError):
            graph.resolve("base", "bad")
        with self.assertRaises(ValueError):
            graph.resolve("base", "missing")
        graph = StaticTFGraph().add({"transforms": [edge("a", "b"), edge("b", "c"), edge("c", "a")]})
        with self.assertRaisesRegex(ValueError, "cycle"):
            graph.resolve("a", "b")

    def test_actual_two_robot_chassis_static_fixtures(self):
        # Both sampled MCAPs publish this chassis chain. Values are from
        # 7F_20261007_165029_a7618912 and 381quanwujianlaji_20261007_045634_da01277e.
        for robot in ("ex001_robot7", "381"):
            with self.subTest(robot=robot):
                graph = StaticTFGraph().add({"transforms": [
                    edge("base_link", "chassis_base_link"),
                    edge("chassis_base_link", "base_front_camera_frame_link", (0.273, 0, 0.158),
                         (0, -0.17365022094624097, 0, 0.984807392724751)),
                    edge("base_front_camera_frame_link", "camera_chassis_front_link"),
                    edge("camera_chassis_front_link", "camera_chassis_front_bottom_screw_frame"),
                    edge("camera_chassis_front_bottom_screw_frame", "camera_chassis_front_color_frame", (0.024, -0.0135001323422, 0)),
                    edge("camera_chassis_front_bottom_screw_frame", "camera_chassis_front_depth_frame", (0.027310001154848, 0.0315, 0)),
                    edge("camera_chassis_front_color_frame", "camera_chassis_front_color_optical_frame", quaternion=(-0.5, 0.5000000000000018, -0.5, 0.4999999999999982)),
                    edge("camera_chassis_front_depth_frame", "camera_chassis_front_depth_optical_frame", quaternion=(-0.5, 0.5000000000000018, -0.5, 0.4999999999999982)),
                ]})
                rgb = graph.resolve("base_link", "camera_chassis_front_color_optical_frame")
                np.testing.assert_allclose(rgb[:3, 3], [0.29555258883673546, -0.0135001323422, 0.16620857702413494], atol=1e-10)
                relative = graph.resolve("camera_chassis_front_color_optical_frame", "camera_chassis_front_depth_optical_frame")
                np.testing.assert_allclose(relative[:3, :3], np.eye(3), atol=1e-10)
                np.testing.assert_allclose(relative[:3, 3], [-0.0450001323422, 0, 0.003310001154848], atol=1e-10)


class RegistrationTest(unittest.TestCase):
    def test_world_point_uses_nearest_registered_depth_and_camera_pose(self):
        camera = info(5, 4, fx=2, fy=2, cx=2, cy=1)
        depth = np.zeros((4, 5), dtype=np.uint16)
        depth[2, 3] = 2000
        pose = np.eye(4)
        pose[:3, 3] = [10, 20, 30]
        result = world_point_from_rgb_pixel(depth, camera, pose, 2, 2, max_radius=2)
        self.assertEqual(result["depth_mm"], 2000)
        self.assertEqual(result["depth_pixel"], {"x": 3, "y": 2})
        self.assertEqual(result["depth_search_radius_px"], 1)
        self.assertEqual(result["depth_lookup"], "nearest_valid")
        np.testing.assert_allclose(result["camera_xyz_m"], [1.0, 1.0, 2.0])
        np.testing.assert_allclose(result["world_xyz_m"], [11.0, 21.0, 32.0])

    def test_world_point_refuses_empty_neighbourhood_and_bad_pose(self):
        camera = info(2, 2, fx=2, fy=2, cx=0, cy=0)
        with self.assertRaisesRegex(ValueError, "no valid depth"):
            world_point_from_rgb_pixel(np.zeros((2, 2), dtype=np.uint16), camera, np.eye(4), 0, 0)
        with self.assertRaises(ValueError):
            world_point_from_rgb_pixel(np.ones((2, 2), dtype=np.uint16), camera,
                                       np.diag([2, 1, 1, 1]), 0, 0)

    def test_actual_two_robot_chassis_intrinsics_registration_fixture(self):
        # Actual CameraInfo dimensions/K/D differ across these two robots;
        # their sampled chassis relative static transform is the same.
        examples = (
            ("ex001_robot7", [110.34468078613281, 110.34468078613281, 161.0223846435547, 98.6493911743164],
             [234.8050537109375, 234.8050537109375, 320.7297668457031, 238.2916717529297],
             [-0.009904754348099232, -0.007487681694328785, -0.00015406774764414877, -7.384739728877321e-05, 0, 0, 0, 0], (239, 310)),
            ("381", [109.69066619873047, 109.69066619873047, 159.33779907226562, 99.6672134399414],
             [234.35455322265625, 234.5339813232422, 318.71685791015625, 241.09060668945312],
             [-0.0036821975372731686, -0.010301383212208748, -0.0002794065803755075, -0.0005782833322882652, 0, 0, 0, 0], (240, 312)),
        )
        transform = np.eye(4)
        transform[:3, 3] = [-0.0450001323422, 0, 0.003310001154848]
        source = np.zeros((200, 320), dtype=np.uint16)
        source[99, 161] = 1000
        for robot, depth_params, rgb_params, distortion, pixel in examples:
            with self.subTest(robot=robot):
                depth_info = info(320, 200, *depth_params, distortion=(0,) * 8)
                rgb_info = info(640, 480, *rgb_params, distortion=distortion)
                depth_info["distortion_model"] = rgb_info["distortion_model"] = "rational_polynomial"
                result = register_depth_to_rgb(source, depth_info, rgb_info, transform)
                self.assertEqual(result.shape, (480, 640))
                self.assertEqual(np.count_nonzero(result), 1)
                self.assertEqual(result[pixel], 1003)

    def test_identity_preserves_depth_and_holes(self):
        depth = np.array([[0, 2000, 3000], [1500, 0, 65000]], dtype=np.uint16)
        camera = info(3, 2, fx=4, fy=4, cx=1, cy=1)
        np.testing.assert_array_equal(register_depth_to_rgb(depth, camera, camera, np.eye(4)), depth)

    def test_calibrated_translation_and_zbuffer_not_resize(self):
        depth = np.array([[1000, 2000]], dtype=np.uint16)
        transform = np.eye(4)
        transform[0, 3] = 1.0
        # Pixel 0 shifts by 1; pixel 1 also maps to 1 with fx_rgb=0.5.
        output = register_depth_to_rgb(depth, info(2, 1), info(3, 1, fx=0.5), transform)
        np.testing.assert_array_equal(output, [[0, 1000, 0]])
        self.assertEqual(output.dtype, np.uint16)

    def test_rgb_z_not_original_depth_and_points_behind(self):
        depth = np.array([[1000, 2000]], dtype=np.uint16)
        transform = np.eye(4)
        transform[2, 3] = 1
        output = register_depth_to_rgb(depth, info(2, 1), info(2, 1), transform)
        np.testing.assert_array_equal(output, [[2000, 3000]])
        transform[2, 3] = -3
        self.assertFalse(register_depth_to_rgb(depth, info(2, 1), info(2, 1), transform).any())

    def test_nonzero_distortion_uses_opencv_unproject_and_project(self):
        import cv2
        depth = np.zeros((5, 7), dtype=np.uint16)
        depth[1, 1], depth[3, 5] = 1500, 3000
        dcam = info(7, 5, fx=6, fy=6, cx=3, cy=2, distortion=(0.15, -0.01, 0.005, 0.003, 0))
        rcam = info(7, 5, fx=6, fy=6, cx=3, cy=2, distortion=(-0.12, 0.005, -0.003, 0.002, 0))
        with patch.object(cv2, "undistortPoints", wraps=cv2.undistortPoints) as undistort, patch.object(cv2, "projectPoints", wraps=cv2.projectPoints) as project:
            result = register_depth_to_rgb(depth, dcam, rcam, np.eye(4))
            self.assertEqual(undistort.call_count, 1)
            self.assertEqual(project.call_count, 1)
            self.assertEqual(np.count_nonzero(result), 2)
            self.assertEqual(sorted(result[result > 0].tolist()), [1500, 3000])

    def test_rejects_missing_invalid_calibration_and_nonrigid_transform(self):
        depth = np.ones((2, 2), dtype=np.uint16)
        camera = info(2, 2)
        for bad in ({}, dict(camera, width=3), dict(camera, distortion_model="unknown"), dict(camera, k=[0] * 9),
                    dict(camera, distortion_model="plumb_bob", d=[1, 2])):
            with self.assertRaises(ValueError):
                register_depth_to_rgb(depth, bad, camera, np.eye(4))
        for bad in (np.diag([2, 1, 1, 1]), np.diag([-1, 1, 1, 1]), np.ones((3, 3)), np.full((4, 4), np.nan)):
            with self.assertRaises(ValueError):
                register_depth_to_rgb(depth, camera, camera, bad)
        with self.assertRaises(ValueError):
            register_depth_to_rgb(depth.astype(float), camera, camera, np.eye(4))


if __name__ == "__main__":
    unittest.main()
