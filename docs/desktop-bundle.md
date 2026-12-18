# Single-use Desktop test bundles

The [workflow](../.github/workflows/desktop_flutter_public.yml) uses a
[temporary service](../.github/scripts/desktop_bundle_server.py) on a trusted
Linux host. A normal synthetic push needs no external endpoint or settings.
Its generated fixture stays on the hosted runner. The tag path is opt-in
and only suitable for reviewed bundles approved for public-runner processing.

## Access and deletion

The URL identifies an archive by SHA-256. Possession of the URL grants no
access. Each request needs a GitHub Actions OIDC token issued within five
minutes. The service checks GitHub's signature, issuer, audience, repository
and owner IDs, visibility, event, runner type, ref, workflow path, pinned
commit, run ID and attempt. GitHub's signed `check_run_id` identifies each
job across token refreshes. See the [OIDC claims](https://docs.github.com/en/actions/reference/security/oidc).

1. The service unlinks the owner-only archive at startup and holds its open
   file descriptor. Only the discovery job receives the Flutter version and
   runner IDs. It cannot download the archive.
2. Each matrix job consumes one claim before the first byte is sent. An
   interrupted request cannot be retried using another token. A new run
   requires a new delivery. The service streams without redirecting clients.
3. Each worker validates the digest, extracts the allowed files, checks
   both ELF libraries and deletes its compressed copy. It then returns a
   random receipt bound to its own signed job ID. Duplicate acknowledgments
   never advance the count.
4. The last receipt closes the service's file descriptor immediately. This
   happens before that worker starts Flutter. Already extracted files remain
   on each worker for its test. The service cannot revoke copies already
   received by a worker. No workflow uploads or caches the project.

The service checks the run every five seconds. A terminal run, changed
attempt, or failed status request closes the archive. GitHub may take time
to reflect a cancellation. Terminating the service also releases the file.
An independent 30-minute deadline applies even with no incoming requests.
Workers still queued at expiry fail closed. Removal of an unlinked file is
ordinary filesystem deletion and does not guarantee secure physical erasure.

## Optional tag run

For a first external smoke test, generate a synthetic project on Linux
x86-64. Use Flutter 3.44.9 and rustc on PATH. The builder resolves a test
lockfile in a disposable home directory and packages only the fixture and
two test libraries. Keep the archive on the private controller.

```sh
PRIVATE_TMP=$(mktemp -d)
python3 -I -B .github/scripts/desktop_flutter_fixture.py --archive "$PRIVATE_TMP/desktop.tar.gz"
sha256sum "$PRIVATE_TMP/desktop.tar.gz"
```

Use the smoke tag below for this fixture. It exercises the same discovery,
verification, single-use download and Flutter unit shard as an approved
project. It has no desktop integration runners.

Use a single isolated controller and a reviewed AppFlowy-CI commit. The
controller needs Python 3.11+, a read-only GitHub token with Actions read
access to this repository in `GH_TOKEN`, and the pinned dependencies. Keep
the controller token off all public runners. The only repository variable
needed is `DESKTOP_BUNDLE_ORIGIN`, a bare HTTPS origin with no trailing
slash. No repository secret is needed.

A trusted TLS proxy must forward only the service's `/v1/` requests to
`127.0.0.1:8765`. Disable caching, disk buffering, request header logging
and redirects. Preserve the Authorization, X-Bundle-Receipt and
Content-Length headers. Bound concurrent connections and request size at
the proxy. Do not expose the loopback listener directly.

Prepare the environment before pushing a tag. Run from the reviewed
AppFlowy-CI checkout on the private controller.

```sh
python3 -m venv "$PRIVATE_TMP/venv"
"$PRIVATE_TMP/venv/bin/python" -m pip install --no-cache-dir \
  -r .github/scripts/desktop_bundle_requirements.txt
```

Use an owner-only, single-link, disposable `desktop.tar.gz` in a private
directory. The service consumes it even if startup subsequently fails.
Create a tag at the reviewed commit whose suffix is the archive's lowercase
SHA-256. Use `desktop_flutter_smoke_<digest>` for unit shard 1 or
`desktop_flutter_test_<digest>` for four unit shards, all desktop runners
and PDF UI. Never put a URL or credential in a tag.

As soon as GitHub assigns the run ID, start the service with the exact
approved commit, mode and run ID. Discovery retries an unavailable gateway
for up to 90 seconds. Start a separate delivery for a rerun and specify its
`--attempt` number. Keep the controller running until it exits.

```sh
"$PRIVATE_TMP/venv/bin/python" -I -B .github/scripts/desktop_bundle_server.py \
  --origin "$DESKTOP_BUNDLE_ORIGIN" --sha "$REVIEWED_CI_SHA" \
  --run-id "$RUN_ID" --mode smoke --consume "$PRIVATE_TMP/desktop.tar.gz"
```

Successful service exit confirms delivery only. Test conclusions appear in
the Actions run. Neither this command nor the synthetic smoke test changes
the routing of the private Desktop suites.
