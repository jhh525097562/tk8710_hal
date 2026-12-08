#ifndef RF_DEBUG_H
#define RF_DEBUG_H

#include <json-c/json.h>

int rf_debug_worker(void);
int rf_debug_submit(struct json_object *request, const char **error);
struct json_object *rf_debug_status(void);
struct json_object *rf_debug_result(const char *kind);

#endif
