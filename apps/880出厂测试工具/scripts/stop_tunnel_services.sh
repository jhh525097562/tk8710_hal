#!/bin/sh
set -eu

# The normal stop script also handles FRP. Keep the maintenance link running.
reset=/usr/bin/tk8710_reset
[ -x "$reset" ] || { echo "TK8710 reset tool missing" >&2; exit 1; }

killall -q -TERM tdaemon.sh 2>/dev/null || true
count=0
while pidof tdaemon.sh >/dev/null && [ "$count" -lt 5 ]; do
    sleep 1
    count=$((count + 1))
done
if pidof tdaemon.sh >/dev/null; then
    killall -q -KILL tdaemon.sh 2>/dev/null || true
fi
! pidof tdaemon.sh >/dev/null || { echo "Gateway supervisor is still running" >&2; exit 1; }

killall -q -KILL tk8710_gw mqtt_bridge web_server 2>/dev/null || true
count=0
while pidof tk8710_gw mqtt_bridge web_server >/dev/null && [ "$count" -lt 5 ]; do
    sleep 1
    count=$((count + 1))
done
! pidof tk8710_gw mqtt_bridge web_server >/dev/null || { echo "Gateway services are still running" >&2; exit 1; }
"$reset"
