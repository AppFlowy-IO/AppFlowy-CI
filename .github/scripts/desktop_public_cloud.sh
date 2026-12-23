#!/usr/bin/env bash
# One disposable GitHub-hosted VM per Cloud suite. The transfer step has already
# authenticated the fixture. Neither application nor service output is public.
set -euo pipefail
exec >/dev/null 2>&1
umask 077
[[ $GITHUB_ACTIONS == true && $RUNNER_OS == Linux && $GITHUB_REPOSITORY == AppFlowy-IO/AppFlowy-CI ]] || exit 2
[[ $GITHUB_REF_NAME =~ ^desktop_flutter_test_[0-9a-f]{64}$ && $GITHUB_RUN_ID =~ ^[0-9]+$ ]] || exit 2
[[ $RUNNER_TEMP == /* && $RUNNER_TEMP != / && $TEST_INDEX =~ ^[a-z][a-z0-9_]*$ ]] || exit 2
[[ $PWD == "$GITHUB_WORKSPACE/desktop/frontend/appflowy_flutter" ]] || exit 2

scripts="$GITHUB_WORKSPACE/.github/scripts"
cloud="$RUNNER_TEMP/cloud"
state="$RUNNER_TEMP/desktop-cloud"
ca="/usr/local/share/ca-certificates/desktop-cloud-$GITHUB_RUN_ID.crt"
export COMPOSE_PROJECT_NAME="desktop-$GITHUB_RUN_ID"
export MINIO_DATA_DIR="$RUNNER_TEMP/desktop-minio"
export NGINX_PORT=127.0.0.1:80 NGINX_TLS_PORT=127.0.0.1:443
export APPFLOWY_CLOUD_URL=https://localhost
export APPFLOWY_TEST_DATABASE_URL=postgres://postgres:password@127.0.0.1:5432/postgres

# No job credentials in Compose interpolation, package hooks or test processes.
unset ACTIONS_ID_TOKEN_REQUEST_TOKEN ACTIONS_ID_TOKEN_REQUEST_URL GITHUB_ENV GITHUB_OUTPUT GITHUB_PATH GITHUB_STEP_SUMMARY
unset AI_OPENAI_API_KEY CI_OPENAI_API_KEY
username=${DOCKER_HUB_USERNAME:-}
password=${DOCKER_HUB_ACCESS_TOKEN:-}
unset DOCKER_HUB_USERNAME DOCKER_HUB_ACCESS_TOKEN

compose() (
  # Compose must resolve .env from the verified fixture, even after app tests.
  cd "$cloud"
  docker compose -f docker-compose-ci.yml "$@"
)

prepare_cloud() {
  # Keep the disposable JWT secret and seeded login from the verified fixture.
  sed -e 's|^SCHEME=.*|SCHEME=https|' \
      -e 's|^WS_SCHEME=.*|WS_SCHEME=wss|' \
      -e 's|^GOTRUE_EXTERNAL_GOOGLE_ENABLED=.*|GOTRUE_EXTERNAL_GOOGLE_ENABLED=true|' \
      -e 's|^API_EXTERNAL_URL=.*|API_EXTERNAL_URL=https://localhost|' \
      -e 's|^APPFLOWY_S3_PRESIGNED_URL_ENDPOINT=.*|APPFLOWY_S3_PRESIGNED_URL_ENDPOINT=https://localhost/minio-api|' \
      "$cloud/deploy.env" > "$cloud/.env"
  cat >> "$cloud/.env" <<'EOF'
APPFLOWY_PAGE_HISTORY_ENABLE=true
APPFLOWY_FEATURE_RULES_DOMAIN=appflowy.io
APPFLOWY_INVITE_MIN_ACCOUNT_AGE_SECS=0
APPFLOWY_INVITE_MIN_WORKSPACE_AGE_SECS=0
APPFLOWY_INVITE_RATE_LIMIT_PER_HOUR=0
APPFLOWY_INVITE_RATE_LIMIT_PER_DAY=0
APPFLOWY_CLOUD_VERSION=latest-amd64
APPFLOWY_HISTORY_VERSION=latest-amd64
APPFLOWY_WORKER_VERSION=latest-amd64
APPFLOWY_ADMIN_FRONTEND_VERSION=latest-amd64
EOF
  if [[ $TEST_INDEX == database_automations ]]; then
    echo 'APPFLOWY_DATABASE_AUTOMATIONS_ENABLED=true' >> "$cloud/.env"
  fi
}

trust_localhost() {
  # Dart, native HTTP, and WebSockets all verify the local nginx certificate.
  openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj '/CN=Desktop test root' \
    -addext 'basicConstraints=critical,CA:TRUE' -addext 'keyUsage=critical,keyCertSign,cRLSign' \
    -keyout "$state/ca.key" -out "$state/ca.crt"
  openssl req -new -newkey rsa:2048 -nodes -subj '/CN=localhost' \
    -keyout "$cloud/nginx/ssl/private_key.key" -out "$state/server.csr"
  openssl x509 -req -days 2 -in "$state/server.csr" \
    -CA "$state/ca.crt" -CAkey "$state/ca.key" -CAcreateserial \
    -out "$cloud/nginx/ssl/certificate.crt" -extfile /dev/stdin <<'EOF'
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=DNS:localhost,IP:127.0.0.1,IP:::1
EOF
  rm -f "$state/ca.key"
  [[ ! -e $ca ]] || exit 1
  sudo install -m 0644 "$state/ca.crt" "$ca"
  sudo update-ca-certificates
}

wait_for_service() {
  local url=$1 retries=$2 interval=$3
  while (( retries > 0 )); do
    if curl --disable --noproxy '*' -fsS --max-time 5 "$url"; then return 0; fi
    sleep "$interval"
    retries=$((retries - 1))
  done
  return 1
}

start_cloud() {
  mkdir "$state"
  export DOCKER_CONFIG="$state/docker"
  mkdir "$DOCKER_CONFIG"
  trap 'rm -rf -- "$DOCKER_CONFIG"; rm -f "$state/ca.key"' EXIT
  if [[ -n $username || -n $password ]]; then
    [[ -n $username && -n $password ]] || exit 1
    printf '%s\n' "$password" | docker login --username "$username" --password-stdin
  fi
  unset username password

  prepare_cloud
  trust_localhost
  local args=(registry --cloud "$cloud")
  if [[ $TEST_INDEX == timeline ]]; then
    args+=(--timeline --timeline-image appflowyinc/appflowy_cloud:latest-amd64)
  fi
  # The registry path only pulls prebuilt images and disables Compose builds.
  touch "$state/compose"
  python3 -I -B "$scripts/desktop_cloud_runtime.py" "${args[@]}"
  rm -rf -- "$DOCKER_CONFIG"
  [[ $(compose port nginx 443) == "$NGINX_TLS_PORT" ]] || exit 1
  wait_for_service "$APPFLOWY_CLOUD_URL/api/health" 60 5
  if [[ $TEST_INDEX == timeline ]]; then
    curl --disable --noproxy '*' -fsS --max-time 10 "$APPFLOWY_CLOUD_URL/api/server-info" |
      jq -e '(.data // .).self_hosted == true'
  fi
  wait_for_service http://localhost:9000/minio/health/ready 30 3
  touch "$state/ready"
}

run_suite() {
  [[ -f $state/ready && ! -e $state/docker ]] || exit 1
  unset username password
  local output="$state/results" status=0
  mkdir "$output"
  if [[ $TEST_INDEX == pdf_export ]]; then
    test -s ../rust-lib/integration-test/pdf_export_contract.json
    export APPFLOWY_PDF_TEST_OUTPUT_DIR="$output/saved-exports"
    mkdir "$APPFLOWY_PDF_TEST_OUTPUT_DIR"
  fi
  dart run pdfrx:remove_wasm_modules
  trap 'dart run pdfrx:remove_wasm_modules --revert' EXIT
  xvfb-run -a -s "-screen 0 1280x1024x24" \
    flutter test --no-pub -d linux \
    --dart-define=CLOUD_TEST_SUITE="$TEST_INDEX" \
    --dart-define=APPFLOWY_CLOUD_URL="$APPFLOWY_CLOUD_URL" \
    --file-reporter=json:"$output/test-events.jsonl" \
    integration_test/desktop/cloud/cloud_runner.dart > "$output/test.log" 2>&1 || status=$?

  if [[ $TEST_INDEX == pdf_export ]]; then
    python3 -B "$scripts/run_desktop_pdf_ui_tests.py" --project . --output "$output" \
      --verify-cloud-events "$output/test-events.jsonl" --process-status "$status"
    jq -e '.status == "passed" and .runnable_count > 0' "$output/gate-result.json"
  elif (( status != 0 )); then
    # Match the private workflow's one known post-success listener teardown error.
    # When the app ends midway, Flutter's text calls the remaining tests passed. Its report doesn't.
    grep -Eq '🎉 [0-9]+ tests passed(, [0-9]+ skipped)?\.' "$output/test.log" &&
      grep -q 'unhandled error during finalization of test' "$output/test.log" &&
      grep -q 'PathNotFoundException: Deletion failed.*flutter_test_listener' "$output/test.log" &&
      ! grep -Eqs '"result":"(error|failure)"' "$output/test-events.jsonl" &&
      ! grep -q '❌.*(failed)' "$output/test.log" || return "$status"
  fi
  if [[ $TEST_INDEX == database_automations ]]; then
    if grep -Eq 'EXCEPTION CAUGHT BY FLUTTER TEST FRAMEWORK|Test failed[.] See exception logs above[.]' "$output/test.log"; then
      return 1
    fi
    grep -Eq 'Verified row automation editor: (enabled|disabled)([[:space:]]|$)' "$output/test.log"
  fi
}

cleanup() {
  local status=0
  if [[ -f $state/compose ]]; then
    # This VM ends with the job, so no service needs time to shut down.
    compose down --volumes --remove-orphans --timeout 0 || status=1
  fi
  if [[ -f $state/ca.crt && -e $ca ]] && cmp -s "$state/ca.crt" "$ca"; then
    sudo rm -f -- "$ca" && sudo update-ca-certificates || status=1
  fi
  # MinIO files may be root-owned. Keep every removal scoped to this worker.
  if [[ -d $MINIO_DATA_DIR ]]; then sudo rm -rf -- "$MINIO_DATA_DIR" || status=1; fi
  rm -rf -- "$state" "$cloud"
  rm -f -- "$RUNNER_TEMP"/cloud-{start,test,cleanup}.log
  return "$status"
}

case $1 in
  start) start_cloud ;;
  test) run_suite ;;
  cleanup) cleanup ;;
  *) exit 2 ;;
esac
