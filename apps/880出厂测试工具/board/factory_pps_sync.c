#include "tk8710_driver_api.h"
#include "tk8710_hal.h"
#include "tk8710_internal.h"
#include "tk8710_regs.h"
#include "tk8710_pps_api.h"
#include "tk8710_gw_gps.h"
#include "trm_pps_model.h"

#include <gpiod.h>
#include <inttypes.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdio.h>
#include <unistd.h>

#define MAC_REG(member) (MAC_BASE + offsetof(struct mac, member))
#define RESTORE_FILE "pps-original"
#define EDGE_COUNT 6u
#define FRAME_CAPACITY 1024u
#define ALIGN_TIMEOUT_US 60000000ull

static volatile sig_atomic_t stopped;
static _Atomic unsigned frames;
static uint64_t s0_stamps[FRAME_CAPACITY];

static void Stop(int signal_number)
{
    (void)signal_number;
    stopped = 1;
}

static int Cancelled(void)
{
    return stopped || access("cancel", F_OK) == 0;
}

static uint64_t MonotonicUs(void)
{
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (uint64_t)now.tv_sec * 1000000u + now.tv_nsec / 1000u;
}

static void HandleChipIrq(void* user)
{
    (void)user;
    uint64_t stamp = MonotonicUs();
    uint32_t before = TK8710GetIrqCounter(TK8710_IRQ_S0);
    TK8710_IRQHandler();
    if (TK8710GetIrqCounter(TK8710_IRQ_S0) == before) return;
    unsigned index = atomic_load_explicit(&frames, memory_order_relaxed);
    if (index < FRAME_CAPACITY) s0_stamps[index] = stamp;
    atomic_store_explicit(&frames, index + 1, memory_order_release);
}

static int HardReset(void)
{
    if (TK8710GpioSet("gpiochip0", 13, 0)) return -1;
    TK8710DelayMs(10);
    if (TK8710GpioSet("gpiochip0", 13, 1)) return -1;
    TK8710DelayMs(20);
    return 0;
}

static int ConfigureSlots(TRM_MultiRateSlotCalcOutput* calculated, uint32_t* period)
{
    TRM_MultiRateSlotCalcInput input = {
        .rateCount = 1, .rateModes = {TK8710_RATE_MODE_6}, .ulBlockNums = {1},
        .dlBlockNums = {1}, .superFrameNum = 1, .minGapPos = {0, 0, 0, 1},
        .calcType = TRM_SLOT_CALC_TYPE_GROUND_WAN
    };
    if (trm_calc_multi_rate_slot_config(&input, calculated) ||
        GwGpsPeriodFromSlotCalc(calculated, period)) return -1;
    const TRM_RateSlotConfig* slot = &calculated->rateConfigs[0];
    slotCfg_t config = {
        .msMode = TK8710_MODE_MASTER, .local_sync = TK8710_SYNC_MODE_EXTERNAL,
        .rateCount = 1, .rateModes = {TK8710_RATE_MODE_6}, .md_agc = 1024,
        .s2Cfg = {{.byteLen = 26, .da_m = slot->ulGap}},
        .s3Cfg = {{.byteLen = 26, .da_m = slot->dlGap}}
    };
    s_init_0 timing = {.data = 0};
    timing.b.bcn_agc = 32;
    timing.b.interval = 32;
    uint32_t disabled = 0, enables = UINT32_MAX;
    if (TK8710SpiWriteReg(MAC_REG(init_0), &timing.data, 1) ||
        TK8710SpiWriteReg(MAC_REG(init_9), &disabled, 1) ||
        TK8710SpiReadReg(MAC_REG(init_9), &enables, 1) || (enables & 0xffffffu) ||
        TK8710SetConfig(TK8710_CFG_TYPE_SLOT_CFG, &config)) return -1;
    const slotCfg_t* actual = TK8710GetSlotConfig();
    printf("PPS_CONFIG frame_us=%u frames=%u period_s=%u calculated_s0_us=%u measured_s0_us=%u measured_frame_us=%u\n",
           calculated->framePeriod, calculated->frameCount, *period, slot->bcnSlotLen,
           actual->s0Cfg[0].timeLen, actual->frameTimeLen);
    return 0;
}

