#include "rf_debug.h"
#include "mac_msg_parser.h"
#include <errno.h>
#include <fcntl.h>
#include <math.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/prctl.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#ifndef RF_DEBUG_RUN
#define RF_DEBUG_RUN "/run/rf-debug"
#endif
#ifndef RF_DEBUG_DATA
#define RF_DEBUG_DATA "/userdata"
#endif
#define RUN RF_DEBUG_RUN
#define RESULTS RF_DEBUG_DATA "/rf-debug"
#define MANUAL RUN "/manual"
#define STOP RUN "/stop"
#define JOB RUN "/request.json"
#define STATUS RUN "/status.json"
#define OUTPUT RUN "/output.log"
#define LOCAL RUN "/local-config"
#define JOB_LOCK RUN "/job.lock"
#define RADIO_LOCK RUN "/radio.lock"
#define UPGRADE "/run/app-upgrade-maintenance"
#define SWEEP_POINTS 4096

static const int step_hz[] = {62500, 125000, 250000, 500000};
static const char *const acm_freqs[] = {"470000000", "490000000", "509000000"};
static const int groups_hz[] = {
    470300000, 472800000, 470800000, 473300000, 471300000,
    473800000, 471800000, 474300000, 472300000, 474800000
};

static struct json_object *get(struct json_object *obj, const char *key)
{
    struct json_object *value = NULL;
    json_object_object_get_ex(obj, key, &value);
    return value;
}

static const char *str(struct json_object *obj, const char *key)
{
    struct json_object *v = get(obj, key);
    return json_object_is_type(v, json_type_string) ? json_object_get_string(v) : "";
}

static int64_t num(struct json_object *obj, const char *key, int64_t lo, int64_t hi)
{
    struct json_object *v = get(obj, key);
    if (!json_object_is_type(v, json_type_int)) return -1;
    int64_t n = json_object_get_int64(v);
    return n >= lo && n <= hi ? n : -1;
}

static bool exists(const char *path)
{
    return access(path, F_OK) == 0;
}

static int atom(const char *path, const void *data, size_t size)
{
    char tmp[512];
    if (snprintf(tmp, sizeof(tmp), "%s.XXXXXX", path) >= (int)sizeof(tmp)) return -1;
    int fd = mkstemp(tmp);
    if (fd < 0) return -1;
    FILE *fp = fdopen(fd, "wb");
    int err = !fp;
    if (fp) {
        err = fwrite(data, 1, size, fp) != size || fflush(fp) || fsync(fd);
        if (fclose(fp)) err = 1;
    } else close(fd);
    if (!err && !rename(tmp, path)) return 0;
    unlink(tmp);
    return -1;
}

static int save_json(const char *path, struct json_object *obj)
{
    const char *text = json_object_to_json_string_ext(obj, JSON_C_TO_STRING_PLAIN);
    return atom(path, text, strlen(text));
}

static void state(const char *phase, const char *kind, int done, int total)
{
    struct json_object *obj = json_object_new_object();
    json_object_object_add(obj, "state", json_object_new_string(phase));
    json_object_object_add(obj, "mode", json_object_new_string(kind));
    json_object_object_add(obj, "done", json_object_new_int(done));
    json_object_object_add(obj, "total", json_object_new_int(total));
    save_json(STATUS, obj);
    json_object_put(obj);
}

