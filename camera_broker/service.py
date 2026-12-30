"""Physical access, synchronous control requests and persistence in one process."""

from collections import OrderedDict
import errno
import logging
from pathlib import Path
import select
import sys
import threading
import time

from .memory import DurabilityError, MANUAL_MODES, SettingsMemory, SKIP_FLAGS, valid_value

# include/camera_broker.h: the writer has not streamed yet. A capture client
# resets every control to its default before its first frame.
WRITER_ARMED = 1
# Bounded LRU of armed client ids with pending pre-stream writes.
ARMED_WRITER_LIMIT = 1024


class Hardware:
    def __init__(self, memory, persist_writes_before_replay=False):
        self.memory = memory
        self.lock = threading.RLock()
        self.camera = None
        # A capture client resets every control to its default before its first
        # frame. The driver marks writes from such a client, so the broker keeps
        # an undo record and rolls them back when that client starts streaming.
        self.persist_writes_before_replay = persist_writes_before_replay
        self.armed_writes = OrderedDict()

    def attach(self, camera, preset, endpoint):
        with self.lock:
            controls = camera.controls()
            self.memory.seed_preset(preset, controls)
            # Reapply automatic/manual switches before declaring the camera ready.
            failures = self.memory.enforce(camera, force=True)
            for cid, message in failures:
                logging.warning('Initial restore %#x: %s', cid, message)
            descriptors = list(camera.controls().values())
        # REGISTER may need the V4L2 handler lock, which a client can hold while
        # awaiting RPC. Do not hold our hardware lock here: the worker must remain
        # able to answer ENODEV until registration has completed.
        for control in descriptors:
            endpoint.register(control)
        with self.lock:
            self.camera = camera

    def detach(self):
        with self.lock:
            camera, self.camera = self.camera, None
            if camera is not None:
                camera.close()

    def _record_armed_write(self, request, control_id, prior, prior_hw, written):
        """Keep the pre-write state of a client that has not streamed yet."""
        if self.persist_writes_before_replay:
            return
        if not WRITER_ARMED & getattr(request, 'flags', 0):
            return
        client = getattr(request, 'client', 0)
        if not client:
            return
        changes = self.armed_writes.get(client)
        if changes is None:
            changes = {}
            self.armed_writes[client] = changes
            if len(self.armed_writes) > ARMED_WRITER_LIMIT:
                self.armed_writes.popitem(last=False)
        else:
            self.armed_writes.move_to_end(client)
        if control_id in changes:
            original, original_hw, _written = changes[control_id]
            changes[control_id] = (original, original_hw, written)
        else:
            changes[control_id] = (prior, prior_hw, written)

    def discard_capture_resets(self, client_ids):
        """Roll back pre-stream writes from clients that now stream."""
        with self.lock:
            if self.camera is None:
                return []
            restored = {}
            orphan_hw = {}
            rolled_back = []
            for client in client_ids:
                changes = self.armed_writes.pop(client, None)
                if not changes:
                    continue
                rolled_back.append(client)
                for control_id, (prior, prior_hw, written) in changes.items():
                    if (control_id in restored
                            or self.memory.values.get(control_id) != written):
                        continue
                    restored[control_id] = prior
                    if prior is None:
                        orphan_hw[control_id] = prior_hw
            if not restored:
                return []
            try:
                self.memory.restore(restored)
            except OSError:
                logging.exception('Failed to persist rollback of pre-stream control writes')
                for control_id, prior in restored.items():
                    if prior is None:
                        self.memory.values.pop(control_id, None)
                    else:
                        self.memory.values[control_id] = prior
            for control_id, value in orphan_hw.items():
                try:
                    self.camera.set(control_id, value)
                except OSError:
                    logging.exception('Failed to restore hardware for control %#x', control_id)
            logging.info('Rolled back %d pre-stream control write(s) from client %s',
                         len(restored), ','.join(map(str, rolled_back)))
            return self.memory.enforce(self.camera)
    def request(self, request):
        """Return negative errno on failure, never acknowledge a failed write.

        Serialization keeps enforcement from racing a successful explicit write
        before that write has been saved. Observed GET values never enter memory.
        """
        with self.lock:
            if self.camera is None:
                return -errno.ENODEV, 0, 0
            try:
                control = self.camera.descriptor(request.id)
                if request.operation == 1:
                    value = self.camera.get(request.id)
                elif request.operation == 2:
                    if control.flags & SKIP_FLAGS:
                        return -errno.EACCES, 0, control.flags
                    if not valid_value(control, request.value):
                        return -errno.ERANGE, 0, control.flags
                    if request.id in MANUAL_MODES:
                        auto, manual = MANUAL_MODES[request.id]
                        if self.camera.get(auto) != manual:
                            return -errno.EBUSY, 0, control.flags
                    previous = self.camera.get(request.id)
                    prior = self.memory.values.get(request.id)
                    value = self.camera.set(request.id, request.value)
                    control = self.camera.descriptor(request.id)
                    try:
                        self.memory.remember(control, value)
                    except DurabilityError:
                        # Rename already committed: new RAM, visible file and
                        # hardware agree, but reboot durability is not assured.
                        self._record_armed_write(request, request.id, prior, previous, value)
                        logging.exception('Settings committed but durability uncertain; control outcome is uncertain')
                        return -errno.EIO, 0, control.flags
                    except (OSError, ValueError):
                        # Restore prior desired state where possible; retain the
                        # original memory file and report failure to the client.
                        logging.exception('Failed to persist explicit control write')
                        try:
                            target = self.memory.values.get(request.id, previous)
                            if self.camera.set(request.id, target) != target:
                                raise ValueError('Rollback readback mismatch')
                        except (OSError, ValueError):
                            logging.exception('Unable to roll back hardware write; hardware state uncertain')
                        return -errno.EIO, 0, control.flags
                    self._record_armed_write(request, request.id, prior, previous, value)
                else:
                    return -errno.EINVAL, 0, 0
                return 0, value, control.flags
            except OSError as error:
                return -(error.errno or errno.EIO), 0, 0
            except ValueError:
                return -errno.EINVAL, 0, 0

    def enforce(self):
        with self.lock:
            if self.camera is not None:
                return self.memory.enforce(self.camera)
            return []

    def initialize_capture(self):
        """Replay saved targets under the same lock as explicit client writes."""
        with self.lock:
            if self.camera is None:
                raise RuntimeError('Camera detached during capture initialization')
            failures = self.memory.enforce(self.camera, force=True)
            if failures:
                details = '; '.join(f'{cid:#x}: {message}' for cid, message in failures)
                raise RuntimeError(f'Capture settings replay failed; frames withheld: {details}')


