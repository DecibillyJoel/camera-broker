#!/usr/bin/env python3
"""Explicit, temporary C200 integration test. Never writes video to disk.

Run only from the reviewed elevated test setup, as an unprivileged test user, with the original
restoration services paused. This helper does not install policy or load modules.
"""

import argparse
import base64
import ctypes as C
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

from camera_broker.config import resolve_physical_device
from camera_broker.memory import SettingsMemory, SKIP_FLAGS, valid_value
from camera_broker.v4l2 import PhysicalCamera, _ioc, _ioctl


def _physical_node():
    """The single by-id capture node, or a placeholder when no camera is attached."""
    try:
        return resolve_physical_device('auto')
    except ValueError:
        return '/dev/v4l/by-id/usb-camera-video-index0'


PHYSICAL = _physical_node()
BRIGHTNESS = 0x00980900


class PixelFormat(C.Structure):
    _fields_ = [(name, C.c_uint32) for name in (
        'width', 'height', 'pixelformat', 'field', 'bytesperline', 'sizeimage',
        'colorspace', 'priv', 'flags', 'ycbcr_enc', 'quantization', 'xfer_func')]


class FormatUnion(C.Union):
    _fields_ = [('pix', PixelFormat), ('raw', C.c_ubyte * 200), ('align', C.c_uint64)]


class Format(C.Structure):
    _fields_ = [('type', C.c_uint32), ('fmt', FormatUnion)]


class Fraction(C.Structure):
    _fields_ = [('numerator', C.c_uint32), ('denominator', C.c_uint32)]


class CaptureParm(C.Structure):
    _fields_ = [('capability', C.c_uint32), ('capturemode', C.c_uint32),
                ('timeperframe', Fraction), ('extendedmode', C.c_uint32),
                ('readbuffers', C.c_uint32), ('reserved', C.c_uint32 * 4)]


class ParmUnion(C.Union):
    _fields_ = [('capture', CaptureParm), ('raw', C.c_ubyte * 200)]


class StreamParm(C.Structure):
    _fields_ = [('type', C.c_uint32), ('parm', ParmUnion)]


G_FMT, S_FMT = (_ioc(3, 'V', n, Format) for n in (4, 5))
G_PARM, S_PARM = (_ioc(3, 'V', n, StreamParm) for n in (21, 22))


def state_file():
    usb = Path('/sys/class/video4linux') / Path(PHYSICAL).resolve().name / 'device'
    usb = usb.resolve(strict=True).parent
    candidates = []
    for interface in usb.iterdir():
        if not interface.name.startswith(usb.name + ':'):
            continue
        if ((interface / 'bInterfaceClass').read_text().strip() == '0e'
                and (interface / 'bInterfaceSubClass').read_text().strip() == '02'):
            candidates.append(interface / 'bAlternateSetting')
    if len(candidates) != 1:
        raise RuntimeError(f'Cannot identify one C200 streaming interface: {candidates}')
    return candidates[0]


def wait_until(predicate, description, seconds=8):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.1)
    raise RuntimeError('Timed out: ' + description)


