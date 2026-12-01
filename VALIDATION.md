# Development validation — 2026-09-13

This records development checks, not approval for live installation.

## Immediate first-frame settings replay — 2026-09-13

After confirming camera-broker 0.2.0-2 "works perfectly", the user requested
removing the fixed one-second startup wait. Source target: camera-broker 0.2.0-3.
Replay now begins immediately after the first valid source frame, retaining the
stop check, hardware lock, full forced replay and post-replay timestamp cutoff.
The three-second first-frame timeout and 200 ms client polling are unchanged.
Driver, libcamera, permissions and configuration are unchanged.

The removed interval was a conservative firmware precaution, not a measured
requirement. User testing must confirm that controls do not reset after this
earlier replay. User acceptance of 0.2.0-3 is pending. No automated
tests or agent-driven camera streams are run for this change.

### Deployment result

Built with makepkg --nocheck, exit code 0. A single read-only pre-deployment
review verified the localized stop-check/wait change, unchanged delivery gate
and timestamp cutoff, Python syntax without executing broker code, and packaged
files matching the workspace. Package contents differ from 0.2.0-2 only in
pipeline.py, README.md, VALIDATION.md and package metadata; paths, modes, driver
source and staged configuration are unchanged.

The user approved the exact inline privileged script. The runner completed with
exit code 0 and empty stderr; both package checksums passed. Pacman reported
camera-broker 0.2.0-3 and the restarted service was active. Normal transaction
hooks rebuilt the unchanged DKMS driver for both installed kernels, regenerated
initramfs/bootloader artifacts and created root Snapper snapshots 681 and 682.
Rollback package and saved-settings backup:
`/var/lib/camera-broker-first-frame-upgrade.ehEaTr`.
Approval/execution evidence:
`~/.local/state/cline-elevated/requests/20260913-155147-camera-broker-first-frame-i5k3_372`.
Package SHA-256:
`8656704f70479e8a45077fe1cae5bbe12f6d279e16c8289b81c520a476de49d9`.

## Full startup settings replay — 2026-09-13

The user confirmed the libcamera broker extension works, then reported zoom,
pan and tilt reverting after idle/resume across applications while exposure
remains consistent. The user requested replay of all saved settings on camera
initialization, before any frames are sent to clients, rather than a PTZ-only fix.

Source target: camera-broker 0.2.0-2, unchanged ABI3/driver 3.0.0 and unchanged
libcamera packages. Startup now forcibly writes saved applicable controls in
dependency order, with zoom before pan/tilt. The capture worker withholds frames
until a source frame arrives, a one-second firmware settling interval elapses,
and replay succeeds. Buffered samples timestamped before completion are dropped.
Restore and explicit client writes use the existing hardware lock; replay does
not overwrite saved targets with observations. Read-only/inactive/auto-managed
manual controls are excluded as before. Replay failure leaves delivery closed.

The UVC source caches GET values for controls without AUTO_UPDATE and sends
SET_CUR for explicit writes even if the value equals its cache. This explains
why comparison-only enforcement can miss a firmware PTZ reset; it is a source-
based diagnosis, not a hardware trace. The user subsequently confirmed this fix
"works perfectly".
No automated tests or agent-driven camera streams are run for this change.

### Deployment result

The user approved the saved Kate installation script. The privileged runner
completed with exit code 0 and empty stderr; pacman reported camera-broker
0.2.0-2 and systemd reported the restarted service active. The package changes
only memory.py, service.py, pipeline.py and the two packaged documentation files;
installed paths, permissions, configuration and driver source are unchanged.
Read-only pre-deployment inspection included Python syntax parsing without
executing it and comparison of packaged source to the development files.

Pacman's existing hooks removed/rebuilt DKMS registrations for both installed
kernels, regenerated initramfs images and ran bootloader/signing integration.
Root Snapper snapshots 679 and 680 were created by existing transaction hooks.
Rollback package and settings backup:
`/var/lib/camera-broker-settings-upgrade.dAwBVS`.
Approval/execution evidence:
`~/.local/state/cline-elevated/requests/20260913-154449-camera-broker-settings`.
Package SHA-256:
`8631df2ce9c07c486dafce86bbdd69d35fdad483d4223e13d677a3c76f834df6`.

