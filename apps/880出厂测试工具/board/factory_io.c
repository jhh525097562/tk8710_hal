#define _DEFAULT_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <termios.h>
#include <time.h>
#include <unistd.h>

static long long monotonic_ms(void)
{
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return now.tv_sec * 1000LL + now.tv_nsec / 1000000;
}

static int valid_metric(const char* field)
{
    if (!field || *field < '0' || *field > '9') return 0;
    char* end;
    unsigned long value = strtoul(field, &end, 10);
    return value <= 255 && (*end == ' ' || *end == '\0');
}

static int query(int fd, const char* command, const char* prefix, long long end)
{
    tcflush(fd, TCIFLUSH);
    if (write(fd, command, strlen(command)) != (ssize_t)strlen(command)) return -1;
    char line[1024];
    size_t used = 0;
    while (monotonic_ms() < end) {
        struct pollfd item = { .fd = fd, .events = POLLIN };
        int remaining = (int)(end - monotonic_ms());
        if (remaining <= 0) break;
        int ready = poll(&item, 1, remaining);
        if (ready <= 0) break;
        char byte;
        if (read(fd, &byte, 1) != 1) break;
        if (byte == '\r') continue;
        if (byte != '\n') {
            if (used == sizeof(line) - 1) return -1;
            line[used++] = byte;
            continue;
        }
        line[used] = 0;
        printf("UART %s\n", line);
        if (!strncmp(line, prefix, strlen(prefix))) {
            if (!strcmp(prefix, "OK STATUS ")) {
                char* sats = strstr(line, " SATS=");
                char* snr = strstr(line, " SNR=");
                if (!valid_metric(sats ? sats + 6 : NULL) ||
                    !valid_metric(snr ? snr + 5 : NULL)) return -1;
            } else if (line[strlen(prefix)] == '\0' || line[strlen(prefix)] == ' ') {
                return -1;
            }
            printf("GPS %s\n", line);
            return 0;
        }
        if (!strncmp(line, "ERR", 3)) return -1;
        used = 0;
    }
    return -1;
}

static int gps(const char* device, unsigned int interval_ms, unsigned int timeout_ms)
{
    int fd = open(device, O_RDWR | O_NOCTTY | O_CLOEXEC);
    if (fd < 0) { perror(device); return 1; }
    struct termios saved;
    if (tcgetattr(fd, &saved)) { perror("tcgetattr"); close(fd); return 1; }
    struct termios serial = saved;
    cfmakeraw(&serial);
    serial.c_cflag &= ~(CSTOPB | PARENB | CRTSCTS | CSIZE);
    serial.c_cflag |= CS8 | CLOCAL | CREAD;
    serial.c_cc[VMIN] = 1;
    serial.c_cc[VTIME] = 0;
    cfsetispeed(&serial, B115200);
    cfsetospeed(&serial, B115200);
    if (tcsetattr(fd, TCSANOW, &serial)) { perror("tcsetattr"); close(fd); return 1; }
    int result = 1;
    int version_ok = 0;
    for (unsigned int attempt = 1; attempt <= 3; ++attempt) {
        printf("GPS_VERSION_QUERY attempt=%u/3\n", attempt);
        if (query(fd, "GET VERSION\n", "OK APP_VER=", monotonic_ms() + 2000) == 0) {
            version_ok = 1;
            break;
        }
    }
    if (version_ok) {
        long long end = monotonic_ms() + timeout_ms;
        int samples = 0;
        while (samples < 10 && monotonic_ms() < end) {
            long long query_end = monotonic_ms() + 2000;
            printf("GPS_QUERY monotonic_ms=%lld\n", monotonic_ms());
            if (query(fd, "GET STATUS\n", "OK STATUS ", query_end < end ? query_end : end) == 0) {
                samples++;
            }
            if (samples < 10 && monotonic_ms() + interval_ms < end) {
                usleep(interval_ms * 1000);
            } else {
                break;
            }
        }
        result = samples == 10 ? 0 : 1;
    } else {
        puts("GPS_VERSION_FAILED attempts=3");
    }
    if (tcsetattr(fd, TCSANOW, &saved)) result = 1;
    close(fd);
    return result;
}

static int scan(const char* command)
{
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) { perror("socket"); return 1; }
    struct sockaddr_un endpoint = {.sun_family = AF_UNIX, .sun_path = "/tmp/data_collect.sock"};
    struct timeval timeout = {.tv_sec = 4};
    if (setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) ||
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout)) ||
        connect(fd, (struct sockaddr*)&endpoint, sizeof(endpoint)) ||
        dprintf(fd, "%s\n", command) < 0) {
        perror("scan IPC");
        close(fd);
        return 1;
    }
    char reply[1024];
    ssize_t size = read(fd, reply, sizeof(reply));
    close(fd);
    if (size <= 0) return 1;
    fwrite(reply, 1, (size_t)size, stdout);
    return size >= 2 && !strncmp(reply, "OK", 2) ? 0 : 1;
}

int main(int argc, char** argv)
{
    if (argc == 3 && !strcmp(argv[1], "scan")) return scan(argv[2]);
    unsigned int interval, timeout;
    char extra;
    if (argc == 5 && !strcmp(argv[1], "gps") &&
        sscanf(argv[3], "%u%c", &interval, &extra) == 1 &&
        sscanf(argv[4], "%u%c", &timeout, &extra) == 1 &&
        interval >= 100 && interval <= 10000 && timeout >= 3000 && timeout <= 300000) {
        return gps(argv[2], interval, timeout);
    }
    return 2;
}