static bool local_config(struct json_object *job, NsConfigDown_t *cfg)
{
    int group = num(job, "group", 1, 10), column = num(job, "channel", 1, 8);
    if (group < 0 || column < 0) return false;
    cfg->msg_type = MSG_TYPE_NS_CONFIG_DOWN;
    cfg->freq = groups_hz[group - 1] + (column - 1) * 5000000 + 8000;
    cfg->nwk_num = num(job, "nwk_num", 0, 31);
    cfg->tdd_num = num(job, "tdd_num", 1, 255);
    cfg->slot_cfg = num(job, "slot_cfg", 0, 0);
    cfg->gps_enable = num(job, "gps_enable", 0, 1);
    struct json_object *rates = get(job, "rate_cfgs");
    if (!json_object_is_type(rates, json_type_array)) return false;
    cfg->rate_num = json_object_array_length(rates);
    if (cfg->nwk_num < 0 || cfg->tdd_num < 0 || cfg->slot_cfg < 0 || cfg->gps_enable < 0 ||
        cfg->rate_num < 1 || cfg->rate_num > 4) return false;
    unsigned used = 0;
    for (int i = 0; i < cfg->rate_num; ++i) {
        struct json_object *row = json_object_array_get_idx(rates, i);
        int rate = num(row, "rate", 0, 7);
        int up = num(row, "uplink_pkt", 0, 16), down = num(row, "downlink_pkt", 0, 16);
        if (rate < 0 || up < 0 || down < 0 || (used & (1u << rate))) return false;
        used |= 1u << rate;
        cfg->rate_cfgs[i].rate = rate;
        cfg->rate_cfgs[i].uplink_pkt = up;
        cfg->rate_cfgs[i].downlink_pkt = down;
    }
    return true;
}

static bool valid_job(struct json_object *job)
{
    const char *kind = str(job, "mode");
    if (!strcmp(kind, "manual")) return true;
    if (!strcmp(kind, "acm"))
        return !get(job, "frequency") || num(job, "frequency", 0, 3) >= 0;
    if (!strcmp(kind, "normal")) {
        NsConfigDown_t cfg = {0};
        return local_config(job, &cfg);
    }
    if (!strcmp(kind, "tx") || !strcmp(kind, "rx")) {
        int mode = num(job, "rf_mode", 5, 18);
        return (mode == 18 || (mode >= 5 && mode <= 11)) &&
            num(job, "freq", 470000000, 510000000) >= 0 &&
            (strcmp(kind, "tx") || num(job, "gain", 0, 255) >= 0);
    }
    if (!strcmp(kind, "scan")) {
        int mode = num(job, "step", 0, 3);
        int start = num(job, "start", 470000000, 510000000);
        int end = num(job, "end", 470000000, 510000000);
        return mode >= 0 && num(job, "rounds", 1, 10) >= 0 && start >= 0 &&
            end >= start && (end - start) % step_hz[mode] == 0 &&
            (end - start) / step_hz[mode] + 1 <= SWEEP_POINTS;
    }
    if (!strcmp(kind, "reg")) {
        const char *op = str(job, "op");
        if (!strcmp(op, "selftest")) return true;
        const char *space = str(job, "space");
        bool rf = !strcmp(space, "rf");
        int64_t addr = num(job, "address", 0, rf ? UINT16_MAX : UINT32_MAX);
        return (rf || !strcmp(space, "global")) && addr >= 0 &&
            (rf ? num(job, "antenna", 0, 7) >= 0 : addr % 4 == 0) &&
            (!strcmp(op, "read") || (!strcmp(op, "write") && num(job, "value", 0, UINT32_MAX) >= 0));
    }
    return false;
}

