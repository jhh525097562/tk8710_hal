#include "hal_api.h"
#include "tk8710_hal.h"
#include "tk8710_scan_service.h"
#include "trm_api.h"

#include <signal.h>
#include <stdio.h>
#include <unistd.h>

static volatile sig_atomic_t stopped;

static void Stop(int number)
{
    (void)number;
    stopped = 1;
}

int main(int argc, char** argv)
{
    unsigned start, end, mode, timeout;
    char extra;
    static const unsigned steps[] = {62500, 125000, 250000, 500000};
    if (argc != 5 || sscanf(argv[1], "%u%c", &start, &extra) != 1 ||
        sscanf(argv[2], "%u%c", &end, &extra) != 1 ||
        sscanf(argv[3], "%u%c", &mode, &extra) != 1 ||
        sscanf(argv[4], "%u%c", &timeout, &extra) != 1 ||
        mode > 3 || start < 470000000 || end > 510000000 || start > end ||
        (end - start) % steps[mode] || timeout == 0 || timeout > 3600) return 2;

    setvbuf(stdout, NULL, _IOLBF, 0);
    signal(SIGINT, Stop);
    signal(SIGTERM, Stop);
    printf("DESENSE_SCAN start_hz=%u end_hz=%u step_hz=%u\n", start, end, steps[mode]);
    int rc = TK8710ScanStart(start, end, (int)mode);
    uint64_t deadline = TK8710GetMonotonicTimeUs() + (uint64_t)timeout * 1000000;
    while (rc == TRM_OK) {
        TRM_SweepState state;
        if (stopped || access("../cancel", F_OK) == 0 || TK8710GetMonotonicTimeUs() >= deadline) {
            fprintf(stderr, "DESENSE scan cancelled or timed out\n");
            rc = 1;
            break;
        }
        rc = TRM_GetSweepState(&state);
        if (rc != TRM_OK || !state.sweep_active) break;
        TK8710DelayMs(50);
    }
    /* Join the IRQ thread before resetting shared TRM and capture state. */
    TK8710GpioIrqEnable(0, 0);
    if (TK8710HalReset() != TK8710_HAL_OK) rc = 1;
    TK8710Rk3506Cleanup();
    if (access("SweepFreqResult/Result.txt", R_OK)) rc = 1;
    printf("DESENSE_END status=%d\n", rc != 0);
    return rc != 0;
}
