#!/usr/bin/env bash
APP_DIR="$HOME/.local/share/textnow-app"
exec 9>"$APP_DIR/watcher.lock"
flock -n 9 || exit 0
# Load optional settings, e.g. TEXTNOW_WEBHOOK=http://127.0.0.1:8000/textnow-event
while true; do
  [ -f "$APP_DIR/watcher.env" ] && set -a && . "$APP_DIR/watcher.env" && set +a   # reread each time (Phone Studio changes it)
  "$APP_DIR/venv/bin/python" -u "$APP_DIR/textnow_watcher.py" >> "$APP_DIR/watcher.log" 2>&1 9>&-
  echo "$(date) watcher exited ($?), restarting in 5s" >> "$APP_DIR/watcher.log"
  sleep 5
done
