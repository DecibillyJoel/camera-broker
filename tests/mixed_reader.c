/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Opt-in real ABI3 consumer. No frame files; stdout contains metadata only. */
#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/videodev2.h>
#include <poll.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

static void call(int fd, unsigned long cmd, void *arg)
{
    int ret;
    do { ret = ioctl(fd, cmd, arg); } while (ret < 0 && errno == EINTR);
    if (ret < 0) { perror("mixed reader ioctl"); exit(1); }
}

/* Parse JPEG SOF dimensions without decoding/saving the image. */
static bool jpeg_size(const unsigned char *p, size_t n, unsigned w, unsigned h)
{
    if (n < 4 || p[0] != 0xff || p[1] != 0xd8 || p[n-2] != 0xff || p[n-1] != 0xd9)
        return false;
    size_t i = 2;
    while (i < n) {
        if (p[i++] != 0xff) return false;
        while (i < n && p[i] == 0xff) i++;
        if (i >= n) return false;
        unsigned marker = p[i++];
        if (marker == 0xda || marker == 0xd9 || marker == 0) return false;
        if (marker == 0x01 || (marker >= 0xd0 && marker <= 0xd7)) continue;
        if (n - i < 2) return false;
        size_t length = ((size_t)p[i] << 8) | p[i+1];
        if (length < 2 || length > n - i) return false;
        if ((marker >= 0xc0 && marker <= 0xc3) ||
            (marker >= 0xc5 && marker <= 0xc7) ||
            (marker >= 0xc9 && marker <= 0xcb) ||
            (marker >= 0xcd && marker <= 0xcf)) {
            return length >= 8 && p[i+2] == 8 &&
                (((unsigned)p[i+3] << 8) | p[i+4]) == h &&
                (((unsigned)p[i+5] << 8) | p[i+6]) == w;
        }
        i += length;
    }
    return false;
}

/* 16:9 -> 640x480 yields 60-row bars. Check inner rows, avoiding edge filtering. */
static bool letterbox(const unsigned char *p, unsigned w, unsigned h)
{
    if (w != 640 || h != 480) return false;
    const unsigned rows[] = {8, 40, 440, 472};
    for (unsigned r = 0; r < sizeof(rows)/sizeof(rows[0]); r++)
        for (unsigned x = 0; x < w; x += 2) {
            const unsigned char *v = p + (rows[r] * w + x) * 2;
            if (v[0] < 14 || v[0] > 18 || v[2] < 14 || v[2] > 18 ||
                v[1] < 126 || v[1] > 130 || v[3] < 126 || v[3] > 130)
                return false;
        }
    return true;
}

static void self_test(void)
{
    unsigned char jpeg[] = {0xff,0xd8,0xff,0xc0,0,11,8,1,0xe0,2,0x80,1,1,0x11,0,0xff,0xd9};
    assert(jpeg_size(jpeg,sizeof(jpeg),640,480));
    assert(!jpeg_size(jpeg,sizeof(jpeg),1280,720));
    for (size_t n=0; n<sizeof(jpeg); n++) assert(!jpeg_size(jpeg,n,640,480));
    jpeg[5]=255; assert(!jpeg_size(jpeg,sizeof(jpeg),640,480));
    unsigned char *raw=malloc(640*480*2); assert(raw);
    for (unsigned i=0;i<640*480*2;i+=2) { raw[i]=16; raw[i+1]=128; }
    assert(letterbox(raw,640,480));
    raw[8*640*2]=60; assert(!letterbox(raw,640,480));
    free(raw);
    puts("JPEG header/bounds and YUYV letterbox metadata tests passed (no camera access)");
}

