#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Check the actual menu-config construction, not just wire validation."""
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
text = (root / 'broker_rpc.h').read_text()
begin = text.index('if (cfg.type == V4L2_CTRL_TYPE_MENU) {', text.index('static long cb_register('))
end = text.index('\n\t/* Creation does not call s_ctrl.', begin)
block = text[begin:end]
source = '''
#include <assert.h>
#include <stdint.h>
#include <linux/videodev2.h>
#include "camera_broker.h"
typedef uint32_t u32;
struct v4l2_ctrl_config {
    unsigned int type;
    uint64_t step, menu_skip_mask;
    const char **qmenu;
};
struct descriptor {
    struct cb_control metadata;
    const char *menus[CB_MAX_MENU + 1];
};
int main(void) {
    struct descriptor storage = {0}, *d = &storage;
    struct v4l2_ctrl_config cfg = {.type = V4L2_CTRL_TYPE_MENU, .step = 1};
    int i;
    d->metadata.menu_mask = 1U << 1;
''' + block + '''
    assert(cfg.step == 0);
    assert(!(cfg.menu_skip_mask & (1U << 1)));
    assert(cfg.menu_skip_mask & 1U);
    assert(cfg.qmenu[1] == d->metadata.menus[1]);
    return 0;
}
'''
with tempfile.TemporaryDirectory(prefix='camera-broker-menu-config-') as temp:
    path = Path(temp)
    (path / 'test.c').write_text(source)
    subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror',
                    '-include', 'time.h', '-I' + str(root.parent / 'include'),
                    str(path / 'test.c'), '-o', str(path / 'test')], check=True)
    subprocess.run([str(path / 'test')], check=True)
print('Actual sparse-menu kernel config step/mask tests passed')