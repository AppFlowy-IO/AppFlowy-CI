"""Check the Flutter runner contract without installing any real SDKs."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


HELPER = Path(__file__).with_name("desktop_flutter_host.sh")


class FlutterHostTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="Flutter runner ")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.temp = self.root / "temp"
        self.temp.mkdir()
        self.sdk = self.root / "sdks/flutter-3.44.9"
        self.tools = self.root / "sdks/cargo-make-0.37.18"
        self.stub(self.root / "uname", "echo Linux x86_64")
        self.stub(self.root / "id", "echo 1000")
        self.stub(self.tools / "cargo-make", 'test "$*" = "make --version" && echo cargo-make 0.37.18')
        self.stub(self.sdk / "bin/flutter", "exit 1")
        self.stub(self.sdk / "bin/dart", "exit 1")
        self.version = self.sdk / "bin/cache/flutter.version.json"
        self.version.parent.mkdir()
        self.version.write_text('{"frameworkVersion":"3.44.9"}')
        self.env = dict(PATH=f"{self.root}:{os.environ['PATH']}", HOME=folder.name,
                        FLUTTER_VERSION="3.44.9", CARGO_MAKE_VERSION="0.37.18", RUNNER_TEMP=str(self.temp),
                        GITHUB_ENV=str(self.root / "env"), GITHUB_PATH=str(self.root / "path"))

    def stub(self, path, line):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n" + line + "\n")
        path.chmod(0o755)

    def test_only_sdk_and_pub_cache_are_shared(self):
        subprocess.run(["bash", HELPER], env=self.env, check=True)
        job = dict(line.split("=", 1) for line in (self.root / "env").read_text().splitlines())
        self.assertEqual(job["FLUTTER_ROOT"], str(self.sdk))
        self.assertTrue(Path(job["PUB_CACHE"]).is_relative_to(self.root / ".cache/desktop-flutter"))
        self.assertEqual((self.root / "path").read_text().splitlines(),
                         [str(self.root / ".cargo/bin"), str(self.tools), str(self.sdk / "bin")])
        for key in ("HOME", "TMPDIR", "CARGO_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME"):
            self.assertTrue(Path(job[key]).is_relative_to(self.temp), key)
        self.assertEqual(Path(job["HOME"]).stat().st_mode & 0o777, 0o700)

    def test_missing_or_wrong_tools_fail_before_export(self):
        for change in ({"FLUTTER_VERSION": "../bad"}, {"CARGO_MAKE_VERSION": "0.0.1"},
                       {"FLUTTER_VERSION": "3.44.8"}, {}):
            if not change:
                self.version.write_text('{"frameworkVersion":"3.44.8"}')
            result = subprocess.run(["bash", HELPER], env={**self.env, **change}, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((self.root / "env").exists())
            self.assertFalse((self.root / "path").exists())


if __name__ == "__main__":
    unittest.main()
