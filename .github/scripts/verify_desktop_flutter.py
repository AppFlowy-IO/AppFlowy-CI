"""Unpack a digest-bound Linux test bundle without trusting its paths or metadata."""

import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request


APP = "frontend/appflowy_flutter/"
FFI = APP + "linux/flutter/dart_ffi/libdart_ffi.so"
PLUGIN = APP + "packages/super_native_extensions/linux/libsuper_native_extensions.so"
CONTRACT = "frontend/rust-lib/integration-test/pdf_export_contract.json"
MAX_DOWNLOAD = 512 << 20
MAX_EXPANDED = 2 << 30


def allowed(name):
    path = Path(name)
    if (not name or "\\" in name or path.is_absolute() or ".." in path.parts
            or path.as_posix() != name or any(ord(c) < 32 for c in name)):
        return False
    if name in {CONTRACT, "private-tests.json", "LICENSE",
                "frontend/scripts/tool/apply_dashboard_translations.py"}:
        return True
    if not name.startswith((APP, "frontend/resources/")):
        return False
    if name in (FFI, PLUGIN):
        return True
    return (not any(p.startswith(".") and p != ".fvmrc" for p in path.parts)
            and not {"rust", "cargokit", "target", "rust-lib", "build"}.intersection(path.parts)
            and path.name.lower() not in {"cargo.toml", "cargo.lock", "credentials.json", "id_rsa",
                                          "service-account.json", "google-services.json", "firebase.json"}
            and ".so." not in path.name.lower()
            and path.suffix.lower() not in {".rs", ".rlib", ".a", ".so", ".dylib", ".exe",
                                            ".dll", ".pem", ".env", ".key", ".p12", ".zip", ".jks"})


def unpack(archive, destination, digest):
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
        with tarfile.open(archive, "r|gz") as bundle:
            for member in bundle:
                if (not member.isfile() or member.issparse() or member.size < 0
                        or member.size > remaining or len(seen) >= 40000
                        or member.name in seen or not allowed(member.name)):
                    raise ValueError("Invalid archive member")
                seen.add(member.name)
                remaining -= member.size
                target = root / member.name
                target.parent.mkdir(exist_ok=True, parents=True)
                with bundle.extractfile(member) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output)
        if not {FFI, PLUGIN, APP + "pubspec.yaml", APP + ".fvmrc", "private-tests.json"} <= seen:
            raise ValueError("Incomplete project")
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
        if destination.exists() or destination.is_symlink():
            raise FileExistsError("Project already exists")
        root.rename(destination)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def download(url, output):
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme != "https" or parsed.netloc != "release-assets.githubusercontent.com"
            or not parsed.path.startswith("/github-production-release-asset-") or not parsed.query):
        raise ValueError("Expected a short-lived GitHub asset URL")
    with urllib.request.build_opener(NoRedirect).open(url, timeout=90) as source, output.open("xb") as stream:
        while chunk := source.read(1 << 20):
            if stream.tell() + len(chunk) > MAX_DOWNLOAD:
                raise ValueError("Oversized download")
            stream.write(chunk)


def main(destination):
    ref = re.fullmatch(r"refs/tags/desktop_flutter_(?:smoke|test)_([0-9a-f]{64})",
                       os.environ.get("GITHUB_REF", ""))
    if not ref:
        raise ValueError("Expected an archive tag")
    url = os.environ.pop("DESKTOP_BUNDLE", "")
    with tempfile.TemporaryDirectory() as temp:
        archive = Path(temp) / "desktop.tar.gz"
        download(url, archive)
        unpack(archive, destination, ref[1])


if __name__ == "__main__":
    try:
        main(Path(sys.argv[1]))
    except Exception:
        # HTTP errors can include signed query strings. Keep errors and private paths out of logs.
        sys.exit("Could not retrieve or verify the temporary Desktop test project.")
