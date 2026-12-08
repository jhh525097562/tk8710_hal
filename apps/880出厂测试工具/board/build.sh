#!/usr/bin/env bash
set -euo pipefail

project="$(cd "$(dirname "$0")/.." && pwd)"
hal="$(realpath "${1:?Usage: build.sh HAL_ROOT}")"
scratch="$(mktemp -d)"
trap 'rm -rf -- "$scratch"' EXIT
output="$(realpath -m "${FACTORY_OUTPUT_DIR:-$project/bin}")"
mkdir -p "$output"
cd "$hal"
targets=(TestTRMmain)
if [[ "${FACTORY_RF_ONLY:-0}" == 1 ]]; then
    targets=(tk8710_gw Test8710RFTxTone Test8710RxSensitivity Test8710W_R_Reg)
fi
TK8710_BUILD_DIR="$scratch" bash cmake/build_rk3506.sh "${targets[@]}"
cc=arm-buildroot-linux-gnueabihf-gcc
flags=(-O2 -Wall -Wextra -DPLATFORM_RK3506 -Iinc -Iinc/driver -Iinc/trm -Iinc/phy -Iport)
"$cc" "${flags[@]}" -DTK8710_FACTORY_ACM -c src/trm/trm_core.c -o "$scratch/trm_core.o"
"$cc" "${flags[@]}" -DTK8710_FACTORY_ACM -c src/driver/tk8710_core.c -o "$scratch/driver_acm.o"
"$cc" "${flags[@]}" "$project/board/factory_acm.c" "$scratch/trm_core.o" \
    "$scratch/driver_acm.o" "$scratch/libtk8710_hal_complete.a" -lgpiod -lpthread -lm \
    -o "$output/factory_acm"
"$cc" "${flags[@]}" -DTK8710_FACTORY_DESENSE -c src/trm/trm_core.c -o "$scratch/trm_desense.o"
"$cc" "${flags[@]}" -Werror -DTK8710_FACTORY_DESENSE \
    "$project/board/factory_desense.c" src/tk8710_scan_service.c "$scratch/trm_desense.o" \
    "$scratch/libtk8710_hal_complete.a" -lgpiod -lpthread -lm -o "$output/factory_desense"
if [[ "${FACTORY_RF_ONLY:-0}" == 1 ]]; then
    for name in "${targets[@]}"; do
        install -m755 "$scratch/$name" "$output/$name"
    done
    exit 0
fi
"$cc" -O2 -Wall -Wextra -Werror "$project/board/factory_io.c" -o "$project/bin/factory_io"
"$cc" "${flags[@]}" -Werror "$project/board/factory_irq_reset.c" \
    "$scratch/libtk8710_hal_complete.a" -lgpiod -lpthread -lm -o "$project/bin/factory_irq_reset"
"$cc" "${flags[@]}" -ffunction-sections -fdata-sections -Isrc/gateway \
    -c src/gateway/tk8710_gw_gps.c -o "$scratch/gw_gps_factory.o"
"$cc" "${flags[@]}" -Werror -std=gnu11 -D_FILE_OFFSET_BITS=64 -D_TIME_BITS=64 \
    -I src/gateway -I src/trm -Wl,--gc-sections "$project/board/factory_pps_sync.c" \
    "$scratch/gw_gps_factory.o" "$scratch/libtk8710_hal_complete.a" -lgpiod -lpthread -lm \
    -o "$project/bin/factory_pps_sync"
"$cc" -O2 -D_FILE_OFFSET_BITS=64 -D_TIME_BITS=64 -std=c11 -Wall -Wextra -Werror \
    "$project/../pps_counter/pps_counter.c" -lgpiod -o "$project/bin/pps_counter"
