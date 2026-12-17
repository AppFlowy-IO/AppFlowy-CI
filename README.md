# AppFlowy-CI

Pull requests in this repository run **Workflow checks**, which validates the CI scripts and
test-selection configuration without building an application. New commits cancel superseded
checks for the same PR; other PRs, main pushes, and manual checks have separate concurrency groups.
The check runs for every PR so documentation and Docker-only changes have a consistent result.

## Desktop workflows

The Desktop repository calls the Rust, Flutter and iOS workflows in this repository
at a reviewed commit SHA. Only the private Desktop repository can run their jobs.
GitHub attaches job logs, caches and artifacts to that caller. Each job checks out
the selected Desktop SHA and uses `job.workflow_sha` to check out its matching CI tools.

Cargo fetches the locked generated Client with a read-only credential scoped to that
repository. The private caller's package permission supplies the [seeded test
services](docs/desktop-exact-cloud.md). Keep the package and its access grant private.

Run a focused validation from the Desktop repository after updating its workflow pin.

```sh
gh workflow run desktop_ci.yml --ref "$DESKTOP_BRANCH" -f suite=flutter
```

The default suite runs Rust, Flutter and iOS. Choose `rust`, `flutter`, or `ios` for a
single suite. The `rust-coverage` and `ios-docker` diagnostics run only on request.
Supply `pr_ref` to test a specific full Desktop SHA. Manual runs do not report PR
commit statuses. Cloud suites still use the Cloud webhook and their own manual triggers.

## Cloud test execution notifications

`cloud_test_execution_audit.yaml` runs after the Cloud integration and commercial workflows
complete. Trusted default-branch tooling reads the current private PR source as data and
reconciles newly added Rust test functions or changed test attributes against both workflows'
libtest logs and native private test workflows for the same head (including SDK and Backup).
The audit compares the exact head and merge-base Git trees. A shallow checkout fetches only
the missing merge-base snapshot. The GitHub compare API can omit large patches and limits its
file list to 300 entries, so the audit uses that response only to identify the merge-base.
Public test jobs record `AF_TEST_SOURCE_SHA`; older/native jobs require a recorded private
checkout or an API-verified GitHub PR test merge whose second parent is the requested head.
Private workflow completion dispatches let the audit settle when those jobs finish last.
Logs from another source, compilation
output, incomplete/count-mismatched segments and ignored cases cannot establish execution.
A `#[should_panic]` case and the libtest output of a child process that a test starts from its
own binary are ordinary output; the segment that contains them stays creditable.

The audit publishes `CI test execution audit` on the exact private head. It remains pending while
related workflows run, then reports missing/failed/unverified cases as a failed status with job
annotations and a JSON artifact. A closed or advanced PR cannot receive a stale result. No PR
code is imported/executed by the privileged audit job, and repository credentials are never
forwarded to signed log-download hosts. Collection is bounded to 300 jobs per related run,
32 MiB per log and 256 MiB total; unavailable or truncated evidence fails verification.
GitHub supplies no log for a queued job cancelled before runner assignment. The report lists
those jobs under `cancelled_before_start` and credits them with zero test executions.

The initial notification gate covers PR-added standard Rust test functions. Generated/conditional
cases and duplicate function names are explicitly unverified; it does not infer complete runtime
case inventories or every feature/platform configuration from source parsing. Reviewed manual
exceptions use exact `path.rs::function` keys with explanatory values in the source's
`script/ci/test_execution_exemptions.json`, and remain visible in the report.

For commercial validation before a companion CI branch merges, run the existing commercial
workflow on the CI branch and pass the full private Cloud head and PR number. For example,
`gh workflow run cloud_commercial_integration_ci.yaml --ref CI_BRANCH -f pr_ref=CLOUD_SHA -f pr_number=PR`.
This runs the self-hosted feature-off fixture once on Cloud revisions that contain it.
Use `cloud_integration_ci.yaml` with the same inputs for the enabled Databases and member lanes.
Manual runs on a CI branch have their own concurrency group.

For an offline audit, `.github/scripts/cloud_test_execution_audit.py report` accepts `--source`,
`--sha`, a GitHub compare JSON as `--changes`, and a directory of attested `.log` files as `--logs`.
Supply `--output report.json` and `--strict` to fail on gaps. `--all-tests` provides an advisory
legacy-source inventory; feature/platform-only and manual cases can legitimately lack evidence
in a particular run. This checks test execution, not LLVM line or branch coverage.

Desktop PRs use native checks. A new revision replaces the previous run for the
same PR. A draft conversion or close stops its checks. Manual runs and post-merge
pushes have separate concurrency groups.

Desktop can optionally verify a generated Client revision against an exact
private Cloud image build. See [Desktop exact Cloud runtime](docs/desktop-exact-cloud.md)
for input provenance and CI revision validation.

