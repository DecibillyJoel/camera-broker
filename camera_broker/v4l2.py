"""Small Linux V4L2 scalar-control adapter; no capture or implicit writes."""

import ctypes as C
from dataclasses import dataclass
import errno
import fcntl
import logging
import os
import re


RESTORE_PRIORITY = (0x0098090C, 0x009A0901, 0x009A090C)
DISABLED_FLAG = 0x0001
READ_ONLY_FLAG = 0x0004
INACTIVE_FLAG = 0x0010
VOLATILE_FLAG = 0x0080
HAS_PAYLOAD_FLAG = 0x0100
NEXT_CTRL = 0x80000000
INTEGER = 1
BOOLEAN = 2
MENU = 3


@dataclass
class Control:
    id: int
    name: str
    type: int
    minimum: int
    maximum: int
    step: int
    default: int
    flags: int
    menus: dict[int, str]


def slug(name: str) -> str:
    """CameraCtrls preset text ID, kept separate from the hardware label.

    Match installed CameraCtrls.to_text_id: delete ,&(.)/, translate spaces
    and hyphens, then collapse pairs of underscores once (not repeatedly).
    """
    return re.sub(r"[ -]", "_", re.sub(r"[,&(.)/]", "", name.lower())).replace("__", "_")


class _QueryCtrl(C.Structure):
    _fields_ = [
        ("id", C.c_uint32), ("type", C.c_uint32), ("name", C.c_char * 32),
        ("minimum", C.c_int32), ("maximum", C.c_int32), ("step", C.c_int32),
        ("default_value", C.c_int32), ("flags", C.c_uint32),
        ("reserved", C.c_uint32 * 2),
    ]


class _QueryExtCtrl(C.Structure):
    _fields_ = [
        ("id", C.c_uint32), ("type", C.c_uint32), ("name", C.c_char * 32),
        ("minimum", C.c_int64), ("maximum", C.c_int64), ("step", C.c_uint64),
        ("default_value", C.c_int64), ("flags", C.c_uint32),
        ("elem_size", C.c_uint32), ("elems", C.c_uint32),
        ("nr_of_dims", C.c_uint32), ("dims", C.c_uint32 * 4),
        ("reserved", C.c_uint32 * 32),
    ]


class _MenuUnion(C.Union):
    _fields_ = [("name", C.c_char * 32), ("value", C.c_int64)]


class _QueryMenu(C.Structure):
    _pack_ = 1
    _anonymous_ = ("item",)
    _fields_ = [
        ("id", C.c_uint32), ("index", C.c_uint32), ("item", _MenuUnion),
        ("reserved", C.c_uint32),
    ]


class _Value(C.Structure):
    _fields_ = [("id", C.c_uint32), ("value", C.c_int32)]


def _ioc(direction, kind, number, structure):
    """Linux asm-generic ioctl encoding, checked against installed C headers."""
    return (direction << 30) | (C.sizeof(structure) << 16) | (ord(kind) << 8) | number


VIDIOC_G_CTRL = _ioc(3, "V", 27, _Value)
VIDIOC_S_CTRL = _ioc(3, "V", 28, _Value)
VIDIOC_QUERYCTRL = _ioc(3, "V", 36, _QueryCtrl)
VIDIOC_QUERYMENU = _ioc(3, "V", 37, _QueryMenu)
VIDIOC_QUERY_EXT_CTRL = _ioc(3, "V", 103, _QueryExtCtrl)


def _ioctl(fd, command, argument):
    # Mutable buffers also support cb_control, which exceeds fcntl's 1024-byte
    # limit for immutable buffers. Copy back only after successful completion.
    buffer = bytearray(C.string_at(C.addressof(argument), C.sizeof(argument)))
    while True:
        try:
            fcntl.ioctl(fd, command, buffer, True)
            break
        except OSError as error:
            if error.errno != errno.EINTR:
                raise
    C.memmove(C.addressof(argument), bytes(buffer), len(buffer))


def _integer(value, bits, signed=False):
    minimum = -(1 << (bits - 1)) if signed else 0
    maximum = (1 << (bits - int(signed))) - 1
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"value {value!r} does not fit {'signed' if signed else 'unsigned'} {bits} bits")
    return value


def _text(value):
    return bytes(value).split(b"\0", 1)[0].decode("utf-8", errors="replace")


