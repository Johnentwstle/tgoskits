#define _GNU_SOURCE
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <sys/socket.h>
#include <sys/syscall.h>
#include <unistd.h>

struct request {
    char name[16];
    union {
        uint32_t mode;
        struct {
            void *pointer;
            uint16_t length, flags;
        } point;
        uint8_t bytes[16];
    } data;
};

static int check(int fd, unsigned cmd, struct request *req, int expected)
{
    errno = 0;
    long ret = syscall(SYS_ioctl, fd, cmd, req);
    if (ret == (expected ? -1 : 0) && errno == expected)
        return 0;
    fprintf(stderr, "WEXT cmd=%#x returned %ld errno=%d expected=%d\n",
            cmd, ret, errno, expected);
    return 1;
}

int main(void)
{
    int fd = socket(AF_INET, SOCK_DGRAM, 0);
    if (fd < 0)
        return 1;
    struct request mode = {.name = "wext-missing", .data.mode = 2};
    struct request off = {.name = "wext-missing"};
    struct request loopback = {.name = "lo"};
    uint8_t stats[32] = {0};
    struct request point = {.name = "lo", .data.point = {stats, sizeof(stats), 0}};
    /* A missing device takes precedence over a null statistics pointer.
       Existing non-wireless devices cannot supply station information. */
    if (check(fd, 0x8b15, &off, ENODEV) ||
        check(fd, 0x8b21, &off, ENODEV) ||
        check(fd, 0x8b0f, &off, ENODEV) ||
        check(fd, 0x8b15, &loopback, EOPNOTSUPP) ||
        check(fd, 0x8b21, &loopback, EOPNOTSUPP) ||
        check(fd, 0x8b0f, &loopback, EFAULT) ||
        check(fd, 0x8b0f, &point, EOPNOTSUPP)) {
        close(fd);
        return 1;
    }
    /* An incomplete transaction fails before dispatch. Only a deliberate
       ESSID off reaches device lookup, and commit consumes the transaction. */
    int failed = check(fd, 0x8b06, &mode, 0) ||
                 check(fd, 0x8b00, &off, EINVAL) ||
                 check(fd, 0x8b06, &mode, 0) ||
                 check(fd, 0x8b1a, &off, 0) ||
                 check(fd, 0x8b00, &off, ENODEV) ||
                 check(fd, 0x8b00, &off, EINVAL);
    close(fd);
    if (failed)
        return 1;
    puts("TEST PASSED");
    return 0;
}
