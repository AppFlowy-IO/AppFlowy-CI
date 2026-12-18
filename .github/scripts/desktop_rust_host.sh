#!/usr/bin/env bash
# Dedicated single-slot Linux runner. Keep the toolchain and compilation cache
# between jobs, but never share registry credentials or a Compose project.
set -euo pipefail

fail() { echo "::error::$*" >&2; exit 1; }
[[ ${GITHUB_RUN_ID:-} =~ ^[1-9][0-9]*$ && ${GITHUB_RUN_ATTEMPT:-} =~ ^[1-9][0-9]*$ ]] ||
  fail "Invalid GitHub run identity"
[[ ${RUNNER_TEMP:-} == /* && $RUNNER_TEMP != / ]] || fail "Invalid runner temp directory"
prefix="desktop-rust-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
export DOCKER_HOST="unix:///run/user/$(id -u)/docker.sock"
unset DOCKER_CONTEXT

setup() {
  local group=$1
  case "$group" in
    lint|integration_group1|integration_group2|other_crates) ;;
    *) fail "Unexpected Rust job" ;;
  esac
  [[ $(uname -sm) == "Linux x86_64" && $(id -u) != 0 ]] || fail "Expected an unprivileged Linux runner"
  (( $(df -B1 --output=avail "$HOME" | tail -1) >= 30 * 1024**3 )) || fail "Less than 30 GiB free"
  export PATH="$HOME/.cargo/bin:$HOME/.pub-cache/bin:$PATH"
  [[ $(rustc +"$RUST_TOOLCHAIN" --version) == "rustc $RUST_TOOLCHAIN "* ]] ||
    fail "Provision the pinned Rust toolchain before running Desktop CI"
  for tool in cargo rustfmt cargo-clippy dart protoc-gen-dart; do
    command -v "$tool" >/dev/null || fail "Missing $tool"
  done
  printf '%s\n' "$HOME/.cargo/bin" "$HOME/.pub-cache/bin" >> "$GITHUB_PATH"
  {
    echo "RUSTUP_TOOLCHAIN=$RUST_TOOLCHAIN"
    echo "CARGO_HOME=$HOME/.cargo"
    echo "CARGO_TARGET_DIR=$HOME/target/desktop"
    echo "CARGO_BUILD_JOBS=6"
    echo "CARGO_PROFILE_DEV_DEBUG=0"
  } >> "$GITHUB_ENV"
  if [[ $group == lint ]]; then return; fi

  command -v psql >/dev/null
  python3 -I -B -c 'import yaml'
  local project="$prefix-$group"
  export DOCKER_CONFIG="$RUNNER_TEMP/$project"
  mkdir -m 700 "$DOCKER_CONFIG"
  [[ $(docker info --format '{{json .SecurityOptions}}') == *'"name=rootless"'* ]] ||
    fail "The Desktop runner requires rootless Docker"
  docker compose version
  {
    echo "DOCKER_HOST=$DOCKER_HOST"
    echo "DOCKER_CONTEXT="
    echo "DOCKER_CONFIG=$DOCKER_CONFIG"
    echo "COMPOSE_PROJECT_NAME=$project"
  } >> "$GITHUB_ENV"
}

cleanup() {
  # Setup may have failed before any Docker work, or this may be the lint job.
  local project=${COMPOSE_PROJECT_NAME:-}
  [[ -n $project ]] || return 0
  [[ $project =~ ^$prefix-(integration_group1|integration_group2|other_crates)$ &&
     ${DOCKER_CONFIG:-} == "$RUNNER_TEMP/$project" && ! -L $DOCKER_CONFIG ]] ||
    fail "Refusing to clean resources outside this job"
  rm -f -- "$DOCKER_CONFIG/config.json"
  # Labels also cover partially started projects. A broken Compose file or
  # a failed fixture extraction must not trigger broader cleanup.
  local filter="label=com.docker.compose.project=$project"
  docker container ls -aq --filter "$filter" | xargs -r docker container rm -fv --
  docker network ls -q --filter "$filter" | xargs -r docker network rm --
  docker volume ls -q --filter "$filter" | xargs -r docker volume rm --
}

case "${1:-}" in
  setup) setup "${2:-}" ;;
  cleanup) cleanup ;;
  *) fail "Expected setup or cleanup" ;;
esac