int rf_debug_submit(struct json_object *request, const char **error)
{
    const char *kind = str(request, "mode");
    if (access("/usr/bin/tdaemon_proc.sh", R_OK) ||
        !exists("/run/rf-debug-supervisor-v1")) {
        *error = "调试守护未就绪";
        return 503;
    }
    if (exists(UPGRADE)) {
        *error = "设备正在升级";
        return 409;
    }
    if (!strcmp(kind, "stop") || !strcmp(kind, "ns")) {
        if (!exists(MANUAL)) return 200;
        if (atom(STOP, kind, strlen(kind))) {
            *error = "写入停止请求失败";
            return 500;
        }
        if (!strcmp(kind, "stop")) return 202;
        /* When idle, release ownership through the same worker as an active stop. */
    } else if (!valid_job(request)) {
        *error = "调试参数无效";
        return 400;
    }
    int lock = open(JOB_LOCK, O_CREAT | O_RDWR, 0600);
    if (lock < 0) {
        *error = "调试工作目录不可用";
        return 503;
    }
    if (flock(lock, LOCK_EX | LOCK_NB)) {
        close(lock);
        if (!strcmp(kind, "ns")) return 202;
        *error = "已有调试任务在执行";
        return 409;
    }
    if (strcmp(kind, "manual") && strcmp(kind, "ns") && !exists(MANUAL)) {
        close(lock);
        *error = "请先启用手动配置";
        return 409;
    }
    if (strcmp(kind, "ns")) unlink(STOP);
    if (save_json(JOB, request)) {
        close(lock);
        *error = "保存调试请求失败";
        return 500;
    }
    state("starting", kind, 0, 0);
    pid_t pid = fork();
    if (pid == 0) {
        pid_t worker = fork();
        if (worker < 0) _exit(126);
        if (worker > 0) _exit(0);
        /* flock follows the inherited open file description until the worker exits. */
        if (dup2(lock, 3) < 0) _exit(126);
        if (lock != 3) close(lock);
#ifdef SYS_close_range
        if (syscall(SYS_close_range, 4u, ~0u, 0u) != 0)
#endif
        {
            long max = sysconf(_SC_OPEN_MAX);
            if (max < 0) max = 1024;
            for (long fd = 4; fd < max; ++fd) close((int)fd);
        }
        setsid();
        execl("/proc/self/exe", "web_server", "--rf-debug-worker", (char *)NULL);
        _exit(127);
    }
    close(lock);
    int status;
    pid_t ended = -1;
    if (pid > 0) do { ended = waitpid(pid, &status, 0); } while (ended < 0 && errno == EINTR);
    if (ended < 0 || !WIFEXITED(status) || WEXITSTATUS(status)) {
        state("failed", kind, 0, 0);
        *error = "无法启动调试工作进程";
        return 500;
    }
    return 202;
}

static bool stop_requested(void)
{
    return exists(STOP) || exists(UPGRADE);
}

static bool leave_requested(void)
{
    char buffer[8] = {0};
    FILE *f = fopen(STOP, "r");
    if (f) {
        size_t got = fread(buffer, 1, sizeof(buffer) - 1, f);
        buffer[got] = 0;
        fclose(f);
    }
    return !strcmp(buffer, "ns") || exists(UPGRADE);
}

static void output_line(const char *line)
{
    FILE *f = fopen(OUTPUT, "a");
    if (f) {
        fputs(line, f);
        fclose(f);
    }
}

