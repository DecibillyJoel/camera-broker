"""Offline tests of the real-camera test helper; never open camera devices."""

import ctypes as C
import json
import itertools
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import real_camera_check as check
from test_memory import control


class RealCameraHelperTests(unittest.TestCase):
    def test_mixed_reader_self_test_and_opt_in_gate(self):
        with tempfile.TemporaryDirectory() as temp:
            binary = Path(temp) / 'mixed-reader'
            subprocess.run(['cc', '-O2', '-std=c11', '-Wall', '-Wextra', '-Werror',
                            str(Path(check.__file__).with_name('mixed_reader.c')),
                            '-o', str(binary)], check=True)
            subprocess.run([str(binary), '--self-test'], check=True)
            self.assertEqual(subprocess.run([str(binary)], capture_output=True).returncode, 77)

    def test_mixed_readers_spawn_concurrently_and_verify_overlap(self):
        for broken in (None, 'overlap', 'outlive', 'identical', 'failure'):
            with self.subTest(broken=broken), tempfile.TemporaryDirectory() as temp:
                readers, logs, order = [], [], []
                def spawn(argv, **kwargs):
                    profile = argv[-1]
                    order.append('spawn')
                    result = dict(profile=profile, buffers=6, frames_different_from_first=10,
                                  first_timestamp_us=10,
                                  last_timestamp_us={'native': 100, 'raw': 200, 'scaled': 300}[profile])
                    if broken == 'overlap' and profile == 'scaled':
                        result['first_timestamp_us'] = 250
                    if broken == 'outlive' and profile == 'scaled':
                        result['last_timestamp_us'] = 150
                    if broken == 'identical':
                        result['frames_different_from_first'] = 0
                    kwargs['stdout'].write(json.dumps(result).encode())
                    process = MagicMock(returncode=1 if broken == 'failure' else 0)
                    process.wait.side_effect = lambda **kw: order.append('wait')
                    return process
                try:
                    with patch.object(check.subprocess, 'Popen', side_effect=spawn), patch('builtins.print'):
                        if broken:
                            with self.assertRaises(RuntimeError):
                                check.run_mixed_readers(Path(temp), '/unused', Path('/probe'), readers, logs)
                        else:
                            check.run_mixed_readers(Path(temp), '/unused', Path('/probe'), readers, logs)
                    self.assertEqual(order[:3], ['spawn'] * 3)
                    self.assertEqual(len(readers), 3)
                finally:
                    for log in logs:
                        log.close()

    def test_discard_endpoint_validates_abi3_client_payload_and_timestamp(self):
        from camera_broker.ipc import Client, YUYV
        endpoint = check.DiscardEndpoint(SimpleNamespace(width=160, height=120, fps=30))
        self.assertIsInstance(endpoint.client, Client)
        self.assertEqual(endpoint.client.pixel_format, YUYV)
        payload = bytes(160 * 120 * 2)
        self.assertTrue(endpoint.submit_frame(endpoint.client, payload, 10))
        with self.assertRaisesRegex(ValueError, 'timestamp'):
            endpoint.submit_frame(endpoint.client, payload, 10)
        with self.assertRaisesRegex(ValueError, 'payload size'):
            endpoint.submit_frame(endpoint.client, b'wrong', 11)
        self.assertEqual(len(endpoint.times), 1)

    def test_conversion_diagnostic_supplies_snapshot_and_counts_actual_submissions(self):
        config = SimpleNamespace(width=160, height=120, fps=30,
                                 state_file=Path('/unused'), enforce_seconds=2)
        instances = []

        class Pipeline:
            submitted_frames = decoded_frames = converted_frames = 90
            dropped_frames = source_dropped_frames = 0

            def __init__(self, actual_config, endpoint):
                self.endpoint = endpoint
                self.clients = ()
                self.stopped = False
                instances.append(self)

            def update_clients(self, clients):
                self.clients = clients

            def start(self, initialize):
                if not self.clients:
                    raise AssertionError('No client snapshot supplied before capture')
                initialize()
                for timestamp in range(1, 91):
                    self.endpoint.submit_frame(self.clients[0], bytes(160 * 120 * 2), timestamp)

            def check(self):
                pass

            def stop(self):
                self.stopped = True

        clock = itertools.count(1, 0.01)
        with patch('camera_broker.config.Config.load', return_value=config), \
                patch('camera_broker.pipeline.Pipeline', Pipeline), \
                patch.object(check, 'SettingsMemory'), patch.object(check, 'PhysicalCamera'), \
                patch.object(check.time, 'monotonic', side_effect=lambda: next(clock)), \
                patch('builtins.print') as output:
            check.conversion_diagnostic(Path('/unused-config'))
        result = json.loads(output.call_args.args[0])
        self.assertEqual(result['frames'], 90)
        self.assertEqual(result['submitted_frames'], 90)
        self.assertEqual(result['abi'], 3)
        self.assertFalse(result['kernel_transport_tested'])
        self.assertTrue(instances[0].stopped)

    def test_reader_summary_uses_delivery_timestamps(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'reader.log'
            path.write_text('cap dqbuf: 0 seq: 1 bytesused: 7372800 ts: 10.000\n'
                            'cap dqbuf: 1 seq: 2 bytesused: 7372800 ts: 10.050\n'
                            'cap dqbuf: 0 seq: 3 bytesused: 7372800 ts: 10.100\n')
            result = check.reader_summary(path)
            self.assertAlmostEqual(result['fps'], 20)
            self.assertEqual(result['frames'], 3)
            self.assertEqual(result['frame_sizes'], [7372800])
            with self.assertRaisesRegex(RuntimeError, 'Expected 90 frames'):
                check.reader_summary(path, expected_frames=90)
            path.write_text('VIDIOC_QUERYCAP: ok\n')
            with self.assertRaisesRegex(RuntimeError, 'No usable frame timing'):
                check.reader_summary(path)

    def test_cleanup_attempts_remaining_processes_after_stop_error(self):
        first, second, broker = MagicMock(), MagicMock(), MagicMock()
        for process in (first, second, broker):
            process.poll.return_value = 0
        with patch.object(check, 'terminate', side_effect=[OSError('stop failed'), None, None]) as stop, \
                patch.object(check, 'restore_snapshot') as restore:
            with self.assertRaisesRegex(RuntimeError, 'stop failed'):
                check.cleanup_test([first, second], broker, [], Path('/unused'))
            self.assertEqual(stop.call_count, 3)
            restore.assert_called_once_with(Path('/unused'))

    def test_cleanup_does_not_restore_while_child_is_still_running(self):
        reader = MagicMock()
        reader.poll.return_value = None
        with patch.object(check, 'terminate'), patch.object(check, 'restore_snapshot') as restore:
            with self.assertRaisesRegex(RuntimeError, 'still alive'):
                check.cleanup_test([reader], None, [], Path('/unused'))
            restore.assert_not_called()

    def test_format_and_streamparm_layout_matches_host_headers(self):
        source = '''
#include <stdio.h>
#include <stddef.h>
#include <time.h>
#include <linux/videodev2.h>
int main(void) {
    printf("%zu %zu %zu %lu %lu %lu %lu\\n",
        sizeof(struct v4l2_format), offsetof(struct v4l2_format, fmt),
        sizeof(struct v4l2_streamparm), (unsigned long)VIDIOC_G_FMT,
        (unsigned long)VIDIOC_S_FMT, (unsigned long)VIDIOC_G_PARM,
        (unsigned long)VIDIOC_S_PARM);
}
'''
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            (path / 'abi.c').write_text(source)
            subprocess.run(['cc', '-Wall', '-Werror', str(path / 'abi.c'), '-o', str(path / 'abi')], check=True)
            actual = tuple(map(int, subprocess.check_output([str(path / 'abi')]).split()))
        self.assertEqual(actual, (C.sizeof(check.Format), check.Format.fmt.offset,
                                  C.sizeof(check.StreamParm), check.G_FMT, check.S_FMT,
                                  check.G_PARM, check.S_PARM))

    def test_snapshot_skips_automatic_values_and_restore_uses_saved_values(self):
        camera = MagicMock()
        camera.__enter__.return_value = camera
        camera.controls.return_value = {1: control(), 2: control(2, flags=0x10)}
        camera.descriptor.return_value = control()
        camera.get.return_value = 50
        fmt = check.Format(type=1)
        fmt.fmt.pix.width, fmt.fmt.pix.height, fmt.fmt.pix.pixelformat = 1280, 720, 0x47504a4d
        parm = check.StreamParm(type=1)
        parm.parm.capture.timeperframe.numerator = 1
        parm.parm.capture.timeperframe.denominator = 30
        calls = []
        def ioctl(fd, command, value):
            calls.append(command)
            saved = fmt if command in (check.G_FMT, check.S_FMT) else parm
            C.memmove(C.addressof(value), C.addressof(saved), C.sizeof(saved))
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(check, 'PhysicalCamera', return_value=camera), \
                patch.object(check, '_ioctl', side_effect=ioctl):
            path = Path(temp) / 'before.json'
            check.capture_snapshot(path)
            self.assertEqual(json.loads(path.read_text())['controls'], {'1': 50})
            self.assertEqual(calls, [check.G_FMT, check.G_PARM])
            camera.get.return_value = 60
            camera.set.return_value = 50
            check.restore_snapshot(path)
            camera.set.assert_called_once_with(1, 50)
            self.assertEqual(calls[2:], [check.G_FMT, check.G_PARM])

    def test_busy_format_restore_still_attempts_controls(self):
        camera = MagicMock()
        camera.__enter__.return_value = camera
        camera.controls.return_value = {1: control()}
        camera.descriptor.return_value = control()
        camera.get.return_value = 50
        width = 1280
        def ioctl(fd, command, value):
            if command == check.G_FMT:
                value.fmt.pix.width = width
                value.fmt.pix.height = 720
                value.fmt.pix.pixelformat = 0x47504a4d
            elif command == check.G_PARM:
                value.parm.capture.timeperframe.numerator = 1
                value.parm.capture.timeperframe.denominator = 30
            elif command == check.S_FMT:
                raise OSError(16, 'busy')
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(check, 'PhysicalCamera', return_value=camera), \
                patch.object(check, '_ioctl', side_effect=ioctl):
            path = Path(temp) / 'before.json'
            check.capture_snapshot(path)
            width = 2560
            camera.get.return_value = 60
            camera.set.return_value = 50
            with self.assertRaisesRegex(RuntimeError, 'Incomplete hardware rollback'):
                check.restore_snapshot(path)
            camera.set.assert_called_once_with(1, 50)

    def test_snapshot_never_overwrites_existing_backup(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'before.json'
            path.write_text('original')
            camera = MagicMock()
            camera.__enter__.return_value = camera
            camera.controls.return_value = {}
            with patch.object(check, 'PhysicalCamera', return_value=camera), patch.object(check, '_ioctl'):
                with self.assertRaises(FileExistsError):
                    check.capture_snapshot(path)
            self.assertEqual(path.read_text(), 'original')

    def test_test_refuses_root_before_any_hardware_access(self):
        with patch.object(check.os, 'geteuid', return_value=0), patch.object(check, 'PhysicalCamera') as camera:
            with self.assertRaisesRegex(RuntimeError, 'normal user'):
                check.run_check(Path('/run/not-used'), Path('/run/not-used-preset'))
            camera.assert_not_called()


if __name__ == '__main__':
    unittest.main()