class PhysicalCamera:
    def __init__(self, path):
        self.path = os.fspath(path)
        self._fd = os.open(self.path, os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
        self._extended = True
        self._warned_menu_defaults = set()

    def fileno(self):
        if self._fd < 0:
            raise ValueError("camera is closed")
        return self._fd

    def close(self):
        if self._fd >= 0:
            fd, self._fd = self._fd, -1
            os.close(fd)  # Do not retry close: the fd might have been reused.

    def __enter__(self):
        self.fileno()
        return self

    def __exit__(self, *exc):
        self.close()

    def _query(self, control_id):
        query = (_QueryExtCtrl if self._extended else _QueryCtrl)(id=control_id)
        _ioctl(self.fileno(), VIDIOC_QUERY_EXT_CTRL if self._extended else VIDIOC_QUERYCTRL, query)
        return query

    def _descriptor(self, query):
        if query.type not in (INTEGER, BOOLEAN, MENU) or query.flags & HAS_PAYLOAD_FLAG:
            raise ValueError("unsupported control class, type or payload")
        if isinstance(query, _QueryExtCtrl) and (query.nr_of_dims or query.elems > 1):
            raise ValueError("array control is not scalar")
        for value in (query.minimum, query.maximum, query.step, query.default_value):
            _integer(value, 32, signed=True)
        menus = {}
        default = query.default_value
        step = query.step
        if query.type == MENU:
            if not 0 <= query.minimum <= query.maximum < 32:
                raise ValueError("menu indexes cannot fit broker ABI v1")
            for index in range(query.minimum, query.maximum + 1):
                item = _QueryMenu(id=query.id, index=index)
                try:
                    _ioctl(self.fileno(), VIDIOC_QUERYMENU, item)
                except OSError as error:
                    if error.errno == errno.EINVAL:  # Sparse menus are normal.
                        continue
                    raise
                menus[index] = _text(item.name)
            if not menus:
                raise ValueError("menu has no supported indexes")
            if default not in menus:
                default = min(menus)
                warning_key = (query.id, query.default_value, default)
                if warning_key not in self._warned_menu_defaults:
                    logging.warning("Control %#x has absent menu default %d; advertising %d without setting hardware",
                                    query.id, query.default_value, default)
                    self._warned_menu_defaults.add(warning_key)
            step = 1  # V4L2 ignores menu step; broker ABI requires 1.
        return Control(query.id, _text(query.name), query.type, query.minimum,
                       query.maximum, step, default, query.flags, menus)

    def controls(self) -> dict[int, Control]:
        result = {}
        previous = 0
        while True:
            try:
                query = self._query(previous | NEXT_CTRL)
            except OSError as error:
                if self._extended and previous == 0 and error.errno in (errno.ENOTTY, errno.EINVAL):
                    self._extended = False
                    continue
                if error.errno == errno.EINVAL:
                    return result
                raise
            if query.id <= previous or query.id & NEXT_CTRL:
                raise OSError(errno.EIO, "V4L2 enumeration did not advance")
            previous = query.id
            if query.type == 6:  # V4L2_CTRL_TYPE_CTRL_CLASS is a normal group marker.
                continue
            try:
                result[query.id] = self._descriptor(query)
            except ValueError as error:
                logging.warning("Skipping control %#x (%s): %s", query.id, _text(query.name), error)

    def descriptor(self, control_id) -> Control:
        """Query metadata again so flags reflect the current auto/manual state."""
        control_id = _integer(control_id, 32)
        try:
            query = self._query(control_id)
        except OSError as error:
            if not self._extended or error.errno not in (errno.ENOTTY, errno.EINVAL):
                raise
            # EINVAL can also mean an unknown id. Only remember legacy mode
            # after a successful legacy query.
            query = _QueryCtrl(id=control_id)
            _ioctl(self.fileno(), VIDIOC_QUERYCTRL, query)
            self._extended = False
        return self._descriptor(query)

    def get(self, control_id) -> int:
        value = _Value(id=_integer(control_id, 32))
        _ioctl(self.fileno(), VIDIOC_G_CTRL, value)
        # Inactive absolute controls can report values outside advertised bounds.
        return value.value

    def set(self, control_id, value) -> int:
        control_id = _integer(control_id, 32)
        argument = _Value(id=control_id, value=_integer(value, 32, signed=True))
        _ioctl(self.fileno(), VIDIOC_S_CTRL, argument)
        return self.get(control_id)