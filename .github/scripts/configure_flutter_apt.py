"""Configure package downloads on disposable GitHub-hosted Ubuntu runners."""

import argparse
from contextlib import suppress
import hashlib
import os
from pathlib import Path
import re
import signal
import subprocess
from tempfile import NamedTemporaryFile


# Runner images prefer a cloud-local archive: azure.archive.ubuntu.com on Azure and
# <region>.ec2.archive.ubuntu.com on AWS. Azure, us-east-2 and us-west-2 have each
# trickled packages for longer than the setup budget, and a lagging regional index
# also misses packages the preparation job resolved against the primary archive.
REGIONAL_RUNNER_ARCHIVE = re.compile(
    r"https?://(?:azure|[a-z]{2}(?:-[a-z]+)+-[0-9]+\.ec2)\.archive\.ubuntu\.com(?=/ubuntu(?:/|\s|$))"
)
FALLBACK_MIRRORS = (
    ("https://mirrors.edge.kernel.org/ubuntu/", 20),
    ("https://ftp.osuosl.org/pub/ubuntu/", 21),
)
# Use a dedicated archive directory so image cleanup hooks for the system
# cache cannot discard the packages before the preparation job uploads them.
ARCHIVES = Path("/var/cache/appflowy-flutter-apt")
NETWORK_CONFIG = """// Bound package downloads on GitHub-hosted runners.
Acquire::Retries "1";
Acquire::http::Timeout "20";
Acquire::https::Timeout "20";
"""
ARCHIVE_CONFIG = f'Dir::Cache::archives "{ARCHIVES}";\nAPT::Keep-Downloaded-Packages "true";\n'
# dpkg's table of architecture variants, such as Ubuntu 26.04's amd64v3 for amd64.
VARIANT_TABLE = Path("/usr/share/dpkg/varianttable")
# How apt-get download reports a requested package this runner's index cannot provide.
UNAVAILABLE_PACKAGE = re.compile(
    r"^E: (?:Unable to locate package|Can't select candidate version from package) ([^\s:]+)",
    re.MULTILINE,
)
MIRROR_PRIORITY = re.compile(r"(?<=\s)priority:[0-9]+(?=\s|$)")
# APT moves to another mirror only when a request fails; a mirror that keeps
# trickling bytes never fails. Two attempts must fit the 10-minute setup step.
FETCH_SECONDS = 240


def configure_apt(apt_root: Path, *, keep_archives: bool = True) -> int:
    # Keep suites, components, signatures and third-party repositories intact.
    # New runner images select their preferred archive via mirror+file, while
    # older images embed it in the APT source.
    sources = [apt_root / "sources.list", apt_root / "apt-mirrors.txt"]
    for extension in ("*.list", "*.sources"):
        sources.extend(sorted((apt_root / "sources.list.d").glob(extension)))

    changed = 0
    for source in sources:
        if not source.is_file():
            continue
        original = source.read_text()
        updated = REGIONAL_RUNNER_ARCHIVE.sub("https://archive.ubuntu.com", original)
        if source.name == "apt-mirrors.txt":
            urls = {line.split()[0].rstrip("/") for line in updated.splitlines()
                    if line.strip() and not line.lstrip().startswith("#")}
            if any(re.fullmatch(r"https?://(?:archive|security)\.ubuntu\.com/ubuntu", url)
                   for url in urls):
                # APT tries the next mirror on missing packages and connection errors. Keep the
                # image's existing preferences and let APT verify Ubuntu's signatures and hashes.
                missing = [f"{url}\tpriority:{priority}\n" for url, priority in FALLBACK_MIRRORS
                           if url.rstrip("/") not in urls]
                if missing:
                    updated = updated.rstrip("\n") + "\n" + "".join(missing)
        if updated != original:
            source.write_text(updated)
            changed += 1

    config = apt_root / "apt.conf.d/99zz-appflowy-network"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(NETWORK_CONFIG + (ARCHIVE_CONFIG if keep_archives else ""))
    return changed


