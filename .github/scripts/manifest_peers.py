"""Release public siblings of a failed, revision-pinned Cloud PR integration attempt."""

import time

from ci_run_lifecycle import (
    ACTIVE, CHILD_WORKFLOWS, CI_REPO, CLOUD_REPO, INTEGRATION_WORKFLOW, ApiError, dispatched_since,
    failed_manifest, identity, same_validation_attempt, validation_sha,
)
from request_image_build import GitHubAPIError


PEERS = {f".github/workflows/{CHILD_WORKFLOWS[name]}" for name in (
    "backend", "frontend", "e2e", "cloud_docker", "rustlint", "commercial",
)}
RUNS = f"repos/{CI_REPO}/actions/runs"


def cancel_public_peers(owner, request, *, apply=False, wait_for_dispatch=True, wait=time.sleep):
    revision = validation_sha(owner)
    if (not revision or owner.get("path") != f".github/workflows/{INTEGRATION_WORKFLOW}"
            or owner.get("run_attempt") != 1 or not failed_manifest(owner, request)):
        return []
    lineage = identity(owner)
    parent = lineage[2]
    gate_path = f"{RUNS}/{owner['id']}"
    receiver_path = f"{RUNS}/{parent[0]}"

    def receiver_matches(receiver):
        return (receiver.get("id") == parent[0] and receiver.get("run_attempt") == parent[1]
                and receiver.get("path") == ".github/workflows/webhook_receiver.yaml"
                and receiver.get("head_branch") == "main"
                and receiver.get("event") in {"repository_dispatch", "workflow_dispatch"}
                and identity(receiver) == (CLOUD_REPO, lineage[1], None))

    def gate_matches(current):
        return (same_validation_attempt(owner, current) and current.get("status") in {"in_progress", "completed"}
                and current.get("conclusion") in {None, "failure", "timed_out"})

    def eligible(run):
        return (run.get("run_attempt") == 1 and run.get("status") in ACTIVE and run.get("path") in PEERS
                and validation_sha(run) == revision and identity(run) == lineage)

    receiver = request("GET", receiver_path)
    if not receiver_matches(receiver):
        return []
    cancelled = []
    # The integration can fail while the receiver is still dispatching Commercial.
    # Revisit once for newly visible peers; the completion/scheduled cleanup also
    # rechecks this exact lineage without waiting.
    for delay in ((0, 20) if wait_for_dispatch else (0,)):
        if delay:
            wait(delay)
        for run in dispatched_since(receiver["run_started_at"], request):
            target = (CI_REPO, run["id"])
            if target in cancelled or not eligible(run):
                continue
            if not gate_matches(request("GET", gate_path)) or not same_validation_attempt(receiver, request("GET", receiver_path)):
                return cancelled
            # The cancel endpoint addresses the latest attempt. A manual retry stays
            # independent even though it reuses the same run ID and display title.
            path = f"{RUNS}/{run['id']}"
            current = request("GET", path)
            if not same_validation_attempt(run, current) or current.get("status") not in ACTIVE:
                continue
            if apply:
                try:
                    request("POST", path + "/cancel")
                except (ApiError, GitHubAPIError):
                    latest = request("GET", path)
                    if latest.get("status") == "completed" or latest.get("run_attempt") != 1:
                        continue
                    raise
            print(f"{'Cancelled' if apply else 'Would cancel'} {CI_REPO} run {run['id']} "
                  f"after the dependency manifest failed for {revision}", flush=True)
            cancelled.append(target)
    return cancelled
