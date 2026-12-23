"""Unpack a digest-bound Flutter test bundle without trusting its paths or metadata."""

import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


APP = "frontend/appflowy_flutter/"
FFI = APP + "linux/flutter/dart_ffi/libdart_ffi.so"
PLUGIN = APP + "packages/super_native_extensions/linux/libsuper_native_extensions.so"
IOS_LIBRARIES = {
    APP + "packages/appflowy_backend/ios/libdart_ffi.a",
    APP + "packages/super_native_extensions/ios/libsuper_native_extensions.a",
}
CONTRACT = "frontend/rust-lib/integration-test/pdf_export_contract.json"
# The workspace import tests load ZIPs through rootBundle. Accept only the two
# normalized Markdown/CSV fixtures, independently of the outer bundle digest.
NOTION = APP + "assets/test/workspaces/notion_import/"
IMPORT_FIXTURES = {
    NOTION + "Workspace_document_databases.zip": "791e3938c956049fb7f09d9a4be5c329736a4a6d4d402d89dbc8365f6aca349d",
    NOTION + "metion_all_db_case.zip": "077c5a299bbd9c111a533e171e0d326a0b78c915a834c9deeea4e26525cf7523",
}
MAX_DOWNLOAD = 512 << 20
MAX_EXPANDED = 2 << 30
# An archive can stall while other workers share the same uplink. Allow
# progress on the original connections only. Never replay a consumed claim.
# A connection that loses the same packet again doubles its pause each time.
TRANSFER_IDLE_SECONDS = 300
# A connection sends slower after each lost packet. The service's uplink loses
# some, so a worker reads its archive in equal parts over parallel connections.
PARTS = 8


def allowed(name, *, ios=False):
    path = Path(name)
    if (not name or "\\" in name or path.is_absolute() or ".." in path.parts
            or path.as_posix() != name or any(ord(c) < 32 for c in name)):
        return False
    if name in {CONTRACT, "private-tests.json", "LICENSE",
                "frontend/scripts/tool/apply_dashboard_translations.py"}:
        return True
    if not name.startswith((APP, "frontend/resources/")):
        return False
    if name in (IOS_LIBRARIES if ios else (FFI, PLUGIN)) or name in IMPORT_FIXTURES:
        return True
    # Apple runners can have case-insensitive filesystems.
    return (not any(p.startswith(".") and p != ".fvmrc" for p in path.parts)
            and not {"rust", "cargokit", "target", "rust-lib", "build"}.intersection(p.lower() for p in path.parts)
            and path.name.lower() not in {"cargo.toml", "cargo.lock", "credentials.json", "id_rsa",
                                          "service-account.json", "google-services.json", "firebase.json",
                                          "googleservice-info.plist"}
            and ".so." not in path.name.lower()
            and path.suffix.lower() not in {".rs", ".rlib", ".a", ".so", ".dylib", ".exe",
                                            ".dll", ".pem", ".env", ".key", ".p12", ".zip", ".jks",
                                            ".p8", ".mobileprovision", ".cer", ".pfx", ".keychain-db"})


def check_simulator_library(path):
    # The Linux controller runs this check before delivery without Apple's lipo tool.
    size = path.stat().st_size
    with path.open("rb") as lib:
        if lib.read(8) != b"\xca\xfe\xba\xbe\x00\x00\x00\x02":
            raise ValueError("Expected a universal simulator library")
        table = lib.read(40)
        if len(table) != 40:
            raise ValueError("Incomplete universal library header")
        arches = {0x0100000C, 0x01000007}  # CPU_TYPE_ARM64 and CPU_TYPE_X86_64
        end = 48
        for cpu, _, offset, length, _ in sorted(struct.iter_unpack(">IIIII", table), key=lambda row: row[2]):
            if cpu not in arches or offset < end or length <= 8 or offset + length > size:
                raise ValueError("Invalid simulator library architecture or bounds")
            lib.seek(offset)
            if lib.read(8) != b"!<arch>\n":
                raise ValueError("Expected a static archive per architecture")
            arches.remove(cpu)
            end = offset + length