static int run_program(const char *dir, const char *const args[], const char *input, int timeout)
{
    int trace[2], commands[2];
    if (pipe(trace)) return -1;
    if (pipe(commands)) {
        close(trace[0]);
        close(trace[1]);
        return -1;
    }
    pid_t parent = getpid();
    pid_t child = fork();
    if (child == 0) {
        prctl(PR_SET_PDEATHSIG, SIGKILL);
        if (getppid() != parent) _exit(125);
        setpgid(0, 0);
        if (chdir(dir) || dup2(commands[0], STDIN_FILENO) < 0 ||
            dup2(trace[1], STDOUT_FILENO) < 0 || dup2(trace[1], STDERR_FILENO) < 0) _exit(126);
        close(3);
        close(commands[0]); close(commands[1]); close(trace[0]); close(trace[1]);
        execv(args[0], (char *const *)args);
        perror(args[0]);
        _exit(127);
    }
    close(commands[0]); close(trace[1]);
    if (child < 0) {
        close(commands[1]); close(trace[0]);
        return -1;
    }
    setpgid(child, child);
    fcntl(trace[0], F_SETFL, O_NONBLOCK);
    bool input_failed = false;
    if (input && *input) {
        size_t len = strlen(input);
        if (write(commands[1], input, len) != (ssize_t)len) input_failed = true;
    }
    struct timespec start, now;
    clock_gettime(CLOCK_MONOTONIC, &start);
    long stop_time = -1;
    int status = 0;
    FILE *out = fopen(OUTPUT, "a");
    size_t logged = 0;
    bool stopped = false;
    for (;;) {
        char block[4096];
        for (int i = 0; i < 16; ++i) {
            ssize_t n = read(trace[0], block, sizeof(block));
            if (n <= 0) break;
            if (out && logged < 512 * 1024) {
                fwrite(block, 1, (size_t)n, out);
                fflush(out);
                logged += (size_t)n;
            }
        }
        pid_t ended = waitpid(child, &status, WNOHANG);
        if (ended == child || (ended < 0 && errno != EINTR)) {
            if (ended < 0) status = -1;
            while (out && logged < 512 * 1024) {
                ssize_t n = read(trace[0], block, sizeof(block));
                if (n <= 0) break;
                fwrite(block, 1, (size_t)n, out);
                logged += (size_t)n;
            }
            break;
        }
        clock_gettime(CLOCK_MONOTONIC, &now);
        long elapsed = now.tv_sec - start.tv_sec;
        if (!stopped && (input_failed || stop_requested() || (timeout && elapsed >= timeout))) {
            stopped = true;
            stop_time = elapsed;
            if (!input || write(commands[1], "q\n", 2) != 2) kill(-child, SIGTERM);
        }
        if (stopped && elapsed >= stop_time + 3) kill(-child, SIGKILL);
        usleep(100000);
    }
    if (out) fclose(out);
    close(commands[1]); close(trace[0]);
    return !stopped && status >= 0 && WIFEXITED(status) && WEXITSTATUS(status) == 0 ? 0 : -1;
}

static int reset_radio(void)
{
    const char *args[] = {"/usr/bin/tk8710_reset", NULL};
    /* Cleanup is mandatory even when a stop request is pending. */
    pid_t pid = fork();
    if (pid == 0) {
        execl(args[0], args[0], (char *)NULL);
        _exit(127);
    }
    int status;
    if (pid < 0) return -1;
    pid_t ended;
    do { ended = waitpid(pid, &status, 0); } while (ended < 0 && errno == EINTR);
    return ended == pid && WIFEXITED(status) && WEXITSTATUS(status) == 0 ? 0 : -1;
}

static int stop_gateway(void)
{
    for (int i = 0; i < 50; ++i) {
        int status;
        pid_t pid = fork();
        if (pid == 0) {
            if (i == 0 || i == 30)
                execl("/bin/killall", "killall", "-q", i == 0 ? "-TERM" : "-KILL", "tk8710_gw", (char *)NULL);
            int fd = open("/dev/null", O_WRONLY);
            if (fd >= 0) { dup2(fd, STDOUT_FILENO); close(fd); }
            execl("/bin/pidof", "pidof", "tk8710_gw", (char *)NULL);
            _exit(127);
        }
        pid_t ended;
        if (pid < 0) return -1;
        do { ended = waitpid(pid, &status, 0); } while (ended < 0 && errno == EINTR);
        if (ended != pid || !WIFEXITED(status) || WEXITSTATUS(status) > 1) return -1;
        if (i != 0 && i != 30 && WEXITSTATUS(status) == 1) {
            unlink(RUN "/applied.json");
            return 0;
        }
        usleep(100000);
    }
    return -1;
}

static void discard_work(const char *dir)
{
    /* These fixed tools write only inside the per-task working directory. */
    const char *args[] = {"/bin/rm", "-rf", "--", dir, NULL};
    pid_t pid = fork();
    if (pid == 0) {
        execv(args[0], (char *const *)args);
        _exit(127);
    }
    if (pid > 0) while (waitpid(pid, NULL, 0) < 0 && errno == EINTR) {}
}

