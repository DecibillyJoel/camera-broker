# Camera Broker ABI3 vb2 driver

This is a capture-only virtual node and exclusive private control endpoint.
The physical camera profile is not programmed by the driver: the broker keeps
its source at 2560x1440/30 and supplies per-client converted variants.

## Per-client interface

Each open gets its own `v4l2_fh`, `vb2_queue`, format, frame interval, sequence,
queued buffers and read state. Defaults are 2560x1440 YUYV at 1/30 second.
YUYV and MJPG are supported at even dimensions 160x120 through 2560x1440;
TRY_FMT clamps/rounds down and substitutes YUYV for unsupported formats.
ENUM_FRAMESIZES reports a fixed discrete list, from 160x120 up to 2560x1440.
Chromium ignores continuous and stepwise sizes, so the list must be discrete.
TRY_FMT and S_FMT still accept every other even size in the range.
YUYV is packed width*2, BT.709 limited range. MJPG is one variable-length JPEG
per buffer, with capacity `width*height*3+65536`. JPEG contents are opaque to
the kernel; valid encoding and conversion are the broker's responsibility.

Frame intervals are continuous 1..30 FPS, rational values preserved/reduced.
Every listed discrete size gets the same interval range.
Zero intervals select 1/30. S_FMT and S_PARM return EBUSY after allocation or
while streaming. Control metadata, values, menu validation, RPC and events are
shared across clients; frame configuration never reconfigures physical hardware.

Only MMAP and read are advertised. USERPTR, DMABUF import/export, output and
public/private write transports are unsupported. Standard vb2 handles
REQBUFS/QUERYBUF/PREPARE_BUF/QBUF/DQBUF/STREAMON/STREAMOFF, blocking/nonblocking
waits and poll readiness. Six requested buffers are granted when memory permits;
1..32 is the count range and larger requests clamp to 32. No CREATE_BUFS or
orphan-buffer capability is advertised. Unmap before REQBUFS resizing/freeing.
A dequeued buffer remains unchanged until that client queues it again; a slow
client cannot hold up or overwrite another client's buffers.

A nonzero read or POLLIN/POLLRDNORM poll on an unallocated fd starts standard
vb2 read-mode. POLLPRI-only controls monitoring does **not** start capture.
Read-mode and explicit queue ioctls do not mix: standard vb2 returns EBUSY for
STREAMOFF/REQBUFS/QBUF/DQBUF while read-mode is active. Stop a blocking read
with a non-restarting signal, then close/reopen to change mode. Closing an fd in
another thread does not cancel an in-flight syscall: its VFS file reference
remains until the call returns. Blocking MMAP DQBUF is interruptible and is
cancelled by STREAMOFF from another thread (EINVAL). No custom wait queue or
nonstandard read cancellation is substituted for vb2.

## ABI3 producer

`../include/camera_broker.h` is the frozen shared ABI. CLIENTS takes an atomic,
bounded active-client snapshot containing stable opener id, stream generation,
format, dimensions, interval and capacity. READERS is the active count. Each
stream start changes generation and resets sequence/pacing; closed/stopped or
old-generation SUBMIT returns ESTALE. No queued buffer, duplicate/out-of-order
timestamp, early frame or concurrent same-client submission returns EAGAIN.
Invalid reserved/timestamp fields return EINVAL, invalid payload length EMSGSIZE,
usercopy faults EFAULT, and allocation failure ENOMEM.

Source timestamps must be positive host CLOCK_MONOTONIC nanoseconds, not future
timestamps. The same source timestamp is used across variants. Cadence deadlines
advance by requested interval, not by last arrival time: a half-source-tick
(16.67ms) tolerance avoids halving 30 FPS due to timestamp rounding/jitter.
Missed slots are skipped; never duplicate a source frame or manufacture frames.

Each SUBMIT first copies the complete payload to a private staging allocation,
then revalidates identity/generation/pacing/availability before publishing one
queued buffer. Faulted/stale copies cannot alter public data, sequence or timing.
No failure is returned after publication. Short JPEG tails are zeroed. SUBMIT
uses no RPC/handler lock and never waits for a client to requeue a buffer.

Producer disconnect resolves pending control RPC with ENOTCONN but does not
cancel capture queues. Existing completed frames retain their ownership/data;
no new frames appear during disconnect. Blocking readers remain interruptible.
A newly connected producer snapshots and resumes active queues with the same
generations. Applications can STREAMOFF or close rather than waiting to resume.

## Locking and lifetime

- Queue/format ioctls, read and poll take **only that fd's** `q_lock`; vb2 drops
  it during blocking dequeue/read waits. 6.18 uses wait_prepare/wait_finish;
  7.2 uses the core's queue-lock wait handling. Shared control ioctls are outside
  this lock and use the V4L2 handler mutex.
- Lock classification uses the exported `v4l2_translate_cmd` helper, so compat
  and time32 queue/format requests take the same lock. The original request is
  passed to `video_ioctl2` for argument conversion. Standard compat dispatch is
  owned by V4L2 core; no driver compat callback is installed on the public node.
  Unknown/private public requests must return ENOTTY, not recurse into the core.
