"""One MJPEG capture stream, with bounded, worker-owned ABI3 conversions."""

import logging
import threading
import time

from .ipc import MJPG, YUYV

LOG = logging.getLogger(__name__)


def _valid_jpeg_size(buffer, width, height):
    # Frozen CB_MJPEG_CAPACITY(w, h), checked before Python extraction or decode.
    return 0 < buffer.get_size() <= width * height * 3 + 65536


class _Stopped(Exception):
    pass


class _Converter:
    """One request at a time; no mutable topology or unbounded appsrc queue."""

    def __init__(self, owner, description):
        self.owner = owner
        Gst = owner.Gst
        self.pipeline = Gst.parse_launch(
            'appsrc name=input format=time is-live=false block=false '
            'max-buffers=1 max-bytes=0 max-time=0 ! ' + description +
            ' ! appsink name=output sync=false async=false max-buffers=1 '
            'drop=false enable-last-sample=false')
        self.source = self.pipeline.get_by_name('input')
        self.sink = self.pipeline.get_by_name('output')
        self.bus = self.pipeline.get_bus()
        if self.pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            self.close()
            raise RuntimeError('Unable to start frame converter')

    def convert(self, sample):
        owner = self.owner
        Gst = owner.Gst
        if owner._stop.is_set():
            raise _Stopped()
        self.source.set_property('caps', sample.get_caps())
        if self.source.emit('push-buffer', sample.get_buffer().copy()) != Gst.FlowReturn.OK:
            raise RuntimeError('Frame converter rejected input')
        deadline = time.monotonic() + 2.0
        while not owner._stop.is_set():
            result = self.sink.emit('try-pull-sample', 50 * Gst.MSECOND)
            if result is not None:
                return result
            owner._check_bus(self.bus, 'Frame converter')
            if time.monotonic() >= deadline:
                raise RuntimeError('Frame converter timed out')
        raise _Stopped()

    def close(self):
        self.pipeline.set_state(self.owner.Gst.State.NULL)


