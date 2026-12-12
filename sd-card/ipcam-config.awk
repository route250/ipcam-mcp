# Parse ipcam.conf into private files consumed by the SD boot scripts.
function invalid() {
    bad = 1
    printf "Invalid ipcam.conf at line %d\n", NR > "/dev/stderr"
    exit 1
}

# Only recognized settings participate in SSID/passphrase ordering.
function matches_key(name) {
    if (key != name) return 0
    if (ssid != "" && name != "WIFI_PASSPHRASE") invalid()
    return 1
}

function ipv4(value, octets, i, address) {
    if (split(value, octets, ".") != 4) return -1
    for (i = 1; i <= 4; i++) {
        if (octets[i] !~ /^(0|[1-9][0-9]*)$/ || octets[i] > 255) return -1
        address = 256 * address + octets[i]
    }
    return address + 0
}

function valid_cidr(value, fields, address, size) {
    if (split(value, fields, "/") != 2 || fields[2] !~ /^(0|[1-9][0-9]?)$/ ||
        fields[2] > 32) return 0
    address = ipv4(fields[1])
    size = 2 ^ (32 - fields[2])
    return address >= 0 && address % size == 0
}

BEGIN {
    wifi = out "/wpa_supplicant.conf"
    for (i = 1; i <= 255; i++) byte[sprintf("%c", i)] = sprintf("%02x", i)
}

{ sub(/\r$/, "") }
/\001/ { invalid() }
/^[ \t]*(#|$)/ { next }

{
    equals = index($0, "=")
    if (!equals) invalid()
    key = substr($0, 1, equals - 1)
    if (key == "" || key ~ /[[:space:][:cntrl:]]/) invalid()
    value = substr($0, equals + 1)
}

matches_key("TELNET_PASSWORD") {
    if (telnet++ || value !~ /^[ -~]{1,64}$/) invalid()
    print value > (out "/telnet-password")
    next
}

matches_key("AUDIO_SAMPLE_RATE") {
    if (audio_rate++ || value !~ /^(8000|16000)$/) invalid()
    print value > (out "/audio-sample-rate")
    next
}

matches_key("AUDIO_INPUT_VOLUME") {
    if (input_volume++ || value !~ /^[0-9]$/) invalid()
    print value > (out "/audio-input-volume")
    next
}

matches_key("WIFI_SSID") {
    if (!length(value) || length(value) > 32 || value ~ /[[:cntrl:]]/ ||
        seen_ssid["ssid:" value]++) invalid()
    for (i = 1; i <= length(value); i++) ssid = ssid byte[substr(value, i, 1)]
    next
}

matches_key("WIFI_PASSPHRASE") {
    if (ssid == "" || value !~ /^[ -~]{8,63}$/) invalid()
    if (!networks++) print "ctrl_interface=/tmp/ipcam-sd-wifi" > wifi
    printf "network={\n    ssid=%s\n    psk=\"%s\"\n    key_mgmt=WPA-PSK\n}\n", ssid, value > wifi
    ssid = ""
    next
}

matches_key("LAN_PROBE_IP") {
    if (ipv4(value) < 0) invalid()
    if (!seen_probe[value]++) print value > (out "/lan-probe-ip")
    probes++
    next
}

matches_key("LAN_CIDR") {
    if (cidr++ || !valid_cidr(value)) invalid()
    print value > (out "/lan-cidr")
    next
}

END {
    if (!bad && (ssid != "" || (!networks && (probes || cidr)))) invalid()
}