static int scan(struct json_object *job, const char *work)
{
    int start = num(job, "start", 470000000, 510000000);
    int end = num(job, "end", 470000000, 510000000);
    int mode = num(job, "step", 0, 3), rounds = num(job, "rounds", 1, 10);
    int step = step_hz[mode], count = (end - start) / step + 1;
    double sums[SWEEP_POINTS] = {0};
    char first[16], last[16], mode_arg[8], path[512];
    snprintf(first, sizeof(first), "%d", start);
    snprintf(last, sizeof(last), "%d", end);
    snprintf(mode_arg, sizeof(mode_arg), "%d", mode);
    snprintf(path, sizeof(path), "%s/SweepFreqResult/Result.txt", work);
    const char *args[] = {RF_DEBUG_DATA "/factory_desense", first, last, mode_arg, "240", NULL};
    state("running", "scan", 0, rounds);
    for (int round = 0; round < rounds; ++round) {
        unlink(path);
        if (stop_requested() || run_program(work, args, NULL, 245)) return -1;
        FILE *f = fopen(path, "r");
        if (!f) return -1;
        bool ok = true;
        for (int i = 0; i < count && ok; ++i) {
            unsigned freq;
            ok = fscanf(f, "%u", &freq) == 1 && freq == (unsigned)(start + i * step);
            for (int a = 0; a < 8 && ok; ++a) {
                double value;
                ok = fscanf(f, "%lf", &value) == 1 && isfinite(value);
                if (ok) sums[i] += value;
            }
        }
        char extra;
        ok = ok && fscanf(f, " %c", &extra) == EOF && !ferror(f);
        fclose(f);
        if (!ok) return -1;
        state("running", "scan", round + 1, rounds);
    }
    struct json_object *result = json_object_new_object();
    struct json_object *points = json_object_new_array();
    json_object_object_add(result, "points", points);
    json_object_object_add(result, "rounds", json_object_new_int(rounds));
    json_object_object_add(result, "timestamp", json_object_new_int64(time(NULL)));
    for (int i = 0; i < count; ++i) {
        struct json_object *row = json_object_new_array();
        json_object_array_add(row, json_object_new_int(start + i * step));
        json_object_array_add(row, json_object_new_double(sums[i] / (8 * rounds)));
        json_object_array_add(points, row);
    }
    int rc = stop_requested() ? -1 : save_json(RESULTS "/scan.json", result);
    json_object_put(result);
    return rc;
}

static int parse_factors(const char *path, double samples[100][8][2])
{
    FILE *f = fopen(path, "r");
    if (!f) return 0;
    char line[512];
    int count = 0;
    unsigned mask = 0;
    bool periodic = false;
    while (count < 100 && fgets(line, sizeof(line), f)) {
        if (!strncmp(line, "=== ", 4)) {
            if (periodic && mask == 255 && ++count == 100) break;
            periodic = strstr(line, "| PERIODIC ===") != NULL;
            mask = 0;
        } else if (periodic) {
            unsigned channel, i, q;
            if (sscanf(line, " 通道[%u]: I_factor=0x%5x, Q_factor=0x%5x", &channel, &i, &q) == 3 &&
                channel < 8 && i < 0x40000 && q < 0x40000 && !(mask & (1u << channel))) {
                mask |= 1u << channel;
                samples[count][channel][0] = ((int)i - (i >= 0x20000 ? 0x40000 : 0)) / 32768.0;
                samples[count][channel][1] = ((int)q - (q >= 0x20000 ? 0x40000 : 0)) / 32768.0;
            }
        }
    }
    if (count < 100 && periodic && mask == 255) ++count;
    fclose(f);
    return count;
}

