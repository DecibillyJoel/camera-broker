"""Real, in-process GStreamer tests. The v4l2src is removed before PLAYING."""

from dataclasses import replace
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from camera_broker.ipc import Client, MJPG, YUYV
from camera_broker.pipeline import Pipeline, _Converter
from test_config_pipeline import config


PTS_BASE = 10 * 1_000_000_000


def client(identity=1, fmt=MJPG, width=2560, height=1440, generation=1):
    size = width * height * 2 if fmt == YUYV else width * height * 3 + 65536
    return Client(identity, generation, fmt, width, height, 1, 30, size)


class FormatTests(unittest.TestCase):
    def make_pipeline(self, clients, submit=None):
        frames = []
        endpoint = Mock()
        endpoint.submit_frame.side_effect = submit or (lambda c, data, ts: frames.append((c, data, ts)) or True)
        pipeline = Pipeline(config(), endpoint)
        self.addCleanup(pipeline.stop)
        Gst = pipeline.Gst
        source, caps, sink = pipeline.elements
        source.unlink(caps)
        pipeline.pipeline.remove(source)
        source = Gst.ElementFactory.make('appsrc')
        source.set_property('caps', caps.get_property('caps'))
        source.set_property('format', Gst.Format.TIME)
        source.set_property('is-live', True)
        pipeline.pipeline.add(source)
        self.assertTrue(source.link(caps))
        pipeline.update_clients(clients)
        pipeline.start(lambda: None)
        endpoint.clients.assert_not_called()
        return pipeline, source, frames

    def jpeg(self, pipeline, pattern='white'):
        Gst = pipeline.Gst
        generator = Gst.parse_launch(
            f'videotestsrc num-buffers=1 pattern={pattern} ! '
            'video/x-raw,format=RGB,width=2560,height=1440,framerate=30/1,pixel-aspect-ratio=1/1 ! '
            'jpegenc ! appsink name=out sync=false')
        try:
            generator.set_state(Gst.State.PLAYING)
            sample = generator.get_by_name('out').emit('try-pull-sample', 5 * Gst.SECOND)
            self.assertIsNotNone(sample, 'Synthetic JPEG generation timed out')
            return pipeline._jpeg_bytes(sample)
        finally:
            generator.set_state(Gst.State.NULL)

    def push(self, pipeline, source, jpeg, pts=0):
        self.prime(pipeline, source, jpeg)
        Gst = pipeline.Gst
        # The pipeline rejects any buffer whose running time is not newer than
        # the post-replay mark, so a synthetic source must start well after it.
        # Relative PTS order inside a test is unchanged.
        if pts != Gst.CLOCK_TIME_NONE:
            pts += PTS_BASE
        self.push_raw(pipeline, source, jpeg, pts)

    def prime(self, pipeline, source, jpeg):
        """Push the initialization sample, which triggers the settings replay."""
        if pipeline._delivery_running_time is not None:
            return
        self.push_raw(pipeline, source, jpeg, 0)
        deadline = time.monotonic() + 6
        while pipeline._delivery_running_time is None and time.monotonic() < deadline:
            pipeline.check()
            time.sleep(.01)
        self.assertIsNotNone(pipeline._delivery_running_time, 'Initialization replay did not complete')

    def push_raw(self, pipeline, source, jpeg, pts):
        Gst = pipeline.Gst
        buffer = Gst.Buffer.new_allocate(None, len(jpeg), None)
        buffer.fill(0, jpeg)
        buffer.pts = pts
        buffer.duration = Gst.SECOND // 30
        self.assertEqual(source.emit('push-buffer', buffer), Gst.FlowReturn.OK)

    def wait(self, pipeline, predicate):
        deadline = time.monotonic() + 6
        while not predicate() and time.monotonic() < deadline:
            pipeline.check()
            time.sleep(.01)
        pipeline.check()
        self.assertTrue(predicate(), 'Frame worker timed out')

    def test_native_passthrough_identical_and_timestamps(self):
        pipeline, source, frames = self.make_pipeline((client(),))
        jpeg = self.jpeg(pipeline)
        for index in range(3):
            before = time.monotonic_ns()
            self.push(pipeline, source, jpeg, index * pipeline.Gst.SECOND // 30)
            self.wait(pipeline, lambda: len(frames) == index + 1)
            # A capture time that postdates arrival is clamped to arrival, so a
            # synthetic source cannot assert its own PTS spacing here.
            self.assertGreaterEqual(frames[-1][2], before)
        self.assertEqual([f[1] for f in frames], [jpeg] * 3)
        self.assertEqual(pipeline.decoded_frames, 0)
        self.assertEqual(pipeline.converted_frames, 0)
        stamps = [f[2] for f in frames]
        self.assertTrue(0 < stamps[0] <= time.monotonic_ns())
        self.assertEqual(stamps, sorted(set(stamps)))

    def test_future_source_pts_cannot_poison_client_rate_deadline(self):
        pipeline, source, frames = self.make_pipeline((client(),))
        jpeg = self.jpeg(pipeline)
        before = time.monotonic_ns()
        self.push(pipeline, source, jpeg, 3600 * pipeline.Gst.SECOND)
        self.wait(pipeline, lambda: len(frames) == 1)
        self.assertGreaterEqual(frames[0][2], before)
        self.assertLessEqual(frames[0][2], time.monotonic_ns())
        self.push(pipeline, source, jpeg, pipeline.Gst.SECOND)
        self.wait(pipeline, lambda: len(frames) == 2)
        self.assertGreater(frames[1][2], frames[0][2])
        self.assertLessEqual(frames[1][2], time.monotonic_ns())

    def test_repeated_and_backward_pts_follow_arrival_not_nanosecond_steps(self):
        pipeline, source, frames = self.make_pipeline((client(),))
        jpeg = self.jpeg(pipeline)
        time.sleep(.05)
        for index, pts in enumerate((20_000_000, 20_000_000, 10_000_000, 10_000_000)):
            before = time.monotonic_ns()
            self.push(pipeline, source, jpeg, pts)
            self.wait(pipeline, lambda: len(frames) == index + 1)
            if index:
                self.assertGreaterEqual(frames[-1][2], before)
                self.assertGreater(frames[-1][2] - frames[-2][2], 1_000_000)
            time.sleep(.04)

    def test_source_capacity_rejected_before_retain_decode_or_copy(self):
        for fmt in (MJPG, YUYV):
            pipeline, _, _ = self.make_pipeline((client(1, fmt),))
            for size in (0, 2560 * 1440 * 3 + 65537):
                sample = Mock()
                sample.get_caps.return_value = pipeline.elements[1].get_property('caps')
                buffer = sample.get_buffer.return_value
                buffer.get_size.return_value = size
                sink = Mock()
                sink.emit.return_value = sample
                self.assertEqual(pipeline._on_sample(sink), pipeline.Gst.FlowReturn.OK)
                buffer.extract_dup.assert_not_called()
                self.assertIsNone(pipeline._pending)
            self.assertEqual(pipeline.source_dropped_frames, 2)
            self.assertEqual(pipeline.decoded_frames, 0)
            pipeline.endpoint.submit_frame.assert_not_called()
            pipeline.check()

    def test_output_capacity_checked_before_extract(self):
        pipeline, _, _ = self.make_pipeline(())
        sample = Mock()
        sample.get_caps.return_value = pipeline.Gst.Caps.from_string(
            'image/jpeg,width=160,height=120')
        for size in (0, 160 * 120 * 3 + 65537):
            sample.get_buffer.return_value.get_size.return_value = size
            with self.assertRaisesRegex(ValueError, 'capacity'):
                pipeline._jpeg_bytes(sample, 160, 120)
        sample.get_buffer.return_value.extract_dup.assert_not_called()

    def test_failed_first_variant_does_not_stop_healthy_groups_or_retry_each_frame(self):
        bad = client(1, YUYV, 160, 120)
        clients = (bad, client(2), client(3, YUYV, 320, 240))
        pipeline, source, frames = self.make_pipeline(clients)
        original = pipeline._variant_description
        attempts = []
        def description(key):
            if key == (YUYV, 160, 120):
                attempts.append(key)
                # Real converter negotiation timeout, not a mocked exception.
                return 'identity drop-probability=1.0'
            return original(key)
        jpeg = self.jpeg(pipeline)
        with patch.object(pipeline, '_variant_description', description):
            with self.assertLogs('camera_broker.pipeline', level='WARNING') as logs:
                self.push(pipeline, source, jpeg)
                self.wait(pipeline, lambda: len(frames) == 2)
            self.assertIn('timed out', logs.output[0])
            for index in range(1, 3):
                before = time.monotonic()
                self.push(pipeline, source, jpeg)
                self.wait(pipeline, lambda: len(frames) == (index + 1) * 2)
                self.assertLess(time.monotonic() - before, 1)
        self.assertEqual(len(attempts), 1)
        self.assertEqual([c.id for c, _, _ in frames], [2, 3] * 3)
        self.assertEqual(pipeline.dropped_frames, 3)
        self.assertTrue(pipeline.active)
        # New stream generation retries the previously failed profile.
        pipeline.update_clients((replace(bad, generation=2), *clients[1:]))
        self.push(pipeline, source, jpeg)
        self.wait(pipeline, lambda: len(frames) == 9)
        self.assertEqual(frames[-3][0].generation, 2)

    def test_bad_variant_size_or_construction_is_local_but_decoder_failure_fatal(self):
        for failure in ('construction', 'size'):
            with self.subTest(failure=failure):
                pipeline, source, frames = self.make_pipeline(
                    (client(1, MJPG, 160, 120), client(2)))
                jpeg = self.jpeg(pipeline)
                if failure == 'construction':
                    context = patch.object(pipeline, '_variant_description',
                                           return_value='not_a_gstreamer_factory')
                else:
                    original = pipeline._jpeg_bytes
                    def extract(sample, width=2560, height=1440):
                        if width == 160:
                            raise ValueError('JPEG frame size exceeds ABI capacity')
                        return original(sample, width, height)
                    context = patch.object(pipeline, '_jpeg_bytes', extract)
                with context, self.assertLogs('camera_broker.pipeline', level='WARNING'):
                    self.push(pipeline, source, jpeg)
                    self.wait(pipeline, lambda: len(frames) == 1)
                self.assertEqual(frames[0][0].id, 2)
                self.assertEqual(pipeline.dropped_frames, 1)
                pipeline.stop()
        pipeline, source, _ = self.make_pipeline((client(1, YUYV, 160, 120), client(2)))
        jpeg = self.jpeg(pipeline)
        with patch.object(_Converter, 'convert', side_effect=RuntimeError('shared decoder failed')):
            self.push(pipeline, source, jpeg)
            with self.assertRaisesRegex(RuntimeError, 'shared decoder failed'):
                self.wait(pipeline, lambda: False)

    def test_mixed_variants_share_decode_conversion_and_timestamp(self):
        clients = (client(), client(2, YUYV, 640, 480),
                   replace(client(3, YUYV, 640, 480), interval_denominator=5),
                   client(4, MJPG, 320, 240), client(5, YUYV, 162, 122))
        pipeline, source, frames = self.make_pipeline(clients)
        self.push(pipeline, source, self.jpeg(pipeline))
        self.wait(pipeline, lambda: len(frames) == 5)
        self.assertEqual(pipeline.decoded_frames, 1)
        self.assertEqual(pipeline.converted_frames, 3)
        self.assertEqual(len({f[2] for f in frames}), 1)
        data = {c.id: payload for c, payload, _ in frames}
        self.assertIs(data[2], data[3])
        self.assertEqual(len(data[2]), 640 * 480 * 2)
        self.assertEqual(len(data[5]), 162 * 122 * 2)
        # White 16:9 source in 4:3 output: 60 rows of limited-range black
        # above/below 360 rows of white. This catches stretching/cropping.
        def pixel(raw, width, x, y):
            offset = (y * width + x) * 2
            return raw[offset:offset + 4]
        for y in (0, 50, 430, 479):
            self.assertEqual(pixel(data[2], 640, 320, y), bytes((16, 128, 16, 128)))
        white = pixel(data[2], 640, 320, 240)
        self.assertLessEqual(abs(white[0] - 235), 2)
        self.assertLessEqual(abs(white[1] - 128), 2)
        # Decode actual resized JPEG, not just its advertised caps.
        converter = _Converter(pipeline, 'jpegdec ! videoconvert ! '
            'video/x-raw,format=YUY2,colorimetry=bt709,pixel-aspect-ratio=1/1')
        try:
            Gst = pipeline.Gst
            buffer = Gst.Buffer.new_allocate(None, len(data[4]), None)
            buffer.fill(0, data[4])
            sample = Gst.Sample.new(buffer, Gst.Caps.from_string('image/jpeg'), None, None)
            decoded = converter.convert(sample)
            info = pipeline.GstVideo.VideoInfo.new_from_caps(decoded.get_caps())
            self.assertEqual((info.width, info.height), (320, 240))
            raw = pipeline._raw_bytes(decoded, 320, 240)
            self.assertLessEqual(abs(raw[0] - 16), 3)
            self.assertLessEqual(abs(pixel(raw, 320, 160, 120)[0] - 235), 3)
        finally:
            converter.close()

    def test_busy_or_stale_endpoint_does_not_fail_other_clients(self):
        calls = []
        def submit(c, data, ts):
            calls.append(c.id)
            return c.id == 2
        pipeline, source, _ = self.make_pipeline((client(), client(2)), submit)
        self.push(pipeline, source, self.jpeg(pipeline))
        self.wait(pipeline, lambda: len(calls) == 2)
        self.assertEqual(calls, [1, 2])
        self.assertEqual((pipeline.submitted_frames, pipeline.dropped_frames), (1, 1))

    def test_bt709_limited_red_chroma(self):
        pipeline, source, frames = self.make_pipeline((client(1, YUYV, 320, 180),))
        self.push(pipeline, source, self.jpeg(pipeline, 'red'))
        self.wait(pipeline, lambda: len(frames) == 1)
        raw = frames[0][1]
        # BT.709 red: Y=63, Cb=102, Cr=240 (BT.601 would give Y=81).
        offset = (90 * 320 + 160) * 2
        for actual, expected in zip(raw[offset:offset + 4], (63, 102, 63, 240)):
            self.assertLessEqual(abs(actual - expected), 3)

    def test_wide_output_pillarboxes_without_stretching(self):
        pipeline, source, frames = self.make_pipeline((client(1, YUYV, 640, 120),))
        self.push(pipeline, source, self.jpeg(pipeline))
        self.wait(pipeline, lambda: len(frames) == 1)
        row = frames[0][1][60 * 640 * 2:61 * 640 * 2]
        for x in (0, 200, 440, 639):
            self.assertEqual(row[x * 2], 16)
        for x in (220, 320, 420):
            self.assertLessEqual(abs(row[x * 2] - 235), 2)

    def test_minimum_and_non_aligned_mjpeg_dimensions(self):
        for width, height in ((160, 120), (162, 122)):
            with self.subTest(width=width, height=height):
                pipeline, source, frames = self.make_pipeline((client(1, MJPG, width, height),))
                self.push(pipeline, source, self.jpeg(pipeline))
                self.wait(pipeline, lambda: len(frames) == 1)
                Gst = pipeline.Gst
                payload = frames[0][1]
                self.assertLessEqual(len(payload), frames[0][0].sizeimage)
                buffer = Gst.Buffer.new_allocate(None, len(payload), None)
                buffer.fill(0, payload)
                sample = Gst.Sample.new(buffer, Gst.Caps.from_string('image/jpeg'), None, None)
                converter = _Converter(pipeline, 'jpegdec ! videoconvert ! '
                    'video/x-raw,format=YUY2,colorimetry=bt709,pixel-aspect-ratio=1/1')
                try:
                    result = converter.convert(sample)
                    raw = pipeline._raw_bytes(result, width, height)
                    self.assertEqual(len(raw), width * height * 2)
                    self.assertLessEqual(abs(raw[0] - 16), 3)
                    self.assertLessEqual(abs(raw[(height // 2 * width + width // 2) * 2] - 235), 3)
                finally:
                    converter.close()
                    pipeline.stop()

    def test_raw_video_meta_padding_is_removed_and_short_frames_rejected(self):
        pipeline, _, _ = self.make_pipeline(())
        Gst, GstVideo = pipeline.Gst, pipeline.GstVideo
        width, height, stride, offset = 162, 122, 336, 16
        caps = Gst.Caps.from_string('video/x-raw,format=YUY2,width=162,height=122,'
                                    'pixel-aspect-ratio=1/1,colorimetry=bt709')
        row = bytes((63, 102, 63, 240)) * (width // 2)
        data = bytes(offset) + (row + bytes(stride - len(row))) * height
        buffer = Gst.Buffer.new_allocate(None, len(data), None)
        buffer.fill(0, data)
        GstVideo.buffer_add_video_meta_full(buffer, GstVideo.VideoFrameFlags.NONE,
            GstVideo.VideoFormat.YUY2, width, height, 1, [offset, 0, 0, 0], [stride, 0, 0, 0])
        sample = Gst.Sample.new(buffer, caps, None, None)
        self.assertEqual(pipeline._raw_bytes(sample, width, height), row * height)
        short = Gst.Sample.new(Gst.Buffer.new_allocate(None, 32, None), caps, None, None)
        with self.assertRaisesRegex(ValueError, 'byte count/stride'):
            pipeline._raw_bytes(short, width, height)
        wrong_caps = Gst.Caps.from_string('video/x-raw,format=YUY2,width=162,height=122,'
                                         'pixel-aspect-ratio=1/1,colorimetry=bt601')
        wrong = Gst.Sample.new(buffer, wrong_caps, None, None)
        with self.assertRaisesRegex(ValueError, 'color/size'):
            pipeline._raw_bytes(wrong, width, height)

    def test_converter_stop_interrupts_wait_and_converter_errors_surface(self):
        pipeline, _, _ = self.make_pipeline(())
        converter = _Converter(pipeline, 'identity drop-probability=1.0')
        Gst = pipeline.Gst
        sample = Gst.Sample.new(Gst.Buffer.new_allocate(None, 4, None),
                                Gst.Caps.from_string('application/octet-stream'), None, None)
        errors = []
        def convert():
            try:
                converter.convert(sample)
            except Exception as error:
                errors.append(error)
            finally:
                converter.close()
        thread = threading.Thread(target=convert)
        thread.start()
        try:
            started = time.monotonic()
            pipeline.stop()
            thread.join(1)
            self.assertFalse(thread.is_alive())
            self.assertLess(time.monotonic() - started, 1)
            self.assertEqual(len(errors), 1)
        finally:
            pipeline._stop.set()
            thread.join(3)
        pipeline.start(lambda: None)
        converter = _Converter(pipeline, 'identity error-after=1')
        try:
            with self.assertRaisesRegex(RuntimeError, 'Frame converter'):
                converter.convert(sample)
        finally:
            converter.close()

    def test_submission_failure_reaches_check(self):
        pipeline, source, _ = self.make_pipeline((client(),), Mock(side_effect=OSError('endpoint failed')))
        self.push(pipeline, source, self.jpeg(pipeline))
        with self.assertRaisesRegex(RuntimeError, 'endpoint failed'):
            self.wait(pipeline, lambda: False)

    def test_jpeg_caps_validation(self):
        pipeline, _, _ = self.make_pipeline(())
        Gst = pipeline.Gst
        sample = Gst.Sample.new(Gst.Buffer.new_allocate(None, 32, None),
            Gst.Caps.from_string('image/jpeg,width=320,height=240'), None, None)
        with self.assertRaisesRegex(ValueError, 'dimensions'):
            pipeline._jpeg_bytes(sample, 162, 122)

    def test_cleanup_failure_does_not_strand_other_converters(self):
        clients = (client(1, YUYV, 320, 240), client(2, MJPG, 160, 120))
        pipeline, source, frames = self.make_pipeline(clients)
        self.push(pipeline, source, self.jpeg(pipeline))
        self.wait(pipeline, lambda: len(frames) == 2)
        original = _Converter.close
        closed = []
        def close(converter):
            original(converter)
            closed.append(converter)
            if len(closed) == 1:
                raise RuntimeError('synthetic teardown failure')
        with patch.object(_Converter, 'close', close):
            pipeline.stop()
        self.assertEqual(len(closed), 3)  # two variants and their shared decoder
        with self.assertRaisesRegex(RuntimeError, 'synthetic teardown failure'):
            pipeline.check()

    def test_oversized_payload_dropped_only_for_affected_client(self):
        # Corrupt capacity snapshot deliberately bypasses Client validation.
        small = SimpleNamespace(**{**client().__dict__, 'sizeimage': 1})
        clients = (small, client(2))
        pipeline, source, frames = self.make_pipeline(clients)
        self.push(pipeline, source, self.jpeg(pipeline))
        self.wait(pipeline, lambda: len(frames) == 1)
        self.assertEqual(frames[0][0].id, 2)
        self.assertEqual(pipeline.dropped_frames, 1)

    def test_generation_update_cancels_inflight_and_latest_slot_is_bounded(self):
        pipeline, source, frames = self.make_pipeline((client(1, YUYV, 160, 120),))
        entered, release = threading.Event(), threading.Event()
        original = _Converter.convert
        def delayed(converter, sample):
            entered.set()
            if not release.wait(3):
                raise RuntimeError('Test converter latch timed out')
            return original(converter, sample)
        jpeg = self.jpeg(pipeline)
        with patch.object(_Converter, 'convert', delayed):
            self.push(pipeline, source, jpeg)
            self.assertTrue(entered.wait(3))
            try:
                pipeline.update_clients((client(1, YUYV, 160, 120, generation=2),))
                base = pipeline.source_dropped_frames
                for i in range(1, 10):
                    self.push(pipeline, source, jpeg, i * pipeline.Gst.SECOND // 30)
                self.wait(pipeline, lambda: pipeline.source_dropped_frames >= base + 8)
            finally:
                release.set()
            self.wait(pipeline, lambda: len(frames) == 1)
        self.assertEqual(frames[0][0].generation, 2)
        self.assertEqual(pipeline.source_dropped_frames, base + 8)
        old_worker = pipeline._worker
        pipeline.stop()
        self.assertFalse(old_worker.is_alive())
        pipeline.update_clients((client(generation=3),))
        pipeline.start(lambda: None)
        self.push(pipeline, source, jpeg)
        self.wait(pipeline, lambda: len(frames) == 2)
        self.assertEqual(frames[-1][0].generation, 3)
        self.assertGreater(frames[-1][2], frames[0][2])

    def test_eos_reaches_check(self):
        pipeline, source, _ = self.make_pipeline(())
        source.emit('end-of-stream')
        with self.assertRaisesRegex(RuntimeError, 'EOS'):
            self.wait(pipeline, lambda: False)

    def test_no_clients_do_not_decode(self):
        pipeline, source, _ = self.make_pipeline(())
        self.push(pipeline, source, self.jpeg(pipeline))
        self.wait(pipeline, lambda: pipeline._last_timestamp > 0)
        self.assertEqual(pipeline.decoded_frames, 0)
        pipeline.endpoint.submit_frame.assert_not_called()

    def test_reject_upscaling_odd_or_undersized_formats(self):
        pipeline, _, _ = self.make_pipeline(())
        for width, height in ((2562, 1440), (2560, 1442), (161, 120), (160, 121), (158, 120)):
            with self.assertRaises(ValueError):
                pipeline.update_clients((client(1, YUYV, width, height),))


if __name__ == '__main__':
    unittest.main()