Desktop PDF exports have three focused commit statuses: `PDF export regression (Rust)`,
`PDF export regression (UI)` and `PDF export regression (Cloud UI)`. The source-owned
`frontend/rust-lib/integration-test/pdf_export_contract.json` names the required native
tests and BDD scenarios. The same required Rust gate runs all 12 `database_pdf_export`
event cases and seven `pdf_export_columns` recovery components without module filters;
passing events cannot hide a failing component suite. Desktop CI prepares only the
Linux application and FFI artifact. The local PDF UI BDD reuses that artifact on
Ubuntu with PDFium and an Xvfb display; the cold-cloud BDD remains in the existing
Linux `pdf_export` cloud suite. Windows and macOS preparation jobs are omitted.
Machine test events must show the contracted scenarios completed without skips,
and native process failures are preserved. Inventories, results, logs and saved
PDF/CSV files are retained for seven days.

The status bridge verifies the checkout against the pull request event and the
current private PR head before reporting each gate. Legacy refs with no PDF tests or
contract receive an explicit not-applicable status; removing the contract or tests
in a PR cannot use that fallback. Test execution does not receive the bridge's token.
The status bridge logs the GitHub error and request ID on a rejected API call. It
honors an explicit rate limit once when the requested wait fits within three minutes.
Verify statuses on a private PR that pins the new CI workflow revision before
making these statuses required in repository rules.
Require up-to-date branches with the main-only status rule. Once main adopts the
contract, an older head's legacy NA statuses must not allow untested changes to
merge with the newer main revision.