The user confirmed 0.2.0-2 works perfectly after deployment, then requested
faster initialization. This release includes the one-second startup interval;
the follow-up removal is recorded above.
The old development tests/diagnostic callers of Pipeline.start() have not been
updated or run under the user-only testing restriction; direct callers now need
to provide the initialization callback. The production service does so.

## Current ABI 3 development and deployment state

**Latest state:** the user approved permanent ABI 3 installation before desktop
application acceptance. Package `0.2.0-1` and loaded driver `3.0.0` are active;
DKMS is installed on both kernels, the broker is enabled at boot, and the two
legacy preset units are disabled/inactive with files retained. Settings and
policies are unchanged. See the permanent-install record below. Earlier
paragraphs in this section describe the temporary-test/pre-install state.

Source/package target: **0.2.0-1, ABI 3**. The driver replaces the deprecated
shared ring with independent vb2 client queues. **ABI 3 synthetic kernel tests
and automated C200 tests passed on the approved host; desktop-application validation is pending.
No ABI 3 live-readiness claim is made.** The later approved temporary module
test is recorded below; no ABI 3 package has been built or installed.

The user-reported current deployment is **ABI 2, installed 0.1.0-5**, with the
broker active but **not enabled**. Native PipeWire plus V4L2 passed on ABI 2;
the user confirmed Discord works. CameraCtrls preview failed because it needs
six buffers. That motivates testing per-request vb2 allocations, not adding a
global `max_buffers=6` module option. All application results must be repeated
against ABI 3.

Permissions are activated. CPU affinity is unchanged. The old preset services
are paused, still enabled, and their files/links remain. The original preset
and old root-only `/var/lib/camera-broker-deployment` manifest are retained;
the manifest was not read during this update. Do not replay fresh-deployment
staging/activation over it or delete it to bypass safeguards. ABI 3 migration,
hardware testing and service enablement require separate operator approval.
Existing boot wiring and exact device permission templates are unchanged.
The source-only `ensure_directory` umask fix is preserved: newly created config
parents are 0755 while existing directories and private backup/state modes are
not changed.

### ABI 3 acceptance still required

- Each client independently negotiates MJPG/YUYV, even dimensions from 160×120
  through 2560×1440 and 1–30 FPS. Requested FPS is a cap, not a promise: source
  frames are not duplicated. Physical capture remains 2560×1440 MJPEG/30 requested.
- Scaling must preserve aspect ratio using letterboxing. Validate JPEG content,
  YUYV BT.709 limited-range bytes/stride and output appearance on real consumers.
- Verify 16-client, 32-buffer/client, 256 MiB/client and 512 MiB total driver-buffer
  limits, allocation failures, mmap lifetime/accounting and cross-client isolation.
  Broker conversion/source memory is additional, outside those driver caps.
- Kernel controls remain shared across clients, not per-client settings. Retest
  forwarding, persistence, stream-start restoration, failures and reconnects.
- Opt-in mixed format/size/rate hardware plan: simultaneous MJPG 2560×1440/30,
  YUYV 640×480/15 and MJPG 1280×720/10, six requested buffers per client. Verify
  negotiated profiles, timestamps, rate caps/no duplication, independent close,
  restart generations and slow-reader isolation; repeat native PipeWire, V4L2,
  Discord and CameraCtrls preview. This plan is not run by unit tests.
- The opt-in `tests/real_camera_check.py --diagnose` path retains direct-camera
  and production-conversion comparisons. Its ABI 3 conversion diagnostic uses
  `Pipeline(config, endpoint)`, one native YUYV `Client` snapshot and a validating
  discard endpoint. It reports actual submitted/converted/dropped counts and
  explicitly does **not** test kernel queues, transport or rate enforcement.
  Reader logs must contain the requested frame count; payloads are discarded.

### Executed offline checks for this packaging/helper update

- 12 `packaging/test_deploy.py` tests passed (including ABI 3 source/version
  fixtures, old installed-module rejection, unchanged boot/permissions policy
  and the already-present config-parent umask regression).
- 10 `tests/test_real_camera_check.py` tests passed. Pipeline/physical-camera
  objects are mocked for the conversion diagnostic; a temporary native C probe
  checks host V4L2 structure layout without opening devices.
