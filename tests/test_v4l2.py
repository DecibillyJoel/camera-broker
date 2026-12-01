import ctypes as C
import errno
import os
import unittest
from unittest.mock import patch

from camera_broker import v4l2 as v


class CameraTests(unittest.TestCase):
    def setUp(self):
        self.open = patch.object(v.os, "open", return_value=42).start()
        self.close = patch.object(v.os, "close").start()
        self.ioctl = patch.object(v.fcntl, "ioctl").start()
        self.addCleanup(patch.stopall)
        self.camera = v.PhysicalCamera("/dev/mock-camera")
        self.addCleanup(self.camera.close)

    def query(self, buffer, **changes):
        kind = v._QueryExtCtrl if len(buffer) == C.sizeof(v._QueryExtCtrl) else v._QueryCtrl
        query = kind.from_buffer(buffer)
        values = dict(id=100, type=v.INTEGER, name=b"Brightness", minimum=-64,
                      maximum=64, step=1, default_value=0, flags=0)
        values.update(changes)
        for name, value in values.items():
            setattr(query, name, value)

    def test_context_close_and_open_flags(self):
        self.open.assert_called_once_with("/dev/mock-camera", os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
        with self.camera as camera:
            self.assertEqual(camera.fileno(), 42)
        self.camera.close()
        self.close.assert_called_once_with(42)
        with self.assertRaises(ValueError):
            self.camera.get(100)

    def test_extended_enumeration_skips_class_payload_array_and_other_types(self):
        records = [dict(id=100, type=6), dict(id=101),
                   dict(id=102, type=v.BOOLEAN, minimum=0, maximum=1),
                   dict(id=103, flags=v.HAS_PAYLOAD_FLAG),
                   dict(id=104, type=5), dict(id=105, elems=2)]
        previous = 0

        def ioctl(fd, command, buffer, mutate):
            nonlocal previous
            self.assertEqual(command, v.VIDIOC_QUERY_EXT_CTRL)
            query = v._QueryExtCtrl.from_buffer(buffer)
            self.assertEqual(query.id, previous | v.NEXT_CTRL)
            self.assertEqual(bytes(query.reserved), bytes(128))
            if not records:
                raise OSError(errno.EINVAL, "end")
            record = records.pop(0)
            self.query(buffer, **record)
            previous = record["id"]

        self.ioctl.side_effect = ioctl
        with self.assertLogs(level="WARNING") as logs:
            controls = self.camera.controls()
        self.assertEqual(set(controls), {101, 102})
        self.assertEqual(len(logs.output), 3)
        self.assertEqual(controls[101].name, "Brightness")

    def test_class_only_enumeration_is_silent(self):
        def ioctl(fd, command, buffer, mutate):
            query = v._QueryExtCtrl.from_buffer(buffer)
            if query.id == 100 | v.NEXT_CTRL:
                raise OSError(errno.EINVAL, "end")
            self.query(buffer, type=6)

        self.ioctl.side_effect = ioctl
        with self.assertNoLogs(level="WARNING"):
            self.assertEqual(self.camera.controls(), {})

    def test_sparse_menu_invalid_default_is_metadata_only(self):
        def ioctl(fd, command, buffer, mutate):
            if command == v.VIDIOC_QUERY_EXT_CTRL:
                query = v._QueryExtCtrl.from_buffer(buffer)
                if query.id == 100 | v.NEXT_CTRL:
                    raise OSError(errno.EINVAL, "end")
                self.query(buffer, type=v.MENU, minimum=0, maximum=3, step=0)
            elif command == v.VIDIOC_QUERYMENU:
                item = v._QueryMenu.from_buffer(buffer)
                if item.index != 1:
                    raise OSError(errno.EINVAL, "hole")
                item.name = b"Manual Mode"
            else:
                self.fail("enumeration must not get or set values")

        self.ioctl.side_effect = ioctl
        with self.assertLogs(level="WARNING"):
            control = self.camera.controls()[100]
        self.assertEqual(control.menus, {1: "Manual Mode"})
        self.assertEqual(control.default, 1)
        self.assertEqual(control.step, 1)
        with self.assertNoLogs(level="WARNING"):
            self.assertEqual(self.camera.descriptor(100), control)
            self.assertEqual(self.camera.controls()[100], control)

    def test_menu_default_warnings_are_per_camera_and_distinct_correction(self):
        missing_default = 0
        valid_index = 1

        def ioctl(fd, command, buffer, mutate):
            if command == v.VIDIOC_QUERY_EXT_CTRL:
                control_id = v._QueryExtCtrl.from_buffer(buffer).id
                self.query(buffer, id=control_id, type=v.MENU, minimum=0, maximum=3,
                           default_value=missing_default)
            elif command == v.VIDIOC_QUERYMENU:
                item = v._QueryMenu.from_buffer(buffer)
                if item.index != valid_index:
                    raise OSError(errno.EINVAL, "hole")
                item.name = b"Mode"
            else:
                self.fail("descriptor must not get or set hardware values")

        self.ioctl.side_effect = ioctl
        with self.assertLogs(level="WARNING") as logs:
            self.camera.descriptor(100)
            self.camera.descriptor(100)
            self.camera.descriptor(101)
            missing_default = 2
            self.camera.descriptor(100)
            valid_index = 3
            self.camera.descriptor(100)
            self.camera.descriptor(100)
        self.assertEqual(len(logs.output), 4)
        with v.PhysicalCamera("/dev/mock-camera") as other:
            with self.assertLogs(level="WARNING") as logs:
                other.descriptor(100)
                other.descriptor(100)
            self.assertEqual(len(logs.output), 1)

    def test_valid_menu_default_retained(self):
        def ioctl(fd, command, buffer, mutate):
            if command == v.VIDIOC_QUERY_EXT_CTRL:
                self.query(buffer, type=v.MENU, minimum=0, maximum=3, default_value=3)
            else:
                item = v._QueryMenu.from_buffer(buffer)
                if item.index not in (1, 3):
                    raise OSError(errno.EINVAL, "hole")
                item.name = b"Mode"

        self.ioctl.side_effect = ioctl
        self.assertEqual(self.camera.descriptor(100).default, 3)

    def test_fallback_only_on_initial_unsupported_query(self):
        for failure in (errno.EINVAL, errno.ENOTTY):
            with self.subTest(failure=failure):
                self.camera._extended = True

                def ioctl(fd, command, buffer, mutate):
                    if command == v.VIDIOC_QUERY_EXT_CTRL:
                        raise OSError(failure, "legacy")
                    query = v._QueryCtrl.from_buffer(buffer)
                    if query.id == 100 | v.NEXT_CTRL:
                        raise OSError(errno.EINVAL, "end")
                    self.query(buffer)

                self.ioctl.side_effect = ioctl
                self.assertEqual(list(self.camera.controls()), [100])
                self.assertFalse(self.camera._extended)

    def test_descriptor_refreshes_flags(self):
        flags = iter([v.INACTIVE_FLAG, v.VOLATILE_FLAG])
        self.ioctl.side_effect = lambda fd, cmd, buf, mutate: self.query(buf, flags=next(flags))
        self.assertEqual(self.camera.descriptor(100).flags, v.INACTIVE_FLAG)
        self.assertEqual(self.camera.descriptor(100).flags, v.VOLATILE_FLAG)

    def test_descriptor_legacy_fallback(self):
        def ioctl(fd, command, buffer, mutate):
            if command == v.VIDIOC_QUERY_EXT_CTRL:
                raise OSError(errno.ENOTTY, "legacy")
            self.query(buffer)

        self.ioctl.side_effect = ioctl
        self.assertEqual(self.camera.descriptor(100).id, 100)
        self.assertFalse(self.camera._extended)

    def test_inactive_value_out_of_range_does_not_break_enumeration(self):
        def ioctl(fd, command, buffer, mutate):
            if command == v.VIDIOC_G_CTRL:
                v._Value.from_buffer(buffer).value = 0
            else:
                if v._QueryExtCtrl.from_buffer(buffer).id == 100 | v.NEXT_CTRL:
                    raise OSError(errno.EINVAL, "end")
                self.query(buffer, minimum=1, maximum=500, default_value=100, flags=v.INACTIVE_FLAG)

        self.ioctl.side_effect = ioctl
        self.assertEqual(self.camera.controls()[100].minimum, 1)
        self.assertEqual(self.camera.get(100), 0)

    def test_set_returns_get_readback_not_requested_or_s_ctrl_value(self):
        def ioctl(fd, command, buffer, mutate):
            value = v._Value.from_buffer(buffer)
            self.assertEqual(value.id, 100)
            if command == v.VIDIOC_S_CTRL:
                self.assertEqual(value.value, 19)
                value.value = 18
            else:
                self.assertEqual(command, v.VIDIOC_G_CTRL)
                value.value = 17

        self.ioctl.side_effect = ioctl
        self.assertEqual(self.camera.set(100, 19), 17)

    def test_eintr_retry(self):
        def finish(fd, command, buffer, mutate):
            v._Value.from_buffer(buffer).value = -7

        calls = 0

        def ioctl(*args):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError(errno.EINTR, "interrupted")
            finish(*args)

        self.ioctl.side_effect = ioctl
        self.assertEqual(self.camera.get(100), -7)
        self.assertEqual(calls, 2)

    def test_io_errors_not_silently_treated_as_end(self):
        self.ioctl.side_effect = OSError(errno.EIO, "failure")
        for operation in (self.camera.controls, lambda: self.camera.get(100), lambda: self.camera.set(100, 1)):
            with self.assertRaises(OSError) as caught:
                operation()
            self.assertEqual(caught.exception.errno, errno.EIO)

    def test_nonadvancing_enumeration_fails(self):
        self.ioctl.side_effect = lambda fd, cmd, buf, mutate: self.query(buf)
        with self.assertRaises(OSError):
            self.camera.controls()

    def test_invalid_numeric_values_do_not_wrap(self):
        for control_id, value in ((-1, 0), (1 << 32, 0), (100, 1 << 31), (100, -(1 << 31) - 1), (100, 1.5)):
            with self.subTest(control_id=control_id, value=value), self.assertRaises(ValueError):
                self.camera.set(control_id, value)
        self.ioctl.assert_not_called()

    def test_bool_numeric_arguments_rejected_before_ioctl(self):
        for value in (False, True):
            for operation in (lambda: self.camera.get(value),
                              lambda: self.camera.descriptor(value),
                              lambda: self.camera.set(value, 0),
                              lambda: self.camera.set(100, value)):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    operation()
        self.ioctl.assert_not_called()

    def test_camera_ctrls_preset_names(self):
        for label, expected in (("White Balance, Automatic", "white_balance_automatic"),
                                ("Exposure (Absolute)", "exposure_absolute"),
                                ("Pan (Absolute)", "pan_absolute"),
                                ("A/B & C.D", "ab_cd"), ("Power Line Frequency", "power_line_frequency")):
            self.assertEqual(v.slug(label), expected)
        self.assertEqual(v.RESTORE_PRIORITY, (0x0098090C, 0x009A0901, 0x009A090C))
        self.assertEqual((v.DISABLED_FLAG, v.READ_ONLY_FLAG, v.INACTIVE_FLAG, v.VOLATILE_FLAG), (1, 4, 16, 128))


if __name__ == "__main__":
    unittest.main()