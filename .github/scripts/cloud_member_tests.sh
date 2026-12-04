#!/usr/bin/env bash
# Compile member packages together to preserve feature unification. The private producer
# archives Cargo's native harnesses after validating the full inventories. Each shard runs
# its owned packages. Shard 1 also owns all doctests, measurements and provider fixtures.
# Historical workflows can still prepare and execute their complete graph locally.
set -euo pipefail

mode="${1:-}"
case "$mode:$#" in
  prepare:1|run:1|archive:2) ;;
  *) echo 'Usage: cloud_member_tests.sh prepare|run|archive <path>' >&2; exit 2 ;;
esac
member_packages=(
  -p workspace-folder
  -p collab-storage
  -p database-blob
  -p collab-access
  -p collab-indexing
  -p collab-snapshot
  -p collab-history
  -p collab-realtime
  -p collab-realtime-server
  -p indexer
  -p collab-stream
  -p database
  -p server-infra
  -p workspace-permission
  -p pdf-exporter
  -p collab
  -p collab-rt-entity
  -p appflowy-proto
  -p appflowy-notification
  -p appflowy-cloud-core
  -p appflowy-cloud-forms
  -p appflowy-cloud-workspace-support
  -p appflowy-cloud-workspace
  -p appflowy-cloud-admin
  -p appflowy-cloud-collab
  -p appflowy-cloud-workspace-access
  -p appflowy-cloud-pages
  -p appflowy-cloud-publishing
  -p appflowy-cloud-database-api
  -p appflowy-cloud-directory
  -p appflowy-cloud-history
  -p appflowy-mcp
  -p appflowy-mcp-core
)
# The automation change feed's crate (Cloud #1542). Older Cloud source refs do not have it, and
# Cargo rejects a -p that matches no package.
automation_feed_crate=libs/automation-feed/Cargo.toml
if [[ -f "$automation_feed_crate" ]]; then
  member_packages+=(-p automation-feed)
fi
# The database automation engine's crate, gated the same way.
automation_engine_crate=libs/automation-engine/Cargo.toml
if [[ -f "$automation_engine_crate" ]]; then
  # The workspace settings wire contract lives in appflowy-entity, outside the engine crate.
  member_packages+=(-p automation-engine -p appflowy-entity)
fi
# Cargo only runs a dependency's own unit and integration tests when its package is selected.
if [[ -f libs/flowy-formula/Cargo.toml ]]; then
  member_packages+=(-p flowy-formula)
fi
# The public HTTP API contract's crate, gated the same way because release/0.19.0 predates it.
# No other lane runs the engine PR's tests in it, appflowy-notification or appflowy-cloud-core
# above, or most of their other tests: the Permission contracts job runs only about 30 named
# appflowy-cloud-core tests.
openapi_crate=libs/appflowy-openapi/Cargo.toml
if [[ -f "$openapi_crate" ]]; then
  member_packages+=(-p appflowy-openapi)
fi

