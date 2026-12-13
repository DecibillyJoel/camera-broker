/* SPDX-License-Identifier: GPL-2.0-only WITH Linux-syscall-note */
#ifndef CAMERA_BROKER_H
#define CAMERA_BROKER_H

#include <linux/ioctl.h>
#include <linux/types.h>

#define CB_ABI_VERSION 4
#define CB_FRAME_WIDTH 2560
#define CB_FRAME_HEIGHT 1440
#define CB_FRAME_FPS 30
#define CB_FRAME_STRIDE (CB_FRAME_WIDTH * 2)
#define CB_FRAME_BYTES (CB_FRAME_STRIDE * CB_FRAME_HEIGHT)
#define CB_MAX_MENU 32
#define CB_NAME_SIZE 32
#define CB_OP_GET 1
#define CB_OP_SET 2

#define CB_MAX_CLIENTS 16
#define CB_MIN_WIDTH 160
#define CB_MIN_HEIGHT 120
#define CB_MAX_BUFFERS 32
#define CB_CLIENT_MEMORY_LIMIT (256ULL * 1024 * 1024)
#define CB_TOTAL_MEMORY_LIMIT (512ULL * 1024 * 1024)
/* Safe capacity bound, not the actual compressed frame size. */
#define CB_MJPEG_CAPACITY(w, h) ((w) * (h) * 3U + 65536U)

/* Active capture clients only. id never reuses a live opener; generation changes
 * on each stream start so stale pipeline work cannot enter a restarted queue.
 * Frame interval is numerator/denominator seconds, normalized to 1..30 FPS.
 * YUYV and MJPG only; even dimensions within the above/baseline bounds.
 */
struct cb_client {
	__u64 id;
	__u64 generation;
	__u32 pixel_format;
	__u32 width;
	__u32 height;
	__u32 interval_numerator;
	__u32 interval_denominator;
	__u32 sizeimage;
};

struct cb_clients {
	__u32 count;
	__u32 reserved;
	struct cb_client clients[CB_MAX_CLIENTS];
};

/* Private SUBMIT copies the complete payload before publishing one client's
 * queued buffer. No queue => EAGAIN; gone/stopped/generation mismatch => ESTALE.
 * Timestamp is host CLOCK_MONOTONIC ns, shared across variants of a source frame.
 * Driver enforces per-client frame-rate limits without duplicating source frames.
 * data is an aligned userspace address encoded as u64, never a kernel pointer.
 */
struct cb_frame {
	__u64 id;
	__u64 generation;
	__u64 timestamp_ns;
	__aligned_u64 data;
	__u32 bytesused;
	__u32 reserved;
};

/* ABI v4: ioctl SUBMIT targets independent vb2 client queues. write() is not a
 * frame transport. YUYV is packed, width*2 stride, BT.709 limited, square pixels.
 * MJPG is one JPEG per buffer; bytesused is variable and bounded by sizeimage.
 * Poll readable refers only to control requests; frame submission must not take
 * the control-RPC locks. CLIENTS is a bounded atomic active-client snapshot.
 * The public V4L2 node is capture-only; its write/output operations are denied.
 *
 * Scalar V4L2 INTEGER, BOOLEAN and MENU controls only.
 * Reserved fields must be zero. Menu indexes absent from menu_mask are invalid.
 * Only the exclusive owner of /dev/camera-broker-control may use these ioctls.
 */
struct cb_control {
	__u32 id;
	__u32 type;
	__s32 minimum;
	__s32 maximum;
	__s32 step;
	__s32 default_value;
	__u32 flags;
	__u32 menu_mask;
	char name[CB_NAME_SIZE];
	char menus[CB_MAX_MENU][CB_NAME_SIZE];
};

/* client identifies the open capture file that requested a SET, and is zero for
 * a GET or an internal write. CB_REQ_WRITER_ARMED means that writer has not
 * streamed yet: a capture application resets every control to its default before
 * its first frame, so such a write is a reset and not a user choice.
 */
struct cb_request {
	__u64 sequence;
	__u32 operation;
	__u32 id;
	__s32 value;
	__u32 client;
	__u32 flags;
};

#define CB_REQ_WRITER_ARMED 0x1

struct cb_reply {
	__u64 sequence;
	__s32 status; /* 0 or negative errno */
	__s32 value;  /* actual hardware value */
	__u32 flags; /* current physical V4L2 flags, informational in ABI v1 */
	__u32 reserved;
};

#define CB_IOC_VERSION _IOR('B', 0x40, __u32)
#define CB_IOC_REGISTER _IOW('B', 0x41, struct cb_control)
#define CB_IOC_NEXT _IOR('B', 0x42, struct cb_request)
#define CB_IOC_REPLY _IOW('B', 0x43, struct cb_reply)
#define CB_IOC_READERS _IOR('B', 0x44, __u32)
#define CB_IOC_CLIENTS _IOR('B', 0x45, struct cb_clients)
#define CB_IOC_SUBMIT _IOW('B', 0x46, struct cb_frame)

#endif