"""Install the caller's pinned seed data without checking out a Server repository."""

import hashlib
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile


PACKAGE = "ghcr.io/appflowy-io/desktop-ci-fixture"


def install(archive, digest, target, template):
    if hashlib.sha256(archive.read_bytes()).hexdigest() != digest:
        raise ValueError("Desktop fixture does not match the reviewed digest")
    target.mkdir(mode=0o700)
    # Only new regular files are allowed. In particular no archive link can
    # redirect a subsequent write into a source checkout or a runner setting.
    with tarfile.open(archive, "r:") as bundle:
        for member in bundle:
            path = Path(member.name)
            if not member.isfile() or path.is_absolute() or ".." in path.parts:
                raise ValueError("Unsafe entry in Desktop fixture")
            file = target / path
            file.parent.mkdir(parents=True, exist_ok=True)
            # Docker bind mounts the init directory itself. PostgreSQL drops
            # root before listing its scripts, even on runners with umask 077.
            file.parent.chmod(0o755)
            with bundle.extractfile(member) as source, file.open("xb") as output:
                shutil.copyfileobj(source, output)
            file.chmod(0o755 if member.mode & 0o111 else 0o644)
    if (not (target / "docker-compose-ci.yml").is_file()
            or not re.fullmatch("[0-9a-f]{40}", (target / "fixture-revision").read_text().strip())
            or len(list((target / "backup").glob("af_server_*.zip"))) != 1):
        raise ValueError("Incomplete Desktop test fixture")

    with (target / "deploy.env").open("x") as env:
        os.fchmod(env.fileno(), 0o600)
        env.write(template.read_text().rstrip() + "\n")
        env.write(f"GOTRUE_JWT_SECRET={secrets.token_hex(32)}\n")
    # Nginx requires both files even for HTTP-only jobs. Flutter later installs
    # its own trusted certificate for the HTTPS suite.
    tls = target / "nginx/ssl"
    tls.mkdir()
    subprocess.run([
        "openssl", "req", "-x509", "-nodes", "-newkey", "rsa:2048", "-days", "2",
        "-subj", "/CN=localhost", "-keyout", str(tls / "private_key.key"),
        "-out", str(tls / "certificate.crt"),
    ], check=True, stderr=subprocess.PIPE)


def main(destination):
    if destination not in ("AppFlowy-Cloud-Premium", ".mobile-cloud"):
        raise ValueError("Unrecognized Desktop Compose directory")
    token = os.environ.pop("PACKAGE_TOKEN")
    root = Path(os.environ["GITHUB_WORKSPACE"])
    config = root / ".github/desktop-ci"
    pin = config / "fixture.sha256"
    if not pin.is_file():
        raise ValueError("This Desktop revision needs the private CI fixture pin. Update from main.")
    digest = pin.read_text().strip()
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("Expected one SHA-256 for the private Desktop fixture")
    with tempfile.TemporaryDirectory(dir=os.environ["RUNNER_TEMP"]) as folder:
        archive = Path(folder) / "fixture.tar"
        subprocess.run([
            "oras", "blob", "fetch", "--username", os.environ["GITHUB_ACTOR"], "--password-stdin",
            "--output", str(archive), f"{PACKAGE}@sha256:{digest}",
        ], input=token.encode(), check=True)
        install(archive, digest, root / destination, config / "cloud.env.template")


if __name__ == "__main__":
    main(sys.argv[1])
