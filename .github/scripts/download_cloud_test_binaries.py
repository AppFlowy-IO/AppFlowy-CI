#!/usr/bin/env python3
"""Download the exact private build's test archive before the existing restore checks run."""

from concurrent.futures import ThreadPoolExecutor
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
PARALLEL_THRESHOLD = 256 * CHUNK_BYTES
STREAMS = 4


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


def copy_response(response, output, length, deadline):
    written = 0
    while chunk := response.read1(CHUNK_BYTES):
        written += len(chunk)
        if written > length:
            raise TransferFailure("Downloaded bytes exceed the recorded artifact size")
        output.write(chunk)
        if written < length and time.monotonic() >= deadline:
            raise TransferFailure("Artifact download exceeded its attempt deadline", resumable=True)
    if written != length:
        raise TransferFailure(f"Incomplete artifact: received {written} of {length} bytes", resumable=True)


def parallel_transfer(first, destination, size, deadline):
    """Keep a contiguous prefix for retries, even if the other ranges finish out of order."""
    def bounds(index):
        return index * size // STREAMS, (index + 1) * size // STREAMS

    def checked_length(response, index):
        start, end = bounds(index)
        if response.status != 206 or response.headers.get("Content-Range") != f"bytes {start}-{end - 1}/{size}":
            raise ValueError("Artifact download returned an inconsistent byte range")
        return end - start

    def fetch(index):
        # Only the initial request needs GitHub authorization. Reuse the signed
        # blob URL for this attempt, without copying any headers from the API.
        start, end = bounds(index)
        request = urllib.request.Request(blob, headers={"Range": f"bytes={start}-{end - 1}"})
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TransferFailure("Artifact download exceeded its attempt deadline", resumable=True)
        path = Path(directory) / str(index)
        with urllib.request.build_opener(ArtifactRedirect()).open(request, timeout=min(30, remaining)) as response:
            if response.status == 200:
                raise TransferFailure("Blob ignored a follow-up range", resumable=True)
            with path.open("wb") as output:
                copy_response(response, output, checked_length(response, index), deadline)
        return path

    first_length = checked_length(first, 0)
    blob = first.geturl()
    with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
        with ThreadPoolExecutor(max_workers=STREAMS - 1) as workers, destination.open("wb") as output:
            parts = [workers.submit(fetch, i) for i in range(1, STREAMS)]
            copy_response(first, output, first_length, deadline)
            for part in parts:
                path = part.result()
                with path.open("rb") as source:
                    shutil.copyfileobj(source, output, CHUNK_BYTES)
                path.unlink()


def transfer(url, destination, artifact, token, *, timeout=ATTEMPT_SECONDS, parallel=False):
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
    elif parallel:
        request.add_header("Range", f"bytes=0-{expected_size // STREAMS - 1}")
    opener = urllib.request.build_opener(ArtifactRedirect())
    deadline = time.monotonic() + timeout
    try:
        with opener.open(request, timeout=min(timeout, 30)) as response:
            if response.status == 206 and parallel and not received:
                parallel_transfer(response, destination, expected_size, deadline)
            elif response.status == 206:
                expected_range = f"bytes {received}-{expected_size - 1}/{expected_size}"
                if not received or response.headers.get("Content-Range") != expected_range:
                    raise ValueError("Artifact download returned an inconsistent byte range")
                with destination.open("ab") as output:
                    copy_response(response, output, expected_size - received, deadline)
            elif response.status == 200:
                # Some storage endpoints ignore Range. Never append a full response to a prefix.
                with destination.open("wb") as output:
                    copy_response(response, output, expected_size, deadline)
            else:
                raise ValueError(f"Artifact download returned unexpected HTTP {response.status}")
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
    received = destination.stat().st_size
    if received != expected_size:
        raise TransferFailure(f"Incomplete artifact: received {received} of {expected_size} bytes",
                              resumable=True)
    digest = hashlib.sha256()
    with destination.open("rb") as data:
        while chunk := data.read(CHUNK_BYTES):
            digest.update(chunk)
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
                # Image downloads already run concurrently. Only split the large,
                # individually downloaded archives with a recorded GitHub digest.
                split = (attempt == 1 and artifact["size_in_bytes"] >= PARALLEL_THRESHOLD
                         and bool(artifact.get("digest"))
                         and archive_name in (ARCHIVE_NAME, "cloud-services.tar.gz", "cloud-member-tests.tar.gz"))
                transfer(url, downloaded, artifact, token, timeout=min(timeout, remaining), parallel=split)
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
