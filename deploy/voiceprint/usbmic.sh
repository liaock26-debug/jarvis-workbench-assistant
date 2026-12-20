#!/bin/bash
# One clean microphone for Jarvis out of the two USB microphones: low hum removed, both mixed, louder.
#   bash ~/jarvis_voiceprint/usbmic.sh on       建立並設成這台電腦的預設麥克風（Jarvis 按 V 就會用它）
#   bash ~/jarvis_voiceprint/usbmic.sh off      拿掉，改回網路攝影機的麥克風
#   bash ~/jarvis_voiceprint/usbmic.sh status
# The voiceprint keeps reading the raw microphones, so its left/right calibration is not affected.
# Nothing is linked automatically: if a microphone is unplugged, no sound is ever sent to the loudspeaker.
set -uo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"; RUN="$DIR/run"; mkdir -p "$RUN"
NAME=jarvis_usb_mic; CONF="$RUN/usbmic.conf"; PIDFILE="$RUN/usbmic.pid"; BEFORE="$RUN/usbmic.before"
GAIN="${JARVIS_USB_GAIN:-8.0}"   # 8 = +18 dB (at most 10)
mics() { pactl list short sources | awk '{print $2}' | grep -E '^alsa_input\.usb-' | grep -vi webcam; }
pid() { local p; p="$(cat "$PIDFILE" 2>/dev/null)" && [ -n "$p" ] && grep -qa "$CONF" "/proc/$p/cmdline" 2>/dev/null && echo "$p"; }
off() {
  local p id
  p="$(pid)" && kill "$p" && sleep 0.5
  rm -f "$PIDFILE"
  for id in $(pactl list short modules | awk -F'\t' -v n="sink_name=$NAME" '$2=="module-null-sink" && index($3,n){print $1}'); do pactl unload-module "$id"; done
}
on() {
  local list n i
  mapfile -t list < <(mics); n=${#list[@]}
  [ "$n" = 2 ] || { echo "[FAIL] 需要 2 支 USB 麥克風，現在有 $n 支"; return 1; }
  [ "$(pactl get-default-source)" = "$NAME" ] || pactl get-default-source >"$BEFORE"
  off
  pactl load-module module-null-sink media.class=Audio/Source/Virtual sink_name="$NAME" channel_map=mono rate=48000 \
    sink_properties=device.description=Jarvis_USB_x2 >/dev/null || { echo "[FAIL] 建不起虛擬麥克風"; return 1; }
  { cat <<C
context.properties = { log.level = 1 }
context.spa-libs = { audio.convert.* = audioconvert/libspa-audioconvert  support.* = support/libspa-support }
context.modules = [
  { name = libpipewire-module-rt args = { } flags = [ ifexists nofail ] }
  { name = libpipewire-module-protocol-native }
  { name = libpipewire-module-client-node }
  { name = libpipewire-module-adapter }
C
    for i in 1 2; do cat <<C
  { name = libpipewire-module-filter-chain args = {
      node.description = "Jarvis USB $i"
      filter.graph = {
        nodes = [
          { type = builtin name = hp1 label = bq_highpass control = { "Freq" = 130.0 "Q" = 0.54 } }
          { type = builtin name = hp2 label = bq_highpass control = { "Freq" = 130.0 "Q" = 1.31 } }
          { type = builtin name = amp label = mixer control = { "Gain 1" = $GAIN } }
        ]
        links = [ { output = "hp1:Out" input = "hp2:In" } { output = "hp2:Out" input = "amp:In 1" } ]
        inputs = [ "hp1:In" ]  outputs = [ "amp:Out" ]
      }
      capture.props = { node.name = "jarvis_usb_in$i" node.autoconnect = false audio.position = [ MONO ] }
      playback.props = { node.name = "jarvis_usb_out$i" node.autoconnect = false audio.position = [ MONO ] }
  } }
C
    done; echo "]"; } >"$CONF"
  setsid nohup pipewire -c "$CONF" >"$RUN/usbmic.log" 2>&1 </dev/null &
  echo $! >"$PIDFILE"
  for i in $(seq 30); do pw-link -o 2>/dev/null | grep -q jarvis_usb_out2 && break; sleep 0.1; done
  for i in 1 2; do
    pw-link "${list[$((i-1))]}:capture_MONO" "jarvis_usb_in$i:input_MONO" && pw-link "jarvis_usb_out$i:output_MONO" "$NAME:input_MONO" \
      || { echo "[FAIL] 接不上第 $i 支"; off; return 1; }
  done
  pactl set-default-source "$NAME"
  echo "[OK] 預設麥克風：兩支 USB 合併（$NAME）"
}
case "${1:-}" in
  on) on ;;
  off) off; [ -s "$BEFORE" ] && pactl set-default-source "$(cat "$BEFORE")"; echo "[OK] 預設麥克風：$(pactl get-default-source)" ;;
  status) echo "預設麥克風：$(pactl get-default-source)"; pid >/dev/null && echo "USB 合併：開" || echo "USB 合併：關"; pw-link -l 2>/dev/null | grep -A1 'jarvis_usb' | grep -v '^--' ;;
  *) sed -n '2,6p' "${BASH_SOURCE[0]}"; exit 64 ;;
esac