def capture_snapshot(path):
    with PhysicalCamera(PHYSICAL) as camera:
        fmt, parm = Format(type=1), StreamParm(type=1)
        _ioctl(camera.fileno(), G_FMT, fmt)
        _ioctl(camera.fileno(), G_PARM, parm)
        values = {}
        skipped = []
        for cid, control in camera.controls().items():
            if control.flags & SKIP_FLAGS:
                skipped.append(control.name)
                continue
            value = camera.get(cid)
            if not valid_value(control, value):
                raise ValueError(f'Cannot reliably restore {control.name}: {value}')
            values[str(cid)] = value
        data = {'physical_device': PHYSICAL, 'controls': values,
                'format': base64.b64encode(bytes(fmt)).decode(),
                'parm': base64.b64encode(bytes(parm)).decode(), 'skipped': skipped}
        with path.open('x') as stream:
            json.dump(data, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
    print(f'Snapshot saved; {len(values)} writable controls, format and frame rate.', flush=True)
    print('Excluded inactive/automatic/read-only values:', ', '.join(skipped), flush=True)


def restore_snapshot(path):
    data = json.loads(path.read_text())
    if data['physical_device'] != PHYSICAL:
        raise ValueError('Snapshot camera mismatch')
    fmt = Format.from_buffer_copy(base64.b64decode(data['format'], validate=True))
    parm = StreamParm.from_buffer_copy(base64.b64decode(data['parm'], validate=True))
    expected_format = (fmt.fmt.pix.width, fmt.fmt.pix.height, fmt.fmt.pix.pixelformat)
    expected_rate = (parm.parm.capture.timeperframe.numerator, parm.parm.capture.timeperframe.denominator)
    with PhysicalCamera(PHYSICAL) as camera:
        actual_fmt, actual_parm = Format(type=1), StreamParm(type=1)
        _ioctl(camera.fileno(), G_FMT, actual_fmt)
        _ioctl(camera.fileno(), G_PARM, actual_parm)
        actual_format = (actual_fmt.fmt.pix.width, actual_fmt.fmt.pix.height, actual_fmt.fmt.pix.pixelformat)
        actual_rate = (actual_parm.parm.capture.timeperframe.numerator,
                       actual_parm.parm.capture.timeperframe.denominator)
        failures = []
        # A suspended PipeWire client may retain buffer ownership. Do not issue
        # S_FMT/S_PARM unnecessarily when the test never changed the profile.
        # A real format failure must not prevent independent controls rollback.
        if actual_format != expected_format:
            try:
                _ioctl(camera.fileno(), S_FMT, fmt)
                _ioctl(camera.fileno(), G_FMT, actual_fmt)
                actual_format = (actual_fmt.fmt.pix.width, actual_fmt.fmt.pix.height,
                                 actual_fmt.fmt.pix.pixelformat)
                _ioctl(camera.fileno(), G_PARM, actual_parm)
                actual_rate = (actual_parm.parm.capture.timeperframe.numerator,
                               actual_parm.parm.capture.timeperframe.denominator)
            except OSError as error:
                failures.append(('format', str(error)))
        if actual_rate != expected_rate:
            try:
                _ioctl(camera.fileno(), S_PARM, parm)
                _ioctl(camera.fileno(), G_PARM, actual_parm)
                actual_rate = (actual_parm.parm.capture.timeperframe.numerator,
                               actual_parm.parm.capture.timeperframe.denominator)
            except OSError as error:
                failures.append(('rate', str(error)))
        if actual_format != expected_format or actual_rate != expected_rate:
            failures.append(('profile', f'{actual_format} {actual_rate} != {expected_format} {expected_rate}'))
        memory = SettingsMemory(path.parent / 'restore-unused.json', PHYSICAL)
        memory.values = {int(cid): value for cid, value in data['controls'].items()}
        failures.extend(memory.enforce(camera))
        if failures:
            raise RuntimeError(f'Incomplete hardware rollback: {failures}')
    print('Pre-test writable controls, video format and frame rate restored and verified.', flush=True)


def terminate(process):
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=7)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=2)


def reader_summary(path, expected_frames=None):
    """Metadata only; v4l2-ctl writes frame payloads to /dev/null."""
    rows = re.findall(r'cap dqbuf:.*?seq:\s*(\d+).*?bytesused:\s*(\d+).*?ts:\s*([\d.]+)',
                      path.read_text())
    if len(rows) < 2:
        raise RuntimeError(f'No usable frame timing in {path}')
    if expected_frames is not None and len(rows) != expected_frames:
        raise RuntimeError(f'Expected {expected_frames} frames in {path}, received {len(rows)}')
    if any(int(row[1]) <= 0 for row in rows):
        raise RuntimeError(f'Empty frame payload in {path}')
    if any(float(after[2]) <= float(before[2]) for before, after in zip(rows, rows[1:])):
        raise RuntimeError(f'Non-increasing frame timestamps in {path}')
    elapsed = float(rows[-1][2]) - float(rows[0][2])
    if elapsed <= 0:
        raise RuntimeError(f'Non-increasing frame timestamps in {path}')
    summary = {'frames': len(rows), 'first_sequence': int(rows[0][0]),
               'last_sequence': int(rows[-1][0]), 'fps': (len(rows) - 1) / elapsed,
               'frame_sizes': sorted({int(row[1]) for row in rows})}
    print(path.name + ': ' + json.dumps(summary), flush=True)
    return summary


class DiscardEndpoint:
    """One real ABI3 descriptor, but no kernel transport or queue/rate validation."""

    def __init__(self, config):
        from camera_broker.ipc import Client, YUYV
        self.client = Client(id=1, generation=1, pixel_format=YUYV,
                             width=config.width, height=config.height,
                             interval_numerator=1, interval_denominator=config.fps,
                             sizeimage=config.width * config.height * 2)
        self.times = []
        self.last_timestamp_ns = 0

    def submit_frame(self, client, data, timestamp_ns):
        if client != self.client or memoryview(data).nbytes != client.sizeimage:
            raise ValueError('Diagnostic received an unexpected client or YUYV payload size')
        if timestamp_ns <= self.last_timestamp_ns:
            raise ValueError('Diagnostic received a non-increasing source timestamp')
        self.last_timestamp_ns = timestamp_ns
        self.times.append(time.monotonic())
        return True


