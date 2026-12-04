#!/usr/bin/env python3
"""Download the exact private build's test archive before the existing restore checks run."""

import gzip
import hashlib
import http.client
import os
from pathlib import Path
import re
import shutil
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

from request_image_build import API_ROOT, REPOSITORY, GitHubAPIError, api


ARCHIVE_NAME = "cloud-tests.tar.gz"
ATTEMPTS = 3
ATTEMPT_SECONDS = 600
CHUNK_BYTES = 1024 * 1024


class TransferFailure(RuntimeError):
    """An incomplete or damaged transfer may succeed with a fresh signed download URL."""

    def __init__(self, message, *, resumable=False):
        super().__init__(message)
        self.resumable = resumable


class ArtifactRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, url):
        redirected = super().redirect_request(request, response, code, message, headers, url)
        if redirected is not None:
            if request.type == "https" and urllib.parse.urlsplit(url).scheme != "https":
                raise ValueError("Artifact download refused an insecure redirect")
            # GitHub redirects to signed blob storage; never send its API token to that host.
            redirected.remove_header("Authorization")
        return redirected


def run_artifacts(run_id, request):
    if not re.fullmatch(r"[1-9][0-9]*", str(run_id)):
        raise ValueError("Expected the private build's positive run ID")
    result = request("GET", f"{API_ROOT}/runs/{run_id}/artifacts?per_page=100")
    if result["total_count"] != len(result["artifacts"]) or result["total_count"] > 100:
        raise ValueError("Incomplete private build artifact list")
    return result["artifacts"]


def named_artifact(artifacts, name, run_id, *, require_digest):
    matches = [artifact for artifact in artifacts if artifact["name"] == name]
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one {name} artifact")
    artifact = matches[0]
    if artifact["expired"] or artifact["workflow_run"]["id"] != int(run_id):
        raise ValueError("Cloud test artifact is expired or belongs to a different private run")
    if not isinstance(artifact["id"], int) or artifact["id"] <= 0:
        raise ValueError("Cloud test artifact has an invalid ID")
    if not isinstance(artifact["size_in_bytes"], int) or artifact["size_in_bytes"] <= 0:
        raise ValueError("Cloud test artifact has no positive recorded size")
    digest = artifact.get("digest")
    if (require_digest or digest) and not re.fullmatch(r"sha256:[a-f0-9]{64}", digest or ""):
        raise ValueError("Cloud test artifact has an unsupported digest")
    return artifact


def select_artifact(source_sha, run_id, request=api, *, prefix="cloud-test-binaries"):
    if not re.fullmatch(r"[a-f0-9]{40}", source_sha):
        raise ValueError("Expected an immutable 40-character Cloud commit")
    artifacts = run_artifacts(run_id, request)
    return named_artifact(artifacts, f"{prefix}-{source_sha}", run_id, require_digest=False)


def transfer(url, destination, artifact, token, *, timeout=ATTEMPT_SECONDS):
    """Stream to an unpublished file, bounding each read and the whole transfer."""
    expected_size = artifact["size_in_bytes"]
    received = destination.stat().st_size if destination.exists() else 0
    if received >= expected_size:
        destination.unlink()
        received = 0
    request = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "AppFlowy-CI-test-artifact",
    })
    if received:
        request.add_header("Range", f"bytes={received}-")
    opener = urllib.request.build_opener(ArtifactRedirect())
    deadline = time.monotonic() + timeout
    digest = hashlib.sha256()
    if received:
        with destination.open("rb") as prefix:
            while chunk := prefix.read(CHUNK_BYTES):
                digest.update(chunk)
    try:
        with opener.open(request, timeout=min(timeout, 30)) as response:
            if response.status == 206:
                expected_range = f"bytes {received}-{expected_size - 1}/{expected_size}"
                if not received or response.headers.get("Content-Range") != expected_range:
                    raise ValueError("Artifact download returned an inconsistent byte range")
            elif response.status == 200:
                # Some storage endpoints ignore Range. Never append a full response to a prefix.
                received = 0
                digest = hashlib.sha256()
            else:
                raise ValueError(f"Artifact download returned unexpected HTTP {response.status}")
            with destination.open("ab" if received else "wb") as output:
                while chunk := response.read1(CHUNK_BYTES):
                    received += len(chunk)
                    if received > expected_size:
                        raise TransferFailure("Downloaded bytes exceed the recorded artifact size")
                    digest.update(chunk)
                    output.write(chunk)
                    if received < expected_size and time.monotonic() >= deadline:
                        raise TransferFailure(
                            f"Artifact download exceeded its attempt deadline ({received}/{expected_size} bytes)",
                            resumable=True,
                        )
    except urllib.error.HTTPError as error:
        if error.code in (403, 429):
            # Only record a recognized throttle message. Blob errors may contain signed URLs.
            with error:
                body = error.read(4096).lower()
            phrase = next((text for text in ("api rate limit exceeded", "secondary rate limit")
                           if text.encode() in body), "")
            limit = GitHubAPIError("GET", "artifact download", status=error.code,
                                   headers=error.headers, message=phrase)
            if limit.rate_limited:
                raise limit from None
        if error.code == 408 or error.code >= 500:
            raise TransferFailure(f"Artifact download HTTP {error.code}", resumable=True) from None
        raise ValueError(f"Artifact download HTTP {error.code}; verify artifact access") from None
    except (urllib.error.URLError, http.client.HTTPException, socket.timeout, ConnectionError):
        # Do not include signed URLs, request headers or access tokens in diagnostics.
        raise TransferFailure("Artifact download was interrupted", resumable=True) from None
    if received != expected_size:
        raise TransferFailure(f"Incomplete artifact: received {received} of {expected_size} bytes",
                              resumable=True)
    actual = "sha256:" + digest.hexdigest()
    if artifact.get("digest") and actual != artifact["digest"]:
        raise TransferFailure("Artifact SHA256 differs from GitHub's recorded digest")
    print(f"Verified artifact {artifact['id']}: {received} bytes, {actual}", flush=True)


