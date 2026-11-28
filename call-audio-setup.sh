#!/usr/bin/env bash
# call-audio-setup.sh - virtual audio devices so the bot can take TextNow calls (safe to run again).
#
#   tn_call_out   a virtual speaker: TextNow plays the caller's voice here; the bot's ears listen to it
#   tn_bot_voice  a virtual speaker: the bot's voice (Ryan) plays here
#   tn_bot_mic    a virtual mic that hears tn_bot_voice: TextNow uses it as its microphone
#
# LISTEN_IN=1 (default) also plays both sides of the call on your real speakers, so you can hear it.
# Undo everything:  pactl unload-module module-loopback; pactl unload-module module-remap-source;
#                   pactl unload-module module-null-sink

command -v pactl >/dev/null || { echo "pactl missing: sudo apt install pulseaudio-utils"; exit 1; }
LISTEN_IN="${LISTEN_IN:-1}"

sink_exists()   { pactl list short sinks   | awk '{print $2}' | grep -qx "$1"; }
source_exists() { pactl list short sources | awk '{print $2}' | grep -qx "$1"; }
module_with()   { pactl list short modules | grep -q -- "$1"; }

sink_exists tn_call_out || pactl load-module module-null-sink sink_name=tn_call_out \
    sink_properties=device.description=TextNow-call-audio >/dev/null
sink_exists tn_bot_voice || pactl load-module module-null-sink sink_name=tn_bot_voice \
    sink_properties=device.description=Bonsai-voice >/dev/null
source_exists tn_bot_mic || pactl load-module module-remap-source master=tn_bot_voice.monitor \
    source_name=tn_bot_mic source_properties=device.description=Bonsai-mic >/dev/null

if [ "$LISTEN_IN" = "1" ]; then
    module_with "source=tn_call_out.monitor"  || pactl load-module module-loopback source=tn_call_out.monitor  latency_msec=60 >/dev/null
    module_with "source=tn_bot_voice.monitor" || pactl load-module module-loopback source=tn_bot_voice.monitor latency_msec=60 >/dev/null
fi

sink_exists tn_call_out && sink_exists tn_bot_voice && source_exists tn_bot_mic && echo "call audio ready"
