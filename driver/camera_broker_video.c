// SPDX-License-Identifier: GPL-2.0-or-later
/* Camera Broker ABI3: independent capture queues, shared scalar controls. */
#include <linux/module.h>
#include <linux/version.h>
#include <linux/miscdevice.h>
#include <linux/kref.h>
#include <linux/gcd.h>
#include <linux/ktime.h>
#include <linux/vmalloc.h>
#include <linux/uaccess.h>
#include <media/v4l2-device.h>
#include <media/v4l2-ioctl.h>
#include <media/v4l2-ctrls.h>
#include <media/v4l2-event.h>
#include <media/videobuf2-v4l2.h>
#include <media/videobuf2-vmalloc.h>
#include <media/videobuf2-memops.h>
#include "camera_broker.h"

static int devices = 1, video_nr = -1, max_buffers = CB_MAX_BUFFERS;
static char *card_label = "Camera Broker";
static bool exclusive_caps;
module_param(devices, int, 0444);
module_param(video_nr, int, 0444);
module_param(card_label, charp, 0444);
module_param(exclusive_caps, bool, 0444);
module_param(max_buffers, int, 0444);
MODULE_PARM_DESC(max_buffers, "Compatibility option; ABI3 permits 1..32 subject to byte limits");

static bool cb_ready;
static struct v4l2_device cb_v4l2;
static struct video_device cb_video;
static struct v4l2_ctrl_handler cb_controls;

/* q_lock -> publish_lock -> registry_lock. Lookup takes a kref and drops
 * registry_lock before touching a client. Usercopy holds neither q_lock nor
 * publish_lock. Frame paths never acquire shared control/RPC locks. */
static DEFINE_MUTEX(cb_registry_lock);
static LIST_HEAD(cb_openers);
static u64 cb_next_id;
static unsigned int cb_opener_count;

#include "broker_memory.h"

struct cb_buffer {
	struct vb2_v4l2_buffer vb;
	struct list_head pending;
};

struct cb_capture {
	struct v4l2_fh fh;
	struct vb2_queue queue;
	struct mutex q_lock, publish_lock, submit_lock;
	struct kref ref;
	struct cb_account *account;
	struct list_head opener, pending;
	struct v4l2_pix_format format;
	struct v4l2_fract interval;
	struct cb_client published;
	u64 id, generation, last_timestamp, deadline;
	u32 sequence;
	bool active, streamed;
};

static struct cb_capture *cb_capture_file(struct file *file)
{
	return container_of(file_to_v4l2_fh(file), struct cb_capture, fh);
}

static void cb_capture_free(struct kref *ref)
{
	struct cb_capture *c = container_of(ref, struct cb_capture, ref);

	cb_account_put(c->account);
	kfree(c);
}

static struct cb_account *cb_queue_account(struct vb2_buffer *vb)
{
	struct cb_capture *c = vb2_get_drv_priv(vb->vb2_queue);

	return c->account;
}

static void cb_normalize_format(struct v4l2_pix_format *p)
{
	u32 w = clamp_t(u32, p->width, CB_MIN_WIDTH, CB_FRAME_WIDTH) & ~1U;
	u32 h = clamp_t(u32, p->height, CB_MIN_HEIGHT, CB_FRAME_HEIGHT) & ~1U;
	bool jpeg = p->pixelformat == V4L2_PIX_FMT_MJPEG;

	*p = (struct v4l2_pix_format) {
		.width = w, .height = h,
		.pixelformat = jpeg ? V4L2_PIX_FMT_MJPEG : V4L2_PIX_FMT_YUYV,
		.field = V4L2_FIELD_NONE,
		.bytesperline = jpeg ? 0 : w * 2,
		.sizeimage = jpeg ? CB_MJPEG_CAPACITY(w, h) : w * h * 2,
		.colorspace = jpeg ? V4L2_COLORSPACE_JPEG : V4L2_COLORSPACE_REC709,
		.ycbcr_enc = jpeg ? V4L2_YCBCR_ENC_601 : V4L2_YCBCR_ENC_709,
		.quantization = jpeg ? V4L2_QUANTIZATION_FULL_RANGE : V4L2_QUANTIZATION_LIM_RANGE,
		.xfer_func = jpeg ? V4L2_XFER_FUNC_SRGB : V4L2_XFER_FUNC_709,
	};
}

