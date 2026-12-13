"""Owner-side bindings for include/camera_broker.h ABI version 4."""

import ctypes as C
from dataclasses import dataclass
import errno
import fcntl
import os

from .v4l2 import BOOLEAN, INTEGER, MENU, Control, _integer, _ioc, _ioctl


CB_ABI_VERSION = 4
CB_FRAME_WIDTH = 2560
CB_FRAME_HEIGHT = 1440
CB_FRAME_FPS = 30
CB_FRAME_STRIDE = CB_FRAME_WIDTH * 2
CB_FRAME_BYTES = CB_FRAME_STRIDE * CB_FRAME_HEIGHT
CB_MAX_MENU = 32
CB_NAME_SIZE = 32
CB_OP_GET = 1
CB_OP_SET = 2
CB_REQ_WRITER_ARMED = 1
CB_MAX_CLIENTS = 16
CB_MIN_WIDTH = 160
CB_MIN_HEIGHT = 120
MJPG = int.from_bytes(b'MJPG', 'little')
YUYV = int.from_bytes(b'YUYV', 'little')


class _Client(C.Structure):
    _fields_ = [('id', C.c_uint64), ('generation', C.c_uint64)] + [
        (name, C.c_uint32) for name in ('pixel_format', 'width', 'height',
                                      'interval_numerator', 'interval_denominator', 'sizeimage')]


class _Clients(C.Structure):
    _fields_ = [('count', C.c_uint32), ('reserved', C.c_uint32),
                ('clients', _Client * CB_MAX_CLIENTS)]


class _Frame(C.Structure):
    _fields_ = [(name, C.c_uint64) for name in ('id', 'generation', 'timestamp_ns', 'data')] + [
        ('bytesused', C.c_uint32), ('reserved', C.c_uint32)]


@dataclass(frozen=True)
class Client:
    id: int
    generation: int
    pixel_format: int
    width: int
    height: int
    interval_numerator: int
    interval_denominator: int
    sizeimage: int

    def __post_init__(self):
        for name in ('id', 'generation'):
            if not _integer(getattr(self, name), 64):
                raise ValueError(f'{name} must be nonzero')
        for name in ('pixel_format', 'width', 'height', 'interval_numerator',
                     'interval_denominator', 'sizeimage'):
            _integer(getattr(self, name), 32)
        if self.pixel_format not in (MJPG, YUYV):
            raise ValueError('Unsupported client pixel format')
        if (not CB_MIN_WIDTH <= self.width <= CB_FRAME_WIDTH or self.width % 2
                or not CB_MIN_HEIGHT <= self.height <= CB_FRAME_HEIGHT or self.height % 2):
            raise ValueError('Client dimensions outside supported even bounds')
        if (not self.interval_numerator or not self.interval_denominator
                or not self.interval_numerator <= self.interval_denominator <= 30 * self.interval_numerator):
            raise ValueError('Client frame interval must represent 1..30 FPS')
        expected = self.width * self.height * 2 if self.pixel_format == YUYV else self.width * self.height * 3 + 65536
        if self.sizeimage != expected:
            raise ValueError('Client buffer capacity differs from ABI profile')


class _Control(C.Structure):
    _fields_ = [
        ("id", C.c_uint32), ("type", C.c_uint32),
        ("minimum", C.c_int32), ("maximum", C.c_int32),
        ("step", C.c_int32), ("default_value", C.c_int32),
        ("flags", C.c_uint32), ("menu_mask", C.c_uint32),
        ("name", C.c_char * CB_NAME_SIZE),
        ("menus", (C.c_char * CB_NAME_SIZE) * CB_MAX_MENU),
    ]


class _Request(C.Structure):
    _fields_ = [
        ("sequence", C.c_uint64), ("operation", C.c_uint32),
        ("id", C.c_uint32), ("value", C.c_int32),
        ("client", C.c_uint32), ("flags", C.c_uint32),
    ]


class _Reply(C.Structure):
    _fields_ = [
        ("sequence", C.c_uint64), ("status", C.c_int32),
        ("value", C.c_int32), ("flags", C.c_uint32), ("reserved", C.c_uint32),
    ]


CB_IOC_VERSION = _ioc(2, "B", 0x40, C.c_uint32)
CB_IOC_REGISTER = _ioc(1, "B", 0x41, _Control)
CB_IOC_NEXT = _ioc(2, "B", 0x42, _Request)
CB_IOC_REPLY = _ioc(1, "B", 0x43, _Reply)
CB_IOC_READERS = _ioc(2, "B", 0x44, C.c_uint32)
CB_IOC_CLIENTS = _ioc(2, "B", 0x45, _Clients)
CB_IOC_SUBMIT = _ioc(1, "B", 0x46, _Frame)


@dataclass(frozen=True)
class Request:
    sequence: int
    operation: int
    id: int
    value: int
    client: int = 0
    flags: int = 0


def _name(value):
    data = value.encode("utf-8")
    if not data or b"\0" in data or len(data) >= CB_NAME_SIZE:
        raise ValueError("ABI names must contain 1..31 UTF-8 bytes, without NUL")
    return data


