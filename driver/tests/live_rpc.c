/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Opt-in fake service. Compile only by default; never touches physical camera.
 * Requires fresh module/no real service or prior brightness registration. */
#define _POSIX_C_SOURCE 200809L
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <pthread.h>
#include <stdio.h>
#include <string.h>
#include <time.h>
#include <sys/ioctl.h>
#include <unistd.h>
#include <linux/videodev2.h>
#include "camera_broker.h"

struct job {
	int video;
	unsigned long cmd;
	struct v4l2_control control;
	int ret, error;
	double seconds;
};

static double now(void)
{
	struct timespec ts;
	assert(clock_gettime(CLOCK_MONOTONIC, &ts) == 0);
	return ts.tv_sec + ts.tv_nsec / 1e9;
}

static void *video_call(void *arg)
{
	struct job *j = arg;
	double start = now();
	j->ret = ioctl(j->video, j->cmd, &j->control);
	j->error = errno;
	j->seconds = now() - start;
	return NULL;
}

static pthread_t begin(struct job *j, int video, unsigned long cmd, int value)
{
	pthread_t thread;
	*j = (struct job) {
		.video = video, .cmd = cmd,
		.control = {.id = V4L2_CID_BRIGHTNESS, .value = value},
	};
	assert(pthread_create(&thread, NULL, video_call, j) == 0);
	return thread;
}

static struct cb_request next(int service)
{
	struct pollfd p = {.fd = service, .events = POLLIN};
	struct cb_request r;
	assert(poll(&p, 1, 2000) == 1 && (p.revents & POLLIN));
	assert(ioctl(service, CB_IOC_NEXT, &r) == 0);
	assert(r.sequence && r.id == V4L2_CID_BRIGHTNESS && !r.reserved);
	return r;
}

static void answer(int service, struct cb_request r, int status, int value)
{
	struct cb_reply reply = {
		.sequence = r.sequence, .status = status, .value = value,
	};
	assert(ioctl(service, CB_IOC_REPLY, &reply) == 0);
}

static void finish(pthread_t thread, struct job *j, int error, int value)
{
	assert(pthread_join(thread, NULL) == 0);
	fprintf(stderr, "RPC cmd=%#lx ret=%d errno=%d value=%d expected_errno=%d expected_value=%d\n",
		j->cmd, j->ret, j->ret < 0 ? j->error : 0, j->control.value, error, value);
	if (error)
		assert(j->ret == -1 && j->error == error);
	else {
		assert(j->ret == 0);
		assert(j->control.value == value);
	}
}

int main(int argc, char **argv)
{
	int service, video;
	__u32 version = 0;
	struct cb_control c = {
		.id = V4L2_CID_BRIGHTNESS, .type = V4L2_CTRL_TYPE_INTEGER,
		.minimum = -64, .maximum = 64, .step = 1,
		.name = "RPC Test Brightness",
	};
	struct cb_request r, none;
	struct cb_reply stale;
	struct job j;
	pthread_t thread;

	if (argc != 3 || strcmp(argv[1], "--explicit-live-test")) {
		fputs("Not run. Requires --explicit-live-test /dev/camera-broker; fresh module, no service.\n", stderr);
		return 2;
	}
	alarm(30);
	service = open("/dev/camera-broker-control", O_RDWR | O_NONBLOCK);
	assert(service >= 0);
	assert(ioctl(service, CB_IOC_VERSION, &version) == 0 && version == CB_ABI_VERSION);
	video = open(argv[2], O_RDWR);
	assert(video >= 0);
	{
		struct v4l2_capability cap = {0};
		assert(ioctl(video, VIDIOC_QUERYCAP, &cap) == 0);
		assert(!strcmp((char *)cap.driver, "camera_broker_v"));
		assert(!strcmp((char *)cap.bus_info, "platform:camera-broker"));
	}
	{
		/* Match the C200 sparse exposure menu; wire step=1 must translate
		 * to kernel config step=0 without v4l2_ctrl_new_custom WARN_ON.
		 */
		struct cb_control menu = {
			.id = V4L2_CID_EXPOSURE_AUTO, .type = V4L2_CTRL_TYPE_MENU,
			.minimum = 0, .maximum = 3, .step = 1, .default_value = 1,
			.menu_mask = 1U << 1, .name = "Test Auto Exposure",
			.menus = { [1] = "Manual Mode" },
		};
		assert(ioctl(service, CB_IOC_REGISTER, &menu) == 0);
		assert(ioctl(service, CB_IOC_REGISTER, &menu) == 0);
	}
	assert(ioctl(service, CB_IOC_REGISTER, &c) == 0);
	assert(ioctl(service, CB_IOC_REGISTER, &c) == 0);
	c.maximum++;
	assert(ioctl(service, CB_IOC_REGISTER, &c) == -1 && errno == EEXIST);
	c.maximum--;
	assert(ioctl(service, CB_IOC_NEXT, &none) == -1 && errno == EAGAIN);
	thread = begin(&j, video, VIDIOC_G_CTRL, 0);
	r = next(service); assert(r.operation == CB_OP_GET);
	answer(service, r, 0, 11); finish(thread, &j, 0, 11);
	thread = begin(&j, video, VIDIOC_S_CTRL, 12);
	r = next(service); assert(r.operation == CB_OP_SET && r.value == 12);
	answer(service, r, 0, 12); finish(thread, &j, 0, 12);
	thread = begin(&j, video, VIDIOC_G_CTRL, 0);
	r = next(service); assert(r.operation == CB_OP_GET);
	answer(service, r, 0, 12); finish(thread, &j, 0, 12);
	/* Same-value SET must not be optimized into cached success. */
	thread = begin(&j, video, VIDIOC_S_CTRL, 12);
	r = next(service); assert(r.operation == CB_OP_SET && r.value == 12);
	answer(service, r, -EIO, 12); finish(thread, &j, EIO, 0);
	thread = begin(&j, video, VIDIOC_G_CTRL, 0);
	r = next(service); answer(service, r, -ENODEV, 0);
	finish(thread, &j, ENODEV, 0);
	thread = begin(&j, video, VIDIOC_S_CTRL, 13);
	r = next(service);
	finish(thread, &j, ETIMEDOUT, 0);
	assert(j.seconds >= 2.8 && j.seconds < 6.0);
	stale = (struct cb_reply){.sequence = r.sequence, .value = 13};
	assert(ioctl(service, CB_IOC_REPLY, &stale) == -1 && errno == ESTALE);
	thread = begin(&j, video, VIDIOC_G_CTRL, 0);
	r = next(service);
	assert(close(service) == 0);
	finish(thread, &j, ENOTCONN, 0);
	thread = begin(&j, video, VIDIOC_G_CTRL, 0);
	finish(thread, &j, ENOTCONN, 0);
	service = open("/dev/camera-broker-control", O_RDWR | O_NONBLOCK);
	assert(service >= 0 && ioctl(service, CB_IOC_REGISTER, &c) == 0);
	thread = begin(&j, video, VIDIOC_G_CTRL, 0);
	r = next(service); answer(service, r, 0, 14); finish(thread, &j, 0, 14);
	assert(close(video) == 0 && close(service) == 0);
	puts("Live fake-service RPC success/error/timeout/disconnect/restart checks passed");
	return 0;
}