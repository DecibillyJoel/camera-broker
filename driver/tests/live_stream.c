/* SPDX-License-Identifier: GPL-2.0-or-later */
/* OPT-IN: synthetic ABI3 producer. Requires an already loaded isolated module
 * and stopped broker service. No physical-device access or module management. */
#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>
#include <linux/videodev2.h>
#include "camera_broker.h"

static const enum v4l2_buf_type type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
struct reader {
	int fd;
	unsigned count;
	struct v4l2_format fmt;
	void *maps[CB_MAX_BUFFERS];
	size_t lengths[CB_MAX_BUFFERS];
};

static void call(int fd, unsigned long cmd, void *arg)
{
	if (ioctl(fd, cmd, arg)) {
		fprintf(stderr, "ioctl %#lx: %s\n", cmd, strerror(errno));
		abort();
	}
}

static void fails(int fd, unsigned long cmd, void *arg, int error)
{
	int ret = ioctl(fd, cmd, arg);
	if (ret != -1 || errno != error) {
		fprintf(stderr, "ioctl %#lx expected %d got %d/%d\n", cmd, error, ret, errno);
		abort();
	}
}

static uint64_t now(void)
{
	struct timespec ts;
	assert(!clock_gettime(CLOCK_MONOTONIC, &ts));
	return (uint64_t)ts.tv_sec * 1000000000 + ts.tv_nsec;
}

static struct cb_clients snapshot(int service)
{
	struct cb_clients s = {0};
	call(service, CB_IOC_CLIENTS, &s);
	assert(!s.reserved && s.count <= CB_MAX_CLIENTS);
	return s;
}

static struct cb_client client_for(int service, unsigned width)
{
	struct cb_clients s = snapshot(service);
	for (unsigned i = 0; i < s.count; i++)
		if (s.clients[i].width == width)
			return s.clients[i];
	abort();
}

static struct cb_frame frame_for(struct cb_client c, void *data, unsigned size, uint64_t ts)
{
	return (struct cb_frame) {
		.id=c.id, .generation=c.generation, .timestamp_ns=ts,
		.data=(uintptr_t)data, .bytesused=size,
	};
}

static int open_video(const char *path, bool blocking)
{
	struct v4l2_capability cap = {0};
	int fd = open(path, O_RDWR | O_CLOEXEC | (blocking ? 0 : O_NONBLOCK));
	assert(fd >= 0);
	call(fd, VIDIOC_QUERYCAP, &cap);
	/* Refuse to use an unrelated/physical video device. */
	assert(!strcmp((char *)cap.driver, "camera_broker_v"));
	assert(!strcmp((char *)cap.bus_info, "platform:camera-broker"));
	assert(!(cap.capabilities & V4L2_CAP_VIDEO_OUTPUT));
	assert((cap.device_caps & (V4L2_CAP_VIDEO_CAPTURE | V4L2_CAP_STREAMING |
		V4L2_CAP_READWRITE)) == (V4L2_CAP_VIDEO_CAPTURE | V4L2_CAP_STREAMING |
		V4L2_CAP_READWRITE));
	return fd;
}

static void set_format(int fd, unsigned width, unsigned height, unsigned fourcc)
{
	struct v4l2_format f = {.type=type};
	f.fmt.pix.width=width; f.fmt.pix.height=height; f.fmt.pix.pixelformat=fourcc;
	call(fd, VIDIOC_S_FMT, &f);
	assert(f.fmt.pix.width==width && f.fmt.pix.height==height);
	assert(f.fmt.pix.pixelformat==fourcc);
}

static void queue_index(struct reader *r, unsigned index)
{
	struct v4l2_buffer b = {.type=type,.memory=V4L2_MEMORY_MMAP,.index=index};
	call(r->fd, VIDIOC_QBUF, &b);
}

static struct v4l2_buffer dequeue(struct reader *r)
{
	struct v4l2_buffer b = {.type=type,.memory=V4L2_MEMORY_MMAP};
	call(r->fd, VIDIOC_DQBUF, &b);
	assert(b.index < r->count && b.bytesused <= r->fmt.fmt.pix.sizeimage);
	assert(!(b.flags & V4L2_BUF_FLAG_ERROR));
	assert((b.flags & V4L2_BUF_FLAG_TIMESTAMP_MASK) == V4L2_BUF_FLAG_TIMESTAMP_MONOTONIC);
	return b;
}

