#!/bin/sh

set -u

OVERALL_FAIL=0
RUN_COUNT=0

pass_item() {
    echo "[PASS] $1"
}

fail_item() {
    local item="$1"
    local reason="$2"
    OVERALL_FAIL=1
    echo "[FAIL] $item $reason"
    echo "[DATA] ${item}_error=$reason"
}

data_item() {
    echo "[DATA] $1=$2"
}

has_item() {
    local target="$1"
    shift
    for item in "$@"; do
        [ "$item" = "$target" ] && return 0
    done
    return 1
}

extract_json_string() {
    local key="$1"
    local file="$2"
    sed -n "s/.*\"${key}\"[[:space:]]*:[[:space:]]*\"\\([^\"]*\\)\".*/\\1/p" "$file" | head -n 1
}

test_firmware() {
    local file="/etc/device_version.json"
    local firmware_version
    local firmware_build_time

    [ -f "$file" ] || {
        fail_item "firmware_info" "device_version.json not found"
        return
    }

    firmware_version="$(extract_json_string "firmware_version" "$file")"
    firmware_build_time="$(extract_json_string "build_time" "$file")"

    if [ -z "$firmware_version" ] || [ -z "$firmware_build_time" ]; then
        fail_item "firmware_info" "firmware fields missing"
        return
    fi

    pass_item "firmware_info"
    data_item "firmware_version" "$firmware_version"
    data_item "firmware_build_time" "$firmware_build_time"
}

signature_field() {
    local line="$1"
    local key="$2"
    echo "$line" | tr ';' '\n' | sed -n "s/^${key}=//p" | head -n 1
}

test_app() {
    local file="/userdata/app/mqtt_bridge"
    local signature
    local app_version
    local app_build_time

    [ -f "$file" ] || {
        fail_item "app_info" "mqtt_bridge not found"
        return
    }

    if command -v strings >/dev/null 2>&1; then
        signature="$(strings "$file" | grep "TLG510_BUILD_SIGNATURE" | head -n 1)"
    else
        signature="$(grep -a "TLG510_BUILD_SIGNATURE" "$file" | head -n 1)"
    fi

    [ -n "$signature" ] || {
        fail_item "app_info" "build signature not found"
        return
    }

    signature="${signature#TLG510_BUILD_SIGNATURE:}"
    app_version="$(signature_field "$signature" "app_version")"
    app_build_time="$(signature_field "$signature" "build_time")"

    if [ -z "$app_version" ] || [ -z "$app_build_time" ]; then
        fail_item "app_info" "app signature fields missing"
        return
    fi

    pass_item "app_info"
    data_item "app_version" "$app_version"
    data_item "app_build_time" "$app_build_time"
}

usb_device_id_from_path() {
    local path="$1"
    local part
    local result=""

    for part in $(echo "$path" | tr '/' ' '); do
        case "$part" in
            *:*)
                result="${part%%:*}"
                ;;
        esac
    done

    echo "$result"
}

send_at() {
    local port="$1"
    local cmd="$2"
    local out="/tmp/tlg_at_$(basename "$port").txt"
    local reader_pid=""

    : > "$out"

    cat "$port" > "$out" 2>/dev/null &
    reader_pid="$!"
    sleep 1
    printf "%s\r\n" "$cmd" > "$port" 2>/dev/null || {
        kill "$reader_pid" >/dev/null 2>&1 || true
        wait "$reader_pid" 2>/dev/null || true
        return 1
    }
    sleep 1
    kill "$reader_pid" >/dev/null 2>&1 || true
    wait "$reader_pid" 2>/dev/null || true
    cat "$out" 2>/dev/null || true
}

configure_serial() {
    local port="$1"
    local baud="$2"

    stty -F "$port" "$baud" raw -echo cs8 -cstopb -parenb -ixon -ixoff -crtscts min 0 time 10 >/dev/null 2>&1 && return 0
    stty -F "$port" "$baud" cs8 -cstopb -parenb -echo -icanon -ixon -ixoff min 0 time 10 >/dev/null 2>&1
}

has_turmass_at_status() {
    grep -Eq 'AT_[^[:space:]]*' "$1"
}

read_turmass_version_once() {
    local port="$1"
    local out="$2"
    local reader_pid=""

    : > "$out"
    timeout 1 cat "$port" >/dev/null 2>&1 || true
    cat "$port" > "$out" 2>/dev/null &
    reader_pid="$!"
    sleep 1
    printf "AT\r\n" > "$port" 2>/dev/null || true
    sleep 1
    printf "AT+VER?\r\n" > "$port" 2>/dev/null || true
    sleep 3
    kill "$reader_pid" >/dev/null 2>&1 || true
    wait "$reader_pid" 2>/dev/null || true
}

