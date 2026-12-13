/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Included in the vb2 translation unit; exactly one video device.
 * Lock order: V4L2 handler -> cb_state_lock. REGISTER takes cb_register_lock
 * then framework handler locks, never cb_state_lock while creating controls.
 * NEXT/REPLY/release never acquire a V4L2 handler lock. No mutex is held over
 * the RPC wait. Frame submission uses only client locks, never RPC/handler locks.
 * Module/file references pin all state, including during private SUBMIT.
 */
#include <linux/compat.h>
#include <linux/poll.h>
#include <linux/uaccess.h>
#include "camera_broker.h"

#define CB_RPC_TIMEOUT_MS 3000
#define CB_MAX_CONTROLS 256
static unsigned int cb_descriptor_count;
static DEFINE_MUTEX(cb_state_lock);
static DEFINE_MUTEX(cb_register_lock);
static DECLARE_WAIT_QUEUE_HEAD(cb_requests);
static DECLARE_WAIT_QUEUE_HEAD(cb_replies);
static struct v4l2_ctrl_handler *cb_handler;
static bool cb_connected, cb_pending, cb_delivered, cb_done;
static u64 cb_sequence;
static struct cb_request cb_request;
static struct cb_reply cb_reply;

/* A control write carries the writing opener. The framework control op has no
 * file, so the capture ioctl layer publishes the writer before the framework
 * call. writer_lock makes the publication atomic with the RPC that reads it.
 * Lock order: writer_lock -> V4L2 handler mutex -> cb_state_lock. The writer's
 * open file pins the capture structure for as long as the pointer is published.
 */
static DEFINE_MUTEX(cb_writer_lock);
static struct cb_capture *cb_writer;

static u32 cb_writer_client(void)
{
	return cb_writer ? (u32)cb_writer->id : 0;
}

static u32 cb_writer_flags(u32 operation)
{
	if (operation != CB_OP_SET)
		return 0;
	/* Until its first stream a client only resets every control to default. */
	return cb_writer && !READ_ONCE(cb_writer->streamed) ?
	       CB_REQ_WRITER_ARMED : 0;
}

static int cb_begin_write(struct file *file)
{
	if (mutex_lock_interruptible(&cb_writer_lock))
		return -ERESTARTSYS;
	cb_writer = cb_capture_file(file);
	return 0;
}

static void cb_end_write(void)
{
	cb_writer = NULL;
	mutex_unlock(&cb_writer_lock);
}

struct cb_descriptor {
	struct list_head list;
	struct cb_control metadata;
	const char *menus[CB_MAX_MENU + 1];
};
static LIST_HEAD(cb_descriptors);

static bool cb_value_valid(struct v4l2_ctrl *ctrl, s32 value)
{
	if (value < ctrl->minimum || value > ctrl->maximum)
		return false;
	if (ctrl->type == V4L2_CTRL_TYPE_MENU)
		return !(ctrl->menu_skip_mask & BIT_ULL(value));
	return !(((s64)value - ctrl->minimum) % ctrl->step);
}

static int cb_rpc(struct v4l2_ctrl *ctrl, u32 operation)
{
	long waited;
	int ret;

	mutex_lock(&cb_state_lock);
	if (!cb_connected) {
		mutex_unlock(&cb_state_lock);
		return -ENOTCONN;
	}
	/* All mirrored controls share the same framework handler mutex. */
	if (WARN_ON(cb_pending)) {
		mutex_unlock(&cb_state_lock);
		return -EBUSY;
	}
	if (++cb_sequence == 0)
		++cb_sequence;
	cb_request = (struct cb_request) {
		.sequence = cb_sequence, .operation = operation,
		.id = ctrl->id, .value = operation == CB_OP_SET ? ctrl->val : 0,
		.client = cb_writer_client(), .flags = cb_writer_flags(operation),
	};
	cb_pending = true;
	cb_delivered = false;
	cb_done = false;
	mutex_unlock(&cb_state_lock);
	wake_up_interruptible(&cb_requests);
	waited = wait_event_interruptible_timeout(cb_replies,
		READ_ONCE(cb_done), msecs_to_jiffies(CB_RPC_TIMEOUT_MS));
	mutex_lock(&cb_state_lock);
	if (cb_done) {
		ret = cb_reply.status;
		/* Never expose an out-of-range menu index to framework consumers. */
		if (!ret && (ctrl->type == V4L2_CTRL_TYPE_MENU ||
			     operation == CB_OP_SET) &&
		    !cb_value_valid(ctrl, cb_reply.value))
			ret = -EPROTO;
		if (ret == -ERESTARTSYS || ret == -ERESTARTNOINTR ||
		    ret == -ERESTARTNOHAND || ret == -ERESTART_RESTARTBLOCK)
			ret = -EINTR;
		if (!ret)
			ctrl->val = cb_reply.value;
	} else {
		/* Do not automatically restart a potentially applied SET. */
		ret = waited < 0 ? -EINTR : -ETIMEDOUT;
	}
	cb_pending = false;
	cb_delivered = false;
	cb_done = false;
	mutex_unlock(&cb_state_lock);
	return ret;
}

