#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Offline tests compile actual pure driver functions, plus ownership guards.
Not a substitute for the opt-in live queue/VMA/thread tests.
"""
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
video = (root / 'camera_broker_video.c').read_text()
memory = (root / 'broker_memory.h').read_text()
rpc = (root / 'broker_rpc.h').read_text()


def function(text, name):
    start = text.index(name + '(')
    start = text.rfind('static ', 0, start)
    opening = text.index('{', start)
    depth = 1
    for end in range(opening + 1, len(text)):
        depth += (text[end] == '{') - (text[end] == '}')
        if not depth:
            return text[start:end + 1]
    raise AssertionError(name)


submit = function(video, 'cb_submit')
assert submit.index('copy_from_user(staging') < submit.index('list_del_init')
assert submit.count('cb_submit_check(c, &frame)') == 2
assert submit.index('memcpy(') < submit.index('vb2_buffer_done(')
assert 'cb_state_lock' not in submit and 'q_lock' not in submit
assert 'VB2_MMAP | VB2_READ' in video and 'VB2_USERPTR' not in video
assert '.write =' not in video and '.write =' not in rpc
assert '.vidioc_expbuf' not in video
assert 'vdev->queue' not in function(video, 'cb_dqbuf')
assert 'vb2_buffer_done' in function(video, 'cb_stop_streaming')
assert 'VB2_BUF_STATE_ERROR' in function(video, 'cb_stop_streaming')
assert 'refcount_dec_and_test' in function(memory, 'cb_memory_put')
assert 'module_put(THIS_MODULE)' in memory and '__module_get(THIS_MODULE)' in memory
assert 'vb2_common_vm_ops' in memory and 'vb2_vmalloc_memops.alloc' in memory
assert 'CB_CLIENT_MEMORY_LIMIT' in memory and 'CB_TOTAL_MEMORY_LIMIT' in memory
assert 'staging_reserve' in memory
assert '.compat_ioctl32' not in video, 'Public private ioctls must not recurse into V4L2 compat core'

source = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <errno.h>
#include <time.h>
#include <linux/videodev2.h>
#include "camera_broker.h"
typedef uint32_t u32;
typedef uint64_t u64;
#define NSEC_PER_SEC 1000000000ULL
#define clamp_t(t, n, lo, hi) ((t)(n)<(lo)?(lo):(t)(n)>(hi)?(hi):(t)(n))
struct list_head { bool empty; };
static bool list_empty(struct list_head *h) { return h->empty; }
struct cb_capture {
    struct v4l2_pix_format format;
    struct v4l2_fract interval;
    struct list_head pending;
    bool active;
    u64 generation, last_timestamp, deadline;
};
"""
source += function(video, 'cb_normalize_format')
source += function(video, 'cb_submit_check')
source += r'''
#define DEFINE_MUTEX(n) int n
#define mutex_lock(n) ((void)(n))
#define mutex_unlock(n) ((void)(n))
#define max_t(t, a, b) ((t)(a) > (t)(b) ? (t)(a) : (t)(b))
struct cb_account { u64 bytes, staging_reserve; };
static int cb_memory_lock;
static u64 cb_memory_bytes;
'''
source += function(memory, 'cb_charge')
source += function(memory, 'cb_uncharge')
source += r"""
int main(void) {
    struct v4l2_pix_format p = {.width=99999,.height=1,.pixelformat=0};
    cb_normalize_format(&p);
    assert(p.width==2560 && p.height==120 && p.pixelformat==V4L2_PIX_FMT_YUYV);
    assert(p.bytesperline==5120 && p.sizeimage==614400);
    assert(p.field==V4L2_FIELD_NONE && p.quantization==V4L2_QUANTIZATION_LIM_RANGE);
    p.width=641; p.height=481; p.pixelformat=V4L2_PIX_FMT_MJPEG;
    cb_normalize_format(&p);
    assert(p.width==640 && p.height==480 && p.bytesperline==0);
    assert(p.sizeimage==CB_MJPEG_CAPACITY(640,480));
    struct cb_capture c={.format=p,.active=true,.generation=2};
    struct cb_frame f={.generation=2,.bytesused=100,.timestamp_ns=1000000000};
    assert(cb_submit_check(&c,&f)==0);
    f.generation=1; assert(cb_submit_check(&c,&f)==-ESTALE); f.generation=2;
    c.active=false; assert(cb_submit_check(&c,&f)==-ESTALE); c.active=true;
    f.bytesused=0; assert(cb_submit_check(&c,&f)==-EMSGSIZE); f.bytesused=100;
    c.pending.empty=true; assert(cb_submit_check(&c,&f)==-EAGAIN); c.pending.empty=false;
    c.last_timestamp=f.timestamp_ns; assert(cb_submit_check(&c,&f)==-EAGAIN);
    c.deadline=1033333334; f.timestamp_ns=1033333333;
    assert(cb_submit_check(&c,&f)==0); /* nanosecond rounding isn't 15 FPS */
    c.deadline=1100000000; assert(cb_submit_check(&c,&f)==-EAGAIN);
    c.format.pixelformat=V4L2_PIX_FMT_YUYV;
    assert(cb_submit_check(&c,&f)==-EMSGSIZE);
    struct cb_account a={0}, b={0}, d={0};
    const unsigned long plane=CB_FRAME_BYTES;
    for (unsigned i=0;i<32;i++) assert(cb_charge(&a,plane)==0);
    assert(a.bytes==33ULL*plane && a.staging_reserve==plane);
    assert(cb_memory_bytes==a.bytes);
    for (unsigned i=0;i<32;i++) assert(cb_charge(&b,plane)==0);
    assert(cb_memory_bytes==66ULL*plane);
    unsigned count=0;
    while (cb_charge(&d,plane)==0) count++;
    assert(count>0 && count<32 && cb_memory_bytes<=CB_TOTAL_MEMORY_LIMIT);
    u64 before=cb_memory_bytes;
    assert(cb_charge(&d,plane)==-ENOMEM && cb_memory_bytes==before);
    for (unsigned i=0;i<32;i++) cb_uncharge(&a,plane);
    assert(a.bytes==plane); /* staging remains reserved until account release */
    assert(cb_charge(&d,plane)==0); /* released pages are reusable */
    return 0;
}
"""
dispatch = r'''
#include <assert.h>
#include <stdbool.h>
#include <time.h>
#include <linux/videodev2.h>
#define ERESTARTSYS 512
struct cb_capture { int q_lock; };
struct file { struct cb_capture capture; };
static unsigned int translated, original, translations;
static bool interrupted, expect_lock;
static struct cb_capture *cb_capture_file(struct file *file) { return &file->capture; }
/* Model the exported kernel translator; real compat marshaling needs live tests. */
static unsigned int v4l2_translate_cmd(unsigned int cmd)
{
    assert(cmd == original);
    translations++;
    return translated;
}
static int mutex_lock_interruptible(int *lock)
{
    assert(!*lock);
    if (interrupted) return -1;
    *lock = 1;
    return 0;
}
static void mutex_unlock(int *lock) { assert(*lock == 1); *lock = 0; }
static long video_ioctl2(struct file *file, unsigned int cmd, unsigned long arg)
{
    /* Preserve the original wire command for the core's argument conversion. */
    assert(cmd == original && arg == 123);
    assert(file->capture.q_lock == expect_lock);
    return -17;
}
/* Model the writer publication; the real lock is a file-scope mutex. */
static int cb_writer_lock;
static struct cb_capture *cb_writer;
static int cb_begin_write(struct file *file)
{
    if (mutex_lock_interruptible(&cb_writer_lock)) return -ERESTARTSYS;
    cb_writer = cb_capture_file(file);
    return 0;
}
static void cb_end_write(void) { cb_writer = NULL; mutex_unlock(&cb_writer_lock); }
'''
dispatch += '#define CB_IOCTL_UNLOCKED 0\n#define CB_IOCTL_QUEUE 1\n#define CB_IOCTL_WRITER 2\n'
dispatch += function(video, 'cb_capture_ioctl')
dispatch += function(video, 'cb_video_ioctl')
dispatch += r'''
/* kind 0 takes no lock, 1 takes the queue lock, 2 takes the writer lock. */
static void check_kind(unsigned int wire, unsigned int native, int kind)
{
    struct file f = {0};
    original = wire; translated = native; translations = 0;
    expect_lock = kind == 1; interrupted = false;
    assert(cb_video_ioctl(&f, wire, 123) == -17);
    assert(f.capture.q_lock == 0 && cb_writer_lock == 0 && translations == 1);
    assert(cb_writer == NULL);
    interrupted = true;
    assert(cb_video_ioctl(&f, wire, 123) == (kind ? -ERESTARTSYS : -17));
    assert(f.capture.q_lock == 0 && cb_writer_lock == 0);
}
static void check(unsigned int wire, unsigned int native, bool capture)
{
    check_kind(wire, native, capture ? 1 : 0);
}
int main(void)
{
    const unsigned int capture[] = {
        VIDIOC_TRY_FMT, VIDIOC_G_FMT, VIDIOC_S_FMT, VIDIOC_G_PARM, VIDIOC_S_PARM,
        VIDIOC_REQBUFS, VIDIOC_QUERYBUF, VIDIOC_PREPARE_BUF, VIDIOC_QBUF,
        VIDIOC_DQBUF, VIDIOC_STREAMON, VIDIOC_STREAMOFF,
    };
    for (unsigned i = 0; i < sizeof(capture)/sizeof(capture[0]); i++)
        check(capture[i], capture[i], true);
    const unsigned int formats[] = {VIDIOC_TRY_FMT, VIDIOC_G_FMT, VIDIOC_S_FMT};
    for (unsigned i = 0; i < sizeof(formats)/sizeof(formats[0]); i++)
        check(_IOC(_IOC_DIR(formats[i]), 'V', _IOC_NR(formats[i]), 204), formats[i], true);
    const unsigned int buffers[] = {VIDIOC_QUERYBUF, VIDIOC_PREPARE_BUF, VIDIOC_QBUF, VIDIOC_DQBUF};
    const unsigned int compat_sizes[] = {68, 76}; /* i386 time32 and time64 */
    for (unsigned i = 0; i < sizeof(buffers)/sizeof(buffers[0]); i++)
        for (unsigned j = 0; j < sizeof(compat_sizes)/sizeof(compat_sizes[0]); j++)
            check(_IOC(_IOC_DIR(buffers[i]), 'V', _IOC_NR(buffers[i]), compat_sizes[j]), buffers[i], true);
    check_kind(VIDIOC_S_CTRL, VIDIOC_S_CTRL, 2);
    check_kind(VIDIOC_S_EXT_CTRLS, VIDIOC_S_EXT_CTRLS, 2);
    for (unsigned i = 0; i < sizeof(compat_sizes)/sizeof(compat_sizes[0]); i++)
        check_kind(_IOC(_IOC_DIR(VIDIOC_S_EXT_CTRLS), 'V', _IOC_NR(VIDIOC_S_EXT_CTRLS), 200),
                   VIDIOC_S_EXT_CTRLS, 2);
    check(VIDIOC_G_CTRL, VIDIOC_G_CTRL, false);
    check(VIDIOC_DQEVENT, VIDIOC_DQEVENT, false);
    check(_IO('V', BASE_VIDIOC_PRIVATE), _IO('V', BASE_VIDIOC_PRIVATE), false);
    return 0;
}
'''
with tempfile.TemporaryDirectory(prefix='vb2-contract-', dir=root / 'tests') as temp:
    path = Path(temp)
    for name, code in (('test', source), ('dispatch', dispatch)):
        (path / (name + '.c')).write_text(code)
        subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror',
                        '-I' + str(root.parent / 'include'), str(path / (name + '.c')),
                        '-o', str(path / name)], check=True)
        subprocess.run([str(path / name)], check=True)
print('Actual format/submit/compat-dispatch checks and vb2 lifetime/ownership guards passed')