class RequestWorker(threading.Thread):
    def __init__(self, endpoint, hardware, stop):
        super().__init__(name='camera-controls', daemon=True)
        self.endpoint = endpoint
        self.hardware = hardware
        self.stop_event = stop
        self.failure = None

    def run(self):
        try:
            while not self.stop_event.is_set():
                ready, _, _ = select.select([self.endpoint.fileno()], [], [], 0.2)
                if not ready:
                    continue
                request = self.endpoint.next_request()
                if request is None:
                    continue
                status, value, flags = self.hardware.request(request)
                try:
                    self.endpoint.reply(request, status, value, flags)
                except OSError as error:
                    if error.errno not in (errno.ENOENT, errno.ESTALE, errno.ETIMEDOUT):
                        raise
                    logging.warning('Control request %s expired before reply', request.sequence)
        except Exception as error:
            self.failure = error
            logging.exception('Control endpoint failed')
            self.stop_event.set()


def _serve(config, stop):
    from .ipc import BrokerEndpoint
    from .pipeline import Pipeline
    from .v4l2 import PhysicalCamera

    memory = SettingsMemory(config.state_file, config.physical_device)
    hardware = Hardware(memory, config.persist_writes_before_replay)
    endpoint = BrokerEndpoint(config.control_device)
    worker_stop = threading.Event()
    worker = RequestWorker(endpoint, hardware, worker_stop)
    worker_started = False
    pipeline = None
    next_connect = 0.0
    next_enforce = 0.0
    retry_stream = 0.0
    last_failures = None
    try:
        worker.start()
        worker_started = True
        while not stop.is_set():
            if worker.failure:
                raise RuntimeError('Control worker stopped unexpectedly') from worker.failure
            now = time.monotonic()
            if hardware.camera is None and now >= next_connect:
                next_connect = now + 2.0
                camera = None
                try:
                    camera = PhysicalCamera(config.physical_device)
                    hardware.attach(camera, config.initial_preset, endpoint)
                    pipeline = Pipeline(config, endpoint)
                    logging.info('C200 ready; capture is off until a client streams')
                    next_enforce = now
                except OSError as error:
                    if camera is not None and hardware.camera is not camera:
                        camera.close()
                    if error.errno not in (errno.ENOENT, errno.ENODEV, errno.ENXIO):
                        raise
                    hardware.detach()
                    logging.info('Waiting for physical camera: %s', error)
            if hardware.camera is not None:
                clients = endpoint.clients()
                pipeline.update_clients(clients)
                if clients:
                    failures = hardware.discard_capture_resets(
                        getattr(client, 'id', client) & 0xFFFFFFFF for client in clients)
                    for cid, message in failures:
                        logging.warning('Rollback restore %#x: %s', cid, message)
                readers = len(clients)
                if readers and not pipeline.active and now >= retry_stream:
                    logging.info('Starting physical capture for %d streaming reader(s)', readers)
                    try:
                        pipeline.start(hardware.initialize_capture)
                    except RuntimeError as error:
                        logging.error('%s', error)
                        pipeline.stop()
                        hardware.detach()
                        next_connect = now + 2.0
                        retry_stream = now + 2.0
                        stop.wait(0.2)
                        continue
                    # The frame worker replays all saved settings before opening
                    # delivery. Periodic enforcement remains comparison-based.
                    next_enforce = now + config.enforce_seconds
                elif not readers and pipeline.active:
                    pipeline.stop()
                    logging.info('Last reader stopped; physical capture stopped')
                try:
                    pipeline.check()
                except RuntimeError as error:
                    logging.error('%s', error)
                    pipeline.stop()
                    hardware.detach()
                    next_connect = now + 2.0
                    retry_stream = now + 2.0
                if now >= next_enforce:
                    failures = hardware.enforce()
                    if failures != last_failures:
                        for cid, message in failures:
                            logging.warning('Settings enforcement %#x: %s', cid, message)
                        if not failures and last_failures:
                            logging.info('Settings enforcement recovered')
                        last_failures = failures
                    next_enforce = now + config.enforce_seconds
                    # Detect an unplug even while the source is idle. sysfs path
                    # disappearance also prevents retaining a stale descriptor.
                    if not Path(config.physical_device).exists():
                        pipeline.stop()
                        hardware.detach()
            stop.wait(0.2)
        if worker.failure:
            raise RuntimeError('Control worker stopped unexpectedly') from worker.failure
    finally:
        original_error = sys.exc_info()[1]
        cleanup_errors = []
        try:
            # Separate stop events keep RPC available during pipeline shutdown.
            if pipeline is not None:
                pipeline.stop()
        except Exception as error:
            cleanup_errors.append(error)
        worker_stop.set()
        if worker_started:
            try:
                worker.join(timeout=1)
            except Exception as error:
                cleanup_errors.append(error)
        try:
            endpoint.close()
        except Exception as error:
            cleanup_errors.append(error)
        if not worker_started or not worker.is_alive():
            try:
                hardware.detach()
            except Exception as error:
                cleanup_errors.append(error)
        for error in cleanup_errors:
            logging.error('Broker cleanup failed: %s', error)
        if cleanup_errors and original_error is None:
            raise cleanup_errors[0]


def run(config, stop, shutdown_seconds=5.0):
    """Keep signal/shutdown coordination independent of blocking device ioctls.

    Physical ioctls and GStreamer teardown cannot be forcibly interrupted safely
    from Python. They run on daemon threads; if cleanup stalls, the CLI exits
    nonzero after a bounded grace period and process exit closes its descriptors.
    systemd TimeoutStopSec is a second, external bound. No new process is spawned.
    """
    done = threading.Event()
    errors = []

    def serve():
        try:
            _serve(config, stop)
        except Exception as error:
            errors.append(error)
        finally:
            done.set()

    lifecycle = threading.Thread(target=serve, name='camera-lifecycle', daemon=True)
    lifecycle.start()
    while not stop.is_set() and not done.wait(0.2):
        pass
    if not done.is_set() and not done.wait(shutdown_seconds):
        raise RuntimeError('Camera shutdown timed out; exiting to close outstanding device handles')
    if errors:
        raise errors[0]