static int cb_s_ctrl(struct v4l2_ctrl *ctrl)
{
	int ret = cb_rpc(ctrl, CB_OP_SET);

	/* All mirrored controls are VOLATILE for live GETs. The framework's
	 * cluster_changed() deliberately clears has_changed for volatile values,
	 * even with EXECUTE_ON_WRITE. An explicit successful SET is different:
	 * let new_to_cur() commit the returned value and emit the change event.
	 * Otherwise VIDIOC_S_CTRL returns the stale cache despite hardware success.
	 * Never commit on failed/expired requests or on automatic GET observations.
	 */
	if (!ret)
		ctrl->has_changed = true;
	return ret;
}

static int cb_g_volatile_ctrl(struct v4l2_ctrl *ctrl)
{
	return cb_rpc(ctrl, CB_OP_GET);
}

static const struct v4l2_ctrl_ops cb_ctrl_ops = {
	.s_ctrl = cb_s_ctrl,
	.g_volatile_ctrl = cb_g_volatile_ctrl,
};

#include "broker_validate.h"

static long cb_register(void __user *arg)
{
	struct cb_descriptor *d, *old;
	struct v4l2_ctrl_config cfg = { .ops = &cb_ctrl_ops };
	struct v4l2_ctrl *ctrl;
	int i, ret;

	d = kzalloc(sizeof(*d), GFP_KERNEL);
	if (!d)
		return -ENOMEM;
	if (copy_from_user(&d->metadata, arg, sizeof(d->metadata))) {
		ret = -EFAULT;
		goto free;
	}
	ret = cb_validate(&d->metadata);
	if (ret)
		goto free;
	if (mutex_lock_interruptible(&cb_register_lock)) {
		ret = -EINTR;
		goto free;
	}
	list_for_each_entry(old, &cb_descriptors, list) {
		if (old->metadata.id == d->metadata.id) {
			ret = memcmp(&old->metadata, &d->metadata,
				     sizeof(d->metadata)) ? -EEXIST : 0;
			goto unlock;
		}
	}
	if (cb_descriptor_count == CB_MAX_CONTROLS) {
		ret = -ENOSPC;
		goto unlock;
	}
	if (v4l2_ctrl_find(cb_handler, d->metadata.id)) {
		ret = -EEXIST;
		goto unlock;
	}
	cfg.id = d->metadata.id;
	cfg.name = d->metadata.name;
	cfg.type = d->metadata.type;
	cfg.min = d->metadata.minimum;
	cfg.max = d->metadata.maximum;
	cfg.step = d->metadata.step;
	cfg.def = d->metadata.default_value;
	cfg.flags = d->metadata.flags;
	if (!(cfg.flags & V4L2_CTRL_FLAG_WRITE_ONLY))
		cfg.flags |= V4L2_CTRL_FLAG_VOLATILE;
	if (!(cfg.flags & V4L2_CTRL_FLAG_READ_ONLY))
		cfg.flags |= V4L2_CTRL_FLAG_EXECUTE_ON_WRITE;
	if (cfg.type == V4L2_CTRL_TYPE_MENU) {
		/* The wire descriptor uses step=1 to validate menu indexes. The
		 * kernel config requires step=0: menu_skip_mask takes its place.
		 * Passing the wire step through triggers v4l2_ctrl_new_custom WARN.
		 */
		cfg.step = 0;
		cfg.menu_skip_mask = (u32)~d->metadata.menu_mask;
		/* The framework uses menu_skip_mask instead of step for menus. */
		for (i = 0; i < CB_MAX_MENU; i++)
			d->menus[i] = d->metadata.menus[i];
		cfg.qmenu = d->menus;
	}
	/* Creation does not call s_ctrl. NEVER run handler_setup here: service
	 * is inside REGISTER and could not answer the resulting RPC. */
	ctrl = v4l2_ctrl_new_custom(cb_handler, &cfg, NULL);
	if (!ctrl) {
		ret = cb_handler->error ?: -ENOMEM;
		/* Dynamic creation errors must not poison subsequent registration. */
		mutex_lock(cb_handler->lock);
		cb_handler->error = 0;
		mutex_unlock(cb_handler->lock);
		goto unlock;
	}
	list_add_tail(&d->list, &cb_descriptors);
	++cb_descriptor_count;
	mutex_unlock(&cb_register_lock);
	return 0;
unlock:
	mutex_unlock(&cb_register_lock);
free:
	kfree(d);
	return ret;
}