def unpack_verified(download, destination, archive_name=ARCHIVE_NAME, *, verify_gzip=True):
    """Check both archive layers before publishing the one expected payload atomically."""
    with zipfile.ZipFile(download) as bundle:
        if bundle.namelist() != [archive_name]:
            raise ValueError(f"Cloud test artifact must contain only {archive_name}")
        info = bundle.getinfo(archive_name)
        if info.is_dir() or info.flag_bits & 1:
            raise ValueError("Cloud test archive must be an ordinary unencrypted file")
        with bundle.open(info) as source, destination.open("wb") as output:
            shutil.copyfileobj(source, output, CHUNK_BYTES)
    # A valid ZIP digest cannot establish the producer's inner gzip is complete. Read through
    # its trailer too; a malformed published artifact is a hard error, not a download retry.
    if verify_gzip:
        with gzip.open(destination, "rb") as source:
            while source.read(CHUNK_BYTES):
                pass


def download_artifact(artifact, destination, token, *, attempts=ATTEMPTS,
                      timeout=ATTEMPT_SECONDS, wait=time.sleep, url=None, archive_name=ARCHIVE_NAME,
                      deadline=None, verify_gzip=True):
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    url = url or f"https://api.github.com/repos/{REPOSITORY}/actions/artifacts/{artifact['id']}/zip"
    if deadline is None:
        deadline = time.monotonic() + attempts * timeout + 60
    with tempfile.TemporaryDirectory(prefix=".cloud-test-download-", dir=destination.parent) as scratch:
        downloaded = Path(scratch) / "artifact.zip"
        for attempt in range(1, attempts + 1):
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Private artifact download reached its deadline")
                transfer(url, downloaded, artifact, token, timeout=min(timeout, remaining))
                break
            except (TransferFailure, GitHubAPIError) as error:
                # The immutable artifact ID and final digest still fence the complete payload.
                # Keep an interrupted prefix so a slow 3 GiB transfer can progress across attempts.
                if isinstance(error, TransferFailure) and not error.resumable:
                    downloaded.unlink(missing_ok=True)
                print(f"Artifact download attempt {attempt}/{attempts} failed: {error}", flush=True)
                if attempt == attempts:
                    raise TransferFailure("Cloud test artifact download exhausted its attempts") from None
                delay = (error.retry_delay(attempt - 1, time.time())
                         if isinstance(error, GitHubAPIError) else min(2 ** attempt, 10))
                if time.monotonic() + delay >= deadline:
                    raise TimeoutError("Next private artifact retry exceeds its deadline") from None
                print(f"Retrying artifact {artifact['id']} in {delay:.0f}s", flush=True)
                wait(delay)
        archive = Path(scratch) / archive_name
        unpack_verified(downloaded, archive, archive_name, verify_gzip=verify_gzip)
        archive.replace(destination)
    print(f"Published verified artifact: {destination}", flush=True)


def main():
    artifact = select_artifact(os.environ["SOURCE_SHA"], os.environ["PRIVATE_BUILD_RUN_ID"])
    destination = Path(os.environ["RUNNER_TEMP"]) / "cloud-test-binaries" / ARCHIVE_NAME
    download_artifact(artifact, destination, os.environ["GH_TOKEN"])


if __name__ == "__main__":
    try:
        main()
    except (ValueError, TransferFailure, OSError, EOFError, zipfile.BadZipFile) as error:
        # The selected exception messages do not contain API credentials or signed URLs.
        print(f"Cloud test artifact validation failed: {error}", file=sys.stderr)
        sys.exit(1)
