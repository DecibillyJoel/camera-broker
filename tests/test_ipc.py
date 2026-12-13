import ctypes as C
from dataclasses import replace
import errno
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from camera_broker import ipc
from camera_broker import v4l2 as v


class EndpointTests(unittest.TestCase):
    def setUp(self):
        self.open = patch.object(ipc.os, "open", return_value=43).start()
        self.close = patch.object(ipc.os, "close").start()
        self.ioctl = patch.object(v.fcntl, "ioctl", side_effect=self.version).start()
        self.write = patch.object(ipc.os, "write", return_value=ipc.CB_FRAME_BYTES).start()
        self.addCleanup(patch.stopall)
        self.endpoint = ipc.BrokerEndpoint()
        self.addCleanup(self.endpoint.close)
        self.ioctl.reset_mock(side_effect=True)

    def version(self, fd, command, buffer, mutate):
        self.assertEqual(command, ipc.CB_IOC_VERSION)
        C.c_uint32.from_buffer(buffer).value = ipc.CB_ABI_VERSION

    def control(self, **changes):
        return replace(v.Control(0x00980900, "Brightness", v.INTEGER, -64, 64, 1, 0, 0, {}), **changes)

    def test_open_context_and_close(self):
        self.open.assert_called_once_with("/dev/camera-broker-control", os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
        with self.endpoint as endpoint:
            self.assertEqual(endpoint.fileno(), 43)
        self.endpoint.close()
        self.close.assert_called_once_with(43)
        with self.assertRaises(ValueError):
            self.endpoint.next_request()

    def test_bad_version_and_failed_query_close_fd(self):
        def version(fd, command, buffer, mutate):
            C.c_uint32.from_buffer(buffer).value = 1

        self.ioctl.side_effect = version
        with self.assertRaises(OSError) as caught:
            ipc.BrokerEndpoint("/dev/mock-broker")
        self.assertEqual(caught.exception.errno, errno.EPROTO)
        self.close.assert_called_once_with(43)
        self.close.reset_mock()
        self.ioctl.side_effect = OSError(errno.EIO, "failure")
        with self.assertRaises(OSError):
            ipc.BrokerEndpoint()
        self.close.assert_called_once_with(43)

    def test_register_full_mutable_buffer_and_sparse_menu(self):
        def ioctl(fd, command, buffer, mutate):
            self.assertEqual(command, ipc.CB_IOC_REGISTER)
            self.assertIsInstance(buffer, bytearray)
            self.assertTrue(mutate)
            self.assertEqual(len(buffer), 1088)
            control = ipc._Control.from_buffer(buffer)
            self.assertEqual(control.name, b"Auto Exposure")
            self.assertEqual(control.menu_mask, (1 << 1) | (1 << 31))
            self.assertEqual(control.menus[1].value, b"Manual Mode")
            self.assertEqual(control.menus[31].value, b"Other")
            self.assertEqual(bytes(control.menus[0]), bytes(32))
            self.assertEqual(control.default_value, 1)

        self.ioctl.side_effect = ioctl
        self.endpoint.register(self.control(name="Auto Exposure", type=v.MENU, minimum=0,
                                           maximum=31, default=1, menus={1: "Manual Mode", 31: "Other"}))

    def test_register_integer_and_boolean(self):
        self.endpoint.register(self.control())
        control = ipc._Control.from_buffer_copy(self.ioctl.call_args.args[2])
        self.assertEqual((control.minimum, control.maximum, control.menu_mask), (-64, 64, 0))
        self.assertEqual(bytes(control.menus), bytes(1024))
        self.endpoint.register(self.control(type=v.BOOLEAN, minimum=0, maximum=1))
        self.assertEqual(self.ioctl.call_count, 2)

    def test_reject_unrepresentable_or_invalid_control_before_ioctl(self):
        cases = [dict(id=-1), dict(maximum=1 << 31), dict(name="x" * 32),
                 dict(name=""), dict(name="A\0B"), dict(name="é" * 16),
                 dict(type=5), dict(default=65), dict(step=0), dict(step=3),
                 dict(menus={0: "wrong"}), dict(type=v.BOOLEAN),
                 dict(type=v.MENU, minimum=0, maximum=32, default=1, menus={1: "Manual"}),
                 dict(type=v.MENU, minimum=0, maximum=3, menus={1: "Manual"}),
                 dict(type=v.MENU, minimum=0, maximum=3, default=1, menus={1: "Manual", 4: "outside"})]
        for changes in cases:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.endpoint.register(self.control(**changes))
        self.ioctl.assert_not_called()

    def test_next_preserves_entire_request(self):
        def ioctl(fd, command, buffer, mutate):
            self.assertEqual(command, ipc.CB_IOC_NEXT)
            self.assertEqual(bytes(buffer), bytes(32))
            request = ipc._Request.from_buffer(buffer)
            request.sequence = (1 << 63) + 123
            request.operation = ipc.CB_OP_SET
            request.id = 0x00980900
            request.value = -64
            request.client = 7
            request.flags = ipc.CB_REQ_WRITER_ARMED

        self.ioctl.side_effect = ioctl
        self.assertEqual(self.endpoint.next_request(),
                         ipc.Request((1 << 63) + 123, 2, 0x00980900, -64, 7, ipc.CB_REQ_WRITER_ARMED))

    def test_bool_registration_fields_and_menu_indexes_rejected(self):
        for field in ("id", "type", "minimum", "maximum", "step", "default", "flags"):
            for value in (False, True):
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    self.endpoint.register(self.control(**{field: value}))
        for value in (False, True):
            with self.subTest(menu_index=value), self.assertRaises(ValueError):
                self.endpoint.register(self.control(type=v.MENU, minimum=0, maximum=1,
                                                   default=int(value), menus={value: "Mode"}))
        self.ioctl.assert_not_called()

    def test_next_eagain_only(self):
        self.ioctl.side_effect = BlockingIOError(errno.EAGAIN, "empty")
        self.assertIsNone(self.endpoint.next_request())
        self.ioctl.side_effect = OSError(errno.ENODEV, "gone")
        with self.assertRaises(OSError):
            self.endpoint.next_request()

    def test_reply_layout_and_reserved_zero(self):
        request = ipc.Request((1 << 64) - 1, ipc.CB_OP_GET, 100, 0)
        self.endpoint.reply(request, -errno.EACCES, value=-17, flags=v.INACTIVE_FLAG)
        fd, command, buffer, mutate = self.ioctl.call_args.args
        self.assertEqual(command, ipc.CB_IOC_REPLY)
        self.assertEqual(len(buffer), 24)
        reply = ipc._Reply.from_buffer_copy(buffer)
        self.assertEqual((reply.sequence, reply.status, reply.value, reply.flags, reply.reserved),
                         (request.sequence, -errno.EACCES, -17, v.INACTIVE_FLAG, 0))
        self.endpoint.reply(request, 0)
        reply = ipc._Reply.from_buffer_copy(self.ioctl.call_args.args[2])
        self.assertEqual((reply.value, reply.flags, reply.reserved), (0, 0, 0))

    def test_reply_rejects_overflow_and_positive_status(self):
        for sequence, status, value, flags in ((-1, 0, 0, 0), (1 << 64, 0, 0, 0),
                                                (1, 1, 0, 0), (1, 0, 1 << 31, 0), (1, 0, 0, -1)):
            with self.assertRaises(ValueError):
                self.endpoint.reply(ipc.Request(sequence, 1, 100, 0), status, value, flags)
        self.ioctl.assert_not_called()

    def test_readers_and_eintr(self):
        calls = 0

        def ioctl(fd, command, buffer, mutate):
            nonlocal calls
            self.assertEqual(command, ipc.CB_IOC_READERS)
            calls += 1
            if calls == 1:
                raise OSError(errno.EINTR, "signal")
            C.c_uint32.from_buffer(buffer).value = 3

        self.ioctl.side_effect = ioctl
        self.assertEqual(self.endpoint.readers(), 3)
        self.assertEqual(calls, 2)

    def test_bool_reply_fields_rejected(self):
        for field in range(4):
            for value in (False, True):
                arguments = [1, 0, 0, 0]
                arguments[field] = value
                sequence, status, actual, flags = arguments
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    self.endpoint.reply(ipc.Request(sequence, ipc.CB_OP_GET, 100, 0), status, actual, flags)
        self.ioctl.assert_not_called()

    def client(self, **changes):
        return replace(ipc.Client(1, 1, ipc.YUYV, 160, 120, 1, 30, 38400), **changes)

    def test_client_snapshot(self):
        def ioctl(fd, command, buffer, mutate):
            self.assertEqual(command, ipc.CB_IOC_CLIENTS)
            snapshot = ipc._Clients.from_buffer(buffer)
            snapshot.count = 1
            for key, value in self.client().__dict__.items():
                setattr(snapshot.clients[0], key, value)
        self.ioctl.side_effect = ioctl
        self.assertEqual(self.endpoint.clients(), (self.client(),))

    def test_invalid_client_snapshots(self):
        for bad in ('count', 'reserved', 'duplicate', 'sizeimage', 'pixel_format', 'generation'):
            def ioctl(fd, command, buffer, mutate):
                snapshot = ipc._Clients.from_buffer(buffer)
                snapshot.count = 1
                for key, value in self.client().__dict__.items():
                    setattr(snapshot.clients[0], key, value)
                if bad == 'count': snapshot.count = ipc.CB_MAX_CLIENTS + 1
                elif bad == 'reserved': snapshot.reserved = 1
                elif bad == 'duplicate':
                    snapshot.count = 2
                    snapshot.clients[1] = snapshot.clients[0]
                else: setattr(snapshot.clients[0], bad, 0)
            self.ioctl.side_effect = ioctl
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.endpoint.clients()

    def test_client_bounds(self):
        for changes in (dict(width=159), dict(height=121), dict(width=2562),
                        dict(interval_numerator=0), dict(interval_denominator=31),
                        dict(interval_numerator=2, interval_denominator=1), dict(id=True)):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.client(**changes)

    def test_submit_payload_pointer_and_layout(self):
        data = bytearray([123]) * 38400
        def ioctl(fd, command, buffer, mutate):
            self.assertEqual(command, ipc.CB_IOC_SUBMIT)
            frame = ipc._Frame.from_buffer(buffer)
            self.assertEqual((frame.id, frame.generation, frame.timestamp_ns, frame.bytesused, frame.reserved),
                             (1, 1, 123456, len(data), 0))
            self.assertEqual(C.string_at(frame.data, frame.bytesused), bytes(data))
        self.ioctl.side_effect = ioctl
        for view in (data, bytes(data), memoryview(data), memoryview(data).cast('I')):
            self.assertTrue(self.endpoint.submit_frame(self.client(), view, 123456))
        self.write.assert_not_called()

    def test_mjpeg_variable_payload(self):
        client = self.client(pixel_format=ipc.MJPG, sizeimage=160 * 120 * 3 + 65536)
        self.assertTrue(self.endpoint.submit_frame(client, b'JPEG payload', 1))
        frame = ipc._Frame.from_buffer_copy(self.ioctl.call_args.args[2])
        self.assertEqual(frame.bytesused, 12)

    def test_bad_payloads_fail_before_submission(self):
        for data in (b'', bytes(38399), bytes(38401), memoryview(bytearray(76800))[::2]):
            with self.assertRaises(ValueError):
                self.endpoint.submit_frame(self.client(), data, 1)
        for data in (None, 'frame', 38400, [0]):
            with self.assertRaises(TypeError):
                self.endpoint.submit_frame(self.client(), data, 1)
        for ts in (0, -1, True, 1 << 64):
            with self.assertRaises(ValueError):
                self.endpoint.submit_frame(self.client(), bytes(38400), ts)
        self.ioctl.assert_not_called()
        self.write.assert_not_called()

    def test_stale_or_full_queue_drops_without_retry(self):
        for code in (errno.EAGAIN, errno.ESTALE):
            self.ioctl.reset_mock()
            self.ioctl.side_effect = OSError(code, 'drop')
            self.assertFalse(self.endpoint.submit_frame(self.client(), bytes(38400), 1))
            self.ioctl.assert_called_once()

    def test_other_submission_errors_propagate(self):
        for code in (errno.EINTR, errno.EIO, errno.ENODEV, errno.EMSGSIZE):
            self.ioctl.reset_mock()
            self.ioctl.side_effect = OSError(code, 'failure')
            with self.assertRaises(OSError) as caught:
                self.endpoint.submit_frame(self.client(), bytes(38400), 1)
            self.assertEqual(caught.exception.errno, code)
            self.ioctl.assert_called_once()

    def test_closed_endpoint_cannot_submit(self):
        self.endpoint.close()
        with self.assertRaisesRegex(ValueError, 'broker endpoint is closed'):
            self.endpoint.submit_frame(self.client(), bytes(38400), 1)

    def test_control_rpc_not_serialized_with_frame_submission(self):
        writing, release, rpc_done = threading.Event(), threading.Event(), threading.Event()
        failures = []
        def ioctl(fd, command, buffer, mutate):
            if command == ipc.CB_IOC_SUBMIT:
                writing.set()
                if not release.wait(3): raise TimeoutError('submission not released')
        self.ioctl.side_effect = ioctl
        def submit():
            try: self.endpoint.submit_frame(self.client(), bytes(38400), 1)
            except BaseException as error: failures.append(error)
        def rpc():
            try:
                request = self.endpoint.next_request()
                self.endpoint.reply(request, 0)
                rpc_done.set()
            except BaseException as error: failures.append(error)
        producer = threading.Thread(target=submit, daemon=True)
        control = threading.Thread(target=rpc, daemon=True)
        producer.start()
        try:
            self.assertTrue(writing.wait(2))
            control.start()
            self.assertTrue(rpc_done.wait(2))
        finally:
            release.set()
            producer.join(3)
            if control.ident is not None: control.join(3)
        self.assertFalse(producer.is_alive())
        self.assertFalse(control.is_alive())
        self.assertEqual(failures, [])


class ABITests(unittest.TestCase):
    def test_actual_c_header_sizes_offsets_and_ioctl_codes(self):
        compiler = shutil.which("cc")
        if compiler is None:
            self.skipTest("cc required for standalone header ABI comparison")
        root = Path(__file__).resolve().parents[1]
        structs = {
            "cb_control": ipc._Control, "cb_request": ipc._Request, "cb_reply": ipc._Reply,
            "cb_client": ipc._Client, "cb_clients": ipc._Clients, "cb_frame": ipc._Frame,
            "v4l2_queryctrl": v._QueryCtrl, "v4l2_query_ext_ctrl": v._QueryExtCtrl,
            "v4l2_querymenu": v._QueryMenu, "v4l2_control": v._Value,
        }
        constants = {name: getattr(ipc, name) for name in (
            "CB_ABI_VERSION", "CB_MAX_MENU", "CB_NAME_SIZE", "CB_OP_GET", "CB_OP_SET",
            "CB_REQ_WRITER_ARMED",
            "CB_FRAME_WIDTH", "CB_FRAME_HEIGHT", "CB_FRAME_FPS", "CB_FRAME_STRIDE", "CB_FRAME_BYTES",
            "CB_IOC_VERSION", "CB_IOC_REGISTER", "CB_IOC_NEXT", "CB_IOC_REPLY", "CB_IOC_READERS",
            "CB_IOC_CLIENTS", "CB_IOC_SUBMIT", "CB_MAX_CLIENTS", "CB_MIN_WIDTH", "CB_MIN_HEIGHT")}
        constants.update({name: getattr(v, name) for name in (
            "VIDIOC_G_CTRL", "VIDIOC_S_CTRL", "VIDIOC_QUERYCTRL", "VIDIOC_QUERY_EXT_CTRL", "VIDIOC_QUERYMENU")})
        statements = []
        expected = {}
        for name, structure in structs.items():
            expected[name] = C.sizeof(structure)
            statements.append(f'printf("{name}=%zu\\n", sizeof(struct {name}));')
            for field, kind in structure._fields_:
                c_field = "name" if name == "v4l2_querymenu" and field == "item" else field
                key = f"{name}.{field}"
                expected[key] = getattr(structure, field).offset
                statements.append(f'printf("{key}=%zu\\n", offsetof(struct {name}, {c_field}));')
        for name, value in constants.items():
            expected[name] = value
            statements.append(f'printf("{name}=%llu\\n", (unsigned long long){name});')
        source = ('#include <stdio.h>\n#include <stddef.h>\n#include <time.h>\n'
                  '#include <linux/videodev2.h>\n#include "camera_broker.h"\n'
                  'int main(void) {\n' + '\n'.join(statements) + '\nreturn 0;\n}\n')
        with tempfile.TemporaryDirectory(prefix="camera-broker-abi-") as directory:
            source_path = Path(directory) / "abi.c"
            executable = Path(directory) / "abi"
            source_path.write_text(source)
            built = subprocess.run([compiler, "-std=c11", "-Wall", "-Werror", "-I", str(root / "include"),
                                    str(source_path), "-o", str(executable)], capture_output=True, text=True, timeout=30)
            self.assertEqual(built.returncode, 0, built.stderr[:4000])
            ran = subprocess.run([str(executable)], capture_output=True, text=True, timeout=10)
            self.assertEqual(ran.returncode, 0, ran.stderr[:4000])
        actual = {key: int(value) for key, value in (line.split("=") for line in ran.stdout.splitlines())}
        self.assertEqual(actual, expected)
        self.assertEqual((C.sizeof(ipc._Control), C.sizeof(ipc._Request), C.sizeof(ipc._Reply)), (1088, 32, 24))
        self.assertEqual((ipc.CB_ABI_VERSION, ipc.CB_FRAME_WIDTH, ipc.CB_FRAME_HEIGHT,
                          ipc.CB_FRAME_FPS, ipc.CB_FRAME_STRIDE, ipc.CB_FRAME_BYTES),
                         (4, 2560, 1440, 30, 5120, 7372800))


if __name__ == "__main__":
    unittest.main()