static int cb_queue_setup(struct vb2_queue *q, unsigned int *count,
		unsigned int *planes, unsigned int sizes[], struct device *devs[])
{
	struct cb_capture *c = vb2_get_drv_priv(q);

	if (*planes) {
		if (*planes != 1 || sizes[0] < c->format.sizeimage)
			return -EINVAL;
	} else {
		*planes = 1;
		sizes[0] = c->format.sizeimage;
	}
	*count = clamp_t(unsigned int, *count, 1, CB_MAX_BUFFERS);
	return 0;
}

static int cb_buffer_init(struct vb2_buffer *vb)
{
	struct cb_buffer *b = container_of(to_vb2_v4l2_buffer(vb), struct cb_buffer, vb);

	INIT_LIST_HEAD(&b->pending);
	return 0;
}

static int cb_buffer_prepare(struct vb2_buffer *vb)
{
	struct cb_capture *c = vb2_get_drv_priv(vb->vb2_queue);

	if (vb2_plane_size(vb, 0) < c->format.sizeimage)
		return -EINVAL;
	vb2_set_plane_payload(vb, 0, 0);
	return 0;
}

static void cb_buffer_queue(struct vb2_buffer *vb)
{
	struct cb_capture *c = vb2_get_drv_priv(vb->vb2_queue);
	struct cb_buffer *b = container_of(to_vb2_v4l2_buffer(vb), struct cb_buffer, vb);

	mutex_lock(&c->publish_lock);
	list_add_tail(&b->pending, &c->pending);
	mutex_unlock(&c->publish_lock);
}

static int cb_start_streaming(struct vb2_queue *q, unsigned int count)
{
	struct cb_capture *c = vb2_get_drv_priv(q);

	mutex_lock(&c->publish_lock);
	if (!++c->generation)
		++c->generation;
	c->last_timestamp = 0;
	c->deadline = 0;
	c->sequence = 0;
	mutex_lock(&cb_registry_lock);
	c->published = (struct cb_client) {
		.id = c->id, .generation = c->generation,
		.pixel_format = c->format.pixelformat,
		.width = c->format.width, .height = c->format.height,
		.interval_numerator = c->interval.numerator,
		.interval_denominator = c->interval.denominator,
		.sizeimage = c->format.sizeimage,
	};
	c->active = true;
	c->streamed = true;
	mutex_unlock(&cb_registry_lock);
	mutex_unlock(&c->publish_lock);
	return 0;
}

static void cb_stop_streaming(struct vb2_queue *q)
{
	struct cb_capture *c = vb2_get_drv_priv(q);
	struct cb_buffer *b, *tmp;

	mutex_lock(&c->publish_lock);
	mutex_lock(&cb_registry_lock);
	c->active = false;
	mutex_unlock(&cb_registry_lock);
	list_for_each_entry_safe(b, tmp, &c->pending, pending) {
		list_del_init(&b->pending);
		vb2_buffer_done(&b->vb.vb2_buf, VB2_BUF_STATE_ERROR);
	}
	mutex_unlock(&c->publish_lock);
}

static const struct vb2_ops cb_queue_ops = {
	.queue_setup = cb_queue_setup,
	.buf_init = cb_buffer_init,
	.buf_prepare = cb_buffer_prepare,
	.buf_queue = cb_buffer_queue,
	.start_streaming = cb_start_streaming,
	.stop_streaming = cb_stop_streaming,
#if LINUX_VERSION_CODE < KERNEL_VERSION(7, 0, 0)
	.wait_prepare = vb2_ops_wait_prepare,
	.wait_finish = vb2_ops_wait_finish,
#endif
};

static long cb_clients_snapshot(void __user *arg, bool count_only)
{
	struct cb_clients snapshot = {};
	struct cb_capture *c;

	mutex_lock(&cb_registry_lock);
	list_for_each_entry(c, &cb_openers, opener)
		if (c->active)
			snapshot.clients[snapshot.count++] = c->published;
	mutex_unlock(&cb_registry_lock);
	if (count_only)
		return copy_to_user(arg, &snapshot.count, sizeof(snapshot.count)) ? -EFAULT : 0;
	return copy_to_user(arg, &snapshot, sizeof(snapshot)) ? -EFAULT : 0;
}