class Pipeline:
    def __init__(self, config, endpoint):
        import gi
        gi.require_version('Gst', '1.0')
        gi.require_version('GstVideo', '1.0')
        from gi.repository import Gst, GstVideo
        Gst.init(None)
        self.Gst = Gst
        self.GstVideo = GstVideo
        self.endpoint = endpoint
        self.config = config
        if (config.width, config.height, config.fps) != (2560, 1440, 30):
            raise ValueError('Capture must remain 2560x1440 MJPEG at 30 FPS')
        self._condition = threading.Condition()
        self._error_lock = threading.Lock()
        self._error = None
        self._clients = ()
        self._pending = None
        self._first_frame = threading.Event()
        self._delivery_running_time = None
        self._stop = threading.Event()
        self._stop.set()
        self._worker = None
        self._clock_offset = None
        self._last_timestamp = 0
        self.dropped_frames = 0
        self.submitted_frames = 0
        self.source_dropped_frames = 0
        self.decoded_frames = 0
        self.converted_frames = 0
        self.active = False
        self.pipeline = Gst.Pipeline.new('camera-broker')
        self.elements = []
        # The callback only retains one JPEG. All costly work is off-stream.
        for factory in ('v4l2src', 'capsfilter', 'appsink'):
            element = Gst.ElementFactory.make(factory)
            if element is None:
                raise RuntimeError(f'Missing GStreamer element: {factory}')
            self.elements.append(element)
            self.pipeline.add(element)
        source, input_caps, sink = self.elements
        source.set_property('device', config.physical_device)
        source.set_property('do-timestamp', True)
        input_caps.set_property('caps', Gst.Caps.from_string(
            'image/jpeg,width=2560,height=1440,framerate=30/1'))
        sink.set_property('sync', False)
        sink.set_property('async', False)
        sink.set_property('emit-signals', True)
        sink.set_property('max-buffers', 1)
        sink.set_property('drop', True)
        sink.set_property('enable-last-sample', False)
        sink.connect('new-sample', self._on_sample)
        for first, second in zip(self.elements, self.elements[1:]):
            if not first.link(second):
                raise RuntimeError(f'Unable to link {first.name} to {second.name}')
        self.bus = self.pipeline.get_bus()

    def update_clients(self, clients):
        """Lifecycle supplies immutable snapshots; never query IPC in a worker."""
        clients = tuple(clients)
        if len(clients) > 16 or len({c.id for c in clients}) != len(clients):
            raise ValueError('Invalid ABI3 client snapshot')
        for client in clients:
            if (client.pixel_format not in (MJPG, YUYV)
                    or not 160 <= client.width <= 2560
                    or not 120 <= client.height <= 1440
                    or client.width % 2 or client.height % 2
                    or client.sizeimage <= 0):
                raise ValueError('Invalid ABI3 client format')
        with self._condition:
            self._clients = clients

    def _record_error(self, error):
        with self._error_lock:
            if self._error is None:
                self._error = error

    def _on_sample(self, sink):
        sample = sink.emit('pull-sample')
        if sample is None:
            return self.Gst.FlowReturn.EOS
        try:
            caps = sample.get_caps().get_structure(0)
            if (caps.get_name() != 'image/jpeg' or caps.get_value('width') != 2560
                    or caps.get_value('height') != 1440):
                raise ValueError('Capture does not match fixed MJPEG source profile')
            arrival = time.monotonic_ns()
            timestamp = arrival
            buffer = sample.get_buffer()
            if not _valid_jpeg_size(buffer, 2560, 1440):
                self.source_dropped_frames += 1
                return self.Gst.FlowReturn.OK
            clock = self.pipeline.get_clock()
            running = None
            if clock is not None and buffer.pts != self.Gst.CLOCK_TIME_NONE:
                running = sample.get_segment().to_running_time(self.Gst.Format.TIME, buffer.pts)
                if running != self.Gst.CLOCK_TIME_NONE:
                    if self._clock_offset is None:
                        self._clock_offset = timestamp - clock.get_time()
                    timestamp = self._clock_offset + self.pipeline.get_base_time() + running
            # A broken source PTS must not establish a future driver rate
            # deadline. Preserve valid capture times, never postdate arrival.
            timestamp = min(timestamp, arrival)
            with self._condition:
                if self._stop.is_set():
                    return self.Gst.FlowReturn.OK
                self._first_frame.set()
                # Initialization samples never enter the conversion/delivery
                # queue. Also reject older V4L2 buffers dequeued after replay.
                if (self._delivery_running_time is None or running is None
                        or running == self.Gst.CLOCK_TIME_NONE
                        or running <= self._delivery_running_time):
                    self.source_dropped_frames += 1
                    return self.Gst.FlowReturn.OK
                if timestamp <= self._last_timestamp:
                    timestamp = arrival
                timestamp = max(timestamp, self._last_timestamp + 1)
                self._last_timestamp = timestamp
                if self._pending is not None:
                    self.source_dropped_frames += 1
                # Capture the generations now, not after a delayed conversion.
                self._pending = sample, timestamp, self._clients
                self._condition.notify()
            return self.Gst.FlowReturn.OK
        except Exception as error:
            self._record_error(error)
            return self.Gst.FlowReturn.ERROR

    def _current(self, client):
        with self._condition:
            return not self._stop.is_set() and client in self._clients

    def _jpeg_bytes(self, sample, width=2560, height=1440):
        caps = sample.get_caps().get_structure(0)
        if (caps.get_name() != 'image/jpeg' or caps.get_value('width') != width
                or caps.get_value('height') != height):
            raise ValueError('JPEG frame does not match requested dimensions')
        buffer = sample.get_buffer()
        if not _valid_jpeg_size(buffer, width, height):
            raise ValueError('JPEG frame size is zero or exceeds ABI capacity')
        return buffer.extract_dup(0, buffer.get_size())

    def _raw_bytes(self, sample, width, height):
        """Honor GstVideoMeta and remove row padding before ABI submission."""
        GstVideo = self.GstVideo
        caps = sample.get_caps()
        info = GstVideo.VideoInfo.new_from_caps(caps)
        structure = caps.get_structure(0)
        if (info.width != width or info.height != height or info.finfo.name != 'YUY2'
                or structure.get_string('colorimetry') != 'bt709'
                or tuple(structure.get_fraction('pixel-aspect-ratio')) != (True, 1, 1)):
            raise ValueError('Converted raw frame does not match ABI3 color/size profile')
        buffer = sample.get_buffer()
        meta = GstVideo.buffer_get_video_meta(buffer)
        stride, offset = info.stride[0], info.offset[0]
        if meta is not None:
            if meta.n_planes != 1 or meta.width != width or meta.height != height:
                raise ValueError('Invalid converted video metadata')
            stride, offset = meta.stride[0], meta.offset[0]
        row = width * 2
        if stride < row or offset < 0 or buffer.get_size() < offset + stride * (height - 1) + row:
            raise ValueError('Converted raw frame byte count/stride is invalid')
        if stride == row:
            return buffer.extract_dup(offset, row * height)
        success, mapping = buffer.map(self.Gst.MapFlags.READ)
        if not success:
            raise RuntimeError('Unable to map converted raw frame')
        try:
            data = memoryview(mapping.data)
            try:
                return b''.join(data[offset + y * stride:offset + y * stride + row]
                                for y in range(height))
            finally:
                data.release()
        finally:
            buffer.unmap(mapping)

    def _variant_description(self, key):
        fmt, width, height = key
        raw_format = 'YUY2' if fmt == YUYV else 'I420'
        # jpegenc expects JPEG full-range BT.601 samples; it does not itself
        # expand limited-range video. Raw ABI output instead stays BT.709 limited.
        colorimetry = 'bt709' if fmt == YUYV else '1:4:0:0'
        result = ('videoscale add-borders=true ! videoconvert ! '
                  f'video/x-raw,format={raw_format},width={width},height={height},'
                  f'pixel-aspect-ratio=1/1,colorimetry={colorimetry}')
        if fmt == MJPG:
            result += ' ! jpegenc'
        return result

    def _run(self, initialize):
        decoder = None
        converters = {}
        # Suppress failed profiles for the affected stream generations. A new
        # generation may retry; stable clients cannot incur a timeout each frame.
        failed = {}
        try:
            deadline = time.monotonic() + 3.0
            while not self._first_frame.wait(0.05):
                if self._stop.is_set():
                    return
                if time.monotonic() >= deadline:
                    raise RuntimeError('Capture initialization timed out waiting for a frame')
            # Replay as soon as capture produces a frame, without a fixed delay.
            if self._stop.is_set():
                return
            initialize()
            with self._condition:
                if self._stop.is_set():
                    return
                clock = self.pipeline.get_clock()
                if clock is None:
                    raise RuntimeError('Capture has no clock; refusing to deliver initialization frames')
                self._pending = None
                self._delivery_running_time = clock.get_time() - self.pipeline.get_base_time()
            LOG.info('Capture settings replay complete; fresh-frame delivery enabled')
            while not self._stop.is_set():
                with self._condition:
                    self._condition.wait_for(lambda: self._pending is not None or self._stop.is_set())
                    if self._stop.is_set():
                        break
                    sample, timestamp, clients = self._pending
                    self._pending = None
                groups = {}
                for client in clients:
                    if self._current(client):
                        key = client.pixel_format, client.width, client.height
                        groups.setdefault(key, []).append(client)
                for key in tuple(converters):
                    if key not in groups:
                        converters[key].close()
                        del converters[key]
                for key in tuple(failed):
                    live = {(c.id, c.generation) for c in groups.get(key, ())}
                    failed[key].intersection_update(live)
                    if not failed[key]:
                        del failed[key]
                decoded = None
                for key, recipients in groups.items():
                    if not any(self._current(c) for c in recipients):
                        continue
                    fmt, width, height = key
                    if key == (MJPG, 2560, 1440):
                        data = self._jpeg_bytes(sample)
                    else:
                        generations = {(c.id, c.generation) for c in recipients}
                        if generations <= failed.get(key, set()):
                            self.dropped_frames += sum(self._current(c) for c in recipients)
                            continue
                        if decoded is None:
                            if decoder is None:
                                decoder = _Converter(self, 'jpegdec ! videoconvert ! '
                                    'video/x-raw,format=I420,width=2560,height=1440,'
                                    'pixel-aspect-ratio=1/1,colorimetry=bt709')
                            decoded = decoder.convert(sample)
                            self.decoded_frames += 1
                        try:
                            if key not in converters:
                                converters[key] = _Converter(self, self._variant_description(key))
                            result = converters[key].convert(decoded)
                            self.converted_frames += 1
                            data = (self._raw_bytes(result, width, height) if fmt == YUYV
                                    else self._jpeg_bytes(result, width, height))
                        except _Stopped:
                            raise
                        except Exception as error:
                            failed.setdefault(key, set()).update(generations)
                            self.dropped_frames += sum(self._current(c) for c in recipients)
                            LOG.warning('Disabling frame variant %s for generations %s: %s',
                                        key, sorted(generations), error)
                            converter = converters.pop(key, None)
                            if converter is not None:
                                try:
                                    converter.close()
                                except Exception:
                                    LOG.exception('Failed to close disabled frame variant %s', key)
                            continue
                    for client in recipients:
                        if not self._current(client):
                            continue
                        # Capacity is per-client, even for shared conversions.
                        if not data or len(data) > client.sizeimage:
                            self.dropped_frames += 1
                            continue
                        if self.endpoint.submit_frame(client, data, timestamp):
                            self.submitted_frames += 1
                        else:
                            self.dropped_frames += 1
        except _Stopped:
            pass
        except Exception as error:
            self._record_error(error)
        finally:
            remaining = list(converters.values())
            if decoder is not None:
                remaining.append(decoder)
            for converter in remaining:
                try:
                    converter.close()
                except Exception as error:
                    # One failing teardown must not strand other Gst pipelines.
                    self._record_error(error)

    def start(self, initialize):
        if self.active:
            return
        if self._worker is not None and self._worker.is_alive():
            raise RuntimeError('Previous frame worker has not stopped; refusing restart')
        with self._error_lock:
            self._error = None
        with self._condition:
            self._pending = None
            self._first_frame.clear()
            self._delivery_running_time = None
            self._clock_offset = None
            self._stop.clear()
        self._worker = threading.Thread(target=self._run, args=(initialize,),
                                        name='camera-frame-worker', daemon=True)
        self._worker.start()
        if self.pipeline.set_state(self.Gst.State.PLAYING) == self.Gst.StateChangeReturn.FAILURE:
            self.stop()
            raise RuntimeError('GStreamer could not start capture')
        self.active = True

    def stop(self):
        with self._condition:
            self._stop.set()
            self._delivery_running_time = None
            self._pending = None
            self._condition.notify_all()
        self.active = False
        self.pipeline.set_state(self.Gst.State.NULL)
        if self._worker is not None:
            self._worker.join(timeout=3.0)
            if self._worker.is_alive():
                error = RuntimeError('Frame worker did not stop within 3 seconds')
                self._record_error(error)
                raise error
            self._worker = None

    def _check_bus(self, bus, label):
        message = bus.pop_filtered(self.Gst.MessageType.ERROR | self.Gst.MessageType.EOS)
        if message is None:
            return
        if message.type == self.Gst.MessageType.ERROR:
            error, debug = message.parse_error()
            raise RuntimeError(f'{label}: {error.message} ({debug})')
        raise RuntimeError(f'{label}: unexpected end of stream (EOS)')

    def check(self):
        with self._error_lock:
            error = self._error
        if error is not None:
            raise RuntimeError(f'Frame processing/submission failed: {error}') from error
        self._check_bus(self.bus, 'Capture pipeline')