static struct reader reader_open(const char *path, unsigned w, unsigned h,
				 unsigned fourcc, unsigned fps)
{
	struct reader r = {.fd=open_video(path, false),.fmt={.type=type}};
	struct v4l2_requestbuffers req = {.count=6,.type=type,.memory=V4L2_MEMORY_MMAP};
	struct v4l2_streamparm parm = {.type=type};
	call(r.fd, VIDIOC_G_FMT, &r.fmt);
	assert(r.fmt.fmt.pix.width==2560 && r.fmt.fmt.pix.height==1440);
	assert(r.fmt.fmt.pix.pixelformat==V4L2_PIX_FMT_YUYV);
	set_format(r.fd, w, h, fourcc);
	parm.parm.capture.timeperframe=(struct v4l2_fract){1,fps};
	call(r.fd, VIDIOC_S_PARM, &parm);
	call(r.fd, VIDIOC_G_FMT, &r.fmt);
	call(r.fd, VIDIOC_REQBUFS, &req);
	assert(req.count==6); r.count=req.count;
	assert(req.capabilities & V4L2_BUF_CAP_SUPPORTS_MMAP);
	assert(!(req.capabilities & (V4L2_BUF_CAP_SUPPORTS_USERPTR |
		V4L2_BUF_CAP_SUPPORTS_DMABUF | V4L2_BUF_CAP_SUPPORTS_ORPHANED_BUFS)));
	fails(r.fd, VIDIOC_S_FMT, &r.fmt, EBUSY);
	fails(r.fd, VIDIOC_S_PARM, &parm, EBUSY);
	for (unsigned i=0; i<r.count; i++) {
		struct v4l2_buffer b={.type=type,.memory=V4L2_MEMORY_MMAP,.index=i};
		call(r.fd, VIDIOC_QUERYBUF, &b);
		r.lengths[i]=b.length;
		r.maps[i]=mmap(NULL,b.length,PROT_READ|PROT_WRITE,MAP_SHARED,r.fd,b.m.offset);
		assert(r.maps[i]!=MAP_FAILED);
	}
	/* Typical preview sequence: STREAMON before the first QBUF. */
	call(r.fd, VIDIOC_STREAMON, (void *)&type);
	for (unsigned i=0; i<r.count; i++) queue_index(&r,i);
	return r;
}

static void unmap_reader(struct reader *r)
{
	for (unsigned i=0; i<r->count; i++)
		assert(!munmap(r->maps[i],r->lengths[i]));
}

static void close_reader(struct reader *r)
{
	call(r->fd, VIDIOC_STREAMOFF, (void *)&type);
	unmap_reader(r);
	assert(!close(r->fd));
}

struct waiter { int fd, result, error; atomic_bool started, finished; bool readmode; };
static void *wait_frame(void *arg)
{
	struct waiter *w=arg;
	struct v4l2_buffer b={.type=type,.memory=V4L2_MEMORY_MMAP};
	unsigned char *data=malloc(CB_FRAME_BYTES);
	assert(data);
	atomic_store(&w->started,true);
	w->result=w->readmode ? (int)read(w->fd,data,CB_FRAME_BYTES) : ioctl(w->fd,VIDIOC_DQBUF,&b);
	w->error=errno;
	free(data);
	atomic_store(&w->finished,true);
	return NULL;
}

static void join(pthread_t thread)
{
	struct timespec limit;
	clock_gettime(CLOCK_REALTIME,&limit); limit.tv_sec+=3;
	assert(!pthread_timedjoin_np(thread,NULL,&limit));
}

static void wait_started(struct waiter *w)
{
	while (!atomic_load(&w->started)) usleep(1000);
	usleep(30000);
	assert(!atomic_load(&w->finished));
}

static void noop(int sig) { (void)sig; }

/* Discrete sizing is the only form Chromium's V4L2 factory accepts. */
static unsigned enum_frame_sizes(int fd, uint32_t fourcc, uint32_t want_w,
		uint32_t want_h, bool *found)
{
	struct v4l2_frmsizeenum s = { .pixel_format = fourcc };
	unsigned count = 0;

	*found = false;
	while (!ioctl(fd, VIDIOC_ENUM_FRAMESIZES, &s)) {
		assert(s.type == V4L2_FRMSIZE_TYPE_DISCRETE);
		if (s.discrete.width == want_w && s.discrete.height == want_h)
			*found = true;
		s.index = ++count;
	}
	return count;
}

