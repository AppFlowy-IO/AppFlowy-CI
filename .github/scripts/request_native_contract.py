"""Run one contract on the private pool and propagate its result to the calling matrix job."""

import os
import re
import signal
import time
from pathlib import Path

from request_image_build import (
    API_ROOT, REPOSITORY, GitHubAPIError, ObservationUnavailable, api_once, private_run_poll_interval,
    read_with_retry,
)


def run_contract(inputs, *, request=api_once, wait=time.sleep, now=time.monotonic):
    # GitHub returns this dispatch's ID. Concurrent shards never find each other by title.
    result = request("POST", f"{API_ROOT}/workflows/native_contract_self_hosted.yml/dispatches",
                     {"ref": "main", "return_run_details": True, "inputs": inputs})
    run_id = result["workflow_run_id"]
    if type(run_id) is not int or run_id < 1:
        raise RuntimeError("GitHub did not return a valid private workflow run ID")
    url = f"https://github.com/{REPOSITORY}/actions/runs/{run_id}"
    print(f"Private contract run: {url}", flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a") as output:
            print(f"[Private contract execution]({url})", file=output)
    path = f"{API_ROOT}/runs/{run_id}"

    def cancel(signum, _frame):
        # Propagate a parent cancellation only to the child this invocation just created.
        request("POST", path + "/cancel")
        raise SystemExit(128 + signum)

    old = {sig: signal.signal(sig, cancel) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        start = now()
        deadline = start + 350 * 60
        visibility_deadline = start + 180
        previous = None
        while now() < deadline:
            try:
                run = read_with_retry(request, path, deadline, wait, now, time.time)
            except GitHubAPIError as error:
                # The dispatch response can reach us before the run is visible on the reads API.
                remaining = visibility_deadline - now()
                if error.status != 404 or previous is not None or remaining <= 0:
                    raise
                wait(min(5, remaining))
                continue
            except ObservationUnavailable:
                if now() >= deadline:
                    break
                wait(min(60, deadline - now()))
                continue
            state = run["status"]
            if state != previous:
                print(f"Private contract {run_id}: {state}", flush=True)
                previous = state
            if state == "completed":
                if run["conclusion"] != "success":
                    raise RuntimeError(f"Private contract concluded {run['conclusion']}: {url}")
                print(f"AF_TEST_SOURCE_SHA={inputs['source_sha']}", flush=True)
                return
            current = now()
            wait(min(private_run_poll_interval(current - start, 30), max(0, deadline - current)))
        raise TimeoutError(f"Timed out waiting for the private contract: {url}")
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)


if __name__ == "__main__":
    e = os.environ
    if not re.fullmatch(r"[0-9a-f]{40}", e["SOURCE_SHA"]):
        raise ValueError("The Cloud source must be an immutable commit")
    run_contract({"phase": e["PHASE"], "source_sha": e["SOURCE_SHA"], "ci_sha": e["CI_TOOLS_SHA"],
                  "request_id": f"{e['GITHUB_RUN_ID']}-{e['GITHUB_RUN_ATTEMPT']}",
                  "shard": e.get("APPFLOWY_PERMISSION_OWNER_SHARD", ""),
                  "share_permission_owners": e.get("APPFLOWY_SHARE_PERMISSION_OWNERS", "") == "true",
                  "presentation_images": e.get("PRESENTATION_IMAGES", "") == "true",
                  "manifest_run_id": e.get("MANIFEST_RUN_ID", ""),
                  "manifest_artifact": e.get("MANIFEST_ARTIFACT", ""),
                  "service_sha": e.get("PRESENTATION_SERVICE_SHA", ""),
                  "service_repo": e.get("PRESENTATION_SERVICE_REPOSITORY", "AppFlowy-IO/AppFlowy-Cloud-Service")})