parse_cat1_vendor() {
    sed '/^[[:space:]]*$/d;/^AT/d;/^OK/d;/^Revision:/d' "$1" | head -n 1 | tr -d '\r'
}

parse_cat1_revision() {
    sed -n 's/.*Revision:[[:space:]]*//p' "$1" | head -n 1 | tr -d '\r'
}

parse_imei() {
    grep -Eo '[0-9]{15}' "$1" | head -n 1
}

test_cat1() {
    local usb_net_path="/sys/class/net/usb0"
    local usb_event="${usb_net_path}/device/uevent"
    local usb_path
    local usb_id
    local tty
    local tty_path
    local tty_id
    local resp_file="/tmp/tlg_cat1_resp.txt"
    local ati_file="/tmp/tlg_cat1_ati.txt"
    local cgsn_file="/tmp/tlg_cat1_cgsn.txt"
    local vendor
    local revision
    local imei
    local found_tty=0

    [ -d "$usb_net_path" ] || {
        fail_item "cat1" "usb0 not found"
        return
    }
    [ -r "$usb_event" ] || {
        fail_item "cat1" "usb0 uevent not readable"
        return
    }
    grep -q '^DRIVER=' "$usb_event" || {
        fail_item "cat1" "usb0 driver missing"
        return
    }

    usb_path="$(readlink -f "${usb_net_path}/device" 2>/dev/null)"
    usb_id="$(usb_device_id_from_path "$usb_path")"
    [ -n "$usb_id" ] || {
        fail_item "cat1" "usb0 usb device id missing"
        return
    }

    for tty in /dev/ttyUSB*; do
        [ -e "$tty" ] || continue
        tty_path="$(readlink -f "/sys/class/tty/$(basename "$tty")/device" 2>/dev/null)"
        tty_id="$(usb_device_id_from_path "$tty_path")"
        [ "$tty_id" = "$usb_id" ] || continue
        found_tty=1

        send_at "$tty" "AT" > "$resp_file"
        grep -q "OK" "$resp_file" || continue

        send_at "$tty" "ATI" > "$ati_file"
        grep -q "OK" "$ati_file" || continue
        grep -q "Revision" "$ati_file" || continue

        send_at "$tty" "AT+CGSN" > "$cgsn_file"
        grep -q "OK" "$cgsn_file" || continue

        vendor="$(parse_cat1_vendor "$ati_file")"
        revision="$(parse_cat1_revision "$ati_file")"
        imei="$(parse_imei "$cgsn_file")"

        if [ -n "$vendor" ] && [ -n "$revision" ] && [ -n "$imei" ]; then
            pass_item "cat1"
            data_item "cat1_vendor" "$vendor"
            data_item "cat1_revision" "$revision"
            data_item "cat1_imei" "$imei"
            return
        fi
    done

    if [ "$found_tty" -eq 0 ]; then
        fail_item "cat1" "no ttyUSB matched usb0"
    else
        fail_item "cat1" "no valid AT port response"
    fi
}

test_wifi() {
    local output
    local wifi_mac

    output="$(ip link show wlan0 2>/dev/null)" || {
        fail_item "wifi" "wlan0 not found"
        return
    }
    wifi_mac="$(echo "$output" | sed -n 's/.*link\/ether[[:space:]]*\([0-9A-Fa-f:]*\).*/\1/p' | head -n 1)"

    echo "$wifi_mac" | grep -Eq '^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$' || {
        fail_item "wifi" "wifi mac missing"
        return
    }

    pass_item "wifi"
    data_item "wifi_mac" "$wifi_mac"
}

test_eth() {
    local output

    output="$(ip route show dev eth0 2>/dev/null)" || {
        fail_item "eth" "eth0 route command failed"
        return
    }
    [ -n "$output" ] || {
        fail_item "eth" "eth0 route empty"
        return
    }
    echo "$output" | grep -Eq '^default[[:space:]]+via[[:space:]]+' || {
        fail_item "eth" "eth0 default route missing"
        return
    }

    pass_item "eth"
}

