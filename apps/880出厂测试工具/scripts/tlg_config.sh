#!/bin/sh

set -u

GATEWAY_ID="${1:-}"
MAC_ADDR="${2:-}"

CONFIG_FILES="/oem/config.json /etc/config.json"
IFACE_FILES="/oem/interfaces /etc/network/interfaces"
SED_EXT="-E"

log() {
    echo "[INFO] $*"
}

pass_file() {
    echo "[PASS] $1"
}

fail_file() {
    echo "[FAIL] $1 $2" >&2
    exit 1
}

fail() {
    echo "[ERROR] $*" >&2
    exit 1
}

detect_sed_ext() {
    if printf 'a\n' | sed -E 's/a/a/' >/dev/null 2>&1; then
        SED_EXT="-E"
    else
        SED_EXT="-r"
    fi
}

validate_args() {
    echo "$GATEWAY_ID" | grep -Eq '^[0-9A-Fa-f]{16}$' || fail "invalid gateway_id: $GATEWAY_ID"
    echo "$MAC_ADDR" | grep -Eq '^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$' || fail "invalid mac: $MAC_ADDR"
}

try_remount_rw() {
    local mount_path="$1"
    mount -o remount,rw "$mount_path" >/dev/null 2>&1 || true
}

verify_config_file() {
    local cfg_file="$1"
    local pub_line
    local sub_line

    grep -Eq "\"gateway_id\"[[:space:]]*:[[:space:]]*\"${GATEWAY_ID}\"" "$cfg_file" || return 1

    pub_line="$(grep -E '\"pub_topic\"[[:space:]]*:' "$cfg_file" || true)"
    sub_line="$(grep -E '\"sub_topic\"[[:space:]]*:' "$cfg_file" || true)"

    case "$pub_line" in
        *"tkg${GATEWAY_ID}/msg/up"*|*"tkg${GATEWAY_ID}\\/msg\\/up"*) ;;
        *) return 1 ;;
    esac

    case "$sub_line" in
        *"tkg${GATEWAY_ID}/msg/down"*|*"tkg${GATEWAY_ID}\\/msg\\/down"*) ;;
        *) return 1 ;;
    esac

    return 0
}

patch_config_file() {
    local cfg_file="$1"
    local tmp_file="/tmp/$(basename "$cfg_file").$$.tmp"

    [ -f "$cfg_file" ] || fail_file "$cfg_file" "not found"

    sed $SED_EXT \
        -e "s|(\"gateway_id\"[[:space:]]*:[[:space:]]*\")[^\"]*(\")|\1${GATEWAY_ID}\2|" \
        -e "s|(\"pub_topic\"[[:space:]]*:[[:space:]]*\"tkg)[^\"/\\\\]*(\\\\?/msg\\\\?/up\")|\1${GATEWAY_ID}\2|" \
        -e "s|(\"sub_topic\"[[:space:]]*:[[:space:]]*\"tkg)[^\"/\\\\]*(\\\\?/msg\\\\?/down\")|\1${GATEWAY_ID}\2|" \
        "$cfg_file" > "$tmp_file" || fail_file "$cfg_file" "patch failed"

    verify_config_file "$tmp_file" || {
        rm -f "$tmp_file"
        fail_file "$cfg_file" "verify patched config failed"
    }

    cat "$tmp_file" > "$cfg_file" || {
        rm -f "$tmp_file"
        fail_file "$cfg_file" "write failed"
    }
    rm -f "$tmp_file"

    verify_config_file "$cfg_file" || fail_file "$cfg_file" "verify written config failed"
    pass_file "$cfg_file"
}

verify_iface_file() {
    local iface_file="$1"

    awk -v mac="$MAC_ADDR" '
        $1 ~ /^(iface|auto|allow-.*|mapping|source|source-directory)$/ { eth = 0 }
        $1 == "iface" && $2 == "eth0" && $3 == "inet" { eth = 1; stanzas++ }
        eth && $1 == "hwaddress" {
            addresses++
            if ($2 == "ether" && tolower($3) == tolower(mac)) matches++
        }
        END { exit !(stanzas == 1 && addresses == 1 && matches == 1) }
    ' "$iface_file"
}

patch_iface_file() {
    local iface_file="$1"
    local tmp_file="/tmp/$(basename "$iface_file").$$.tmp"

    [ -f "$iface_file" ] || fail_file "$iface_file" "not found"

    awk -v mac="$MAC_ADDR" '
        $1 ~ /^(iface|auto|allow-.*|mapping|source|source-directory)$/ { eth = 0 }
        $1 == "iface" && $2 == "eth0" && $3 == "inet" {
            eth = 1
            print
            print "hwaddress ether " mac
            next
        }
        eth && $1 == "hwaddress" { next }
        { print }
    ' "$iface_file" > "$tmp_file" || fail_file "$iface_file" "patch failed"
    verify_iface_file "$tmp_file" || {
        rm -f "$tmp_file"
        fail_file "$iface_file" "verify patched iface failed"
    }

    cat "$tmp_file" > "$iface_file" || {
        rm -f "$tmp_file"
        fail_file "$iface_file" "write failed"
    }
    rm -f "$tmp_file"

    verify_iface_file "$iface_file" || fail_file "$iface_file" "verify written iface failed"
    pass_file "$iface_file"
}

main() {
    validate_args
    detect_sed_ext

    try_remount_rw /
    try_remount_rw /oem

    for file in $CONFIG_FILES; do
        patch_config_file "$file"
    done

    for file in $IFACE_FILES; do
        patch_iface_file "$file"
    done

    sync
    log "all parameter config verified"
}

main "$@"