def _control(control):
    result = _Control(
        id=_integer(control.id, 32), type=_integer(control.type, 32),
        minimum=_integer(control.minimum, 32, True),
        maximum=_integer(control.maximum, 32, True),
        step=_integer(control.step, 32, True),
        default_value=_integer(control.default, 32, True),
        flags=_integer(control.flags, 32), name=_name(control.name),
    )
    if control.type not in (INTEGER, BOOLEAN, MENU):
        raise ValueError("ABI supports only integer, boolean and menu controls")
    if not control.minimum <= control.default <= control.maximum:
        raise ValueError("default must be in the advertised range")
    if control.type == MENU:
        if not 0 <= control.minimum <= control.maximum < CB_MAX_MENU or control.step != 1:
            raise ValueError("invalid ABI menu bounds or step")
        if control.default not in control.menus:
            raise ValueError("menu default must be a present index")
        for index, name in control.menus.items():
            _integer(index, 32)
            if not control.minimum <= index <= control.maximum:
                raise ValueError("menu index outside advertised range")
            result.menu_mask |= 1 << index
            result.menus[index].value = _name(name)
    else:
        if control.menus or control.step <= 0 or (control.default - control.minimum) % control.step:
            raise ValueError("invalid scalar step, default or menus")
        if control.type == BOOLEAN and (control.minimum, control.maximum, control.step) != (0, 1, 1):
            raise ValueError("boolean controls require range 0..1 and step 1")
    return result


class BrokerEndpoint:
    def __init__(self, path="/dev/camera-broker-control"):
        self.path = os.fspath(path)
        self._fd = os.open(self.path, os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            version = C.c_uint32()
            _ioctl(self.fileno(), CB_IOC_VERSION, version)
            if version.value != CB_ABI_VERSION:
                raise OSError(errno.EPROTO, f"unsupported camera-broker ABI version {version.value}")
        except BaseException:
            self.close()
            raise

    def fileno(self):
        if self._fd < 0:
            raise ValueError("broker endpoint is closed")
        return self._fd

    def close(self):
        if self._fd >= 0:
            fd, self._fd = self._fd, -1
            os.close(fd)

    def __enter__(self):
        self.fileno()
        return self

    def __exit__(self, *exc):
        self.close()

    def register(self, control: Control):
        _ioctl(self.fileno(), CB_IOC_REGISTER, _control(control))

    def next_request(self) -> Request | None:
        request = _Request()
        try:
            _ioctl(self.fileno(), CB_IOC_NEXT, request)
        except OSError as error:
            if error.errno == errno.EAGAIN:
                return None
            raise
        return Request(request.sequence, request.operation, request.id, request.value,
                       request.client, request.flags)

    def reply(self, request: Request, status: int, value=0, flags=0):
        status = _integer(status, 32, True)
        if status > 0:
            raise ValueError("reply status must be zero or negative errno")
        reply = _Reply(sequence=_integer(request.sequence, 64), status=status,
                       value=_integer(value, 32, True), flags=_integer(flags, 32))
        _ioctl(self.fileno(), CB_IOC_REPLY, reply)

    def readers(self) -> int:
        readers = C.c_uint32()
        _ioctl(self.fileno(), CB_IOC_READERS, readers)
        return readers.value

    def clients(self) -> tuple[Client, ...]:
        snapshot = _Clients()
        _ioctl(self.fileno(), CB_IOC_CLIENTS, snapshot)
        if snapshot.reserved or snapshot.count > CB_MAX_CLIENTS:
            raise ValueError('Invalid driver client snapshot')
        result = tuple(Client(**{name: getattr(entry, name) for name, _ in _Client._fields_})
                       for entry in snapshot.clients[:snapshot.count])
        if len({client.id for client in result}) != len(result):
            raise ValueError('Duplicate client identifiers')
        return result

    def submit_frame(self, client: Client, data, timestamp_ns: int) -> bool:
        """One bounded frame into one client's queued buffer. No explicit retry.

        Writable contiguous payloads are borrowed; read-only payloads are copied
        for a stable ctypes address. Callers must not modify them until return.
        No Python lock shared with hardware/control RPC is taken here. CPython
        may transparently retry EINTR; the driver must not return it after
        publishing a buffer. Stale/full/rate-limited queues simply drop the frame.
        """
        fd = self.fileno()
        if not isinstance(client, Client):
            raise TypeError('Client descriptor required')
        timestamp_ns = _integer(timestamp_ns, 64)
        if not timestamp_ns:
            raise ValueError('A monotonic frame timestamp is required')
        view = memoryview(data)
        if not view.c_contiguous:
            raise ValueError("frame buffer must be C-contiguous")
        view = view.cast("B")
        if (not 0 < view.nbytes <= client.sizeimage
                or (client.pixel_format == YUYV and view.nbytes != client.sizeimage)):
            raise ValueError('Frame byte count does not match client format/capacity')
        array = C.c_ubyte * view.nbytes
        backing = array.from_buffer_copy(view) if view.readonly else array.from_buffer(view)
        frame = _Frame(id=client.id, generation=client.generation, timestamp_ns=timestamp_ns,
                       data=C.addressof(backing), bytesused=view.nbytes)
        try:
            fcntl.ioctl(fd, CB_IOC_SUBMIT, bytearray(bytes(frame)), True)
        except OSError as error:
            if error.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.ESTALE):
                return False
            raise
        return True