static void format_tests(const char *path)
{
	int fd=open_video(path,false);
	struct v4l2_format f={.type=type};
	struct v4l2_streamparm p={.type=type};
	struct v4l2_fmtdesc desc={.type=type,.index=1};
	struct v4l2_frmsizeenum sizes={.pixel_format=V4L2_PIX_FMT_MJPEG};
	struct v4l2_frmivalenum iv={.pixel_format=V4L2_PIX_FMT_YUYV,.width=640,.height=480};
	f.fmt.pix.width=641; f.fmt.pix.height=99999; f.fmt.pix.pixelformat=0;
	call(fd,VIDIOC_TRY_FMT,&f);
	assert(f.fmt.pix.width==640 && f.fmt.pix.height==1440);
	assert(f.fmt.pix.pixelformat==V4L2_PIX_FMT_YUYV);
	call(fd,VIDIOC_ENUM_FMT,&desc);
	assert(desc.pixelformat==V4L2_PIX_FMT_MJPEG && (desc.flags & V4L2_FMT_FLAG_COMPRESSED));
	assert(desc.description[0]);
	unsigned sizes_n;
	bool found;
	sizes_n=enum_frame_sizes(fd,V4L2_PIX_FMT_MJPEG,2560,1440,&found);
	assert(found && sizes_n>=4 && sizes_n<=64);
	assert(enum_frame_sizes(fd,V4L2_PIX_FMT_YUYV,1920,1080,&found) && found);
	assert(enum_frame_sizes(fd,V4L2_PIX_FMT_YUYV,1280,720,&found) && found);
	assert(enum_frame_sizes(fd,V4L2_PIX_FMT_MJPEG,960,540,&found) && found);
	assert(enum_frame_sizes(fd,V4L2_PIX_FMT_YUYV,640,480,&found) && found);
	assert(enum_frame_sizes(fd,V4L2_PIX_FMT_MJPEG,640,360,&found) && found);
	assert(enum_frame_sizes(fd,V4L2_PIX_FMT_YUYV,320,240,&found) && found);
	assert(enum_frame_sizes(fd,V4L2_PIX_FMT_MJPEG,160,120,&found) && found);
	assert(enum_frame_sizes(fd,V4L2_PIX_FMT_YUYV,1281,720,&found) && !found);
	assert(enum_frame_sizes(fd,V4L2_PIX_FMT_YUYV,640,481,&found) && !found);
	sizes.pixel_format=V4L2_PIX_FMT_YUYV;
	sizes.index=sizes_n;
	fails(fd,VIDIOC_ENUM_FRAMESIZES,&sizes,EINVAL);
	call(fd,VIDIOC_ENUM_FRAMEINTERVALS,&iv);
	assert(iv.type==V4L2_FRMIVAL_TYPE_CONTINUOUS);
	p.parm.capture.timeperframe=(struct v4l2_fract){1001,30000};
	call(fd,VIDIOC_S_PARM,&p);
	assert(p.parm.capture.timeperframe.numerator==1001 && p.parm.capture.timeperframe.denominator==30000);
	p.parm.capture.timeperframe=(struct v4l2_fract){1,1000}; call(fd,VIDIOC_S_PARM,&p);
	assert(p.parm.capture.timeperframe.denominator==30);
	p.parm.capture.timeperframe=(struct v4l2_fract){2,1}; call(fd,VIDIOC_S_PARM,&p);
	assert(p.parm.capture.timeperframe.numerator==1 && p.parm.capture.timeperframe.denominator==1);
	struct v4l2_requestbuffers req={.count=1,.type=type,.memory=V4L2_MEMORY_USERPTR};
	fails(fd,VIDIOC_REQBUFS,&req,EINVAL);
	req.memory=V4L2_MEMORY_DMABUF; fails(fd,VIDIOC_REQBUFS,&req,EINVAL);
	assert(write(fd,"x",1)==-1);
	close(fd);
}

