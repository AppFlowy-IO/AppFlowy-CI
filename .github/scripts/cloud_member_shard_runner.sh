#!/usr/bin/env bash
# Cargo target runner for the sharded Shared libraries lanes.
#
#   CLOUD_MEMBER_SHARD=<index>/<count> cloud_member_shard_runner.sh <test executable> [args...]
#   CLOUD_MEMBER_SHARD=<index>/<count> cloud_member_shard_runner.sh --index
#
# Every shard builds and runs `cargo test` with the same complete package selection (see
# cloud_member_tests.sh), so Cargo feature unification is the same in every shard. Cargo starts
# each test executable through this runner, which executes it only in the shard that owns its
# package and skips it elsewhere. Cargo runs unit, integration and doc tests with the package
# directory as the working directory, so that directory's name identifies the package. rustdoc
# still compiles every doctest in every shard, and reports a skipped doctest as passed.
#
# `--index` validates CLOUD_MEMBER_SHARD and prints this shard's index.
set -euo pipefail

usage() {
  echo 'Usage: cloud_member_shard_runner.sh <test executable> [args...] | --index' >&2
  exit 2
}

spec="${CLOUD_MEMBER_SHARD:-}"
if [[ ! "$spec" =~ ^([1-9][0-9]{0,2})/([1-9][0-9]{0,2})$ ]] ||
   (( BASH_REMATCH[1] > BASH_REMATCH[2] )); then
  echo "::error::CLOUD_MEMBER_SHARD must be <index>/<count> with 1 <= index <= count, not '$spec'" >&2
  exit 2
fi
index=${BASH_REMATCH[1]}
count=${BASH_REMATCH[2]}

# The shard that runs a package's test executables. The packages whose tests take longest are
# spread over the first shards; every other package, including one added later, runs in the last
# shard. With fewer shards than a preferred index, the package also runs in the last shard.
owner_of() {
  local preferred
  case "$1" in
    database|collab-storage) preferred=1 ;;
    appflowy-cloud-pages|server-infra) preferred=2 ;;
    pdf-exporter) preferred=3 ;;
    *) preferred=$count ;;
  esac
  echo $(( preferred < count ? preferred : count ))
}

if [[ "${1:-}" == --index ]]; then
  [[ $# -eq 1 ]] || usage
  echo "$index"
  exit 0
fi
[[ $# -ge 1 ]] || usage

package=$(basename "$PWD")
owner=$(owner_of "$package")
if (( owner == index )); then
  exec "$@"
fi
echo "==> Skipped $package's $(basename "$1"): Shared libraries shard $owner/$count runs it"