static int SaveOriginal(const TK8710PpsStatus* status)
{
    FILE* file = fopen(RESTORE_FILE, "wx");
    if (!file) return -1;
    int ok = fprintf(file, "%u %u\n", status->period, status->output_enabled) > 0 &&
             fflush(file) == 0 && fsync(fileno(file)) == 0;
    if (fclose(file)) ok = 0;
    if (!ok) unlink(RESTORE_FILE);
    return ok ? 0 : -1;
}

static int Restore(TK8710PpsContext* pps)
{
    FILE* file = fopen(RESTORE_FILE, "r");
    unsigned period, enabled;
    TK8710PpsStatus current;
    if (!file) return -1;
    int valid = fscanf(file, "%u %u", &period, &enabled) == 2 && period && enabled <= 1;
    fclose(file);
    if (!valid || TK8710PpsGetStatus(pps, &current)) {
        fprintf(stderr, "PPS restore: original record or current status unavailable\n");
        return -1;
    }
    printf("PPS_RESTORE_TARGET period_s=%u output=%u current_period_s=%u current_output=%u pending=%u\n",
           period, enabled, current.period, current.output_enabled, current.pending);
    if (current.period != period || current.pending) {
        TK8710PpsPeriodInfo scheduled;
        int already_pending = current.pending && !TK8710PpsGetPeriod(pps, &scheduled) &&
                              scheduled.pending && scheduled.pending_period == period;
        int error = already_pending ? 0 : TK8710PpsSetPeriod(pps, period);
        if (error) {
            fprintf(stderr, "PPS restore: SET PERIOD %u failed (%d)\n", period, error);
            return -1;
        }
    }
    if (enabled && !current.output_enabled && TK8710PpsSetOutput(pps, 1)) {
        fprintf(stderr, "PPS restore: OUT ON failed\n");
        return -1;
    }
    uint64_t deadline = MonotonicUs() + ALIGN_TIMEOUT_US;
    do {
        if (TK8710PpsGetStatus(pps, &current)) {
            TK8710DelayMs(200);
            continue;
        }
        if (current.pending && !current.output_enabled && TK8710PpsSetOutput(pps, 1)) {
            fprintf(stderr, "PPS restore: cannot enable output to apply pending period\n");
            return -1;
        }
        if (current.period == period && !current.pending) {
            if (!enabled && current.output_enabled) {
                if (TK8710PpsSetOutput(pps, 0)) {
                    fprintf(stderr, "PPS restore: OUT OFF failed\n");
                    return -1;
                }
            } else if ((!enabled && !current.output_enabled) ||
                       TK8710PpsEvaluateHealth(&current, period) == TK8710_PPS_HEALTHY) {
                if (unlink(RESTORE_FILE)) return -1;
                printf("PPS_RESTORED period_s=%u output=%u\n", period, enabled);
                return 0;
            }
        }
        TK8710DelayMs(200);
    } while (MonotonicUs() < deadline);
    fprintf(stderr, "PPS restore timed out: period=%u output=%u pending=%u aligned=%u\n",
            current.period, current.output_enabled, current.pending, current.aligned);
    return -1;
}

static int ReadEdges(struct gpiod_line* line, uint64_t* edges, unsigned* count)
{
    struct timespec immediate = {0, 0};
    while (*count < EDGE_COUNT) {
        int ready = gpiod_line_event_wait(line, &immediate);
        if (ready <= 0) return ready;
        struct gpiod_line_event event;
        if (gpiod_line_event_read(line, &event)) return -1;
        edges[(*count)++] = (uint64_t)event.ts.tv_sec * 1000000u + event.ts.tv_nsec / 1000u;
    }
    return 0;
}

