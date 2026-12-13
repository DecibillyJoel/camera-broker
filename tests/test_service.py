import errno
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from camera_broker.memory import SettingsMemory
from camera_broker.service import Hardware, run
from test_memory import FakeCamera, control


class HardwareTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.memory = SettingsMemory(Path(self.temp.name) / 'settings.json', '/dev/test-camera')
        self.hardware = Hardware(self.memory)
        self.hardware.camera = FakeCamera({1: control()}, {1: 50})

    def request(self, operation=2, value=60):
        return self.hardware.request(SimpleNamespace(operation=operation, id=1, value=value))

    def test_successful_write_is_remembered(self):
        self.hardware.initialize_capture()
        self.assertEqual(self.request(), (0, 60, 0))
        self.assertEqual(self.memory.values, {1: 60})

    def test_reads_never_change_memory(self):
        self.assertEqual(self.request(operation=1), (0, 50, 0))
        self.assertFalse(self.memory.path.exists())

    def test_hardware_error_propagates_and_does_not_persist(self):
        with patch.object(self.hardware.camera, 'set', side_effect=OSError(errno.EBUSY, 'busy')):
            self.assertEqual(self.request()[0], -errno.EBUSY)
        self.assertEqual(self.memory.values, {})

    def test_disk_failure_is_reported_and_old_value_restored(self):
        self.memory.remember(control(), 42)
        self.hardware.initialize_capture()
        with patch.object(self.memory, '_write', side_effect=OSError('disk full')):
            with self.assertLogs(level='ERROR'):
                self.assertEqual(self.request()[0], -errno.EIO)
        self.assertEqual(self.hardware.camera.values[1], 42)
        self.assertEqual(self.memory.values[1], 42)

    def test_capture_reset_before_replay_is_not_persisted(self):
        self.hardware.begin_capture()
        self.assertEqual(self.request(value=60), (0, 60, 0))
        self.assertEqual(self.hardware.camera.values[1], 60)
        self.assertEqual(self.memory.values, {})
        self.assertFalse(self.memory.path.exists())

    def test_reset_that_arrives_before_the_capture_start_is_not_persisted(self):
        # The client writes the reset before the service sees the stream, so the
        # window must already be armed when the hardware is attached.
        with self.assertLogs(level='INFO') as logs:
            self.assertEqual(self.request(value=60), (0, 60, 0))
            self.assertEqual(self.request(value=70), (0, 70, 0))
        self.assertEqual(self.memory.values, {})
        self.assertFalse(self.memory.path.exists())
        self.assertEqual(len(logs.records), 1)

    def test_write_after_replay_is_persisted(self):
        self.hardware.begin_capture()
        self.hardware.initialize_capture()
        self.assertEqual(self.request(value=60), (0, 60, 0))
        self.assertEqual(self.memory.values, {1: 60})

    def test_each_capture_reopens_the_window(self):
        self.hardware.begin_capture()
        self.hardware.initialize_capture()
        self.assertEqual(self.request(value=60), (0, 60, 0))
        self.hardware.begin_capture()
        self.assertEqual(self.request(value=70), (0, 70, 0))
        self.assertEqual(self.memory.values, {1: 60})

    def test_detach_keeps_the_window_armed_until_the_next_replay(self):
        self.hardware.initialize_capture()
        self.hardware.detach()
        self.hardware.camera = FakeCamera({1: control()}, {1: 50})
        self.assertEqual(self.request(value=60), (0, 60, 0))
        self.assertEqual(self.memory.values, {})
        self.hardware.initialize_capture()
        self.assertEqual(self.request(value=70), (0, 70, 0))
        self.assertEqual(self.memory.values, {1: 70})

    def test_switch_keeps_writes_that_arrive_before_replay(self):
        self.hardware = Hardware(self.memory, persist_writes_before_replay=True)
        self.hardware.camera = FakeCamera({1: control()}, {1: 50})
        self.hardware.begin_capture()
        self.assertEqual(self.request(value=60), (0, 60, 0))
        self.assertEqual(self.memory.values, {1: 60})

    def test_disconnected_camera_returns_enodev(self):
        self.hardware.camera = None
        self.assertEqual(self.request()[0], -errno.ENODEV)

    def test_unknown_operation_is_rejected(self):
        self.assertEqual(self.request(operation=99)[0], -errno.EINVAL)

    def test_first_write_persistence_failure_restores_previous_hardware(self):
        self.hardware.initialize_capture()
        with patch.object(self.memory, '_write', side_effect=OSError('disk full')):
            with self.assertLogs(level='ERROR'):
                self.assertEqual(self.request()[0], -errno.EIO)
        self.assertEqual(self.hardware.camera.values[1], 50)
        self.assertEqual(self.memory.values, {})

    def test_committed_but_not_durable_error_does_not_revert_hardware(self):
        self.memory.remember(control(), 42)
        self.hardware.initialize_capture()
        with patch('camera_broker.memory.os.fsync', side_effect=[None, OSError(5, 'I/O error')]):
            with self.assertLogs(level='ERROR'):
                self.assertEqual(self.request(value=80)[0], -errno.EIO)
        self.assertEqual(self.hardware.camera.values[1], 80)
        self.assertEqual(self.memory.values[1], 80)

    def test_inactive_volatile_and_invalid_values_rejected_before_write(self):
        for flags in (0x10, 0x80, 4, 1):
            self.hardware.camera.descriptors[1] = control(flags=flags)
            self.assertEqual(self.request()[0], -errno.EACCES)
        self.hardware.camera.descriptors[1] = control()
        self.assertEqual(self.request(value=101)[0], -errno.ERANGE)
        self.assertEqual(self.hardware.camera.writes, [])


class LifecycleTests(unittest.TestCase):
    def test_shutdown_is_bounded_when_lifecycle_is_stuck(self):
        release = threading.Event()
        started = threading.Event()
        stop = threading.Event()
        def blocked(config, event):
            started.set()
            release.wait(2)
        with patch('camera_broker.service._serve', side_effect=blocked):
            timer = threading.Timer(0.03, stop.set)
            timer.start()
            began = time.monotonic()
            try:
                with self.assertRaisesRegex(RuntimeError, 'shutdown timed out'):
                    run(None, stop, shutdown_seconds=0.03)
                self.assertTrue(started.is_set())
                self.assertLess(time.monotonic() - began, 1)
            finally:
                release.set()
                timer.join()

    def test_lifecycle_failure_reaches_caller(self):
        with patch('camera_broker.service._serve', side_effect=ValueError('bad state')):
            with self.assertRaisesRegex(ValueError, 'bad state'):
                run(None, threading.Event())


if __name__ == '__main__':
    unittest.main()