#!/usr/bin/env python3
"""Cancel merged-PR validation and private builds owned by its public requesters."""

import argparse
from functools import cache
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlencode


CI_REPO = "AppFlowy-IO/AppFlowy-CI"
CLIENT_REPO = "AppFlowy-IO/AppFlowy-Premium"
CLOUD_REPO = "AppFlowy-IO/AppFlowy-Cloud-Premium"
WEB_REPO = "AppFlowy-IO/AppFlowy-Web"
WEB_INTEROP_WORKFLOW = "playwright-test.yml"
ACTIVE = ("queued", "in_progress", "pending", "waiting", "requested")
CANCELLED = {"cancelled", "timed_out"}
# This is the only public workflow that requests laptop image builds.
INTEGRATION_WORKFLOW = "cloud_integration_ci.yaml"
MANIFEST_JOB = "Wait for the private dependency manifest"
MANIFEST_CLEANUP_JOB = "Stop CI after a failed dependency manifest"
FATAL_MANIFEST = ("failure", "timed_out")
# These coordinators publish results and clean up. Source-native test runs are
# identified by GitHub's PR association and SHA, independently of their filename.
SOURCE_COORDINATORS = {"trigger_public_ci.yml", "test-execution-audit-dispatch.yml", "cancel_public_ci.yml"}
SOURCE_WORKFLOWS = {
    CLIENT_REPO: {
        "flutter_ci.yaml", "rust_ci.yaml", "ios_ci.yaml", "mobile_ci.yml",
        "rust_coverage.yml", "webhook_receiver.yaml",
    },
    CLOUD_REPO: {
        "cloud_backend_ci.yaml", "cloud_frontend_ci.yaml", "cloud_e2e_ci.yaml",
        "cloud_docker_ci.yaml", "cloud_rustlint_ci.yaml", INTEGRATION_WORKFLOW,
        "cloud_commercial_integration_ci.yaml", "webhook_receiver.yaml",
        "cloud_test_execution_audit.yaml",
    },
}
IDENTITY = re.compile(
    r"^\[ci(?:-v2)? source=(AppFlowy-IO/[A-Za-z-]+) pr=(none|[1-9][0-9]*) "
    r"parent=(none|[1-9][0-9]*-[1-9][0-9]*)\] "
)
# The PR suffix is display-only. Keep it optional so cleanup can still identify
# image runs dispatched by older AppFlowy-CI revisions.
HOSTED_REQUEST_SUFFIX = (
    r"([1-9][0-9]*)-([1-9][0-9]*) \([a-f0-9]{40}\)"
    r"(?: \[PR #[1-9][0-9]*\])?"
)
IMAGE_REQUEST = re.compile("CI images " + HOSTED_REQUEST_SUFFIX)
MEMBER_REQUEST = re.compile("CI member tests " + HOSTED_REQUEST_SUFFIX)
CONTRACT_WORKFLOW_PATH = ".github/workflows/native_contract_self_hosted.yml"
CONTRACT_REQUEST = re.compile(
    r"Native contract (?:cache |all |presentation |permission (?:[1-9][0-9]*/[1-9][0-9]*)?)"
    r" · [a-f0-9]{40} · ([1-9][0-9]*)-([1-9][0-9]*)"
)
# Commercial builds use brackets so that MCP's source-commit search sees only hosted images.
COMMERCIAL_IMAGE_REQUEST = re.compile(
    r"CI images ([1-9][0-9]*)-([1-9][0-9]*) \[[a-f0-9]{40}\]"
    r"(?: \[PR #[1-9][0-9]*\])?"
)
# #42 dispatchers check out default-branch scripts, including on retries. Retain
# their read-only lookup interface without enrolling these workflows in cleanup.
CHILD_WORKFLOWS = {
    "flutter": "flutter_ci.yaml", "rust": "rust_ci.yaml", "mobile": "mobile_ci.yml",
    "ios": "ios_ci.yaml", "rust_coverage": "rust_coverage.yml",
    "docker": "docker_ci.yml", "commit_lint": "commit_lint.yml",
    "backend": "cloud_backend_ci.yaml", "frontend": "cloud_frontend_ci.yaml",
    "e2e": "cloud_e2e_ci.yaml", "cloud_docker": "cloud_docker_ci.yaml",
    "rustlint": "cloud_rustlint_ci.yaml", "integration": "cloud_integration_ci.yaml",
    "commercial": "cloud_commercial_integration_ci.yaml",
}


class ApiError(RuntimeError):
    pass


