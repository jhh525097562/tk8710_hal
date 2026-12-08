#ifndef TK8710_WAKEUP_IPC_H
#define TK8710_WAKEUP_IPC_H

#include <stdint.h>

#define IPC_WAKEUP_REQUEST 7u
#define IPC_WAKEUP_REPLY 8u
#define WAKEUP_REQUEST_ID_MAX 48u

typedef struct {
    uint32_t msg_type;
    uint32_t freq_hz;
    uint32_t mode;
    uint32_t duration_ms;
    uint32_t wakeup_id;
    char request_id[52];
} WakeupRequest;

typedef enum {
    WAKEUP_ACCEPTED = 1,
    WAKEUP_BUSY,
    WAKEUP_REJECTED,
    WAKEUP_COMPLETED,
    WAKEUP_FAILED
} WakeupReplyState;

typedef enum {
    WAKEUP_RECOVERY_NONE = 0,
    WAKEUP_RECOVERY_NS,
    WAKEUP_RECOVERY_CACHED
} WakeupRecovery;

typedef enum {
    WAKEUP_ERROR_NONE = 0,
    WAKEUP_ERROR_INVALID_REQUEST,
    WAKEUP_ERROR_RETAINED,
    WAKEUP_ERROR_MIXED_SET,
    WAKEUP_ERROR_IPC,
    WAKEUP_ERROR_NOT_RUNNING,
    WAKEUP_ERROR_RADIO_BUSY,
    WAKEUP_ERROR_ID_CONFLICT,
    WAKEUP_ERROR_START,
    WAKEUP_ERROR_SEND,
    WAKEUP_ERROR_TIMEOUT,
    WAKEUP_ERROR_STOP,
    WAKEUP_ERROR_RESTORE
} WakeupError;

typedef struct {
    uint32_t msg_type;
    uint32_t state;
    uint32_t recovery;
    uint32_t error;
    char request_id[52];
} WakeupReply;

static inline int WakeupRequestIdValid(const char* id)
{
    for (uint32_t i = 0; i <= WAKEUP_REQUEST_ID_MAX; ++i) {
        unsigned char c = (unsigned char)id[i];
        if (c == '\0') return i != 0;
        if (!((c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') ||
              (c >= '0' && c <= '9') || c == '_' || c == '-')) return 0;
    }
    return 0;
}

static inline int WakeupRequestValid(const WakeupRequest* request)
{
    return WakeupRequestIdValid(request->request_id) &&
           request->freq_hz >= 470000000u && request->freq_hz <= 510000000u &&
           request->mode >= 1u && request->mode <= 3u &&
           request->duration_ms >= 1u && request->duration_ms <= 0xffffffu &&
           request->wakeup_id <= 255u;
}

#endif