static void independent_queues(int service, const char *path)
{
	struct reader a=reader_open(path,640,480,V4L2_PIX_FMT_YUYV,30);
	struct reader b=reader_open(path,320,240,V4L2_PIX_FMT_MJPEG,10);
	struct cb_client ca=client_for(service,640), cb=client_for(service,320);
	unsigned char *pixels=malloc(ca.sizeimage), jpeg[1024];
	struct cb_frame f;
	uint64_t base=now()-10000000000ULL;
	assert(pixels && ca.id!=cb.id && snapshot(service).count==2);
	assert(cb.interval_denominator==10 && cb.pixel_format==V4L2_PIX_FMT_MJPEG);
	memset(pixels,0x11,ca.sizeimage); memset(jpeg,0x22,sizeof(jpeg));
	/* JPEG syntax is producer responsibility; driver transports opaque bytes. */
	f=frame_for(ca,pixels,ca.sizeimage,base); call(service,CB_IOC_SUBMIT,&f);
	fails(service,CB_IOC_SUBMIT,&f,EAGAIN); /* duplicate timestamp */
	struct v4l2_buffer held=dequeue(&a);
	assert(held.sequence==0 && held.bytesused==ca.sizeimage);
	assert(((unsigned char *)a.maps[held.index])[0]==0x11);
	f=frame_for(cb,jpeg,sizeof(jpeg),base); call(service,CB_IOC_SUBMIT,&f);
	struct v4l2_buffer jb=dequeue(&b);
	assert(jb.bytesused==sizeof(jpeg) && !memcmp(b.maps[jb.index],jpeg,sizeof(jpeg)));
	queue_index(&b,jb.index);
	f.timestamp_ns=base+33333333; fails(service,CB_IOC_SUBMIT,&f,EAGAIN);
	f.timestamp_ns=base+100000000; call(service,CB_IOC_SUBMIT,&f);
	jb=dequeue(&b); queue_index(&b,jb.index);
	/* A dequeued frame remains byte-stable while all five other slots fill. */
	memset(pixels,0x33,ca.sizeimage);
	for (unsigned i=1;i<6;i++) {
		f=frame_for(ca,pixels,ca.sizeimage,base+(uint64_t)i*33333334);
		call(service,CB_IOC_SUBMIT,&f);
	}
	f.timestamp_ns=base+200000004; fails(service,CB_IOC_SUBMIT,&f,EAGAIN);
	for (unsigned i=0;i<ca.sizeimage;i++) assert(((unsigned char *)a.maps[held.index])[i]==0x11);
	/* Full A cannot block B. */
	f=frame_for(cb,jpeg,sizeof(jpeg),base+200000000); call(service,CB_IOC_SUBMIT,&f);
	jb=dequeue(&b); queue_index(&b,jb.index);
	for (unsigned i=1;i<6;i++) { struct v4l2_buffer ab=dequeue(&a); queue_index(&a,ab.index); }
	queue_index(&a,held.index);
	/* Partial producer usercopy must not publish, consume a slot or sequence. */
	long page=sysconf(_SC_PAGESIZE);
	size_t span=(ca.sizeimage+(size_t)page-1)&~((size_t)page-1);
	unsigned char *fault=mmap(NULL,span,PROT_READ|PROT_WRITE,MAP_PRIVATE|MAP_ANONYMOUS,-1,0);
	assert(fault!=MAP_FAILED); memset(fault,0x77,span);
	assert(!mprotect(fault+page,span-page,PROT_NONE));
	f=frame_for(ca,fault,ca.sizeimage,base+300000000);
	fails(service,CB_IOC_SUBMIT,&f,EFAULT);
	struct v4l2_buffer empty={.type=type,.memory=V4L2_MEMORY_MMAP};
	fails(a.fd,VIDIOC_DQBUF,&empty,EAGAIN);
	assert(!munmap(fault,span));
	f.data=(uintptr_t)pixels; call(service,CB_IOC_SUBMIT,&f);
	struct v4l2_buffer ab=dequeue(&a); assert(ab.sequence==6); queue_index(&a,ab.index);
	/* Both stopped and restarted generations reject old pipeline work. */
	call(a.fd,VIDIOC_STREAMOFF,(void *)&type);
	fails(service,CB_IOC_SUBMIT,&f,ESTALE);
	assert(snapshot(service).count==1);
	call(a.fd,VIDIOC_STREAMON,(void *)&type);
	for (unsigned i=0;i<a.count;i++) queue_index(&a,i);
	struct cb_client next=client_for(service,640);
	assert(next.id==ca.id && next.generation!=ca.generation);
	fails(service,CB_IOC_SUBMIT,&f,ESTALE);
	f.generation=next.generation; call(service,CB_IOC_SUBMIT,&f);
	ab=dequeue(&a); assert(ab.sequence==0);
	/* mmap survives close, and REQBUFS does not orphan existing mappings. */
	call(a.fd,VIDIOC_STREAMOFF,(void *)&type);
	struct v4l2_requestbuffers req={.type=type,.memory=V4L2_MEMORY_MMAP};
	fails(a.fd,VIDIOC_REQBUFS,&req,EBUSY);
	assert(!close(a.fd));
	assert(((unsigned char *)a.maps[ab.index])[0]==0x33);
	unmap_reader(&a);
	fails(service,CB_IOC_SUBMIT,&f,ESTALE);
	close_reader(&b); free(pixels);
	assert(snapshot(service).count==0);
}

