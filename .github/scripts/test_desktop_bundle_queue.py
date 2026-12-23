"""Check that only some workers of a matrix download their Desktop test archive at the same time."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
import io
import os
import threading
import unittest
from unittest.mock import patch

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
        # Slow workers hold up the others only for a while.
        with patch.object(server, "PACE_SECONDS", 0):
            self.assertTrue(bundle.claim("5"))
        self.denied(429, bundle.claim, "6")
        self.assertEqual(set(bundle.transfers), {"3", "4", "5"})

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
