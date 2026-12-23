# Single-use Desktop test bundles

The [workflow](../.github/workflows/desktop_flutter_public.yml) uses a
[temporary service](../.github/scripts/desktop_bundle_server.py) on a trusted
Linux host. A normal synthetic push needs no external endpoint or settings.
Its generated fixture stays on the hosted runner. The tag path is opt-in
and only suitable for reviewed bundles approved for public-runner processing.

## Access and deletion

The URL identifies the approved package set by SHA-256. Knowing it grants no
access. Each request needs a GitHub Actions OIDC token issued within five
minutes. The service checks GitHub's signature, issuer, audience, repository
and owner IDs, visibility, event, runner type, ref, workflow path, pinned
commit, run ID and attempt. GitHub's signed `check_run_id` identifies each
job across token refreshes. See the [OIDC claims](https://docs.github.com/en/actions/reference/security/oidc).

1. The service unlinks the owner-only archive at startup and holds its open
   file descriptor for each input. Only the discovery job receives the plan.
   It cannot download either project.
2. Each matrix job consumes one claim before the first byte is sent. The
   answer is the first of eight equal parts. Its receipt opens each of the
   other parts once, so a job can read them over parallel connections. An
   interrupted request cannot be retried using another token. A new run
   requires a new delivery. The service streams without redirecting clients.
   Up to 20 jobs download at the same time, because many more connections slow
   each other down until some stand still. The others get status 429 after a
   minute without a turn and ask again. This does not consume their claim. The
   jobs with the longest tests go first: unit shards and most Cloud suites, then
   the desktop runners, then the PDF worker and the short Cloud suites. Each job
   states its turn itself, because this decides only who waits. A
   Cloud job gets its database snapshot without waiting again. The service
   closes a connection only after Tailscale Serve has read everything. The
   operating system would otherwise give up on a slow worker's connection and
   drop what it still holds.
3. Each worker validates the digest, extracts the allowed files, checks
   both ELF or universal Mach-O libraries and deletes its compressed copy. It then returns a
   random receipt bound to its own signed job ID. Duplicate acknowledgments
   never advance the count.
4. The last receipt closes the service's file descriptor immediately. This
   happens before that worker starts Flutter. Already extracted files remain
   on each worker for its test. The service cannot revoke copies already
   received by a worker. No workflow uploads or caches the project.

The service checks the run every five seconds. A terminal run, changed
attempt, or failed status request closes the archive. GitHub may take time
to reflect a cancellation. Terminating the service also releases the file.
Smoke downloads expire after 30 minutes. Full runs have 90 minutes so the
matrix can start in waves. Both deadlines apply even without incoming traffic.
Workers still queued at expiry fail closed. Removal of an unlinked file is
ordinary filesystem deletion and does not guarantee secure physical erasure.

## Full desktop and iOS test matrix

Each platform uses its own `desktop_flutter_test_<sha256>` tag. The suffix
is the SHA-256 of the compressed project that the worker verifies before
extraction. Linux can start while the iOS libraries compile. Both runs can
share a listener because each archive path selects its own OIDC verifier,
job inventory and receipts. Removing one path leaves the other run active.

While a Linux job waits for its project, it already
[downloads its Ubuntu packages](../.github/scripts/desktop_public_apt.sh). It installs
them after it has verified the project and left the private network.

Discovery reads the platform and Flutter version. The Linux run also
reads the desktop runners and Cloud manifest. It schedules four unit
shards, 26 desktop runners, one PDF UI worker and 24 Cloud workers.
The iOS run starts four simulator workers. Only these jobs can request the
iOS archive. Each simulator links the matching slice of each universal
library. Runners 1–3 use Apple Silicon. Runner 4 uses Intel for its Docker
VM and runs the focused Cloud row-page suite in addition to local tests.
The controller requires signed receipts, expected step results and a successful
conclusion for every worker. Each run skips the other platform before
expanding its matrix. Missing or skipped workers on the selected platform fail the run.

The 24 Cloud workers and iOS runner 4 need a second one-use download. The controller checks each
signed job ID against the exact GitHub Actions attempt before sending
the reviewed snapshot. Only the pinned seed layer and test environment
template are accepted. Each run closes its copy of the snapshot after its
last authorized receipt. A replacement receipt covers both files.
New fixture digests, templates or suite inventory changes require review.
The workspace import tests also require two small Notion exports. Only their
reviewed, metadata-free Markdown and CSV archives pass extraction. The worker
rejects other ZIPs and checks both file digests before claiming its snapshot.

Use a separate Tailscale trust for full runs. Limit it to GitHub-hosted
push jobs in this repository, the exact workflow file and SHA,
and refs starting with `refs/tags/desktop_flutter_test_`. Grant only
`tag:desktop-ci` access to the download service on TCP 443. Assign
`DESKTOP_TS_SPLIT_CLIENT_ID`, `DESKTOP_TS_SPLIT_AUDIENCE` and the private HTTPS
`DESKTOP_BUNDLE_ORIGIN`. Existing workflows pinned to paired delivery use
their original `DESKTOP_TS_FULL_*` values. Smoke tags keep using `DESKTOP_TS_CLIENT_ID` and
`DESKTOP_TS_AUDIENCE`. The workflow logs out before executing project
code. Only the Cloud image setup steps can use the Docker Hub pull credentials.
The package reader and dispatch token stay on the private controller.

## Test results in the public log

Every step that runs tests prints the name and result of each test
[while it runs](../.github/scripts/desktop_public_results.py), and how long a
passed test took. In the unit shards the name follows the test's file. At the
end the step repeats the tests that failed.

The desktop runners test [two apps at a time](../.github/scripts/desktop_public_halves.sh):
one runs the first half of the runner's tests, the other one runs the rest.
Both print their results to the same list.

| Sign | Result |
| --- | --- |
| ✅ | Passed. The line says so if this took more than one try. |
| ❌ | Failed. `loading` and a file means that the file did not compile or start. After `the app ended`, no later test of that app could run. They are only counted. |
| ⏳ | Still running when the step stopped, for example at its time limit. |
| ⏭️ | Skipped |

Error messages and everything else that Flutter, the app or the Cloud
services print can contain private code, so they never leave the VM. A
failed job adds [counters and fixed labels](../.github/scripts/desktop_public_summary.py),
which the private controller reads.

## Optional smoke run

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
the controller token off all public runners. Use a bare HTTPS origin with no trailing
slash. Smoke tags on Tailscale need their own matching trust.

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

Use an owner-only, single-link, disposable `desktop.tar.gz` or `desktop.tar.xz` in a private
directory. The service consumes it even if startup subsequently fails.
Create a tag at the reviewed commit whose suffix is the archive's lowercase
SHA-256. Use `desktop_flutter_smoke_<digest>` for unit shard 1.
Use the private full controller for the Cloud matrix. The manual smoke
command below cannot authorize snapshot downloads. Never put a URL or credential in a tag.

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
