# Upstream provenance

- Project: https://github.com/v4l2loopback/v4l2loopback
- Release: v0.15.3 (annotated tag object
  `26bee511773e40e2cf710445ff92951e30325b2b`)
- Pinned source commit: `a7e4a4dea36187ad3550c797d647bcc50faced42`
- Download base:
  `https://raw.githubusercontent.com/v4l2loopback/v4l2loopback/a7e4a4dea36187ad3550c797d647bcc50faced42/`
- Unmodified downloads: `upstream/v4l2loopback.c`, `upstream/v4l2loopback.h`,
  `upstream/v4l2loopback_formats.h`, `upstream/COPYING`.
- License: upstream source states GPL version 2 or later; full GPL v2 text
  retained in `upstream/COPYING`. The historical ring-based derivative has been replaced by a compact ABI3
  videobuf2 implementation. Original sources/notices remain in upstream/.
  The new driver and broker helpers are GPL-2.0-or-later.
- Shared UAPI license remains as declared by `../include/camera_broker.h`;
  that file is not owned or modified by this driver work.

SHA-256 of the unmodified downloads:

```
8177f97513213526df2cf6184d8ff986c675afb514d4e68a404010521b880643  COPYING
cd23bf27b22d75833e1ae51b4f0088c1f7384306b473792d617e86d313a6570b  v4l2loopback.c
8f07396a5432b191ed094b421dc756849ea0468a44b4ea6cef0afa9acd77e055  v4l2loopback.h
cdabbb0c28f577590f6bba2eb2bb3d6fdb32b70fbc3e2b42abadf48b9cbc31d7  v4l2loopback_formats.h
```

ABI3 intentionally replaces the old shared-ring transport, rather than patching
reader cursors. `camera_broker_video.c` now implements independent vb2 queues and
V4L2 file handles; `broker_memory.h` wraps the kernel's vb2_vmalloc allocator with
frame-byte accounting and standard vb2 VMA lifetime references. `broker_rpc.h`
retains the scalar RPC/menu/default/cache logic and adapts CLIENTS/SUBMIT.

`upstream-changes.patch` is a mechanical unified diff from the pinned original
`upstream/v4l2loopback.c` to the replacement `camera_broker_video.c`. It records
the full engine replacement, not a claim that ABI3 still uses upstream's ring.
Broker helper headers are separate local sources. No vendored upstream file was
modified. Build dependencies are the installed kernel V4L2/videobuf2 APIs, not
the vendored loopback headers. See README.md for lock/lifetime design and tests.