def prefer_independent_mirror(apt_root: Path, *, apply: bool = True) -> str | None:
    """Try the non-Canonical fallback mirrors before every *.ubuntu.com mirror.

    Returns the mirror APT will try first afterwards, or None when there is none.
    """
    path = apt_root / "apt-mirrors.txt"
    if not path.is_file():
        return None
    lines = path.read_text().splitlines(keepends=True)
    ranked = []
    for line in lines:
        fields = line.split()
        if fields and not fields[0].startswith("#") and (priority := MIRROR_PRIORITY.search(line)):
            ranked.append((int(priority[0].removeprefix("priority:")), fields[0]))
    # archive.ubuntu.com, security.ubuntu.com and the regional archives are served
    # by Canonical; retrying one of them after another rarely changes the outcome.
    canonical = {url for _, url in ranked if re.match(r"https?://([^/]+\.)?ubuntu\.com/", url)}
    independent = sorted((priority, url) for priority, url in ranked if url not in canonical)
    if not canonical or not independent or independent[0][0] < min(
            priority for priority, url in ranked if url in canonical):
        return None
    if apply:
        last = f"priority:{max(priority for priority, _ in ranked) + 1}"
        path.write_text("".join(MIRROR_PRIORITY.sub(last, line)
                                if line.split() and line.split()[0] in canonical else line
                                for line in lines))
    return independent[0][1]


def run_apt(arguments: list[str], seconds: int | None) -> int | None:
    """Run apt-get; return its status, or None after stopping it at the deadline."""
    # A separate session lets the deadline stop APT's download methods as well.
    process = subprocess.Popen(["apt-get", *arguments], start_new_session=True)
    try:
        return process.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        for signum, grace in ((signal.SIGTERM, 15), (signal.SIGKILL, None)):
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signum)
            try:
                process.wait(timeout=grace)
                break
            except subprocess.TimeoutExpired:
                continue
        return None


def fetch(arguments: list[str], apt_root: Path = Path("/etc/apt"), seconds: int = FETCH_SECONDS) -> int:
    """Run a download-only apt-get command, retrying once on an independent mirror."""
    fallback = prefer_independent_mirror(apt_root, apply=False)
    # Without another mirror to try, only the step's own timeout bounds APT, as before.
    status = run_apt(arguments, seconds if fallback else None)
    if status == 0:
        return 0
    reason = f"did not finish within {seconds} seconds" if status is None else f"exited with status {status}"
    if fallback:
        prefer_independent_mirror(apt_root)
        # APT writes straight to the inherited descriptor; flush so this line precedes the retry's output.
        print(f"::warning::apt-get {arguments[0]} {reason}; retrying with {fallback} first", flush=True)
        status = run_apt(arguments, None)
        if status == 0:
            return 0
        reason = f"exited with status {status} on {fallback}"
    print(f"::error::apt-get {arguments[0]} {reason}", flush=True)
    return 1


def dpkg_architectures(table: Path = VARIANT_TABLE) -> dict[str, str]:
    """Map dpkg architecture variants to the architecture APT selects them for."""
    try:
        lines = table.read_text().splitlines()
    except OSError:  # Releases before Ubuntu 26.04 have no architecture variants.
        return {}
    return {fields[0]: fields[1] for fields in map(str.split, lines)
            if len(fields) >= 2 and not fields[0].startswith("#")}


def candidate_uris(packages: set[str]) -> subprocess.CompletedProcess:
    # --print-uris reads the authenticated local index without downloading or installing anything.
    return subprocess.run(
        ["apt-get", "-qq", "--print-uris", "-o", "Acquire::ForceHash=SHA256",
         "download", *sorted(packages)],
        text=True, capture_output=True, check=False, env={**os.environ, "LC_ALL": "C"},
    )


