#!/bin/sh
# Dedicated test station only. The caller owns the PMK file.
set -eu
ssid=${1:?usage: station_stress.sh SSID PMK_FILE [RECONNECTS [FIVE_MINUTE_BLOCKS]]}
key=${2:?missing PMK file}
rounds=${3-100}
blocks=${4-6}
for count in "$rounds" "$blocks"; do
    case "$count" in ''|*[!0-9]*) exit 2;; esac
done
[ "$rounds" -le 1000 ] && [ "$blocks" -le 12 ] || exit 2
[ -r "$key" ] && command -v wifi_switch >/dev/null || exit 2

offline() {
    addr=$(ip -4 -o addr show dev wlan0) || return 1
    routes=$(ip route show dev wlan0) || return 1
    [ -z "$addr" ] && [ -z "$routes" ]
}

sample() {
    echo "SAMPLE $1"
    cat /proc/uptime
    grep -E '^(MemFree|MemAvailable):' /proc/meminfo
    grep 'wlan0:' /proc/net/dev
    if [ -r /sys/kernel/debug/net_queue ]; then
        grep ' wlan0 ' /sys/kernel/debug/net_queue
    fi
}

connect() {
    wifi_switch sta "$ssid" --pmk-stdin < "$key" || return 1
    n=0
    while [ "$n" -lt 25 ]; do
        set -- $(ip route | grep '^default via .* dev wlan0')
        if [ "${1-}" = default ] && [ "${5-}" = wlan0 ]; then
            gateway=$3
            ip -4 -o addr show dev wlan0 | grep 'inet ' || return 1
            return 0
        fi
        n=$((n + 1))
        sleep 1
    done
    echo DHCP_MISSING
    return 1
}

check_gateway() {
    result=$(ping -q -c 3 "$gateway") || { echo "$result"; return 1; }
    echo "$result"
    case "$result" in
        *"3 packets transmitted, 3 packets received,"*|*"3 packets transmitted, 3 received,"*) return 0;;
        *) return 1;;
    esac
}

disconnect() {
    wifi_switch off
    sleep 2
    offline
    echo DISCONNECT_VERIFIED
}

offline || { echo WLAN0_NOT_IDLE; exit 1; }
trap 'wifi_switch off || echo CLEANUP_FAILED' EXIT
trap 'exit 1' HUP INT TERM
sample initial
connect
check_gateway
sample connected
fail=0
block=0
while [ "$block" -lt "$blocks" ]; do
    block=$((block + 1))
    echo "LARGE_PING $block"
    if ! ping -q -i 0.2 -s 1400 -c 1501 "$gateway"; then
        echo LARGE_PING_FAILED
        fail=1
    fi
    sample "load-$block"
done
disconnect
sample idle
i=0
while [ "$i" -lt "$rounds" ]; do
    i=$((i + 1))
    echo "RECONNECT $i"
    if connect && check_gateway; then
        echo REJOIN_OK
    else
        echo REJOIN_FAILED
        fail=1
    fi
    disconnect
    if [ $((i % 10)) -eq 0 ]; then sample "idle-$i"; fi
done
trap - EXIT
exit "$fail"
