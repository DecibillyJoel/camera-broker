/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Caller serializes same opener lifecycle with image_mutex. */
static void cb_token_acquire(struct v4l2_loopback_device *dev, u32 *owned,
			     u32 *available, u32 token, bool stream)
{
	spin_lock(&dev->token_lock);
	if (!*owned) {
		if (token == V4L2L_TOKEN_CAPTURE) {
			if (stream)
				atomic_inc(&dev->capture_stream_users);
			else
				dev->capture_format_users++;
		}
		*owned = token;
		*available &= ~token;
	}
	spin_unlock(&dev->token_lock);
}

static void cb_token_release(struct v4l2_loopback_device *dev, u32 *owned,
			     u32 *available, bool stream)
{
	bool last = true;

	spin_lock(&dev->token_lock);
	if (*owned == V4L2L_TOKEN_CAPTURE) {
		if (stream)
			last = atomic_dec_and_test(&dev->capture_stream_users);
		else
			last = --dev->capture_format_users == 0;
	}
	if (last)
		*available |= *owned;
	*owned = 0;
	spin_unlock(&dev->token_lock);
}