static int acm(struct json_object *job, const char *work)
{
    struct json_object *result = json_object_new_object();
    struct json_object *frequencies = json_object_new_array();
    json_object_object_add(result, "frequencies", frequencies);
    json_object_object_add(result, "timestamp", json_object_new_int64(time(NULL)));
    int selection = (int)num(job, "frequency", 0, 3);
    int first = selection > 0 ? selection - 1 : 0;
    int total = selection > 0 ? 1 : 3;
    int rc = -1;
    state("running", "acm", 0, total);
    for (int f = first; f < first + total; ++f) {
        const char *args[] = {RF_DEBUG_DATA "/factory_acm", acm_freqs[f], "1000", "240", NULL};
        double samples[100][8][2];
        int count = 0;
        for (int attempt = 0; attempt < 2 && count != 100; ++attempt) {
            if (stop_requested() || reset_radio()) goto done;
            char directory[384], path[512];
            snprintf(directory, sizeof(directory), "%s/%d-%d", work, f, attempt);
            if (mkdir(directory, 0700)) goto done;
            snprintf(path, sizeof(path), "%s/TxDC", directory);
            if (symlink(RF_DEBUG_DATA "/TxDC", path)) goto done;
            if (!run_program(directory, args, NULL, 245)) {
                snprintf(path, sizeof(path), "%s/CaliFactor/CaliFactor0.txt", directory);
                count = parse_factors(path, samples);
            }
            if (count != 100 && !stop_requested())
                output_line("ACM frequency did not complete 100 valid groups\n");
        }
        if (count != 100) goto done;
        struct json_object *row = json_object_new_object();
        struct json_object *channels = json_object_new_array();
        json_object_object_add(row, "freq", json_object_new_int(atoi(acm_freqs[f])));
        json_object_object_add(row, "count", json_object_new_int(count));
        json_object_object_add(row, "channels", channels);
        json_object_array_add(frequencies, row);
        for (int a = 0; a < 8; ++a) {
            struct json_object *channel = json_object_new_object();
            struct json_object *points = json_object_new_array();
            struct json_object *variance = json_object_new_array();
            double mean[2] = {0}, ss[2] = {0};
            json_object_object_add(channel, "points", points);
            json_object_object_add(channel, "variance", variance);
            json_object_array_add(channels, channel);
            for (int n = 0; n < count; ++n) {
                struct json_object *point = json_object_new_array();
                for (int k = 0; k < 2; ++k) {
                    double x = samples[n][a][k], delta = x - mean[k];
                    mean[k] += delta / (n + 1);
                    ss[k] += delta * (x - mean[k]);
                    json_object_array_add(point, json_object_new_double(x));
                }
                json_object_array_add(points, point);
            }
            for (int k = 0; k < 2; ++k)
                json_object_array_add(variance, json_object_new_double(ss[k] / (count - 1)));
        }
        state("running", "acm", f - first + 1, total);
    }
    if (!stop_requested()) rc = save_json(RESULTS "/acm.json", result);
done:
    json_object_put(result);
    return rc;
}

