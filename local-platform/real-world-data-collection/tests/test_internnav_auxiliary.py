"""Real-MCAP regressions for segment-local, explicitly audited USB omission."""
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from mcap_ros2.writer import Writer
from PIL import Image

import mcap_to_internnav as adapter
import test_mcap_to_internnav as fixtures
from test_mcap_to_episode import CAMERA_INFO, COMPRESSED_IMAGE, _stamp


USB = '/camera1/usb_cam1/image_raw/image_compressed'
CORE = '/camera_chassis_front/color/image_raw/compressed'


class SegmentTopicSelectionTests(unittest.TestCase):
    def test_only_whitelisted_empty_uncalibrated_usb_is_omitted(self):
        depth = '/camera_chassis_front/depth/image_raw'
        unknown = '/unknown/usb_cam1/image_raw/image_compressed'
        calibrated = '/camera3/usb_cam3/image_raw/image_compressed'
        partial = '/camera4/usb_cam4/image_raw/compressed'
        anchor = '/camera5/usb_cam5/image_raw/image_compressed'
        topics = [CORE, depth, USB, unknown, calibrated, partial, anchor]
        bins = {partial: {0: [(0, {'timestamp': 1})]}}
        infos = {'/camera3/usb_cam3/camera_info': {'width': 4}}
        selected, omitted = adapter.segment_image_topics(topics, bins, infos, anchor)
        self.assertEqual(selected, [topic for topic in topics if topic != USB])
        self.assertEqual(omitted, [{'topic': USB, 'role': 'auxiliary_usb',
                                   'reason': 'no_image_samples_in_segment_context',
                                   'camera_info_available': False}])

    def test_empty_bin_dictionaries_are_not_counted_as_samples(self):
        selected, omitted = adapter.segment_image_topics([CORE, USB],
            {USB: {0: [], 1: []}}, {}, CORE)
        self.assertEqual(selected, [CORE])
        self.assertEqual([entry['topic'] for entry in omitted], [USB])


class AuxiliaryMcapTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def convert(self, session, **kwargs):
        return fixtures.McapToInternNavTest.convert(self, session, end_seconds=1.01, **kwargs)

    def add_images(self, session, topic=USB, seconds=(3.0,), *, calibrated=False):
        """Write a closed supplemental bag with a summary advertising this view."""
        rgb = io.BytesIO()
        Image.new('RGB', (4, 3), (20, 50, 100)).save(rgb, 'JPEG')
        with Writer(str(session / 'raw/bag/auxiliary.mcap')) as writer:
            schema = writer.register_msgdef('sensor_msgs/msg/CompressedImage', COMPRESSED_IMAGE)
            for second in seconds:
                timestamp = fixtures.ORIGIN + round(second * adapter.NS)
                writer.write_message(topic, schema, {
                    'header': _stamp(timestamp, 'auxiliary_frame'),
                    'format': 'jpeg', 'data': rgb.getvalue()}, log_time=timestamp)
            if calibrated:
                schema = writer.register_msgdef('sensor_msgs/msg/CameraInfo', CAMERA_INFO)
                writer.write_message(topic.split('/image', 1)[0] + '/camera_info', schema, {
                    'header': _stamp(fixtures.ORIGIN, 'auxiliary_frame'),
                    'height': 3, 'width': 4, 'distortion_model': 'plumb_bob',
                    'd': [0.0] * 5, 'k': [2.0, 0.0, 1.5, 0.0, 2.0, 1.0, 0.0, 0.0, 1.0],
                    'r': [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0],
                    'p': [2.0, 0.0, 1.5, 0.0, 0.0, 2.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0],
                    'binning_x': 1, 'binning_y': 1,
                    'roi': {'x_offset': 0, 'y_offset': 0, 'height': 0, 'width': 0,
                            'do_rectify': False}}, log_time=fixtures.ORIGIN)

    def test_empty_usb_segment_exports_core_and_records_omission_without_source_changes(self):
        session, _ = fixtures.make_session(self.root)
        self.add_images(session)
        paths = [session / 'episode.json', *sorted((session / 'raw/bag').glob('*.mcap'))]
        before = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}
        self.assertIn(USB, adapter.source_inventory(session)[1])
        output, report, table = self.convert(session)
        self.assertEqual(report['frame_count'], 6)
        self.assertEqual(report['quality']['sync_ratio'], 1.0)
        self.assertEqual([row['topic'] for row in report['omitted_image_topics']], [USB])
        camera_config = json.loads((output / 'meta/camera_config.json').read_text())
        self.assertEqual(camera_config['omitted_image_topics'], report['omitted_image_topics'])
        info = json.loads((output / 'meta/info.json').read_text())
        self.assertEqual(info['navarena_extensions']['omitted_image_topics'], report['omitted_image_topics'])
        self.assertEqual([camera['rgb_topic'] for camera in camera_config['cameras']], [CORE])
        self.assertNotIn('pose.auxiliary_frame', table.column_names)
        self.assertEqual(before, {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths})

    def test_empty_calibrated_usb_still_rejected(self):
        session, _ = fixtures.make_session(self.root)
        self.add_images(session, calibrated=True)
        with self.assertRaisesRegex(ValueError, 'image topic has no data in approved interval'):
            self.convert(session)

    def test_partially_present_usb_still_participates_in_sync_gate(self):
        session, _ = fixtures.make_session(self.root)
        self.add_images(session, seconds=(.4, .6, 3.0))
        with self.assertRaisesRegex(ValueError, 'duration/path/synchronization gates') as raised:
            self.convert(session)
        quality = json.loads(str(raised.exception).split('gates: ', 1)[1])
        self.assertEqual(quality['anchor_frames'], 6)
        self.assertEqual(quality['synchronized_frames'], 2)
        self.assertLess(quality['sync_ratio'], .95)
        self.assertFalse((self.root / 'output/data/chunk-000/episode_000000.parquet').exists())

    def test_empty_non_anchor_core_rgb_still_rejected(self):
        session, _ = fixtures.make_session(self.root)
        self.add_images(session, '/camera_chest_front/color/image_raw/compressed')
        with self.assertRaisesRegex(ValueError, 'image topic has no data in approved interval'):
            self.convert(session)

    def test_empty_core_depth_still_rejected(self):
        session, _ = fixtures.make_session(self.root)
        self.add_images(session, '/camera_head_front/depth/image_raw/compressed')
        with self.assertRaisesRegex(ValueError, 'fewer than two synchronized frames'):
            self.convert(session)

    def test_empty_preferred_anchor_does_not_fall_back_or_get_omitted(self):
        session, _ = fixtures.make_session(self.root)
        self.add_images(session, '/camera_head_front/color/image_raw/compressed')
        with self.assertRaisesRegex(ValueError, 'approved interval has no RGB anchor frames'):
            self.convert(session)

    def test_unrecognized_auxiliary_name_still_rejected(self):
        session, _ = fixtures.make_session(self.root)
        self.add_images(session, '/other/usb_cam1/image_raw/image_compressed')
        with self.assertRaisesRegex(ValueError, 'image topic has no data in approved interval'):
            self.convert(session)


if __name__ == '__main__':
    unittest.main()