- PKGBUILD and dkms.conf shell syntax checks passed.

These counts cover only the packaging/helper tests owned by this update, not
the concurrently developing driver, IPC, lifecycle or pipeline test suites.
No hardware or privileged tests, package build/install or live reload occurred.

### ABI 3 driver review follow-up — offline results

The review found two public 32-bit dispatch defects in development ABI 3:
queue/format commands could bypass the per-client queue lock before the core
translated their structure sizes, and a driver compat callback pointed back to
the core dispatcher, recursively handling unknown/private commands. The source
now classifies `v4l2_translate_cmd(cmd)` while preserving the original command
for `video_ioctl2`, and leaves public compat dispatch to V4L2 core. The helper is
exported by both installed kernel header trees; both module links succeeded.

Executed after these fixes:

- 106 Python application tests and 12 packaging tests passed.
- Driver `make test` passed: native ABI layout, descriptor validation, production
  format/submit/accounting and mocked compat-dispatch checks, scalar-control
  commit semantics and sparse-menu configuration checks.
- The new recursion guard failed against the pre-fix source. The dispatch
  regression covers native and i386 format/buffer command sizes (time32/time64),
  original wire-command preservation, interrupted locking, and controls/events
  outside the queue lock. Translation and mutexes are mocked: this is not live
  evidence of correct kernel compat marshaling or concurrency.
- Warning-enabled module builds completed without warnings for
  `7.2.5-1-cachyos` (LLVM) and `6.18.50-1-cachyos-lts` (GCC).
- 32-bit ABI layout executable passed. Native and 32-bit stream/RPC live-test
  binaries compiled with `-Wall -Wextra -Werror`, but were **not run on devices**.
  Their guards now check ABI 3 and the 15-character QUERYCAP driver name plus
  the broker bus identity; the previous full-name and ABI 2 assertions were
  stale. Unknown public/private ioctl rejection is included in the stream test;
  RPC tests have a 30-second process watchdog.
- Read-only inspection of upstream `vb2_poll` confirmed it registers the V4L2
  event wait queue and reports pending events; no additional poll rewrite was
  needed. Control-only polling does not initiate the core read-mode path.

Logs: `driver/abi3-offline-review.log`,
`driver/abi3-build-7.2.5-review.log`,
`driver/abi3-build-6.18.50-review.log`, and
`tests/abi3-all.log`.

No package was built/installed, module loaded/unloaded, camera opened, service
restarted or policy changed during this follow-up. Read-only checks still show
installed package `0.1.0-5`, service active with PID 274955 and disabled for boot.
The loaded historical module's version string is `0.15.3`, not the development
module's `3.0.0`; a sysfs version string alone is not an ABI handshake. A resumed
independent audit could not be collected because the teammate runtime no longer
contained its run; no completed second-audit sign-off is claimed.

At the end of the offline follow-up all live validation gates remained. The
subsequent approved synthetic test below supersedes that status only for the
specific kernel test cases it exercised.

### Approved ABI 3 synthetic host test — passed, installed setup restored

The user explicitly approved temporarily testing on this PC with camera
applications closed, then accepted the exact script through the privileged
review flow. The first authentication attempt timed out before execution
(request still staged, old PID unchanged). The same saved script was retried;
the completed request returned exit code **0**:

`~/.local/state/cline-elevated/requests/20260913-141241-abi3-synthetic-qrsa4lj_/`

