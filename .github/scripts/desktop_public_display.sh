#!/usr/bin/env bash
set -euo pipefail

if [[ ${DESKTOP_WINDOW_MANAGER:-} != openbox ]]; then
  exec "$@"
fi

# Only the native resize suite needs to present frames while GTK changes
# geometry under Xvfb. Use Flutter's software surfaces for that display.
export FLUTTER_LINUX_RENDERER=software

# This process runs inside xvfb-run. Do not let Flutter race the manager's
# initial placement of existing windows, or leave a helper holding X open.
openbox --sm-disable &
wm=$!
trap 'kill "$wm" 2>/dev/null || true; wait "$wm" 2>/dev/null || true' EXIT
for attempt in {1..50}; do
  kill -0 "$wm" || break
  if xprop -root _NET_SUPPORTING_WM_CHECK | grep -Eq 'window id # 0x[1-9a-fA-F]'; then
    "$@"
    exit 0
  fi
  sleep 0.1
done
echo "Desktop window manager unavailable" >&2
exit 1