static int cb_open(struct inode *inode, struct file *file)
{
	int ret = 0;

	if (!smp_load_acquire(&cb_ready))
		return -ENODEV;
	mutex_lock(&cb_state_lock);
	if (cb_connected)
		ret = -EBUSY;
	else {
		cb_connected = true;
	}
	mutex_unlock(&cb_state_lock);
	return ret ?: nonseekable_open(inode, file);
}

static int cb_release(struct inode *inode, struct file *file)
{
	mutex_lock(&cb_state_lock);
	cb_connected = false;
	if (cb_pending && !cb_done) {
		cb_reply.status = -ENOTCONN;
		cb_done = true;
	}
	mutex_unlock(&cb_state_lock);
	wake_up_interruptible(&cb_replies);
	wake_up_interruptible(&cb_requests);
	return 0;
}

static bool cb_available(void)
{
	return READ_ONCE(cb_pending) && !READ_ONCE(cb_delivered) &&
	       !READ_ONCE(cb_done);
}

static long cb_next(struct file *file, void __user *arg)
{
	struct cb_request request;
	int ret;

	for (;;) {
		mutex_lock(&cb_state_lock);
		if (!cb_connected) {
			mutex_unlock(&cb_state_lock);
			return -ENOTCONN;
		}
		if (cb_available()) {
			request = cb_request;
			cb_delivered = true;
			mutex_unlock(&cb_state_lock);
			break;
		}
		mutex_unlock(&cb_state_lock);
		if (file->f_flags & O_NONBLOCK)
			return -EAGAIN;
		ret = wait_event_interruptible(cb_requests,
			cb_available() || !READ_ONCE(cb_connected));
		if (ret)
			return -EINTR;
	}
	if (!copy_to_user(arg, &request, sizeof(request)))
		return 0;
	mutex_lock(&cb_state_lock);
	if (cb_pending && !cb_done && cb_request.sequence == request.sequence)
		cb_delivered = false;
	mutex_unlock(&cb_state_lock);
	wake_up_interruptible(&cb_requests);
	return -EFAULT;
}

static long cb_ioctl(struct file *file, unsigned int cmd, unsigned long parm)
{
	void __user *arg = (void __user *)parm;
	struct cb_reply reply;
	const u32 version = CB_ABI_VERSION;
	int ret;

	switch (cmd) {
	case CB_IOC_VERSION:
		return copy_to_user(arg, &version, sizeof(version)) ? -EFAULT : 0;
	case CB_IOC_REGISTER:
		return cb_register(arg);
	case CB_IOC_NEXT:
		return cb_next(file, arg);
	case CB_IOC_READERS:
		return cb_clients_snapshot(arg, true);
	case CB_IOC_CLIENTS:
		return cb_clients_snapshot(arg, false);
	case CB_IOC_SUBMIT:
		return cb_submit(arg);
	case CB_IOC_REPLY:
		if (copy_from_user(&reply, arg, sizeof(reply)))
			return -EFAULT;
		if (reply.reserved || reply.status > 0 || reply.status < -MAX_ERRNO)
			return -EINVAL;
		mutex_lock(&cb_state_lock);
		if (!cb_pending || !cb_delivered || cb_done ||
		    reply.sequence != cb_request.sequence) {
			ret = -ESTALE;
		} else {
			cb_reply = reply; /* flags informational, no handler locking */
			cb_done = true;
			ret = 0;
		}
		mutex_unlock(&cb_state_lock);
		if (!ret)
			wake_up_interruptible(&cb_replies);
		return ret;
	default:
		return -ENOTTY;
	}
}

static __poll_t cb_poll(struct file *file, poll_table *wait)
{
	__poll_t mask = 0;

	poll_wait(file, &cb_requests, wait);
	mutex_lock(&cb_state_lock);
	if (!cb_connected)
		mask = EPOLLHUP | EPOLLERR;
	else if (cb_available())
		mask = EPOLLIN | EPOLLRDNORM;
	mutex_unlock(&cb_state_lock);
	return mask;
}

static const struct file_operations cb_fops = {
	.owner = THIS_MODULE,
	.open = cb_open,
	.release = cb_release,
	.unlocked_ioctl = cb_ioctl,
#ifdef CONFIG_COMPAT
	.compat_ioctl = compat_ptr_ioctl,
#endif
	.poll = cb_poll,
	.llseek = noop_llseek,
};

static struct miscdevice cb_misc = {
	.minor = MISC_DYNAMIC_MINOR,
	.name = "camera-broker-control",
	.mode = 0600,
	.fops = &cb_fops,
};

/* Call only after handler destruction, with no live file references. */
static void cb_free_descriptors(void)
{
	struct cb_descriptor *d, *tmp;

	list_for_each_entry_safe(d, tmp, &cb_descriptors, list) {
		list_del(&d->list);
		kfree(d);
	}
	cb_descriptor_count = 0;
	cb_handler = NULL;
}