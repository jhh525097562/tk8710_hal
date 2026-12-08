#include "tk8710_driver_api.h"
#include "tk8710_hal.h"
#include "tk8710_internal.h"
#include "tk8710_regs.h"

#include <inttypes.h>
#include <signal.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

#define MAC_REG(member) (MAC_BASE + offsetof(struct mac, member))
#define RESET_CHIP "gpiochip0"
#define RESET_LINE 13u
#define IRQ_WINDOW_US 1500000u
#define MIN_EVENTS 3u

static volatile sig_atomic_t stopped;
static uint32_t gpio_edges;
static int irq_enabled;

static void Stop(int number)
{
    (void)number;
    stopped = 1;
}

static void HandleGpioEdge(void* user)
{
    (void)user;
    ++gpio_edges;
    TK8710_IRQHandler();
}

static int HardReset(void)
{
    if (TK8710GpioSet(RESET_CHIP, RESET_LINE, 0) != TK8710_OK) return -1;
    TK8710DelayMs(10);
    if (TK8710GpioSet(RESET_CHIP, RESET_LINE, 1) != TK8710_OK) return -1;
    TK8710DelayMs(20);
    return 0;
}

static int ReadMac(uint16_t address, uint32_t* value)
{
    return TK8710SpiReadReg(address, value, 1);
}

static int WriteMac(uint16_t address, uint32_t value)
{
    return TK8710SpiWriteReg(address, &value, 1);
}

static int CheckIrq(const char* phase)
{
    slotCfg_t slots = {
        .msMode = TK8710_MODE_MASTER, .local_sync = TK8710_SYNC_MODE_LOCAL,
        .rateCount = 1, .rateModes = {TK8710_RATE_MODE_6},
        .s2Cfg = {{.byteLen = 20, .da_m = 19728}}, .md_agc = 1024
    };
    s_init_0 timing = {.data = 0};
    timing.b.bcn_agc = 32;
    timing.b.interval = 32;
    uint32_t enables;
    if (stopped || WriteMac(MAC_REG(init_0), timing.data) ||
        WriteMac(MAC_REG(init_9), 0) || ReadMac(MAC_REG(init_9), &enables) ||
        (enables & 0x00ffffffu) ||
        TK8710SetConfig(TK8710_CFG_TYPE_SLOT_CFG, &slots) != TK8710_OK) {
        fprintf(stderr, "IRQ %s: digital slot setup failed\n", phase);
        return -1;
    }
    TK8710ResetIrqCounters();
    gpio_edges = 0;
    if (TK8710GpioInit(0, TK8710_GPIO_EDGE_RISING, HandleGpioEdge, NULL) != TK8710_OK ||
        TK8710GpioIrqEnable(0, 1) != TK8710_OK) {
        fprintf(stderr, "IRQ %s: GPIO registration failed\n", phase);
        return -1;
    }
    irq_enabled = 1;
    int started = TK8710Start(TK8710_MODE_MASTER, TK8710_WORK_MODE_CONTINUOUS);
    uint64_t begin = TK8710GetMonotonicTimeUs();
    while (!stopped && started == TK8710_OK && TK8710GetMonotonicTimeUs() - begin < IRQ_WINDOW_US) {
        TK8710DelayMs(10);
    }
    TK8710GpioIrqEnable(0, 0);
    irq_enabled = 0;
    uint32_t s0 = TK8710GetIrqCounter(TK8710_IRQ_S0);
    uint32_t s2 = TK8710GetIrqCounter(TK8710_IRQ_S2);
    int passed = !stopped && started == TK8710_OK && gpio_edges >= MIN_EVENTS &&
                 s0 >= MIN_EVENTS && s2 >= MIN_EVENTS;
    printf("IRQ_RESULT phase=%s gpio=%" PRIu32 " s0=%" PRIu32 " s2=%" PRIu32
           " window_ms=1500 passed=%d\n", phase, gpio_edges, s0, s2, passed);
    return passed ? 0 : -1;
}

static int CheckReset(uint32_t baseline)
{
    uint32_t marker = baseline ^ 0xa5u;
    uint32_t written = 0, after = 0;
    if (stopped || WriteMac(MAC_REG(init_6), marker) ||
        ReadMac(MAC_REG(init_6), &written) || written != marker) {
        fprintf(stderr, "RESET: volatile marker write/read failed\n");
        printf("RESET_RESULT passed=0\n");
        return -1;
    }
    int passed = !HardReset() && !ReadMac(MAC_REG(init_6), &after) && after == baseline;
    printf("RESET_RESULT address=0x%04x baseline=%08" PRIx32 " marker=%08" PRIx32
           " readback=%08" PRIx32 " passed=%d\n", (unsigned)MAC_REG(init_6),
           baseline, written, after, passed);
    return passed ? 0 : -1;
}

int main(int argc, char** argv)
{
    int test_irq = 1;
    int test_reset = 1;
    if (argc == 2 && strcmp(argv[1], "--irq-only") == 0) {
        test_reset = 0;
    } else if (argc == 2 && strcmp(argv[1], "--reset-only") == 0) {
        test_irq = 0;
    } else if (argc != 1) {
        fprintf(stderr, "Usage: %s [--irq-only | --reset-only]\n", argv[0]);
        return 2;
    }
    SpiConfig spi = {.speed = 16000000, .mode = 0, .bits = 8};
    uint32_t baseline, version;
    int result = 1;
    setvbuf(stdout, NULL, _IOLBF, 0);
    signal(SIGINT, Stop);
    signal(SIGTERM, Stop);
    if (TK8710SpiInit(&spi) != TK8710_OK) {
        fprintf(stderr, "SPI initialization failed\n");
        return 1;
    }
    if (HardReset() || ReadMac(MAC_REG(obv_8), &version) ||
        version == 0 || version == UINT32_MAX || ReadMac(MAC_REG(init_6), &baseline)) {
        fprintf(stderr, "Hardware reset baseline or SPI version read failed\n");
        goto cleanup;
    }
    printf("SPI_PROBE version=%08" PRIx32 " reset_baseline=%08" PRIx32 "\n", version, baseline);
    int before = test_irq ? CheckIrq("before") : 0;
    int reset = test_reset ? CheckReset(baseline) : 0;
    int after = 0;
    if (test_irq && test_reset) {
        after = reset == 0 ? CheckIrq("after") : -1;
    }
    result = before || reset || after;
cleanup:
    if (irq_enabled) TK8710GpioIrqEnable(0, 0);
    if (HardReset()) {
        fprintf(stderr, "Cleanup hard reset failed\n");
        result = 1;
    }
    TK8710Rk3506Cleanup();
    printf("SELFTEST_END status=%d\n", result);
    return result;
}