test_turmass() {
    local port="/dev/ttyS1"
    local resp_file="/tmp/tlg_turmass_resp.txt"
    local probe_115200="/tmp/tlg_turmass_at_115200.txt"
    local probe_921600="/tmp/tlg_turmass_at_921600.txt"
    local version
    local baud=""
    local had_turmass_proc=0
    local attempt
    local attempt_file

    [ -e "$port" ] || {
        fail_item "turmass" "ttyS1 not found"
        return
    }

    if ps | grep "[t]urmass_proc" >/dev/null 2>&1; then
        had_turmass_proc=1
        killall turmass_proc >/dev/null 2>&1 || true
        sleep 1
    fi

    configure_serial "$port" 921600 || true
    send_at "$port" "AT" > "$probe_921600"
    if has_turmass_at_status "$probe_921600"; then
        baud="921600"
    else
        configure_serial "$port" 115200 || true
        send_at "$port" "AT" > "$probe_115200"
        if has_turmass_at_status "$probe_115200"; then
            baud="115200"
        else
            {
                echo "[AT 921600]"
                cat "$probe_921600" 2>/dev/null || true
                echo "[AT 115200]"
                cat "$probe_115200" 2>/dev/null || true
            } > "$resp_file"
        fi
    fi

    if [ -z "$baud" ]; then
        [ "$had_turmass_proc" -eq 1 ] && restart_turmass_proc
        fail_item "turmass" "AT status probe failed"
        return
    fi

    : > "$resp_file"
    configure_serial "$port" "$baud" || true
    for attempt in 1 2 3 4 5; do
        attempt_file="/tmp/tlg_turmass_ver_${baud}_${attempt}.txt"
        read_turmass_version_once "$port" "$attempt_file"
        {
            echo "[try=$attempt baud=$baud]"
            cat "$attempt_file" 2>/dev/null || true
        } >> "$resp_file"
        version="$(sed -n 's/.*+VER:[[:space:]]*//p' "$attempt_file" | head -n 1 | tr -d '\r')"
        [ -n "$version" ] && break
    done

    if [ -z "$version" ]; then
        [ "$had_turmass_proc" -eq 1 ] && restart_turmass_proc
        fail_item "turmass" "version missing"
        return
    fi

    pass_item "turmass"
    data_item "turmass_version" "$version"
    data_item "turmass_baud" "$baud"
    [ "$had_turmass_proc" -eq 1 ] && restart_turmass_proc
}

test_restore() {
    local marker="/tmp/tlg_restore_test_result"
    local timeout_s=120
    local elapsed=0

    rm -f "$marker"
    echo "[INFO] restore test waiting for marker: $marker"

    while [ "$elapsed" -lt "$timeout_s" ]; do
        if [ -f "$marker" ]; then
            if grep -q '^restore_pressed=1' "$marker"; then
                pass_item "restore"
                while IFS= read -r line; do
                    case "$line" in
                        *=*)
                            data_item "restore_${line%%=*}" "${line#*=}"
                            ;;
                    esac
                done < "$marker"
                return
            fi
        fi
        sleep 1
        elapsed=$((elapsed + 1))
    done

    fail_item "restore" "restore marker timeout"
}

restart_turmass_proc() {
    if [ -x /userdata/app/turmass_proc ] && ! ps | grep "[t]urmass_proc" >/dev/null 2>&1; then
        nohup /userdata/app/turmass_proc >/tmp/turmass_proc.factory_test.log 2>&1 &
        sleep 1
    fi
}

main() {
    if [ "$#" -eq 0 ]; then
        fail_item "factory_test" "no test item selected"
        exit 1
    fi

    if has_item "firmware" "$@"; then
        RUN_COUNT=$((RUN_COUNT + 1))
        test_firmware
    fi
    if has_item "app" "$@"; then
        RUN_COUNT=$((RUN_COUNT + 1))
        test_app
    fi
    if has_item "cat1" "$@"; then
        RUN_COUNT=$((RUN_COUNT + 1))
        test_cat1
    fi
    if has_item "wifi" "$@"; then
        RUN_COUNT=$((RUN_COUNT + 1))
        test_wifi
    fi
    if has_item "eth" "$@"; then
        RUN_COUNT=$((RUN_COUNT + 1))
        test_eth
    fi
    if has_item "turmass" "$@"; then
        RUN_COUNT=$((RUN_COUNT + 1))
        test_turmass
    fi
    if has_item "restore" "$@"; then
        RUN_COUNT=$((RUN_COUNT + 1))
        test_restore
    fi

    if [ "$RUN_COUNT" -eq 0 ]; then
        fail_item "factory_test" "no valid test item selected"
        exit 1
    fi

    if [ "$OVERALL_FAIL" -eq 0 ]; then
        pass_item "factory_test"
        exit 0
    fi

    echo "[FAIL] factory_test"
    exit 1
}

main "$@"