static int blocking_tests(int service, const char *path, const char *endpoint)
{
	struct reader r=reader_open(path,640,480,V4L2_PIX_FMT_YUYV,30);
	struct cb_client c=client_for(service,640);
	pthread_t thread;
	assert(!fcntl(r.fd,F_SETFL,fcntl(r.fd,F_GETFL)&~O_NONBLOCK));
	struct waiter w={.fd=r.fd};
	assert(!pthread_create(&thread,NULL,wait_frame,&w)); wait_started(&w);
	call(r.fd,VIDIOC_STREAMOFF,(void *)&type);
	join(thread); assert(w.result==-1 && w.error==EINVAL);
	call(r.fd,VIDIOC_STREAMON,(void *)&type);
	for(unsigned i=0;i<r.count;i++) queue_index(&r,i);
	c=client_for(service,640);
	w=(struct waiter){.fd=r.fd};
	assert(!pthread_create(&thread,NULL,wait_frame,&w)); wait_started(&w);
	/* Producer disconnect does not cancel independent client queues; reconnect
	 * discovers them, then unblocks the existing waiter with a real frame. */
	close(service);
	usleep(30000); assert(!atomic_load(&w.finished));
	service=open(endpoint,O_RDWR|O_NONBLOCK|O_CLOEXEC); assert(service>=0);
	struct cb_client resumed=client_for(service,640);
	assert(resumed.id==c.id && resumed.generation==c.generation);
	unsigned char *pixels=calloc(1,c.sizeimage); assert(pixels);
	struct cb_frame f=frame_for(c,pixels,c.sizeimage,now());
	call(service,CB_IOC_SUBMIT,&f); join(thread); assert(w.result==0);
	free(pixels); close_reader(&r);
	return service;
}

static void read_poll_tests(int service, const char *path)
{
	int fd=open_video(path,false);
	struct pollfd p={.fd=fd,.events=POLLPRI};
	assert(poll(&p,1,0)==0 && snapshot(service).count==0);
	p.events=POLLIN; assert(poll(&p,1,0)==0);
	struct cb_client c=client_for(service,2560);
	assert(snapshot(service).count==1);
	unsigned char *pixels=malloc(c.sizeimage), *output=malloc(c.sizeimage);
	assert(pixels && output); memset(pixels,0x58,c.sizeimage);
	assert(read(fd,output,c.sizeimage)==-1 && errno==EAGAIN);
	struct cb_frame f=frame_for(c,pixels,c.sizeimage,now());
	call(service,CB_IOC_SUBMIT,&f);
	assert(poll(&p,1,1000)==1 && p.revents&POLLIN);
	assert(read(fd,output,c.sizeimage)==(ssize_t)c.sizeimage);
	assert(!memcmp(pixels,output,c.sizeimage));
	close(fd); assert(snapshot(service).count==0);
	/* read itself initiates streaming; a signal cancels standard vb2 read.
	 * close from another thread drops its fd ref, not the syscall's VFS ref. */
	fd=open_video(path,true);
	struct waiter w={.fd=fd,.readmode=true}; pthread_t thread;
	assert(!pthread_create(&thread,NULL,wait_frame,&w)); wait_started(&w);
	assert(snapshot(service).count==1);
	assert(!close(fd));
	assert(!pthread_kill(thread,SIGUSR1)); join(thread);
	assert(w.result==-1 && w.error==EINTR);
	assert(snapshot(service).count==0);
	free(output); free(pixels);
}

