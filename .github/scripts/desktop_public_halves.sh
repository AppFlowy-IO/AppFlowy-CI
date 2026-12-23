#!/usr/bin/env bash
# Run the tests of one desktop runner in two apps at a time. The tests wait more
# than they compute, so this takes little more than half the time.
set -euo pipefail

scripts=$(cd "$(dirname "$0")" && pwd)

run_half() {
  local half=$1 own="$RUNNER_TEMP/desktop-app-$1"
  # Both apps use the same names in these folders, and only one app can run per session bus.
  mkdir -p "$own"/{tmp,data,cache}
  TMPDIR="$own/tmp" XDG_DATA_HOME="$own/data" XDG_CACHE_HOME="$own/cache" dbus-run-session -- \
    xvfb-run -a -n "${half}00" -s "-screen 0 1280x1024x24" bash "$scripts/desktop_public_display.sh" \
    flutter test "integration_test/desktop_runner_$TEST_INDEX.dart" -d linux --no-pub \
      --total-shards=2 --shard-index="$((half - 1))" \
      --file-reporter=json:"$RUNNER_TEMP/desktop-events-$half.jsonl" >"$RUNNER_TEMP/desktop-$half.log" 2>&1
}

dart run pdfrx:remove_wasm_modules
trap 'dart run pdfrx:remove_wasm_modules --revert' EXIT

# Flutter builds the app inside the project, so the second one needs its own copy.
# Copy the files next to the project too, because the project refers to them.
app=${PWD##*/} frontend=${PWD%/*}
cp -a "$frontend" "$frontend-2"

run_half 1 &
first=$!
(cd "$frontend-2/$app" && run_half 2) &
second=$!
status=0
wait "$first" || status=$?
wait "$second" || status=$?
exit "$status"
