"""Check archive lifecycles and loopback transfers without contacting GitHub."""

from concurrent.futures import ThreadPoolExecutor
import io
import hashlib
import json
import os
from pathlib import Path
import struct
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
import desktop_public_fixture as runtime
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

    def bundle(self, runners=(), *, cloud=None, fixture=None, template=None):
        with tarfile.open(self.archive, "w:" + self.archive.suffix[1:]) as tar:
            files = [(".fvmrc", b'{"flutter":"3.44.9"}')]
            if cloud is not None:
                files.append(("integration_test/desktop/cloud/ci_suites.json", json.dumps(cloud).encode()))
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
        return server.Bundle(stream, smoke=not runners, fixture=fixture, template=template, clock=lambda: self.now)

    def receive(self, bundle, job, receipt):
        output = io.BytesIO()
        for part in range(server.PARTS):
            if part:
                bundle.claim_part(job, receipt, part)
            bundle.send(job, output, part)
            bundle.leave(job)
        return output.getvalue()

    def denied(self, status, action, *args):
        with self.assertRaises(server.Denied) as error:
            action(*args)
        self.assertEqual(error.exception.args, (status,))

    def test_only_authenticated_streams_extend_the_socket_timeout(self):
        handler = Mock()
        server.Handler.reply(handler, 401)
        server.Handler.reply(handler, 200, 42)
        server.Handler.reply(handler, 204)
        handler.connection.settimeout.assert_not_called()
        server.Handler.reply(handler, 200, 42, "a" * 64)
        handler.connection.settimeout.assert_called_once_with(server.SEND_SECONDS)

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

    def test_reads_the_plan_of_an_xz_package(self):
        self.archive = self.archive.with_suffix(".xz")
        self.assertEqual(self.bundle([2, 1]).plan, {"flutter": "3.44.9", "runners": [1, 2], "platform": "linux"})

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
        self.assertEqual(plan, {"flutter": "3.44.9", "runners": list(range(1, 27)), "platform": "linux"})
        self.assertEqual(bundle.expected, 31)
        self.assertEqual(bundle.deadline, 90 * 60)
        self.denied(403, bundle.claim, signed(99, "download"))
        self.denied(403, bundle.discover, signed(1, "plan"))
        for check in range(1, 32):
            job = signed(check, "download")
            receipt = bundle.claim(job)
            self.denied(409, bundle.claim, signed(check, "refreshed"))
            self.denied(403, bundle.confirm, job, receipt)
            self.assertEqual(self.receive(bundle, job, receipt), self.raw)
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

    def cloud_bundle(self, *, ios=False):
        self.suites = ["pdf_export", *(f"case_{n}" for n in range(23))]
        seed = self.archive.with_name("fixture.tar")
        with tarfile.open(seed, "w") as tar:
            for name, data in [("fixture-revision", b"a" * 40), ("backup/af_server_20261211.zip", b"synthetic"),
                               ("docker-compose-ci.yml", b"services: {}"), ("nginx/nginx.conf", b"")]:
                entry = tarfile.TarInfo(name)
                entry.size = len(data)
                tar.addfile(entry, io.BytesIO(data))
        seed.chmod(0o600)
        template = b"#" * runtime.TEMPLATE_SIZE
        self.enterContext(patch.object(runtime, "LAYER", hashlib.sha256(seed.read_bytes()).hexdigest()))
        self.enterContext(patch.object(runtime, "TEMPLATE", hashlib.sha256(template).hexdigest()))
        fixture = self.enterContext(server.consume(seed))
        self.assertFalse(seed.exists())
        if ios:
            return server.Bundle(self.simulator_archive(), smoke=False, fixture=fixture, template=template,
                                 platform="ios", cloud_suites=self.suites, clock=lambda: self.now)
        return self.bundle(range(1, 27), cloud=self.suites, fixture=fixture, template=template)

    def test_cloud_rejects_substitutions_and_partial_inventories(self):
        bundle = self.cloud_bundle()
        for stream, template, suites in (
                (bundle.fixture, b"other", self.suites), (io.BytesIO(b"other"), bundle.template, self.suites),
                (bundle.fixture, bundle.template, self.suites[:-1]),
                (bundle.fixture, bundle.template, self.suites[:-1] + ["pdf_export"]),
                (bundle.fixture, bundle.template, self.suites[:-1] + ["../name"]),
                (bundle.fixture, bundle.template, ["other"] + self.suites[1:])):
            with self.assertRaises(ValueError):
                runtime.verify_delivery(stream, template, suites)

    def test_cloud_receipts_cannot_be_forged_or_reused(self):
        bundle = self.cloud_bundle()
        bundle.discover("1")
        receipt = bundle.claim("2")
        self.receive(bundle, "2", receipt)
        self.denied(403, bundle.claim_fixture, "2", receipt)
        bundle.authorize_cloud = Mock(side_effect=ValueError())
        self.denied(403, bundle.claim_fixture, "2", receipt)
        bundle.authorize_cloud = lambda job: "pdf_export"
        self.denied(403, bundle.claim_fixture, "2", "0" * 64)
        replacement = bundle.claim_fixture("2", receipt)
        self.denied(409, bundle.claim_fixture, "2", receipt)
        self.denied(403, bundle.confirm, "2", replacement)
        self.denied(403, bundle.claim_part, "2", receipt, 1)
        snapshot = bundle.template + os.pread(bundle.fixture.fileno(), bundle.fixture_size, 0)
        self.assertEqual(self.receive(bundle, "2", replacement), snapshot)
        self.denied(403, bundle.confirm, "2", receipt)
        bundle.confirm("2", replacement)
        self.assertEqual(bundle.cloud_verified, {"2": "pdf_export"})
        second = bundle.claim("3")
        self.receive(bundle, "3", second)
        self.denied(409, bundle.claim_fixture, "3", second)
        bundle.close("cancelled")
        self.assertTrue(bundle.fixture.closed)
        self.assertTrue(bundle.stream.closed)

    @patch.dict(os.environ, GITHUB_REF="refs/heads/ci/desktop-synthetic", no_proxy="127.0.0.1")
    def test_full_matrix_retires_private_snapshot_before_remaining_local_tests(self):
        bundle = self.cloud_bundle()
        self.assertEqual(bundle.expected, 55)
        allowed = dict(zip(map(str, range(2, 26)), self.suites, strict=True))
        bundle.authorize_cloud = lambda job: allowed.get(job, "not-a-suite")
        with server.serving(bundle, 0, lambda port: lambda token: token) as port:
            def worker(index):
                client = verify.Client(f"http://127.0.0.1:{port}", bundle.digest)
                client._identity = lambda deadline: str(index)
                return client

            self.assertEqual(worker(1).plan()["cloud"], self.suites)

            def install(index):
                directory = self.archive.parent / str(index)
                directory.mkdir()
                cloud = directory / "cloud"
                worker(index).install(directory / "app", cloud=cloud if str(index) in allowed else None)
                self.assertEqual((cloud / "deploy.env").exists(), str(index) in allowed)
                self.assertFalse(any(directory.rglob("fixture.tar")))

            with patch.object(verify.subprocess, "run"), ThreadPoolExecutor(max_workers=6) as pool:
                list(pool.map(install, range(2, 26)))
                self.assertEqual(bundle.cloud_verified, allowed)
                self.assertTrue(bundle.fixture.closed)
                self.assertFalse(bundle.stream.closed)
                list(pool.map(install, range(26, 57)))
            self.assertTrue(bundle.stream.closed)
            self.assertEqual(bundle.reason, "verified")
            self.assertEqual(len(bundle.verified), 55)

    def simulator_archive(self):
        path = self.archive.with_name("ios.tar.gz")
        library = (struct.pack(">II", 0xCAFEBABE, 2)
                   + struct.pack(">IIIII", 0x0100000C, 0, 48, 16, 3)
                   + struct.pack(">IIIII", 0x01000007, 3, 64, 16, 3)
                   + (b"!<arch>\n" + bytes(8)) * 2)
        files = {name: library for name in verify.IOS_LIBRARIES}
        files.update({server.APP + ".fvmrc": b'{"flutter":"3.44.9"}',
                      server.APP + "pubspec.yaml": b"name: fixture", "private-tests.json": b"[]"})
        with tarfile.open(path, "w:gz") as tar:
            for name, data in files.items():
                entry = tarfile.TarInfo(name)
                entry.size = len(data)
                tar.addfile(entry, io.BytesIO(data))
        path.chmod(0o600)
        return self.enterContext(server.consume(path))

    @patch.dict(os.environ, GITHUB_REF="refs/heads/ci/desktop-synthetic", no_proxy="127.0.0.1")
    def test_linux_starts_first_and_all_59_workers_verify_only_their_own_platform(self):
        linux = self.cloud_bundle()
        self.assertEqual(linux.digest, hashlib.sha256(self.raw).hexdigest())
        allowed = dict(zip(map(str, range(5, 29)), self.suites, strict=True))
        linux.authorize_cloud = lambda job: allowed[job]

        def identity(platform):
            def check(token):
                prefix, job = token.split(":")
                if prefix != platform:
                    raise ValueError("wrong audience")
                return job
            return check

        def worker(bundle, index, *, token_platform=None):
            client = verify.Client(f"http://127.0.0.1:{router.server_port}", bundle.digest)
            client._identity = lambda deadline: f"{token_platform or bundle.platform}:{index}"
            return client

        def install(index):
            mobile = index <= 4
            bundle = ios if mobile else linux
            directory = self.archive.parent / str(index)
            directory.mkdir()
            app = directory / "app"
            cloud = directory / "cloud"
            fixture = index == 4 or str(index) in allowed
            worker(bundle, index).install(app, cloud=cloud if fixture else None, ios=mobile)
            self.assertEqual((cloud / "deploy.env").exists(), fixture)
            self.assertEqual((app / verify.FFI).exists(), not mobile)
            for name in verify.IOS_LIBRARIES:
                self.assertEqual((app / name).exists(), mobile)

        with server.serving_platforms(0) as router, router.register(linux, identity("linux")), \
                patch.object(verify.subprocess, "run"), ThreadPoolExecutor(max_workers=6) as pool:
            self.assertEqual(worker(linux, 60).plan()["platform"], "linux")
            install(5)
            self.assertEqual(linux.verified, {"5"})
            ios = self.cloud_bundle(ios=True)
            self.assertEqual(ios.expected, 4)
            # The iOS discovery request can race its registration. The Linux
            # verifier must never process that request.
            with self.assertRaises(HTTPError) as pending:
                worker(ios, 61)._request("plan")
            self.assertEqual(pending.exception.code, 503)
            pending.exception.close()
            ios.authorize_cloud = lambda job: "ios-4"
            ios.authorize_ios = lambda job: int(job)
            with router.register(ios, identity("ios")):
                self.assertEqual(worker(ios, 61).plan(), {"flutter": "3.44.9", "platform": "ios"})
                for bundle, index, route, platform in (
                    (linux, 6, "ios", "linux"), (ios, 1, "bundle", "ios"),
                    (ios, 1, "ios", "linux"), (linux, 6, "bundle", "ios"),
                    (ios, 5, "ios", "ios"),
                ):
                    with self.subTest(platform=platform, route=route), self.assertRaises(HTTPError) as error:
                        worker(bundle, index, token_platform=platform)._request(route)
                    self.assertEqual(error.exception.code, 403)
                    error.exception.close()
                self.assertFalse(ios.claims)
                self.assertEqual(set(linux.claims), {"5"})
                list(pool.map(install, [1, 6, 2, 7, 4, 3]))
                self.assertEqual(ios.reason, "verified")
                self.assertTrue(ios.fixture.closed)
                self.assertTrue(ios.stream.closed)
                self.assertEqual(ios.ios_claims, {str(i): i for i in range(1, 5)})
                self.assertEqual(ios.cloud_verified, {"4": "ios-4"})
            self.assertFalse(linux.stream.closed)
            self.assertFalse(linux.fixture.closed)
            list(pool.map(install, range(8, 60)))
            self.assertEqual(linux.reason, "verified")
            self.assertTrue(linux.fixture.closed)
            self.assertTrue(linux.stream.closed)
            self.assertEqual(linux.cloud_verified, allowed)
            self.assertEqual(len(linux.verified), 55)

    def test_ios_cannot_lend_a_cloud_claim_to_another_simulator(self):
        ios = self.cloud_bundle(ios=True)
        self.addCleanup(ios.close, "stopped")
        ios.authorize_ios = lambda job: 1
        ios.authorize_cloud = lambda job: "ios-4"
        ios.discover("5")
        receipt = ios.claim("1", ios=True)
        self.receive(ios, "1", receipt)
        self.denied(403, ios.claim_fixture, "1", receipt)
        with self.assertRaises(server.Denied):
            ios.claim("2", ios=True)
        self.assertFalse(ios.cloud_claims)

    def test_mismatched_platform_and_incomplete_ios_plans_cannot_be_served(self):
        ios = self.simulator_archive()
        with self.assertRaisesRegex(ValueError, "target platform"):
            server.Bundle(ios, smoke=False, platform="linux")
        for invalid in ("unknown", "ios"):
            with self.assertRaises(ValueError):
                server.Bundle(ios, smoke=False, platform=invalid)
        bundle = self.cloud_bundle()
        self.addCleanup(bundle.close, "stopped")
        with self.assertRaisesRegex(ValueError, "target platform"):
            server.Bundle(bundle.stream, smoke=False, platform="ios", cloud_suites=self.suites,
                          fixture=bundle.fixture, template=bundle.template)

    def test_router_rejects_duplicate_paths_and_cancels_platforms_independently(self):
        linux, ios = self.cloud_bundle(), self.cloud_bundle(ios=True)
        with server.serving_platforms(0) as router, router.register(linux, str):
            with self.assertRaises(ValueError):
                with router.register(linux, str):
                    self.fail("Duplicate registration")
            self.assertEqual(router.lookup(linux.path), (linux, str))
            with self.assertRaisesRegex(RuntimeError, "cancel"):
                with router.register(ios, str):
                    self.assertEqual(router.lookup(ios.path), (ios, str))
                    raise RuntimeError("cancel")
            self.assertIsNone(router.lookup(ios.path))
            self.assertTrue(ios.stream.closed)
            self.assertTrue(ios.fixture.closed)
            self.assertFalse(linux.stream.closed)
            self.assertFalse(linux.fixture.closed)
        self.assertIsNone(router.lookup(linux.path))
        self.assertTrue(linux.stream.closed)
        self.assertTrue(linux.fixture.closed)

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
        self.receive(bundle, "2", receipt)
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

    def test_receipt_opens_each_part_once_and_every_part_counts(self):
        bundle = self.bundle([1])
        bundle.discover("1")
        receipt, other = bundle.claim("2"), bundle.claim("3")
        for job, wrong in (("2", ""), ("2", "0" * 64), ("2", other), ("4", receipt)):
            self.denied(403, bundle.claim_part, job, wrong, 1)
        for part in range(1, server.PARTS):
            bundle.claim_part("2", receipt, part)
            bundle.send("2", io.BytesIO(), part)
            if part < server.PARTS - 1:
                self.denied(403, bundle.confirm, "2", receipt)
        for part in range(server.PARTS + 1):
            self.denied(409, bundle.claim_part, "2", receipt, part)
        with ThreadPoolExecutor() as pool:
            early = pool.submit(bundle.confirm, "2", receipt)
            time.sleep(0.1)
            self.assertFalse(early.done())
            bundle.send("2", io.BytesIO())
            early.result(timeout=5)
        bundle.close("cancelled")
        self.denied(410, bundle.claim_part, "3", other, 1)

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