static void memory_tests(int service, const char *path)
{
	int fds[CB_MAX_CLIENTS];
	struct reader retained[CB_MAX_CLIENTS] = {0};
	uint64_t total=0;
	unsigned opened=0;
	long page=sysconf(_SC_PAGESIZE);
	unsigned capacity=CB_MJPEG_CAPACITY(CB_FRAME_WIDTH,CB_FRAME_HEIGHT);
	uint64_t aligned=(capacity+(uint64_t)page-1)&~((uint64_t)page-1);
	bool exhausted=false;
	for (unsigned i=0;i<CB_MAX_CLIENTS;i++) {
		struct v4l2_requestbuffers req={.count=32,.type=type,.memory=V4L2_MEMORY_MMAP};
		int fd=open_video(path,false); fds[opened++]=fd;
		set_format(fd,CB_FRAME_WIDTH,CB_FRAME_HEIGHT,V4L2_PIX_FMT_MJPEG);
		int ret=ioctl(fd,VIDIOC_REQBUFS,&req);
		if (ret) { assert(errno==ENOMEM); exhausted=true; break; }
		assert(req.count>0 && req.count<=CB_MAX_BUFFERS);
		assert((req.count+1)*aligned<=CB_CLIENT_MEMORY_LIMIT);
		total+=(req.count+1)*aligned;
		assert(total<=CB_TOTAL_MEMORY_LIMIT);
		retained[i].fd=fd; retained[i].count=req.count;
		for(unsigned j=0;j<req.count;j++) {
			struct v4l2_buffer b={.type=type,.memory=V4L2_MEMORY_MMAP,.index=j};
			call(fd,VIDIOC_QUERYBUF,&b);
			retained[i].lengths[j]=b.length;
			retained[i].maps[j]=mmap(NULL,b.length,PROT_READ,MAP_SHARED,fd,b.m.offset);
			assert(retained[i].maps[j]!=MAP_FAILED);
		}
		/* Keeping these VMAs must continue consuming the global budget. */
		assert(!close(fd)); fds[i]=-1;
	}
	assert(exhausted && opened<=CB_MAX_CLIENTS);
	for (unsigned i=0;i<opened;i++) {
		if(fds[i]>=0) close(fds[i]);
		unmap_reader(&retained[i]);
	}
	/* Final VMA release restores enough budget for another six large frames. */
	struct reader r=reader_open(path,CB_FRAME_WIDTH,CB_FRAME_HEIGHT,V4L2_PIX_FMT_MJPEG,30);
	close_reader(&r); assert(snapshot(service).count==0);
	for (unsigned i=0;i<CB_MAX_CLIENTS;i++) fds[i]=open_video(path,false);
	int extra=open(path,O_RDWR|O_NONBLOCK); assert(extra==-1 && errno==EMFILE);
	for (unsigned i=0;i<CB_MAX_CLIENTS;i++) close(fds[i]);
}

int main(int argc, char **argv)
{
	if (argc!=4 || strcmp(argv[1],"--explicit-live-test")) {
		fprintf(stderr,"OPT-IN ONLY: %s --explicit-live-test /dev/camera-broker /dev/camera-broker-control\n",argv[0]);
		return 77;
	}
	alarm(30); /* bounded failure even if a kernel wait regresses */
	struct sigaction action={.sa_handler=noop}; sigemptyset(&action.sa_mask);
	assert(!sigaction(SIGUSR1,&action,NULL));
	int service=open(argv[3],O_RDWR|O_NONBLOCK|O_CLOEXEC); assert(service>=0);
	__u32 version=0; call(service,CB_IOC_VERSION,&version); assert(version==CB_ABI_VERSION);
	/* Unknown public/private commands must return, including from compat clients. */
	int probe=open_video(argv[2],false);
	fails(probe,_IO('V',BASE_VIDIOC_PRIVATE),NULL,ENOTTY);
	fails(probe,_IO('x',1),NULL,ENOTTY);
	close(probe);
	assert(snapshot(service).count==0);
	assert(write(service,"x",1)==-1);
	format_tests(argv[2]);
	independent_queues(service,argv[2]);
	service=blocking_tests(service,argv[2],argv[3]);
	read_poll_tests(service,argv[2]);
	memory_tests(service,argv[2]);
	close(service);
	puts("ABI3 synthetic queue/ownership/fault/generation/read/poll/close/reconnect/memory tests passed");
	return 0;
}