static int VerifyFrames(const TrmPpsModel* model, const uint64_t* edges)
{
    uint32_t cycles = model->config.cycles;
    unsigned available = atomic_load_explicit(&frames, memory_order_acquire);
    uint64_t max_phase = 0, max_period_error = 0;
    if (available < (EDGE_COUNT - 1) * cycles + 1 || available > FRAME_CAPACITY) {
        fprintf(stderr, "PPS/S0 sample count insufficient: %u S0 events\n", available);
        return -1;
    }
    for (unsigned i = 0; i < EDGE_COUNT; ++i) {
        uint64_t s0_start = s0_stamps[i * cycles] - model->config.s0_us[0];
        uint64_t phase = TrmPpsDistance(s0_start, edges[i]);
        uint64_t period_error = i ? TrmPpsDistance(edges[i] - edges[i-1], model->period) : 0;
        printf("PPS_SAMPLE edge=%u edge_us=%" PRIu64 " start_us=%" PRIu64
               " phase_us=%" PRIu64 " period_error_us=%" PRIu64 "\n",
               i + 1, edges[i], s0_start, phase, period_error);
        if (phase > max_phase) max_phase = phase;
        if (period_error > max_period_error) max_period_error = period_error;
    }
    printf("PPS_RESULT edges=%u max_phase_us=%" PRIu64 " max_period_error_us=%" PRIu64
           " tolerance_us=%u\n", EDGE_COUNT, max_phase, max_period_error, model->tolerance);
    return max_phase <= model->tolerance && max_period_error <= model->tolerance ? 0 : -1;
}

static int Measure(TK8710PpsContext* pps, struct gpiod_line* line, uint32_t period,
                   const TrmPpsModel* model)
{
    uint64_t edges[EDGE_COUNT];
    unsigned count = 0;
    uint64_t quiet_until = MonotonicUs() + model->config.cycle_us * 2ull;
    while (!Cancelled() && MonotonicUs() < quiet_until) TK8710DelayMs(10);
    if (ReadEdges(line, edges, &count) || count || atomic_load(&frames)) {
        fprintf(stderr, "PPS output disabled but GPIO or S0 was observed\n");
        return -1;
    }
    printf("PPS_QUIET gpio=0 s0=0\n");
    if (Cancelled() || TK8710PpsSetPeriod(pps, period) || TK8710PpsSetOutput(pps, 1)) {
        fprintf(stderr, "AG32 PPS period or output command failed\n");
        return -1;
    }
    uint64_t deadline = MonotonicUs() + ALIGN_TIMEOUT_US + model->period * EDGE_COUNT;
    uint64_t align_deadline = MonotonicUs() + ALIGN_TIMEOUT_US;
    uint64_t next_status = 0;
    int healthy = 0;
    while (!Cancelled() && MonotonicUs() < deadline) {
        if (ReadEdges(line, edges, &count)) {
            fprintf(stderr, "PPS GPIO read failed\n");
            return -1;
        }
        if (MonotonicUs() >= next_status) {
            TK8710PpsStatus status;
            healthy = !TK8710PpsGetStatus(pps, &status) &&
                      TK8710PpsEvaluateHealth(&status, period) == TK8710_PPS_HEALTHY;
            next_status = MonotonicUs() + 250000;
        }
        if (!healthy && MonotonicUs() >= align_deadline) {
            fprintf(stderr, "AG32 PPS did not become aligned and healthy\n");
            return -1;
        }
        if (healthy && count == EDGE_COUNT &&
            atomic_load_explicit(&frames, memory_order_acquire) > (EDGE_COUNT - 1) * model->config.cycles)
            return VerifyFrames(model, edges);
        TK8710DelayMs(10);
    }
    fprintf(stderr, "PPS capture ended: GPIO=%u S0=%u cancelled=%d\n", count, atomic_load(&frames), Cancelled());
    return -1;
}

