# Camera Broker C200 — experimental

An on-demand single-camera broker with a maintained `camera_broker_video`
DKMS fork of v4l2loopback, a Python/GStreamer service, and Arch/CachyOS packaging.
**ABI 3 / 0.2.0-1 is now permanently installed at the user's request;
desktop-application acceptance remains pending.** The loaded driver is `3.0.0`,
DKMS is installed for both kernels, and `camera-broker.service` is active and
enabled at boot. Both legacy preset services are disabled/inactive, with files
retained. Original presets, persistent settings and device policies are unchanged.
Native/i386 synthetic tests and automated real-C200 tests passed. Mixed MJPG/YUYV
clients with six buffers, format/rate negotiation, letterbox checks and settings
persistence passed. CameraCtrls/Discord and native PipeWire still need retesting.
The old ABI 2 package and live configuration are retained for rollback at
`/var/lib/camera-broker-abi3-upgrade.CIQpry`. This remains experimental software;
installation is not a claim of completed application or reboot validation.
See `VALIDATION.md` for historical results and current limits.

### Remaining validation and accepted limitations

* ABI 3 replaces the deprecated ABI 2 shared ring with independent per-client
  videobuf2 (vb2) queues and private ioctl frame submission. Public capabilities
  remain capture-only. CameraCtrls six-buffer preview and desktop compatibility
  must be retested on ABI 3. Automated mixed-client isolation and six-buffer
  real-camera capture have passed; see `VALIDATION.md`.
* Staged udev policy is narrowed to the exact raw USB device and video/media
  descendants. Sound/HID nodes are deliberately excluded; verify microphone/HID
  operation remains unchanged during the separately approved live test.
* Extended kernel stress, frame-integrity, application-compatibility and permission
  tests remain. The existing preset-restoration services remain unchanged.
* Sustained 30 FPS is not established. Direct C200 MJPEG capture measured 14.44 FPS
  and the full broker about 13.34 FPS under the saved preset. The menu-registration
  warning discovered on ABI 2 hardware is fixed and live-retested; packages 0.1.0-1 and
  0.1.0-2 predate that fix and must not be deployed.
  After moving the camera, direct tests improved to 22.10–23.59 FPS average.
  The user accepts the achieved frame rate and requested no CPU-affinity changes.

## ABI 3 feature scope, transport and limits (desktop acceptance pending)

* Physical camera: the single `/dev/v4l/by-id/*-video-index0` capture node. Set
  `physical_device = "auto"` in `/etc/camera-broker/config.toml` to resolve that
  node, or pin one explicit by-id path.
* Virtual camera: `/dev/video42`, card **Camera Broker C200**, module
  `camera_broker_video`; public **capture-only**, fixed `exclusive_caps=0`.
  Each client negotiates **MJPG or YUYV**, even dimensions from **160×120 through
  2560×1440**, and **1–30 FPS**. A requested rate is a cap: slower source delivery
  is not duplicated to meet it. The option never grants public output capabilities.
* Physical capture stays **2560×1440 MJPEG at requested 30 FPS**. In-process
  GStreamer retains one pending source frame; a worker passes through matching
  MJPEG or decodes/converts requested variants. Scaling preserves aspect ratio
  with letterboxing, not stretching/cropping. Packed YUYV uses width×2 stride,
  BT.709 limited range and square pixels; MJPG is one JPEG with variable bytesused.
  Converters need no `gst-libav` dependency for `jpegdec`.
* The exclusive `/dev/camera-broker-control` owner reads an atomic active-client
  snapshot (`CB_IOC_CLIENTS`) and submits each variant using `CB_IOC_SUBMIT`,
  targeting client id and stream generation with a host monotonic timestamp.
  No queued buffer/rate limit returns `EAGAIN`; stopped/stale generations return
  `ESTALE`. Frames are dropped without retry. Neither public nor private
  `write()` is a frame transport in ABI 3; control RPCs remain independent.
* Service runs as dedicated non-login user/group `camera-broker`, never root.
  `PYTHONPATH=/usr/lib/camera-broker`; entry point:
  `/usr/bin/python3 -B -m camera_broker --config /etc/camera-broker/config.toml`.
* Capture starts on demand and stops after the final actual capture reader
  leaves. Opening/enumerating the camera alone must not keep capture running.
