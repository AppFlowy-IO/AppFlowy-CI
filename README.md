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
commit statuses.

## Desktop runtime and checks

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

Desktop's Flutter and Rust hosted member fixtures receive `APPFLOWY_TEST_DATABASE_URL`
for the job's disposable Compose PostgreSQL and use `psql` to provision a paid plan
only for their newly created workspace. This keeps multi-member permission tests
compatible with hosted Free-plan limits. Local runs must explicitly provide their
disposable test database; the fixtures do not infer developer database settings.