int main(int argc, char** argv)
{
    TK8710PpsConfig uart;
    TK8710PpsContext pps;
    unsigned restore_only = argc == 2 && strcmp(argv[1], "--restore") == 0;
    if (argc != 1 && !restore_only) return 2;
    setvbuf(stdout, NULL, _IOLBF, 0);
    signal(SIGTERM, Stop);
    signal(SIGINT, Stop);
    if (TK8710PpsGetDefaultConfig(&uart) || TK8710PpsInit(&pps, &uart)) {
        fprintf(stderr, "AG32 UART open failed\n");
        return 1;
    }
    if (restore_only) {
        int result = Restore(&pps);
        TK8710PpsClose(&pps);
        return result != 0;
    }
    int result = 1, spi_open = 0, saved = 0;
    struct gpiod_chip* chip = NULL;
    struct gpiod_line* line = NULL;
    TK8710PpsStatus original;
    TRM_MultiRateSlotCalcOutput calculated;
    uint32_t period;
    SpiConfig spi = {.speed = 16000000, .mode = 0, .bits = 8};
    if (TK8710PpsGetStatus(&pps, &original) || original.pending || !original.period) {
        fprintf(stderr, "AG32 initial status unavailable or period change pending\n");
        goto cleanup;
    }
    if (TK8710SpiInit(&spi)) goto cleanup;
    spi_open = 1;
    if (HardReset() || ConfigureSlots(&calculated, &period)) {
        fprintf(stderr, "TK8710 reset or time-slot configuration failed\n");
        goto cleanup;
    }
    const slotCfg_t* actual = TK8710GetSlotConfig();
    TrmPpsConfig config = {.cycle_us = calculated.framePeriod, .cycles = calculated.frameCount,
                           .rates = 1, .super_frames = 1, .frame_us = {calculated.framePeriod},
                           .s0_us = {actual->s0Cfg[0].timeLen}};
    TrmPpsModel model;
    if (TrmPpsModelInit(&model, &config, MonotonicUs()) ||
        TrmPpsDistance(actual->frameTimeLen, calculated.framePeriod) > model.tolerance) {
        fprintf(stderr, "TK8710 frame duration differs from slot calculator\n");
        goto cleanup;
    }
    if (SaveOriginal(&original)) {
        fprintf(stderr, "Cannot save AG32 recovery state\n");
        goto cleanup;
    }
    saved = 1;
    if (TK8710PpsSetOutput(&pps, 0)) {
        fprintf(stderr, "Cannot turn AG32 output off\n");
        goto cleanup;
    }
    chip = gpiod_chip_open("/dev/gpiochip1");
    if (chip) line = gpiod_chip_get_line(chip, 18);
    if (!line || gpiod_line_request_rising_edge_events(line, "tkg880-pps-test")) {
        perror("PPS GPIO request");
        goto cleanup;
    }
    TK8710ResetIrqCounters();
    if (TK8710GpioInit(0, TK8710_GPIO_EDGE_RISING, HandleChipIrq, NULL) ||
        TK8710GpioIrqEnable(0, 1) || TK8710Start(TK8710_MODE_MASTER, TK8710_WORK_MODE_CONTINUOUS)) {
        fprintf(stderr, "TK8710 external-sync start failed\n");
        goto cleanup;
    }
    result = Measure(&pps, line, period, &model) != 0;
cleanup:
    if (spi_open) {
        TK8710GpioIrqEnable(0, 0);
        if (HardReset()) result = 1;
        TK8710Rk3506Cleanup();
    }
    if (chip) gpiod_chip_close(chip);
    if (saved && Restore(&pps)) {
        fprintf(stderr, "AG32 restore failed, recovery record kept\n");
        result = 1;
    }
    TK8710PpsClose(&pps);
    printf("PPS_SELFTEST_END status=%d\n", result);
    return result;
}