Execution copied module and test binaries into a root-owned temporary directory
and verified their reviewed SHA-256 hashes before stopping the old service.
The current kernel was `7.2.5-1-cachyos`; the ABI 3 module SHA-256 was
`213166b6b59036434dfdb5bd5ca0e4fa6237a90347ffe5be8bf12dd04838e637`.
Each test used a fresh module. Test programs ran as `camera-broker` in transient
systemd units with a closed device policy permitting only the virtual camera
and private control endpoint (plus systemd's standard pseudo-devices), no
capabilities, a 40-second runtime bound, and a 30-second process watchdog.
Synthetic payloads were generated; no physical camera was opened by the tests.

All four binaries completed successfully:

| Test | Architecture | Runtime | Result |
| --- | --- | --- | --- |
| `live_stream` | native x86-64 | 214 ms | passed |
| `live_stream32` | i386 compat | 219 ms | passed |
| `live_rpc` | native x86-64 | 3.081 s | passed |
| `live_rpc32` | i386 compat | 3.092 s | passed |

Streaming assertions cover independent YUYV/MJPG queues with six buffers each,
format/rational-rate negotiation, stable held data, full-client isolation,
timestamps, faulted submissions, stale generations, blocking cancellation,
producer reconnection, POLLPRI versus read initiation, mapped-close lifetime,
per-client/global allocation limits, opener limits and allocation recovery.
Unknown public/private ioctl rejection passed for native and compat clients.
RPC assertions cover scalar get/set, identical-value SET errors, hardware error
propagation, timeout, stale replies, disconnect and reconnection. Expected
negative errno results in stderr are test assertions, not test failures.
The default i386 libc ABI was tested live; this does not separately establish
time64 compat behavior, prolonged race safety, KASAN or lockdep coverage.

The privileged kernel-journal check reported **no entries** during the test
window, so no new warning/oops was observed. This does not clear previous
out-of-tree/unsigned module taint or prove absence of every kernel defect.
The installed module snapshot was restored with its original two-buffer setting;
the service returned to active/running, PID 282689, still disabled for boot.
No test units remained loaded. Temporary artifacts were removed. Installed
package, permissions, boot policy, audio configuration, presets and legacy
service files were not changed. No forced module unload was attempted.

Next validation remains the real C200 through the ABI 3 service: simultaneous
mixed profiles, image geometry, actual frame rates, shared physical controls,
settings persistence and CameraCtrls/Discord/native PipeWire compatibility.
The installed ABI 2 system is still in use; these synthetic successes do not
resolve its two-buffer CameraCtrls preview limitation until the upgrade is
separately tested and deployed.

### Approved ABI 3 real C200 test — passed, installed setup restored

After 108 offline Python tests passed (including new mixed-reader parser/bounds
and orchestration checks), the user accepted the exact temporary hardware-test
script. Request completed with exit **0**:

`~/.local/state/cline-elevated/requests/20260913-142028-abi3-real-dl148_cz/`

The reviewed source and module were copied and hash-checked before stopping the
installed service. No package, policy, boot or audio changes were made. The test
ran as `camera-broker` in a transient systemd unit limited to physical video0,
virtual video42 and the private control endpoint, with no capabilities and a
separate writable test directory. It used the installed initial preset with an
isolated settings file, not the installed persistent state. Video payloads were
discarded and were not saved or transmitted.

`tests/mixed_reader.c` is the new opt-in consumer.
It checks broker identity before changing formats, requests six MMAP buffers,
verifies negotiated dimensions/rates, sequence/timestamps and payload sizes,
checks JPEG SOF dimensions and framing, and checks black bars inside the 640×480
YUYV letterbox. It computes frame differences in memory, emitting only metadata.
JPEG header checking is not a full decoder or visual image-quality test.

| Concurrent profile | Requested FPS | Measured FPS | Frames | Buffers |
| --- | ---: | ---: | ---: | ---: |
| MJPG 2560×1440 | 30 | 25.723 | 90 | 6 |
| YUYV 640×480 | 15 | 14.943 | 90 | 6 |
| MJPG 1280×720 | 10 | 10.000 | 120 | 6 |

All three streams shared their first source timestamp and overlapped. The scaled
reader continued after both others closed. Every later payload differed from
the first in each stream. YUYV payloads were exactly 614400 bytes; native/scaled
JPEG payloads were variable-sized with correct header dimensions. Letterbox
checks passed, supporting correct aspect-ratio handling but not replacing a
human preview check. Requested 30 FPS remains a cap, not a sustained-rate claim.

Two concurrent full-resolution YUYV readers also passed with six requested
buffers: 60 frames at 25.652 FPS and 150 at 25.690 FPS. After broker restart, a
60-frame reader measured 25.742 FPS. On-demand start/last-reader stop, explicit
brightness forwarding and durable memory, restoration after broker restart,
and brightness enforcement after capture restart passed. Fifteen pre-test
writable controls plus physical format/rate were restored and verified; inactive
automatic white balance was excluded from the snapshot as designed.

The main test unit ran for 24.571 seconds, consumed 5.792 CPU seconds and peaked
at 90.9 MiB process memory (not a complete driver-buffer memory measurement).
The known absent exposure-menu default warning appeared in userspace; there
were no conversion errors or new kernel warnings/oops. Kernel output contained
only old-module restoration and unrelated firewall messages.

Automatic restoration reloaded installed module 0.15.3 with max_buffers=2 and
started the installed service (active/running, PID 283670, still boot-disabled).
Hashes of `/etc/camera-broker/initial-preset.ini`,
`/var/lib/camera-broker/settings.json`, `/etc/camera-broker/config.toml` and
`/etc/systemd/system/camera-broker.service` matched their pre-test values.
No permanent ABI 3 installation or legacy-service removal has occurred.

Root-owned reviewed sources and broker-owned metadata/snapshot remain at
`/run/camera-broker-abi3-real.RpG507` until reboot. Captured output in the request
directory above persists. No frame files were created. Remaining acceptance:
native CameraCtrls and Discord simultaneous previews, native PipeWire behavior,
human image-quality inspection, longer stress/hotplug testing and a separately
reviewed permanent deployment.

### Approved permanent ABI 3 installation — completed

The user requested permanent installation followed by their own desktop-app
test, and explicitly approved broker boot enablement plus disabling both legacy
preset units without deleting their files. Reviewed privileged request completed
with exit **0**:

`~/.local/state/cline-elevated/requests/20260913-142655-abi3-install-di5adxf9/`

Package was built locally without installation/dependency changes during build:

`dist/abi3-upgrade-qjv518b9/camera-broker-0.2.0-1-x86_64.pkg.tar.zst`

- Package SHA-256: `62b5b30b8874bb4594f6ba002b684edd17d98b4d07092a2a1fb12a1ca8baa6fa`.
- Source archive SHA-256: `f0d8aa3d1521c30c7c61316daa81f0fafe4d07e19ef01681c5b71b9ce1f3927f`;
  pinned in the build directory's PKGBUILD. All 16 inspected runtime/driver/ABI
  files byte-matched the source, Python matched the hardware-tested snapshot,
  and there was no package install hook or active policy payload.
- 108 Python tests plus 12 packaging tests passed before installation.
- Pacman upgraded only camera-broker, from `0.1.0-5` to `0.2.0-1`. Normal hooks
  rebuilt DKMS and initramfs for both kernels, updated bootloader artifacts and
  created Snapper snapshots 671/672. These hooks completed successfully.
- DKMS confirmed `camera-broker/0.2.0` installed on `7.2.5-1-cachyos` and
  `6.18.50-1-cachyos-lts`; both installed modules report version `3.0.0`.
- Before starting the service, the installed Python `BrokerEndpoint` performed
  the private ioctl handshake against the loaded driver and verified ABI 3 and
  zero capture readers. The service started successfully (PID 296490), reported
  the C200 ready and idle, and was enabled for boot.
- V4L2 controls/format enumeration succeeded both as broker user and Joe:
  brightness readback 50, YUYV and MJPG, stepwise 160×120 through 2560×1440.
  Joe still cannot read/write physical video0 or read the private endpoint.
- `pacman -Qkk camera-broker`: 49 files, zero altered. Hashes of all eight saved
  config/state/preset/systemd/module/udev/WirePlumber files stayed unchanged.
- No new matching camera-driver kernel warnings/oops were detected. The known
  userspace exposure-menu metadata warning remained. An unrelated existing
  fstab-generator message about mount point `Partition` was observed; it was
  not investigated or changed as part of this camera upgrade.

Root-owned rollback evidence is retained at
`/var/lib/camera-broker-abi3-upgrade.CIQpry`: old/new package snapshots, old running
kernel module, live-files tar archive, original hashes and pre-upgrade state.
The original `/var/lib/camera-broker-deployment` transaction was untouched.
Recovery must be coordinated with stopping clients/service and restoring a
matching package/module ABI; do not run the fresh deployment helper over it.

After install, Joe ran `systemctl --user disable --now` for
`cameractrls-restore-on-stream.service` and `cameractrlsd.service`. Both are
inactive/disabled. Only their normal enablement links were removed; the service
files and custom script remain. Pre-disable states, hashes and link targets are
recorded at
`dist/abi3-upgrade-qjv518b9/legacy-state-before.json`.

No application launcher wrapper, audio/CPU-affinity change, policy reload or
WirePlumber restart was introduced. Reboot behavior and simultaneous native
CameraCtrls/Discord previews remain for user acceptance. The immutable installed
package's docs reflect the pre-install build snapshot; this source validation
record adds the actual outcome without modifying package-managed files.

## Historical ABI 2 evidence (not ABI 3 validation)

Everything below records earlier development stages. State descriptions such as
“unloaded”, “not installed” or “rules have not been applied” refer to those runs,
not the current machine state above. Old fixed-format writes and shared-ring
limitations apply to ABI 2 only, not the ABI 3 transport contract.

### Final ABI 2 deployment preparation

The user accepts the achieved frame rate and requested leaving CPU affinity
unchanged. The later direct-port tests delivered 22.10 and 23.59 FPS averages;
the final 60 frames of the repeat reached 25.70 FPS. No further performance
tuning is planned. Native application behavior and deployment permissions still
need live confirmation before retiring the old preset units.

Release 0.1.0-4 adds staged boot module loading, tracked by deployment backup and
rollback, and orders the service after the systemd-tagged virtual device. Package
installation alone still does not activate policy, load the module or start it.

The approved installation of 0.1.0-4 installed dkms and the package but stopped
before backup/activation because DKMS adds KERNELRELEASE to its build command;
the outer driver Makefile then had no targets. Release 0.1.0-5 invokes Kbuild
directly and lets DKMS select the kernel's compiler (Clang for 7.2.5, GCC for
6.18.50 LTS). Both installed kernel header trees built the module successfully
using that invocation. Ten packaging tests pass. No policies were activated by
the failed attempt. Pacman's normal hooks rebuilt initramfs/boot entries and
created Snapper snapshots; those hooks completed successfully.

