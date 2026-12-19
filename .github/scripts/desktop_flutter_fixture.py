"""Build a synthetic Linux smoke bundle or exercise it on a public runner."""

import argparse
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tarfile
import tempfile
from urllib.error import HTTPError

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from verify_desktop_flutter import APP, FFI, PLUGIN, Client


FLUTTER_VERSION = "3.44.9"


class Probe(Client):
    def expect_refusal(self, status):
        try:
            with self._request("bundle"):
                raise RuntimeError("Unexpected second download")
        except HTTPError as error:
            error.close()
            if error.code != status:
                raise RuntimeError(f"Expected refusal {status}, received {error.code}") from None

    def _download(self, archive, *, ios=False):
        receipt = super()._download(archive, ios=ios)
        self.expect_refusal(409)
        print("A fresh GitHub token from the same job cannot replay its download.")
        return receipt


def transfer(archive, destination):
    from desktop_bundle_oidc import GitHubIdentity
    from desktop_bundle_server import Bundle, consume, serving

    ref = os.environ["GITHUB_REF"]
    if ref != "refs/heads/ci/desktop-synthetic":
        raise ValueError("Expected the synthetic branch")
    with consume(archive) as stream:
        bundle = Bundle(stream, smoke=True)
        # Synthetic discovery uses a fixed plan and never needs the generated archive.
        bundle.discover("synthetic-discovery")

        def identity(port):
            return GitHubIdentity(audience=Client(f"http://127.0.0.1:{port}", bundle.digest).audience,
                                  ref=ref, sha=os.environ["GITHUB_SHA"],
                                  run_id=os.environ["GITHUB_RUN_ID"], attempt=os.environ["GITHUB_RUN_ATTEMPT"])

        with serving(bundle, 0, identity) as port:
            client = Probe(f"http://127.0.0.1:{port}", bundle.digest)
            client.install(destination)
            if archive.exists() or not stream.closed or bundle.reason != "verified":
                raise RuntimeError("The last verified receipt did not delete the archive")
            client.expect_refusal(410)
            print("Archive deleted after verification, before Flutter tests.")


def pack(root, files, archive):
    # Pub also creates machine-specific files. Keep only explicitly selected regular files.
    staged = root.parent / "desktop.tar.gz"
    with tarfile.open(staged, "x:gz") as bundle:
        for name in sorted(files):
            path = root / name
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or path.resolve() != path or not info.st_size):
                raise ValueError(f"Invalid fixture file {name}")
            member = tarfile.TarInfo(name)
            member.size = info.st_size
            with path.open("rb") as source:
                if name in (FFI, PLUGIN):
                    header = source.read(64)
                    if (len(header) != 64 or header[:7] != b"\x7fELF\x02\x01\x01"
                            or header[16:20] != b"\x03\x00\x3e\x00"):
                        raise ValueError("Build the fixture with Linux x64 rustc")
                    source.seek(0)
                bundle.addfile(member, source)
    staged.chmod(0o600)
    # Publish atomically and fail if a concurrent builder already won the name.
    os.link(staged, archive)


def build_archive(archive, *, locked=True):
    parent = archive.parent.lstat()
    if (archive.name != "desktop.tar.gz" or not stat.S_ISDIR(parent.st_mode)
            or parent.st_uid != os.geteuid() or parent.st_mode & 0o077):
        raise ValueError("Expected desktop.tar.gz in an owner-only directory")
    if os.path.lexists(archive):
        raise FileExistsError(archive)

    with tempfile.TemporaryDirectory(dir=archive.parent) as temp:
        work = Path(temp).resolve()
        root = work / "input"
        # Keep package caches, credentials and Actions OIDC variables out of the fixture.
        env = {
            "PATH": os.environ["PATH"], "HOME": str(work), "PUB_CACHE": str(work / "pub"),
            "RUSTUP_HOME": os.environ.get("RUSTUP_HOME", str(Path.home() / ".rustup")),
            "CI": "true", "FLUTTER_SUPPRESS_ANALYTICS": "true",
        }
        app = root / APP
        (app / "lib").mkdir(parents=True)
        (app / "test").mkdir()
        (app / ".fvmrc").write_text(json.dumps({"flutter": FLUTTER_VERSION}))
        (app / "pubspec.yaml").write_text("""name: desktop_fixture
environment:
  sdk: ^3.6.0
dev_dependencies:
  flutter_test:
    sdk: flutter
""")
        (app / "lib/probe.dart").write_text("""import 'dart:ffi';

int probe(String path) {
  final library = DynamicLibrary.open(path);
  return library.lookupFunction<Int32 Function(), int Function()>('fixture_value')();
}
""")
        omitted = [f"test/{letter}_test.dart" for letter in "acdef"]
        (root / "private-tests.json").write_text(json.dumps(omitted))
        # File b is at index 1 in the original suite, even after omitting the other five.
        (app / "test/b_test.dart").write_text("""import 'dart:io';
import 'package:flutter_test/flutter_test.dart';
import 'package:desktop_fixture/probe.dart';

void main() {
  test('both prebuilt libraries survive staging and can be loaded', () {
    expect(Platform.environment.containsKey('ACTIONS_ID_TOKEN_REQUEST_TOKEN'), isFalse);
    expect(Platform.environment.containsKey('ACTIONS_ID_TOKEN_REQUEST_URL'), isFalse);
    expect(probe('.sandbox/libdart_ffi.so'), 42);
    expect(probe('packages/super_native_extensions/linux/libsuper_native_extensions.so'), 17);
  });
}
""")
        files = ["private-tests.json", APP + ".fvmrc", APP + "pubspec.yaml", APP + "lib/probe.dart",
                 APP + "test/b_test.dart", FFI, PLUGIN]
        # Tag runs enforce the lockfile. The loopback job installs Flutter after this step.
        if locked:
            version = subprocess.run(["flutter", "--version", "--machine"], cwd=app, env=env,
                                     check=True, capture_output=True, text=True)
            if json.loads(version.stdout)["frameworkVersion"] != FLUTTER_VERSION:
                raise ValueError(f"Expected Flutter {FLUTTER_VERSION}")
            subprocess.run(["flutter", "pub", "get"], cwd=app, env=env, check=True)
            files.append(APP + "pubspec.lock")

        for name, value in ((FFI, 42), (PLUGIN, 17)):
            target = root / name
            target.parent.mkdir(parents=True)
            source = '#[no_mangle] pub extern "C" fn fixture_value() -> i32 { %d }' % value
            subprocess.run(["rustc", "--crate-type=cdylib", "-C", "strip=symbols", "-o", target, "-"],
                           input=source, text=True, cwd=work, env=env, check=True)

        pack(root, files, archive)


def fixture(destination):
    with tempfile.TemporaryDirectory() as temp:
        archive = Path(temp) / "desktop.tar.gz"
        build_archive(archive, locked=False)
        transfer(archive, destination)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("destination", nargs="?", type=Path, help="Install the loopback fixture on a public runner")
    target.add_argument("--archive", type=Path, help="Build a standalone desktop.tar.gz for a Linux smoke run")
    args = parser.parse_args(argv)
    if args.archive:
        build_archive(args.archive)
    else:
        fixture(args.destination)


if __name__ == "__main__":
    main()
