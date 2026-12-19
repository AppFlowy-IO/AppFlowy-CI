#!/bin/sh
set -eu

# sccache hashes these Cargo preferences even though the seed build omits
# them. Keep them for Cargo itself and leave all compilation flags intact.
unset CARGO_TERM_COLOR CARGO_NET_GIT_FETCH_WITH_CLI
exec /opt/ci-sccache/bin/sccache "$@"
