#!/usr/bin/env python3
"""Cancel merged-PR validation."""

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
WEB_REPO = "AppFlowy-IO/AppFlowy-Web"
WEB_INTEROP_WORKFLOW = "playwright-test.yml"
ACTIVE = ("queued", "in_progress", "pending", "waiting", "requested")
SOURCE_WORKFLOWS = {
    CLIENT_REPO: {
        "flutter_ci.yaml", "rust_ci.yaml", "ios_ci.yaml", "mobile_ci.yml",
        "rust_coverage.yml", "webhook_receiver.yaml",
    },
}
IDENTITY = re.compile(
    r"^\[ci(?:-v2)? source=(AppFlowy-IO/[A-Za-z-]+) pr=(none|[1-9][0-9]*) "
    r"parent=(none|[1-9][0-9]*-[1-9][0-9]*)\] "
)
# #42 dispatchers check out default-branch scripts, including on retries. Retain
# their read-only lookup interface without enrolling these workflows in cleanup.
CHILD_WORKFLOWS = {
    "flutter": "flutter_ci.yaml", "rust": "rust_ci.yaml", "mobile": "mobile_ci.yml",
    "ios": "ios_ci.yaml", "rust_coverage": "rust_coverage.yml",
    "docker": "docker_ci.yml", "commit_lint": "commit_lint.yml",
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


def native_pr_number(run, request=api, *, base_repo=CI_REPO):
    """Native PR ownership comes from GitHub's association, never the title."""
    if base_repo not in {CI_REPO, CLIENT_REPO}:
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
    """Serve old dispatchers."""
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
            elif not match or match[3] == "none":
                # Preserve old callers' newest-run lookup with v2 titles too.
                restored.setdefault(name, run["id"])
        found = restored | found
        if len(found) == len(expected):
            return found
        if now() >= deadline:
            raise TimeoutError(f"Child workflows not found: {sorted(set(names) - found.keys())}")
        wait(5)


def cleanup(request=api, *, apply=False, desktop_drafts=False):
    """Read trusted API identities; missing legacy dispatch metadata is never guessed."""
    planned = []
    errors = []

    @cache
    def merged(source, number):
        return pr_is_merged(source, number, request)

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
            cancel_native(CI_REPO, run)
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
    elif args.desktop_drafts:
        if os.environ.get("GITHUB_REPOSITORY") != CLIENT_REPO:
            parser.error("Desktop draft cleanup must run in the Desktop repository")
        cleanup(apply=args.apply, desktop_drafts=True)
    else:
        cleanup(apply=args.apply)


if __name__ == "__main__":
    main()
