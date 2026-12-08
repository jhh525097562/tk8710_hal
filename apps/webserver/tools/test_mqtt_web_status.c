#include <assert.h>
#include <stdbool.h>
#include <sys/prctl.h>
#include <unistd.h>

static char test_status_path[] = "/tmp/mqtt-web-status-XXXXXX";
#define MQTT_STATUS_PATH test_status_path
#include "../src/mqtt_web_status.c"

static void check(struct json_object *snapshot, const char *expected)
{
    assert(!json_object_to_file(test_status_path, snapshot));
    struct json_object *result = mqtt_web_status_read();
    assert(!strcmp(string(result, "state"), expected));
    json_object_put(result);
}

int main(void)
{
    int fd = mkstemp(test_status_path);
    assert(fd >= 0);
    close(fd);
    assert(!prctl(PR_SET_NAME, "mqtt_bridge"));
    char boot[64], stat[4096];
    assert(read_line("/proc/sys/kernel/random/boot_id", boot, sizeof(boot)));
    assert(read_line("/proc/self/stat", stat, sizeof(stat)));
    char *field = strrchr(stat, ')') + 2;
    for (int i = 3; i < 22; ++i) field = strchr(field, ' ') + 1;
    int64_t ticks = strtoll(field, NULL, 10);
    struct timespec now;
    assert(!clock_gettime(CLOCK_MONOTONIC, &now));
    int64_t stamp = now.tv_sec * INT64_C(1000) + now.tv_nsec / 1000000;

    struct json_object *snapshot = json_tokener_parse(
        "{\"schema\":1,\"clock\":\"monotonic\",\"ready\":true,\"connack_ok\":true,"
        "\"subscribed\":true,\"exited\":false,\"state\":\"connected\"}");
    json_object_object_add(snapshot, "pid", json_object_new_int(getpid()));
    json_object_object_add(snapshot, "start_ticks", json_object_new_int64(ticks));
    json_object_object_add(snapshot, "boot_id", json_object_new_string(boot));
    json_object_object_add(snapshot, "updated_mono_ms", json_object_new_int64(stamp));
    check(snapshot, "connected");
    json_object_object_add(snapshot, "subscribed", json_object_new_boolean(false));
    check(snapshot, "unavailable");
    json_object_object_add(snapshot, "state", json_object_new_string("connecting"));
    check(snapshot, "connecting");
    json_object_object_add(snapshot, "state", json_object_new_string("reconnecting"));
    check(snapshot, "reconnecting");
    json_object_object_add(snapshot, "state", json_object_new_string("fault"));
    check(snapshot, "fault");
    json_object_object_add(snapshot, "updated_mono_ms", json_object_new_int64(stamp - 6000));
    check(snapshot, "unavailable");
    json_object_object_add(snapshot, "updated_mono_ms", json_object_new_int64(stamp));
    json_object_object_add(snapshot, "start_ticks", json_object_new_int64(ticks + 1));
    check(snapshot, "unavailable");
    json_object_object_add(snapshot, "exited", json_object_new_boolean(true));
    json_object_object_add(snapshot, "state", json_object_new_string("stopped"));
    check(snapshot, "stopped");
    json_object_object_add(snapshot, "boot_id", json_object_new_string("other-boot"));
    check(snapshot, "unavailable");
    json_object_put(snapshot);
    unlink(test_status_path);
    puts("MQTT status identity, freshness and display checks passed");
}