def api(method, path):
    env = os.environ.copy()
    web_token = env.pop("WEB_ACTIONS_TOKEN", "")
    if path.startswith(f"repos/{WEB_REPO}/"):
        if not web_token:
            raise ApiError("Web interop cleanup requires WEB_ACTIONS_TOKEN")
        env["GH_TOKEN"] = web_token
    result = subprocess.run(
        ["gh", "api", "--method", method, path], text=True, env=env,
        capture_output=True, timeout=30,
    )
    if result.returncode:
        raise ApiError(f"GitHub API {method} {path} failed: {result.stderr.strip()}")
    return json.loads(result.stdout) if result.stdout.strip() else None


def identity(run):
    workflow = Path(run["path"]).name
    match = IDENTITY.match(run.get("display_title", ""))
    if not match or run["event"] not in {"repository_dispatch", "workflow_dispatch"}:
        return None
    source, pr, parent = match.groups()
    if run["display_title"].startswith("[ci-v2 "):
        if workflow not in SOURCE_WORKFLOWS.get(source, set()):
            return None
    else:
        if source != CLOUD_REPO or workflow != INTEGRATION_WORKFLOW:
            return None
        # Old dispatch titles included PR numbers for push events too. They can
        # identify image requesters, but cannot authorize merged-PR cleanup.
        pr = "none"
    return source, int(pr) if pr != "none" else None, (
        tuple(map(int, parent.split("-"))) if parent != "none" else None
    )


def native_pr_number(run, request=api, *, base_repo=CI_REPO):
    """Native PR ownership comes from GitHub's association, never the title."""
    if base_repo not in {CI_REPO, CLOUD_REPO, CLIENT_REPO}:
        raise ValueError("Unsupported native PR repository")
    associations = run.get("pull_requests")
    # PR-target lint runs use the default branch SHA, so only their explicit PR
    # association identifies an owner. Never cancel the draft cleanup notifier.
    if not isinstance(associations, list):
        return None
    if run.get("event") != "pull_request" and not (
        base_repo == CLIENT_REPO and run.get("event") == "pull_request_target"
        and run.get("path") == ".github/workflows/ninja_i18n.yml" and associations
    ):
        return None
    if not associations:
        association = native_commit_association(run, request, base_repo=base_repo)
        if association is None:
            return None
        associations = [association]
    # An ambiguous association must not cancel a run still serving another PR.
    if len(associations) != 1 or not isinstance(associations[0], dict):
        return None
    association = associations[0]
    number = association.get("number")
    base = association.get("base")
    if type(number) is not int or number <= 0 or not isinstance(base, dict):
        return None
    repo = base.get("repo")
    repo_url = f"https://api.github.com/repos/{base_repo}"
    if not isinstance(repo, dict) or repo.get("url") != repo_url:
        return None
    if association.get("url") != f"{repo_url}/pulls/{number}":
        return None
    return number