## Historical ABI 2 C200 diagnostic — warning-free functional pass

The run recorded at
`~/.local/state/cline-elevated/requests/20260913-125829-camera-broker-diagnostic/result/`
completed with exit code 0. The menu-fixed module hash was
`ec278206db68fe48d5acf7523624edfc60fa1e3eb5139fb776e17438470f1f41`.
No new kernel warning/error matched the test's journal check. The prior kernel
WARN/unsigned/out-of-tree taint remains until reboot; unloading cannot clear it.

Two readers, explicit brightness forwarding/persistence, broker restart,
brightness restoration after stream start, and demand-driven capture passed.
The temporary systemd test unit ran as joe, completed in 33.580 seconds, and its
cgroup was removed. Cleanup's redundant stop reported that the already-finished
unit was not loaded; subsequent checks confirmed no surviving test cgroup.
The shell tool timed out while waiting, but the approved runner continued and
recorded successful execution and cleanup. No privileged script was rerun.

Measured rates under the copied preset, at requested 2560×1440/30 FPS:

| Path | Samples | Delivered FPS |
| --- | --- | --- |
| Broker reader 1 | 60 | 14.08 |
| Broker reader 2 | 150 | 13.34 |
| Broker after restart | 60 | 13.39 |
| Direct physical MJPEG, no decoding or broker | 90 | 14.44 (last 60: 13.86) |
| Production conversion/appsink, kernel writes replaced by discard | 90 | 12.91 |