# The producer and all four consumers derive their feature graph from this same list.
prebuilt="${CLOUD_MEMBER_PREBUILT:-false}"
member_helper="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/cloud_member_binaries.py"
if [[ "$mode" == archive || "$prebuilt" == true ]]; then
  package_names=()
  for ((i=1; i<${#member_packages[@]}; i+=2)); do
    package_names+=("${member_packages[i]}")
  done
fi
if [[ "$mode" == archive ]]; then
  # These source-gated inventory, ignored-case and provider checks belong to the artifact.
  CLOUD_MEMBER_PREBUILT=false bash "${BASH_SOURCE[0]}" prepare
  exec python3 "$member_helper" pack "$2" "${package_names[@]}"
elif [[ "$mode" == prepare && "$prebuilt" == true ]]; then
  exec python3 "$member_helper" check "${package_names[@]}" --
fi

# Roadmap sources include the native outbound adapters; earlier Cloud refs do not.
# Run this crate separately so its explicitly service-backed ignored fixtures execute once.
outbound_contract=libs/appflowy-cloud-integrations/src/biz/automation_delivery.rs
provider_tests=(cargo test --locked -p appflowy-cloud-integrations --lib)
receipt_name=biz::automation_delivery::receipt_fixture::authenticated_rule_delivers_three_ordered_https_receipts
receipt_source=libs/appflowy-cloud-integrations/src/biz/automation_delivery/receipt_fixture.rs
receipt_runner=script/automation/test_outbound_receipts.py
receipt_args=()
if [[ -f "$receipt_source" || -f "$receipt_runner" ]]; then
  # Only this fixture requires authenticated Cloud, S3, a temporary CA and three HTTPS receivers.
  if ! grep -Fxq "TEST = \"$receipt_name\"" "$receipt_runner" ||
     ! awk -v runner="$receipt_runner" '$1 == "run:" && $2 == "python3" && $3 == runner { found=1 } END { exit !found }' \
       .github/workflows/swagger-api-tests.yml; then
    echo "::error::The private provider-receipts workflow must own $receipt_name"
    exit 1
  fi
  receipt_args=(--skip "$receipt_name")
fi

# These ignored measurements need the member lane's disposable PostgreSQL.
pg_cases=()
pg_targets=(--lib)
if [[ -f libs/automation-engine/src/dispatcher/checkout_measurement.rs ]]; then
  pg_cases+=(a_pool_free_recorder_records_what_the_service_records
             dispatcher::checkout_measurement::measure_dispatch_checkout_and_connection_hold)
  pg_targets+=(--test delivery)
fi
expired_measurement=''
dispatch_source=libs/automation-engine/src/dispatcher/tests.rs
if [[ -f "$dispatch_source" ]] && grep -Fq 'fn measure_expired_property_group_dispatch_transaction(' "$dispatch_source"; then
  expired_measurement=dispatcher::tests::measure_expired_property_group_dispatch_transaction
  pg_cases+=("$expired_measurement")
fi

require_tests() {
  local prefix="$1" minimum="$2" inventory="$3" selected ignored
  # Namespace selectors end in ::; named tests must match exactly.
  selected=$(awk -v prefix="$prefix" \
    '((prefix ~ /::$/ && index($0, prefix) == 1) || $0 == prefix ": test") && /: test$/ { n++ } END { print n+0 }' \
    "$inventory/all")
  ignored=$(awk -v prefix="$prefix" \
    '((prefix ~ /::$/ && index($0, prefix) == 1) || $0 == prefix ": test") && /: test$/ { n++ } END { print n+0 }' \
    "$inventory/ignored")
  echo "==> $prefix: $selected selected, $ignored ignored (minimum $minimum)"
  if [[ "$selected" -lt "$minimum" || "$ignored" -ne 0 ]]; then
    echo "::error::Required regression coverage is missing or ignored: $prefix"
    return 1
  fi
}

if [[ "$mode" == prepare ]]; then
  echo '==> Preparing workspace member test inventories and binaries'
  # Guard the SCIM/MCP contracts, the automation feed and the automation engine
  # only when their sources exist, so this CI revision also supports older Cloud
  # source refs. Use the same package selection for listing and execution to
  # avoid recompiling a different feature graph just to count tests.
  scim_contract=libs/appflowy-cloud-directory/src/api/scim/user_attributes.rs
  mcp_contract=libs/appflowy-mcp-core/src/workspace_token.rs
  if [[ -f "$scim_contract" || -f "$mcp_contract" || -f "$automation_feed_crate" ||
        -f "$automation_engine_crate" ]]; then
    test_inventory=$(mktemp -d)
    trap 'rm -rf "$test_inventory"' EXIT
    cargo test --locked "${member_packages[@]}" --lib \
      -- --list > "$test_inventory/all"
    cargo test --locked "${member_packages[@]}" --lib \
      -- --ignored --list > "$test_inventory/ignored"
    if [[ -f "$scim_contract" ]]; then
      require_tests 'api::scim::' 51 "$test_inventory"
      require_tests 'biz::directory::group::tests::scim_group_members_can_exceed_the_manual_group_limit' 1 "$test_inventory"
      # The dedicated self-host lane requires the gated audit rollback case.
      require_tests 'biz::directory::status::tests::' 11 "$test_inventory"
    fi
    if [[ -f "$mcp_contract" ]]; then
      require_tests 'workspace_token::tests::' 3 "$test_inventory"
    fi
    if [[ -f "$automation_feed_crate" ]]; then
      # The feed's no-duplicate-event invariant and its pass/restore interleavings.
      require_tests 'detector::tests::racing_detectors_emit_one_event' 1 "$test_inventory"
      require_tests 'detector::race_tests::' 4 "$test_inventory"
    fi
    if [[ -f "$automation_engine_crate" ]]; then
      # The engine's run-queue conformance kit, dispatcher and executor race suites. The
      # conformance suite is in -p database, which every Cloud ref has, so it is gated on the
      # engine crate too: otherwise it would fail every Cloud source that predates the engine.
      require_tests 'automation::run_queue_tests::conformance::' 12 "$test_inventory"
      # This exact case runs below with --ignored. Remove it from both counts so it
      # cannot satisfy the normal minimum or mask an ignored regression.
      if [[ -n "$expired_measurement" ]]; then
        for inventory in "$test_inventory/all" "$test_inventory/ignored"; do
          if ! grep -Fxq "$expired_measurement: test" "$inventory"; then
            echo "::error::Expected the compiled ignored PostgreSQL test $expired_measurement"
            exit 1
          fi
          awk -v dedicated="$expired_measurement: test" '$0 != dedicated' "$inventory" > "$inventory.regular"
          mv "$inventory.regular" "$inventory"
        done
      fi
      require_tests 'dispatcher::tests::' 12 "$test_inventory"
      require_tests 'executor::race_tests::' 10 "$test_inventory"
    fi
  else
    echo "==> Older Cloud source: running package tests without managed-user count guards"
  fi

  if [[ -f "$outbound_contract" ]]; then
    provider_inventory=$("${provider_tests[@]}" -- --list)
    # Libtest --skip is a substring filter. Prove it removes exactly the one ignored case,
    # and fail if a source still compiles that case without its separate owner.
    receipt_matches=$(awk -v name="$receipt_name" 'index($0, name) && /: test$/' <<<"$provider_inventory")
    if [[ ${#receipt_args[@]} -gt 0 || -n "$receipt_matches" ]]; then
      receipt_ignored=$("${provider_tests[@]}" -- --exact "$receipt_name" --ignored --list)
      if [[ ${#receipt_args[@]} -eq 0 || "$receipt_matches" != "$receipt_name: test" ]] ||
         ! grep -Fxq "$receipt_name: test" <<<"$receipt_ignored"; then
        echo "::error::The member exclusion must match exactly the separately owned ignored provider-receipt case"
        exit 1
      fi
    fi
    for required in \
      biz::automation_delivery::tests::webhook_signing_keys_are_encrypted_rotatable_and_workspace_scoped \
      biz::automation_delivery::tests::smtp_accepts_plain_text_with_the_stable_delivery_id \
      biz::integrations::native::runtime_tests::slack_delivery_requires_the_owner_workspace_and_a_current_write_grant \
      biz::integrations::native::runtime_tests::gmail_delivery_requires_the_owner_scope_and_verified_sender_identity; do
      if ! grep -Fxq "$required: test" <<<"$provider_inventory"; then
        echo "::error::Missing native automation provider fixture $required"
        exit 1
      fi
    done
  fi

  # Inventory uses --lib as before; also prepare binary and integration targets before the
  # separate execution deadline. Cargo still owns execution and doctest discovery below.
  RUST_LOG="info" DISABLE_CI_TEST_LOG="true" cargo test --locked "${member_packages[@]}" --no-run
else
  echo '==> Testing workspace member packages'
  # Without CLOUD_MEMBER_SHARD, this run is the only shard.
  shard_index=1
  runner_variable=''
  if [[ -n "${CLOUD_MEMBER_SHARD:-}" ]]; then
    shard_runner="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/cloud_member_shard_runner.sh"
    shard_index=$("$shard_runner" --index)
    # Cargo reads the runner of the target it builds for, the host: no --target is passed.
    host=$("${RUSTC:-rustc}" -vV | awk '$1 == "host:" { print $2 }')
    if [[ -z "$host" ]]; then
      echo '::error::Cannot read the Rust host target for the shard runner' >&2
      exit 1
    fi
    runner_variable="CARGO_TARGET_$(tr 'a-z.-' 'A-Z__' <<<"$host")_RUNNER"
    echo "==> Shared libraries shard $CLOUD_MEMBER_SHARD"
  fi
  # One failing test binary must not stop the binaries after it, or the suites below: their
  # results would be missing from CI. The lane still fails with the member run's exit status.
  member_status=0
  if [[ "$prebuilt" == true ]]; then
    RUST_LOG=info DISABLE_CI_TEST_LOG=true \
      python3 "$member_helper" run "${package_names[@]}" -- || member_status=$?
    if [[ "$shard_index" == 1 ]]; then
      # Cargo owns doctest discovery, compile-fail cases and should-panic semantics. Run
      # the complete graph once with the live fixtures and without a target runner filter.
      RUST_LOG=info DISABLE_CI_TEST_LOG=true cargo test --locked --doc --no-fail-fast \
        "${member_packages[@]}" -- --test-threads=1 || member_status=$?
    fi
  else
    (
      # Only this run goes through the shard runner. The suites below select exact tests across
      # binaries, so each of them must see every binary.
      [[ -z "$runner_variable" ]] || export "$runner_variable=$shard_runner"
      RUST_LOG="info" DISABLE_CI_TEST_LOG="true" cargo test --locked --no-fail-fast \
        "${member_packages[@]}" -- --test-threads=1
    ) || member_status=$?
  fi
  if [[ "$shard_index" != 1 ]]; then
    echo '==> Shared libraries shard 1 runs the PostgreSQL measurements and provider tests'
    exit "$member_status"
  fi
  if (( ${#pg_cases[@]} )); then
    # Libtest exits successfully on an empty exact selection. Require every result.
    pg_results=$(mktemp)
    trap 'rm -f "$pg_results"' EXIT
    if [[ "$prebuilt" == true ]]; then
      pg_mode=postgres-lib
      [[ ${#pg_targets[@]} -eq 1 ]] || pg_mode=postgres-delivery
      pg_command=(python3 "$member_helper" "$pg_mode" "${package_names[@]}" --)
    else
      pg_command=(cargo test --locked "${member_packages[@]}" "${pg_targets[@]}" --)
    fi
    NOTIFICATION_TEST_DATABASE_URL="${DATABASE_URL:?member PostgreSQL is required}" \
      "${pg_command[@]}" --exact --ignored "${pg_cases[@]}" --test-threads=1 --show-output | tee "$pg_results"
    for test_name in "${pg_cases[@]}"; do
      if ! grep -Fxq "test $test_name ... ok" "$pg_results"; then
        echo "::error::Missing PostgreSQL test result for $test_name"
        exit 1
      fi
    done
  fi
  if [[ -f "$outbound_contract" ]]; then
    # The integrations tests create temporary PostgreSQL tables, use only the dedicated
    # loopback Redis fixture, and receive provider traffic on their own loopback listeners.
    receipt_args+=(--test-threads=1)
    INTEGRATIONS_TEST_DATABASE_URL="${DATABASE_URL:?member PostgreSQL is required}" \
      INTEGRATIONS_TEST_REDIS_URL="${APPFLOWY_TEST_REDIS_URL:?member Redis is required}" \
      "${provider_tests[@]}" -- --include-ignored "${receipt_args[@]}"
  fi
  exit "$member_status"
fi