def restore_archives(seed: Path, destination: Path, variant_table: Path = VARIANT_TABLE) -> int:
    """Reuse packages whose name, size and SHA-256 match this runner's APT index."""
    architectures = dpkg_architectures(variant_table)
    packages = set()
    for archive in seed.glob("*.deb"):
        # APT names cached packages <name>_<version>_<architecture>.deb. Package names have
        # no underscores, versions can contain an encoded epoch, and on Ubuntu 26.04 the
        # architecture is the variant APT chose (bsdutils_1%3a2.41.3-3ubuntu2.4_amd64v3.deb).
        # `apt-get download` only accepts the dpkg architecture: bsdutils:amd64.
        parts = re.fullmatch(r"([a-z0-9][a-z0-9+.-]*)_[^/\s_]+_([a-z0-9-]+)\.deb", archive.name)
        if parts and archive.is_file() and not archive.is_symlink():
            packages.add(f"{parts[1]}:{architectures.get(parts[2], parts[2])}")
    if not packages:
        return 0

    index = candidate_uris(packages)
    missing = set(UNAVAILABLE_PACKAGE.findall(index.stderr or "")) if index.returncode else set()
    unknown = {package for package in packages if package.split(":")[0] in missing}
    if unknown and unknown != packages:
        # One package missing from this runner's index must not discard the whole seed.
        print(f"::warning::APT has no candidate for {len(unknown)} prepared archives: "
              + ", ".join(sorted(unknown)[:5]))
        index = candidate_uris(packages - unknown)
    if index.returncode:
        print("::warning::APT could not match the preparation package set. Using repository downloads.")
        print("\n".join((index.stderr or "").splitlines()[:5]))
        return 0

    restored = 0
    for line in index.stdout.splitlines():
        fields = line.split()
        if len(fields) != 4:
            continue
        _, name, size, checksum = fields
        if (Path(name).name != name or not name.endswith(".deb") or not size.isdecimal()
                or not re.fullmatch(r"SHA256:[0-9a-f]{64}", checksum)):
            continue
        source = seed / name
        if source.is_symlink() or not source.is_file() or source.stat().st_size != int(size):
            continue
        # APT can reuse a file already in its archive by size. Publish only the
        # bytes we hashed, even if the incoming file changes during the copy.
        digest = hashlib.sha256()
        with source.open("rb") as incoming, NamedTemporaryFile(dir=destination, delete=False) as staged:
            temporary = Path(staged.name)
            try:
                while chunk := incoming.read(1024 * 1024):
                    digest.update(chunk)
                    staged.write(chunk)
                if digest.hexdigest() == checksum.removeprefix("SHA256:"):
                    staged.flush()
                    temporary.chmod(0o644)
                    temporary.replace(destination / name)
                    restored += 1
            finally:
                temporary.unlink(missing_ok=True)
    if restored == 0:
        print(f"::warning::None of the {len(packages)} prepared Ubuntu packages matched this runner's index")
    return restored


if __name__ == "__main__":
    # This script owns only an ephemeral CI runner's settings. Local tests call
    # configure_apt with a temporary directory instead of modifying /etc/apt.
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_OS") != "Linux":
        raise SystemExit("APT configuration is only for GitHub Linux runners")
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--network-only", action="store_true", help="Use the runner's existing package cache")
    mode.add_argument("--restore", type=Path, metavar="DIRECTORY")
    mode.add_argument("--fetch", nargs=argparse.REMAINDER, metavar="APT_GET_ARGUMENT",
                      help="Run `apt-get update` or a --download-only install with a mirror retry")
    args = parser.parse_args()
    if args.fetch is not None:
        # Only downloads are safe to stop at the deadline; never interrupt dpkg.
        if args.fetch != ["update"] and not (args.fetch[:1] == ["install"] and "--download-only" in args.fetch):
            parser.error("--fetch accepts only `update` or `install --download-only ...`")
        raise SystemExit(fetch(args.fetch))
    if not args.network_only:
        ARCHIVES.mkdir(mode=0o755, parents=True, exist_ok=True)
    if args.restore is None:
        changed = configure_apt(Path("/etc/apt"), keep_archives=not args.network_only)
        print(f"Configured APT downloads and updated {changed} Ubuntu source files")
    else:
        print(f"Reused {restore_archives(args.restore, ARCHIVES)} verified Ubuntu packages")
