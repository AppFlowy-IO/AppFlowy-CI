"""Exercise the Flutter bundle boundary with in-memory downloads and native headers."""

import contextlib
from email.message import Message
import hashlib
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import runpy
import ssl
import struct
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

import verify_desktop_flutter as verify


ORIGIN = "https://broker.example.org"
IDENTITY = "https://pipelines.actions.githubusercontent.com/demo/idtoken?api-version=2.0"
RECEIPT = "c" * 64
ELF = b"\x7fELF\x02\x01\x01" + bytes(9) + b"\x03\x00\x3e\x00" + bytes(44)
PARTS = verify.PARTS


def response(data=b"", status=200, **headers):
    result = BytesIO(data)
    result.status = status
    result.headers = Message()
    for key, value in headers.items():
        result.headers[key] = value
    return result


def identity(value="test-job"):
    return response(json.dumps({"value": value}).encode())


def download(data, receipt=RECEIPT, size=None):
    return response(data, **{"Content-Length": str(len(data) if size is None else size), "X-Bundle-Receipt": receipt})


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
        self.enterContext(patch.object(verify, "PARTS", 1))
        self.enterContext(patch.dict(os.environ, DESKTOP_BUNDLE_ORIGIN=ORIGIN,
                                     ACTIONS_ID_TOKEN_REQUEST_URL=IDENTITY,
                                     ACTIONS_ID_TOKEN_REQUEST_TOKEN="test-runner"))

    def bundle(self, extra=None, compression="gz"):
        with tarfile.open(self.archive, "w:" + compression) as archive:
            for name, data in self.files.items():
                entry = tarfile.TarInfo(name)
                entry.size = len(data)
                entry.mode = 0o777
                archive.addfile(entry, BytesIO(data))
            if extra:
                archive.addfile(extra)
        return hashlib.sha256(self.archive.read_bytes()).hexdigest()

    def test_matching_tags_verify_files_before_sending_receipt_with_fresh_identity(self):
        digest = self.bundle()
        endpoint = f"{ORIGIN}/v1/{digest}"
        audience = verify.Client(ORIGIN, digest).audience
        self.assertRegex(audience, r"^appflowy-ci-[a-zA-Z0-9_-]{43}$")
        self.assertNotEqual(audience, verify.Client(ORIGIN, "1" * 64).audience)
        self.assertNotEqual(audience, verify.Client("https://another.example.org", digest).audience)
        for mode in ("test", "smoke"):
            env = {"GITHUB_REF": f"refs/tags/desktop_flutter_{mode}_{digest}"}
            self.request.reset_mock()
            self.request.side_effect = [identity("first"), download(self.archive.read_bytes()),
                                        identity("second"), response(status=204)]
            target = self.root / mode
            with self.subTest(mode=mode), patch.dict(os.environ, env):
                verify.Client.from_env().install(target)
                initial, get, fresh, ack = [call.args[0] for call in self.request.call_args_list]
                self.assertEqual([call.kwargs["timeout"] for call in self.request.call_args_list],
                                 [15, verify.TRANSFER_IDLE_SECONDS, 15, 90])
                for auth in (initial, fresh):
                    self.assertEqual(parse_qs(urlsplit(auth.full_url).query), {
                        "api-version": ["2.0"], "audience": [audience]})
                    self.assertEqual(auth.get_header("Authorization"), "Bearer test-runner")
                    self.assertEqual(auth.get_header("Accept"), "application/json")
                    self.assertEqual(auth.get_header("User-agent"), "AppFlowy-CI")
                self.assertEqual((get.get_method(), get.full_url), ("GET", endpoint + "/bundle"))
                self.assertEqual(get.get_header("Authorization"), "Bearer first")
                self.assertEqual((ack.get_method(), ack.full_url), ("POST", endpoint + "/verified"))
                self.assertEqual(ack.data, b"")
                self.assertEqual(ack.get_header("Authorization"), "Bearer second")
                self.assertEqual(ack.get_header("X-bundle-receipt"), RECEIPT)
                for name, data in self.files.items():
                    path = target / name
                    self.assertEqual(path.read_bytes(), data)
                    self.assertFalse(path.stat().st_mode & 0o111)
                self.assertEqual(self.openssl.call_args.args[0][:2], ["openssl", "req"])
                self.assertNotIn(RECEIPT, str(self.openssl.call_args))
        self.assertEqual(self.openssl.call_count, 2)

    def test_unpacks_an_xz_package(self):
        verify.unpack(self.archive, self.destination, self.bundle(compression="xz"))
        for name, data in self.files.items():
            self.assertEqual((self.destination / name).read_bytes(), data)

    def test_wrong_tag_checksum_and_existing_destination(self):
        digest = self.bundle()
        with patch.dict(os.environ, {"GITHUB_REF": "refs/heads/main"}):
            with self.assertRaisesRegex(ValueError, "tag"):
                verify.Client.from_env()
        self.opener.assert_not_called()
        with self.assertRaisesRegex(ValueError, "checksum"):
            verify.unpack(self.archive, self.destination, "0" * 64)
        self.openssl.assert_not_called()
        self.assertFalse(self.destination.exists())
        self.destination.mkdir()
        with self.assertRaises(FileExistsError):
            verify.unpack(self.archive, self.destination, digest)
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_ios_requires_exactly_the_two_universal_libraries_and_no_linux_artifacts(self):
        for name in (verify.FFI, verify.PLUGIN):
            self.assertFalse(verify.allowed(name, ios=True))
            del self.files[name]
        for path in ("Package.a", "ios/Runner/GoogleService-Info.plist", "ios/Cert.p8", "ios/profile.mobileprovision",
                     "ios/Cert.pfx", "ios/Runner/Signing.CER", "ios/Key.keychain-db", "Rust/file.swift"):
            self.assertFalse(verify.allowed(verify.APP + path, ios=True))
        libraries = {verify.APP + "packages/appflowy_backend/ios/libdart_ffi.a",
                     verify.APP + "packages/super_native_extensions/ios/libsuper_native_extensions.a"}
        header = struct.pack(">II", 0xCAFEBABE, 2)
        arm = struct.pack(">IIIII", 0x0100000C, 0, 48, 16, 3)
        intel = struct.pack(">IIIII", 0x01000007, 3, 64, 16, 3)
        overlap = struct.pack(">IIIII", 0x01000007, 3, 56, 16, 3)
        duplicate = struct.pack(">IIIII", 0x0100000C, 0, 64, 16, 3)
        slices = b"!<arch>\n" + bytes(8)
        universal = header + arm + intel + slices * 2
        for name in libraries:
            self.assertFalse(verify.allowed(name))
            with self.assertRaisesRegex(ValueError, "Incomplete project"):
                verify.unpack(self.archive, self.destination, self.bundle(), ios=True)
            self.files[name] = universal
        for invalid in (ELF, slices, header, header + arm + duplicate + slices * 2, universal[:-1],
                        header + arm + intel + bytes(32), header + arm + overlap + slices * 2):
            self.files[name] = invalid
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                verify.unpack(self.archive, self.destination, self.bundle(), ios=True)
            self.assertFalse(self.destination.exists())
        self.files[name] = universal
        digest = self.bundle()
        self.request.side_effect = [identity(), download(self.archive.read_bytes())]
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            verify.Client(ORIGIN, "0" * 64).install(self.destination, ios=True)
        self.assertFalse(self.destination.exists())
        self.request.reset_mock()
        self.request.side_effect = [identity(), download(self.archive.read_bytes()), identity(), response(status=204)]
        verify.Client(ORIGIN, digest).install(self.destination, ios=True)
        get, ack = [call.args[0] for call in self.request.call_args_list[1::2]]
        self.assertEqual(get.full_url, f"{ORIGIN}/v1/{digest}/ios")
        self.assertEqual(ack.get_header("X-bundle-receipt"), RECEIPT)
        self.openssl.assert_not_called()
        for name in libraries:
            self.assertEqual((self.destination / name).read_bytes(), universal)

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

    def test_workspace_zips_require_exact_paths_and_reviewed_content(self):
        self.enterContext(patch.dict(os.environ, CLOUD_TEST_SUITE="workspace"))
        with self.assertRaisesRegex(ValueError, "Missing workspace import fixture"):
            verify.unpack(self.archive, self.destination, self.bundle())
        for name in ("other.zip", "workspace_document_databases.zip", "../metion_all_db_case.zip"):
            self.assertFalse(verify.allowed(verify.NOTION + name))
        self.assertEqual(set(verify.IMPORT_FIXTURES), {
            verify.NOTION + "Workspace_document_databases.zip", verify.NOTION + "metion_all_db_case.zip",
        })
        for path in verify.IMPORT_FIXTURES:
            self.files[path] = b"temporary test fixture"
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "import fixture"):
                verify.unpack(self.archive, self.destination, self.bundle())
            self.assertFalse(self.destination.exists())
            del self.files[path]
        approved = {p: hashlib.sha256(p.encode()).hexdigest() for p in verify.IMPORT_FIXTURES}
        with patch.dict(verify.IMPORT_FIXTURES, approved):
            self.files.update({p: p.encode() for p in approved})
            verify.unpack(self.archive, self.destination, self.bundle())
            for name in approved:
                self.assertEqual((self.destination / name).read_bytes(), name.encode())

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
            self.request.side_effect = [identity(), download(b"12345")]
            with self.assertRaisesRegex(ValueError, "Invalid bundle"):
                verify.Client(ORIGIN, digest).install(self.destination)
            self.assertEqual(self.request.call_count, 2)
            with self.assertRaisesRegex(ValueError, "Oversized archive"):
                verify.unpack(self.archive, self.destination, digest)
        with patch.object(verify, "MAX_EXPANDED", sum(map(len, self.files.values())) - 1):
            with self.assertRaisesRegex(ValueError, "archive member"):
                verify.unpack(self.archive, self.destination, digest)
        self.assertFalse(self.destination.exists())

    def test_only_bare_https_origins_or_synthetic_loopback_no_redirects(self):
        digest = "a" * 64
        loopback = "http://127.0.0.1:8000"
        with patch.dict(os.environ, GITHUB_REF=f"refs/tags/desktop_flutter_test_{digest}"):
            for origin in (loopback, "https://127.0.0.1", "https://name@host.example", "http://broker.example",
                           ORIGIN + "/", ORIGIN + ":443", ORIGIN + "/other", ORIGIN + "?foo", ORIGIN + "#x"):
                with self.subTest(origin=origin), self.assertRaises(ValueError):
                    verify.Client(origin, digest)
        with patch.dict(os.environ, GITHUB_REF="refs/heads/ci/desktop-synthetic"):
            verify.Client(loopback, digest)
            for invalid in ("http://localhost:8000", "http://127.0.0.1:99999", "http://192.168.1.1:8000"):
                with self.assertRaises(ValueError):
                    verify.Client(invalid, digest)
        self.assertIsNone(verify.NoRedirect().redirect_request(None, None, 302, "", {}, ORIGIN))
        self.assertIn(verify.NoRedirect, self.opener.call_args.args)
        with patch.dict(os.environ, ACTIONS_ID_TOKEN_REQUEST_URL="https://other.invalid/"):
            with self.assertRaisesRegex(ValueError, "identity endpoint"):
                verify.Client(ORIGIN, digest).plan()
        self.request.assert_not_called()

    def test_invalid_or_truncated_downloads_never_acknowledged(self):
        digest = self.bundle()
        data = self.archive.read_bytes()
        client = verify.Client(ORIGIN, digest)
        for body in (download(data, receipt="invalid"), download(data, size=len(data) + 1),
                     download(data, size=len(data) - 1), download(b"wrong checksum"), response(data)):
            self.request.reset_mock()
            self.request.side_effect = [identity(), body]
            with self.assertRaises(ValueError):
                client.install(self.destination)
            self.assertEqual(self.request.call_count, 2)
            self.assertFalse(self.destination.exists())
        self.openssl.assert_not_called()

    def test_joins_the_parts_of_several_connections(self):
        digest = self.bundle()
        data = self.archive.read_bytes()
        step = -(-len(data) // 3)

        def serve(request, timeout):
            operation = request.full_url.rpartition("/")[2]
            part = {"bundle": 0, "part-1": 1, "part-2": 2}.get(operation)
            if part is None:
                return response(status=204) if operation == "verified" else identity(f"job-{len(calls)}")
            calls.append((operation, request.get_header("Authorization"), request.get_header("X-bundle-receipt")))
            if operation == broken:
                raise HTTPError(ORIGIN, 409, "denied", {}, None)
            return download(data[part * step:(part + 1) * step] + (b"x" * step if operation == oversized else b""))

        self.request.side_effect = serve
        for broken, oversized, error in (("part-2", None, HTTPError), (None, "part-1", ValueError), (None, None, None)):
            calls = []
            self.request.reset_mock()
            with self.subTest(broken=broken, oversized=oversized), patch.object(verify, "PARTS", 3):
                client = verify.Client(ORIGIN, digest)
                if error:
                    with self.assertRaises(error):
                        client.install(self.destination)
                    self.assertFalse(self.destination.exists())
                    continue
                client.install(self.destination)
                # One identity covers the whole download. Only the receipt needs a fresh one.
                self.assertEqual(sorted(calls), [("bundle", "Bearer job-0", None), ("part-1", "Bearer job-0", RECEIPT),
                                                 ("part-2", "Bearer job-0", RECEIPT)])
                self.assertEqual(self.request.call_args.args[0].get_header("Authorization"), "Bearer job-3")
                for name, content in self.files.items():
                    self.assertEqual((self.destination / name).read_bytes(), content)

    def test_expired_and_duplicate_claims_are_not_retried(self):
        for status in (401, 403, 409, 410, 502, 503, 504):
            self.request.reset_mock()
            self.request.side_effect = [identity(), HTTPError(ORIGIN, status, "denied", {}, None)]
            with self.assertRaises(HTTPError) as error:
                verify.Client(ORIGIN, "a" * 64).install(self.destination)
            self.assertEqual(error.exception.code, status)
            self.assertEqual(self.request.call_count, 2)
        self.assertFalse(self.destination.exists())

    def test_failed_acknowledgement_does_not_install_files(self):
        client = verify.Client(ORIGIN, self.bundle())
        self.request.side_effect = [identity(), download(self.archive.read_bytes()), identity(), response(status=200)]
        with self.assertRaisesRegex(ValueError, "acknowledgement"):
            client.install(self.destination)
        self.openssl.assert_called_once()
        self.assertFalse(self.destination.exists())

    def test_plan_waits_for_startup_and_refreshes_tokens(self):
        client = verify.Client(ORIGIN, "a" * 64)
        plan = {"flutter": "3.44.9", "runners": [1, 2]}
        self.request.side_effect = [identity(), URLError(ConnectionRefusedError()),
                                    identity(), HTTPError(ORIGIN, 503, "starting", {}, None),
                                    identity("new"), response(json.dumps(plan).encode())]
        with patch.object(verify.time, "sleep") as sleep:
            self.assertEqual(client.plan(), plan)
        self.assertEqual(sleep.call_count, 2)
        sleep.assert_called_with(3)
        request = self.request.call_args.args[0]
        self.assertEqual(request.full_url, client.endpoint + "/plan")
        self.assertEqual(request.get_header("Authorization"), "Bearer new")

    def test_plan_is_bounded_and_does_not_retry_invalid_responses(self):
        client = verify.Client(ORIGIN, "a" * 64)
        with patch.object(verify.time, "sleep") as sleep:
            for bad in (response(b'["invalid"]'), response(b"{}" + b" " * 65535),
                        HTTPError(ORIGIN, 403, "denied", {}, None)):
                self.request.side_effect = [identity(), bad]
                with self.assertRaises((ValueError, HTTPError)):
                    client.plan()
            sleep.assert_not_called()
            self.request.side_effect = [identity(), HTTPError(ORIGIN, 502, "starting", {}, None)]
            with patch.object(verify.time, "monotonic", side_effect=[0, 1, 2, 88]):
                with self.assertRaises(TimeoutError):
                    client.plan()
            sleep.assert_not_called()

    def test_command_failure_never_prints_request_details(self):
        self.request.side_effect = [identity(), URLError(IDENTITY + RECEIPT)]
        output = StringIO()
        env = {"GITHUB_REF": "refs/tags/desktop_flutter_test_" + "a" * 64}
        with patch.dict(os.environ, env), patch.object(sys, "argv", ["verify", str(self.destination)]), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(output), \
                self.assertRaises(SystemExit) as error:
            runpy.run_path(verify.__file__, run_name="__main__")
        self.assertEqual(self.request.call_count, 2)
        self.assertIn("Linux download (unexpected error)", str(error.exception))
        self.assertNotRegex(output.getvalue() + str(error.exception), r"https?://|test-runner|test-job|" + RECEIPT)
        self.assertFalse(self.destination.exists())

    def test_identity_and_ios_failures_report_only_safe_categories(self):
        env = dict(RUNNER_OS="macOS", GITHUB_REF="refs/tags/desktop_flutter_test_" + "a" * 64)
        for replies, expected in (
            ([URLError(ssl.SSLCertVerificationError(IDENTITY))], "GitHub identity request (TLS certificate)"),
            ([identity(), HTTPError(ORIGIN, 403, RECEIPT, {}, None)], "iOS download (HTTP 403)"),
            ([identity(), *(download(b"invalid") for _ in range(PARTS))], "project verification (validation)"),
        ):
            self.request.side_effect = replies
            with self.subTest(expected=expected), patch.dict(os.environ, env), \
                    patch.object(sys, "argv", ["verify", str(self.destination)]), self.assertRaises(SystemExit) as error:
                runpy.run_path(verify.__file__, run_name="__main__")
            self.assertEqual(str(error.exception), f"Desktop transfer failed at {expected}.")


if __name__ == "__main__":
    unittest.main()
