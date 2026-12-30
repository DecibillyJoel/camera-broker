import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from camera_broker.memory import DurabilityError, SettingsMemory


def control(cid=1, name='Brightness', flags=0, **kwargs):
    values = dict(id=cid, name=name, type=1, minimum=0, maximum=100,
                  step=1, default=50, flags=flags, menus={})
    return SimpleNamespace(**{**values, **kwargs})


class FakeCamera:
    def __init__(self, descriptors, values):
        self.descriptors = descriptors
        self.values = values.copy()
        self.writes = []

    def descriptor(self, cid):
        return self.descriptors[cid]

    def get(self, cid):
        return self.values[cid]

    def set(self, cid, value):
        self.writes.append((cid, value))
        self.values[cid] = value
        return value

    def close(self):
        pass


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'settings.json'
        self.memory = SettingsMemory(self.path, '/dev/test-camera')

    def test_successful_write_survives_restart_and_is_private(self):
        self.memory.remember(control(), 62)
        restored = SettingsMemory(self.path, '/dev/test-camera')
        self.assertEqual(restored.values, {1: 62})
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_restore_reverts_and_removes_controls(self):
        self.memory.remember(control(1), 42)
        self.memory.remember(control(2), 43)
        self.memory.restore({1: 40, 2: None})
        self.assertEqual(self.memory.values, {1: 40})
        self.assertEqual(SettingsMemory(self.path, '/dev/test-camera').values, {1: 40})

    def test_failed_atomic_write_preserves_previous_memory(self):
        self.memory.remember(control(), 42)
        before = self.path.read_bytes()
        with patch('camera_broker.memory.os.replace', side_effect=OSError('disk failure')):
            with self.assertRaises(OSError):
                self.memory.remember(control(), 80)
        self.assertEqual(self.memory.values, {1: 42})
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.glob('.settings-*')), [])

    def test_identity_mismatch_fails_closed(self):
        self.memory.remember(control(), 42)
        with self.assertRaisesRegex(ValueError, 'identity'):
            SettingsMemory(self.path, '/dev/different-camera')

    def test_postrename_fsync_failure_keeps_ram_and_visible_file_consistent(self):
        self.memory.remember(control(), 42)
        with patch('camera_broker.memory.os.fsync', side_effect=[None, OSError(5, 'I/O error')]):
            with self.assertRaises(DurabilityError):
                self.memory.remember(control(), 80)
        self.assertEqual(self.memory.values, {1: 80})
        self.assertEqual(SettingsMemory(self.path, '/dev/test-camera').values, {1: 80})

    def test_inactive_and_volatile_writes_are_not_silently_accepted(self):
        for flags in (1, 4, 0x10, 0x80):
            with self.assertRaises(ValueError):
                self.memory.remember(control(flags=flags), 42)
        self.assertFalse(self.path.exists())

    def test_invalid_control_values_are_rejected(self):
        for value in (101, -1, True, '50'):
            with self.assertRaises(ValueError):
                self.memory.remember(control(), value)
        with self.assertRaises(ValueError):
            self.memory.remember(control(step=2), 3)

    def test_import_preset_names_menus_and_no_reimport(self):
        preset = self.path.parent / 'preset.ini'
        preset.write_text('[preset_1]\nbrightness=55\nauto_exposure=manual_mode\n'
                          'pixelformat=MJPG\nresolution=2560x1440\nfps=30\n')
        exposure = control(2, 'Auto Exposure', type=3, maximum=3, menus={1: 'Manual Mode'})
        self.memory.seed_preset(preset, {1: control(), 2: exposure})
        self.assertEqual(self.memory.values, {1: 55, 2: 1})
        self.memory.remember(control(), 60)
        self.memory.seed_preset(preset, {1: control(), 2: exposure})
        self.assertEqual(self.memory.values[1], 60)

    def test_unknown_preset_control_is_not_silently_dropped(self):
        preset = self.path.parent / 'preset.ini'
        preset.write_text('[preset_1]\nunknown=10\n')
        with self.assertRaisesRegex(ValueError, 'not supported'):
            self.memory.seed_preset(preset, {1: control()})
        self.assertFalse(self.path.exists())

    def test_auto_mode_precedes_manual_control(self):
        auto, focus = 0x009a090c, 0x009a090a
        controls = {auto: control(auto, 'Focus Automatic Continuous', maximum=1),
                    focus: control(focus, 'Focus Absolute', minimum=300, maximum=650)}
        self.memory.values = {focus: 519, auto: 0}
        camera = FakeCamera(controls, {focus: 300, auto: 1})
        self.assertEqual(self.memory.enforce(camera), [])
        self.assertEqual(camera.writes, [(auto, 0), (focus, 519)])

    def test_automatic_fluctuations_not_enforced_or_learned(self):
        auto, temp = 0x0098090c, 0x0098091a
        controls = {auto: control(auto, maximum=1),
                    temp: control(temp, minimum=2300, maximum=6500)}
        self.memory.values = {auto: 1, temp: 4500}
        camera = FakeCamera(controls, {auto: 1, temp: 5200})
        self.assertEqual(self.memory.enforce(camera), [])
        self.assertEqual(camera.writes, [])
        self.assertEqual(self.memory.values[temp], 4500)

    def test_inactive_and_readonly_values_not_enforced(self):
        camera = FakeCamera({1: control(flags=0x10)}, {1: 168})
        self.memory.values = {1: 42}
        self.assertEqual(self.memory.enforce(camera), [])
        self.assertEqual(camera.writes, [])

    def test_drift_is_corrected_without_rewriting_state_file(self):
        self.memory.remember(control(), 42)
        before = self.path.stat().st_mtime_ns
        camera = FakeCamera({1: control()}, {1: 50})
        self.assertEqual(self.memory.enforce(camera), [])
        self.assertEqual(camera.writes, [(1, 42)])
        self.assertEqual(self.path.stat().st_mtime_ns, before)

    def test_hardware_failures_are_reported(self):
        self.memory.values = {1: 42}
        camera = FakeCamera({1: control()}, {1: 50})
        with patch.object(camera, 'set', side_effect=OSError('disconnected')):
            self.assertEqual(self.memory.enforce(camera), [(1, 'disconnected')])

    def test_corrupt_state_never_falls_back_to_overwriting_preset(self):
        self.path.write_text('{broken')
        with self.assertRaises(json.JSONDecodeError):
            SettingsMemory(self.path, '/dev/test-camera')


if __name__ == '__main__':
    unittest.main()