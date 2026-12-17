"""Wait for the exact private build selected by this Cloud CI run's manifest job."""

import os
import re
import signal
import sys
import time

from download_cloud_test_binaries import named_artifact, run_artifacts
from private_image_lock import find_manifest
from request_image_build import (
    API_ROOT, ARTIFACTS, REPOSITORY, BuildWaitTimeout, GitHubAPIError, api_once, interrupted,
    check_selection, main as request_images, read_with_retry, wait_for_terminal,
)


REFRESH = "Use Re-run all jobs on the Cloud CI workflow to select a fresh build and manifest."


def wait_for_selected(env, *, request=api_once, now=time.monotonic, wait=time.sleep):
    run_id = int(env["PRIVATE_BUILD_RUN_ID"])
    request_id = env["PRIVATE_BUILD_REQUEST"]
    parent, separator, previous = request_id.partition("-")
    current = int(env["GITHUB_RUN_ATTEMPT"])
    if (run_id <= 0 or not separator or not re.fullmatch(r"[1-9][0-9]*", parent)
            or parent != env["GITHUB_RUN_ID"] or not re.fullmatch(r"[1-9][0-9]*", previous)
            or int(previous) > current):
        raise ValueError("The selected private producer must belong to this Cloud CI run and an eligible attempt")
    source = env["SOURCE_SHA"]
    builder = env["PRIVATE_BUILDER_SHA"]
    ref = env["IMAGE_WORKFLOW_REF"]
    manifest_name = f"private-image-lock-{request_id}"
    manifest_digest = env["PRIVATE_MANIFEST_DIGEST"]
    if (not re.fullmatch(r"[0-9a-f]{40}", source) or env["PRIVATE_MANIFEST_NAME"] != manifest_name
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", manifest_digest)
            or env["SOURCE_HAS_AI"] not in {"true", "false"}):
        raise ValueError("Invalid source, image selection or private manifest identity")
    pr = env.get("PR_NUMBER", "")
    title = f"CI images {request_id} ({source})" + (f" [PR #{pr}]" if pr else "")
    path = f"{API_ROOT}/runs/{run_id}"
    started = now()
    deadline = started + 330 * 60

    def read(path):
        return read_with_retry(request, path, deadline, wait, now, time.time)

    def artifacts():
        return run_artifacts(run_id, lambda _, p: read(p))

    def verify_manifest(items):
        lock = named_artifact(items, manifest_name, run_id, require_digest=True)
        if lock["digest"] != manifest_digest:
            raise ValueError("The selected dependency manifest changed")

    run = read(path)
    check_selection(run, run_id, title, builder, ref)
    if run["repository"].get("private") is not True:
        raise ValueError("Cloud build artifacts require a private producer repository")
    # A failed-only Cloud CI rerun retains the successful manifest job's outputs and all
    # original dispatch inputs. Recover only failed private jobs, under that same ID.
    minimum_attempt = 0
    if int(previous) < current and run["status"] == "completed" and run["conclusion"] in {"failure", "timed_out"}:
        owner = read(f"repos/{REPOSITORY}/actions/runs/{parent}/attempts/{previous}")
        if (owner.get("id") != int(parent) or owner.get("run_attempt") != int(previous)
                or owner.get("status") != "completed" or owner.get("conclusion") != "failure"):
            raise RuntimeError(f"The private build's original Cloud CI attempt is no longer eligible. {REFRESH}")
        if (owner.get("path") != ".github/workflows/trigger_public_ci.yml"
                or owner.get("event") not in {"pull_request", "push", "workflow_dispatch"}
                or (owner["event"] != "workflow_dispatch" and owner.get("head_sha") != source)):
            raise RuntimeError(f"Cannot verify the original Cloud integration request. {REFRESH}")
        if owner["event"] == "pull_request":
            linked = owner.get("pull_requests") or []
            if not re.fullmatch(r"[1-9][0-9]*", pr) or (linked and
                    (len(linked) != 1 or linked[0]["number"] != int(pr))):
                raise RuntimeError("Unverified PR association on the original run")
            pull = read(f"repos/{REPOSITORY}/pulls/{pr}")
            head = pull["head"]
            if (pull["state"] != "open" or pull["draft"] or head["sha"] != source
                    or head["ref"] != owner.get("head_branch")
                    or (head["repo"] or {}).get("full_name") != REPOSITORY):
                raise RuntimeError("The source PR merged, changed or closed. Its validation is obsolete")
        # Retrying private failures cannot replace a successful manifest job whose
        # original output was deleted. Check this before reserving any build capacity.
        try:
            verify_manifest(artifacts())
        except ValueError as error:
            raise ValueError(f"{error}. {REFRESH}") from error
        minimum_attempt = int(run["run_attempt"]) + 1
        try:
            request("POST", f"{path}/rerun-failed-jobs")
        except GitHubAPIError as error:
            # A concurrent retry or a lost response can mean GitHub already started it.
            # Observe the new attempt; never issue a second mutation on this Cloud CI retry.
            if not (error.status == 409 or error.transport or error.retryable):
                raise
        visibility = min(deadline, now() + 180)
        while run["status"] == "completed" and run["run_attempt"] < minimum_attempt and now() < visibility:
            wait(min(3, visibility - now()))
            run = read(path)
            check_selection(run, run_id, title, builder, ref)
        if run["status"] == "completed" and run["run_attempt"] < minimum_attempt:
            raise RuntimeError(f"GitHub did not confirm the private failed-job retry. Check build {run_id}.")
    # Earlier Cloud CI attempts retain ownership of their producer. This read-only wait
    # cannot cancel a manually recovered build or a newer private attempt.
    try:
        run = wait_for_terminal(run, read, now, wait, started, deadline, minimum_attempt=minimum_attempt)
    except (BuildWaitTimeout, InterruptedError):
        if int(previous) == current:
            try:
                latest = request("GET", path)
                check_selection(latest, run_id, title, builder, ref)
                if latest["status"] != "completed" and latest["run_attempt"] == run["run_attempt"] == 1:
                    request("POST", f"{path}/cancel")
            except RuntimeError as error:
                print(f"::warning::Could not confirm cancellation for private run {run_id}: {error}", flush=True)
        raise
    check_selection(run, run_id, title, builder, ref)
    if run["conclusion"] != "success":
        hint = " " + REFRESH if run["conclusion"] == "cancelled" else ""
        raise RuntimeError(f"Private build {run_id} concluded {run['conclusion']}: {run['html_url']}.{hint}")
    required = {f"cloud-test-binaries-{source}"}
    try:
        items = artifacts()
        verify_manifest(items)
        service_digest = ""
        if any(item["name"].startswith("cloud-services-") for item in items):
            # One exact-source archive replaces the image set. A malformed archive
            # must never silently downgrade to cached images from another attempt.
            service_digest = named_artifact(
                items, f"cloud-services-{source}", run_id, require_digest=True)["digest"]
        else:
            # A ready PR or failed-only retry may still have the pre-migration producer.
            required.update(ARTIFACTS)
            if env["SOURCE_HAS_AI"] == "true":
                required.add("docker-image-ai")
        for name in sorted(required):
            named_artifact(items, name, run_id, require_digest=True)
    except ValueError as error:
        raise ValueError(f"{error}. {REFRESH}") from error
    url = f"https://github.com/{REPOSITORY}/actions/runs/{run_id}"
    print(f"Verified {len(required) + 1 + bool(service_digest)} artifacts from private producer {run_id}, request {request_id}", flush=True)
    with open(env["GITHUB_STEP_SUMMARY"], "a") as summary:
        print(f"Using [private build {run_id}]({url}) from request `{request_id}`.", file=summary)
    with open(env["GITHUB_OUTPUT"], "a") as output:
        print(f"run_id={run_id}", file=output)
        if service_digest:
            print(f"service_digest={service_digest}", file=output)


if __name__ == "__main__":
    if sys.argv[1:] == ["manifest"]:
        request_images(select_manifest=find_manifest)
    elif sys.argv[1:] == ["wait"]:
        signal.signal(signal.SIGTERM, interrupted)
        signal.signal(signal.SIGINT, interrupted)
        wait_for_selected(os.environ)
    else:
        sys.exit("Expected manifest or wait")