* Standard kernel V4L2 scalar integer, boolean and menu controls only. Controls are shared
  by all applications, not per-client. Last successful **explicit client changes**
  persist in `/var/lib/camera-broker/settings.json`. Auto-mode observations do
  **not** create snapshots or overwrite explicit settings. Driver request timeout
  is 3 seconds; hardware failures/timeouts are returned, not silently accepted.
* Enforcement interval is 2.0 seconds; service stop timeout is 8 seconds around
  the coordinator's 5-second shutdown grace.
* At every physical-capture start, client delivery stays closed until the first
  source frame arrives and all saved writable settings have been replayed.
  Replay starts immediately after that frame, without a fixed settling delay,
  and writes even when UVC GET reports the saved value.
  Auto/manual switches precede dependent values; zoom
  precedes pan/tilt. Inactive, read-only and auto-managed manual values remain
  excluded. Initialization frames and frames timestamped before replay completion
  are discarded. A replay failure stops capture without opening delivery; normal
  reconnect/retry handling applies. Client joins during an existing stream do not
  restart the physical camera or replay settings again.
* Limits: **16 clients**, **32 buffers per client**, **256 MiB per client** and
  **512 MiB total driver buffers**. Requests may be limited by those memory caps;
  this is not a promise of 32 maximum-resolution buffers. vb2 allocates buffers
  per request; do not add a global `max_buffers=6` module option. Conversion and
  source buffers consume additional broker-process memory outside driver caps.
  Independent queues replace the historical shared writable ring; isolation and
  concurrent frame integrity still require live validation. See [driver notes](driver/README.md) and
  [pinned upstream provenance](driver/SOURCE.md).

## Packaging and file layout

`packaging/PKGBUILD` consolidates Python and DKMS sources in one local package.
It includes `include/*.h`, the derivative driver, all `broker_*.h`, the driver
Makefile, upstream headers and COPYING. DKMS builds `camera_broker_video`, not
the stock `v4l2loopback` module. Matching running-kernel headers and the configured
Clang/LLVM toolchain are required; CachyOS needs its matching kernel-header package.
DKMS is installed from the prior approved ABI 2 deployment. No dependency or
package installation is performed by this source update.
The packaging fixture test checks current local `broker_*.h` includes against the
source glob and confirms the shared header is ABI 3. Regenerate the reviewed
archive after transport changes; never mix ABI 3 Python with an ABI 1/2 module.
Inspect the package's `/usr/src/camera-broker-0.2.0/driver/` headers
and adjacent `include/camera_broker.h` before any approved DKMS installation.

Runtime dependencies: Python, `python-gobject`, `gstreamer`, `gst-plugins-base`,
`gst-plugins-good`, `dkms`, systemd and WirePlumber. The maintained kernel fork is
GPL-2.0-or-later; upstream notices/license are retained. Audit licensing of the
whole reviewed source tree before distribution.

Package installation may cause Arch's normal DKMS build/depmod hooks to run. It
does **not** load a module, enable/start a service, create the broker account,
install restrictive udev/WirePlumber rules in active search paths, or reload
services. There is no `.install` hook, active modules-load entry or service preset.
All policy templates initially live under `/usr/share/camera-broker/staged/`.

| Source in `packaging/` | Explicit deployment destination |
| --- | --- |
| `camera-broker.service` | `/etc/systemd/system/camera-broker.service` |
| `camera-broker.sysusers` | `/etc/sysusers.d/camera-broker.conf` |
| `camera-broker.tmpfiles` | `/etc/tmpfiles.d/camera-broker.conf` |
| `72-camera-broker.rules` | `/etc/udev/rules.d/72-camera-broker.rules` |
| `90-camera-broker.conf` | `/etc/wireplumber/wireplumber.conf.d/90-camera-broker.conf` |
| `camera-broker.modprobe` | `/etc/modprobe.d/camera-broker.conf` |
| `camera-broker.modules-load` | `/etc/modules-load.d/camera-broker.conf` |
| `config.toml` | `/etc/camera-broker/config.toml` |
| `deploy.py` | `/usr/lib/camera-broker/deploy.py` (installed helper) |

