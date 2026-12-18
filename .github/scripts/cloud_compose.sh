# Compose can print interpolated credentials and the private image manifest.
# Capture its output only for classification and preserve the original exit status.
run_cloud_compose() (
  local log status reason
  log=$(mktemp "${RUNNER_TEMP:?}/compose.XXXXXXXX") || exit 1
  trap 'rm -f "$log"' EXIT
  local -a services=()
  if [[ -f "$RUNNER_TEMP/hub-fixtures.json" ]]; then
    services+=(-f "$RUNNER_TEMP/hub-fixtures.json")
  fi
  if [[ -n "${CLOUD_SERVICE_DIGEST:-}" ]]; then
    services+=(-f "$RUNNER_TEMP/native-services.json")
  fi
  if docker compose -f docker-compose-ci.yml -f "$RUNNER_TEMP/private-dependencies/published-images.json" "${services[@]}" "$@" >"$log" 2>&1; then
    exit 0
  else
    status=$?
  fi
  if grep -Eiq 'no space left|disk quota' "$log"; then
    reason='insufficient disk space'
  elif grep -Eiq 'unauthorized|denied|toomanyrequests|rate limit' "$log"; then
    reason='registry access or rate limit'
  elif grep -Eiq 'no such image|manifest unknown|pull access|failed to resolve reference' "$log"; then
    reason='image unavailable'
  elif grep -Eiq 'unhealthy|dependency failed|exited \(' "$log"; then
    reason='service or dependency failed to start'
  elif grep -Eiq 'address already in use|port is already allocated' "$log"; then
    reason='port conflict'
  elif grep -Eiq 'interpolation|invalid compose|validating|invalid spec|env file' "$log"; then
    reason='invalid Compose configuration'
  elif grep -Eiq 'timed out|deadline exceeded|connection reset|TLS handshake' "$log"; then
    reason='network or daemon timeout'
  else
    reason='unclassified failure'
  fi
  echo "::error::Docker Compose $1 failed ($status): $reason"
  exit "$status"
)
