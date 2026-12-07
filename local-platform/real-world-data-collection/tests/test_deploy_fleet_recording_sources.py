"""Process exits must not be confused with changed service identities."""
import unittest
from unittest.mock import patch

import deploy_fleet_recording_sources as deploy


class IdentityTests(unittest.TestCase):
    def setUp(self):
        self.saved = {'pid': 123, 'starttime': '456', 'state': 'S', 'argv': ['python', 'worker.py']}

    def test_empty_command_during_exit_is_rechecked(self):
        exiting = dict(self.saved, argv=[])
        zombie = dict(exiting, state='Z')
        with patch.object(deploy, 'proc', side_effect=[exiting, zombie]), patch.object(deploy.time, 'sleep'):
            self.assertIsNone(deploy.alive(self.saved))

    def test_disappearing_process_is_not_signalled(self):
        with patch.object(deploy, 'proc', side_effect=[dict(self.saved, argv=[]), None]), \
                patch.object(deploy.time, 'sleep'), patch.object(deploy.os, 'kill') as kill:
            deploy.checked_signal(self.saved, 15)
        kill.assert_not_called()

    def test_changed_live_command_is_rejected(self):
        with patch.object(deploy, 'proc', return_value=dict(self.saved, argv=['another-program'])), \
                patch.object(deploy.os, 'kill') as kill:
            with self.assertRaisesRegex(RuntimeError, 'PID 123 command changed'):
                deploy.checked_signal(self.saved, 15)
        kill.assert_not_called()

    def test_persistently_empty_live_command_is_rejected(self):
        with patch.object(deploy, 'proc', return_value=dict(self.saved, argv=[])), \
                patch.object(deploy.time, 'sleep'), patch.object(deploy.os, 'kill') as kill:
            with self.assertRaises(RuntimeError):
                deploy.checked_signal(self.saved, 15)
        kill.assert_not_called()

    def test_reused_pid_is_not_signalled(self):
        with patch.object(deploy, 'proc', return_value=dict(self.saved, starttime='789')), \
                patch.object(deploy.os, 'kill') as kill:
            deploy.checked_signal(self.saved, 15)
        kill.assert_not_called()


if __name__ == '__main__':
    unittest.main()