def conversion_diagnostic(config_path):
    """Exercise production YUYV conversion; discard output without kernel submission."""
    from camera_broker.config import Config
    from camera_broker.pipeline import Pipeline

    config = Config.load(config_path)
    memory = SettingsMemory(config.state_file, PHYSICAL)
    endpoint = DiscardEndpoint(config)
    times = endpoint.times
    pipeline = Pipeline(config, endpoint)
    pipeline.update_clients((endpoint.client,))
    cpu = time.process_time()
    started = time.monotonic()
    with PhysicalCamera(PHYSICAL) as camera:
        try:
            pipeline.start(camera.initialize_capture)
            next_enforce = started + 1
            while len(times) < 90 and time.monotonic() - started < 15:
                pipeline.check()
                if time.monotonic() >= next_enforce:
                    failures = memory.enforce(camera)
                    if failures:
                        raise RuntimeError(f'Diagnostic settings enforcement failed: {failures}')
                    next_enforce = time.monotonic() + config.enforce_seconds
                time.sleep(0.05)
            pipeline.check()
        finally:
            pipeline.stop()
    if len(times) < 90:
        raise RuntimeError(f'Conversion diagnostic received only {len(times)} frames')
    if pipeline.submitted_frames != len(times):
        raise RuntimeError('Conversion diagnostic submission count mismatch')
    print(json.dumps({'stage': 'production-conversion-without-kernel-submission',
                      'abi': 3, 'pixel_format': 'YUYV', 'clients': 1,
                      'kernel_transport_tested': False,
                      'decoded_frames': pipeline.decoded_frames,
                      'converted_frames': pipeline.converted_frames,
                      'submitted_frames': pipeline.submitted_frames,
                      'dropped_frames': pipeline.dropped_frames,
                      'source_dropped_frames': pipeline.source_dropped_frames,
                      'frames': len(times), 'fps': (len(times) - 1) / (times[-1] - times[0]),
                      'last_60_fps': 59 / (times[-1] - times[-60]),
                      'cpu_seconds': time.process_time() - cpu,
                      'elapsed_seconds': time.monotonic() - started}), flush=True)


def cleanup_test(readers, broker, logs, snapshot):
    """Attempt every cleanup operation even if an earlier one fails."""
    failures = []
    for process in [*readers, broker]:
        try:
            terminate(process)
        except (OSError, subprocess.TimeoutExpired) as error:
            failures.append(str(error))
    for log in logs:
        try:
            log.close()
        except OSError as error:
            failures.append(str(error))
    # Never claim restoration while a stalled test process still owns hardware.
    if any(p is not None and p.poll() is None for p in [*readers, broker]):
        failures.append('Test process is still alive; snapshot retained, hardware rollback not attempted')
    else:
        try:
            restore_snapshot(snapshot)
        except Exception as error:
            failures.append(str(error))
    if failures:
        raise RuntimeError(f'Test cleanup failed: {failures}')