def check_linux(root):
    for name in (FFI, PLUGIN):
        with (root / name).open("rb") as library:
            header = library.read(64)
        if (len(header) != 64 or header[:7] != b"\x7fELF\x02\x01\x01"
                or header[16:20] != b"\x03\x00\x3e\x00"):
            raise ValueError("Invalid Linux x64 shared library")
    # Never ship a private key. This test uses only a disposable loopback certificate.
    tls = root / APP / "test/fixtures/database_recovery_proxy"
    tls.mkdir(exist_ok=True, parents=True)
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", "loopback-key.pem", "-out", "loopback-cert.pem",
                    "-days", "2", "-subj", "/CN=localhost/O=AppFlowy test fixture",
                    "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1,IP:::1"],
                   cwd=tls, check=True, stderr=subprocess.DEVNULL)


def unpack(archive, destination, digest, *, ios=False):
    if archive.stat().st_size > MAX_DOWNLOAD:
        raise ValueError("Oversized archive")
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise ValueError("Archive checksum mismatch")
    # Copy only regular files into a fresh directory. Never restore links, modes or owners.
    seen = set()
    remaining = MAX_EXPANDED
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        root = Path(temp) / "project"
        with tarfile.open(archive, "r|*") as bundle:
            for member in bundle:
                if (not member.isfile() or member.issparse() or member.size < 0
                        or member.size > remaining or len(seen) >= 40000
                        or member.name in seen or not allowed(member.name, ios=ios)):
                    raise ValueError("Invalid archive member")
                seen.add(member.name)
                remaining -= member.size
                target = root / member.name
                target.parent.mkdir(exist_ok=True, parents=True)
                with bundle.extractfile(member) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output)
                if member.name in IMPORT_FIXTURES:
                    expected = IMPORT_FIXTURES[member.name]
                    if member.size > 16384 or hashlib.sha256(target.read_bytes()).hexdigest() != expected:
                        raise ValueError("Unreviewed workspace import fixture")
        required = {APP + "pubspec.yaml", APP + ".fvmrc", "private-tests.json"}
        required.update(IOS_LIBRARIES if ios else (FFI, PLUGIN))
        if not required <= seen:
            raise ValueError("Incomplete project")
        if os.environ.get("CLOUD_TEST_SUITE") == "workspace" and not IMPORT_FIXTURES.keys() <= seen:
            raise ValueError("Missing workspace import fixture")
        if ios:
            for name in IOS_LIBRARIES:
                check_simulator_library(root / name)
        else:
            check_linux(root)
        if destination.exists() or destination.is_symlink():
            raise FileExistsError("Project already exists")
        root.rename(destination)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def read_json(response):
    data = response.read(65537)
    if response.status != 200 or len(data) > 65536:
        raise ValueError("Invalid JSON response")
    result = json.loads(data)
    if not isinstance(result, dict):
        raise ValueError("Expected a JSON object")
    return result


def failure_category(error):
    """Only fixed labels and HTTP status codes can reach public logs."""
    if isinstance(error, urllib.error.HTTPError) and type(error.code) is int and 100 <= error.code <= 599:
        return f"HTTP {error.code}"
    if isinstance(error, urllib.error.URLError):
        error = error.reason
    for kind, label in (
        (ssl.SSLCertVerificationError, "TLS certificate"),
        (ssl.SSLError, "TLS connection"),
        (socket.gaierror, "DNS"),
        (TimeoutError, "timeout"),
        (ConnectionError, "connection"),
        (OSError, "I/O"),
        (ValueError, "validation"),
        (KeyError, "missing field"),
    ):
        if isinstance(error, kind):
            return label
    return "unexpected error"


