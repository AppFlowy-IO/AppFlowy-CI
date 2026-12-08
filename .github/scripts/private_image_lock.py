"""Locate the source-matched dependency manifest without reading it into public job outputs."""

import os
import re
import time

from download_cloud_test_binaries import named_artifact
from request_image_build import (
    API_ROOT, REPOSITORY, WORKFLOW, BuildWaitTimeout,
    GitHubAPIError, ManifestFailed, ObservationUnavailable, check_selection, read_with_retry,
)


def check_job_failure(read, path, name, url):
    response = read(path, newly_created=True)
    for job in response["jobs"] if response is not None else ():
        if job["name"] == name and job["status"] == "completed" and job["conclusion"] != "success":
            raise ManifestFailed(f"{name} concluded {job['conclusion']}: {url}")


def find_manifest(source, parent, attempt, pr, *, request=None, now=time.monotonic, sleep=time.sleep,
                  selection=None, deadline=None):
    if (not re.fullmatch(r"[a-f0-9]{40}", source) or not parent.isdecimal() or attempt < 1
            or (pr and not pr.isdecimal())):
        raise ValueError("Invalid private build correlation")
    suffix = f" [PR #{pr}]" if pr else ""
    title = re.compile(rf"CI images {parent}-([1-9][0-9]*) \({source}\){re.escape(suffix)}")
    # The sibling requester can itself queue before dispatching the 330-minute private build.
    # Leave ten minutes of the hosted job budget for setup, bounded API retries and teardown.
    start = now()
    deadline = deadline if deadline is not None else start + 350 * 60
    visibility = {}
    timeout_message = "The private image builder did not publish its dependency manifest in time"

    def read(path, *, newly_created=False):
        # GitHub may list runs before their per-run and per-attempt endpoints are readable.
        # An endpoint that returned data has proved visibility and must never mask a later 404.
        if newly_created:
            visibility.setdefault(path, now() + 180)
        while now() < deadline:
            try:
                value = read_with_retry(request, path, deadline, sleep, now, time.time)
            except GitHubAPIError as error:
                if newly_created and error.status == 404 and now() < visibility[path]:
                    return None
                raise
            except ObservationUnavailable as error:
                if now() >= deadline:
                    if selection:
                        raise
                    raise BuildWaitTimeout(timeout_message) from error
                print(f"GitHub manifest observation delayed: {error}", flush=True)
                retry = error.__cause__
                delay = max(60, retry.retry_delay(0, time.time())) if isinstance(retry, GitHubAPIError) else 60
                sleep(min(delay, deadline - now()))
                if selection and now() >= deadline:
                    raise
                continue
            if newly_created:
                visibility[path] = 0
            return value
        raise BuildWaitTimeout(timeout_message)

    if read(f"repos/{REPOSITORY}").get("private") is not True:
        raise RuntimeError("Dependency manifests require a private producer repository")
    current = selection[0] if selection else None
    public_repo = os.environ.get("GITHUB_REPOSITORY", "AppFlowy-IO/AppFlowy-CI")
    while now() < deadline:
        if current is None:
            recent = read(f"{API_ROOT}/workflows/{WORKFLOW}/runs?event=workflow_dispatch&per_page=100")
            runs = recent["workflow_runs"]
        else:
            run = read(f"{API_ROOT}/runs/{current}", newly_created=True)
            expected = f"CI images {parent}-{attempt} ({source}){suffix}"
            if run is not None and selection:
                check_selection(run, current, expected, selection[1], selection[2])
            if run is not None and (run["id"] != current or run["display_title"] != expected):
                raise RuntimeError("The private image build no longer matches the dependency manifest request")
            runs = [run] if run is not None else []
        for run in runs:
            match = title.fullmatch(run["display_title"])
            if not match or int(match[1]) > attempt:
                continue
            name = f"private-image-lock-{parent}-{match[1]}"
            run_id = int(run["id"])
            if int(match[1]) == attempt:
                current = run_id
            # A queued workflow can already have a successful upload from another job.
            listing = read(f"{API_ROOT}/runs/{run_id}/artifacts?per_page=100", newly_created=True)
            if listing is None:
                continue
            items = listing["artifacts"]
            if any(a["name"] == name and not a["expired"] and a["workflow_run"]["id"] == run_id
                   for a in items):
                if selection:
                    return named_artifact(items, name, run_id, require_digest=True)
                return next(a for a in items if a["name"] == name and not a["expired"]
                            and a["workflow_run"]["id"] == run_id)
            if run_id == current:
                url = f"https://github.com/{REPOSITORY}/actions/runs/{run_id}"
                if run["status"] == "completed":
                    raise RuntimeError(f"The private image builder completed without its dependency manifest: {url}")
                check_job_failure(read, f"{API_ROOT}/runs/{run_id}/jobs?per_page=100",
                                  "Pin published dependencies for integration tests", url)
        if current is None:
            # An earlier successful attempt can supply the lock on a failed-job rerun.
            # Check the requester only after searching those artifacts.
            check_job_failure(read, f"repos/{public_repo}/actions/runs/{parent}/attempts/{attempt}/jobs?per_page=100",
                              "Wait for self-hosted images and Cloud test binaries",
                              f"https://github.com/{public_repo}/actions/runs/{parent}/attempts/{attempt}")
        sleep(min(15 if now() - start < 120 else 60, max(0, deadline - now())))
    raise BuildWaitTimeout(timeout_message)


def locate(source, parent, attempt, pr, **kwargs):
    """Keep the original standalone observer available to pinned workflows."""
    artifact = find_manifest(source, parent, attempt, pr, **kwargs)
    return artifact["workflow_run"]["id"], artifact["name"]


if __name__ == "__main__":
    run_id, name = locate(os.environ["SOURCE_SHA"], os.environ["GITHUB_RUN_ID"],
                          int(os.environ["GITHUB_RUN_ATTEMPT"]), os.environ.get("PR_NUMBER", ""))
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        print(f"run_id={run_id}", file=output)
        print(f"artifact={name}", file=output)
