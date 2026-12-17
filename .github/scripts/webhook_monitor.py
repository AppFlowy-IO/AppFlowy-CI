#!/usr/bin/env python3
"""Observe the child runs linked by the webhook before reviewing the private PR."""

import json
import os
import re
import sys
import time

from ci_run_lifecycle import (
    ACTIVE, CHILD_WORKFLOWS, CI_REPO, CLIENT_REPO, CLOUD_REPO, dispatched_since, identity,
    is_merged, is_open_draft, validation_sha,
)
from request_image_build import GitHubAPIError, ObservationUnavailable, api, api_once, read_with_retry


CONCLUSIONS = {"success", "failure", "cancelled", "timed_out", "action_required", "neutral",
               "skipped", "stale", "startup_failure"}


def source_pr(source, number, event, ref, request=api, *, pinned=False):
    if event not in {"pr_opened", "pr_sync"}:
        return "", ""
    if source not in {CLIENT_REPO, CLOUD_REPO} or not re.fullmatch(r"[1-9][0-9]*", number):
        raise ValueError("A PR validation request needs a supported source and positive PR number")
    pr = request("GET", f"repos/{source}/pulls/{number}")
    if is_merged(pr):
        return "merged", ""
    if (source == CLIENT_REPO or pinned) and is_open_draft(pr):
        return "draft", ""
    if pinned and (pr.get("state") != "open" or ref != pr["head"]["sha"]):
        return "superseded", ""
    if source == CLOUD_REPO and pr.get("state") == "open" and ref:
        head = pr["head"]
        sha, branch = head["sha"], head["ref"]
        if not re.fullmatch(r"[0-9a-f]{40}", sha) or sha == "0" * 40:
            raise ValueError("GitHub did not return an immutable Cloud PR head")
        # Preserve manual requests for another ref. Only this PR's actual head can
        # authorize cancellation of its siblings.
        if ref in {sha, branch, f"refs/heads/{branch}", f"refs/pull/{number}/head"}:
            return "", sha
    return "", ""


def verify_private_lint(number, revision, run_id, request=api):
    """A successful public matrix alone cannot authorize a Cloud review."""
    if not (re.fullmatch(r"[1-9][0-9]*", number) and re.fullmatch(r"[1-9][0-9]*", run_id)
            and re.fullmatch(r"[0-9a-f]{40}", revision) and revision != "0" * 40):
        raise ValueError("Missing private Cloud run or PR revision")
    path = f"repos/{CLOUD_REPO}/actions/runs/{run_id}"
    run = request("GET", path)
    if (run.get("id") != int(run_id) or run.get("path") != ".github/workflows/trigger_public_ci.yml"
            or run.get("event") != "pull_request" or run.get("head_sha") != revision
            or run.get("status") != "completed" or run.get("conclusion") != "success"
            or run.get("repository", {}).get("private") is not True):
        raise ValueError("Cloud CI has not passed for this revision")
    # A skipped job can still yield a successful workflow. Check the lint job itself.
    jobs = request("GET", f"{path}/attempts/{run['run_attempt']}/jobs")["jobs"]
    if [job.get("conclusion") for job in jobs if job["name"] == "Cloud Rust lint"] != ["success"]:
        raise ValueError("Private Cloud lint did not pass")
    reason, current = source_pr(CLOUD_REPO, number, "pr_sync", revision, request, pinned=True)
    if reason or current != revision:
        raise ValueError("The Cloud PR is no longer awaiting review at this revision")


def matches_request(run, name, source, pr, event, parent, revision=""):
    expected_pr = int(pr) if pr and event in {"pr_opened", "pr_sync"} else None
    expected_parent = parent if name == "integration" or revision else None
    return (isinstance(run, dict) and run.get("event") == "repository_dispatch"
            and run.get("path") == f".github/workflows/{CHILD_WORKFLOWS[name]}"
            and identity(run) == (source, expected_pr, expected_parent)
            and (not revision or validation_sha(run) == revision))


def discover_runs(names, source, pr, event, parent, started, *, revision="", request=None,
                  wait=time.sleep, now=time.monotonic, wall_time=time.time, timeout=180):
    # The list endpoint returns all requested workflows together. Use the dispatch
    # step's actual start so queued webhook runs do not select older children.
    deadline = now() + timeout
    paths = {f".github/workflows/{CHILD_WORKFLOWS[name]}": name for name in names
             if name in CHILD_WORKFLOWS}
    found = {}

    def read(_method, path):
        return read_with_retry(request, path, deadline, wait, now, wall_time)

    while now() < deadline:
        candidates = {name: set() for name in names}
        try:
            for run in dispatched_since(started, read):
                name = paths.get(run.get("path"))
                if name and matches_request(run, name, source, pr, event, parent, revision):
                    candidates[name].add(run["id"])
        except (GitHubAPIError, ObservationUnavailable) as error:
            print(f"Child run discovery unavailable: {error}", flush=True)
            break
        found = {name: next(iter(ids)) for name, ids in candidates.items() if len(ids) == 1}
        ambiguous = [name for name, ids in candidates.items() if len(ids) > 1]
        if ambiguous:
            print(f"Multiple matching child runs for {', '.join(ambiguous)}; omitting their links")
        if all(candidates.values()):
            break
        wait(min(10, max(0, deadline - now())))
    for name in names:
        if name not in found:
            print(f"No unique run link found for {name}", flush=True)
    return found