The exact TOML keys are `physical_device`, `virtual_device`, `control_device`,
`initial_preset`, `state_file`, `width`, `height`, `fps`, `enforce_seconds`.
No format key is invented. `virtual_device` remains the expected public camera
path for deployment checks, not a sink write destination. The service unit still
requires `/dev/video42` to exist. Initial preset is `/etc/camera-broker/initial-preset.ini`;
the helper requires explicit import of the existing preset and never deletes it.
It refuses an existing imported preset instead of guessing a merge policy.

### Local build (not installation)

Review all sources first. `packaging/PKGBUILD` downloads the tagged source archive
from the project repository, so a local build needs no staging directory:

```sh
cd packaging
makepkg --nodeps
```

Run `makepkg --nodeps` only with build requirements already available; do not use
`-s`, `-i`, or `sudo makepkg`. Inspect the package file list and DKMS source layout
before separately asking to install it. This is not an AUR-published release.

### Install from the package repository

A tag push builds, signs and publishes the package to this repository's own pacman
repository. Add it once to `/etc/pacman.conf`:

```ini
[camera-broker]
SigLevel = Required DatabaseOptional
Server = https://decibillyjoel.github.io/camera-broker/x86_64
```

Trust the repository key once, then install:

```sh
curl -fsSL https://decibillyjoel.github.io/camera-broker/pacman-key.asc -o /tmp/camera-broker.asc
sudo pacman-key --add /tmp/camera-broker.asc
sudo pacman-key --lsign-key "$(gpg --show-keys --with-colons /tmp/camera-broker.asc | awk -F: '/^fpr:/{print $10; exit}')"
sudo pacman -Sy camera-broker
```

Upgrades then arrive with `pacman -Syu`. The package installs no file under `/etc`;
the staged files in `/usr/share/camera-broker/staged/` still need the explicit
deployment gate described below.

## Physical device access and WirePlumber

Read-only targeted `udevadm info` identified VID **291a** and PID **3369**. Rules
match the raw USB device itself and only `video4linux` (capture/metadata) and
`media` descendants by those two values. A host with a second C200 of the same
model must add `ATTR{serial}` to the three camera rules; the rule file carries a
comment that says so. There is no blanket descendant rule: `sound` and `hidraw`
nodes retain their existing kernel-bound microphone/HID access policy. Raw USB
access is restricted;
applications using libusb directly may be affected even though ALSA mic nodes
remain normal. Unrestricted HID interfaces are not claimed to be isolated from
all camera-related operations. The matched nodes and `/dev/camera-broker-control`
get owner/group `camera-broker`,
mode `0600`, and lose `uaccess`. The virtual camera gets owner `camera-broker`,
group `video`, mode `0660` and `uaccess` for desktop access. Do not put ordinary
users in the broker group. Physical access must fail even for `video` members.

The rule is ordered at 72, after normal `70-uaccess` and before `73-seat-late`.
Removing the tag alone does not revoke existing open file descriptors or all
previous ACLs. **Quiesce all clients, physically unplug/replug the C200 after
policy activation, and audit permissions/ACLs before starting the broker.**
Never use a broad system-wide udev trigger. Root, retained file descriptors,
later third-party udev rules, privileged groups and alternative access paths
remain relevant; this is **not a complete security sandbox**. Reinspect all
video/media and raw USB nodes after replug or kernel changes; also confirm sound
and HID permissions were not changed.

WirePlumber 0.5.17's actual Video/Device properties were:

```
device.name = v4l2_device.pci-0000_c5_00.3-usb-0_2.2.3_1.0
# Metadata companion ends in .1.0.2
device.vendor.id = 0x291a
device.product.id = 0x3369
```

The V4L2 ignore rule uses `device.name = "~v4l2_device.*"` together with those
vendor and product ids, avoiding unstable `/dev/video0` and USB-port numbering.
The broker's own `/dev/video42` node carries neither property, so it is not
ignored. A host with a second C200 must switch to `device.serial`; the staged
fragment shows that alternative in a comment. No
global video disabling, ALSA rule, or unobserved libcamera property is invented.
The physical device had no observed libcamera object; verify that remains true
and that node restrictions prevent direct access. GStreamer's in-process appsink
submits frames to the private endpoint; the existing WirePlumber V4L2 monitor
should expose the public capture-only `/dev/video42` automatically.
No separate PipeWire producer configuration is needed.

