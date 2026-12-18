#!/usr/bin/env bash
# A unit shard consumes the prepared Linux FFI artifact. Do not install SDKs
# or change the service user's settings while a workflow is running.
set -euo pipefail

fail() { echo "::error::$*" >&2; exit 1; }
[[ $(uname -sm) == 'Linux x86_64' && $(id -u) != 0 ]] || fail "Expected an unprivileged Linux runner"
[[ ${RUNNER_TEMP:-} == /* && $RUNNER_TEMP != / ]] || fail "Invalid runner temp directory"
for version in "${FLUTTER_VERSION:-}" "${CARGO_MAKE_VERSION:-}"; do
  [[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "Expected an exact SDK version"
done

sdk="$HOME/sdks/flutter-$FLUTTER_VERSION"
tools="$HOME/sdks/cargo-make-$CARGO_MAKE_VERSION"
[[ -x $sdk/bin/flutter && -x $sdk/bin/dart && -x $tools/cargo-make ]] ||
  fail "Provision Flutter $FLUTTER_VERSION and cargo-make $CARGO_MAKE_VERSION on the runner"
[[ $(jq -r '.frameworkVersion' "$sdk/bin/cache/flutter.version.json") == "$FLUTTER_VERSION" ]] ||
  fail "Incorrect Flutter SDK"
[[ $("$tools/cargo-make" make --version) == "cargo-make $CARGO_MAKE_VERSION" ]] ||
  fail "Incorrect cargo-make version"

# Flutter tests may write preferences or local app data. Keep these and
# Cargo's working state in this job, separate from the trusted Rust cache.
home="$RUNNER_TEMP/flutter-home"
mkdir -m 700 "$home"
{
  echo "HOME=$home"
  echo "XDG_CONFIG_HOME=$home/.config"
  echo "XDG_DATA_HOME=$home/.local/share"
  echo "XDG_CACHE_HOME=$home/.cache"
  echo "TMPDIR=$RUNNER_TEMP"
  echo "CARGO_HOME=$home/.cargo"
  echo "RUSTUP_HOME=$HOME/.rustup"
  echo "FLUTTER_ROOT=$sdk"
  echo "FLUTTER_SUPPRESS_ANALYTICS=true"
  echo "PUB_CACHE=$HOME/.cache/desktop-flutter/pub-$FLUTTER_VERSION"
} >> "$GITHUB_ENV"
printf '%s\n' "$HOME/.cargo/bin" "$tools" "$sdk/bin" >> "$GITHUB_PATH"