int main(int argc, char **argv)
{
    if (argc==2 && !strcmp(argv[1],"--self-test")) { self_test(); return 0; }
    if (argc!=4 || strcmp(argv[1],"--explicit-real-camera-test")) {
        fputs("Opt-in required: --explicit-real-camera-test /dev/camera-broker native|raw|scaled\n",stderr);
        return 77;
    }
    unsigned w, h, rate, frames, fourcc;
    if (!strcmp(argv[3],"native")) { w=2560; h=1440; rate=30; frames=90; fourcc=V4L2_PIX_FMT_MJPEG; }
    else if (!strcmp(argv[3],"raw")) { w=640; h=480; rate=15; frames=90; fourcc=V4L2_PIX_FMT_YUYV; }
    else if (!strcmp(argv[3],"scaled")) { w=1280; h=720; rate=10; frames=120; fourcc=V4L2_PIX_FMT_MJPEG; }
    else return 77;
    alarm(40);
    int fd=open(argv[2],O_RDWR|O_NONBLOCK|O_CLOEXEC);
    assert(fd>=0);
    struct v4l2_capability cap={0}; call(fd,VIDIOC_QUERYCAP,&cap);
    /* Identity check precedes every modifying ioctl; refuse a physical camera. */
    assert(!strcmp((char *)cap.driver,"camera_broker_v"));
    assert(!strcmp((char *)cap.bus_info,"platform:camera-broker"));
    assert(cap.device_caps & V4L2_CAP_VIDEO_CAPTURE);
    struct v4l2_format fmt={.type=V4L2_BUF_TYPE_VIDEO_CAPTURE};
    fmt.fmt.pix.width=w; fmt.fmt.pix.height=h; fmt.fmt.pix.pixelformat=fourcc;
    call(fd,VIDIOC_S_FMT,&fmt); call(fd,VIDIOC_G_FMT,&fmt);
    assert(fmt.fmt.pix.width==w && fmt.fmt.pix.height==h && fmt.fmt.pix.pixelformat==fourcc);
    if (fourcc==V4L2_PIX_FMT_YUYV) {
        assert(fmt.fmt.pix.bytesperline==w*2 && fmt.fmt.pix.sizeimage==w*h*2);
        assert(fmt.fmt.pix.colorspace==V4L2_COLORSPACE_REC709);
        assert(fmt.fmt.pix.quantization==V4L2_QUANTIZATION_LIM_RANGE);
    }
    struct v4l2_streamparm parm={.type=fmt.type};
    parm.parm.capture.timeperframe=(struct v4l2_fract){1,rate};
    call(fd,VIDIOC_S_PARM,&parm); call(fd,VIDIOC_G_PARM,&parm);
    assert(parm.parm.capture.timeperframe.numerator==1 && parm.parm.capture.timeperframe.denominator==rate);
    struct v4l2_requestbuffers req={.count=6,.type=fmt.type,.memory=V4L2_MEMORY_MMAP};
    call(fd,VIDIOC_REQBUFS,&req); assert(req.count==6);
    void *maps[6]; size_t lengths[6];
    for (unsigned i=0;i<6;i++) {
        struct v4l2_buffer b={.type=fmt.type,.memory=V4L2_MEMORY_MMAP,.index=i};
        call(fd,VIDIOC_QUERYBUF,&b); lengths[i]=b.length;
        maps[i]=mmap(NULL,b.length,PROT_READ|PROT_WRITE,MAP_SHARED,fd,b.m.offset);
        assert(maps[i]!=MAP_FAILED); call(fd,VIDIOC_QBUF,&b);
    }
    enum v4l2_buf_type type=fmt.type; call(fd,VIDIOC_STREAMON,&type);
    uint64_t first=0,last=0,first_hash=0; unsigned min_size=UINT32_MAX,max_size=0,changed=0;
    for (unsigned i=0;i<frames;i++) {
        struct pollfd p={.fd=fd,.events=POLLIN};
        int ready; do { ready=poll(&p,1,10000); } while (ready<0 && errno==EINTR);
        assert(ready==1 && (p.revents&POLLIN));
        struct v4l2_buffer b={.type=type,.memory=V4L2_MEMORY_MMAP};
        call(fd,VIDIOC_DQBUF,&b);
        assert(b.index<6 && b.bytesused>0 && b.bytesused<=lengths[b.index]);
        assert(b.bytesused<=fmt.fmt.pix.sizeimage && !(b.flags&V4L2_BUF_FLAG_ERROR));
        assert((b.flags&V4L2_BUF_FLAG_TIMESTAMP_MASK)==V4L2_BUF_FLAG_TIMESTAMP_MONOTONIC);
        assert(b.sequence==i);
        uint64_t ts=(uint64_t)b.timestamp.tv_sec*1000000+b.timestamp.tv_usec;
        if (i) assert(ts>last); else first=ts;
        last=ts;
        const unsigned char *data=maps[b.index];
        if (fourcc==V4L2_PIX_FMT_MJPEG) assert(jpeg_size(data,b.bytesused,w,h));
        else { assert(b.bytesused==w*h*2); assert(letterbox(data,w,h)); }
        uint64_t hash=14695981039346656037ULL;
        for (unsigned j=0;j<b.bytesused;j++) { hash^=data[j]; hash*=1099511628211ULL; }
        if (!i) first_hash=hash; else if (hash!=first_hash) changed++;
        if (b.bytesused<min_size) min_size=b.bytesused;
        if (b.bytesused>max_size) max_size=b.bytesused;
        call(fd,VIDIOC_QBUF,&b);
    }
    double fps=(frames-1)*1000000.0/(last-first);
    assert(fps<=rate*1.05); /* finite-window tolerance; slower source is allowed */
    call(fd,VIDIOC_STREAMOFF,&type);
    for (unsigned i=0;i<6;i++) assert(!munmap(maps[i],lengths[i]));
    close(fd);
    printf("{\"profile\":\"%s\",\"width\":%u,\"height\":%u,\"requested_fps\":%u,"
           "\"frames\":%u,\"buffers\":6,\"fps\":%.3f,\"first_timestamp_us\":%llu,"
           "\"last_timestamp_us\":%llu,\"min_bytes\":%u,\"max_bytes\":%u,\"frames_different_from_first\":%u}\n",
           argv[3],w,h,rate,frames,fps,(unsigned long long)first,(unsigned long long)last,min_size,max_size,changed);
    return 0;
}