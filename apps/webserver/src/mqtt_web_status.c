#include "mqtt_web_status.h"
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#ifndef MQTT_STATUS_PATH
#define MQTT_STATUS_PATH "/run/led/mqtt_status.json"
#endif

static int64_t integer(struct json_object *obj, const char *key)
{
    struct json_object *value;
    return json_object_object_get_ex(obj, key, &value) &&
        json_object_is_type(value, json_type_int) ? json_object_get_int64(value) : -1;
}

static const char *string(struct json_object *obj, const char *key)
{
    struct json_object *value;
    return json_object_object_get_ex(obj, key, &value) &&
        json_object_is_type(value, json_type_string) ? json_object_get_string(value) : "";
}

static int flag(struct json_object *obj, const char *key)
{
    struct json_object *value;
    return json_object_object_get_ex(obj, key, &value) &&
        json_object_is_type(value, json_type_boolean) && json_object_get_boolean(value);
}

static int read_line(const char *path, char *buf, size_t size)
{
    FILE *file = fopen(path, "r");
    if (!file) return 0;
    int ok = fgets(buf, size, file) != NULL;
    fclose(file);
    if (ok) buf[strcspn(buf, "\r\n")] = '\0';
    return ok;
}

static int live_process(struct json_object *root)
{
    int64_t pid = integer(root, "pid");
    int64_t ticks = integer(root, "start_ticks");
    char path[64], line[4096];
    if (pid < 2 || pid > 4194304 || ticks <= 0) return 0;
    snprintf(path, sizeof(path), "/proc/%lld/comm", (long long)pid);
    if (!read_line(path, line, sizeof(line)) || strcmp(line, "mqtt_bridge")) return 0;
    snprintf(path, sizeof(path), "/proc/%lld/stat", (long long)pid);
    if (!read_line(path, line, sizeof(line))) return 0;
    char *field = strrchr(line, ')');
    if (!field || field[1] != ' ' || field[2] == 'Z' || field[2] == 'X') return 0;
    field += 2;
    for (int i = 3; i < 22; ++i) {
        field = strchr(field, ' ');
        if (!field) return 0;
        ++field;
    }
    return strtoull(field, NULL, 10) == (uint64_t)ticks;
}

struct json_object *mqtt_web_status_read(void)
{
    struct json_object *root = json_object_from_file(MQTT_STATUS_PATH);
    struct json_object *result = json_object_new_object();
    const char *state = "unavailable";
    char boot[64];
    struct timespec now;
    if (integer(root, "schema") == 1 && !strcmp(string(root, "clock"), "monotonic") &&
        read_line("/proc/sys/kernel/random/boot_id", boot, sizeof(boot)) &&
        !strcmp(boot, string(root, "boot_id")) && !clock_gettime(CLOCK_MONOTONIC, &now)) {
        const char *value = string(root, "state");
        int64_t age = (int64_t)now.tv_sec * 1000 + now.tv_nsec / 1000000 -
            integer(root, "updated_mono_ms");
        int live = live_process(root);
        if (flag(root, "exited") && !strcmp(value, "stopped") && !live)
            state = "stopped";
        else if (age >= 0 && age <= 5000 && live && !flag(root, "exited")) {
            if (!strcmp(value, "connecting") || !strcmp(value, "reconnecting") || !strcmp(value, "fault"))
                state = value;
            if (!strcmp(value, "connected") && flag(root, "ready") &&
                flag(root, "connack_ok") && flag(root, "subscribed"))
                state = value;
        }
    }
    json_object_object_add(result, "state", json_object_new_string(state));
    json_object_put(root);
    return result;
}