The conversion-only process used about 1.08 CPU seconds over 7.75 elapsed
seconds. These sequential measurements demonstrate low frame delivery upstream
of the virtual driver; they do not establish its cause or prove zero broker
overhead. Do not claim sustained 30 FPS. Payloads were discarded, never displayed,
saved or uploaded; visual image quality remains untested.

Post-cleanup read-only checks matched all 15 snapshot controls and the current
2560×1440 MJPEG/30 FPS profile, with USB capture idle. All seven audio/preset units
were active, private/public test nodes removed, and the module unloaded. Preset
file SHA-256 remained
`156c3ed4fe7b38e0651724bc0dee07b41c2219f5676d23c40fb893061b9c3b3b`.
No installation or permanent device-policy change was performed.

## Real-C200 functional run — completed, acceptance blockers remain

The approved run at
`~/.local/state/cline-elevated/requests/20260913-124750-camera-broker-real-no-audio-pause/result/`
completed control forwarding, explicit brightness persistence, two simultaneous
V4L2 readers, broker restart/settings restoration, and on-demand capture checks.
Frames were discarded, not viewed or saved. Delivery rates from the reader
timestamps were 14.00, 13.31 and 13.03 FPS, not the advertised 30 FPS.

Despite the helper's exit code 0, kernel menu-registration warnings occurred.
The wire menu step of 1 was incorrectly passed to v4l2_ctrl_new_custom, which
requires cfg.step=0 for menus. This is now fixed in source, built with W=1 and
covered by an actual-config-construction regression test and the warning-free
rerun above. The 0.1.0-2 package predates that fix; do not deploy it.

