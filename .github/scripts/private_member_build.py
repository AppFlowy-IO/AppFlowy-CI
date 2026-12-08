"""Dispatch one private compiler per integration request and fetch its pinned member test archive."""

import os
from pathlib import Path
import re
import sys
import time

from download_cloud_test_binaries import download_artifact, select_artifact
from request_image_build import (
    API_ROOT, REPOSITORY, GitHubAPIError, api, api_once, private_run_poll_interval, read_with_retry,
)

WORKFLOW = "build_ci_member_tests.yml"
ARCHIVE = "cloud-member-tests.tar.gz"


def title(inputs):
    for key in ("ci_tools_sha", "source_sha"):
        if not re.fullmatch(r"[0-9a-f]{40}", inputs[key]):
            raise ValueError(f"Expected an immutable commit for {key}")
    if not re.fullmatch(r"[1-9]\d*-[1-9]\d*", inputs["request_id"]):
        raise ValueError("Expected the original dispatching run ID and attempt")
    if not re.fullmatch(r"\d+\.\d+\.\d+", inputs["rust_toolchain"]):
        raise ValueError("Expected the source Rust toolchain version")
    pr = inputs.get("pr_number")
    if pr and not re.fullmatch(r"[1-9]\d*", pr):
        raise ValueError("Expected a positive pull request number")
    suffix = f" [PR #{pr}]" if pr else ""
    return f"CI member tests {inputs['request_id']} ({inputs['source_sha']}){suffix}"


def positive_run_id(value):
    if type(value) is not int or value < 1:
        raise ValueError("Invalid private compiler run ID")
    return value


def check_run(run, inputs, run_id):
    expected = {"display_title": title(inputs), "path": f".github/workflows/{WORKFLOW}",
                "event": "workflow_dispatch", "head_branch": "main"}
    mismatched = [key for key, value in expected.items() if run.get(key) != value]
    if type(run.get("id")) is not int or run["id"] != run_id:
        mismatched.append("id")
    sha = run.get("head_sha")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha) or sha == "0" * 40:
        mismatched.append("head_sha")
    if type(run.get("run_attempt")) is not int or run["run_attempt"] < 1:
        mismatched.append("run_attempt")
    if mismatched:
        raise ValueError(f"Private member compiler run {run_id} has mismatched fields: {', '.join(mismatched)}")


def dispatch(inputs, request=None, now=time.monotonic, sleep=time.sleep):
    expected = title(inputs)
    path = f"{API_ROOT}/workflows/{WORKFLOW}"
    deadline = now() + 180

    def read(path):
        return read_with_retry(request, path, deadline, sleep, now, time.time)

    def find():
        runs = read(f"{path}/runs?branch=main&event=workflow_dispatch&per_page=100")
        matches = [r for r in runs["workflow_runs"] if r.get("display_title") == expected]
        if len(matches) > 1:
            raise ValueError("Ambiguous private member compiler request")
        return matches[0] if matches else None

    # Dispatch once. If the POST response is lost, recover only the matching request.
    run = find()
    run_id = positive_run_id(run.get("id")) if run is not None else None
    if run is None:
        try:
            result = (request or api_once)("POST", f"{path}/dispatches", {
                "ref": "main", "return_run_details": True, "inputs": inputs,
            })
            if result is not None:
                run_id = positive_run_id(result.get("workflow_run_id"))
        except GitHubAPIError as error:
            if not error.retryable:
                raise
    last_mismatch = None
    while now() < deadline:
        if run_id is None:
            recovered = find()
            if recovered is not None:
                run_id = positive_run_id(recovered.get("id"))
        if run is None and run_id is not None:
            try:
                run = read(f"{API_ROOT}/runs/{run_id}")
            except GitHubAPIError as error:
                if error.status != 404:
                    raise
        if run is not None:
            # The first successful GET can precede GitHub populating the run title,
            # workflow path and attempt. Stay on this exact ID until every field agrees.
            try:
                check_run(run, inputs, run_id)
            except ValueError as error:
                if last_mismatch is None:
                    print(f"Waiting for GitHub to confirm the compiler request. {error}", flush=True)
                last_mismatch = error
            else:
                return run_id, run["head_sha"]
            run = None
        sleep(min(5, max(0, deadline - now())))
    if last_mismatch:
        raise last_mismatch
    raise TimeoutError("GitHub did not expose the requested member compiler run")


def wait_for_archive(inputs, run_id, builder_sha, request=api, now=time.monotonic, sleep=time.sleep):
    if not re.fullmatch(r"[1-9]\d*", str(run_id)) or not re.fullmatch(r"[0-9a-f]{40}", builder_sha):
        raise ValueError("Expected the run ID and workflow commit from the private dispatch")
    url = f"https://github.com/{REPOSITORY}/actions/runs/{run_id}"
    start = now()
    deadline = start + 150 * 60
    while now() < deadline:
        run = request("GET", f"{API_ROOT}/runs/{run_id}")
        check_run(run, inputs, int(run_id))
        if run["head_sha"] != builder_sha:
            raise ValueError("Private member compiler workflow commit changed since dispatch")
        if run["status"] == "completed":
            if run["conclusion"] != "success":
                raise RuntimeError(f"Private member compiler concluded {run['conclusion']}: {url}")
            artifact = select_artifact(inputs["source_sha"], run_id, request,
                                       prefix="cloud-member-test-binaries")
            if not artifact.get("digest"):
                raise ValueError("Private member archive is missing its GitHub SHA256 digest")
            return artifact
        current = now()
        sleep(min(private_run_poll_interval(current - start, 30), max(0, deadline - current)))
    raise TimeoutError(f"Timed out waiting for private member tests: {url}")


def main(mode):
    env = os.environ
    inputs = {"source_sha": env["SOURCE_SHA"], "ci_tools_sha": env["CI_TOOLS_SHA"],
              "rust_toolchain": env["RUST_TOOLCHAIN"], "pr_number": env.get("PR_NUMBER", "")}
    if mode == "dispatch":
        inputs["request_id"] = f"{env['GITHUB_RUN_ID']}-{env['GITHUB_RUN_ATTEMPT']}"
        run_id, builder_sha = dispatch(inputs)
        with Path(env["GITHUB_OUTPUT"]).open("a") as output:
            print(f"run_id={run_id}\nbuilder_sha={builder_sha}\nrequest_id={inputs['request_id']}", file=output)
        print(f"Private member compiler: https://github.com/{REPOSITORY}/actions/runs/{run_id}", flush=True)
    elif mode == "download":
        # A failed-job rerun can reuse an earlier successful dispatch job's outputs.
        inputs["request_id"] = env["MEMBER_REQUEST_ID"]
        artifact = wait_for_archive(inputs, env["MEMBER_RUN_ID"], env["MEMBER_BUILDER_SHA"])
        destination = Path(env["RUNNER_TEMP"]) / ARCHIVE
        download_artifact(artifact, destination, env["GH_TOKEN"], archive_name=ARCHIVE)
    else:
        raise ValueError("Expected dispatch or download")


if __name__ == "__main__":
    main(sys.argv[1])
