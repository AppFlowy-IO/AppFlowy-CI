"""Read the two recorded workflow identities before using existing private image artifacts."""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

# Use precisely the reviewed production download and GitHub helpers in the pinned checkout.
sys.path.insert(0, str(Path.cwd() / "ci-tools/.github/scripts"))
from download_cloud_build_artifacts import payloads
from download_cloud_test_binaries import run_artifacts
from request_image_build import API_ROOT, REPOSITORY, WORKFLOW, api

PUBLIC = "AppFlowy-IO/AppFlowy-CI"
RECEIPT = "296da1e552e163bafe7b52ba82ea06c0d7f333f4012fbbda53ee22844924ea17"


def verify(image_id, *, ready, request=api):
    if not re.fullmatch(r"[1-9][0-9]*", image_id):
        raise ValueError("Expected a positive image producer ID")
    image = request("GET", f"{API_ROOT}/runs/{image_id}")
    match = re.fullmatch(r"CI images ([1-9][0-9]*)-([1-9][0-9]*) \(([0-9a-f]{40})\)",
                         image["display_title"])
    if (not match or image["repository"]["full_name"] != REPOSITORY
            or image["repository"]["private"] is not True or image["id"] != int(image_id)
            or image["path"] != f".github/workflows/{WORKFLOW}" or image["head_branch"] != "main"
            or image["event"] != "workflow_dispatch" or image["run_attempt"] != 1):
        raise ValueError("Image producer does not match the private ordinary workflow")
    parent_id, attempt, source = match.groups()
    parent = request("GET", f"repos/{PUBLIC}/actions/runs/{parent_id}/attempts/{attempt}")
    if (parent["repository"]["full_name"] != PUBLIC or parent["event"] != "workflow_dispatch"
            or parent["id"] != int(parent_id) or parent["run_attempt"] != int(attempt)):
        raise ValueError("Could not correlate public image request")
    identity = [image["repository"]["full_name"], image["id"], image["path"], image["head_branch"],
                image["head_sha"], image["display_title"], image["run_attempt"],
                parent["repository"]["full_name"], parent["id"], parent["path"], parent["head_branch"],
                parent["head_sha"], parent["run_attempt"], parent["display_title"]]
    if hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest() != RECEIPT:
        raise ValueError("Run identities, source or request differ from the approved receipt")
    if image["status"] == "completed" and image["conclusion"] != "success":
        raise ValueError("The private image producer concluded unsuccessfully")
    manifest = f"private-image-lock-{parent_id}-{attempt}"
    outputs = {"source": source, "image_run_id": image_id, "manifest": manifest}
    if ready and image["status"] != "completed":
        return None
    items = run_artifacts(image_id, request)
    if ready or any(item["name"] == manifest for item in items):
        [(lock, _)] = payloads("manifest", image_id, items, manifest)
        outputs["lock_receipt"] = record(lock)
        prior = os.environ.get("INITIAL_LOCK_RECEIPT")
        if prior and prior != outputs["lock_receipt"]:
            raise ValueError("The initially published manifest changed")
    if ready:
        images = payloads("images", image_id, items)
        if len(images) != 5:
            raise ValueError("Expected all five source-specific images from this producer")
        outputs["image_receipts"] = json.dumps(sorted(record(image) for image, _ in images))
    return outputs


def record(item):
    return f"{item['id']}:{item['size_in_bytes']}:{item['digest']}"


def wait(image_id):
    deadline = time.monotonic() + 180 * 60
    while time.monotonic() < deadline:
        receipts = verify(image_id, ready=True)
        if receipts:
            return receipts
        time.sleep(min(90, max(0, deadline - time.monotonic())))
    raise TimeoutError("The recorded private image producer did not finish before the deadline")


def fetch(mode):
    # Let the production downloader select, digest-check and unpack the immutable artifacts.
    # Check the exact artifacts it transferred before Docker or Compose sees their contents.
    expected = (json.loads(os.environ["IMAGE_RECEIPTS"]) if mode == "images"
                else [os.environ["LOCK_RECEIPT"]])
    run = subprocess.run([sys.executable, "-B", "ci-tools/.github/scripts/download_cloud_build_artifacts.py", mode],
                         stdout=subprocess.PIPE, text=True, check=True)
    actual = [":".join(match.groups()) for line in run.stdout.splitlines()
              if (match := re.fullmatch(r"Verified artifact ([1-9][0-9]*): ([1-9][0-9]*) bytes, (sha256:[a-f0-9]{64})", line))]
    if sorted(actual) != sorted(expected):
        raise ValueError("Production download differed from the recorded artifact IDs and SHA256 digests")
    print(f"Transferred and verified {len(actual)} pinned private artifacts.")


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode in ("images", "manifest"):
        fetch(mode)
    else:
        if mode == "identify":
            outputs = verify(os.environ["IMAGE_RUN_ID"], ready=False)
        elif mode == "wait":
            outputs = wait(os.environ["IMAGE_RUN_ID"])
        else:
            raise ValueError("Unexpected image verification phase")
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as stream:
            for name, value in outputs.items():
                print(f"{name}={value}", file=stream)
        print("Verified the correlated public request and private image producer.")
