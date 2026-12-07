"""Optional upstream 10 Hz processing must not change full-camera deployments."""
import json
from pathlib import Path
import sys
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import web_recorder as web


class CameraProfileTests(unittest.TestCase):
    def test_default_ex001_and_ex002_do_not_launch_derived_cameras(self):
        config = json.loads(web.DEFAULT_CAMERA_DOWNSAMPLE.read_text(encoding='utf-8'))
        for filename in ['rec.conf', 'rec_ex002.conf']:
            topics = web.parse_topics((web.ROOT/'config'/filename).read_text(encoding='utf-8'))
            self.assertEqual(web.camera_commands_for_topics(config, topics), [])

    def test_opt_in_ex001_profile_launches_exactly_configured_outputs(self):
        config = json.loads(web.DEFAULT_CAMERA_DOWNSAMPLE.read_text(encoding='utf-8'))
        topics = web.parse_topics((web.ROOT/'config/rec_ex001_10hz.conf').read_text(encoding='utf-8'))
        commands = web.camera_commands_for_topics(config, topics)
        names = {t['topic'] for t in topics}
        self.assertEqual(len(commands), 6)
        self.assertTrue(all(c['topic'] in names or c['topic'].endswith('_10hz') for c in commands))
        depth = [c for c in commands if c['name'].startswith('compress:')]
        self.assertEqual(len(depth), 2)
        for c in depth:
            self.assertIn('out_transport:=compressedDepth', c['argv'])
            self.assertIn('out/compressedDepth:='+c['topic'], c['argv'])

if __name__ == '__main__':unittest.main()
