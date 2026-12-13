"""Strict configuration for the single-camera initial implementation."""

from dataclasses import dataclass
from pathlib import Path
import tomllib


BY_ID = Path('/dev/v4l/by-id')


def resolve_physical_device(value):
    """Expand the literal 'auto' to the only by-id capture node present.

    A system with two capture devices is ambiguous, so it must name the path.
    """
    if value != 'auto':
        return value
    links = sorted(BY_ID.glob('*-video-index0'))
    if len(links) != 1:
        raise ValueError(
            f'physical_device = "auto" needs exactly one {BY_ID}/*-video-index0, found {len(links)}')
    return str(links[0])


@dataclass(frozen=True)
class Config:
    physical_device: str
    virtual_device: str
    control_device: str
    initial_preset: str
    state_file: str
    width: int
    height: int
    fps: int
    enforce_seconds: float
    persist_writes_before_replay: bool = False

    @classmethod
    def load(cls, path):
        with open(path, 'rb') as stream:
            data = tomllib.load(stream)
        data['physical_device'] = resolve_physical_device(data.get('physical_device'))
        config = cls(**data)
        for name in ('physical_device', 'virtual_device', 'control_device',
                     'initial_preset', 'state_file'):
            if not isinstance(getattr(config, name), str) or not Path(getattr(config, name)).is_absolute():
                raise ValueError(f'{name} must be an absolute path')
        # Physical acquisition stays fixed. ABI3 clients negotiate independent
        # delivery profiles within these source bounds through V4L2, not TOML.
        if (config.width, config.height, config.fps) != (2560, 1440, 30):
            raise ValueError('Physical capture must be 2560x1440 at 30 FPS')
        if not isinstance(config.enforce_seconds, (int, float)) or not 0.5 <= config.enforce_seconds <= 60:
            raise ValueError('enforce_seconds must be between 0.5 and 60')
        if not isinstance(config.persist_writes_before_replay, bool):
            raise ValueError('persist_writes_before_replay must be true or false')
        return config