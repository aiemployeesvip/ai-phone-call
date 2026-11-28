#!/usr/bin/env bash
# Keeps TextNow running. Stop it with:  pkill -f textnow-launcher.sh; pkill -f textnow-app/profile
APP_DIR="$HOME/.local/share/textnow-app"
PROFILE="$APP_DIR/profile"
LOG="$APP_DIR/launcher.log"
URL="${TEXTNOW_URL:-https://www.textnow.com/messaging}"

# Only one copy of this launcher at a time
exec 9>"$APP_DIR/launcher.lock"
flock -n 9 || exit 0

BROWSER=""
for b in google-chrome-stable google-chrome; do
  if command -v "$b" >/dev/null 2>&1; then BROWSER="$b"; break; fi
done
if [ -z "$BROWSER" ]; then
  notify-send "TextNow" "Google Chrome is not installed" 2>/dev/null || true
  echo "$(date) Google Chrome not found" >> "$LOG"
  exit 1
fi

# Wait up to ~2 minutes for the network after boot
for _ in $(seq 1 60); do
  getent hosts www.textnow.com >/dev/null 2>&1 && break
  sleep 2
done

# Phone calls: make the virtual audio devices and point TextNow's audio at them
AUDIO_ENV=""
if [ -x "$APP_DIR/call-audio-setup.sh" ] && "$APP_DIR/call-audio-setup.sh" >> "$LOG" 2>&1; then
  AUDIO_ENV="PULSE_SINK=tn_call_out PULSE_SOURCE=tn_bot_mic"
fi

while true; do
  echo "$(date) starting TextNow with $BROWSER ${AUDIO_ENV:+(call audio routed to the bot)}" >> "$LOG"
  env $AUDIO_ENV "$BROWSER" \
    --user-data-dir="$PROFILE" \
    --class=TextNowApp \
    --app="$URL" \
    --remote-debugging-port=9222 \
    --no-first-run \
    --no-default-browser-check \
    --disable-session-crashed-bubble \
    --disable-background-timer-throttling \
    --disable-renderer-backgrounding \
    --disable-backgrounding-occluded-windows \
    >> "$LOG" 2>&1 9>&-   # 9>&- : don't let Chrome hold the launcher's lock
  echo "$(date) TextNow exited (code $?), restarting in 5s" >> "$LOG"
  sleep 5
done
