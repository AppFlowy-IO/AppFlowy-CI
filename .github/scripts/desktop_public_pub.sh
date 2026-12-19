#!/usr/bin/env bash
set -euo pipefail

# Pub reports EX_UNAVAILABLE when a package host cannot serve the request.
# Keep the lockfile mandatory on both attempts. Propagate other errors at once.
flutter pub get --enforce-lockfile || {
  status=$?
  if [[ $status != 69 ]]; then exit "$status"; fi
  sleep 10
  exec flutter pub get --enforce-lockfile
}
