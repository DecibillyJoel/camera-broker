from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from camera_broker.config import Config
from camera_broker.pipeline import Pipeline


def config():
    return Config('/dev/test-physical', '/dev/video42', '/dev/camera-broker-control',
                  '/etc/camera-broker/initial-preset.ini', '/var/lib/camera-broker/settings.json',
                  2560, 1440, 30, 2.0)


class ConfigPipelineTests(unittest.TestCase):
    def test_pipeline_constructs_without_opening_camera(self):
        endpoint = Mock()
        pipeline = Pipeline(config(), endpoint)
        self.addCleanup(pipeline.stop)
        self.assertFalse(pipeline.active)
        source, input_caps, sink = pipeline.elements
        self.assertEqual(source.get_property('device'), '/dev/test-physical')
        self.assertEqual(sink.get_factory().get_name(), 'appsink')
        endpoint.assert_not_called()
        endpoint.clients.assert_not_called()
        endpoint.submit_frame.assert_not_called()
        caps = input_caps.get_property('caps').get_structure(0)
        self.assertEqual(caps.get_name(), 'image/jpeg')
        self.assertEqual(caps.get_value('width'), 2560)
        self.assertEqual(caps.get_value('height'), 1440)
        self.assertEqual(tuple(caps.get_fraction('framerate')), (True, 30, 1))

    def test_config_rejects_relative_path_and_unsupported_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.toml'
            values = config().__dict__.copy()
            def save():
                path.write_text('\n'.join(f'{k} = {str(v).lower() if isinstance(v, bool) else repr(v)}' for k, v in values.items()))
            save()
            self.assertEqual(Config.load(path), config())
            values['physical_device'] = 'relative'
            save()
            with self.assertRaisesRegex(ValueError, 'absolute'):
                Config.load(path)
            values['physical_device'] = '/dev/test-physical'
            values['width'] = 1280
            save()
            with self.assertRaisesRegex(ValueError, '2560x1440'):
                Config.load(path)

    def test_config_rejects_non_bool_persistence_switch(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.toml'
            values = config().__dict__.copy()
            def save():
                path.write_text('\n'.join(f'{k} = {str(v).lower() if isinstance(v, bool) else repr(v)}' for k, v in values.items()))
            save()
            self.assertFalse(Config.load(path).persist_writes_before_replay)
            values['persist_writes_before_replay'] = 'yes'
            save()
            with self.assertRaisesRegex(ValueError, 'persist_writes_before_replay'):
                Config.load(path)


if __name__ == '__main__':
    unittest.main()