The test restored and verified its pre-test 1280×720 MJPEG/30 FPS profile before
restarting preset services. The restarted cameractrlsd then loaded Preset 1,
which specifies 2560×1440/30 FPS. Its startup log and source confirm this behavior;
a later read matched the preset, not the temporary rollback profile. Saved
controls matched. Normal audio stayed running during the successful functional
attempt; the broker module and temporary device nodes were removed.

Before that run, the separately authorized SIGTERM to the old camera-test
PipeWire process (PID 50207) made it exit normally and released the C200. The
normal systemd-managed PipeWire instance remained running.

At that stage, offline checks: 83 Python tests including diagnostic/cleanup helpers,
plus driver tests/build. Opt-in diagnostic additions compare direct MJPEG capture,
the unchanged production converter with discarded output, and full broker
delivery. Their live results are recorded above. Test cleanup now attempts remaining
processes after an individual stop failure and refuses hardware restoration
while a tracked child remains alive. A reviewed transient systemd test unit will
provide an external cgroup-wide kill deadline (used in the latest run).

## Approved live synthetic tests — passed

The final approved run completed with exit code 0 on `7.2.5-1-cachyos`.
It exercised the real module with synthetic frames and a fake control service:

- Two simultaneous MMAP readers; producer starts after readers; one reader
  stops/closes without disrupting the other; final reader count returns to zero.
- Capture-only capability masks, fixed profile/colorimetry, and public output denial.
- Wrong-sized writes and partial user-copy faults do not publish frames.
- Poll-before-read starts demand; control-only polling does not.
- Frame production runs concurrently with control requests.
- GET/SET and same-value SET forwarding, returned values, hardware errors,
  three-second timeout, stale reply rejection, disconnect and reconnect.
- Normal load/unload and cleanup of both temporary nodes.

The final test used module SHA-256:
`e6eac7147db6b11e1d02df0fb84c9d7a54c31e03f2d5f94fe3efaaf3059ae777`.
Captured evidence:
`~/.local/state/cline-elevated/requests/20260913-123254-camera-broker-control-fix/result/`.
No kernel warning/crash trace appeared in the captured final log. This is not
lockdep/KASAN coverage or a concurrent pixel-tearing stress test.

The second attempt passed streaming but exposed a real control cache bug:
V4L2's volatile-control handling skipped the successful SET cache commit.
The driver now marks successful explicit writes changed so the framework commits
the service's readback and emits the control event. Failed/time-out writes and
GET observations do not commit. The final live RPC test verifies the fix.

## First approved live synthetic attempt

The temporary module loaded successfully and was normally unloaded by cleanup.
The first reader's capability assertion stopped the test before frame streaming:
the test had not allowed V4L2_CAP_EXT_PIX_FORMAT, which V4L2 core adds after the
driver's callback. The test is corrected to allow that core-added bit while
still requiring capture/streaming/read support and forbidding output.
The corrected executable was subsequently rerun through reviewed scripts.

The unsigned-module load tainted the kernel; that flag persists until reboot.
No kernel crash/warning trace appeared in the captured log. Both temporary nodes
were removed and both existing preset services remained active. The physical
camera was not accessed. This was not a successful streaming/control test.

## Temporary real-C200 preparation and attempts

Two approved temporary real-camera attempts stopped before broker capture or
control changes. The first could not import package code because archive-created
parent directories inherited root-only permissions. The retry corrected that,
saved 15 controls plus the profile, then failed opening temporary device aliases:
`/run` is mounted `nodev`, so character-device aliases there are not usable.