static int cb_submit_check(struct cb_capture *c, const struct cb_frame *f)
{
	if (!c->active || c->generation != f->generation)
		return -ESTALE;
	if (!f->bytesused || f->bytesused > c->format.sizeimage ||
	    (c->format.pixelformat == V4L2_PIX_FMT_YUYV &&
	     f->bytesused != c->format.sizeimage))
		return -EMSGSIZE;
	/* Half a source tick of scheduling tolerance, not accumulated drift.
	 * Deadlines advance by cadence rather than by arrival time. */
	if (c->last_timestamp && (f->timestamp_ns <= c->last_timestamp ||
	    f->timestamp_ns + NSEC_PER_SEC / (CB_FRAME_FPS * 2) < c->deadline))
		return -EAGAIN;
	return list_empty(&c->pending) ? -EAGAIN : 0;
}

static long cb_submit(void __user *arg)
{
	struct cb_frame frame;
	struct cb_capture *c, *found = NULL;
	struct cb_buffer *b;
	void *staging;
	unsigned long bytes;
	u64 period;
	int ret;

	if (copy_from_user(&frame, arg, sizeof(frame)))
		return -EFAULT;
	if (frame.reserved || !frame.timestamp_ns || frame.timestamp_ns > ktime_get_ns())
		return -EINVAL;
	mutex_lock(&cb_registry_lock);
	list_for_each_entry(c, &cb_openers, opener)
		if (c->id == frame.id) {
			found = c;
			kref_get(&c->ref);
			break;
		}
	mutex_unlock(&cb_registry_lock);
	if (!found)
		return -ESTALE;
	c = found;
	ret = -EAGAIN;
	if (!mutex_trylock(&c->submit_lock))
		goto put;
	mutex_lock(&c->publish_lock);
	ret = cb_submit_check(c, &frame);
	mutex_unlock(&c->publish_lock);
	if (ret)
		goto unlock;
	bytes = PAGE_ALIGN(frame.bytesused);
	staging = vmalloc(bytes);
	if (!staging) {
		ret = -ENOMEM;
		goto unlock;
	}
	/* Faults change only private staging, never a queued/public buffer.
	 * close/STREAMOFF need not wait for a userfaultfd-stalled copy. */
	if (copy_from_user(staging, u64_to_user_ptr(frame.data), frame.bytesused)) {
		ret = -EFAULT;
		goto free;
	}
	mutex_lock(&c->publish_lock);
	ret = cb_submit_check(c, &frame);
	if (!ret) {
		b = list_first_entry(&c->pending, struct cb_buffer, pending);
		list_del_init(&b->pending);
		memcpy(vb2_plane_vaddr(&b->vb.vb2_buf, 0), staging, frame.bytesused);
		memset(vb2_plane_vaddr(&b->vb.vb2_buf, 0) + frame.bytesused, 0,
		       vb2_plane_size(&b->vb.vb2_buf, 0) - frame.bytesused);
		vb2_set_plane_payload(&b->vb.vb2_buf, 0, frame.bytesused);
		b->vb.vb2_buf.timestamp = frame.timestamp_ns;
		b->vb.sequence = c->sequence++;
		b->vb.field = V4L2_FIELD_NONE;
		period = DIV_ROUND_UP_ULL((u64)c->interval.numerator * NSEC_PER_SEC,
					 c->interval.denominator);
		if (!c->deadline)
			c->deadline = frame.timestamp_ns + period;
		else {
			c->deadline += period;
			if (c->deadline <= frame.timestamp_ns)
				c->deadline += (div64_u64(frame.timestamp_ns - c->deadline,
							 period) + 1) * period;
		}
		c->last_timestamp = frame.timestamp_ns;
		vb2_buffer_done(&b->vb.vb2_buf, VB2_BUF_STATE_DONE);
	}
	mutex_unlock(&c->publish_lock);
free:
	vfree(staging);
unlock:
	mutex_unlock(&c->submit_lock);
put:
	kref_put(&c->ref, cb_capture_free);
	return ret;
}

#include "broker_rpc.h"

static int cb_querycap(struct file *file, void *priv, struct v4l2_capability *cap)
{
	strscpy(cap->driver, "camera_broker_video", sizeof(cap->driver));
	strscpy(cap->card, card_label, sizeof(cap->card));
	strscpy(cap->bus_info, "platform:camera-broker", sizeof(cap->bus_info));
	return 0;
}

static int cb_enum_fmt(struct file *file, void *priv, struct v4l2_fmtdesc *f)
{
	if (f->index > 1)
		return -EINVAL;
	f->pixelformat = f->index ? V4L2_PIX_FMT_MJPEG : V4L2_PIX_FMT_YUYV;
	return 0;
}

