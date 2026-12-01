/* SPDX-License-Identifier: GPL-2.0-or-later */
#define _POSIX_C_SOURCE 200809L
#include <assert.h>
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <time.h>
#include <linux/videodev2.h>
#include "camera_broker.h"
typedef uint32_t u32;
typedef int64_t s64;
#define fallthrough __attribute__((fallthrough))
/* Test the exact production validation function, not a parallel model. */
#include "../broker_validate.h"

static struct cb_control brightness(void)
{
	return (struct cb_control) {
		.id = V4L2_CID_BRIGHTNESS, .type = V4L2_CTRL_TYPE_INTEGER,
		.minimum = -64, .maximum = 64, .step = 1, .name = "Brightness",
	};
}

int main(void)
{
	struct cb_control c, canonical;
	c = brightness();
	assert(cb_validate(&c) == 0);
	canonical = c;
	c.flags = V4L2_CTRL_FLAG_INACTIVE | V4L2_CTRL_FLAG_GRABBED |
		  V4L2_CTRL_FLAG_DISABLED | V4L2_CTRL_FLAG_UPDATE;
	c.name[31] = 'x';
	assert(cb_validate(&c) == 0);
	assert(memcmp(&c, &canonical, sizeof(c)) == 0);
	c = brightness(); c.step = 0; assert(cb_validate(&c) == -EINVAL);
	c = brightness(); c.minimum = 65; assert(cb_validate(&c) == -EINVAL);
	c = brightness(); c.default_value = 65; assert(cb_validate(&c) == -EINVAL);
	c = brightness(); c.step = 3; assert(cb_validate(&c) == -EINVAL);
	c = brightness(); c.menu_mask = 1; assert(cb_validate(&c) == -EINVAL);
	c = brightness(); memset(c.name, 'x', sizeof(c.name));
	assert(cb_validate(&c) == -EINVAL);
	c = brightness(); c.flags = V4L2_CTRL_FLAG_HAS_PAYLOAD;
	assert(cb_validate(&c) == -EINVAL);
	c = brightness(); c.flags = V4L2_CTRL_FLAG_READ_ONLY | V4L2_CTRL_FLAG_WRITE_ONLY;
	assert(cb_validate(&c) == -EINVAL);
	c = brightness(); c.id = V4L2_CID_PRIVATE_BASE; assert(cb_validate(&c) == -EINVAL);
	c = brightness(); c.id = V4L2_CID_CAMERA_CLASS; assert(cb_validate(&c) == -EINVAL);
	c = brightness(); c.type = V4L2_CTRL_TYPE_INTEGER64;
	assert(cb_validate(&c) == -EOPNOTSUPP);
	c = brightness(); c.type = V4L2_CTRL_TYPE_BOOLEAN;
	assert(cb_validate(&c) == -EINVAL);
	c.minimum = 0; c.maximum = 1; assert(cb_validate(&c) == 0);
	c = (struct cb_control) {
		.id = V4L2_CID_EXPOSURE_AUTO, .type = V4L2_CTRL_TYPE_MENU,
		.minimum = 0, .maximum = 3, .step = 1, .default_value = 0,
		.menu_mask = 1U << 1, .name = "Auto Exposure",
		.menus = { [1] = "Manual Mode" },
	};
	assert(cb_validate(&c) == -EINVAL); /* C200 physical invalid default */
	c.default_value = 1; assert(cb_validate(&c) == 0);
	canonical = c;
	c.menu_mask |= 1U << 4; assert(cb_validate(&c) == -EINVAL);
	c = canonical; c.maximum = 32; assert(cb_validate(&c) == -EINVAL);
	c = canonical; c.minimum = -1; assert(cb_validate(&c) == -EINVAL);
	c = canonical; c.menus[1][0] = 0; assert(cb_validate(&c) == -EINVAL);
	c = canonical; c.maximum = 31; c.default_value = 31;
	c.menu_mask = 1U << 31; strcpy(c.menus[31], "Top index");
	assert(cb_validate(&c) == 0);
	c = brightness(); c.minimum = INT32_MIN; c.maximum = INT32_MAX;
	c.default_value = INT32_MAX; assert(cb_validate(&c) == 0);
	puts("Production descriptor validation assertions passed");
	return 0;
}