// The few system calls Blood 0.0.23 has no binding for, chiefly passing a file
// descriptor over a Unix socket. Each function returns a negated errno on
// failure.
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <spawn.h>
#include <signal.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/types.h>
#include <sys/uio.h>
#include <sys/wait.h>
#include <unistd.h>

#ifndef MSG_NOSIGNAL
#define MSG_NOSIGNAL 0
#endif

extern char **environ;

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

// Run `qs ipc --pid PID call notifications probe` and copy what it prints, at
// most `len` bytes, into `out`. Returns how much, or a negated errno. The child
// is killed if it has not finished within `timeout_ms`. Its input, output and
// errors are kept from the agent's own, which carry the stream.
int64_t wb_shell_probe(int32_t pid, uint8_t *out, size_t len, int32_t timeout_ms) {
    int ends[2];
#ifdef __linux__
    if (pipe2(ends, O_CLOEXEC) < 0) return -errno;
#else
    if (pipe(ends) < 0) return -errno;
    fcntl(ends[0], F_SETFD, FD_CLOEXEC);
    fcntl(ends[1], F_SETFD, FD_CLOEXEC);
#endif
    char number[16];
    snprintf(number, sizeof(number), "%d", pid);
    char *argv[] = {"qs", "ipc", "--pid", number, "call", "notifications", "probe", NULL};
    posix_spawn_file_actions_t actions;
    posix_spawn_file_actions_init(&actions);
    posix_spawn_file_actions_addopen(&actions, 0, "/dev/null", O_RDONLY, 0);
    posix_spawn_file_actions_adddup2(&actions, ends[1], 1);
    posix_spawn_file_actions_addopen(&actions, 2, "/dev/null", O_WRONLY, 0);
    pid_t child;
    int error = posix_spawnp(&child, "qs", &actions, NULL, argv, environ);
    posix_spawn_file_actions_destroy(&actions);
    close(ends[1]);
    if (error != 0) {
        close(ends[0]);
        return -error;
    }
    struct timespec start, now;
    clock_gettime(CLOCK_MONOTONIC, &start);
    size_t done = 0;
    int finished = 0;
    while (done < len) {
        clock_gettime(CLOCK_MONOTONIC, &now);
        int64_t left = timeout_ms - ((int64_t)(now.tv_sec - start.tv_sec) * 1000 +
                                     (now.tv_nsec - start.tv_nsec) / 1000000);
        if (left <= 0) break;
        struct pollfd ready = {.fd = ends[0], .events = POLLIN};
        int polled = poll(&ready, 1, (int)left);
        if (polled < 0 && errno == EINTR) continue;
        if (polled <= 0) break;
        ssize_t n = read(ends[0], out + done, len - done);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) {
            finished = n == 0;
            break;
        }
        done += (size_t)n;
    }
    close(ends[0]);
    if (!finished) kill(child, SIGKILL);
    while (waitpid(child, NULL, 0) < 0 && errno == EINTR) {
    }
    return finished ? (int64_t)done : -ETIMEDOUT;
}

// The C library's wording for an errno value, without a terminator.
uint64_t wb_strerror(int32_t code, uint8_t *out, size_t len) {
    const char *text = strerror(code);
    size_t n = strlen(text);
    if (n > len) n = len;
    memcpy(out, text, n);
    return n;
}
