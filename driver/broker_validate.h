/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Canonicalize ignored string tails and transient flags for restart equality.
 * The framework still validates static ranges; physical ioctl validates live
 * auto/manual dependencies. Never copy INACTIVE, GRABBED, DISABLED or UPDATE.
 */
static int cb_validate(struct cb_control *c)
{
	u32 mask = 0;
	int i;
	size_t len;

	if (c->id < V4L2_CID_BASE || c->id >= V4L2_CID_PRIVATE_BASE ||
	    (c->id & 0xffff) == 1 ||
	    c->flags & V4L2_CTRL_FLAG_HAS_PAYLOAD)
		return -EINVAL;
	len = strnlen(c->name, CB_NAME_SIZE);
	if (!len || len == CB_NAME_SIZE)
		return -EINVAL;
	memset(c->name + len, 0, CB_NAME_SIZE - len);
	if (c->minimum > c->maximum || c->default_value < c->minimum ||
	    c->default_value > c->maximum)
		return -EINVAL;
	switch (c->type) {
	case V4L2_CTRL_TYPE_BOOLEAN:
		if (c->minimum != 0 || c->maximum != 1 || c->step != 1)
			return -EINVAL;
		fallthrough;
	case V4L2_CTRL_TYPE_INTEGER:
		if (c->step <= 0 ||
		    ((s64)c->default_value - c->minimum) % c->step || c->menu_mask)
			return -EINVAL;
		memset(c->menus, 0, sizeof(c->menus));
		break;
	case V4L2_CTRL_TYPE_MENU:
		if (c->minimum < 0 || c->maximum >= CB_MAX_MENU || c->step != 1)
			return -EINVAL;
		for (i = c->minimum; i <= c->maximum; i++)
			mask |= 1U << i;
		if (!c->menu_mask || (c->menu_mask & ~mask) ||
		    !(c->menu_mask & (1U << c->default_value)))
			return -EINVAL;
		for (i = 0; i < CB_MAX_MENU; i++) {
			if (!(c->menu_mask & (1U << i))) {
				memset(c->menus[i], 0, CB_NAME_SIZE);
				continue;
			}
			len = strnlen(c->menus[i], CB_NAME_SIZE);
			if (!len || len == CB_NAME_SIZE)
				return -EINVAL;
			memset(c->menus[i] + len, 0, CB_NAME_SIZE - len);
		}
		break;
	default:
		return -EOPNOTSUPP;
	}
	c->flags &= V4L2_CTRL_FLAG_READ_ONLY | V4L2_CTRL_FLAG_WRITE_ONLY |
		    V4L2_CTRL_FLAG_SLIDER;
	if ((c->flags & V4L2_CTRL_FLAG_READ_ONLY) &&
	    (c->flags & V4L2_CTRL_FLAG_WRITE_ONLY))
		return -EINVAL;
	return 0;
}

