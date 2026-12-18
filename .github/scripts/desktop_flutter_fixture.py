"""Exercise the bundle and FFI on a public runner using only generated test data."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
from urllib.error import HTTPError

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from desktop_bundle_oidc import GitHubIdentity
from desktop_bundle_server import Bundle, consume, serving
from verify_desktop_flutter import APP, FFI, PLUGIN, Client


class Probe(Client):
    def expect_refusal(self, status):
        try:
            with self._request("bundle"):
                raise RuntimeError("Unexpected second download")
        except HTTPError as error:
            error.close()
            if error.code != status:
                raise RuntimeError(f"Expected refusal {status}, received {error.code}") from None

    def _download(self, archive):
        receipt = super()._download(archive)
        self.expect_refusal(409)
        print("A fresh GitHub token from the same job cannot replay its download.")
        return receipt


def transfer(archive, destination):
    ref = os.environ["GITHUB_REF"]
    if ref != "refs/heads/ci/desktop-synthetic":
        raise ValueError("Expected the synthetic branch")
    with consume(archive) as stream:
        bundle = Bundle(stream, smoke=True)
        # Synthetic discovery uses a fixed plan and never needs the generated archive.
        bundle.discover("synthetic-discovery")

        def identity(port):
            return GitHubIdentity(audience=f"http://127.0.0.1:{port}{bundle.path}",
                                  ref=ref, sha=os.environ["GITHUB_SHA"],
                                  run_id=os.environ["GITHUB_RUN_ID"], attempt=os.environ["GITHUB_RUN_ATTEMPT"])

        with serving(bundle, 0, identity) as port:
            client = Probe(f"http://127.0.0.1:{port}", bundle.digest)
            client.install(destination)
            if archive.exists() or not stream.closed or bundle.reason != "verified":
                raise RuntimeError("The last verified receipt did not delete the archive")
            client.expect_refusal(410)
            print("Archive deleted after verification, before Flutter tests.")


def fixture(destination):
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp) / "input"
        app = root / APP
        (app / "lib").mkdir(parents=True)
        (app / "test").mkdir()
        (app / ".fvmrc").write_text('{"flutter": "3.44.9"}')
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
        for name, value in ((FFI, 42), (PLUGIN, 17)):
            target = root / name
            target.parent.mkdir(parents=True)
            source = '#[no_mangle] pub extern "C" fn fixture_value() -> i32 { %d }' % value
            subprocess.run(["rustc", "--crate-type=cdylib", "-C", "strip=symbols", "-o", target, "-"],
                           input=source, text=True, check=True)
        archive = root.parent / "desktop.tar.gz"
        with tarfile.open(archive, "w:gz") as bundle:
            for file in sorted(root.rglob("*")):
                if file.is_file():
                    bundle.add(file, arcname=file.relative_to(root), recursive=False)
        archive.chmod(0o600)
        transfer(archive, destination)


if __name__ == "__main__":
    fixture(Path(sys.argv[1]))