def requested_runs(workflows, urls):
    runs = {}
    for raw in workflows.split(","):
        name = raw.strip()
        if name not in CHILD_WORKFLOWS or name in runs:
            raise ValueError(f"Unknown or duplicate requested workflow: {name!r}")
        url = urls.get(f"{name}_run_url")
        match = re.fullmatch(rf"https://github\.com/{CI_REPO}/actions/runs/([1-9][0-9]*)", url or "")
        if not match:
            raise ValueError(f"Missing or invalid {CI_REPO} run URL for {name}")
        run_id = int(match[1])
        if run_id in runs.values():
            raise ValueError(f"Duplicate child run ID for {name}: {run_id}")
        runs[name] = run_id
    return runs


def observe_children(runs, source, pr, event, parent, *, revision="", request=api_once,
                     wait=time.sleep, now=time.monotonic, wall_time=time.time, timeout=7200):
    if source not in {CLIENT_REPO, CLOUD_REPO} or not re.fullmatch(r"[1-9][0-9]*", pr):
        raise ValueError("Expected a supported source repository and positive PR number")
    deadline = now() + timeout
    completed = {}
    backoff_attempt = 0

    def remaining():
        seconds = deadline - now()
        if seconds <= 0:
            raise TimeoutError("Observation deadline reached before confirming every child run")
        return seconds

    while True:
        # A rerun keeps its ID. Recheck the latest attempt for every sibling together
        # before publishing a result, even if it finished hours ago.
        # An unsuccessful child blocks approval even while its siblings continue
        # testing. Recheck it immediately in case a retry has already started.
        failed = {name for name, result in completed.items() if result != "success"}
        verifying = len(completed) == len(runs) or bool(failed)
        targets = runs if verifying else [name for name in runs if name not in completed]
        delay = 60
        try:
            for name in targets:
                run_id = runs[name]
                path = f"repos/{CI_REPO}/actions/runs/{run_id}"
                run = request("GET", path, timeout=min(30, remaining()))
                if (not matches_request(run, name, source, pr, event, parent, revision)
                        or run.get("id") != run_id):
                    raise ValueError(f"Linked {name} run {run_id} does not match this webhook")
                status, attempt = run.get("status"), run.get("run_attempt")
                if type(attempt) is not int or attempt < 1:
                    raise ValueError(f"Missing attempt for {name} run {run_id}")
                if status == "completed" and run.get("conclusion") in CONCLUSIONS:
                    completed[name] = run["conclusion"]
                    print(f"{name} run {run_id} attempt {attempt}: {completed[name]}", flush=True)
                elif status in ACTIVE:
                    completed.pop(name, None)
                    print(f"{name} run {run_id} attempt {attempt}: {status}", flush=True)
                else:
                    raise ValueError(f"Missing or unknown status/conclusion for {name} run {run_id}")
            remaining()
            backoff_attempt = 0
            if any(name in completed and completed[name] != "success" for name in failed):
                return False
            if any(result != "success" for result in completed.values()) and not verifying:
                continue
            if len(completed) == len(runs):
                if verifying:
                    return all(result == "success" for result in completed.values())
                continue
        except GitHubAPIError as error:
            if not error.retryable:
                raise
            # All children share one API quota. Pause the whole sweep on the first throttle.
            delay = max(delay, error.retry_delay(backoff_attempt, wall_time()))
            backoff_attempt = min(backoff_attempt + 1, 5)
            print(f"GitHub observation delayed by {delay:.0f}s: {error}", flush=True)
        wait(min(delay, remaining()))


def main():
    source, pr, event = os.environ["SOURCE_REPO"], os.environ["PR_NUMBER"], os.environ["EVENT_TYPE"]
    private_run_id = os.environ.get("PRIVATE_RUN_ID", "")
    if sys.argv[1:] == ["--verify-private-lint"]:
        verify_private_lint(pr, os.environ["VALIDATION_SHA"], private_run_id)
        return
    if sys.argv[1:] == ["--check-source-pr"]:
        reason, sha = source_pr(source, pr, event, os.environ.get("PR_REF", ""),
                                pinned=bool(private_run_id))
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            skip = "true" if reason else "false"
            print(f"skip={skip}", file=output)
            # Earlier queued workflows read "merged" as their sole dispatch gate.
            print(f"merged={skip}", file=output)
            print(f"validation_sha={sha}", file=output)
        if reason:
            print(f"Skipping dispatch for {reason} {source} PR #{pr}")
        return
    workflows = os.environ["WORKFLOWS"]
    revision = os.environ.get("VALIDATION_SHA", "")
    parent = int(os.environ["GITHUB_RUN_ID"]), int(os.environ["DISPATCH_ATTEMPT"])
    if sys.argv[1:] == ["--find-children"]:
        found = discover_runs([name.strip() for name in workflows.split(",")], source, pr, event,
                              parent, os.environ["DISPATCH_STARTED"], revision=revision)
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            for name, run_id in found.items():
                url = f"https://github.com/{CI_REPO}/actions/runs/{run_id}"
                print(f"{name}_run_url={url}", file=output)
                print(f"{name}: {url}")
        return
    runs = requested_runs(workflows, json.loads(os.environ["RUN_URLS"]))
    try:
        passed = observe_children(runs, source, pr, event, parent, revision=revision)
    except TimeoutError:
        with open(os.environ["GITHUB_ENV"], "a") as output:
            print("webhook_observation_timed_out=true", file=output)
        raise
    with open(os.environ["GITHUB_ENV"], "a") as output:
        print(f"all_workflows_passed={'true' if passed else 'false'}", file=output)


if __name__ == "__main__":
    try:
        main()
    except (GitHubAPIError, ObservationUnavailable, ValueError, TimeoutError) as error:
        sys.exit(f"Cannot confirm CI results: {error}")
