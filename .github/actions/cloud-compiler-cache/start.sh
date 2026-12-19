#!/usr/bin/env bash
set -euo pipefail

# A failed install or startup should leave Cargo usable.
echo 'RUSTC_WRAPPER=' >> "$GITHUB_ENV"
unset SCCACHE_GHA_VERSION
export SCCACHE_IDLE_TIMEOUT=14400
if [[ "$LOCAL_CACHE" == true ]]; then
  backend=disk
  binary=/opt/ci-sccache/bin/sccache
  wrapper="$GITHUB_ACTION_PATH/disk-rustc.sh"
  if [[ ! -x "$wrapper" ]]; then
    echo "::warning::Local compiler wrapper unavailable. Continuing with Cargo dependencies."
    exit 0
  fi
  export SCCACHE_GHA_ENABLED=false
elif [[ "$INSTALL_OUTCOME" == success && -n "${ACTIONS_RESULTS_URL:-}" && -n "${ACTIONS_RUNTIME_TOKEN:-}" ]]; then
  binary=sccache
  wrapper=$binary
  backend=github
  export SCCACHE_GHA_ENABLED=true SCCACHE_GHA_RW_MODE=READ_ONLY
  if [[ "$CLOUD_CACHE_WRITE" == true ]]; then export SCCACHE_GHA_RW_MODE=READ_WRITE; fi
else
  echo "::warning::Compiler cache unavailable. Continuing with Cargo dependencies."
  exit 0
fi

# Each job owns its VM. Keep the same server through long service tests so
# the summary observes the compiler's counters even after an idle period.
for attempt in 1 2; do
  timeout 5 "$binary" --stop-server >/dev/null 2>&1 || true
  if timeout 15 "$binary" --start-server >/dev/null 2>&1 &&
     timeout 5 "$binary" --show-stats >/dev/null 2>&1; then
    {
      printf 'RUSTC_WRAPPER=%s\n' "$wrapper"
      echo 'SCCACHE_IGNORE_SERVER_IO_ERROR=1'
      printf 'SCCACHE_IDLE_TIMEOUT=%s\n' "$SCCACHE_IDLE_TIMEOUT"
      printf 'SCCACHE_GHA_ENABLED=%s\n' "$SCCACHE_GHA_ENABLED"
      if [[ "$backend" == github ]]; then printf 'SCCACHE_GHA_RW_MODE=%s\n' "$SCCACHE_GHA_RW_MODE"; fi
    } >> "$GITHUB_ENV"
    echo "backend=$backend" >> "$GITHUB_OUTPUT"
    echo "Compiler cache ready ($backend)."
    exit 0
  fi
  if [[ "$attempt" == 1 ]]; then sleep 3; fi
done
timeout 5 "$binary" --stop-server >/dev/null 2>&1 || true
echo "::warning::Compiler cache startup failed twice. Continuing with Cargo dependencies."