The existing `~/.config/wireplumber/wireplumber.conf` is a custom top-level
0.5 configuration with `hardware.video-capture` and both V4L2/libcamera monitor
components present. It is not modified here. A custom top-level configuration,
alternate config paths or later user fragments may override packaged fragments.
Verify the effective ignore behavior in `pw-dump` after an operator-approved
user WirePlumber restart; do not assume a conf.d file was applied just because
it exists. Do not overwrite that custom file.

## Explicit deployment gates — future operator actions only

**Current installation note:** ABI 3 was installed through a separately reviewed
upgrade, not by replaying the fresh-deployment helper below. The service is now
enabled, legacy units disabled, and the original deployment manifest retained.
See `VALIDATION.md` for exact install evidence and rollback location. The earlier
ABI 2 handoff notes below describe the pre-upgrade state, not current enablement.

**These are fresh-deployment gates, not an ABI 2→3 upgrade procedure.** ABI 2
permissions are already activated, and the old root-only manifest at
`/var/lib/camera-broker-deployment` is retained (not read during this update).
The legacy preset services are paused but still enabled; their files and links
remain. CPU affinity is unchanged. Do not rerun `--stage`/`--activate` over this
transaction or discard it: the helper refuses existing backups/imported presets.
An ABI 3 handoff needs a separately reviewed maintenance and migration plan.
No ABI 3 installation or permanent handoff has been performed. Separately
approved temporary synthetic and C200 tests loaded ABI 3, exercised native/i386
queues, mixed formats and hardware controls/settings, then restored the installed
module and service. See `VALIDATION.md`.
First review/test the kernel
in an isolated environment and obtain explicit approval for live kernel and
camera-access changes. The helper intentionally does not orchestrate the risky
live handoff. Root execution must use the installed root-owned helper, never a
user-writable project copy. It refuses symlinked/untrusted privileged paths.

1. Inspect the dry-run plan (safe without root):

   ```sh
   /usr/bin/python3 -B packaging/deploy.py --stage --dry-run
   ```

2. After separate approved package installation and DKMS build/signing for the
   running kernel, run the installed helper as root with `--stage` and this exact
   explicit argument (shown separately to avoid an accidental command paste):

   ```text
   --import-preset ~/.config/hu.irl.cameractrls/<by-id>-video-index0.ini
   ```

   Staging creates `/var/lib/camera-broker-deployment` mode 0700 exclusively.
   Its JSON manifest records originals, ownership, modes, hashes and symlink
   targets; regular bytes and the chosen preset are copied and checked. This
   root-only transaction directory is not the broker's writable state directory.
   Existing transactions cause refusal, not replacement. No live files change.
   Record `systemctl --user is-active/is-enabled` for both legacy units as Joe,
   and save the output with the backup via the approved operator. These runtime
   states are not inferred or automatically restored by the helper.

3. Before live activation, pass the isolated acceptance plan below, close all
   applications and explicitly approve a maintenance window. Keep originals in
   place. Manually stop (do not disable/remove yet) the two legacy user services
   as Joe for the test window so they cannot compete for hardware writes. Record
   and stop any other physical camera consumers. An existing desktop session may
   hold descriptors through WirePlumber, including audio.

4. As root invoke installed helper with `--activate --accept-experimental-risk
   --live-tests-passed --session-quiesced` only when those statements are true.
   It verifies the installed module name, module version `3.0.0` and root
   ownership, staged hashes and
   unchanged destinations, places policies, creates the dedicated account/state
   directory and copies the explicitly imported preset root:camera-broker 0640.
   These acknowledgments are operator attestations, **not automated live tests**.
   `modinfo` checks the on-disk module, not the loaded module's ABI; the service
   independently rejects a private endpoint whose ABI is not 3.
   Partial failure stops for inspection: no blind automatic rollback.

5. Separately and explicitly approve systemd daemon reload, udev rules reload
   and Joe's WirePlumber restart. The helper does none of them. Unplug/replug the
   C200 to replace old nodes/ACLs; audit every matching descendant and raw USB
   node using `udevadm info`, `stat`, and `getfacl` where available. Verify no
   ordinary user direct video access. Ensure `/dev/video42` is free before the
   first module load; inspect `modinfo` filename/vermagic and Secure Boot signing.
   The operator, not packaging, may then explicitly load:

   ```text
   modprobe camera_broker_video devices=1 video_nr=42 card_label="Camera Broker C200" exclusive_caps=0
   ```

   Audit virtual/misc ownership and ACLs after load. Never load an unverified
   module or force-unload any module. Boot wiring introduced in 0.1.0-4 retains a staged auto-load
   entry which becomes active only on explicit deployment. The service waits
   for the systemd-tagged virtual device after systemd-modules-load.