def run_mixed_readers(work, virtual_path, executable, readers, logs):
    """Capture three independent profiles concurrently; retain metadata only."""
    jobs = []
    for profile in ('native', 'raw', 'scaled'):
        path = work / f'mixed-{profile}.log'
        log = path.open('wb')
        logs.append(log)
        process = subprocess.Popen([
            str(executable), '--explicit-real-camera-test', virtual_path, profile],
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        readers.append(process)
        jobs.append((profile, process, log, path))
    deadline = time.monotonic() + 42
    results = []
    for profile, process, log, path in jobs:
        process.wait(timeout=max(0.1, deadline - time.monotonic()))
        log.close()
        if process.returncode != 0:
            raise RuntimeError(f'Mixed {profile} reader failed; inspect {path}')
        result = json.loads(path.read_text())
        if result['profile'] != profile or result['buffers'] != 6:
            raise RuntimeError(f'Unexpected mixed reader result: {result}')
        if result['frames_different_from_first'] == 0:
            raise RuntimeError(f'Mixed {profile} delivered only identical payloads')
        results.append(result)
        print('Mixed reader: ' + json.dumps(result), flush=True)
    if max(r['first_timestamp_us'] for r in results) >= min(r['last_timestamp_us'] for r in results):
        raise RuntimeError('Mixed readers did not overlap in source time')
    if results[2]['last_timestamp_us'] <= max(r['last_timestamp_us'] for r in results[:2]):
        raise RuntimeError('Scaled reader did not outlive the other mixed readers')
    print('Three mixed-profile six-buffer readers overlapped and closed independently.', flush=True)


def run_check(work, preset, devices=None, diagnose=False, mixed_reader=None):
    if os.geteuid() == 0:
        raise RuntimeError('The real-camera test must run as the normal user, not root')
    work = work.resolve(strict=True)
    devices = work if devices is None else devices.resolve(strict=True)
    virtual_path = str(devices / 'video')
    control_path = str(devices / 'control')
    os.umask(0o077)
    indicator = state_file()
    if int(indicator.read_text()) != 0:
        raise RuntimeError('Physical camera is already streaming; close its consumers first')
    snapshot = work / 'before.json'
    capture_snapshot(snapshot)
    config = work / 'config.toml'
    settings = work / 'settings.json'
    config.write_text('\n'.join((
        f'physical_device = {json.dumps(PHYSICAL)}',
        f'virtual_device = {json.dumps(virtual_path)}',
        f'control_device = {json.dumps(control_path)}',
        f'initial_preset = {json.dumps(str(preset))}',
        f'state_file = {json.dumps(str(settings))}',
        'width = 2560', 'height = 1440', 'fps = 30', 'enforce_seconds = 2.0', '')))
    broker = None
    readers = []
    logs = []

    def start_broker():
        log = (work / f'broker-{len(logs)}.log').open('wb')
        logs.append(log)
        return subprocess.Popen([sys.executable, '-B', '-m', 'camera_broker', '--config', str(config)],
                                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)

    def ready():
        if broker.poll() is not None:
            raise RuntimeError(f'Broker exited {broker.returncode}; inspect broker log')
        if not settings.exists():
            return False
        try:
            with PhysicalCamera(virtual_path) as virtual:
                virtual.get(BRIGHTNESS)
            return True
        except OSError:
            return False

    def start_reader(number, frames):
        log = (work / f'reader-{number}.log').open('wb')
        logs.append(log)
        process = subprocess.Popen([
            '/usr/bin/v4l2-ctl', '--device=' + virtual_path, '--stream-mmap=6', '--stream-poll',
            f'--stream-count={frames}', '--stream-to=/dev/null', '--verbose'],
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        readers.append(process)
        return process

    try:
        broker = start_broker()
        wait_until(ready, 'broker control registration', 12)
        time.sleep(0.5)
        if int(indicator.read_text()) != 0:
            raise RuntimeError('Broker started capture without a reader')
        with PhysicalCamera(virtual_path) as virtual, PhysicalCamera(PHYSICAL) as physical:
            initial = virtual.get(BRIGHTNESS)
            control = physical.descriptor(BRIGHTNESS)
            target = initial + control.step if initial + control.step <= control.maximum else initial - control.step
            if virtual.set(BRIGHTNESS, target) != target or physical.get(BRIGHTNESS) != target:
                raise RuntimeError('Virtual brightness did not reach hardware')
            remembered = json.loads(settings.read_text())['controls'].get(str(BRIGHTNESS))
            if remembered != target:
                raise RuntimeError('Explicit brightness write was not saved')
        print('Virtual control forwarding and durable settings memory passed.', flush=True)
        short = start_reader(1, 60)
        long = start_reader(2, 150)
        wait_until(lambda: int(indicator.read_text()) > 0, 'physical stream starts on demand')
        short.wait(timeout=15)
        if short.returncode != 0:
            raise RuntimeError('First reader failed')
        if long.poll() is not None or int(indicator.read_text()) == 0:
            raise RuntimeError('Second reader did not continue after first reader closed')
        long.wait(timeout=15)
        if long.returncode != 0:
            raise RuntimeError('Second reader failed')
        wait_until(lambda: int(indicator.read_text()) == 0, 'physical stream stops after last reader')
        print('Two real-camera readers completed; capture stopped after the last reader.', flush=True)
        if mixed_reader is not None:
            run_mixed_readers(work, virtual_path, mixed_reader, readers, logs)
            wait_until(lambda: int(indicator.read_text()) == 0, 'mixed capture stops after last reader')
        terminate(broker)
        if broker.returncode != 0:
            raise RuntimeError(f'Broker shutdown failed: {broker.returncode}')
        with PhysicalCamera(PHYSICAL) as physical:
            physical.set(BRIGHTNESS, initial)
        broker = start_broker()
        wait_until(ready, 'broker restart', 12)
        with PhysicalCamera(PHYSICAL) as physical, PhysicalCamera(virtual_path) as virtual:
            wait_until(lambda: physical.get(BRIGHTNESS) == target, 'saved brightness restored after restart')
            if virtual.get(BRIGHTNESS) != target:
                raise RuntimeError('Virtual readback differs after restart')
        resumed = start_reader(3, 60)
        wait_until(lambda: int(indicator.read_text()) > 0, 'capture resumes')
        # Wait past the firmware-reset settlement period, then verify enforcement.
        time.sleep(1.2)
        with PhysicalCamera(PHYSICAL) as physical:
            wait_until(lambda: physical.get(BRIGHTNESS) == target, 'brightness enforced after stream restart')
        resumed.wait(timeout=15)
        if resumed.returncode != 0:
            raise RuntimeError('Resumed reader failed')
        wait_until(lambda: int(indicator.read_text()) == 0, 'resumed stream stops')
        print('Broker restart, settings restoration and stream restart passed.', flush=True)
        for number, frames in ((1, 60), (2, 150), (3, 60)):
            reader_summary(work / f'reader-{number}.log', expected_frames=frames)
        if diagnose:
            terminate(broker)
            if broker.returncode != 0:
                raise RuntimeError(f'Broker shutdown failed: {broker.returncode}')
            # Compare camera delivery with the full conversion path, sequentially.
            # Use the same remembered controls and discard every frame payload.
            memory = SettingsMemory(settings, PHYSICAL)
            raw_log = (work / 'raw-camera.log').open('wb')
            logs.append(raw_log)
            raw = subprocess.Popen([
                '/usr/bin/v4l2-ctl', '--device=' + PHYSICAL,
                '--set-fmt-video=width=2560,height=1440,pixelformat=MJPG', '--set-parm=30',
                '--stream-mmap=4', '--stream-poll', '--stream-count=90',
                '--stream-to=/dev/null', '--verbose'], stdout=raw_log, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL)
            readers.append(raw)
            with PhysicalCamera(PHYSICAL) as camera:
                deadline = time.monotonic() + 15
                next_enforce = time.monotonic() + 1
                while raw.poll() is None and time.monotonic() < deadline:
                    if time.monotonic() >= next_enforce:
                        failures = memory.enforce(camera)
                        if failures:
                            raise RuntimeError(f'Raw diagnostic settings enforcement failed: {failures}')
                        next_enforce = time.monotonic() + 2
                    time.sleep(0.05)
            if raw.poll() != 0:
                raise RuntimeError('Raw-camera diagnostic failed or timed out')
            raw_log.close()
            reader_summary(work / 'raw-camera.log', expected_frames=90)
            log = (work / 'conversion.log').open('wb')
            logs.append(log)
            converted = subprocess.Popen([
                sys.executable, '-B', str(Path(__file__).resolve()),
                '--explicit-real-camera-test', '--conversion-diagnostic',
                '--work', str(work)], stdout=log, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL)
            readers.append(converted)
            converted.wait(timeout=20)
            if converted.returncode != 0:
                raise RuntimeError('Conversion diagnostic failed')
            log.close()
            print((work / 'conversion.log').read_text()[-3000:], flush=True)
    finally:
        # Let the external timeout enforce the hard deadline, without another
        # SIGTERM interrupting the best-effort cleanup already in progress.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        cleanup_test(readers, broker, logs, snapshot)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--explicit-real-camera-test', action='store_true')
    parser.add_argument('--restore', action='store_true')
    parser.add_argument('--work', type=Path, required=True)
    parser.add_argument('--preset', type=Path)
    parser.add_argument('--devices', type=Path,
                        help='Private device-node directory on a device-enabled filesystem')
    parser.add_argument('--diagnose', action='store_true')
    parser.add_argument('--conversion-diagnostic', action='store_true')
    parser.add_argument('--mixed-reader', type=Path,
                        help='Compiled mixed_reader.c probe for opt-in concurrent profile validation')
    args = parser.parse_args()
    if args.restore:
        restore_snapshot(args.work / 'before.json')
        return
    if args.conversion_diagnostic:
        if not args.explicit_real_camera_test or os.geteuid() == 0:
            parser.error('conversion diagnostic requires opt-in and a non-root user')
        conversion_diagnostic(args.work / 'config.toml')
        return
    if not args.explicit_real_camera_test or args.preset is None:
        parser.error('explicit test opt-in and preset required')
    def interrupted(*_):
        raise RuntimeError('Test interrupted; attempting rollback')
    signal.signal(signal.SIGTERM, interrupted)
    run_check(args.work, args.preset.resolve(strict=True), args.devices, args.diagnose,
              args.mixed_reader.resolve(strict=True) if args.mixed_reader else None)


if __name__ == '__main__':
    main()