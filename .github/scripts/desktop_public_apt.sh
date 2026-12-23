#!/usr/bin/env bash
# Linux packages of one public Desktop job: desktop_public_apt.sh download|install
# `download` only fetches signed packages, so it can run while the job waits for its project.
# `install` waits for it, fetches what is missing and installs everything.
set -euo pipefail

apt_tool() {
  sudo --preserve-env=GITHUB_ACTIONS,RUNNER_OS python3 -I -B \
    .github/scripts/configure_flutter_apt.py "$@"
}

packages=(
  build-essential libsqlite3-dev libssl-dev clang cmake ninja-build pkg-config
  libgtk-3-dev libcurl4-openssl-dev libepoxy-dev keybinder-3.0 libnotify-dev
  libwayland-cursor0 libwayland-client0 libwayland-egl1 unzip liblzma-dev
  libmpv-dev mpv libasound2-dev libunwind-dev libgstreamer1.0-dev
  libgstreamer-plugins-base1.0-dev gstreamer1.0-plugins-good gstreamer1.0-plugins-bad
  xvfb xauth dbus-daemon network-manager meson
)
if [[ $TEST_SUITE == cloud ]]; then
  packages+=(postgresql-client)
fi

exec 9> "$RUNNER_TEMP/apt.lock"
flock 9
if [[ $1 == install ]]; then
  cat "$RUNNER_TEMP/apt-download.log"
fi
if [[ ! -e $RUNNER_TEMP/apt-updated ]]; then
  apt_tool --network-only
  apt_tool --fetch update
  touch "$RUNNER_TEMP/apt-updated"
fi
# Follow the suite if it moves to another shard. Xvfb supplies a
# display but has no window manager to handle focus and placement.
if [[ $1 == install && $TEST_SUITE == desktop ]] && grep -Fq 'desktop/settings/settings_runner.dart' \
    "desktop/frontend/appflowy_flutter/integration_test/desktop_runner_$TEST_INDEX.dart"; then
  packages+=(openbox x11-utils)
  echo "DESKTOP_WINDOW_MANAGER=openbox" >> "$GITHUB_ENV"
fi
apt_tool --fetch install -y --download-only "${packages[@]}"
if [[ $1 == install ]]; then
  # Nobody needs these files after a crash of this disposable VM. Don't wait for its disk.
  sudo apt-get install -y -o Dpkg::Options::=--force-unsafe-io "${packages[@]}"
  sudo apt-get clean
fi
