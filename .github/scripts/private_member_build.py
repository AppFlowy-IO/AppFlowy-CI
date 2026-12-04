"""Dispatch one private compiler per integration request and fetch its pinned member test archive."""

import os
from pathlib import Path
import re
import sys
import time

from download_cloud_test_binaries import download_artifact, select_artifact
from request_image_build import API_ROOT, REPOSITORY, GitHubAPIError, api, private_run_poll_interval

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


def check_run(run, inputs, run_id):
    if (run.get("id") != run_id or run.get("display_title") != title(inputs)
            or run.get("path") != f".github/workflows/{WORKFLOW}"
            or run.get("event") != "workflow_dispatch" or run.get("head_branch") != "main"
            or not re.fullmatch(r"[0-9a-f]{40}", run.get("head_sha") or "")):
        raise ValueError("Private member compiler run does not match the source and request")


def dispatch(inputs, request=api, now=time.monotonic, sleep=time.sleep):
    expected = title(inputs)
    path = f"{API_ROOT}/workflows/{WORKFLOW}"
    deadline = now() + 180
    def find():
        runs = request("GET", f"{path}/runs?branch=main&event=workflow_dispatch&per_page=100")
        matches = [r for r in runs["workflow_runs"] if r["display_title"] == expected]
        if len(matches) > 1:
            raise ValueError("Ambiguous private member compiler request")
        return matches[0] if matches else None

    # Dispatch once. If the POST response is lost, recover only the matching request.
    existing = find()
    if existing is not None:
        check_run(existing, inputs, existing["id"])
        return existing["id"], existing["head_sha"]
    run_id = None
    try:
        result = request("POST", f"{path}/dispatches", {
            "ref": "main", "return_run_details": True, "inputs": inputs,
        })
        if result is not None:
            run_id = result["workflow_run_id"]
            if type(run_id) is not int or run_id < 1:
                raise ValueError("Invalid private compiler run ID")
    except GitHubAPIError as error:
        if not error.retryable:
            raise
    while now() < deadline:
        if run_id is None:
            recovered = find()
            if recovered:
                run_id = recovered["id"]
        if run_id is not None:
            try:
                run = request("GET", f"{API_ROOT}/runs/{run_id}")
            except GitHubAPIError as error:
                if error.status != 404:
                    raise
            else:
                check_run(run, inputs, run_id)
                return run_id, run["head_sha"]
        sleep(min(5, max(0, deadline - now())))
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