Flutter's Linux jobs configure APT from the same CI revision as the workflow.
Run `39783354102` lost four desktop jobs after the Azure Ubuntu mirror spent
42–59 minutes downloading prerequisites; recent successful test steps took
17–31 minutes. The disposable runners now use Ubuntu's primary archive for
Azure mirror entries and for the us-east-2 EC2 mirror. Shards using that EC2
mirror reached the setup deadline while still fetching media libraries on Ubuntu
26.04. On runners with an Ubuntu mirror list, APT can also fetch a missing
index or package from the Linux Kernel Archives and Oregon State University.
It verifies the Ubuntu signature and package hashes on every mirror. APT
allows one retry and 20 seconds of HTTP/HTTPS inactivity.
[Flutter CI package download log](https://github.com/AppFlowy-IO/AppFlowy-CI/actions/runs/44434891696/job/135273883423)
The preparation job has up to 20 minutes for a cold installation. It shares its
downloaded Ubuntu packages with the test shards for one day. Each shard checks
the filenames, sizes and SHA-256 digests against its own updated APT index before
using those packages. Missing or outdated packages come from its normal
repositories. Shards have 10 minutes to install prerequisites and 45 minutes for
tests. A shard previously spent over three minutes fetching 38 MB from the
primary archive before its next 100 MB download exhausted the setup deadline.
[Flutter shard download log](https://github.com/AppFlowy-IO/AppFlowy-CI/actions/runs/44464921477/job/135372217705)
The configuration script refuses to run outside a GitHub Linux runner; its
local tests use temporary files without root or network access.

When Linux video shards 15 or 26 are still running after 40 minutes, look for
`desktop-video-native-stacks-<shard>-<run>` alongside the test events. The JSON
records kernel wait states and native function names, library basenames and
file offsets for the step's AppFlowy processes. Missing debugger access leaves
the wait states available. The step retains its 45-minute timeout.

Cloud integration images and shared Cloud test binaries build on the ARM64 laptop through
AppFlowy-Cloud-Premium's `build_ci_images_self_hosted.yml`. Ordinary integration tests and coverage

Cloud Premium's `build_ci_images_self_hosted.yml` builds AMD64 integration images and shared
Cloud test binaries. The shared compiler runs natively on AMD64 or cross-compiles on ARM64. The
private workflow chooses an available builder and checks the pinned compiler's supported hosts. Ordinary integration tests and coverage
run on GitHub runners; Backup restore qualification runs nightly in Cloud Premium (see **Backup**).
The requested Cloud ref resolves to one SHA for both images and tests. Four AMD64 image artifacts
are downloaded from the private Cloud Premium run with their existing `latest-amd64` tags.
For pull-request runs, the private run title includes the source PR number as
`CI images <run>-<attempt> (<sha>) [PR #<number>]`, while the parent AppFlowy-CI title keeps the
same number for correlation. Older image requests without a PR input retain the original title.

Merge the Cloud Premium builder's `ci_tools_sha` support before enabling this caller. The existing
`ADMIN_GITHUB_TOKEN` secret needs Cloud Premium access with Contents read and Actions write
(dispatch/cancel builds and download artifacts). The five runners are registered in
`AppFlowy-IO/AppFlowy-Cloud-Premium`; AppFlowy-CI needs no registered runner.

Every integration run uses the private self-hosted image build. The workflow dispatches one private
build and waits up to 330 minutes. For the first three minutes, the image and contract observers
check GitHub every 15 and 30 seconds respectively. After that, each polls every 90 seconds so
concurrent revisions leave API capacity for downloading private artifacts. Each image job links its build in
its job summary. Status/discovery/artifact reads receive at most four attempts within that original
wait budget. Rate limits honor `Retry-After` and primary-limit reset headers; secondary limits without
a hint wait at least a minute, while transient network/5xx failures use bounded exponential backoff.
Authentication/permission failures and malformed responses fail promptly. Diagnostics include only
the HTTP status, a bounded redacted message, request ID and rate-limit headers.
The delays follow [GitHub rate-limit guidance](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api#handle-rate-limit-errors-appropriately).

The public dependency manifest job dispatches the private build and records its run ID, builder
commit and manifest digest. Presentation tests can use the manifest as soon as it appears.
**Re-run failed jobs** keeps that successful selection. The image waiter reuses the recorded run
after verifying the source-specific test archive, images (including AI when built from source)
and original manifest. If the selected private producer also failed, a public retry of a failed
attempt requests only the failed private jobs once. A private retry already in progress is observed
in place. Prior successful private jobs and their artifacts remain available under the same run ID.

For Cloud PR validations, the receiver pins the PR head before starting its workflows.
The shared library compiler and native test suites wait for the dependency manifest.
Once it is published, those jobs can start while the application images are still building.
If the manifest job fails, its integration workflow reports the original failure. CI cancels
the remaining public validation work for that PR revision, including its commercial jobs
and their private build requests. Private source lint continues independently.
The cleanup checks ownership and attempt numbers
before cancelling jobs. The webhook and execution audit can finish reporting the result.

Use **Re-run all jobs** on the public workflow if the selected artifacts expired, or if a cancelled
public attempt owned a private build that still needs restarting. This resolves the source again
and requests a fresh build and dependency manifest together. A failed API observation preserves
the build for recovery. Interrupting the original waiter can cancel its owned build.
Reruns observing a producer selected by an earlier public attempt leave that producer running.
The integration test matrix and its package-only Rust lanes run on GitHub after the private images
and shared Cloud test binaries are ready.

The Worker lane selects `-p 'appflowy-worker*'` through Cargo so extracted Worker libraries keep
their unit tests in the service-backed lane. The quoted package pattern also supports older Cloud
revisions with only the original process package. The test matrix and serial test execution stay
the same; Cargo, rather than the shell, expands the package names.

Cloud revisions that include outbound automation actions run the integrations crate in the member
lane with its PostgreSQL and dedicated Redis fixtures. Its SMTP, Slack, Gmail and webhook tests use
local receivers. The authenticated three-receipt case runs in Cloud’s private provider-receipts
workflow against its own Cloud, S3 and HTTPS receivers. The member guard verifies the exact
registered case and its workflow owner before excluding it from the PostgreSQL/Redis run.
The Databases lane selects all enabled `automation::` HTTP cases. The commercial
self-host lane runs the exact disabled-route HTTP test once against a server started with
`APPFLOWY_DATABASE_AUTOMATIONS_ENABLED=false`. Older Cloud checkouts skip the corresponding tests
when their sources are absent.

Release and integration builds have separate workflow queues and image caches. The laptop's
current build settings are documented in Cloud Premium's `doc/context/ci/self_hosted_runner_context.md`.
Cloud's CI image enables test features, and CI images use the `latest-amd64` artifact tags.
Versioned Docker Hub release images are a separate build with different settings, even for the same
source commit. Artifact retention is one day.

Gateway uses the published image declared by the selected Cloud source's `docker-compose-ci.yml`
(`latest-amd64` by default). Each integration lane explicitly pulls `appflowy_gateway` before
starting the stack; Gateway applies its own migrations at startup. Existing sources may retain
`ci/gateway-fixture.json`, but it no longer selects or requires a companion image archive. MCP and
AI keep their existing source-image artifacts and fallback behavior. Merge this consumer update
before removing the shared Gateway image build so older Source revisions remain usable.

To manually validate a coordinated builder change, run
`cloud_integration_ci.yaml --ref <ci-branch> -f pr_ref=<Cloud-SHA> -f pr_number=<Cloud-PR>
-f image_workflow_ref=<Cloud-branch>`. The explicit builder branch or tag must resolve to that
same Cloud SHA; the request rejects a moved branch and records the actual builder revision.
Automatic requests keep the builder on main. Manual runs on a CI branch have separate concurrency
from automatic runs for the same Cloud PR; image request IDs and cleanup correlation stay intact.

A confirmed merge cancels the source PR's public receiver and suites, plus native pull-request
checks and dispatchers in Cloud Premium and AppFlowy-CI. Native runs use GitHub's PR association
or an unambiguous exact PR head. For private Cloud images, member-test compilers and native
contracts, cleanup follows the public integration or commercial run ID and attempt. This can
reclaim a queued child even if the public requester finished before its PR merged. Main pushes
and PR-less manual runs can test the same commit and retain their independent work.
When a newer push cancels an integration run, each of its contract jobs cancels the private
contract run it started. The cleanup leaves contract runs alone until their PR merges.

When a queued PR-open or PR-sync webhook obtains a runner, it checks the private source PR before
dispatching any suites. It skips merged PRs and rejects superseded revisions from pinned Cloud
senders. Cloud runs Rust lint privately in parallel with this dispatch. Older requests that
include `rustlint` only launch their remaining public suites.
Post-merge pushes continue to dispatch their own suites. Cloud integration and commercial runs
for merges to one branch run one at a time: a newer merge replaces a run that is still waiting, and
each run tests the branch head when it starts. A replaced merge's PR comment links a cancelled run.
Desktop uses the private caller's branch concurrency group and tests each selected push SHA.
The webhook links requested workflows created after dispatch began and checks their source PR.
Cloud integration also records the specific parent dispatch attempt. Missing or ambiguous links
prevent approval. On a Cloud push attributed to a merged PR, the suites still run and the webhook
skips the PR approval monitor. For PR requests the monitor uses the CI repository's read-only
workflow token, polls unfinished children once a minute, and rechecks every latest attempt before
reviewing the PR. A confirmed failure ends monitoring while other suites keep running.
Approval requires both public suites and a successful private Cloud lint job on the current
PR revision. Requests without the private run identity cannot approve a PR.
API rate limits pause the whole monitor.

Integration result notifications use `!cancelled()`: successful and failed runs report results,
while cancelled runs release their PR concurrency slot without waiting for a notification runner.

`cancel_obsolete_ci.yaml` checks when this repository's main branch advances, every five minutes,
and after parent cancellations. Main updates trigger a scan, and GitHub's verified PR state determines
which runs qualify. Cloud Premium sends `ci-pr-closed` with its source
repository name. Desktop draft cleanup runs in Desktop with `--desktop-drafts` and handles
its own Web interop children. Cloud cleanup uses `ADMIN_GITHUB_TOKEN` with source PR read and Actions
write on AppFlowy-CI and Cloud Premium, and executes only default-branch code. Post-merge branch
builds and release publishing continue. Older integration dispatches without identity need manual
cleanup; cleanup jobs can queue behind GitHub runner load.
Preview decisions locally with `python3 .github/scripts/ci_run_lifecycle.py`; add `--apply` to cancel.

Cloud integration tests use `https://localhost`. The workflow generates a short-lived
localhost certificate, installs its CA in the runner's system trust store, and
configures the server and Flutter client to use HTTPS/WSS. Public Form routes
reject plaintext HTTP, so changing the cloud URL back to HTTP breaks submission
tests. Keep certificate verification enabled when reproducing this setup.

The private run's fifth job cross-compiles the root Cloud tests once with `CLOUD_TEST_FEATURES`,
alongside its four image jobs. It uses the caller's pinned CI tools commit and the Rust version
resolved from the same immutable Cloud checkout's `rust-toolchain.toml`. `RUST_TOOLCHAIN` remains
the fallback for older Cloud sources without a pin. The selected version is forwarded to the
private compiler image so its cross-compilation target is installed under the compiler that
rustup will actually select after copying the Cloud source.
ARM64 Rust/C/C++ compilers produce `x86_64-unknown-linux-gnu` binaries; only the Ubuntu 24.04 startup
check uses QEMU to list tests without executing their bodies. The 12 root test lanes download the
private run's binary archive and execute their existing Rust test harnesses and filters without
invoking a compiler. The archive includes helper executables, generated runtime files and shared
libraries, and expires after one day. Its executables carry no debug information, like those of
the lanes that compile on their own runner: the test jobs print no backtraces, and line tables
made the archive 3.4 GiB instead of 0.8 GiB for every lane to download and unpack.
Compilation uses `/home/runner/work/AppFlowy-CI/AppFlowy-CI` inside Docker to match GitHub's checkout
path. Consumers verify the source SHA, checkout path and Ubuntu 24.04 AMD64 runtime before use.
Consumers select the exact source-named artifact from the recorded private build, then verify its
recorded byte count, SHA256 digest when available, ZIP CRC and inner gzip trailer before making it
available to restore. Downloads get at most three attempts of ten minutes each. Interrupted or
slow transfers resume their unpublished prefix using a fresh signed URL and a validated HTTP byte
range; checksum mismatches restart from zero. Servers that ignore Range also restart from zero.
API authorization, malformed artifacts and source/manifest mismatches fail without retries.
The token is removed before following signed blob-storage redirects. This
addresses partial downloads that previously reported success and failed later with gzip EOF; test
failures are never retried by this handoff. A missing or mismatched archive fails the job.
The final account-deletion script keeps its source-owned guard and uses the same precompiled binary.
The SQL persistence topic has a 90-minute job budget for artifact transfer, setup and cleanup;
its test execution retains the default 50-minute deadline.
Worker, Search and workspace-member lanes compile their different package selections as before.
The configuration job also runs the source-owned AI web-search fixture tests when that test file
exists; older Cloud revisions remain supported, while present fixture failures fail the job. The
AI service lane reads the fixture's opaque source URL and passes it to the strict citation assertions, so
an answer containing a guessed public URL cannot stand in for a successful tool response.

Presentation contracts have separate package builds and an explicit ignored-test inventory, with
owned PostgreSQL and installed media tools. The root `presentation_acceptance` target belongs to
the required native/Gateway acceptance job rather than the generic standalone wildcard. That job
uses a published Service commit by default and rejects invalid overrides or missing prerequisites;
ordinary package tests do not establish hosted Gateway or Billing coverage.
See [Presentation CI coverage](docs/presentation-ci.md).

The Search, Worker, service-backed Shared libraries and Directory self-host contracts lanes start a separate Redis
on a random loopback port and export `APPFLOWY_TEST_REDIS_URL` only to tests. Application consumers use the Compose Redis,
so they cannot drain admission-test streams and hide unexpected enqueueing. An always-run step
removes this fixture, including failed jobs. Shared libraries also runs the MCP and generic Redis
worker package regressions.
The fixture starts with `maxmemory=512mb` and `maxmemory-policy=noeviction`: percentage-based
Search admission requires a known capacity, and collaborative stream entries must not be evicted.
Search mutation/recovery fixtures create their own empty databases through Cloud's history-aware
migration runner; an explicitly supplied migrated template is only a local optimization.

Shared libraries runs the full `appflowy-cloud-directory` and `appflowy-mcp-core` package tests,
including SCIM protocol, group-status SQL and workspace-bound MCP token regressions. When the
managed-user production modules are present in the selected Cloud revision, inventory guards
require at least 51 SCIM protocol tests plus the SCIM group-limit policy test (52 SCIM-related
cases total), 11 default-feature group-status and 3 MCP token tests, with none ignored.
When the Cloud revision has `libs/automation-feed/Cargo.toml`, the lane adds `-p automation-feed`
and requires the detector's one-event race test and at least 4 `detector::race_tests::`. When it
has `libs/automation-engine/Cargo.toml`, the lane adds `-p automation-engine` and requires at
least 12 run-queue conformance tests (`automation::run_queue_tests::conformance::`, in
`-p database`), 12 `dispatcher::tests::` and 10 `executor::race_tests::`, with none ignored.
The lane also runs `appflowy-notification` and `appflowy-cloud-core`, and `appflowy-openapi` when
the Cloud revision has `libs/appflowy-openapi/Cargo.toml` (`release/0.19.0` does not). No other
lane runs the engine's tests in these crates, which cover the notification gate, routing and
delivery worker, push text and the HTTP API contract, or most of their other tests: **Permission
contracts** runs only about 30 named `appflowy-cloud-core` tests. Cloud sources carrying the
dispatch checkout measurement also run it and the transactional notification recorder test on the
member lane’s disposable PostgreSQL. An exact pass record is required for each. Other opt-in
component measurements keep their own fixtures. A guard counts the test paths that start with
its prefix.
`cargo test --list` prints no crate name, so a top-level module of the same name in another member
crate would count too; none exists today. Each guard is gated on its crate, so older Cloud
revisions still pass. The
integration stack turns `APPFLOWY_DATABASE_AUTOMATIONS_ENABLED` on in place in "Replace values in
.env", which runs in every lane after `deploy.env` is copied: `sed -i` rewrites the copied line
to `true`, a `deploy.env` without the line (a Cloud revision from before the engine) gets one
appended, and the step fails unless `.env` then defines the flag exactly once, as `true`. A
second line would split the stack, because Compose reads a key's last line but dotenvy, which
host-side tests load `.env` with, keeps its first. No later step may touch `.env` before Compose
starts. `docker-compose-ci.yml` gives Worker 21 connections (16 plus the engine's 4-connection
pool and its control connection) and 10 runs per automation per minute, which this workflow does
not override.
The **Directory self-host contracts** runner builds the directory library with `self-host-af`.
It runs the directory status suite, including all 12 status tests and the admin-audit rollback
case. Cloud revisions that implement SAML identity linking also run every `saml_link::tests::`
case. When the membership-scope suite exists, its two contention tests must appear in the
nonignored inventory. The hosted member-package lanes continue to run the full library.

Four **Shared libraries** lanes execute the complete hosted member-package selection. The private
Ubuntu compiler runs the source-dependent inventory checks, then records each native Cargo
test executable with its package directory, runtime paths and test arguments. It uploads the
executables and required runtime files as a private artifact for the exact Cloud and CI commits.
The consumers verify the compiler, OS, architecture and absolute workspace path before execution.

The original package routing assigns `database` and `collab-storage` to shard 1,
`appflowy-cloud-pages` and `server-infra` to shard 2, `pdf-exporter` to shard 3, and all other
packages to shard 4. The prebuilt PDF shard runs against its local fixtures and skips the Docker
image downloads, admission Redis and Compose startup. Every executable runs serially in its package directory. A failing binary
is reported after the remaining binaries have run. Shard 1 runs all Cargo doctests with the full
package selection and live fixtures. It also runs the exact ignored PostgreSQL cases and the
separately compiled provider tests. Checks that use local compilation retain their source-gated
inventories and the original Cargo shard runner.
Older Cloud revisions still run their full package suites without guards for missing features.
The SQL fixtures use the job's PostgreSQL; MCP token fixtures use the isolated test Redis above.
These native package tests use the same resolved Cloud SHA as that run's images and root tests.

With shared member compilation enabled on CI `main`, the integration workflow dispatches one private member compiler alongside the
image build. The request waits up to three minutes for GitHub to identify the compiler run by
its request title, workflow, branch and commit. If verification fails, the four member shards
stop before fixture setup. Each member shard downloads the SHA-specific artifact from the verified
run and checks its digest. Other integration lanes can start as soon as their images are ready.
Failed-job reruns reuse the original compiler run ID. If the compiler itself failed, rerun that
private run before retrying the public shards, or rerun the full public workflow for a fresh
compiler. Manual CI branches and custom image-builder refs use local member compilation.

To validate the rollout, merge both workflows, then dispatch the public integration workflow on
`main` with `image_workflow_ref=main` and `shared_member_tests=true` for a pinned Cloud commit.
After that run passes all four member shards, set the AppFlowy-CI repository Actions variable
`CLOUD_SHARED_MEMBER_TESTS` to `true`. Set it to `false` to restore local compilation for later
automatic runs. Manual canaries can still opt in independently.

Automatic repository dispatch uses this repository's default-branch workflow. A CI pull request
must merge before its coverage changes apply to ordinary Cloud PR runs; it may merge before the
managed-user server changes because the new count guards are source-gated. Cloud dispatches
an immutable PR head SHA. The CI workflow/tools SHA is the public run's `github.sha`.

The integration matrix allows up to 21 parallel jobs. When the pinned Cloud source and repository
configuration support Ollama, AI and authentication, AI service, and Search share a chat queue
across PRs. Core APIs and Realtime collaboration share a second queue for embeddings when the
source supports `--embedding-warmup-only`. Older revisions use the chat queue for all five jobs.
Each waits before runner allocation until the previous consumer in its queue finishes. GitHub
holds up to 100 waiting jobs in the group. Other topics and runs using provider keys get
independent groups. [GitHub Actions concurrency](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency).

| Topic | Suites |
| --- | --- |
| Core APIs and utilities | Root unit tests, files/Yrs, Redis/server-info, cache, folders, MCP, mentions and notifications |
| Workspace management | Workspace lifecycle, membership, invitations and workspace APIs |
| Permissions and spaces | Private-space migration, space ACLs, permission enforcement and sharing |
| Permissions and spaces 2 | Structured-space lifecycle, custom/PRD spaces, group permissions and supporting access suites |
| Import and publishing | Document/Notion imports, page views and publishing |
| Databases | Database tests and automation user cases, excluding the index test |
| Realtime collaboration | Collab integration tests |
| AI and authentication | Cloud's AI API tests, GoTrue, OIDC and user APIs |
| AI service | The `appflowy-ai` service package, when the stack's AI image was built from this Cloud source |
| SQL persistence | SQL core, permissions, collab and workspace persistence |
| Shared libraries 1 to 4 | Workspace-member and extracted Cloud package tests, split by package over four jobs with one package selection |
| Directory self-host contracts | Directory status and SCIM–SAML identity linking with `self-host-af`, including admin-audit rollback and membership contention |
| Search | Database index and restore-search tests, root search integration tests, and the `appflowy-search` package |
| Signup whitelist | Isolated GoTrue whitelist and system-configuration tests |
| Auth | SCIM tests with Authentik and LDAP tests with OpenLDAP |
| Standalone HTTP targets | Generic non-`main` Cloud Cargo integration targets; presentation acceptance uses its dedicated fixture job |
| Worker service | Worker package tests |
| Released clients | `tests/legacy_client_smoke`: two desktops built from a released desktop's client libraries and a Yjs web participant share a workspace on this Cloud source, once for desktop 0.15.1 and once for 0.14.11 |

Each topic has its own Docker stack. Modules and tests run serially within it; root integration
topics finish with seeded account deletion. Database history and restore-search run on the Search
stack before the other search modules, while the Databases topic skips those filters to avoid an
indexing backlog. Auth enables both Authentik and OpenLDAP profiles and runs SCIM and LDAP serially.
The standalone topic discovers generic non-`main` Cargo test targets, and the coverage gate requires a
new target to be selected explicitly or by `test_targets: "*"`. Presentation acceptance requires
`OWNED_TEST_TARGETS` in its dedicated job.

**AI and authentication** and **AI service** were one topic until #155 (December 2026). The
`appflowy-ai` package started only after the root modules, about ten minutes into the 50-minute
test deadline, and its failed tests are rerun up to twice. On 2026-12-04 the model server stalled
during the package tests and the step ended at its deadline without a test report. On 2026-12-02
five slow failing tests and their reruns had used 46 of the 50 minutes when the run was cancelled.
Each topic has its own stack, runner and execution deadline. Time in the Ollama queue comes
before that deadline.

Each job in the chat queue probes the configured chat model before setup, periodically during tests and
before releasing the runner.
Two consecutive chat timeouts on a resident model trigger a native Ollama request to unload
that model when its active requests finish. The check reports recovery after a new chat
completion succeeds. Cloud's normal model warm-up and the test command determine the lane result.

The **Released clients** topic compiles its crate in the lane: it is a Cargo workspace of its own
and is not in the shared test archive. It runs the test once per released desktop in its list
(0.15.1 and 0.14.11), and a failure with one does not skip the other. For each, its script
extracts the Cloud commit that the desktop's client libraries were synced from, fetching that one
commit into the shallow checkout with the checkout's credentials. The released libraries' dependency versions are outside the Cloud
workspace graph, so the lane saves no Cargo snapshot and reuses compiler outputs through `sccache`.
The test waits for the server to snapshot the workspace between its rounds and fails if no
snapshot happened; Compose leaves that timer at its default (60 s plus up to 60 s of jitter), so
the lane waits 135 s per round. A Cloud source without the crate runs nothing in this lane after
starting its stack.

The AI package runs on the host against the AI container built from the same Cloud source.
Before that package runs, CI reads `APPFLOWY_GOTRUE_JWT_SECRET` from the running `ai` container
and passes it only to the package test process. Compose derives it from `GOTRUE_JWT_SECRET`;
the host's `.env` does not contain the service-side name. A failed read or blank secret stops
the lane before admin tests run. The secret is not printed, and older Cloud sources without
an AI image continue to skip the package without reading container configuration.

**Backup** is not part of this workflow. Cloud Premium's `backup-release-tests.yml` runs its
complete `suite=ci` restore qualification once a night on Cloud main, on the private isolated VM,
and can still be dispatched there for one commit. A qualification takes two to four hours on the
VM's single Backup slot. While every integration run requested one, requests (7–26 a day in
October 2026) outnumbered what the slot could clear (6–10), so the public waiter timed out after
5 h 45 min, failed the integration result, and left its private request queued. Cloud owns the
Backup tests, fixtures and private evidence; see its `doc/context/ci/README.md`. The obsolete-CI
cleanup still cancels only private image builds, never a Backup run.

The laptop keeps registry downloads, Git dependencies and the complete Cargo `target/` directory in
the dedicated `appflowy-premium-ci-integration-tests` BuildKit cache. It uses the machine's available
CPU and memory without Docker resource quotas. Its cache survives runner jobs and laptop restarts.

On main, `APPFLOWY_PRIVATE_CONTRACTS=enabled` forwards cache recovery, the selected permission
shards and presentation acceptance to the private Cloud Premium runner pool. Each public job
links to its exact private execution and propagates its result. Each execution gets an isolated
Ubuntu guest and Docker daemon. The source resolver, image waits and coverage check run on GitHub.
After a Cloud PR merges, its push runs up to two private cache or permission jobs at once.
All selected shards still run. This leaves more runner capacity available for image builds
when several merges land close together. Presentation is scheduled separately.
Clearing the variable sends new contract executions to their GitHub-hosted paths.

The separate **Cache and snapshot recovery** and **Permission contracts** jobs compile on
GitHub-hosted runners with every core of the runner; neither they nor the presentation jobs set
`CARGO_BUILD_JOBS`. Older Cloud refs use one **Cache, snapshot and permission contracts (all)**
job. Each phase retains its own Cargo dependency snapshot, preserving the source runner's separate
package feature graphs and existing test selections. The cache action can save completed dependency
builds after an ordinary test failure, so a failed contract does not automatically discard that
compilation work. It does not guarantee a save after cancellation, an abrupt timeout or runner loss,
and no wall-clock speedup has been measured for this change.

A Cloud ref can split the permission phase into owner shards (manifest schema 2, below). CI then
runs **Permission contracts (1/N)** to **(N/N)** in place of one **Permission contracts** job. Each
shard builds and runs only the owner packages the source assigns to it, with their own feature
graphs, and receives its shard as `APPFLOWY_PERMISSION_OWNER_SHARD`. All shards restore the
permission phase's one Cargo snapshot, and only the first shard saves it, so sharding does not
multiply cache storage; the other shards still compile the dependencies that snapshot lacks.

These phase caches keep the action's dependency-only cleanup: workspace crates and incremental
build outputs are excluded, and no extra directories or binary archives are added. Distinct phase
keys avoid parallel jobs competing to save one immutable cache entry. This permits reuse on later
runs of each phase; it does not transfer compiled artifacts between jobs in the same run.
Dependency snapshots still consume GitHub cache storage and runner disk during restore. Cleaning
the private build host does not clean these hosted-runner caches; review Actions cache usage
separately and retain useful dependency snapshots when reclaiming disk space.

The four package lanes use Cargo dependency snapshots and `sccache` with GitHub's cache v2 API.
Each owns a snapshot and is its only writer.
Cloud compilation uses Cargo's locked protobuf compiler when both protobuf-generating
crates provide it. For older sources CI checks an installed `protoc` and installs
the Ubuntu package when needed.
Snapshots exclude installed Cargo tools and crates outside the workspace dependency graph. The
workflow disables dev/test debug symbols and does not persist the root compiler's `target/`
snapshot; `sccache` retains reusable compiler outputs instead. Keep the pinned Rust toolchain and
`CARGO_INCREMENTAL=0`; compiler caching requires incremental builds off.
The workflow pins the sccache action and binary, retries startup once, and falls back to ordinary
compilation if compiler-cache setup fails. Each GitHub compiling job's summary shows the Cargo cache hit,
writer role, and compiler cache hits/misses. GitHub cache storage is shared with other workflows;
check repository Actions cache usage if snapshots are repeatedly evicted. A new cache group or
dependency/toolchain change needs a successful writer run before later runs can reuse its snapshot.

Commercial integration jobs also disable dev/test debug symbols. After loading and tagging each
downloaded Docker image, they remove that image's compressed archive before compiling the native
self-host presentation and commercial suites. The loaded images and running fixtures remain
available; retaining both copies can exhaust hosted-runner disk before any contract executes.

Run the workflow regression checks on Linux with Python 3.12 or newer, PyYAML, OpenSSL, Git,
`jq`, a C compiler, and Rust with Cargo and `rustfmt`. The binary-archive fixtures execute native
Linux test binaries; Ubuntu 24.04 matches the hosted CI runtime.

```sh
python3 -B -m unittest discover -s .github/scripts
```

The Cloud test-matrix coverage gate recognizes standard Rust, Tokio, SQLx, and Actix
test attributes. New test-bearing modules and standalone `tests/*.rs` targets must be assigned to
an integration or commercial matrix entry, including modules containing only `#[sqlx::test]` cases.
Run the coverage-checker regressions with Python 3:

```sh
python3 -B -m unittest discover -s scripts -p 'test_check_test_module_coverage.py'
```

Each Cloud root integration lane ends with `script/test_final_account_deletion.sh` from
the checked-out Cloud source. It explicitly runs an ignored API test that deletes the shared
`eva@appflowy.io` snapshot account and verifies private-space recovery. Each matrix job has its
own restored database; keep this step after all ordinary tests. Package-only lanes and the
commercial reset suite do not use this final fixture check. Older Cloud refs without the runner
remain supported.

The Cloud integration workflow also runs the encoded-collab cache contracts and cache dashboard
checks from the requested private Cloud ref. Once source and coverage verification succeed, the
dashboard job validates Prometheus queries and both CI Compose cache configurations while the
private images build. The selected cache contracts use disposable PostgreSQL, private Redis
and S3 fixtures, and four Rust test threads. The Rust runner first builds the ordinary indexing
library, then runs the selected cache and Worker tests. The final integration result includes both
the source checks and the private image build.

Cloud refs with `script/cache_test_phases.json` must advertise exactly the `cache` and
`permission` phases, either as schema version 1 or as schema version 2 with an integer
`permission_shards` from 2 to 8 and no other keys. CI runs the phases on separate runners with
separate Cargo caches and a 180-minute cache budget. Two cold permission builds were still compiling
before their first assertions at 180 minutes, so an unsharded permission phase has a 300-minute
budget; each schema 2 permission shard builds only its owners and has 120 minutes. The source runner
owns each phase's selections, its shard assignment and package feature graphs. The native contract
plan keeps its diff-based phase selection and expands a selected sharded permission phase into one
matrix entry per shard. All matrix results feed the required `cache-contracts` result, and one
failure does not cancel its siblings. Full-run completion within the bound still needs CI evidence.
Older refs without the manifest run their combined `all` gate once. An unsupported or incomplete
manifest fails setup instead of skipping contracts or duplicating the full gate. CI revisions that
predate schema 2 reject it, so this repository must accept schema 2 before a Cloud ref adopts it.

Older Cloud refs with none of `script/test_encoded_cache.sh`,
`script/test_encoded_cache_dashboard.py`, and `script/test_encoded_cache_compose.py` skip these
jobs. A partial suite fails setup. Cache, image-build, coverage, and integration failures all feed
the final integration notification. Regression checks for this wiring are included in the
`.github/scripts` unittest command above.

When migrating an existing Cloud branch to these jobs, land the CI workflow change before
removing that branch's `.github/workflows/encoded-cache.yml` scheduler.

Desktop's Flutter and Rust hosted member fixtures receive `APPFLOWY_TEST_DATABASE_URL`
for the job's disposable Compose PostgreSQL and use `psql` to provision a paid plan
only for their newly created workspace. This keeps multi-member permission tests
compatible with hosted Free-plan limits. Local runs must explicitly provide their
disposable test database; the fixtures do not infer developer database settings.
