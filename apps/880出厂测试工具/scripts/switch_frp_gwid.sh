#!/bin/sh
set -eu

gwid=$1
active_lock=/userdata/tkg880-factory.active
frp_dir=/userdata/frp

configured_gwid() {
    awk -F'"' '/"gateway_id"[[:space:]]*:/ {print $4; exit}' /etc/config.json
}

watchdog_child() {
    watchdog=$(cat /var/run/start_frpc.lock/pid)
    case "$watchdog" in ''|*[!0-9]*|0|1) return 1 ;; esac
    tr '\0' '\n' < "/proc/$watchdog/cmdline" | grep -Fxq "$frp_dir/start_frpc.sh" || return 1
    for pid in $(pidof frpc 2>/dev/null || true); do
        parent=$(awk '/^PPid:/ {print $2; exit}' "/proc/$pid/status" 2>/dev/null) || continue
        if [ "$parent" = "$watchdog" ] && [ "$(readlink "/proc/$pid/exe")" = "$frp_dir/frpc" ]; then
            printf '%s\n' "$pid"
            return 0
        fi
    done
    return 1
}

[ ! -e "$active_lock" ] && [ "$(configured_gwid)" = "$gwid" ] || {
    echo "PCB session is still active or persisted GWID differs" >&2
    exit 1
}
pid=$(watchdog_child) || { echo "FRP watchdog or its child could not be verified" >&2; exit 1; }
if grep -Fq "\"rk3506-$gwid-ssh\"" "$frp_dir/frpc.generated.toml"; then
    echo FRP_SWITCH=already_configured
    exit 0
fi

log=/var/log/tkg880-frp-switch.log
: >> "$log"
trap '' HUP
(
    sleep 2
    if [ ! -e "$active_lock" ] && [ "$(configured_gwid)" = "$gwid" ] &&
       [ "$(watchdog_child)" = "$pid" ]; then
        kill -TERM "$pid"
        printf '%s requested FRP reload for %s\n' "$(date)" "$gwid"
    else
        printf '%s skipped FRP reload for %s because the board state changed\n' "$(date)" "$gwid"
    fi
) </dev/null >> "$log" 2>&1 &
echo FRP_SWITCH=queued
