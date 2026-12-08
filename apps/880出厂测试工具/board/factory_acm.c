#include "hal_api.h"
#include "tk8710_internal.h"
#include "tk8710_hal.h"
#include "tk8710_rf_regs.h"
#include "tk8710_regs.h"
#include "trm_api.h"

#include <signal.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

void TRM_FactoryAcmSetInterval(uint32_t interval_ms);
int TRM_FactoryAcmTakeResult(int* result);

static volatile sig_atomic_t stopped;
static unsigned int received_callbacks;

static void RecordReceive(const TRM_RxDataList* data)
{
    if (data && data->userCount) {
        __atomic_add_fetch(&received_callbacks, 1, __ATOMIC_RELAXED);
    }
}

static void Stop(int signal_number)
{
    (void)signal_number;
    stopped = 1;
}

static int ReadFactor(FILE* stream)
{
    char line[512];
    unsigned int channels = 0;
    while (fgets(line, sizeof(line), stream)) {
        unsigned int channel, i, q;
        if (sscanf(line, "通道[%u]: I_factor=0x%x, Q_factor=0x%x", &channel, &i, &q) == 3) {
            if (channel >= 8 || i > 0x3ffff || q > 0x3ffff || (channels & (1u << channel))) {
                return -1;
            }
            channels |= 1u << channel;
            if (channels == 0xff) return 0;
        } else if (strstr(line, "===")) {
            return -1;
        }
    }
    return -1;
}

static int ReadPeriodic(FILE* stream)
{
    char line[512];
    clearerr(stream);
    while (fgets(line, sizeof(line), stream)) {
        if (strstr(line, "| PERIODIC ===")) return ReadFactor(stream);
    }
    return -1;
}

static int VerifyFrequency(uint32_t frequency)
{
    const uint16_t addresses[] = {RF_CMD_FRF_RX_MSB >> 8, RF_CMD_FRF_RX_MID >> 8,
                                  RF_CMD_FRF_RX_LSB >> 8};
    uint32_t expected = (uint32_t)(frequency / RF_SX1255_FREQ_STEP);
    uint32_t original;
    uint16_t selection = MAC_BASE + offsetof(struct mac, init_9);
    if (TK8710ReadReg(TK8710_REG_TYPE_GLOBAL, selection, &original) != TK8710_OK) return -1;
    int result = -1;
    for (uint8_t channel = 0; channel < 8; ++channel) {
        uint32_t word = 0;
        for (unsigned int byte = 0; byte < 3; ++byte) {
            uint32_t value;
            if (tk8710_rf_read(channel, addresses[byte], &value) != TK8710_OK) goto restore;
            word = (word << 8) | (value & 0xff);
        }
        printf("ACM_RF channel=%u requested_hz=%u applied_hz=%.3f word=%06x\n",
               channel, frequency, word * RF_SX1255_FREQ_STEP, word);
        if (word != expected) goto restore;
    }
    result = 0;
restore:
    if (TK8710WriteReg(TK8710_REG_TYPE_GLOBAL, selection, original) != TK8710_OK) return -1;
    return result;
}