static int cb_try_fmt(struct file *file, void *priv, struct v4l2_format *f)
{
	cb_normalize_format(&f->fmt.pix);
	return 0;
}

static int cb_get_fmt(struct file *file, void *priv, struct v4l2_format *f)
{
	f->fmt.pix = cb_capture_file(file)->format;
	return 0;
}

static int cb_set_fmt(struct file *file, void *priv, struct v4l2_format *f)
{
	struct cb_capture *c = cb_capture_file(file);

	if (vb2_is_busy(&c->queue) || vb2_is_streaming(&c->queue))
		return -EBUSY;
	cb_normalize_format(&f->fmt.pix);
	c->format = f->fmt.pix;
	return 0;
}

static bool cb_valid_fourcc(u32 fourcc)
{
	return fourcc == V4L2_PIX_FMT_YUYV || fourcc == V4L2_PIX_FMT_MJPEG;
}

static bool cb_valid_size(u32 width, u32 height)
{
	return width >= CB_MIN_WIDTH && width <= CB_FRAME_WIDTH && !(width & 1) &&
	       height >= CB_MIN_HEIGHT && height <= CB_FRAME_HEIGHT && !(height & 1);
}

struct cb_frame_size {
	u32 width;
	u32 height;
};

/*
 * Chromium's V4L2 capture factory enumerates discrete frame sizes only and
 * drops every device that answers with stepwise or continuous sizes. This list
 * covers the sizes browsers, conferencing clients and V4L2 tools ask for.
 * TRY_FMT and S_FMT still accept any even size inside the supported range.
 */
static const struct cb_frame_size cb_frame_sizes[] = {
	{ 2560, 1440 }, { 1920, 1080 }, { 1600, 900 }, { 1280, 720 },
	{ 1024, 768 }, { 960, 540 }, { 800, 600 }, { 640, 480 },
	{ 640, 360 }, { 352, 288 }, { 320, 240 }, { 320, 180 },
	{ 176, 144 }, { 160, 120 },
};

static int cb_enum_sizes(struct file *file, void *priv, struct v4l2_frmsizeenum *s)
{
	const struct cb_frame_size *size;

	if (!cb_valid_fourcc(s->pixel_format) || s->index >= ARRAY_SIZE(cb_frame_sizes))
		return -EINVAL;
	size = &cb_frame_sizes[s->index];
	s->type = V4L2_FRMSIZE_TYPE_DISCRETE;
	s->discrete.width = size->width;
	s->discrete.height = size->height;
	return 0;
}

static int cb_enum_intervals(struct file *file, void *priv, struct v4l2_frmivalenum *i)
{
	if (i->index || !cb_valid_fourcc(i->pixel_format) || !cb_valid_size(i->width, i->height))
		return -EINVAL;
	i->type = V4L2_FRMIVAL_TYPE_CONTINUOUS;
	i->stepwise.min = (struct v4l2_fract) { 1, 30 };
	i->stepwise.max = (struct v4l2_fract) { 1, 1 };
	i->stepwise.step = (struct v4l2_fract) { 1, 30 };
	return 0;
}

static int cb_get_parm(struct file *file, void *priv, struct v4l2_streamparm *p)
{
	if (p->type != V4L2_BUF_TYPE_VIDEO_CAPTURE)
		return -EINVAL;
	memset(&p->parm, 0, sizeof(p->parm));
	p->parm.capture.capability = V4L2_CAP_TIMEPERFRAME;
	p->parm.capture.timeperframe = cb_capture_file(file)->interval;
	p->parm.capture.readbuffers = 1;
	return 0;
}

static int cb_set_parm(struct file *file, void *priv, struct v4l2_streamparm *p)
{
	struct cb_capture *c = cb_capture_file(file);
	struct v4l2_fract t = p->parm.capture.timeperframe;
	u32 divisor;

	if (p->type != V4L2_BUF_TYPE_VIDEO_CAPTURE)
		return -EINVAL;
	if (vb2_is_busy(&c->queue) || vb2_is_streaming(&c->queue))
		return -EBUSY;
	if (!t.numerator || !t.denominator || (u64)t.numerator * 30 < t.denominator)
		t = (struct v4l2_fract) { 1, 30 };
	else if (t.numerator > t.denominator)
		t = (struct v4l2_fract) { 1, 1 };
	divisor = gcd(t.numerator, t.denominator);
	c->interval = (struct v4l2_fract) { t.numerator / divisor, t.denominator / divisor };
	return cb_get_parm(file, priv, p);
}