static int run_test(struct json_object *job, const char *kind)
{
    if (!strcmp(kind, "scan") || !strcmp(kind, "acm")) {
        if (mkdir(RESULTS, 0700) && errno != EEXIST) return -1;
        char work[] = RESULTS "/work-XXXXXX";
        if (!mkdtemp(work)) return -1;
        int rc = !strcmp(kind, "scan") ? scan(job, work) : acm(job, work);
        discard_work(work);
        return rc;
    }
    if (!strcmp(kind, "normal")) {
        NsConfigDown_t cfg = {0};
        if (!local_config(job, &cfg) || atom(LOCAL, &cfg, sizeof(cfg))) return -1;
        const char *args[] = {RF_DEBUG_DATA "/tk8710_gw", "-w", RF_DEBUG_DATA "/", "-g", "0x2e",
            "--driver-log-level", "warn", "--trm-log-level", "info", NULL};
        if (setenv("TK8710_WEB_LOCAL_CONFIG", LOCAL, 1)) return -1;
        int rc = run_program(RF_DEBUG_DATA, args, NULL, 0);
        unlink(LOCAL);
        return rc;
    }
    if (!strcmp(kind, "reg")) {
        const char *op = str(job, "op");
        const char *args[] = {RF_DEBUG_DATA "/Test8710W_R_Reg", NULL, NULL, NULL};
        char input[160], target[48];
        const bool selftest = !strcmp(op, "selftest");
        if (selftest) {
            args[1] = "--testreg";
            args[2] = "--volatile-only";
        }
        unsigned address = (unsigned)num(job, "address", 0, UINT32_MAX);
        unsigned value = (unsigned)num(job, "value", 0, UINT32_MAX);
        bool rf = !strcmp(str(job, "space"), "rf");
        if (rf) snprintf(target, sizeof(target), "%lld\n%x\n", (long long)num(job, "antenna", 0, 7), address);
        else snprintf(target, sizeof(target), "%x\n", address);
        if (!strcmp(op, "write"))
            snprintf(input, sizeof(input), "%s\n%s%x\n%s\n%sq\n", rf ? "WRF" : "w",
                     target, value, rf ? "RRF" : "r", target);
        else snprintf(input, sizeof(input), "%s\n%sq\n", rf ? "RRF" : "r", target);
        if (run_program(RF_DEBUG_DATA, args, selftest ? NULL : input, selftest ? 60 : 20)) return -1;
        FILE *log = fopen(OUTPUT, "r");
        if (!log) return -1;
        char line[4096];
        bool ok = false, failed = false, testing = false;
        while (fgets(line, sizeof(line), log)) {
            if (selftest) {
                if (strstr(line, "开始寄存器读写测试")) testing = true;
                if (testing && strstr(line, "[ERROR]")) failed = true;
                if (strstr(line, "Volatile register test completed (eFuse skipped)")) {
                    ok = true;
                    testing = false;
                }
            } else {
                if (strstr(line, "读取失败") || strstr(line, "写入失败")) failed = true;
                unsigned actual_address, actual_value;
                char *result = strstr(line, "寄存器 0x");
                if (result && sscanf(result, "寄存器 0x%x = 0x%x", &actual_address, &actual_value) == 2 &&
                    actual_address == address) {
                    ok = strcmp(op, "write") || actual_value == value;
                }
            }
        }
        fclose(log);
        if (!ok || failed) output_line("Register operation or readback did not pass\n");
        return ok && !failed ? 0 : -1;
    }
    const bool tx = !strcmp(kind, "tx");
    char mode[8], freq[16], gain[8], input[48] = "";
    snprintf(mode, sizeof(mode), "%d", (int)num(job, "rf_mode", 5, 18));
    snprintf(freq, sizeof(freq), "%d", (int)num(job, "freq", 470000000, 510000000));
    unsigned txgain = (unsigned)num(job, "gain", 0, 255);
    if (tx) {
        snprintf(gain, sizeof(gain), "%u", txgain);
        snprintf(input, sizeof(input), "t\n335544\n%x\n", txgain);
    }
    const char *args[] = {tx ? RF_DEBUG_DATA "/Test8710RFTxTone" : RF_DEBUG_DATA "/Test8710RxSensitivity",
        mode, freq, tx ? gain : NULL, NULL};
    return run_program(RF_DEBUG_DATA, args, input, 0);
}

