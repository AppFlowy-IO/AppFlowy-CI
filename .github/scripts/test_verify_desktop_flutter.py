"""Exercise the desktop bundle boundary with in-memory downloads and mock ELF headers."""

import contextlib
import hashlib
from io import BytesIO, StringIO
import os
from pathlib import Path
import runpy
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import URLError

import verify_desktop_flutter as verify


ASSET = "https://release-assets.githubusercontent.com/github-production-release-asset-1/demo?sig=fixture-only"
ELF = b"\x7fELF\x02\x01\x01" + bytes(9) + b"\x03\x00\x3e\x00" + bytes(44)


class VerifyDesktopFlutterTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.archive = self.root / "bundle.tar.gz"
        self.destination = self.root / "desktop"
        self.files = {
            verify.FFI: ELF, verify.PLUGIN: ELF, verify.APP + "pubspec.yaml": b"name: fixture",
            verify.APP + ".fvmrc": b'{"flutter":"3.4.5"}', "private-tests.json": b"[]",
            verify.CONTRACT: b"{}", "frontend/resources/demo.json": b"{}",
        }
        self.opener = self.enterContext(patch.object(verify.urllib.request, "build_opener"))
        self.request = self.opener.return_value.open
        self.openssl = self.enterContext(patch.object(verify.subprocess, "run"))

    def bundle(self, extra=None):
        with tarfile.open(self.archive, "w:gz") as archive:
            for name, data in self.files.items():
                entry = tarfile.TarInfo(name)
                entry.size = len(data)
                entry.mode = 0o777
                archive.addfile(entry, BytesIO(data))
            if extra:
                archive.addfile(extra)
        return hashlib.sha256(self.archive.read_bytes()).hexdigest()

    def test_matching_tags_install_only_verified_files_and_generate_fresh_tls(self):
        digest = self.bundle()
        for mode in ("test", "smoke"):
            env = {"GITHUB_REF": f"refs/tags/desktop_flutter_{mode}_{digest}", "DESKTOP_BUNDLE": ASSET}
            self.request.return_value = BytesIO(self.archive.read_bytes())
            target = self.root / mode
            with self.subTest(mode=mode), patch.dict(os.environ, env):
                verify.main(target)
                self.assertNotIn("DESKTOP_BUNDLE", os.environ)
                for name, data in self.files.items():
                    path = target / name
                    self.assertEqual(path.read_bytes(), data)
                    self.assertFalse(path.stat().st_mode & 0o111)
                self.assertEqual(self.openssl.call_args.args[0][:2], ["openssl", "req"])
                self.assertNotIn(ASSET, str(self.openssl.call_args))
        self.assertEqual(self.openssl.call_count, 2)

    def test_wrong_tag_checksum_and_existing_destination(self):
        digest = self.bundle()
        with patch.dict(os.environ, {"GITHUB_REF": "refs/heads/main", "DESKTOP_BUNDLE": ASSET}):
            with self.assertRaisesRegex(ValueError, "tag"):
                verify.main(self.destination)
        self.opener.assert_not_called()
        with self.assertRaisesRegex(ValueError, "checksum"):
            verify.unpack(self.archive, self.destination, "0" * 64)
        self.openssl.assert_not_called()
        self.assertFalse(self.destination.exists())
        self.destination.mkdir()
        with self.assertRaises(FileExistsError):
            verify.unpack(self.archive, self.destination, digest)
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_rejects_traversal_links_duplicate_members_and_forbidden_inputs(self):
        paths = ["../../escape", str(self.root / "escape"), verify.FFI] + [
            verify.APP + name for name in (
                "../escape", "lib\\escape", "rust/src/lib.rs", "lib/other.rs", "Cargo.toml", "Cargo.lock",
                "target/binary", "cargokit/tool", ".git/config", ".env", "test/cert.pem", "test/key.key",
                "keys/demo.p12", "id_rsa", "keys/Credentials.json", "service-account.json",
                "google-services.json", "firebase.json", "linux/other.so", "linux/other.so.1",
            )
        ]
        for path in paths:
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "archive member"):
                verify.unpack(self.archive, self.destination, self.bundle(tarfile.TarInfo(path)))
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE):
            entry = tarfile.TarInfo(verify.APP + "lib/link")
            entry.type, entry.linkname = kind, verify.FFI
            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, "archive member"):
                verify.unpack(self.archive, self.destination, self.bundle(entry))
        self.assertFalse((self.root / "escape").exists())
        self.assertFalse(self.destination.exists())
        self.openssl.assert_not_called()

    def test_rejects_missing_or_invalid_shared_libraries(self):
        for name in (verify.FFI, verify.PLUGIN):
            for data in (None, ELF[:20], bytes(64), ELF[:16] + b"\x02" + ELF[17:],
                         ELF[:18] + b"\xb7" + ELF[19:]):
                with self.subTest(name=name, data=data), patch.dict(self.files):
                    del self.files[name]
                    if data is not None:
                        self.files[name] = data
                    with self.assertRaises(ValueError):
                        verify.unpack(self.archive, self.destination, self.bundle())
        self.assertFalse(self.destination.exists())

    def test_download_and_total_expansion_are_bounded(self):
        digest = self.bundle()
        with patch.object(verify, "MAX_DOWNLOAD", 4):
            self.request.return_value = BytesIO(b"12345")
            with self.assertRaisesRegex(ValueError, "Oversized download"):
                verify.download(ASSET, self.root / "download")
            with self.assertRaisesRegex(ValueError, "Oversized archive"):
                verify.unpack(self.archive, self.destination, digest)
        with patch.object(verify, "MAX_EXPANDED", sum(map(len, self.files.values())) - 1):
            with self.assertRaisesRegex(ValueError, "archive member"):
                verify.unpack(self.archive, self.destination, digest)
        self.assertFalse(self.destination.exists())

    def test_only_https_release_assets_with_query_and_no_redirects(self):
        for url in (ASSET.replace("https:", "http:"), ASSET.replace(".com/", ".com.invalid/"),
                    ASSET.replace(".com/", ".com@other.invalid/"), ASSET.split("?")[0],
                    ASSET.replace("github-production-release-asset-", "other-")):
            with self.subTest(url=url), self.assertRaises(ValueError):
                verify.download(url, self.root / "bad")
        self.opener.assert_not_called()
        self.request.return_value = BytesIO(b"fixture")
        verify.download(ASSET, self.root / "good")
        handler, = self.opener.call_args.args
        self.assertIsNone(handler().redirect_request(None, None, 302, "", {}, "https://other.invalid/"))

    def test_command_failure_never_prints_the_signed_url(self):
        self.request.side_effect = URLError(ASSET)
        output = StringIO()
        env = {"GITHUB_REF": "refs/tags/desktop_flutter_test_" + "a" * 64, "DESKTOP_BUNDLE": ASSET}
        with patch.dict(os.environ, env), patch.object(sys, "argv", ["verify", str(self.destination)]), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(output), \
                self.assertRaises(SystemExit) as error:
            runpy.run_path(verify.__file__, run_name="__main__")
        self.request.assert_called_once()
        self.assertNotRegex(output.getvalue() + str(error.exception), r"https?://|fixture-only|githubusercontent")
        self.assertFalse(self.destination.exists())


if __name__ == "__main__":
    unittest.main()
