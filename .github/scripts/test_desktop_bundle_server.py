"""Check the single-use archive lifecycle without opening a listener or contacting GitHub."""

from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from cryptography.hazmat.primitives.asymmetric import rsa
import jwt

import desktop_bundle_oidc as oidc
import desktop_bundle_server as server
import verify_desktop_flutter as verify


SHA = "a" * 40
RUN = {"id": 12345, "run_attempt": 1, "head_sha": SHA, "event": "push",
       "path": ".github/workflows/desktop_flutter_public.yml", "status": "in_progress", "conclusion": None}


class DesktopBundleTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.archive = Path(temp.name) / "desktop.tar.gz"
        self.now = 0

    def bundle(self, runners=()):
        with tarfile.open(self.archive, "w:gz") as tar:
            files = [(".fvmrc", b'{"flutter":"3.44.9"}')]
            files.extend((f"integration_test/desktop_runner_{i}.dart", b"") for i in runners)
            elf = b"\x7fELF\x02\x01\x01" + bytes(9) + b"\x03\x00\x3e\x00" + bytes(44)
            for path, data in ((verify.FFI, elf), (verify.PLUGIN, elf), ("private-tests.json", b"[]"),
                               (server.APP + "pubspec.yaml", b"name: fixture")):
                entry = tarfile.TarInfo(path)
                entry.size = len(data)
                tar.addfile(entry, io.BytesIO(data))
            for name, data in files:
                entry = tarfile.TarInfo(server.APP + name)
                entry.size = len(data)
                tar.addfile(entry, io.BytesIO(data))
        self.archive.chmod(0o600)
        self.raw = self.archive.read_bytes()
        stream = self.enterContext(server.consume(self.archive))
        self.assertFalse(self.archive.exists())
        self.assertEqual(os.fstat(stream.fileno()).st_nlink, 0)
        return server.Bundle(stream, smoke=not runners, clock=lambda: self.now)

    def denied(self, status, action, *args):
        with self.assertRaises(server.Denied) as error:
            action(*args)
        self.assertEqual(error.exception.args, (status,))

    def test_consumes_only_an_owner_private_single_link(self):
        target = self.archive.with_name("original")
        target.write_bytes(b"private")
        target.chmod(0o600)
        for link in (self.archive.symlink_to, self.archive.hardlink_to):
            link(target)
            with self.assertRaises(ValueError):
                server.consume(self.archive)
            self.archive.unlink()
        target.rename(self.archive)
        self.archive.chmod(0o644)
        with self.assertRaises(ValueError):
            server.consume(self.archive)
        self.assertEqual(self.archive.read_bytes(), b"private")

    def test_only_last_verified_job_retires_full_bundle(self):
        bundle = self.bundle(range(26, 0, -1))
        identity = oidc.GitHubIdentity(audience="https://example.invalid" + bundle.path,
                                       ref="refs/tags/desktop_flutter_test_" + bundle.digest,
                                       sha=SHA, run_id="12345", attempt="1")
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.enterContext(patch.object(oidc, "_signing_keys", return_value={"test": key.public_key()}))
        now = int(time.time())

        def signed(check, stage):
            claims = identity.claims | identity.ids | {
                "iss": oidc.ISSUER, "aud": identity.audience, "sub": "test",
                "iat": now, "nbf": now, "exp": now + 300, "check_run_id": check, "jti": f"{stage}-{check}",
            }
            return identity(jwt.encode(claims, key, algorithm="RS256", headers={"kid": "test"}))

        self.denied(403, bundle.claim, signed(1, "before-plan"))
        plan = bundle.discover(signed(99, "plan"))
        self.assertEqual(plan, {"flutter": "3.44.9", "runners": list(range(1, 27))})
        self.assertEqual(bundle.expected, 31)
        self.denied(403, bundle.claim, signed(99, "download"))
        self.denied(403, bundle.discover, signed(1, "plan"))
        for check in range(1, 32):
            job = signed(check, "download")
            receipt = bundle.claim(job)
            self.denied(409, bundle.claim, signed(check, "refreshed"))
            self.denied(403, bundle.confirm, job, receipt)
            output = io.BytesIO()
            bundle.send(job, output)
            self.assertEqual(output.getvalue(), self.raw)
            self.denied(403, bundle.confirm, job, "bad")
            if check > 1:
                self.denied(403, bundle.confirm, job, previous)
            if check == 31:
                self.denied(409, bundle.claim, signed(32, "overflow"))
            self.assertFalse(bundle.stream.closed)
            bundle.confirm(signed(check, "verified"), receipt)
            if check < 31:
                bundle.confirm(job, receipt)
            self.assertEqual(len(bundle.verified), check)
            previous = receipt
        self.assertTrue(bundle.stream.closed)
        self.assertEqual(bundle.reason, "verified")
        self.denied(410, bundle.claim, job)

    def test_simultaneous_claims_have_one_winner(self):
        bundle = self.bundle()
        bundle.discover("1")
        gate = threading.Barrier(8, timeout=5)

        def claim():
            gate.wait()
            try:
                return bundle.claim("2")
            except server.Denied as error:
                return error.args[0]

        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(claim) for _ in range(8)]
            results = [future.result() for future in futures]
        self.assertEqual(results.count(409), 7)
        receipt, = [value for value in results if value != 409]
        bundle.send("2", io.BytesIO())
        bundle.confirm("2", receipt)
        self.assertTrue(bundle.stream.closed)

    @patch.dict(os.environ, GITHUB_REF="refs/heads/ci/desktop-synthetic", no_proxy="127.0.0.1")
    def test_parallel_http_workers_retire_archive_before_tests_start(self):
        bundle = self.bundle(range(1, 27))
        with server.serving(bundle, 0, lambda port: lambda token: token) as port:
            def worker(index):
                client = verify.Client(f"http://127.0.0.1:{port}", bundle.digest)
                # JWT validation has separate tests. Here the socket and receipt protocol are real.
                client._identity = lambda deadline: str(index)
                return client

            self.assertEqual(worker(1).plan(), bundle.plan)

            def install(index):
                target = self.archive.parent / str(index)
                worker(index).install(target)
                self.assertTrue((target / verify.FFI).is_file())
                self.assertFalse(any(target.rglob("*.tar.gz")))

            with patch.object(verify.subprocess, "run"), ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(install, range(2, 32)))
                self.assertEqual(len(bundle.verified), 30)
                self.assertFalse(bundle.stream.closed)
                with self.assertRaises(HTTPError) as replay:
                    worker(2).install(self.archive.parent / "replay")
                self.assertEqual(replay.exception.code, 409)
                replay.exception.close()
                install(32)
                self.assertTrue(bundle.stream.closed)
                self.assertEqual(bundle.reason, "verified")
                with self.assertRaises(HTTPError) as retired:
                    worker(33).install(self.archive.parent / "again")
                self.assertEqual(retired.exception.code, 410)
                retired.exception.close()

    def test_interrupted_transfer_cannot_confirm_or_replay(self):
        bundle = self.bundle()
        bundle.discover("1")
        receipt = bundle.claim("2")
        output = Mock()
        output.write.side_effect = BrokenPipeError
        with self.assertRaises(BrokenPipeError):
            bundle.send("2", output)
        self.denied(403, bundle.confirm, "2", receipt)
        self.denied(409, bundle.claim, "2")
        self.now = 1800
        self.denied(410, bundle.discover, "1")
        self.assertTrue(bundle.stream.closed)
        self.assertEqual(bundle.reason, "expired")

    def test_idle_bundle_expires_without_traffic(self):
        bundle = self.bundle()
        self.assertEqual(bundle.deadline, 1800)
        self.now = bundle.deadline
        active = Mock(return_value=False)
        server.monitor(bundle, active, interval=1)
        active.assert_not_called()
        self.assertEqual(bundle.reason, "expired")
        self.assertTrue(bundle.stream.closed)

    @patch.dict(os.environ, GH_TOKEN="private-controller")
    @patch.object(server.urllib.request, "build_opener")
    def test_cancel_or_changed_run_stops_downloads(self, opener):
        get = opener.return_value.open
        for changed in ({"status": "completed", "conclusion": "cancelled"}, {"run_attempt": 2},
                        {"head_sha": "b" * 40}, {"event": "pull_request"}, {"path": "another.yml"}):
            with self.subTest(changed=changed):
                bundle = self.bundle()
                get.side_effect = [io.BytesIO(json.dumps(data).encode()) for data in (RUN, RUN | changed)]
                server.monitor(bundle, lambda: server.run_active("12345", "1", SHA), interval=0)
                request = get.call_args.args[0]
                self.assertEqual(request.full_url, "https://api.github.com/repos/AppFlowy-IO/AppFlowy-CI/actions/runs/12345")
                self.assertEqual(request.get_header("Authorization"), "Bearer private-controller")
                self.assertIs(opener.call_args.args[0], server.NoRedirect)
                self.assertTrue(bundle.stream.closed)
                self.assertEqual(bundle.reason, "cancelled")
                self.denied(410, bundle.claim, "2")

    @patch.dict(os.environ, GH_TOKEN="private-controller")
    @patch.object(server.urllib.request, "build_opener", side_effect=TimeoutError)
    def test_failed_github_poll_retires_archive(self, opener):
        bundle = self.bundle()
        with self.assertRaises(TimeoutError):
            server.monitor(bundle, lambda: server.run_active("12345", "1", SHA), interval=0)
        self.assertTrue(bundle.stream.closed)
        self.denied(410, bundle.discover, "1")


if __name__ == "__main__":
    unittest.main()