class Client:
    """Use a fresh job identity for each operation. Never follow bearer redirects."""

    def __init__(self, origin, digest):
        port = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})", origin)
        fixture = port and int(port[1]) <= 65535 and os.environ.get("GITHUB_REF") == "refs/heads/ci/desktop-synthetic"
        secure = len(origin) <= 261 and re.fullmatch(
            r"https://(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]", origin)
        if not (fixture or secure):
            raise ValueError("Expected a bare HTTPS bundle origin")
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("Invalid archive digest")
        self.digest = digest
        self.endpoint = f"{origin}/v1/{digest}"
        # Bind the audience to the exact origin and archive without putting
        # a long, percent-encoded URL in the Actions identity request.
        key = hashlib.sha256(self.endpoint.encode("ascii")).digest()
        self.audience = "appflowy-ci-" + base64.urlsafe_b64encode(key).decode("ascii").rstrip("=")
        self.phase = "project metadata"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)

    @classmethod
    def from_env(cls):
        ref = re.fullmatch(r"refs/tags/desktop_flutter_(?:smoke|test)_([0-9a-f]{64})",
                           os.environ.get("GITHUB_REF", ""))
        if not ref:
            raise ValueError("Expected an archive tag")
        return cls(os.environ["DESKTOP_BUNDLE_ORIGIN"], ref[1])

    def _open(self, request, timeout, deadline):
        if deadline is not None:
            timeout = min(timeout, deadline - time.monotonic())
            if timeout <= 0:
                raise TimeoutError("Bundle plan unavailable")
        return self.opener.open(request, timeout=timeout)

    def _identity(self, deadline):
        self.phase = "GitHub identity endpoint"
        url = os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"]
        parsed = urllib.parse.urlsplit(url)
        if (parsed.scheme != "https" or parsed.fragment
                or not re.fullmatch(r"[a-z0-9.-]+\.actions\.githubusercontent\.com(?::443)?", parsed.netloc)):
            raise ValueError("Invalid Actions identity endpoint")
        # Match the canonical HTTPS authority used by the Actions toolkit.
        url = parsed._replace(netloc=parsed.hostname).geturl()
        query = urllib.parse.urlencode({"audience": self.audience})
        auth = "Bearer " + os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]
        self.phase = "GitHub identity request"
        # Request JSON explicitly, as the Actions toolkit's OIDC client does.
        headers = {"Authorization": auth, "Accept": "application/json", "User-Agent": "AppFlowy-CI"}
        request = urllib.request.Request(url + ("&" if parsed.query else "?") + query, headers=headers)
        with self._open(request, 15, deadline) as response:
            token = read_json(response)["value"]
        if not isinstance(token, str) or not token or any(c.isspace() for c in token):
            raise ValueError("Missing job identity")
        return token

    def _request(self, operation, receipt=None, deadline=None, token=None):
        headers = {"Authorization": "Bearer " + (token or self._identity(deadline))}
        if not operation.startswith("part-"):
            self.phase = {"plan": "plan", "ios": "iOS download", "bundle": "Linux download",
                          "fixture": "fixture download", "verified": "receipt"}[operation]
        if receipt:
            headers["X-Bundle-Receipt"] = receipt
        if operation == "bundle" and os.environ.get("DESKTOP_TURN"):
            headers["X-Bundle-Turn"] = os.environ["DESKTOP_TURN"]
        request = urllib.request.Request(f"{self.endpoint}/{operation}", headers=headers,
                                         data=b"" if receipt else None)
        timeout = 90 if operation in {"plan", "verified"} else TRANSFER_IDLE_SECONDS
        return self._open(request, timeout, deadline)

    def plan(self):
        # The private controller learns the run ID after the tag push. Only this
        # read can wait for startup. A failed bundle transfer may have consumed its claim.
        deadline = time.monotonic() + 90
        while True:
            try:
                with self._request("plan", deadline=deadline) as response:
                    return read_json(response)
            except urllib.error.HTTPError as error:
                if error.code not in (502, 503, 504):
                    raise
                error.close()
            except urllib.error.URLError as error:
                if not isinstance(error.reason, (ConnectionError, TimeoutError, socket.gaierror)):
                    raise
            except (ConnectionError, TimeoutError):
                pass
            if time.monotonic() + 3 >= deadline:
                raise TimeoutError("Bundle plan unavailable")
            time.sleep(3)

    @staticmethod
    def _accept(response, limit):
        sizes = response.headers.get_all("Content-Length", [])
        receipts = response.headers.get_all("X-Bundle-Receipt", [])
        if (response.status != 200 or "Transfer-Encoding" in response.headers
                or len(sizes) != 1 or not re.fullmatch(r"[1-9][0-9]{0,8}", sizes[0])
                or int(sizes[0]) > limit or len(receipts) != 1
                or not re.fullmatch(r"[0-9a-f]{64}", receipts[0])):
            raise ValueError("Invalid bundle response")
        return int(sizes[0]), receipts[0]

    @staticmethod
    def _save(response, output, offset, size, failed):
        while chunk := response.read(256 * 1024):
            if failed.is_set():
                return  # Another part reports the reason.
            if len(chunk) > size:
                raise ValueError("Oversized download")
            os.pwrite(output.fileno(), chunk, offset)
            offset += len(chunk)
            size -= len(chunk)
        if size:
            raise ValueError("Incomplete download")

    def _claim(self, operation, receipt):
        """Return the first part and the identity for the others. 429 means that other workers go first."""
        waiting = False
        while True:
            token = self._identity(None)
            try:
                return self._request(operation, receipt, token=token), token
            except urllib.error.HTTPError as error:
                if error.code != 429:
                    raise
                error.close()
            if not waiting:
                waiting = True
                print("Waiting for other workers to finish their downloads.", flush=True)
            time.sleep(1)

    def _download(self, archive, *, receipt=None, ios=False):
        # The claim answers with the first part. Its receipt opens each other part once.
        first, token = self._claim("fixture" if receipt else "ios" if ios else "bundle", receipt)
        failed = threading.Event()
        with first, archive.open("xb") as output:
            step, receipt = self._accept(first, -(-MAX_DOWNLOAD // PARTS))

            def fetch(part):
                try:
                    if part == 0:
                        return self._save(first, output, 0, step, failed)
                    with self._request(f"part-{part}", receipt, token=token) as response:
                        size, _ = self._accept(response, step)
                        self._save(response, output, part * step, size, failed)
                except BaseException:
                    failed.set()
                    raise

            with ThreadPoolExecutor(PARTS) as pool:
                for transfer in [pool.submit(fetch, part) for part in range(PARTS)]:
                    transfer.result()
        return receipt

    def _install_cloud(self, temp, receipt, destination):
        from desktop_public_fixture import TEMPLATE_SIZE, prepare

        # Only a worker that finished its first download may request this
        # separate stream. The replacement receipt covers both digests.
        payload = temp / "cloud"
        receipt = self._download(payload, receipt=receipt)
        self.phase = "fixture verification"
        archive, template = temp / "fixture.tar", temp / "template"
        with payload.open("rb") as stream, archive.open("xb") as target:
            template.write_bytes(stream.read(TEMPLATE_SIZE))
            shutil.copyfileobj(stream, target)
        payload.unlink()
        prepare(archive, template, destination)
        archive.unlink()
        return receipt

    def install(self, destination, *, cloud=None, ios=False):
        with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
            archive = Path(temp) / "desktop.tar"
            receipt = self._download(archive, ios=ios)
            self.phase = "project verification"
            project = Path(temp) / "verified"
            unpack(archive, project, self.digest, ios=ios)
            archive.unlink()
            if destination.exists() or destination.is_symlink():
                raise FileExistsError("Project already exists")
            if cloud is not None:
                receipt = self._install_cloud(Path(temp), receipt, cloud)
            # The last receipt deletes the shared copy. Confirm only after full validation.
            with self._request("verified", receipt) as response:
                if response.status != 204:
                    raise ValueError("Bundle acknowledgement failed")
            self.phase = "project installation"
            project.rename(destination)


if __name__ == "__main__":
    client = None
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        cloud = Path(os.environ["RUNNER_TEMP"]) / "cloud" if os.environ.get("CLOUD_TEST_SUITE") else None
        client = Client.from_env()
        client.install(Path(sys.argv[1]), cloud=cloud, ios=os.environ.get("RUNNER_OS") == "macOS")
    except Exception as error:
        # Identity URLs, bearer tokens, receipts and archive paths must stay out of public logs.
        phase = client.phase if client else "client configuration"
        sys.exit(f"Desktop transfer failed at {phase} ({failure_category(error)}).")