def native_commit_association(run, request, *, base_repo):
    # GitHub can clear a native run's PR association after merge. Resolve only
    # its exact current PR head; branch names or ancestor commits are ambiguous.
    sha = run.get("head_sha")
    branch = run.get("head_branch")
    head_repo = run.get("head_repository")
    if not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{40}", sha):
        return None
    if not isinstance(branch, str) or not branch or not isinstance(head_repo, dict):
        return None
    repository = head_repo.get("full_name")
    if not isinstance(repository, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        return None
    if (
        head_repo.get("url") != f"https://api.github.com/repos/{repository}"
        or type(head_repo.get("id")) is not int or head_repo["id"] <= 0
    ):
        return None
    # Two results already prove ambiguity; never select a merged PR while
    # another PR shares this commit, or paginate to search for a preferred match.
    candidates = request("GET", f"repos/{base_repo}/commits/{sha}/pulls?per_page=2")
    if not isinstance(candidates, list) or len(candidates) != 1 or not isinstance(candidates[0], dict):
        return None
    candidate = candidates[0]
    head = candidate.get("head")
    if not isinstance(head, dict) or head.get("sha") != sha or head.get("ref") != branch:
        return None
    repo = head.get("repo")
    if not isinstance(repo, dict) or any(
        repo.get(key) != head_repo[key] for key in ("id", "url", "full_name")
    ):
        return None
    return candidate


def pr_is_merged(source, number, request=api):
    if source not in {CI_REPO, *SOURCE_WORKFLOWS} or type(number) is not int or number <= 0:
        raise ValueError("Expected a supported source repository and a positive PR number")
    return is_merged(request("GET", f"repos/{source}/pulls/{number}"))


def is_merged(pr):
    merged_at = pr.get("merged_at")
    return pr.get("state") == "closed" and (
        pr.get("merged") is True or isinstance(merged_at, str) and bool(merged_at)
    )


def is_open_draft(pr):
    return pr.get("state") == "open" and pr.get("draft") is True


def desktop_interop_pr(run, request):
    # Desktop passes its run ID and attempt as the Web workflow's correlation_id.
    # Manual Desktop runs, push runs and ordinary Web tests have no source PR.
    if (run.get("event") != "workflow_dispatch" or run.get("head_branch") != "main"
            or run.get("path") != f".github/workflows/{WEB_INTEROP_WORKFLOW}"):
        return None
    match = re.fullmatch(r"desktop-template-([1-9][0-9]*)-([1-9][0-9]*)", run.get("display_title", ""))
    if not match:
        return None
    run_id, attempt = map(int, match.groups())
    parent = request("GET", f"repos/{CLIENT_REPO}/actions/runs/{run_id}/attempts/{attempt}")
    if ((parent.get("id"), parent.get("run_attempt")) != (run_id, attempt)
            or parent.get("path") != ".github/workflows/desktop_template_interop.yml"):
        return None
    return native_pr_number(parent, request, base_repo=CLIENT_REPO)


def cloud_integration(run):
    info = identity(run)
    if info and info[0] == CLOUD_REPO and Path(run["path"]).name == INTEGRATION_WORKFLOW:
        return info
    return None


def validation_sha(run):
    """Return the receiver's pinned Cloud PR revision for an opted-in public child."""
    title = run.get("display_title", "")
    if (run.get("event") != "repository_dispatch" or run.get("head_branch") != "main"
            or not title.startswith("[ci-v2 ") or not run.get("path")):
        return None
    info = identity(run)
    if not info or info[0] != CLOUD_REPO or not info[1] or not info[2]:
        return None
    tag = re.match(r"\[validation=([0-9a-f]{40})\] ", title[IDENTITY.match(title).end():])
    return tag[1] if tag else None


def same_validation_attempt(expected, current):
    return all(current.get(key) == expected.get(key) for key in
               ("id", "run_attempt", "path", "event", "head_branch", "head_sha", "display_title"))


def manifest_gate_state(run, request=api):
    """Return a terminal manifest outcome from the opted-in, current public attempt."""
    if not validation_sha(run) or not cloud_integration(run):
        return None
    route = f"repos/{CI_REPO}/actions/runs/{run['id']}"
    jobs = []
    page = 1
    while True:
        batch = request("GET", f"{route}/attempts/{run['run_attempt']}/jobs?per_page=100&page={page}")["jobs"]
        jobs.extend(job for job in batch if job.get("name") in (MANIFEST_JOB, MANIFEST_CLEANUP_JOB)
                    and (job.get("run_id"), job.get("run_attempt")) == (run["id"], run["run_attempt"]))
        if len(batch) < 100:
            break
        page += 1
    manifests = [job for job in jobs if job["name"] == MANIFEST_JOB]
    cleanup_jobs = [job for job in jobs if job["name"] == MANIFEST_CLEANUP_JOB]
    if len(manifests) != 1 or len(cleanup_jobs) != 1 or manifests[0].get("status") != "completed":
        return None
    outcome = manifests[0].get("conclusion")
    if (outcome not in ("success", *FATAL_MANIFEST)
            or (outcome in FATAL_MANIFEST and cleanup_jobs[0].get("conclusion") == "skipped")):
        return None
    return outcome if same_validation_attempt(run, request("GET", route)) else None


def failed_manifest(run, request=api):
    return manifest_gate_state(run, request) in FATAL_MANIFEST


def active_runs(repo, request, *, workflow=None):
    seen = set()
    route = f"repos/{repo}/actions"
    if workflow:
        route += f"/workflows/{workflow}"
    for status in ACTIVE:
        page = 1
        while True:
            runs = request(
                "GET", f"{route}/runs?status={status}&per_page=100&page={page}",
            )["workflow_runs"]
            for run in runs:
                if run["status"] != "completed" and run["id"] not in seen:
                    seen.add(run["id"])
                    yield run
            if len(runs) < 100:
                break
            page += 1


def dispatched_since(started, request):
    page = 1
    while True:
        query = urlencode({
            "event": "repository_dispatch", "created": f">={started}",
            "per_page": 100, "page": page,
        })
        runs = request("GET", f"repos/{CI_REPO}/actions/runs?{query}")["workflow_runs"]
        yield from runs
        if len(runs) < 100:
            return
        page += 1


def find_children(names, parent, request=api, wait=time.sleep, now=time.monotonic):
    """Serve old dispatchers; only integration still requires parent metadata."""
    expected = {CHILD_WORKFLOWS[name]: name for name in names}
    started = request(
        "GET", f"repos/{CI_REPO}/actions/runs/{parent[0]}/attempts/{parent[1]}",
    )["run_started_at"]
    deadline = now() + 180
    while True:
        found = {}
        restored = {}
        for run in dispatched_since(started, request):
            workflow = Path(run["path"]).name
            name = expected.get(workflow)
            if not name:
                continue
            match = IDENTITY.match(run.get("display_title", ""))
            if match and match[3] == f"{parent[0]}-{parent[1]}":
                if name in found and found[name] != run["id"]:
                    raise RuntimeError(f"Multiple {name} runs for parent attempt {parent}")
                found[name] = run["id"]
            elif workflow != INTEGRATION_WORKFLOW and (not match or match[3] == "none"):
                # Non-integration workflows no longer forward a parent.
                # Preserve old callers' newest-run lookup with v2 titles too.
                restored.setdefault(name, run["id"])
        found = restored | found
        if len(found) == len(expected):
            return found
        if now() >= deadline:
            raise TimeoutError(f"Child workflows not found: {sorted(set(names) - found.keys())}")
        wait(5)


def private_requester(run):
    """Return the expected public workflow and immutable requester ID/attempt."""
    if run.get("event") != "workflow_dispatch":
        return None
    title = run.get("display_title") or ""
    path = run.get("path")
    workflow = INTEGRATION_WORKFLOW
    if path == ".github/workflows/build_ci_member_tests.yml":
        match = MEMBER_REQUEST.fullmatch(title)
    elif path == CONTRACT_WORKFLOW_PATH and run.get("head_branch") == "main":
        match = CONTRACT_REQUEST.fullmatch(title)
    elif path == ".github/workflows/build_ci_images_self_hosted.yml":
        match = COMMERCIAL_IMAGE_REQUEST.fullmatch(title)
        if match:
            workflow = CHILD_WORKFLOWS["commercial"]
        else:
            match = IMAGE_REQUEST.fullmatch(title)
    else:
        return None
    if match:
        return workflow, tuple(map(int, match.groups()))
    return None


def private_validation_child(run, owner):
    """Match the original private dispatch for this exact public workflow, source and attempt."""
    return (run.get("run_attempt") == 1 and run.get("head_branch") == "main"
            and private_requester(run) == (Path(owner["path"]).name, (owner["id"], owner["run_attempt"]))
            and re.findall(r"\b[0-9a-f]{40}\b", run["display_title"]) == [validation_sha(owner)])


def native_manifest_check(run, owner, request):
    sha = validation_sha(owner)
    # A native check does not carry a receiver attempt. A later dispatch/retry of
    # the public pipeline cannot claim a first-attempt source check.
    if (not sha or owner["run_attempt"] != 1 or identity(owner)[2][1] != 1
            or run.get("event") != "pull_request" or run.get("run_attempt") != 1
            or run.get("head_sha") != sha or not run.get("path", "").startswith(".github/workflows/")
            or Path(run["path"]).name in SOURCE_COORDINATORS
            or not run.get("created_at") or run["created_at"] > owner["created_at"]
            or len(run.get("pull_requests") or []) != 1):
        return False
    pr = identity(owner)[1]
    return native_pr_number(run, request, base_repo=CLOUD_REPO) == pr


def commercial_owner(run, load_owner):
    """Resolve only a first-attempt commercial private producer to its exact public dispatch."""
    parent = private_requester(run)
    if (not parent or parent[0] != CHILD_WORKFLOWS["commercial"] or parent[1][1] != 1
            or run.get("run_attempt") != 1 or run.get("head_branch") != "main"):
        return None
    public = load_owner(*parent[1])
    if (validation_sha(public) and public.get("path") == ".github/workflows/cloud_commercial_integration_ci.yaml"
            and (public.get("id"), public.get("run_attempt")) == parent[1]
            and private_validation_child(run, public)):
        return public
    return None


def commercial_sibling(gate, commercial):
    return (commercial is not None and gate["run_attempt"] == 1
            and validation_sha(gate) == validation_sha(commercial) and identity(gate) == identity(commercial))


def native_validation_starts(request):
    """Cache API evidence for the main push and the sole native dispatch of a PR revision."""
    @cache
    def original_run(repo, workflow, event, sha):
        query = {"event": event, "head_sha": sha, "per_page": 2}
        if event == "push":
            query["branch"] = "main"
        path = f"repos/{repo}/actions/workflows/{workflow}/runs?{urlencode(query)}"
        try:
            result = request("GET", path)
        except (ApiError, subprocess.TimeoutExpired) as error:
            print(f"Skipping native cleanup: cannot verify {workflow} history: {error}", flush=True)
            return None
        runs = result.get("workflow_runs", [])
        if result.get("total_count") != 1 or len(runs) != 1:
            return None
        run = runs[0]
        if (run.get("event") != event or run.get("head_sha") != sha
                or run.get("path") != f".github/workflows/{workflow}"
                or (run.get("repository") or {}).get("full_name") != repo
                or (run.get("head_repository") or {}).get("full_name") != repo
                or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", run.get("created_at") or "")):
            return None
        return run

    def matches(owner, receiver, target):
        ci_sha = receiver.get("head_sha")
        if not re.fullmatch(r"[0-9a-f]{40}", ci_sha or "") or ci_sha != owner.get("head_sha"):
            return False
        rollout = original_run(CI_REPO, "cancel_obsolete_ci.yaml", "push", ci_sha)
        if not rollout or rollout.get("head_branch") != "main" or target["created_at"] <= rollout["created_at"]:
            return False
        # A repeated PR event or manually retried dispatcher cannot prove which
        # native cohort belongs to this receiver. Explicitly tagged children can.
        trigger = original_run(CLOUD_REPO, "trigger_public_ci.yml", "pull_request", validation_sha(owner))
        return bool(trigger and trigger.get("run_attempt") == 1 and len(trigger.get("pull_requests") or []) == 1
                    and native_pr_number(trigger, request, base_repo=CLOUD_REPO) == identity(owner)[1]
                    and rollout["created_at"] < trigger["created_at"] <= receiver.get("created_at", ""))

    return matches


def cancel_manifest_target(run, owner, request, *, apply, native_start=None, gate=None, reason="dependency manifest failed"):
    """Re-read the actual target, public attempt and (for native checks) open source PR before POST."""
    def eligible(target):
        return (native_manifest_check(target, owner, request) if native_start
                else private_validation_child(target, owner))

    if run.get("status") not in ACTIVE or not eligible(run):
        return False
    private_path = f"repos/{CLOUD_REPO}/actions/runs/{run['id']}"
    if apply:
        current = request("GET", private_path)
        if (not same_validation_attempt(run, current) or current.get("status") not in ACTIVE
                or not eligible(current)):
            return False
    if native_start:
        number = identity(owner)[1]
        pr = request("GET", f"repos/{CLOUD_REPO}/pulls/{number}")
        if pr.get("state") != "open" or (pr.get("head") or {}).get("sha") != validation_sha(owner):
            return False
    if native_start or gate:
        number = identity(owner)[1]
        receiver_id, receiver_attempt = identity(owner)[2]
        receiver = request("GET", f"repos/{CI_REPO}/actions/runs/{receiver_id}")
        if ((receiver.get("id"), receiver.get("run_attempt")) != (receiver_id, receiver_attempt)
                or receiver.get("event") != "repository_dispatch" or receiver.get("head_branch") != "main"
                or receiver.get("path") != ".github/workflows/webhook_receiver.yaml"
                or identity(receiver) != (CLOUD_REPO, number, None)):
            return False
        if native_start and not native_start(owner, receiver, run):
            return False
    if apply:
        current_owner = request("GET", f"repos/{CI_REPO}/actions/runs/{owner['id']}")
        if not same_validation_attempt(owner, current_owner):
            return False
        if gate and not same_validation_attempt(gate, request("GET", f"repos/{CI_REPO}/actions/runs/{gate['id']}")):
            return False
        try:
            request("POST", private_path + "/cancel")
        except ApiError:
            if request("GET", private_path).get("status") == "completed":
                return False
            raise
    lineage = gate or owner
    print(f"{'Cancel' if apply else 'Would cancel'} {CLOUD_REPO} run {run['id']}: "
          f"{reason} in public attempt {lineage['id']}-{lineage['run_attempt']}", flush=True)
    return True


def public_manifest_peers(owner, request, **options):
    from manifest_peers import cancel_public_peers
    return cancel_public_peers(owner, request, **options)


def stop_failed_manifest(run_id, attempt, source_sha, request=api, *, apply=False, peers=public_manifest_peers):
    """Clean up exactly this integration attempt, including its still-active source checks."""
    path = f"repos/{CI_REPO}/actions/runs/{run_id}/attempts/{attempt}"
    owner = request("GET", path)
    if (not re.fullmatch(r"[0-9a-f]{40}", source_sha or "")
            or (owner.get("id"), owner.get("run_attempt")) != (run_id, attempt)
            or validation_sha(owner) != source_sha or not failed_manifest(owner, request)):
        raise ValueError("The current opted-in Cloud integration attempt has no verified manifest failure")
    planned = []
    errors = []
    try:
        planned.extend(peers(owner, request, apply=apply))
    except (ApiError, subprocess.TimeoutExpired) as error:
        errors.append(str(error))
    # This job usually runs before the image builder leaves the queue. The periodic
    # sweeper covers children that GitHub makes visible after this pass.
    @cache
    def load_owner(public_id, public_attempt):
        return request("GET", f"repos/{CI_REPO}/actions/runs/{public_id}/attempts/{public_attempt}")

    native_start = native_validation_starts(request)
    for run in active_runs(CLOUD_REPO, request):
        try:
            if source_sha in (run.get("display_title") or ""):
                commercial = commercial_owner(run, load_owner)
                if commercial_sibling(owner, commercial):
                    if cancel_manifest_target(run, commercial, request, apply=apply, gate=owner):
                        planned.append((CLOUD_REPO, run["id"]))
                    continue
            origin = native_start if run.get("event") == "pull_request" else None
            if cancel_manifest_target(run, owner, request, apply=apply, native_start=origin):
                planned.append((CLOUD_REPO, run["id"]))
        except (ApiError, subprocess.TimeoutExpired) as error:
            errors.append(str(error))
    if errors:
        raise RuntimeError("\n".join(errors))
    return planned


def terminal_integrations_since(start, request):
    path = f"repos/{CI_REPO}/actions/workflows/{INTEGRATION_WORKFLOW}/runs"
    # GitHub accepts one conclusion per search; this avoids paging through successful runs.
    for outcome in FATAL_MANIFEST:
        query = urlencode({"event": "repository_dispatch", "status": outcome, "created": f">={start}", "per_page": 100})
        for page in range(1, 11):  # Filtered workflow-run searches return at most 1,000 rows.
            runs = request("GET", f"{path}?{query}&page={page}")["workflow_runs"]
            yield from (run for run in runs if run.get("status") == "completed" and run.get("conclusion") == outcome)
            if len(runs) < 100:
                break


def cleanup(request=api, *, apply=False, peers=public_manifest_peers, desktop_drafts=False):
    """Read trusted API identities; missing legacy dispatch metadata is never guessed."""
    from manifest_peers import PEERS

    native_start = native_validation_starts(request)
    cancelled = set()
    planned = []
    errors = []

    @cache
    def merged(source, number):
        return pr_is_merged(source, number, request)

    @cache
    def parent_run(run_id, attempt):
        return request(
            "GET", f"repos/{CI_REPO}/actions/runs/{run_id}/attempts/{attempt}",
        )

    def parent_cancelled(parent):
        return parent["status"] == "completed" and parent["conclusion"] in CANCELLED

    @cache
    def manifest_failure(parent):
        return failed_manifest(parent_run(*parent), request)

    def cancel(repo, run, reason, *, native_pr=None, draft_pr=None):
        if apply:
            current = request("GET", f"repos/{repo}/actions/runs/{run['id']}")
            # The cancellation endpoint targets the current attempt, so recheck
            # immediately before writing if the run was retried during this scan.
            if current["status"] == "completed" or current["run_attempt"] != run["run_attempt"]:
                return
            if native_pr is None and any(
                current.get(key) != run.get(key)
                for key in ("path", "event", "display_title", "head_branch")
            ):
                return
            if native_pr is not None and run.get("pull_requests") == [] and any(
                current.get(key) != run.get(key)
                for key in ("head_sha", "head_branch", "head_repository")
            ):
                return
            if native_pr is not None and native_pr_number(current, request, base_repo=repo) != native_pr:
                return
            # Draft status can change back to ready while queued runs are being listed.
            if draft_pr is not None and not is_open_draft(request("GET", f"repos/{CLIENT_REPO}/pulls/{draft_pr}")):
                return
        print(f"{'Cancel' if apply else 'Would cancel'} {repo} run {run['id']}: {reason}", flush=True)
        if apply:
            try:
                request("POST", f"repos/{repo}/actions/runs/{run['id']}/cancel")
            except ApiError:
                # Finishing between the list and cancellation is harmless. Other
                # failures must stay visible, and must not stop unrelated cleanup.
                current = request("GET", f"repos/{repo}/actions/runs/{run['id']}")
                if current["status"] != "completed":
                    raise
                return
        planned.append((repo, run["id"]))
        # Native and other source workflows cannot authorize private image or
        # integration-child cancellations by appearing in the lineage set.
        if repo == CI_REPO and cloud_integration(run):
            cancelled.add((run["id"], run["run_attempt"]))

    def cancel_native(repo, run):
        number = native_pr_number(run, request, base_repo=repo)
        if number is None or not merged(repo, number):
            return False
        cancel(repo, run, f"{repo} PR #{number} is merged", native_pr=number)
        return True

    @cache
    def desktop_draft(number):
        return is_open_draft(request("GET", f"repos/{CLIENT_REPO}/pulls/{number}"))

    def cancel_draft(repo, run, number):
        if not number or not desktop_draft(number):
            return False
        cancel(repo, run, f"{CLIENT_REPO} PR #{number} is a draft",
               native_pr=number if repo == CLIENT_REPO else None, draft_pr=number)
        return True

    if desktop_drafts:
        # A cancelled Desktop dispatcher can leave a queued Web child.
        for repo in (CLIENT_REPO, WEB_REPO):
            try:
                workflow = WEB_INTEROP_WORKFLOW if repo == WEB_REPO else None
                for run in active_runs(repo, request, workflow=workflow):
                    try:
                        number = (desktop_interop_pr(run, request) if repo == WEB_REPO
                                  else native_pr_number(run, request, base_repo=CLIENT_REPO))
                        cancel_draft(repo, run, number)
                    except (ApiError, subprocess.TimeoutExpired) as error:
                        errors.append(str(error))
            except (ApiError, subprocess.TimeoutExpired) as error:
                errors.append(str(error))
        if errors:
            raise RuntimeError("\n".join(errors))
        return planned

    runs = list(active_runs(CI_REPO, request))
    for run in runs:
        try:
            if cancel_native(CI_REPO, run):
                continue
            info = identity(run)
            # Desktop owns its run lifecycle. Never query private Desktop PRs here.
            if info and info[0] == CLIENT_REPO:
                continue
            if info and info[1] and merged(info[0], info[1]):
                cancel(CI_REPO, run, f"{info[0]} PR #{info[1]} is merged")
        except (ApiError, subprocess.TimeoutExpired) as error:
            errors.append(str(error))

    for run in runs:
        if (run["id"], run["run_attempt"]) in cancelled:
            continue
        try:
            info = cloud_integration(run)
            if info and info[2] and (
                info[2] in cancelled or parent_cancelled(parent_run(*info[2]))
            ):
                cancel(CI_REPO, run, f"parent attempt {info[2][0]}-{info[2][1]} was cancelled")
        except (ApiError, subprocess.TimeoutExpired) as error:
            errors.append(str(error))

    private_runs = list(active_runs(CLOUD_REPO, request))
    for run in private_runs:
        try:
            if cancel_native(CLOUD_REPO, run):
                continue
            owner = private_requester(run)
            if not owner:
                continue
            workflow, parent = owner
            reason = f"requesting CI attempt {parent[0]}-{parent[1]}"
            contract = run["path"] == CONTRACT_WORKFLOW_PATH
            if not contract and workflow == INTEGRATION_WORKFLOW and parent in cancelled:
                cancel(CLOUD_REPO, run, reason + " was cancelled")
                continue

            # The requester may have finished before the PR merged. Its own source
            # identity determines ownership; a post-merge run can use the same SHA.
            requester = parent_run(*parent)
            if ((requester.get("id"), requester.get("run_attempt")) != parent
                    or requester.get("path") != f".github/workflows/{workflow}"
                    or requester.get("event") not in {"repository_dispatch", "workflow_dispatch"}):
                continue
            info = identity(requester)
            if info and info[0] == CLOUD_REPO and info[1] and merged(CLOUD_REPO, info[1]):
                cancel(CLOUD_REPO, run, reason + f" belongs to merged Cloud PR #{info[1]}")
            elif not contract and parent_cancelled(requester):
                # Preserve cancellation propagation for historical image/compiler requests.
                if validation_sha(requester):
                    if cancel_manifest_target(run, requester, request, apply=apply, reason="validation was cancelled"):
                        planned.append((CLOUD_REPO, run["id"]))
                else:
                    cancel(CLOUD_REPO, run, reason + " was cancelled")
            elif (workflow == INTEGRATION_WORKFLOW and requester.get("conclusion") in FATAL_MANIFEST
                  and private_validation_child(run, requester) and manifest_failure(parent)):
                if cancel_manifest_target(run, requester, request, apply=apply):
                    planned.append((CLOUD_REPO, run["id"]))
        except (ApiError, subprocess.TimeoutExpired) as error:
            errors.append(str(error))
    # Native checks lack a dispatcher tag; a public sibling can also register after
    # the first cleanup. Look up *failed* integration attempts only, then require
    # the same gate and exact receiver/PR/SHA before reconciling late arrivals.
    native = [r for r in private_runs if (CLOUD_REPO, r["id"]) not in planned
              and r.get("event") == "pull_request" and r.get("run_attempt") == 1
              and r.get("created_at") and r.get("head_sha") and len(r.get("pull_requests") or []) == 1
              and Path(r["path"]).name not in SOURCE_COORDINATORS]
    peer_sources = {}
    commercial_builds = []
    try:
        for r in runs:
            sha = validation_sha(r)
            if sha and r["path"] in PEERS:
                number, parent = identity(r)[1:]
                receiver = parent_run(*parent)
                if receiver.get("run_started_at"):
                    peer_sources[number, parent, sha] = receiver["run_started_at"]
        for r in private_runs:
            if (CLOUD_REPO, r["id"]) not in planned:
                commercial = commercial_owner(r, parent_run)
                if commercial and commercial.get("created_at"):
                    commercial_builds.append((r, commercial))
        # The sibling commercial workflow may have started after integration.
        commercial_starts = [parent_run(*identity(c)[2]).get("run_started_at") for _, c in commercial_builds]
        starts = [r["created_at"] for r in native] + list(peer_sources.values()) + [s for s in commercial_starts if s]
        if starts:
            for owner in terminal_integrations_since(min(starts), request):
                sha = validation_sha(owner)
                if not sha or not cloud_integration(owner):
                    continue
                number, parent = identity(owner)[1:]
                has_peer = (number, parent, sha) in peer_sources
                candidates = [r for r in native if native_manifest_check(r, owner, request)]
                builds = [(r, c) for r, c in commercial_builds if commercial_sibling(owner, c)]
                if not (has_peer or candidates or builds) or not manifest_failure((owner["id"], owner["run_attempt"])):
                    continue
                if has_peer:
                    planned.extend(peers(owner, request, apply=apply, wait_for_dispatch=False))
                for run in candidates:
                    if cancel_manifest_target(run, owner, request, apply=apply, native_start=native_start):
                        planned.append((CLOUD_REPO, run["id"]))
                        native.remove(run)
                for run, commercial in builds:
                    if cancel_manifest_target(run, commercial, request, apply=apply, gate=owner):
                        planned.append((CLOUD_REPO, run["id"]))
                        commercial_builds.remove((run, commercial))
    except (ApiError, subprocess.TimeoutExpired) as error:
        errors.append(str(error))
    if errors:
        raise RuntimeError("\n".join(errors))
    print(f"{len(planned)} obsolete runs {'cancelled' if apply else 'identified'}.", flush=True)
    return planned


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--desktop-drafts", action="store_true", help="Only private Desktop drafts and their Web jobs")
    parser.add_argument("--apply", action="store_true", help="Cancel runs; default is a dry run")
    parser.add_argument("--check-pr", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--find-children", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--failed-manifest", nargs=2, type=int, metavar=("RUN_ID", "ATTEMPT"))
    parser.add_argument("--source-sha", help="Immutable Cloud PR revision for --failed-manifest")
    args = parser.parse_args()
    if args.check_pr:
        # The restored webhook has no PR gate. Keep queued #42 dispatchers
        # working without looking up unrelated repositories' PRs.
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            print("active=true", file=output)
    elif args.find_children:
        found = find_children(
            os.environ["WORKFLOWS"].split(","),
            (int(os.environ["GITHUB_RUN_ID"]), int(os.environ["GITHUB_RUN_ATTEMPT"])),
        )
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            for name, run_id in found.items():
                url = f"https://github.com/{CI_REPO}/actions/runs/{run_id}"
                print(f"{name}_run_url={url}", file=output)
                print(f"{name}: {url}")
    elif args.failed_manifest:
        stop_failed_manifest(*args.failed_manifest, args.source_sha, apply=args.apply)
    elif args.desktop_drafts:
        if os.environ.get("GITHUB_REPOSITORY") != CLIENT_REPO:
            parser.error("Desktop draft cleanup must run in the Desktop repository")
        cleanup(apply=args.apply, desktop_drafts=True)
    else:
        cleanup(apply=args.apply)


if __name__ == "__main__":
    main()