static int cb_enum_input(struct file *file, void *priv, struct v4l2_input *i)
{
	if (i->index)
		return -EINVAL;
	strscpy(i->name, "Broker", sizeof(i->name));
	i->type = V4L2_INPUT_TYPE_CAMERA;
	return 0;
}

static int cb_get_input(struct file *file, void *priv, unsigned int *i)
{
	*i = 0;
	return 0;
}

static int cb_set_input(struct file *file, void *priv, unsigned int i)
{
	return i ? -EINVAL : 0;
}

static int cb_reqbufs(struct file *file, void *priv, struct v4l2_requestbuffers *r)
{
	struct vb2_queue *q = &cb_capture_file(file)->queue;
	unsigned int i;
	int ret;

	/* Keep ordinary unmap-before-REQBUFS semantics even on kernels whose
	 * core unconditionally permits orphaning. Final close remains VMA-safe. */
	for (i = 0; i < q->max_num_buffers; i++) {
		struct vb2_buffer *vb = vb2_get_buffer(q, i);

		if (vb && vb2_buffer_in_use(q, vb))
			return -EBUSY;
	}
	if (r->count > CB_MAX_BUFFERS)
		r->count = CB_MAX_BUFFERS;
	ret = vb2_reqbufs(q, r);
	r->capabilities &= ~V4L2_BUF_CAP_SUPPORTS_ORPHANED_BUFS;
	return ret;
}

static int cb_querybuf(struct file *file, void *priv, struct v4l2_buffer *b)
{
	return vb2_querybuf(&cb_capture_file(file)->queue, b);
}

static int cb_qbuf(struct file *file, void *priv, struct v4l2_buffer *b)
{
	return vb2_qbuf(&cb_capture_file(file)->queue, NULL, b);
}

static int cb_prepare_buf(struct file *file, void *priv, struct v4l2_buffer *b)
{
	return vb2_prepare_buf(&cb_capture_file(file)->queue, NULL, b);
}

static int cb_dqbuf(struct file *file, void *priv, struct v4l2_buffer *b)
{
	return vb2_dqbuf(&cb_capture_file(file)->queue, b, file->f_flags & O_NONBLOCK);
}

static int cb_streamon(struct file *file, void *priv, enum v4l2_buf_type type)
{
	return vb2_streamon(&cb_capture_file(file)->queue, type);
}

static int cb_streamoff(struct file *file, void *priv, enum v4l2_buf_type type)
{
	return vb2_streamoff(&cb_capture_file(file)->queue, type);
}

static int cb_get_pixelaspect(struct file *file, void *priv, int type, struct v4l2_fract *a)
{
	if (type != V4L2_BUF_TYPE_VIDEO_CAPTURE)
		return -EINVAL;
	*a = (struct v4l2_fract) { 1, 1 };
	return 0;
}

static const struct v4l2_ioctl_ops cb_video_ioctls = {
	.vidioc_querycap = cb_querycap,
	.vidioc_enum_fmt_vid_cap = cb_enum_fmt,
	.vidioc_try_fmt_vid_cap = cb_try_fmt,
	.vidioc_g_fmt_vid_cap = cb_get_fmt,
	.vidioc_s_fmt_vid_cap = cb_set_fmt,
	.vidioc_enum_framesizes = cb_enum_sizes,
	.vidioc_enum_frameintervals = cb_enum_intervals,
	.vidioc_g_parm = cb_get_parm,
	.vidioc_s_parm = cb_set_parm,
	.vidioc_enum_input = cb_enum_input,
	.vidioc_g_input = cb_get_input,
	.vidioc_s_input = cb_set_input,
	.vidioc_reqbufs = cb_reqbufs,
	.vidioc_querybuf = cb_querybuf,
	.vidioc_prepare_buf = cb_prepare_buf,
	.vidioc_qbuf = cb_qbuf,
	.vidioc_dqbuf = cb_dqbuf,
	.vidioc_streamon = cb_streamon,
	.vidioc_streamoff = cb_streamoff,
	.vidioc_g_pixelaspect = cb_get_pixelaspect,
	.vidioc_subscribe_event = v4l2_ctrl_subscribe_event,
	.vidioc_unsubscribe_event = v4l2_event_unsubscribe,
};

