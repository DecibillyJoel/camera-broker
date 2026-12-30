"""Persist desired settings, never observations produced by automatic controls."""

import configparser
import json
import os
from pathlib import Path
import tempfile

from .v4l2 import slug


AUTO_FIRST = (0x0098090c, 0x009a0901, 0x009a090c)
# Set zoom before pan/tilt: changing the crop can reset its position.
RESTORE_FIRST = AUTO_FIRST + (0x009a090d,)
# A manual value must not be enforced while its automatic mode is enabled.
MANUAL_MODES = {
    0x0098091a: (0x0098090c, 0),  # white balance temperature
    0x009a0902: (0x009a0901, 1),  # exposure, V4L2_EXPOSURE_MANUAL
    0x009a090a: (0x009a090c, 0),  # focus
}
SKIP_FLAGS = 0x0001 | 0x0004 | 0x0010 | 0x0080  # disabled, read-only, inactive, volatile


class DurabilityError(OSError):
    """Rename committed, but durability of the directory entry is uncertain."""


def valid_value(control, value):
    if type(value) is not int:
        return False
    if not control.minimum <= value <= control.maximum:
        return False
    if control.type == 3:
        return value in control.menus
    return (value - control.minimum) % max(1, control.step) == 0


class SettingsMemory:
    def __init__(self, path, identity):
        self.path = Path(path)
        self.identity = identity
        self.values = {}
        self.loaded = False
        if self.path.exists():
            data = json.loads(self.path.read_text())
            if (data.get('version') != 1 or data.get('identity') != identity
                    or not isinstance(data.get('controls'), dict)):
                raise ValueError('Settings state version or camera identity mismatch')
            for key, value in data['controls'].items():
                if not key.isdecimal() or type(value) is not int:
                    raise ValueError('Invalid persisted control value')
                self.values[int(key)] = value
            self.loaded = True

    def _write(self, values):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        data = {'version': 1, 'identity': self.identity,
                'controls': {str(k): v for k, v in sorted(values.items())}}
        directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        temporary = None
        try:
            fd, temporary = tempfile.mkstemp(prefix='.settings-', dir=self.path.parent)
            with os.fdopen(fd, 'w') as stream:
                json.dump(data, stream, indent=2)
                stream.write('\n')
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            try:
                os.fsync(directory)
            except OSError as error:
                # The new file is already visible. Keep RAM consistent with it;
                # callers must not claim this was a pre-commit failure.
                raise DurabilityError(error.errno, 'Settings committed but directory fsync failed') from error
        finally:
            os.close(directory)
            if temporary is not None and os.path.exists(temporary):
                os.unlink(temporary)

    def remember(self, control, value):
        if not valid_value(control, value):
            raise ValueError(f'Invalid readback for {control.name}: {value}')
        if control.flags & SKIP_FLAGS:
            raise ValueError(f'Cannot memorize inactive, automatic, or read-only control: {control.name}')
        updated = {**self.values, control.id: value}
        try:
            self._write(updated)
        except DurabilityError:
            self.values = updated
            raise
        self.values = updated

    def restore(self, changes):
        """Replace saved targets with prior values; None removes a control."""
        updated = dict(self.values)
        for control_id, value in changes.items():
            if value is None:
                updated.pop(control_id, None)
            else:
                updated[control_id] = value
        if updated == self.values:
            return
        try:
            self._write(updated)
        except DurabilityError:
            self.values = updated
            raise
        self.values = updated

    def seed_preset(self, preset_path, controls):
        if self.loaded:
            return
        preset = configparser.ConfigParser()
        if not preset.read(preset_path) or 'preset_1' not in preset:
            raise ValueError('Initial CameraCtrls preset_1 is missing')
        by_name = {slug(c.name): c for c in controls.values()}
        values = {}
        for name, raw in preset['preset_1'].items():
            if name in ('pixelformat', 'resolution', 'fps'):
                continue  # video profile is configured explicitly, not a control
            if name not in by_name:
                raise ValueError(f'Preset control is not supported: {name}')
            control = by_name[name]
            if control.type == 3:
                matches = [key for key, text in control.menus.items() if slug(text) == raw]
                if len(matches) == 1:
                    value = matches[0]
                else:
                    value = int(raw)
            else:
                value = int(raw)
            if not valid_value(control, value):
                raise ValueError(f'Invalid preset value {raw} for {name}')
            values[control.id] = value
        try:
            self._write(values)
        except DurabilityError:
            self.values = values
            self.loaded = True
            raise
        self.values = values
        self.loaded = True

    def enforce(self, camera, *, force=False):
        """Restore explicit targets in dependency order; do not learn readbacks.

        Returns failures for health reporting. Unsupported/disconnected controls
        are retained in the file rather than silently discarded.
        Startup uses force=True because UVC GET may return a cached value even
        when camera firmware has reset the actual setting at stream-on.
        """
        failures = []
        order = sorted(self.values, key=lambda cid: (
            RESTORE_FIRST.index(cid) if cid in RESTORE_FIRST else len(RESTORE_FIRST), cid))
        for cid in order:
            try:
                control = camera.descriptor(cid)
                if control.flags & SKIP_FLAGS:
                    continue
                if cid in MANUAL_MODES:
                    auto, manual = MANUAL_MODES[cid]
                    if camera.get(auto) != manual:
                        continue
                target = self.values[cid]
                if not valid_value(control, target):
                    raise ValueError(f'Saved value outside current range: {target}')
                if force or camera.get(cid) != target:
                    actual = camera.set(cid, target)
                    if actual != target:
                        raise ValueError(f'Readback {actual} differs from target {target}')
            except (OSError, ValueError) as error:
                failures.append((cid, str(error)))
        return failures