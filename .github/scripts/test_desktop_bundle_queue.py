"""Check that only some workers of a matrix download their Desktop test archive at the same time."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from http.client import HTTPConnection
import io
import os
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import desktop_bundle_server as server
import test_desktop_bundle_server as cases
import verify_desktop_flutter as verify


class DesktopBundleQueueTest(unittest.TestCase):
    setUp = cases.DesktopBundleTest.setUp
    bundle = cases.DesktopBundleTest.bundle
    denied = cases.DesktopBundleTest.denied

    @patch.object(server, "DOWNLOADS", 2)
    @patch.object(server, "TURN_SECONDS", 0.05)
    def test_worker_without_a_turn_keeps_its_claim(self):
        bundle = self.bundle(range(1, 5))
        bundle.discover("1")
        receipt = bundle.claim("2")
        bundle.claim("3")
        self.denied(429, bundle.claim, "4")
        self.assertNotIn("4", bundle.claims)
        # The other parts of a running download need no turn.
        bundle.claim_part("2", receipt, 1)
        bundle.leave("2")
        self.denied(429, bundle.claim, "4")
        bundle.leave("2")
        self.assertTrue(bundle.claim("4"))
        self.denied(429, bundle.claim, "5")
        self.assertEqual(set(bundle.transfers), {"3", "4"})

    @patch.object(server, "DOWNLOADS", 1)
    def test_connection_stays_until_a_slow_worker_has_everything(self):
        bundle = self.bundle([1])
        bundle.discover("1")
        with server.serving(bundle, 0, lambda port: lambda token: token) as port:
            worker = HTTPConnection("127.0.0.1", port, timeout=5)
            worker.request("GET", bundle.path + "/bundle", headers={"Authorization": "Bearer 2"})
            response = worker.getresponse()
            while bundle.unsent["2"] == server.PARTS:
                time.sleep(0.01)
            # The system holds the whole part now. The worker still needs its turn to read it.
            with patch.object(server, "TURN_SECONDS", 0.2):
                self.denied(429, bundle.claim, "3")
            self.assertEqual(len(response.read()), bundle.part("2", 0)[1])
            worker.close()
            self.assertTrue(bundle.claim("3"))

    @patch.object(server, "DOWNLOADS", 1)
    @patch.object(server, "ARRIVAL_SECONDS", 0)
    def test_jobs_with_the_longest_tests_go_first(self):
        bundle = self.bundle(range(1, 5))
        bundle.discover("1")
        bundle.claim("2")
        with ThreadPoolExecutor() as pool:
            workers = {}
            for job, turn in (("3", 3), ("4", 2), ("5", 1)):
                workers[job] = pool.submit(bundle.claim, job, turn=turn)
                while turn not in bundle.waiting:
                    time.sleep(0.01)
            for before, job in (("2", "5"), ("5", "4"), ("4", "3")):
                bundle.leave(before)
                self.assertTrue(workers[job].result(timeout=5))
                self.assertEqual(set(bundle.transfers), {job})
        self.assertFalse(bundle.waiting)

    @patch.object(server, "TURN_SECONDS", 0.05)
    def test_other_jobs_leave_the_first_places_to_the_longest_tests(self):
        bundle = self.bundle(range(1, 5))
        bundle.discover("1")
        self.denied(429, lambda: bundle.claim("2", turn=2))
        self.assertTrue(bundle.claim("3"))
        self.assertAlmostEqual(bundle.opened, time.monotonic() + server.ARRIVAL_SECONDS, delta=10)
        bundle.opened = time.monotonic()
        self.assertTrue(bundle.claim("2", turn=2))

    @patch.dict(os.environ, GITHUB_REF="refs/heads/ci/desktop-synthetic", no_proxy="127.0.0.1")
    def test_worker_states_its_turn(self):
        bundle = self.bundle([1])
        with patch.object(bundle, "claim", side_effect=server.Denied(403)) as claim, \
                server.serving(bundle, 0, lambda port: lambda token: token) as port:
            client = verify.Client(f"http://127.0.0.1:{port}", bundle.digest)
            client._identity = lambda deadline: "2"
            for text, turn in (("3", 3), ("", 1), ("0", 1), ("12", 1), ("x", 1)):
                with self.subTest(turn=text), patch.dict(os.environ, DESKTOP_TURN=text):
                    with self.assertRaises(HTTPError) as error:
                        client._request("bundle")
                    error.exception.close()
                    claim.assert_called_with("2", ios=False, turn=turn)

    @patch.object(server, "DOWNLOADS", 1)
    def test_waiting_ends_with_a_download_or_with_the_delivery(self):
        bundle = self.bundle(range(1, 5))
        bundle.discover("1")
        bundle.claim("2")
        with ThreadPoolExecutor() as pool:
            third = pool.submit(bundle.claim, "3")
            self.assertFalse(threading.Event().wait(0.1) or third.done())
            bundle.leave("2")
            self.assertTrue(third.result(timeout=5))
            fourth = pool.submit(bundle.claim, "4")
            bundle.close("cancelled")
            self.denied(410, fourth.result, 5)

    @patch.dict(os.environ, GITHUB_REF="refs/heads/ci/desktop-synthetic", no_proxy="127.0.0.1")
    @patch.object(server, "DOWNLOADS", 2)
    @patch.object(server, "TURN_SECONDS", 0.05)
    def test_all_workers_get_a_turn_after_a_broken_download(self):
        bundle = self.bundle(range(1, 5))
        send, running = bundle.send, []

        def slow_send(job, output, index=0):
            running.append(len(bundle.transfers))
            threading.Event().wait(0.05)
            if job == "2":
                raise BrokenPipeError
            send(job, output, index)

        def download(index):
            client = verify.Client(f"http://127.0.0.1:{port}", bundle.digest)
            client._identity = lambda deadline: str(index)
            target = self.archive.parent / str(index)
            client._download(target)
            return target.read_bytes()

        bundle.discover("1")
        with patch.object(bundle, "send", slow_send), patch.object(verify.time, "sleep"), \
                redirect_stdout(io.StringIO()) as log, ThreadPoolExecutor() as pool, \
                server.serving(bundle, 0, lambda port: lambda token: token) as port:
            broken, *others = [pool.submit(download, index) for index in range(2, 9)]
            self.assertEqual([other.result(timeout=20) for other in others], [self.raw] * 6)
            with self.assertRaisesRegex(ValueError, "Incomplete download"):
                broken.result(timeout=20)
        self.assertEqual(max(running), 2)
        self.assertIn("Waiting for other workers", log.getvalue())
        self.assertFalse(bundle.transfers)


if __name__ == "__main__":
    unittest.main()
