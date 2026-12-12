#!/bin/sh
set -eu

if [ "$#" -ne 2 ]; then
    echo 'Usage: tts.sh TEXT OUTPUT.wav' >&2
    exit 2
fi

dictionary=${OPEN_JTALK_DIC:-/var/lib/mecab/dic/open-jtalk/naist-jdic}
voice=${OPEN_JTALK_VOICE:-/usr/share/hts-voice/nitech-jp-atr503-m001/nitech_jp_atr503_m001.htsvoice}
pitch=${OPEN_JTALK_PITCH:-0}
work=$(mktemp -d "$(dirname -- "$2")/.open-jtalk.XXXXXX")
trap 'rm -rf -- "$work"' EXIT

printf '%s\n' "$1" | tr '\r\n' '  ' > "$work/input.txt"
open_jtalk -x "$dictionary" -m "$voice" -fm "$pitch" -ow "$work/speech.wav" \
    -ot "$work/trace" "$work/input.txt"
# Open JTalk labels its final silence in 100 ns units. Keep 20 ms after the
# last phoneme so the playback end event follows the audible end of the reply.
duration=$(LC_ALL=C awk '$1 ~ /^[0-9]+$/ && $2 ~ /^[0-9]+$/ && $3 ~ /-sil\+xx=/ {
    printf "%.3f", $1 / 10000000 + 0.020; exit
}' "$work/trace")
output=$2
set --
if [ -n "$duration" ]; then
    set -- -t "$duration"
fi
ffmpeg -nostdin -hide_banner -loglevel error -y -i "$work/speech.wav" \
    "$@" -ar 8000 -ac 1 -c:a pcm_s16le -f wav "$output"
