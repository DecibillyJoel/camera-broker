#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Compile the actual SET callback against a minimal control/RPC test double."""
from pathlib import Path
import subprocess
import tempfile

driver = Path(__file__).resolve().parents[1]
text = (driver / 'broker_rpc.h').read_text()
callback = text[text.index('static int cb_s_ctrl('):text.index('static int cb_g_volatile_ctrl(')]
source = '''
#include <assert.h>
#include <stdbool.h>
#define CB_OP_SET 2
struct v4l2_ctrl { int val; bool has_changed; };
static int result;
static int cb_rpc(struct v4l2_ctrl *ctrl, int operation) {
    assert(operation == CB_OP_SET);
    if (!result) ctrl->val = 12;
    return result;
}
''' + callback + '''
int main(void) {
    struct v4l2_ctrl ctrl = { .val = 0, .has_changed = false };
    assert(cb_s_ctrl(&ctrl) == 0);
    assert(ctrl.has_changed && ctrl.val == 12);
    ctrl.has_changed = false;
    result = -5;
    assert(cb_s_ctrl(&ctrl) == -5 && !ctrl.has_changed);
    result = -110;
    assert(cb_s_ctrl(&ctrl) == -110 && !ctrl.has_changed);
    return 0;
}
'''
with tempfile.TemporaryDirectory(prefix='camera-broker-control-commit-') as directory:
    path = Path(directory)
    (path / 'test.c').write_text(source)
    subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror',
                    str(path / 'test.c'), '-o', str(path / 'test')], check=True)
    subprocess.run([str(path / 'test')], check=True)
print('Actual SET callback success/failure/timeout cache-commit tests passed')