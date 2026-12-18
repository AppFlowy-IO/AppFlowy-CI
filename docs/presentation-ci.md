# Presentation CI coverage

The **Presentation contracts** job builds four packages from source on one disposable private ARM64 guest.
They share a Cargo target, with a separate invocation and fresh PostgreSQL container per
package. Only the AI package starts Redis. A failure leaves the remaining packages eligible
and fails the job. The private default branch must support this grouped runner. When it
does not, or native contracts are disabled, four single-use jobs run with at most two at once.

The required **Presentation acceptance (native stack and Gateway)** job waits for the
private dependency manifest and uses AMD64 for the published images. Package checks can start after source and coverage verification.
The final result requires both groups, the same immutable Cloud SHA and pinned tools.

The fallback package setup step has a 20-minute limit. It selects Ubuntu's primary archive on runners
configured with the Azure or US East 2 EC2 mirror and bounds retries before installing the
test tools. Installation waits up to three minutes for a background package update to release
the dpkg lock. These jobs use the runner's standard package cache.

On 2026-10-30, fetched AppFlowy-CI `origin/main` was
`5702dcbb32252bbf466b6d9a660d2aa2be165519`. It already runs the `appflowy-ai` service package in
**AI and authentication** (since #155 in a topic of its own, **AI service**), with
source-image, Ollama/provider and commercial exclusions. It
still omits the three libraries below and does not select ignored database cases. This change is
based on that main commit and preserves its AI/Ollama wiring, encoded-cache phase selection, and
nightly-only Backup qualification.

## Package execution

Each package uses its own Cargo invocation with its default features and
the `ci` profile. Cargo JSON identifies each executable and owning manifest; discovery and
execution reuse those binaries from their package directory. `appflowy-presentation` includes
all three Cargo integration targets as well as its library. The AI job selects only the
`appflowy_ai` binary's unit tests; live service integration targets stay in main's AI service lane.
The three libraries also run Cargo doctests.

| Package | Ordinary test minimum | Explicit ignored database cases | Other execution |
| --- | ---: | ---: | --- |
| `appflowy-cloud-ai` | 100 | 70 | Two real PDF/video decoder fixtures |
| `appflowy-presentation` | 70 | 33 | Contract, prompt and research-export integration targets |
| `appflowy-ai` | 600 | 8 | Service binary unit tests, including presentation/research handler contracts |
| `gotrue` | 30 | 0 | Parameter validation and loopback transport/log redaction |

The AI instruction revision follow-up raises AI's required database inventory from 8 to 18.
Its production `src/tool/update_user_instructions/persistence.rs` reference to
`af_user_instructions_revision_seq` selects ten exact PostgreSQL/Redis component cases. Older
sources keep the original eight database cases and one external-provider case. Removing or
renaming any required test still fails discovery; no instruction case is exempted or counted
as executed from an ignored result.

These cases also have a native source owner in Cloud Premium's
`.github/workflows/recovery-components.yml`, **Instruction ordering across real PostgreSQL and
Redis**. That workflow is path-filtered. This package lane executes the same ten bodies with
`--exact --ignored`, even when a source PR does not trigger the native owner. They cover delayed
enqueue, stale flushers, direct profile edits and clears, legacy payload migration, queued merge
ordering, row-lock revision ordering, explicit versus omitted profile fields, and preserving
the member's account name on the first AI edit.

Sources with `src/api/models/probe.rs` also require the ignored
`api::models::probe::tests::ollama_chat_with_admin_defaults` case to be present.
Cloud's Ollama model tests workflow runs it against the configured live model through
`script/ollama_tests.sh`. The presentation job reports it as an external model case.

The presentation admin/paywall/metrics follow-up raises Cloud-AI's database inventory to 77
(118 total before the instruction and layout follow-ups). Its production `read_policy.rs` module selects
the updated inventory: seven added contracts and the renamed admin workspace-identity contract.
This keeps older main/PR revisions on their original required 70 cases. Selection never depends
on which tests happen to be discovered, so deleting a required follow-up test still fails CI.
The added contracts cover global-admin source identity fences, draft prompt execution without
publication or billing, company-style paywalls, self-host bypass, and publication/cache metrics.

The production `reuse.rs` call to `validate_generated_template_layouts` requires one more database
contract, `template_reuse_skips_historical_results_without_layout_bindings`, for 78 Cloud-AI cases
when both follow-ups apply. The optional `when_contains` source marker preserves older revisions
whose `reuse.rs` already exists without this validation, while still rejecting a deleted test body.
With those markers present, the three packages required 129 database cases: 78 Cloud-AI,
33 Presentation and 18 AI.

The retired mind-map pointer and passage-citation follow-up (the backend half of Web #749)
replaces two Cloud-AI contracts and adds sixteen, for 92. Deck generation no longer follows a
saved mind map, so the production `service.rs` statement `request.narrative.take()`, which
discards the pointer before validation, selects the updated inventory. It no longer requires
`narratives_used_by_jobs_or_saved_decks_cannot_be_deleted` or
`structural_narrative_accepts_supplemental_evidence_but_requires_native_revisions_and_citations`,
whose behavior that source removes. It requires the fourteen `retired_narrative` contracts: the
ignored pointer; pointers that cannot be read (missing, stale, another kind, undecodable, an
earlier document revision) and a map of a page closed to the caller; the map that a new job no
longer depends on; decks saved from a map, their regeneration from the documents and their
listing and export beside the kept session pointer; a job queued with a pointer before the
upgrade; every wire form of the pointer on `/generate` and `/reusable`; retries under either
operation identity; results of an earlier prompt contract and results that cannot be compared
with the current one; and a document-based result found behind eight newer map-planned decks. It
also requires the two `passage_citations` contracts,
`passage_citations_survive_generation_storage_and_regeneration` and
`a_deck_made_before_passages_cites_them_once_a_slide_or_its_story_is_regenerated`. Sources that
still follow a saved map keep their two narrative contracts. With all current source markers
present, the three packages require 143 database cases: 92 Cloud-AI, 33 Presentation and 18 AI.

The exact ignored names are in
[`presentation_test_inventory.json`](../.github/scripts/presentation_test_inventory.json).
The database contracts cover:

- Cloud presentation sessions, viewer/write authorization, Admin role/session rechecks,
  source stamps/mapping, prompt activation, assessment/generation reuse, structural/imported maps,
  output validation, targeted regeneration, saved versions, export/download authorization,
  private-object lifetimes, retries, cancellation, usage reservation and accounting fences.
- Presentation persistence receipts, namespace/idempotency, leases/checkpoints, publication
  rollback, prompt/resource CAS, admission limits, cleanup/hard deletion, preparation caches,
  retained style/narrative dependencies, alias-index validity and bounded lock acquisition.
- Batched catalog/asset authorization, immutable context read bounds, saved-mention reuse misses,
  cross-member import identity and independent housekeeping progress during blocked workspace reads.
- AI configuration ordering/seed reconciliation, credential tombstones, embedding profile
  registry identity, cross-pool configuration serialization and atomic persistent rate limiting.

These are real PostgreSQL tests. Many Cloud contracts deliberately replace source, model, object
or Gateway boundaries with deterministic test dependencies; their names mentioning hosted usage
do not prove a running Billing or Gateway deployment.

Each job owns an empty `pgvector/pgvector:pg16` service at `127.0.0.1:5432/presentation_ci`.
`DATABASE_URL`, `APPFLOWY_PRESENTATION_TEST_DATABASE_URL` and `TEST_DATABASE_URL` explicitly target
it, with a create-database role. Readiness checks TCP, avoiding the temporary Unix-socket server
used during PostgreSQL initialization. SQLx and schema fixtures create their own test namespaces. No
application Compose stack or seeded/developer database is reused. `redis-server` is installed
for source-owned loopback fixtures. `ffmpeg`, `ffprobe` and `pdftoppm` are installed, version-checked
and supplied through explicit test executable variables before the two media bodies execute.

The `appflowy-ai` package owns a health-checked Redis 7 service on a loopback port. `TEST_REDIS_URL` points only to that service; its 128 MiB `noeviction` policy sits
inside a 256 MiB container limit. Setup verifies Redis responds before execution. Instruction
cases create unique PostgreSQL schemas and Redis key prefixes and clean up their own state.
The fallback setup step resolves the mapped port and exports the verified URL through `GITHUB_ENV`;
GitHub does not expose `job.services` in job-level environment expressions.

`require_tests` rejects missing required names or insufficient ordinary discovery. New ignored
tests fail until their prerequisite owner is reviewed. Every executed target must report exactly
the discovered number of passed tests and zero ignored cases; each supported ignored case runs
serially with `--exact --ignored` and must report exactly one pass. Ordinary selections explicitly
exclude ignored cases and verify the resulting inventory before execution.

## Owning acceptance lane

`tests/presentation_acceptance.rs` is excluded from the generic standalone loop and default root
archive execution. Explicit archive execution without an ignored selection is rejected. The coverage
checker recognizes Actix test attributes and requires `OWNED_TEST_TARGETS: presentation_acceptance`
in the dedicated lane; the standalone wildcard is insufficient.

The lane resolves its reviewed `AppFlowy-IO/AppFlowy-Cloud-Service` pin after checking out the
exact Cloud source and CI tools, and before checking out Service or constructing its cache key.
`presentation_gateway_protocol.py` recognizes Cloud's explicit
`PRESENTATION_CLOUD_BRIDGE_ADDRESS` rendezvous in the source-owned Gateway contract runner:

| Cloud bridge protocol | Default Service commit |
| --- | --- |
| Legacy signed accounting callback | `44bcd0f16baa75d95d8d4c2ea873cd246498738a` |
| Gateway ingress → standalone Cloud | `c1e15d6698dbfa604e24453114f923cd1fbe955f` (merged Service #60) |

This keeps older Cloud sources on their matching fixture while ingress-capable sources receive the
new routing and accounting fixture. Both defaults are published immutable commits. Optional
repository variables retain explicit override semantics:

- `PRESENTATION_SERVICE_REPOSITORY`: the private repository containing
  `appflowy-cloud-billing/` and `appflowy-cloud-gateway/`.
- `PRESENTATION_SERVICE_SHA`: a nonempty reviewed immutable 40-character commit overrides the
  selected default; an unset/empty value uses the source-compatible default. The caller remains
  responsible for choosing a compatible custom revision. `ADMIN_GITHUB_TOKEN` must read it.

An empty or invalid resolved pin, a mismatched checkout, missing migrations/bridge, an ignored-name mismatch,
failed readiness, or a zero-test execution fails this job. The job does not infer a developer's
Service checkout or silently skip acceptance. Sources older than the entire presentation suite
are explicitly inapplicable; partial source suites fail capability detection.

The runner installs SQLx CLI 0.8.6, Docker-accessible fixture dependencies and media tools. It runs:

1. `script/test_presentation_acceptance.py --profile ci --service-root <pinned checkout>`.
   The source-owned runner starts private PostgreSQL 16, GoTrue, Redis, MinIO and the actual hosted
   Cloud executable on random ports, applies history-aware Cloud and actual Service-owner
   migrations, and cleans up only owned resources. Three exact test bodies are required:
   `native_folder_view_sources_reject_private_and_trashed_ancestry_without_collab_rows`,
   `production_sources_reauthorize_and_private_objects_use_real_s3`, and
   `web_research::web_search_toggle_preparation_cache_and_failure_contract`. These cover actual
   native ACL/trash/ancestry, source/cache revisions, database views, private S3, and the local
   deterministic research-provider HTTP contract.
2. `selected_pages_and_captured_mentions_share_bounded_current_folder_checks` runs separately with
   `--exact --ignored` on this acceptance lane's explicit PostgreSQL 16 service. Its SQLx fixture
   creates an empty database and applies full Cloud history, then verifies bounded current Folder
   checks over 100 pages and immediate trash/mention revocation. It must report exactly one pass.
3. `script/test_presentation_gateway_contract.py` with separately built default-feature
   Cloud-AI and Gateway test binaries. Cloud uses its custom `ci` profile; Gateway uses Cargo's
   built-in `test` profile and the `--bin appflowy-cloud-gateway` target: Service's bridge and
   production HTTP router belong to `main.rs`, and its library does not expose those tests.
   No profile or manifest is injected into the Service checkout.
   It requires both ignored bridge names, owns its Redis and SQLx database, and checks the matching
   source-owned protocol: legacy hosted callbacks or Gateway ingress → standalone Cloud with
   durable job reconciliation. The source runner must complete, its Cloud test must report one
   pass, and its completion marker must match that source protocol. A marker from the other
   protocol cannot satisfy the gate.

The selected Service revision supplies its actual migration/bridge files. The local CI regression
builds and executes a real Gateway-shaped binary fixture in both protocol modes, and validates
pin selection, explicit overrides, workflow ordering and completion markers. These script checks
are separate from private checkout permissions and full-stack runtime acceptance in remote CI.
Checkouts deliberately do not persist credentials. The native acceptance command separately
supplies the same read token to Cargo's Git subprocesses through process-local Git configuration,
scoped to HTTPS repositories under `github.com/AppFlowy-IO/`. No token is written to Git config
or a credential file; its Basic-auth encoding is masked before child execution. A missing token
fails before compilation. This fixes the private `app-error` fetch failure in run `41077087642`;
successful checkout alone did not authenticate Cargo's transitive Git fetches.
A failed prerequisite fails the job instead of skipping it. Even a successful bridge plus migrated
full-stack fixture would not establish live Billing/Stripe webhook or production entitlement
coverage. Real provider quality, the paid official-image test, Office/Web pixel parity, deployment
builds, and the complete field/row/media matrix remain outside these additions.

## Local checks

On 2026-10-30, the source-owned native acceptance runner passed all three exact cases using freshly
built hosted Cloud binaries and an owned PostgreSQL 16/GoTrue/Redis/MinIO stack with actual Cloud and
Service migrations. The 70 selected Cloud PostgreSQL cases passed, including two corrected failures;
15 accounting cases passed again after the final stored-reservation compatibility change. The
published Service pin does not by itself prove its Gateway bridge: that bridge and the complete
remote lane remain unrun in this review. The 19 focused runner tests, 10 coverage-checker tests and
actionlint passed locally.

```sh
python3 -B -m unittest discover -s .github/scripts -p 'test_presentation_ci.py'
python3 -B -m unittest discover -s scripts -p 'test_check_test_module_coverage.py'
python3 -B -m unittest discover -s .github/scripts
```

The focused suite uses a small real Cargo workspace to prove default features, integration target
discovery, package working directories and ignored body execution. It needs Rust and a C compiler.
The existing full binary-archive fixture assumes a Linux runtime and currently fails on macOS's
canonical temporary path before the archive tests start; report that separately from the new
checks. No Cloud Rust suite, Service fixture, remote CI run or deployment is certified by the
local Python/structural checks.

## Real self-host commercial contracts

The commercial workflow runs `commercial_test::presentation_test::` against its running
Cloud and AI Docker images, each built with its own `self-host-af` feature. The test binary's
`commercial-ci` feature does not choose server
policy: each case first checks `/api/server-info` reports a self-hosted deployment.

The shared commercial Cloud test image also enables `ci-test` for the SCIM realtime completion
audit. It retains `self-host-af`, `commercial-ci` and `test-mailer`; the other service images keep
their existing features. This instrumentation does not select deployment policy or bypass licensing
or authorization. The existing `/ws/debug/realtime-io-audit` endpoint requires authentication,
workspace access and the test-debug runtime flag already enabled in the CI Compose fixture.
SCIM tests use it to wait for submitted writes to finish before checking that rejected writes
left the stream and content unchanged. A missing socket response alone is not evidence of rejection.

The dedicated runner requires all four named cases to be discovered and executed, rejects ignored
bodies and zero-pass summaries, and excludes this module from the later generic commercial run.
Captured Cargo stdout is printed before its exit status is checked, so a failing command retains
its case results and summary. Stderr remains visible, and a nonzero exit still fails the lane.
Sources predating the follow-up remain supported; removing the suite from a source with the
follow-up production marker fails.

These real HTTP cases cover unmetered status, all map directions/connectors and reopening,
unchanged structural-map reuse, two separate 13-slide deck imports, repeated native exports,
54 MiB template uploads, company-style review/reopening, missing presentation-admin routes,
ordinary authentication/workspace authorization, and absence of hosted usage receipts.

The AI case requires `APPFLOWY_PRESENTATION_COMMERCIAL_OWNED_FIXTURE=1` and an initially
unlicensed installation. It verifies AI preparation and private execution reject that license,
installs the existing signed Team test entitlement without deleting users, and removes it after
the test. It generates Custom 13 and 4-slide decks plus an AI map using the configured provider,
reuses unchanged results, and exports twice while hosted ledger accounts are exhausted.
Publication must retain the self-host reservation policy and leave hosted accounts unchanged.
Three non-inference cases can also run independently on public self-host images. Technical
parser/queue limits and the installation-wide AI license are retained. Provider credentials and
fresh Billing/Gateway schema are required for the complete commercial lane.