static int cb_video_open(struct file *file)
{
	struct cb_capture *c;
	int ret;

	if (!smp_load_acquire(&cb_ready))
		return -ENODEV;
	c = kzalloc(sizeof(*c), GFP_KERNEL);
	if (!c)
		return -ENOMEM;
	c->account = kzalloc(sizeof(*c->account), GFP_KERNEL);
	if (!c->account) {
		kfree(c);
		return -ENOMEM;
	}
	kref_init(&c->account->ref);
	kref_init(&c->ref);
	mutex_init(&c->q_lock);
	mutex_init(&c->publish_lock);
	mutex_init(&c->submit_lock);
	INIT_LIST_HEAD(&c->pending);
	c->format.width = CB_FRAME_WIDTH;
	c->format.height = CB_FRAME_HEIGHT;
	cb_normalize_format(&c->format);
	c->interval = (struct v4l2_fract) { 1, 30 };
	c->queue = (struct vb2_queue) {
		.type = V4L2_BUF_TYPE_VIDEO_CAPTURE,
		.io_modes = VB2_MMAP | VB2_READ,
		.drv_priv = c,
		.buf_struct_size = sizeof(struct cb_buffer),
		.ops = &cb_queue_ops,
		.mem_ops = &cb_memory_ops,
		.timestamp_flags = V4L2_BUF_FLAG_TIMESTAMP_MONOTONIC,
		.lock = &c->q_lock,
		.max_num_buffers = CB_MAX_BUFFERS,
	};
	ret = vb2_queue_init(&c->queue);
	if (ret)
		goto free;
	mutex_lock(&cb_registry_lock);
	if (cb_opener_count == CB_MAX_CLIENTS || cb_next_id == U64_MAX) {
		mutex_unlock(&cb_registry_lock);
		ret = -EMFILE;
		goto release;
	}
	c->id = ++cb_next_id;
	++cb_opener_count;
	list_add_tail(&c->opener, &cb_openers);
	mutex_unlock(&cb_registry_lock);
	v4l2_fh_init(&c->fh, &cb_video);
	v4l2_fh_add(&c->fh, file);
	return 0;
release:
	vb2_queue_release(&c->queue);
free:
	kref_put(&c->ref, cb_capture_free);
	return ret;
}

static int cb_video_release(struct file *file)
{
	struct cb_capture *c = cb_capture_file(file);

	mutex_lock(&c->q_lock);
	mutex_lock(&c->publish_lock);
	mutex_lock(&cb_registry_lock);
	list_del(&c->opener);
	--cb_opener_count;
	c->active = false;
	mutex_unlock(&cb_registry_lock);
	mutex_unlock(&c->publish_lock);
	vb2_queue_release(&c->queue);
	mutex_unlock(&c->q_lock);
	v4l2_fh_del(&c->fh, file);
	v4l2_fh_exit(&c->fh);
	kref_put(&c->ref, cb_capture_free);
	return 0;
}

/* No vdev->lock or vdev->queue: both are per-file. Classify each command by the
 * lock its handler needs. Control writes publish the writing opener, because the
 * framework control op has no file and vidioc_s_ctrl no longer exists in newer
 * kernels. The shared control handler provides its own serialization. */
#define CB_IOCTL_UNLOCKED 0
#define CB_IOCTL_QUEUE 1
#define CB_IOCTL_WRITER 2
static int cb_capture_ioctl(unsigned int cmd)
{
	/* Compat/time32 commands have different sizes. Match the core's translated
	 * command for locking, but leave user argument translation to video_ioctl2. */
	switch (v4l2_translate_cmd(cmd)) {
	case VIDIOC_TRY_FMT: case VIDIOC_G_FMT: case VIDIOC_S_FMT:
	case VIDIOC_G_PARM: case VIDIOC_S_PARM:
	case VIDIOC_REQBUFS: case VIDIOC_QUERYBUF: case VIDIOC_PREPARE_BUF:
	case VIDIOC_QBUF: case VIDIOC_DQBUF: case VIDIOC_STREAMON: case VIDIOC_STREAMOFF:
		return CB_IOCTL_QUEUE;
	case VIDIOC_S_CTRL: case VIDIOC_S_EXT_CTRLS:
		return CB_IOCTL_WRITER;
	default:
		return CB_IOCTL_UNLOCKED;
	}
}

