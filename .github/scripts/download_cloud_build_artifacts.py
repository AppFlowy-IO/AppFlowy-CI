"""Fetch verified image archives or a dependency manifest from the correlated private run."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import re
import sys
import time

from download_cloud_test_binaries import download_artifact, named_artifact, run_artifacts
from request_image_build import ARTIFACTS, read_with_retry


def payloads(mode, run_id, items, manifest=None, *, source=None, digest=None):
    if mode == "manifest":
        if not re.fullmatch(r"private-image-lock-[1-9][0-9]*-[1-9][0-9]*", manifest or ""):
            raise ValueError("Expected the private producer's correlated manifest name")
        names = {manifest: "published-images.json"}
    elif mode == "services":
        if not re.fullmatch(r"[0-9a-f]{40}", source or ""):
            raise ValueError("Expected an immutable Cloud source commit")
        service = named_artifact(items, f"cloud-services-{source}", run_id, require_digest=True)
        if service["digest"] != digest:
            raise ValueError("The selected private service archive changed")
        return [(service, "cloud-services.tar.gz")]
    elif mode == "images":
        names = {name: f"appflowy_{name.removeprefix('docker-image-')}.tar.gz"
                 for name in ARTIFACTS}
        if any(item["name"] == "docker-image-ai" for item in items):
            names["docker-image-ai"] = "appflowy_ai.tar.gz"
    else:
        raise ValueError("Expected services, images or manifest")
    return [(named_artifact(items, name, run_id, require_digest=True), filename)
            for name, filename in sorted(names.items())]


def main(mode):
    # All inventory requests, signed-URL transfers and throttle waits share this step budget.
    deadline = time.monotonic() + 20 * 60
    run_id = os.environ["PRIVATE_BUILD_RUN_ID"]
    def request(_method, path):
        return read_with_retry(None, path, deadline, time.sleep, time.monotonic, time.time)
    items = run_artifacts(run_id, request)
    files = payloads(mode, run_id, items, os.environ.get("PRIVATE_MANIFEST_NAME"),
                     source=os.environ.get("SOURCE_SHA"), digest=os.environ.get("CLOUD_SERVICE_DIGEST"))
    manifest_digest = os.environ.get("PRIVATE_MANIFEST_DIGEST")
    if mode == "manifest" and manifest_digest and files[0][0]["digest"] != manifest_digest:
        raise ValueError("The selected private dependency manifest changed")
    destination = Path(os.environ["RUNNER_TEMP"]) / (
        "private-dependencies" if mode == "manifest" else "private-cloud-images")

    def fetch(file):
        artifact, filename = file
        # docker load streams each gzip through its trailer in the next step. The manifest
        # consumer validates the JSON and its locked image digests before pulling anything.
        download_artifact(artifact, destination / filename, os.environ["GH_TOKEN"],
                          archive_name=filename, deadline=deadline, verify_gzip=False)

    with ThreadPoolExecutor(max_workers=len(files)) as pool:
        list(pool.map(fetch, files))


if __name__ == "__main__":
    main(sys.argv[1])
