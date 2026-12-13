/* SPDX-License-Identifier: GPL-2.0-or-later */
#include <stddef.h>
#include <stdio.h>
#include "camera_broker.h"

#define OFF(t, f, n) _Static_assert(offsetof(struct t, f) == (n), #t "." #f)
_Static_assert(CB_ABI_VERSION == 4, "ABI version");
_Static_assert(CB_FRAME_WIDTH == 2560 && CB_FRAME_HEIGHT == 1440, "dimensions");
_Static_assert(CB_FRAME_STRIDE == 5120 && CB_FRAME_BYTES == 7372800, "frame bytes");
_Static_assert(CB_FRAME_FPS == 30, "fps");
_Static_assert(sizeof(struct cb_control) == 1088, "cb_control size");
OFF(cb_control, id, 0); OFF(cb_control, type, 4);
OFF(cb_control, minimum, 8); OFF(cb_control, maximum, 12);
OFF(cb_control, step, 16); OFF(cb_control, default_value, 20);
OFF(cb_control, flags, 24); OFF(cb_control, menu_mask, 28);
OFF(cb_control, name, 32); OFF(cb_control, menus, 64);
_Static_assert(sizeof(struct cb_request) == 32, "cb_request size");
OFF(cb_request, sequence, 0); OFF(cb_request, operation, 8);
OFF(cb_request, id, 12); OFF(cb_request, value, 16);
OFF(cb_request, client, 20); OFF(cb_request, flags, 24);
_Static_assert(sizeof(struct cb_reply) == 24, "cb_reply size");
OFF(cb_reply, sequence, 0); OFF(cb_reply, status, 8);
OFF(cb_reply, value, 12); OFF(cb_reply, flags, 16); OFF(cb_reply, reserved, 20);
_Static_assert(CB_IOC_VERSION == 0x80044240UL, "VERSION ioctl");
_Static_assert(CB_IOC_REGISTER == 0x44404241UL, "REGISTER ioctl");
_Static_assert(CB_IOC_NEXT == 0x80204242UL, "NEXT ioctl");
_Static_assert(CB_IOC_REPLY == 0x40184243UL, "REPLY ioctl");
_Static_assert(CB_IOC_READERS == 0x80044244UL, "READERS ioctl");

_Static_assert(sizeof(struct cb_client) == 40, "cb_client size");
OFF(cb_client, id, 0); OFF(cb_client, generation, 8);
OFF(cb_client, pixel_format, 16); OFF(cb_client, width, 20);
OFF(cb_client, height, 24); OFF(cb_client, interval_numerator, 28);
OFF(cb_client, interval_denominator, 32); OFF(cb_client, sizeimage, 36);
_Static_assert(sizeof(struct cb_clients) == 648, "cb_clients size");
OFF(cb_clients, count, 0); OFF(cb_clients, reserved, 4); OFF(cb_clients, clients, 8);
_Static_assert(sizeof(struct cb_frame) == 40, "cb_frame size");
OFF(cb_frame, id, 0); OFF(cb_frame, generation, 8); OFF(cb_frame, timestamp_ns, 16);
OFF(cb_frame, data, 24); OFF(cb_frame, bytesused, 32); OFF(cb_frame, reserved, 36);
_Static_assert(CB_IOC_CLIENTS == 0x82884245UL, "CLIENTS ioctl");
_Static_assert(CB_IOC_SUBMIT == 0x40284246UL, "SUBMIT ioctl");

int main(void)
{
	puts("ABI v4 layout/ioctl/frame assertions passed (frame=7372800 bytes)");
	return 0;
}