static long cb_video_ioctl(struct file *file, unsigned int cmd, unsigned long arg)
{
	struct cb_capture *c = cb_capture_file(file);
	long ret = cb_capture_ioctl(cmd);

	if (ret == CB_IOCTL_WRITER) {
		ret = cb_begin_write(file);
		if (ret)
			return ret;
		ret = video_ioctl2(file, cmd, arg);
		cb_end_write();
		return ret;
	}
	if (ret == CB_IOCTL_UNLOCKED)
		return video_ioctl2(file, cmd, arg);
	if (mutex_lock_interruptible(&c->q_lock))
		return -ERESTARTSYS;
	ret = video_ioctl2(file, cmd, arg);
	mutex_unlock(&c->q_lock);
	return ret;
}

static ssize_t cb_video_read(struct file *file, char __user *data, size_t count, loff_t *pos)
{
	struct cb_capture *c = cb_capture_file(file);
	ssize_t ret;

	if (!count)
		return 0;
	if (mutex_lock_interruptible(&c->q_lock))
		return -ERESTARTSYS;
	ret = vb2_read(&c->queue, data, count, pos, file->f_flags & O_NONBLOCK);
	mutex_unlock(&c->q_lock);
	return ret;
}

static __poll_t cb_video_poll(struct file *file, poll_table *wait)
{
	struct cb_capture *c = cb_capture_file(file);
	__poll_t mask;

	/* vb2_poll gates fileio initialization on POLLIN/POLLRDNORM. */
	mutex_lock(&c->q_lock);
	mask = vb2_poll(&c->queue, file, wait);
	mutex_unlock(&c->q_lock);
	return mask;
}

static int cb_video_mmap(struct file *file, struct vm_area_struct *vma)
{
	struct cb_capture *c = cb_capture_file(file);
	int ret;

	mutex_lock(&c->q_lock);
	ret = vb2_mmap(&c->queue, vma);
	mutex_unlock(&c->q_lock);
	return ret;
}

static const struct v4l2_file_operations cb_video_fops = {
	.owner = THIS_MODULE,
	.open = cb_video_open,
	.release = cb_video_release,
	.read = cb_video_read,
	.poll = cb_video_poll,
	.mmap = cb_video_mmap,
	.unlocked_ioctl = cb_video_ioctl,
	/* V4L2 core translates standard compat ioctls. No public private ABI. */
};

static int __init cb_init(void)
{
	int ret;

	if (devices != 1 || video_nr < -1 || !card_label || !*card_label)
		return -EINVAL;
	strscpy(cb_v4l2.name, "camera-broker", sizeof(cb_v4l2.name));
	ret = v4l2_device_register(NULL, &cb_v4l2);
	if (ret)
		return ret;
	ret = v4l2_ctrl_handler_init(&cb_controls, 32);
	if (ret)
		goto unregister;
	cb_handler = &cb_controls;
	strscpy(cb_video.name, card_label, sizeof(cb_video.name));
	cb_video.v4l2_dev = &cb_v4l2;
	cb_video.ctrl_handler = &cb_controls;
	cb_video.fops = &cb_video_fops;
	cb_video.ioctl_ops = &cb_video_ioctls;
	cb_video.release = video_device_release_empty;
	cb_video.vfl_dir = VFL_DIR_RX;
	cb_video.device_caps = V4L2_CAP_VIDEO_CAPTURE | V4L2_CAP_STREAMING | V4L2_CAP_READWRITE;
	ret = video_register_device(&cb_video, VFL_TYPE_VIDEO, video_nr);
	if (ret)
		goto controls;
	ret = misc_register(&cb_misc);
	if (ret)
		goto video;
	smp_store_release(&cb_ready, true);
	return 0;
video:
	video_unregister_device(&cb_video);
controls:
	v4l2_ctrl_handler_free(&cb_controls);
	cb_free_descriptors();
unregister:
	v4l2_device_unregister(&cb_v4l2);
	return ret;
}

static void __exit cb_exit(void)
{
	smp_store_release(&cb_ready, false);
	misc_deregister(&cb_misc);
	video_unregister_device(&cb_video);
	v4l2_ctrl_handler_free(&cb_controls);
	cb_free_descriptors();
	v4l2_device_unregister(&cb_v4l2);
}

module_init(cb_init);
module_exit(cb_exit);
MODULE_DESCRIPTION("Camera Broker per-client videobuf2 capture and scalar control RPC");
MODULE_VERSION("3.0.0");
MODULE_LICENSE("GPL");
