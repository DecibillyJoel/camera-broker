"""Unprivileged, temporary-files-only tests; never invoke deployment actions."""
import importlib.util
import os
from pathlib import Path
import re
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('deploy', Path(__file__).with_name('deploy.py'))
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)


class SafetyTests(unittest.TestCase):
    def test_activate_rejects_old_installed_module_before_writes(self):
        args = SimpleNamespace(accept_experimental_risk=True, live_tests_passed=True,
                               session_quiesced=True)
        with patch.object(deploy, 'load_manifest', return_value={}), \
                patch.object(deploy, 'run', side_effect=['camera_broker_video', '0.1.0']) as run, \
                patch.object(deploy, 'install_bytes') as install:
            with self.assertRaisesRegex(ValueError, 'ABI 3 module required'):
                deploy.activate(args)
            run.assert_called_with('/usr/bin/modinfo', '-F', 'version', 'camera_broker_video')
            install.assert_not_called()

    def test_new_config_parent_is_traversable_under_private_umask(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(deploy, 'trusted'):
            base = Path(directory)
            previous = os.umask(0o077)
            try:
                deploy.ensure_directory(base / 'etc/camera-broker')
            finally:
                os.umask(previous)
            self.assertEqual((base / 'etc').stat().st_mode & 0o777, 0o755)
            self.assertEqual((base / 'etc/camera-broker').stat().st_mode & 0o777, 0o755)
            self.assertEqual(base.stat().st_mode & 0o777, 0o700)

    def test_hash(self):
        self.assertEqual(deploy.digest(b'abc'),
                         'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad')

    def test_read_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            (base / 'original').write_bytes(b'preset')
            (base / 'link').symlink_to(base / 'original')
            self.assertEqual(deploy.read_regular(base / 'original')[0], b'preset')
            with self.assertRaises(OSError):
                deploy.read_regular(base / 'link')

    def test_parent_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            (base / 'real').mkdir()
            (base / 'real/preset').write_bytes(b'preset')
            (base / 'link').symlink_to(base / 'real', target_is_directory=True)
            with self.assertRaises(OSError):
                deploy.read_regular(base / 'link/preset')

    def test_backup_hash_and_slot_checks(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            (base / 'asset-0').write_bytes(b'rule')
            with patch.object(deploy, 'BACKUP', base), patch.object(deploy, 'trusted'):
                self.assertEqual(deploy.verified_blob({'slot': 'asset-0',
                                 'sha256': deploy.digest(b'rule')}), b'rule')
                with self.assertRaises(ValueError):
                    deploy.verified_blob({'slot': 'asset-0', 'sha256': 'bad'})
                with self.assertRaises(ValueError):
                    deploy.verified_blob({'slot': '../outside', 'sha256': 'bad'})

    def test_dry_run_does_not_call_actions_or_subprocess(self):
        for action in ('--stage', '--activate', '--rollback'):
            with patch('sys.argv', ['deploy.py', action, '--dry-run']), \
                    patch.object(deploy, 'stage') as stage, \
                    patch.object(deploy, 'activate') as activate, \
                    patch.object(deploy, 'rollback') as rollback, \
                    patch.object(deploy.subprocess, 'run') as run, \
                    patch('builtins.print'):
                deploy.main()
                for call in (stage, activate, rollback, run):
                    call.assert_not_called()


class PackagingPolicyTests(unittest.TestCase):
    """Fixture checks of this file's exact-match subset, not a udev simulation."""
    def setUp(self):
        self.directory = Path(__file__).parent
        self.rules = [line for line in (self.directory / '72-camera-broker.rules').read_text().splitlines()
                      if line.strip() and not line.startswith('#')]

    def matching(self, subsystem, product='3369', action='add'):
        properties = {'ACTION': action, 'SUBSYSTEM': subsystem,
                      'ENV{DEVTYPE}': 'usb_device' if subsystem == 'usb' else ''}
        for prefix in ('ATTR', 'ATTRS'):
            for key, value in (('idVendor', '291a'), ('idProduct', product)):
                properties[f'{prefix}{{{key}}}'] = value
        matches = []
        for rule in self.rules:
            conditions = []
            for field in rule.split(', '):
                if '==' in field or '!=' in field:
                    match = re.fullmatch(r'([\w{}]+)(==|!=)"([^"]*)"', field)
                    self.assertIsNotNone(match, f'unsupported fixture condition: {field}')
                    key, operator, value = match.groups()
                    equal = properties.get(key, '') == value
                    conditions.append(equal if operator == '==' else not equal)
            if all(conditions):
                matches.append(rule)
        return matches

    def test_sound_and_hid_are_never_matched(self):
        for subsystem in ('sound', 'hidraw', 'hid', 'input'):
            self.assertEqual(self.matching(subsystem), [], subsystem)

    def test_only_precise_camera_nodes_restricted(self):
        for subsystem in ('video4linux', 'media', 'usb'):
            matches = self.matching(subsystem)
            self.assertEqual(len(matches), 1, subsystem)
            for assignment in ('TAG-="uaccess"', 'OWNER:="camera-broker"', 'MODE:="0600"'):
                self.assertIn(assignment, matches[0])
            self.assertEqual(self.matching(subsystem, product='9999'), [])
            self.assertEqual(self.matching(subsystem, action='remove'), [])

    def test_dkms_source_globs_cover_current_broker_headers(self):
        root = self.directory.parent
        pkgbuild = (self.directory / 'PKGBUILD').read_text()
        self.assertIn('driver/broker_*.h', pkgbuild)
        self.assertIn('include/*.h', pkgbuild)
        self.assertIn('driver/upstream/*.h driver/upstream/COPYING', pkgbuild)
        source = (root / 'driver/camera_broker_video.c').read_text()
        headers = {path.name for path in (root / 'driver').glob('broker_*.h')}
        self.assertTrue(headers)
        for path in (root / 'driver').glob('broker_*.h'):
            source += path.read_text()
        included = set(re.findall(r'#include\s+"(broker_[^"]+\.h)"', source))
        self.assertTrue(included.issubset(headers), included - headers)
        self.assertIn('#define CB_ABI_VERSION 3', (root / 'include/camera_broker.h').read_text())
        pkgver = re.search(r'^pkgver=(\S+)$', pkgbuild, re.M).group(1)
        self.assertRegex(pkgbuild, r'(?m)^pkgrel=\d+$')
        self.assertIn(f'PACKAGE_VERSION="{pkgver}"', (self.directory / 'dkms.conf').read_text())

    def test_boot_loading_is_staged_and_rollback_tracked(self):
        self.assertEqual(deploy.FILES['camera-broker.modules-load'],
                         '/etc/modules-load.d/camera-broker.conf')
        content = (self.directory / 'camera-broker.modules-load').read_text()
        self.assertEqual([line for line in content.splitlines() if line and not line.startswith('#')],
                         ['camera_broker_video'])
        pkgbuild = (self.directory / 'PKGBUILD').read_text()
        self.assertIn('camera-broker.modules-load config.toml', pkgbuild)
        self.assertNotIn('$pkgdir/etc/modules-load.d', pkgbuild)
        service = (self.directory / 'camera-broker.service').read_text()
        self.assertIn('BindsTo=dev-camera\\x2dbroker.device', service)
        self.assertIn('systemd-modules-load.service dev-camera\\x2dbroker.device', service)
        self.assertNotIn('video42', service)
        self.assertTrue(any('SYMLINK+="camera-broker"' in rule and 'TAG+="systemd"' in rule
                            for rule in self.rules))
        self.assertFalse(any('video42' in rule for rule in self.rules))
        options = (self.directory / 'camera-broker.modprobe').read_text()
        self.assertNotIn('max_buffers', options)

    def test_dkms_invokes_kernel_tree_with_external_module_path(self):
        output = subprocess.check_output([
            '/usr/bin/bash', '-c',
            'kernelver=test-kernel; dkms_tree=/var/lib/dkms; source "$1"; printf "%s" "${MAKE[0]}"',
            'test', str(self.directory / 'dkms.conf')], text=True)
        version = re.search(r'^PACKAGE_VERSION="(\S+)"$',
                            (self.directory / 'dkms.conf').read_text(), re.M).group(1)
        self.assertEqual(output, 'make -C /usr/lib/modules/test-kernel/build '
                         f'M=/var/lib/dkms/camera-broker/{version}/build/driver modules')


if __name__ == '__main__':
    unittest.main()