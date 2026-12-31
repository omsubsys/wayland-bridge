// The few system calls Blood 0.0.23 has no binding for, chiefly passing a file
// descriptor over a Unix socket. Each function returns a negated errno on
// failure.
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/types.h>
#include <sys/uio.h>
#include <unistd.h>

#ifndef MSG_NOSIGNAL
#define MSG_NOSIGNAL 0
#endif

// Send what of `data` fits without waiting, attaching `fd` to the first byte
// unless it is negative.
int64_t wb_send(int32_t sock, const uint8_t *data, size_t len, int32_t fd) {
    struct iovec part = {.iov_base = (void *)data, .iov_len = len};
    struct msghdr message = {.msg_iov = &part, .msg_iovlen = 1};
    union {
        struct cmsghdr align;
        char bytes[CMSG_SPACE(sizeof(int))];
    } control;
    if (fd >= 0) {
        memset(&control, 0, sizeof(control));
        message.msg_control = control.bytes;
        message.msg_controllen = sizeof(control.bytes);
        struct cmsghdr *header = CMSG_FIRSTHDR(&message);
        header->cmsg_level = SOL_SOCKET;
        header->cmsg_type = SCM_RIGHTS;
        header->cmsg_len = CMSG_LEN(sizeof(int));
        int descriptor = fd;
        memcpy(CMSG_DATA(header), &descriptor, sizeof(int));
    }
    ssize_t sent;
    do {
        sent = sendmsg(sock, &message, MSG_NOSIGNAL | MSG_DONTWAIT);
    } while (sent < 0 && errno == EINTR);
    return sent < 0 ? -errno : sent;
}

// Read what is waiting, with any descriptors passed alongside. `fds` is given
// their count and then each, as native 32-bit integers.
int64_t wb_recv(int32_t sock, uint8_t *data, size_t len, uint8_t *fds, size_t room) {
    struct iovec part = {.iov_base = data, .iov_len = len};
    union {
        struct cmsghdr align;
        char bytes[CMSG_SPACE(sizeof(int) * 28)];
    } control;
    struct msghdr message = {
        .msg_iov = &part,
        .msg_iovlen = 1,
        .msg_control = control.bytes,
        .msg_controllen = sizeof(control.bytes),
    };
    int flags = 0;
#ifdef MSG_CMSG_CLOEXEC
    flags |= MSG_CMSG_CLOEXEC;
#endif
    ssize_t received = recvmsg(sock, &message, flags);
    if (received < 0) return -errno;
    int32_t count = 0;
    for (struct cmsghdr *header = CMSG_FIRSTHDR(&message); header;
         header = CMSG_NXTHDR(&message, header)) {
        if (header->cmsg_level != SOL_SOCKET || header->cmsg_type != SCM_RIGHTS) continue;
        size_t passed = (header->cmsg_len - CMSG_LEN(0)) / sizeof(int);
        for (size_t i = 0; i < passed; i++) {
            int descriptor;
            memcpy(&descriptor, CMSG_DATA(header) + i * sizeof(int), sizeof(int));
            if ((size_t)(count + 2) * 4 > room) {
                close(descriptor);
                continue;
            }
            count++;
            memcpy(fds + count * 4, &descriptor, 4);
        }
    }
    memcpy(fds, &count, 4);
    return received;
}

// A pipe, neither end inherited: the reading end, which does not block, then
// the writing end, as native 32-bit integers.
int32_t wb_pipe(uint8_t *out, size_t len) {
    int ends[2];
    if (len < 8) return -EINVAL;
    if (pipe(ends) < 0) return -errno;
    fcntl(ends[0], F_SETFD, FD_CLOEXEC);
    fcntl(ends[1], F_SETFD, FD_CLOEXEC);
    fcntl(ends[0], F_SETFL, O_NONBLOCK);
    memcpy(out, &ends[0], 4);
    memcpy(out + 4, &ends[1], 4);
    return 0;
}

// An anonymous shared-memory file of `size` bytes.
int32_t wb_shm(uint64_t size) {
#ifdef __linux__
    int fd = memfd_create("wayland-bridge", MFD_CLOEXEC);
#else
    char path[] = "/tmp/wayland-bridge.XXXXXX";
    int fd = mkstemp(path);
    if (fd >= 0) unlink(path);
#endif
    if (fd < 0) return -errno;
    if (ftruncate(fd, (off_t)size) < 0) {
        int error = errno;
        close(fd);
        return -error;
    }
    return fd;
}

int32_t wb_write_shm(int32_t fd, const uint8_t *data, size_t len) {
    size_t done = 0;
    while (done < len) {
        ssize_t n = pwrite(fd, data + done, len - done, (off_t)done);
        if (n < 0 && errno == EINTR) continue;
        if (n < 0) return -errno;
        done += (size_t)n;
    }
    return 0;
}

// Whether a signal was already ignored when the agent started, as under nohup.
int32_t wb_ignored(int32_t signal_number) {
    struct sigaction old;
    if (sigaction(signal_number, NULL, &old) < 0) return 0;
    return old.sa_handler == SIG_IGN;
}

// Die by `signal_number`, after cleanup, as an unhandled signal would.
void wb_raise(int32_t signal_number) {
    signal(signal_number, SIG_DFL);
    sigset_t set;
    sigemptyset(&set);
    sigaddset(&set, signal_number);
    sigprocmask(SIG_UNBLOCK, &set, NULL);
    raise(signal_number);
    _exit(128 + signal_number);
}

// The C library's wording for an errno value, without a terminator.
uint64_t wb_strerror(int32_t code, uint8_t *out, size_t len) {
    const char *text = strerror(code);
    size_t n = strlen(text);
    if (n > len) n = len;
    memcpy(out, text, n);
    return n;
}
