"""Cover the two synthetic fixture modes without invoking SDKs or contacting GitHub."""

import json
import os
from pathlib import Path
import stat
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import desktop_flutter_fixture as fixture
from desktop_bundle_server import Bundle, consume
from verify_desktop_flutter import APP, FFI, PLUGIN


ELF = b"\x7fELF\x02\x01\x01" + bytes(9) + b"\x03\x00\x3e\x00" + bytes(44)


class DesktopFlutterFixtureTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.archive = self.directory / "desktop.tar.gz"
        self.version = "3.44.9"
        self.elf = ELF
        self.enterContext(patch.dict(os.environ, GH_TOKEN="private", ACTIONS_ID_TOKEN_REQUEST_TOKEN="private"))
        self.commands = self.enterContext(patch.object(subprocess, "run", side_effect=self.sdk))

    def sdk(self, command, *, cwd, env, check, **kwargs):
        self.assertTrue(check)
        self.assertNotIn("GH_TOKEN", env)
        self.assertNotIn("ACTIONS_ID_TOKEN_REQUEST_TOKEN", env)
        home = Path(env["HOME"])
        self.assertNotEqual(home, Path.home())
        self.assertTrue(cwd.is_relative_to(home))
        self.assertTrue(Path(env["PUB_CACHE"]).is_relative_to(home))
        if command == ["flutter", "--version", "--machine"]:
            return subprocess.CompletedProcess(command, 0, json.dumps({"frameworkVersion": self.version}))
        if command == ["flutter", "pub", "get"]:
            (cwd / "pubspec.lock").write_text("packages: {}")
            (cwd / ".dart_tool").mkdir()
            (cwd / ".dart_tool/package_config.json").write_text("private")
            (cwd / "cache").symlink_to(home)
            return
        self.assertEqual(command[0], "rustc")
        output = command[command.index("-o") + 1]
        self.assertIn("42" if output.name == "libdart_ffi.so" else "17", kwargs["input"])
        output.write_bytes(self.elf)

    def test_standalone_smoke_archive_is_private_locked_and_consumable(self):
        with patch.object(fixture, "transfer") as transfer:
            fixture.main(["--archive", str(self.archive)])
            transfer.assert_not_called()
        self.assertEqual(list(self.directory.iterdir()), [self.archive])
        self.assertEqual(stat.S_IMODE(self.archive.stat().st_mode), 0o600)
        with tarfile.open(self.archive) as bundle:
            self.assertEqual(set(bundle.getnames()), {
                "private-tests.json", FFI, PLUGIN, APP + ".fvmrc", APP + "lib/probe.dart",
                APP + "test/b_test.dart", APP + "pubspec.yaml", APP + "pubspec.lock",
            })
            self.assertTrue(all(item.isfile() and not item.uname and not item.gname for item in bundle))
            self.assertEqual(bundle.extractfile(APP + "pubspec.lock").read(), b"packages: {}")
        with consume(self.archive) as stream:
            self.assertEqual(Bundle(stream, smoke=True).plan, {"flutter": "3.44.9", "runners": []})

    def test_loopback_binds_both_sides_to_the_same_audience_and_retires_archive(self):
        target = self.directory / "desktop"

        def verifier(*, audience, **kwargs):
            def verify(token):
                if token != audience:
                    raise ValueError("Wrong test audience")
                return "123"
            return verify

        with patch.dict(os.environ, GITHUB_REF="refs/heads/ci/desktop-synthetic", GITHUB_SHA="a" * 40,
                        GITHUB_RUN_ID="123", GITHUB_RUN_ATTEMPT="1"), \
                patch("desktop_bundle_oidc.GitHubIdentity", side_effect=verifier), \
                patch.object(fixture.Probe, "_identity", lambda client, deadline: client.audience):
            fixture.build_archive(self.archive)
            with patch.object(subprocess, "run"):
                fixture.transfer(self.archive, target)
        self.assertTrue((target / FFI).is_file())
        self.assertFalse(self.archive.exists())

    def test_loopback_transfers_without_flutter_installed(self):
        def transfer(archive, target):
            self.assertEqual(target, Path("desktop"))
            with tarfile.open(archive) as bundle:
                self.assertNotIn(APP + "pubspec.lock", bundle.getnames())
                self.assertEqual(bundle.extractfile(FFI).read(), ELF)

        with patch.object(fixture, "transfer", side_effect=transfer) as deliver:
            fixture.main(["desktop"])
            deliver.assert_called_once()
        self.assertEqual([call.args[0][0] for call in self.commands.call_args_list], ["rustc", "rustc"])

    def test_rejects_public_directory_and_existing_destinations_before_build(self):
        self.directory.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "owner-only"):
            fixture.build_archive(self.archive)
        self.directory.chmod(0o700)
        self.archive.write_bytes(b"first")
        with self.assertRaises(FileExistsError):
            fixture.build_archive(self.archive)
        self.assertEqual(self.archive.read_bytes(), b"first")
        self.archive.unlink()
        self.archive.symlink_to("missing")
        with self.assertRaises(FileExistsError):
            fixture.build_archive(self.archive)
        self.commands.assert_not_called()

    def test_invalid_toolchain_or_link_does_not_publish_a_partial_archive(self):
        self.version = "3.44.8"
        with self.assertRaisesRegex(ValueError, "3.44.9"):
            fixture.build_archive(self.archive)
        self.version = "3.44.9"
        self.elf = b"wrong architecture"
        with self.assertRaisesRegex(ValueError, "Linux x64"):
            fixture.build_archive(self.archive)
        self.elf = ELF

        def linked_lock(command, **kwargs):
            result = self.sdk(command, **kwargs)
            if command == ["flutter", "pub", "get"]:
                lock = kwargs["cwd"] / "pubspec.lock"
                lock.unlink()
                lock.symlink_to("pubspec.yaml")
            return result

        self.commands.side_effect = linked_lock
        with self.assertRaisesRegex(ValueError, "pubspec.lock"):
            fixture.build_archive(self.archive)
        self.assertEqual(list(self.directory.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
