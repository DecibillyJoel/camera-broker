#!/usr/bin/python3
"""Opt-in file deployment, never module loading or legacy-service handoff.

Only execute the installed, root-owned copy. See README for the manual gates.
No shell evaluation, user-supplied destinations, or privileged home writes.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import pwd
import stat
import subprocess

ASSETS = Path('/usr/share/camera-broker/staged')
BACKUP = Path('/var/lib/camera-broker-deployment')
INITIAL = Path('/etc/camera-broker/initial-preset.ini')


def user_home():
    """Home of the desktop user, not of the root account running this tool."""
    name = os.environ.get('SUDO_USER') or ''
    if name and name != 'root':
        try:
            return Path(pwd.getpwnam(name).pw_dir)
        except KeyError:
            pass
    return Path.home()


def physical_by_id():
    """The single by-id capture node, the same rule the daemon applies to 'auto'."""
    links = sorted(Path('/dev/v4l/by-id').glob('*-video-index0'))
    if len(links) != 1:
        raise LookupError(f'exactly one /dev/v4l/by-id/*-video-index0 is required, found {len(links)}')
    return links[0]


def preset_path():
    """CameraCtrls preset name equals the by-id node name plus '.ini'."""
    try:
        name = physical_by_id().name
    except LookupError:
        name = 'usb-camera-video-index0'
    return user_home() / '.config/hu.irl.cameractrls' / (name + '.ini')


PRESET = preset_path()
FILES = {
    'camera-broker.service': '/etc/systemd/system/camera-broker.service',
    'camera-broker.sysusers': '/etc/sysusers.d/camera-broker.conf',
    'camera-broker.tmpfiles': '/etc/tmpfiles.d/camera-broker.conf',
    '72-camera-broker.rules': '/etc/udev/rules.d/72-camera-broker.rules',
    '90-camera-broker.conf': '/etc/wireplumber/wireplumber.conf.d/90-camera-broker.conf',
    'camera-broker.modprobe': '/etc/modprobe.d/camera-broker.conf',
    'camera-broker.modules-load': '/etc/modules-load.d/camera-broker.conf',
    'config.toml': '/etc/camera-broker/config.toml',
}
LEGACY = [user_home() / '.config/systemd/user' / name for name in (
    'cameractrls-restore-on-stream.service', 'cameractrlsd.service',
    'graphical-session.target.wants/cameractrls-restore-on-stream.service',
    'graphical-session.target.wants/cameractrlsd.service',
)] + [user_home() / '.local/bin/cameractrls-restore-on-stream.py', PRESET]


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_regular(path):
    """No symlinks in any component, even when reading user-owned originals."""
    path = Path(path)
    if not path.is_absolute():
        raise ValueError('absolute path required')
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in path.parts[1:-1]:
            new = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = new
        file_fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(file_fd, 'rb') as stream:
            meta = os.fstat(stream.fileno())
            if not stat.S_ISREG(meta.st_mode) or meta.st_size > 2 ** 20:
                raise ValueError(f'not a small regular file: {path}')
            data = stream.read(2 ** 20 + 1)
            if len(data) != meta.st_size:
                raise ValueError(f'file changed/oversized: {path}')
            return data, meta
    finally:
        os.close(fd)


def trusted(path, directory=False):
    """All privileged output/input ancestors must be real root-owned objects."""
    path = Path(path)
    for item in [*reversed(path.parents), path]:
        meta = item.lstat()
        if stat.S_ISLNK(meta.st_mode) or meta.st_uid != 0 or meta.st_mode & 0o022:
            raise ValueError(f'untrusted root path: {item}')
        if item != path or directory:
            if not stat.S_ISDIR(meta.st_mode):
                raise ValueError(f'not a directory: {item}')


def ensure_directory(path):
    path = Path(path)
    if not path.exists():
        ensure_directory(path.parent)
        path.mkdir(mode=0o755)
        # mkdir's mode is filtered by the deployment umask (077). These are
        # root-owned configuration parents, not private backup/state directories.
        # Allow service users to traverse newly created parents; never chmod an
        # existing directory whose permissions belong to the operator.
        path.chmod(0o755)
    trusted(path, directory=True)


def snapshot(path, slot):
    try:
        meta = path.lstat()
    except FileNotFoundError:
        return {'kind': 'absent'}
    result = {'mode': stat.S_IMODE(meta.st_mode), 'uid': meta.st_uid, 'gid': meta.st_gid}
    if stat.S_ISLNK(meta.st_mode):
        result.update(kind='symlink', target=os.readlink(path))
    else:
        data, meta = read_regular(path)
        result.update(kind='file', sha256=digest(data), slot=slot,
                      mode=stat.S_IMODE(meta.st_mode), uid=meta.st_uid, gid=meta.st_gid)
        (BACKUP / slot).write_bytes(data)
        if read_regular(BACKUP / slot)[0] != data:
            raise ValueError('backup verification failed')
    return result


def install_bytes(path, data, mode=0o644, uid=0, gid=0):
    path = Path(path)
    ensure_directory(path.parent)
    if path.exists() or path.is_symlink():
        trusted(path)
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError(f'not regular: {path}')
    temp = path.with_name(path.name + '.camera-broker-new')
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
        os.fchown(stream.fileno(), uid, gid)
        os.fchmod(stream.fileno(), mode)
    os.replace(temp, path)


def run(*args):
    return subprocess.run(args, check=True, capture_output=True, text=True).stdout.strip()


def stage(args):
    if args.import_preset != str(PRESET):
        raise ValueError(f'choose explicit --import-preset {PRESET}')
    trusted(ASSETS, directory=True)
    assets = {}
    for name in FILES:
        trusted(ASSETS / name)
        assets[name] = read_regular(ASSETS / name)[0]
    preset, _ = read_regular(PRESET)
    # Refuse to overwrite any existing imported preset, including symlinks.
    if INITIAL.exists() or INITIAL.is_symlink():
        raise ValueError('initial preset already exists; manual reviewed migration required')
    for destination in FILES.values():
        path = Path(destination)
        for parent in path.parents:
            if parent.exists() or parent.is_symlink():
                trusted(parent, directory=True)
        if path.exists() or path.is_symlink():
            trusted(path)
    trusted(BACKUP.parent, directory=True)
    BACKUP.mkdir(mode=0o700)  # exclusive, never overwrite a previous transaction
    manifest = {'originals': {}, 'assets': {}}
    for index, path in enumerate([*(Path(p) for p in FILES.values()), *LEGACY]):
        manifest['originals'][str(path)] = snapshot(path, f'original-{index}')
    for index, (name, data) in enumerate(assets.items()):
        slot = f'asset-{index}'
        (BACKUP / slot).write_bytes(data)
        manifest['assets'][name] = {'slot': slot, 'sha256': digest(data)}
    (BACKUP / 'imported-preset').write_bytes(preset)
    manifest['preset_sha256'] = digest(preset)
    install_bytes(BACKUP / 'manifest.json', json.dumps(manifest, indent=2).encode(), 0o600)
    print(f'Staged verified originals and explicit preset in {BACKUP}; no live policy changed.')


def load_manifest():
    trusted(BACKUP, directory=True)
    if stat.S_IMODE(BACKUP.stat().st_mode) != 0o700:
        raise ValueError('backup must be mode 0700')
    trusted(BACKUP / 'manifest.json')
    return json.loads(read_regular(BACKUP / 'manifest.json')[0])


def verified_blob(record):
    slot = record['slot']
    if Path(slot).name != slot:
        raise ValueError('invalid backup slot')
    trusted(BACKUP / slot)
    data, _ = read_regular(BACKUP / slot)
    if digest(data) != record['sha256']:
        raise ValueError(f'backup hash mismatch: {slot}')
    return data


def activate(args):
    if not (args.accept_experimental_risk and args.live_tests_passed and args.session_quiesced):
        raise ValueError('activation needs --accept-experimental-risk --live-tests-passed --session-quiesced')
    manifest = load_manifest()
    # Verify installed module identity, but DO NOT load it or infer live correctness.
    if run('/usr/bin/modinfo', '-F', 'name', 'camera_broker_video') != 'camera_broker_video':
        raise ValueError('installed DKMS module identity mismatch')
    if run('/usr/bin/modinfo', '-F', 'version', 'camera_broker_video') != '3.0.0':
        raise ValueError('installed DKMS module version mismatch; ABI 3 module required')
    module = Path(run('/usr/bin/modinfo', '-F', 'filename', 'camera_broker_video'))
    trusted(module.resolve())
    payloads = {name: verified_blob(manifest['assets'][name]) for name in FILES}
    preset, _ = read_regular(BACKUP / 'imported-preset')
    if digest(preset) != manifest['preset_sha256']:
        raise ValueError('imported preset hash mismatch')
    if INITIAL.exists() or INITIAL.is_symlink():
        raise ValueError('initial preset exists; refusing overwrite')
    import grp
    import pwd
    try:
        account = pwd.getpwnam('camera-broker')
    except KeyError:
        account = None
    try:
        group = grp.getgrnam('camera-broker')
    except KeyError:
        group = None
    if group and (group.gr_gid == 0 or group.gr_mem):
        raise ValueError('broker group must be dedicated, non-root and have no supplementary members')
    if account and (account.pw_uid == 0 or not group or account.pw_gid != group.gr_gid
                    or account.pw_shell not in ('/usr/bin/nologin', '/sbin/nologin')):
        raise ValueError('existing broker account is not dedicated/non-login')
    # Reject drift before the first write. Staging does not authorize overwrites later.
    for name, destination in FILES.items():
        original = manifest['originals'][destination]
        path = Path(destination)
        if original['kind'] == 'absent':
            if path.exists() or path.is_symlink():
                raise ValueError(f'new destination appeared: {path}')
        elif digest(read_regular(path)[0]) != original['sha256']:
            raise ValueError(f'original changed: {path}')
    for name, destination in FILES.items():
        install_bytes(destination, payloads[name])
    run('/usr/bin/systemd-sysusers', FILES['camera-broker.sysusers'])
    account = pwd.getpwnam('camera-broker')
    if account.pw_uid == 0:
        raise ValueError('broker account must not be root')
    install_bytes(INITIAL, preset, 0o640, 0, account.pw_gid)
    run('/usr/bin/systemd-tmpfiles', '--create', FILES['camera-broker.tmpfiles'])
    print('Policy placed, account/state directory prepared. No reload/start/load/handoff performed.')
    print('Follow README: isolated tests, quiescence, reload, replug/ACL audit, manual start, then handoff.')


def rollback():
    manifest = load_manifest()
    status = subprocess.run(['/usr/bin/systemctl', 'is-active', 'camera-broker.service'],
                            capture_output=True, text=True)
    if status.stdout.strip() not in ('inactive', 'failed', 'unknown'):
        raise ValueError('manually stop broker and verify inactive before rollback')
    # Preflight every file before restoring anything. Preserve unknown edits.
    work = []
    for name, destination in FILES.items():
        path = Path(destination)
        original = manifest['originals'][destination]
        data = verified_blob(original) if original['kind'] == 'file' else None
        if path.exists() or path.is_symlink():
            trusted(path)
            current = digest(read_regular(path)[0])
            if current == original.get('sha256'):
                continue
            if current != manifest['assets'][name]['sha256']:
                raise ValueError(f'changed file retained; manual merge required: {path}')
        elif original['kind'] == 'absent':
            continue
        work.append((path, original, data))
    for path, original, data in work:
        if original['kind'] == 'absent':
            path.unlink()  # only exact allowlisted, unmodified deployed file
        else:
            install_bytes(path, data, original['mode'], original['uid'], original['gid'])
    print('System policy originals restored. Backups, account, initial preset and state retained.')
    print('No reload, legacy restoration, module unload or package removal performed; follow README.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group(required=True)
    for action in ('stage', 'activate', 'rollback'):
        actions.add_argument('--' + action, action='store_true')
    parser.add_argument('--import-preset')
    for flag in ('dry-run', 'accept-experimental-risk', 'live-tests-passed', 'session-quiesced'):
        parser.add_argument('--' + flag, action='store_true')
    args = parser.parse_args()
    if args.dry_run:
        print('PLAN ONLY: no filesystem changes, commands, root reads or validity checks.')
        print(f'Backup: {BACKUP}; explicit import source: {PRESET}')
        print(json.dumps(FILES, indent=2))
        print('Legacy files are backup-only; handoff/restoration always manual.')
        return
    if os.geteuid() != 0:
        parser.error('requires root; --dry-run needs no privileges')
    os.umask(0o077)
    trusted(Path(__file__).absolute())
    try:
        if args.stage:
            stage(args)
        elif args.activate:
            activate(args)
        else:
            rollback()
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        raise SystemExit(f'STOP: {error}. No automatic rollback; inspect backup and README.') from error


if __name__ == '__main__':
    main()