static int Run(uint32_t frequency, unsigned int interval_ms, unsigned int timeout_s)
{
    ChiprfConfig rf = {
        .rftype = TK8710_RF_TYPE_1255_1M, .Freq = frequency, .rxgain = 0x7e, .txgain = 0x2e
    };
    if (access("TxDC/txadc.txt", R_OK)) {
        /* Use the same nominal TX DC values as the existing standalone sweep service. */
        const TxAdcConfig nominal[8] = {
            {0x0450, 0x0450}, {0x0a00, 0x1080}, {0x0750, 0x1500}, {0x0400, 0x0b00},
            {0x08a0, 0x07a0}, {0x0990, (int16_t)0xff00}, {0x0850, 0x08c8}, {0x0950, 0x0a00}
        };
        memcpy(rf.txadc, nominal, sizeof(nominal));
        puts("ACM_TXDC source=factory_default");
    } else {
        puts("ACM_TXDC source=board_file");
    }
    ChipConfig chip = {
        .bcn_agc = 32, .interval = 32, .conti_mode = 1, .ant_en = 0xff, .rf_sel = 0xff,
        .tx_bcn_en = 0, .rf_model = 1, .irq_ctrl0 = 0x7ff, .rfConfig = &rf
    };
    TK8710HalInitCfg configuration = {
        .chipInitCfg = &chip,
        .trmCfg = {.beamMaxUsers = 3000, .beamTimeoutMs = 10000, .maxFrameCount = 2,
                   .onRxData = RecordReceive}
    };
    if (access("CaliFactor/CaliFactor0.txt", F_OK) == 0 ||
        TK8710HalInit(&configuration) != TK8710_HAL_OK) {
        fprintf(stderr, "ACM HAL init failed or invalid work directory\n");
        return 1;
    }
    FILE* factors = fopen("CaliFactor/CaliFactor0.txt", "r");
    int exit_code = 1;
    unsigned int valid = 0;
    printf("ACM_INIT freq_hz=%u status=ok\n", frequency);
    if (!factors || fseek(factors, 0, SEEK_END) != 0) {
        fprintf(stderr, "ACM factor log unavailable after HAL init\n");
        goto cleanup;
    }
    if (stopped || access("../cancel", F_OK) == 0) goto cleanup;

    slotCfg_t slot = {
        .msMode = TK8710_MODE_MASTER, .local_sync = TK8710_SYNC_MODE_LOCAL,
        .brdUserNum = 1, .antEn = 0xff, .rfSel = 0xff, .txBeamCtrlMode = 1,
        .txBcnAntEn = 0, .md_agc = 1024, .rateCount = 1,
        .brdFreq = {20000}, .rateModes = {TK8710_RATE_MODE_6},
        .s0Cfg = {{.centerFreq = frequency}},
        .s2Cfg = {{.centerFreq = frequency, .byteLen = 20, .da_m = 19728}},
        .s3Cfg = {{.centerFreq = frequency, .byteLen = 20, .da_m = 19728}}
    };
    if (VerifyFrequency(frequency) || TK8710HalCfg(&slot) != TK8710_HAL_OK ||
        TK8710HalStart() != TK8710_HAL_OK) {
        fprintf(stderr, "ACM slot setup failed\n");
        goto cleanup;
    }

    uint64_t start = TK8710GetMonotonicTimeUs();
    uint64_t last_irq = start;
    uint64_t last_result = start;
    uint32_t s2 = TK8710GetIrqCounter(TK8710_IRQ_S2);
    TRM_FactoryAcmSetInterval(interval_ms);
    while (!stopped && !TRM_IsShutdownRequested() && access("../cancel", F_OK) != 0) {
        uint64_t now = TK8710GetMonotonicTimeUs();
        uint32_t current_s2 = TK8710GetIrqCounter(TK8710_IRQ_S2);
        if (s2 != current_s2) {
            s2 = current_s2;
            last_irq = now;
        }
        if (now - last_irq > 5000000) {
            fprintf(stderr, "ACM S2 interrupt stalled: %u\n", s2);
            break;
        }
        if (now - start > (uint64_t)timeout_s * 1000000) {
            fprintf(stderr, "ACM frequency timeout: %u\n", frequency);
            break;
        }
        if (now - last_result > (uint64_t)interval_ms * 1000 + 15000000) {
            fprintf(stderr, "ACM request timeout: %u\n", frequency);
            break;
        }
        int result;
        if (TRM_FactoryAcmTakeResult(&result)) {
            last_result = now;
            if (result != 1 || ReadPeriodic(factors)) {
                fprintf(stderr, "ACM result or factor record invalid: %d\n", result);
                break;
            }
            printf("ACM_PERIODIC freq_hz=%u valid=%u s2=%u\n", frequency, ++valid, s2);
            if (valid == 100) {
                exit_code = 0;
                break;
            }
        }
        usleep(20000);
    }
cleanup:
    TRM_FactoryAcmSetInterval(0);
    if (factors) fclose(factors);
    if (TK8710HalReset() != TK8710_HAL_OK) exit_code = 1;
    printf("ACM_RX freq_hz=%u callbacks=%u\n", frequency,
           __atomic_load_n(&received_callbacks, __ATOMIC_RELAXED));
    printf("ACM_END freq_hz=%u valid=%u status=%d\n", frequency, valid, exit_code);
    return exit_code;
}

int main(int argc, char** argv)
{
    if (argc == 2 && strcmp(argv[1], "--version") == 0) {
        puts("TKG880 factory-acm 2");
        return 0;
    }
    unsigned int frequency, interval_ms, timeout_s;
    char extra;
    if (argc != 4 || sscanf(argv[1], "%u%c", &frequency, &extra) != 1 ||
        sscanf(argv[2], "%u%c", &interval_ms, &extra) != 1 ||
        sscanf(argv[3], "%u%c", &timeout_s, &extra) != 1 ||
        frequency < 470000000 || frequency > 510000000 ||
        interval_ms < 100 || interval_ms > 60000 || timeout_s < 10 || timeout_s > 7200) {
        fprintf(stderr, "Usage: factory_acm frequency_hz interval_ms timeout_s\n");
        return 2;
    }
    setvbuf(stdout, NULL, _IOLBF, 0);
    signal(SIGINT, Stop);
    signal(SIGTERM, Stop);
    return Run(frequency, interval_ms, timeout_s);
}