The rollback helper also hit EBUSY while unnecessarily setting the unchanged
format. PipeWire retained physical capture buffers even while its video node was
suspended. Read-only comparison after cleanup confirmed **all 15 saved controls,
1280×720 MJPEG format, and 30 FPS exactly matched the pre-test snapshot**; USB
capture was idle. Both old preset services were active and the module unloaded.

The helper now skips unnecessary format/rate writes and attempts control rollback
even if profile restoration fails; five offline helper tests pass. A new test
must place device aliases on a device-enabled filesystem and explicitly resolve
PipeWire's physical-camera ownership. No PipeWire service changes are authorized
or performed by these attempts. The original preset and unit files are unchanged.

### Approved audio-pause attempt

A subsequent separately approved test paused PipeWire, its sockets, WirePlumber,
and both preset units. It stopped at the camera-owner preflight before module
load, camera snapshot, or broker launch. All seven previously active units were
restored. Evidence is in
`~/.local/state/cline-elevated/requests/20260913-124409-camera-broker-audio-pause/result/`.

The remaining holder was a separate joe-owned PipeWire PID 50207 launched in a
Konsole scope, not the managed pipewire.service. Its targeted configuration
environment identifies `~/.local/src/pipewire-video-converter-1.6.8` and
`camera-test.conf`. It retained a mapping of the physical camera even while
the managed audio stack was stopped. No signal was sent to that process;
terminating this separate test instance requires explicit approval.

## Historically implemented and checked (ABI 2)

- ABI 2: private endpoint accepts one packed 7,372,800-byte frame per write.
- Public V4L2 capabilities are capture-only, independent of caller identity.
- Frame profile: 2560×1440, YUYV, 30 FPS, BT.709 limited range, square pixels.
- In-process GStreamer appsink validates geometry, stride, offsets, colorimetry
  and byte count before calling the private endpoint.
- Explicit successful control writes are remembered; GET observations and
  automatic exposure/white-balance fluctuations are not saved as new settings.
- On-demand service lifecycle and reconnect/restore behavior have mock coverage.
- Filesystem-failure tests cover both pre-rename failure and post-rename
  durability uncertainty. The latter is reported as an uncertain outcome, not
  falsely described as a rolled-back write.
- Draft physical-camera permissions target video/media and raw USB, not the
  microphone's sound nodes or HID nodes. Rules have not been applied.

## Historical executed checks (ABI 2)

- 75 Python service, control, IPC and pipeline tests: passed.
- 8 packaging/helper safety tests: passed.
- Module build with `W=1` against `7.2.5-1-cachyos`: passed.
- Native C ABI, descriptor validation and capture-token helper tests: passed.
- Source regression checks for stream cancellation, private frame submission
  and metadata synchronization: passed. These do not exercise kernel races.
- Live stream and control test executables: passed in the final approved run.
- A synthetic 120-frame encode/decode/convert/appsink run delivered every full
  frame in approximately 1.81 seconds on this host. No physical capture or
  kernel writes were involved; this is not an end-to-end performance claim.

The interrupted driver edit initially failed compilation because its metadata
snapshot helper was missing. The helper is now implemented, publication and
snapshot locking are checked, and the module was rebuilt successfully.

## Historical remaining validation at ABI 2 test time

- Extended kernel concurrency, lockdep/KASAN, and broader fault injection.
  Basic synthetic frame/control tests and three load/unload cycles were exercised.
- Simultaneous real Discord, CameraCtrls and PipeWire readers.
- Full hardware-control coverage, stream-start firmware resets beyond brightness,
  USB reconnects, and suspend/resume. Brightness forwarding and restart restoration
  passed the functional C200 run above.
- Image appearance, tearing under concurrent consumption, latency, and CPU cost
  including the private endpoint's kernel copies.
- Effective device ACLs, WirePlumber discovery and microphone preservation.

ABI 2 shared writable capture mappings aliased a bounded frame ring. Metadata
coherence had been fixed, but per-reader pixel snapshots were not guaranteed.
This historical limitation is the design being replaced, not an ABI 3 claim.

## Historical machine state after temporary ABI 2 tests

At that earlier point the broker was not installed or loaded. Existing
CameraCtrls restoration services and the original preset were untouched.
See the current deployment state at the top; these temporary-test cleanup
results do not describe the later installed ABI 2 service.