- `publish_lock` serializes that client's pending list, completion and stop.
  Lock order: q_lock -> publish_lock -> registry_lock. CLIENTS holds only the
  registry lock while copying descriptors to a local snapshot, not usercopy.
- SUBMIT lookup obtains a client kref under registry_lock and drops it before
  client work. `submit_lock` is try-only, bounding in-flight staging to one per
  opener. Usercopy holds neither q_lock nor publish_lock: a userfaultfd-stalled
  producer does not prevent STREAMOFF/close or another client's submission.
- Stop returns every driver-owned buffer with VB2_BUF_STATE_ERROR; final release
  removes the opener before releasing the queue. A concurrent staged submission
  retains the small client object but cannot publish after stop/removal.
- `broker_memory.h` is a thin wrapper over vb2_vmalloc allocations and standard
  vb2_common_vm_ops references. Independent allocation/account references and
  a module reference last until final VMA release (including forked mappings).
  No VMA callback dereferences a destroyed queue/fh.

## Bounded resources

At most 16 openers, 32 buffers per opener. Page-aligned frame allocations plus
one largest-plane staging reservation per account are bounded by 256 MiB/client
and 512 MiB total. Accounting is mutex-protected, rollback-safe, and not released
merely on close/REQBUFS when mappings still reference pages. The staging reserve
is retained until the final account reference dies; this is conservative across
format changes. It prevents allocating queues that cannot stage their next frame.

At maximum resolution 32 YUYV buffers fit a client limit; maximum-size MJPG
requests may be reduced by vb2 to fit the byte budget. Six of either format fit
without competing allocations. If other clients exhaust the global budget,
vb2 can grant fewer buffers or return ENOMEM. No buffers are preallocated on open.
Small queue/control metadata allocations are separate from the frame-byte budget.
At most 256 distinct scalar controls may be registered (ENOSPC thereafter);
identical re-registration remains allowed across producer reconnects.

Module parameters `devices=1 card_label=... exclusive_caps=0` remain accepted.
`video_nr` defaults to `-1`, so the kernel picks the device number and the udev
rule supplies the fixed name `/dev/camera-broker`. Only one device is supported.
Capture capabilities are always fixed;
exclusive_caps does not turn this into an output node. max_buffers is accepted
for old configurations but does not lower the ABI3 32-buffer ceiling.

## Build and offline tests (no privileges, no device access)

Installed kernel headers need CONFIG_VIDEO_DEV, CONFIG_VIDEOBUF2_V4L2 and
CONFIG_VIDEOBUF2_VMALLOC. Both installed signatures use v4l2_fh_add/del(fh,file).
Build in separate output directories (clean stale in-tree objects first if kbuild
reports the source tree is not clean):

```sh
make -C driver KDIR=/usr/lib/modules/7.2.5-1-cachyos/build LLVM=1 W=1 MO=build-7.2.5
make -C driver KDIR=/usr/lib/modules/6.18.50-1-cachyos-lts/build LLVM= W=1 MO=build-6.18.50
make -C driver test
```

`make test` runs ABI3 layout/ioctl checks, production descriptor/menu/cache tests,
actual format/submit checks and ownership/lifetime guards, then **compiles only**
the opt-in live binaries. Old ring-token/epoch/alias tests were removed because
that engine no longer exists. Offline tests are not kernel race or VMA tests.
The dispatch regression compiles the production dispatch functions with mocked
kernel translation/locking to check native, i386 time32/time64 and format request
classification, preservation of the original wire command, interrupted locking,
and control/event requests outside the queue lock. It does not test kernel
compat argument marshaling. Native and `-m32` live harnesses were subsequently
run successfully during the separately approved temporary host test on 7.2.5.
Run each RPC harness against a fresh module since it registers synthetic controls.

## Opt-in synthetic live tests

Prefer an isolated machine. Authorized temporary host runs passed native/i386
synthetic tests and automated real-C200 mixed-profile tests; desktop-application
tests remain pending. Require the new module already loaded and real broker
service stopped. These programs never load a module or
open a physical camera. The stream test checks virtual QUERYCAP identity first:

```sh
driver/tests/live_stream --explicit-live-test /dev/camera-broker /dev/camera-broker-control
driver/tests/live_rpc --explicit-live-test /dev/camera-broker
```

The stream suite has a 30-second watchdog and timed thread joins. It exercises:
unknown public/private ioctl rejection (including when built as a compat client);
independent YUYV640x480@30 and MJPG320x240@10 queues; exactly six buffers;
STREAMON before QBUF; stable held frames; full-client isolation; length/sequence;
duplicate/early timestamp rejection; partial usercopy faults without publication;
stale generations; mapped-close lifetime; EBUSY mapped REQBUFS; rational/clamped
intervals and sizes; unsupported memory types; POLLPRI vs POLLIN/read initiation;
blocking DQBUF cancelled by STREAMOFF; producer restart with a blocked reader;
read cancellation by signal concurrent with close; per-client/global allocation
and opener limits; and post-release allocation recovery. JPEG transport tests use
opaque synthetic bytes, not a decoder test. Run a separate authorized
v4l2-compliance/race/KASAN/lockdep campaign before deployment; none was run here.