int rf_debug_worker(void)
{
    if (fcntl(3, F_GETFD) < 0) return 1;
    fcntl(3, F_SETFD, FD_CLOEXEC);
    signal(SIGPIPE, SIG_IGN);
    struct json_object *job = json_object_from_file(JOB);
    const char *kind = str(job, "mode");
    int radio = open(RADIO_LOCK, O_CREAT | O_RDWR | O_CLOEXEC, 0600);
    int rc = -1;
    if (radio < 0 || flock(radio, LOCK_EX)) goto done;
    if (!strcmp(kind, "ns")) {
        rc = stop_gateway();
        if (!rc) rc = reset_radio();
        if (!rc) unlink(MANUAL);
        goto done;
    }
    if (!valid_job(job) || stop_requested()) goto done;
    if (!strcmp(kind, "manual")) {
        if (exists(MANUAL)) { rc = 0; goto done; }
        if (atom(MANUAL, "manual", 6)) goto done;
        rc = stop_gateway();
        if (!rc) rc = reset_radio();
        if (rc) output_line("TK8710 stop or reset failed\n");
        if (!rc && leave_requested()) unlink(MANUAL);
        goto done;
    }
    if (!exists(MANUAL)) goto done;
    unlink(OUTPUT);
    if (stop_gateway() || reset_radio()) goto done;
    state("running", kind, 0, 0);
    if (!stop_requested()) rc = run_test(job, kind);
    if (reset_radio()) {
        rc = -1;
        output_line("TK8710 reset failed\n");
    } else if (leave_requested()) unlink(MANUAL);
done:
    if (radio >= 0) close(radio);
    const char *phase = rc == 0 ? (!strcmp(kind, "manual") ? "idle" : "completed") :
        (stop_requested() ? "stopped" : "failed");
    struct json_object *previous = json_object_from_file(STATUS);
    int progress = (int)num(previous, "done", 0, 10);
    int total = (int)num(previous, "total", 0, 10);
    json_object_put(previous);
    state(phase, kind, progress < 0 ? 0 : progress, total < 0 ? 0 : total);
    json_object_put(job);
    return 0;
}

struct json_object *rf_debug_status(void)
{
    struct json_object *obj = json_object_from_file(STATUS);
    if (!obj) obj = json_object_new_object();
    json_object_object_add(obj, "manual", json_object_new_boolean(exists(MANUAL)));
    json_object_object_add(obj, "available", json_object_new_boolean(exists("/run/rf-debug-supervisor-v1")));
    json_object_object_add(obj, "ns_config", json_object_from_file(RUN "/ns-config.json"));
    json_object_object_add(obj, "heartbeat", json_object_from_file(RUN "/heartbeat.json"));
    struct json_object *applied = json_object_from_file(RUN "/applied.json");
    struct json_object *gw = json_object_from_file("/run/tk8710_gw/status.json");
    int64_t pid = num(applied, "pid", 2, 4194304);
    struct json_object *ready = get(gw, "business_ready");
    if (pid < 0 || pid != num(gw, "pid", 2, 4194304) ||
        !json_object_is_type(ready, json_type_boolean) || !json_object_get_boolean(ready) ||
        kill((pid_t)pid, 0)) {
        json_object_put(applied);
        applied = NULL;
    }
    json_object_put(gw);
    json_object_object_add(obj, "applied", applied);
    int lock = open(JOB_LOCK, O_RDONLY | O_CLOEXEC);
    if (lock >= 0) {
        if ((!strcmp(str(obj, "state"), "running") || !strcmp(str(obj, "state"), "starting")) &&
            !flock(lock, LOCK_EX | LOCK_NB))
            json_object_object_add(obj, "state", json_object_new_string("failed"));
        close(lock);
    }
    FILE *f = fopen(OUTPUT, "r");
    if (f) {
        char buffer[8193];
        if (!fseek(f, 0, SEEK_END)) {
            long size = ftell(f);
            if (size >= 0 && !fseek(f, size > 8192 ? size - 8192 : 0, SEEK_SET)) {
                size_t n = fread(buffer, 1, 8192, f);
                json_object_object_add(obj, "output", json_object_new_string_len(buffer, n));
            }
        }
        fclose(f);
    }
    return obj;
}

struct json_object *rf_debug_result(const char *kind)
{
    return json_object_from_file(!strcmp(kind, "acm") ? RESULTS "/acm.json" : RESULTS "/scan.json");
}