6. Manually start `camera-broker.service` (do not enable yet), verify dedicated
   UID/GID, journal, physical device selection, and complete the live acceptance
   plan. Keep legacy unit files and symlinks unchanged until this succeeds. If
   anything fails, use rollback below rather than attempting a live fix blindly.

7. **Only after replacement is functional and handoff is separately confirmed**,
   as the desktop user, disable the two recorded legacy units with `systemctl --user disable
   --now cameractrls-restore-on-stream.service cameractrlsd.service`. Verify their
   exact graphical-session links match the backed-up targets. Remove only the
   following reviewed, backed-up originals (not a recursive directory cleanup),
   then `systemctl --user daemon-reload`:

   ```text
   ~/.config/systemd/user/cameractrls-restore-on-stream.service
   ~/.config/systemd/user/cameractrlsd.service
   ~/.local/bin/cameractrls-restore-on-stream.py
   ~/.config/systemd/user/graphical-session.target.wants/cameractrls-restore-on-stream.service
   ~/.config/systemd/user/graphical-session.target.wants/cameractrlsd.service
   ```

   `disable` normally already removes the two links; do not remove unknown or
   changed links. Never delete the original preset. The helper deliberately does
   not make privileged writes/deletions in Joe's writable home. Service enablement
   is another explicit operator decision. Once the staged boot-loading file is
   activated and the service enabled, the module and broker start after reboot.
   A boot without the physical camera is supported by the broker's reconnect loop.

## Acceptance plan

First run in an isolated/test kernel environment; repeat applicable tests on the
actual C200 during the approved maintenance window. Static tests do not establish
any of these live claims:

1. Build current kernel DKMS source and run ABI/descriptor/token tests. Check
   module name, vermagic, ABI 3, one `/dev/video42`, exact card name, capture-only
   capabilities (no OUTPUT/OUTPUT_MPLANE/M2M) even with `exclusive_caps=0` and the
   private endpoint open. Reject public write/output operations, including from
   the broker owner. Check both formats, dimension/rate negotiation bounds, YUYV
   BT.709 limited-range metadata, variable JPEG bytesused, exact YUYV payload size,
   private write rejection and targeted ioctl submission. Exercise partial-copy
   faults, stale generations, full/rate-limited queues and zero-initialized buffers;
   require no kernel warnings/oops/leaks. Driver's V4L2 `QUERYCAP.driver`
   field has a 16-byte ABI limit; module identity should be checked with modinfo.
2. Verify physical capture **and metadata/media/raw USB** nodes have
   no ordinary-user access or ACL grants. Misc RPC endpoint is broker-only.
   Sound and HID nodes must retain their prior permissions and microphone/HID
   behavior; do not accept broad descendant lockdown as passing this test.
   Virtual device remains usable by an ordinary desktop client, including one
   not in `video`. Verify no preexisting descriptors bypass the new policy.
3. Confirm physical camera disappears from WirePlumber and virtual appears; custom
   top-level configuration must not defeat the fragment. No unrelated cameras
   or global video monitoring should be disabled.
4. With no stream readers, camera capture is stopped. Enumeration/control tools
   alone do not start it. Exercise 0→1→2→1→0 readers, MMAP/read paths, repeated
   start/stop, browser/portal clients, and close/crash handling. Inspect CPU,
   latency, frame pacing, memory and frame integrity under slow/multiple readers.
   Opt-in mixed-client plan: simultaneous MJPG 2560×1440/30, YUYV 640×480/15 and
   MJPG 1280×720/10 readers, requesting six buffers each. Verify negotiated values,
   payload sizes, independent stop/restart and no source duplication; inspect
   letterboxing on 4:3 output. Repeat CameraCtrls, native PipeWire/V4L2 and Discord.
   These are hardware acceptance steps, not default unit tests or claimed passes.
