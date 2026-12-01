"""Exercise the real lifecycle coordinator without opening a camera or module."""

import errno
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from camera_broker.config import Config
from camera_broker.service import _serve
from test_memory import control


class StepStop:
    def __init__(self, steps):
        self.steps = steps
        self.count = 0

    def is_set(self):
        return self.count >= self.steps

    def wait(self, timeout):
        self.count += 1
        return self.is_set()


class DummyWorker:
    def __init__(self, endpoint, hardware, stop):
        self.stop = stop
        self.failure = None
        self.started = False

    def start(self):
        self.started = True

    def join(self, timeout):
        if not self.stop.is_set():
            raise AssertionError('Worker stop must precede join')

    def is_alive(self):
        return not self.stop.is_set()


class LifecycleIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        preset = root / 'initial.ini'
        preset.write_text('[preset_1]\nbrightness=55\n')
        self.config = Config('/dev/test-camera', '/dev/video42', '/dev/camera-broker-control',
                             str(preset), str(root / 'settings.json'), 2560, 1440, 30, 2)
        self.camera = MagicMock()
        self.camera.controls.return_value = {1: control()}
        self.camera.descriptor.return_value = control()
        self.camera.get.return_value = 55
        self.endpoint = MagicMock()
        self.pipeline = MagicMock()
        self.pipeline.active = False
        self.pipeline.start.side_effect = lambda initialize: setattr(self.pipeline, 'active', True)
        self.workers = []

    def worker(self, endpoint, hardware, stop):
        worker = DummyWorker(endpoint, hardware, stop)
        self.workers.append(worker)
        return worker

    def execute(self, readers):
        self.endpoint.clients.side_effect = [tuple(range(count)) for count in readers]
        with patch('camera_broker.ipc.BrokerEndpoint', return_value=self.endpoint), \
                patch('camera_broker.v4l2.PhysicalCamera', return_value=self.camera), \
                patch('camera_broker.pipeline.Pipeline', return_value=self.pipeline), \
                patch('camera_broker.service.RequestWorker', side_effect=self.worker), \
                patch('camera_broker.service.Path.exists', return_value=True), \
                patch('camera_broker.service.time.monotonic', return_value=100):
            # State file must be treated as absent despite Path.exists patch.
            # Scope its constructor separately rather than using real host paths.
            from camera_broker.memory import SettingsMemory
            with patch('camera_broker.service.SettingsMemory') as memory_type:
                memory = MagicMock(spec=SettingsMemory)
                memory.enforce.return_value = []
                memory_type.return_value = memory
                _serve(self.config, StepStop(len(readers)))
                return memory

    def test_no_capture_while_idle_then_start_once_for_multiple_readers(self):
        observed = []
        def stop_pipeline():
            observed.append((self.pipeline.active, self.workers[0].stop.is_set()))
            self.pipeline.active = False
        self.pipeline.stop.side_effect = stop_pipeline
        memory = self.execute([0, 1, 2, 1, 0])
        self.pipeline.start.assert_called_once()
        self.assertEqual([call.args[0] for call in self.pipeline.update_clients.call_args_list],
                         [(), (0,), (0, 1), (0,), ()])
        # First stop is last-reader transition; final stop is idempotent cleanup.
        self.assertEqual(observed, [(True, False), (False, False)])
        self.assertTrue(self.workers[0].stop.is_set())
        self.endpoint.close.assert_called_once()
        self.camera.close.assert_called_once()
        memory.seed_preset.assert_called_once_with(self.config.initial_preset, {1: self.camera.descriptor()})

    def test_all_idle_never_starts_source(self):
        self.execute([0, 0, 0])
        self.pipeline.start.assert_not_called()
        self.endpoint.register.assert_called_once()

    def test_client_profile_changes_do_not_restart_physical_capture(self):
        from camera_broker.ipc import Client, MJPG, YUYV
        first = Client(1, 1, YUYV, 1280, 720, 1, 30, 1280 * 720 * 2)
        second = Client(2, 1, MJPG, 640, 480, 1, 15, 640 * 480 * 3 + 65536)
        snapshots = [(first,), (first, second), (second,)]
        with patch('camera_broker.ipc.BrokerEndpoint', return_value=self.endpoint), \
                patch('camera_broker.v4l2.PhysicalCamera', return_value=self.camera), \
                patch('camera_broker.pipeline.Pipeline', return_value=self.pipeline), \
                patch('camera_broker.service.RequestWorker', side_effect=self.worker):
            self.endpoint.clients.side_effect = snapshots
            _serve(self.config, StepStop(3))
        self.pipeline.start.assert_called_once()
        self.assertEqual([call.args[0] for call in self.pipeline.update_clients.call_args_list], snapshots)
        self.endpoint.close.assert_called_once()

    def test_pipeline_teardown_exception_still_closes_endpoint(self):
        self.pipeline.stop.side_effect = RuntimeError('teardown failed')
        with self.assertRaisesRegex(RuntimeError, 'teardown failed'):
            self.execute([0])
        self.endpoint.close.assert_called_once()
        self.assertTrue(self.workers[0].stop.is_set())

    def test_worker_start_failure_closes_endpoint_without_joining_unstarted_thread(self):
        worker = MagicMock()
        original = RuntimeError('cannot start new thread')
        worker.start.side_effect = original
        worker.join.side_effect = RuntimeError('cannot join unstarted thread')
        with patch('camera_broker.ipc.BrokerEndpoint', return_value=self.endpoint), \
                patch('camera_broker.service.RequestWorker', return_value=worker):
            with self.assertRaises(RuntimeError) as caught:
                _serve(self.config, StepStop(1))
        self.assertIs(caught.exception, original)
        worker.join.assert_not_called()
        self.endpoint.close.assert_called_once()

    def test_endpoint_close_failure_still_detaches_hardware(self):
        self.endpoint.close.side_effect = OSError('endpoint close failed')
        with self.assertLogs(level='ERROR'), self.assertRaisesRegex(OSError, 'endpoint close failed'):
            self.execute([0])
        self.camera.close.assert_called_once()

    def test_missing_camera_retries_without_creating_pipeline(self):
        with patch('camera_broker.ipc.BrokerEndpoint', return_value=self.endpoint), \
                patch('camera_broker.v4l2.PhysicalCamera', side_effect=OSError(errno.ENODEV, 'unplugged')), \
                patch('camera_broker.pipeline.Pipeline') as pipeline, \
                patch('camera_broker.service.RequestWorker', side_effect=self.worker):
            _serve(self.config, StepStop(2))
        pipeline.assert_not_called()
        self.endpoint.clients.assert_not_called()
        self.endpoint.close.assert_called_once()


if __name__ == '__main__':
    unittest.main()