5. Enumerate scalar int/bool/menu controls. Set/get from two clients; check all
   observe shared values. Validate range errors, unsupported payload controls,
   hardware failures and the 3-second timeout without deadlock. Confirm actual
   physical readback. Test auto/manual transition ordering and volatile readback.
6. Explicit changes survive broker restart and last-reader close. Automatic
   observations never replace persisted manual settings. Test first-run preset,
   unplug/replug recovery, no-camera startup, corrupted state, broker crash,
   driver request cancellation and systemd stop completing within 8 seconds.
7. Exercise rollback and original service restoration before declaring handoff
   successful. Do not call this production-ready after unit tests alone.

## Rollback (operator-controlled; preserve originals)

Close all virtual/physical clients. As root stop and, if explicitly enabled,
disable `camera-broker.service`; verify it is inactive. Do not force module unload.
Run the installed helper with `--rollback`. It validates its root-only manifest
and backup hashes, restores original system-policy bytes/modes/ownership, and
removes **only exact allowlisted unchanged files it deployed where no original
existed**. It refuses unknown edits for manual merge. It retains the imported
preset, original preset, state, account, directories and all backups. Interrupted
activation can use the same rollback, but inspect the transaction first.

Manually remove only an enablement link you explicitly created for this service,
reload systemd and udev rules, and restart Joe's WirePlumber when approved.
Unplug/replug the C200 again so original permissions/ACLs are regenerated; verify
normal original access returns. Stop all clients before considering an ordinary
`modprobe -r camera_broker_video`; if busy, leave it loaded and investigate or
plan a reboot, never force unload. Package/DKMS removal is a separate approved
transaction and does not substitute for policy rollback.

If handoff removed legacy files, use `manifest.json` to map exact original paths
to `original-N` blobs, verify SHA-256, and restore the three regular files **as
Joe** with their recorded modes. Restore only the two recorded symlink targets,
then user daemon-reload and re-enable/restart only those units whose pre-handoff
states you recorded. Root may export reviewed backup copies for Joe but should
not blindly follow home symlinks or run manifest text as shell. The helper never
sources the manifest. If handoff was not done, originals are still present;
restart only the legacy units previously active. Never restore over a newer
preset or discard new broker state. Retain backups until rollback is verified.

## Non-deploying checks

From the repository root:

```sh
/usr/bin/bash -n packaging/PKGBUILD
/usr/bin/bash -n packaging/dkms.conf
/usr/bin/python3 -B packaging/test_deploy.py
/usr/bin/systemd-analyze verify packaging/camera-broker.service
/usr/bin/udevadm verify --resolve-names=never packaging/72-camera-broker.rules
```

No install/activation/module/service command is part of these checks. The helper
tests cover plan-only behavior, backup hashes and symlink rejection, not a live
root transaction. `systemd-analyze verify` may note missing deployed artifacts
on an uninstalled machine. Keep command output bounded when collecting logs.
The udev syntax check disables name resolution so it also works before account
creation; the dedicated account exists in the current ABI 2 deployment.
At initial packaging review, the five helper tests, shell syntax, Python AST/TOML parse,
systemd verification and udev syntax-only verification passed. Ordinary udev
verification reported the expected unknown `camera-broker` account; runtime
ownership, ACLs and WirePlumber rule effects remain untested.
After the ABI 2/narrowed-rule update, all eight helper/packaging fixture tests
passed, including checks excluding sound/HID and covering current DKMS header
globs. Shell syntax, systemd verification and udev syntax-only verification were
rerun successfully. Fixture matching is not an actual udev event test and does
not apply rules. These were historical ABI 2 source checks; current deployment
state is recorded above and all ABI 3 hardware tests remain pending.

For this ABI 3 source update, 12 packaging tests and 10 offline real-camera-helper
tests passed, including native client snapshot/diagnostic counts, expected reader
counts, installed-module version rejection and preservation of the umask fix.
Shell syntax checks passed. No package was built or installed and no hardware
was accessed. The optional mixed-profile hardware plan above remains unexecuted;
the helper's default two-reader test is not a mixed-profile compatibility test.

## License

GPL-2.0-or-later. See `LICENSE`. The headers in `driver/upstream/` are GPL-2.0
from v4l2loopback and keep their own `COPYING`.
