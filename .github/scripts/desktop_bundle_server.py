"""Serve each private test archive to its own pinned Actions run on the same loopback port."""

import argparse
from collections import Counter
from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import sys
import tarfile
import threading
import time
import urllib.request

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from desktop_public_fixture import verify_delivery
from desktop_bundle_oidc import GitHubIdentity, REPOSITORY
from verify_desktop_flutter import (APP, Client, FFI, IOS_LIBRARIES, MAX_DOWNLOAD, MAX_EXPANDED,
                                    NoRedirect, PARTS, PLUGIN, TRANSFER_IDLE_SECONDS)


SMOKE_TTL = 30 * 60
# A full matrix may queue in waves. Each worker can still claim only once.
FULL_TTL = 90 * 60
# All workers of a matrix ask at once. With 55 downloads at a time, the line carried
# a third less than with fewer, and some connections got almost nothing for minutes.
# This leaves room for about ten slow workers behind a relay next to ten fast ones.
DOWNLOADS = 20
# A worker without a turn has to ask again. This does not consume its claim.
TURN_SECONDS = 60
# The workers of a matrix ask within about this time of each other.
ARRIVAL_SECONDS = 20
# A worker notices a silent connection itself. This side only sees that 260 to 590 KB
# have left the buffers, so a slow connection would look silent much earlier.
SEND_SECONDS = 2 * TRANSFER_IDLE_SECONDS
RUNNER = re.compile(APP + r"integration_test/desktop_runner_([1-9][0-9]{0,3})\.dart")
PART = re.compile(r"/part-([1-9][0-9]?)")


def consume(path):
    """Give the process the sole file handle. A crash also releases the archive."""
    if path.name not in {"desktop.tar.gz", "desktop.tar.xz", "ios.tar.gz", "fixture.tar"} or path.is_symlink():
        raise ValueError("Expected a disposable archive")
    stream = path.open("rb")
    try:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
                or info.st_mode & 0o077 or not 0 < info.st_size <= MAX_DOWNLOAD
                or not os.path.samestat(info, path.lstat())):
            raise ValueError("Expected an owner-only temporary archive")
        path.unlink()
        return stream
    except BaseException:
        stream.close()
        raise


def read_plan(stream, *, cloud=False, platform="linux"):
    version = suites = None
    runners = []
    libraries = set()
    remaining = MAX_EXPANDED
    stream.seek(0)
    with tarfile.open(fileobj=stream, mode="r|*") as archive:
        for index, member in enumerate(archive):
            if index >= 40000 or not member.isfile() or not 0 <= member.size <= remaining:
                raise ValueError("Invalid archive member")
            remaining -= member.size
            if member.name == APP + ".fvmrc":
                if version is not None or member.size > 1024:
                    raise ValueError("Invalid version file")
                version = json.load(archive.extractfile(member))["flutter"]
            if cloud and member.name == APP + "integration_test/desktop/cloud/ci_suites.json":
                if suites is not None or member.size > 16384:
                    raise ValueError("Invalid Cloud manifest")
                suites = json.load(archive.extractfile(member))
            if match := RUNNER.fullmatch(member.name):
                runners.append(int(match[1]))
            if member.name in IOS_LIBRARIES or member.name in (FFI, PLUGIN):
                libraries.add(member.name)
    if libraries != (IOS_LIBRARIES if platform == "ios" else {FFI, PLUGIN}):
        raise ValueError("Archive does not match its target platform")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("Missing Flutter version")
    if platform == "ios":
        return {"flutter": version}
    if len(runners) > 200 or len(set(runners)) != len(runners):
        raise ValueError("Invalid runner selection")
    plan = {"flutter": version, "runners": sorted(runners)}
    if cloud:
        plan["cloud"] = suites
    return plan


class Denied(Exception):
    pass


class Bundle:
    """Claim before sending any bytes. Count each signed check once, even across new JWTs."""

    def __init__(self, stream, *, smoke, fixture=None, template=None, platform="linux",
                 cloud_suites=None, clock=time.monotonic):
        if platform not in ("linux", "ios") or (platform == "ios" and (smoke or fixture is None)):
            raise ValueError("Expected Linux or a full iOS delivery")
        self.platform = platform
        self.stream = stream
        self.clock = clock
        self.deadline = clock() + (SMOKE_TTL if smoke else FULL_TTL)
        self.size = os.fstat(stream.fileno()).st_size
        stream.seek(0)
        self.digest = hashlib.file_digest(stream, "sha256").hexdigest()
        self.plan = read_plan(stream, platform=platform, cloud=fixture is not None and platform == "linux")
        if not smoke:
            self.plan["platform"] = platform
        self.ios_claims = {}
        self.authorize_ios = None
        self.path = "/v1/" + self.digest
        self.authorize_cloud = None
        self.cloud_claims = {}
        self.cloud_verified = {}
        self.fixture = fixture
        self.template = template
        if fixture is not None:
            if smoke or not template:
                raise ValueError("Cloud data requires a full matrix")
            verify_delivery(fixture, template, cloud_suites if platform == "ios" else self.plan["cloud"])
            self.fixture_size = os.fstat(fixture.fileno()).st_size + len(template)
        if platform == "ios":
            self.expected = 4
            self.fixture_jobs = {"ios-4"}
        else:
            if not smoke and not self.plan["runners"]:
                raise ValueError("No desktop runners")
            # Linux adds four unit shards and one PDF UI job.
            self.fixture_jobs = set(self.plan.get("cloud", []))
            self.expected = 1 if smoke else 5 + len(self.plan["runners"]) + len(self.fixture_jobs)
        self.discovery = None
        self.lock = threading.RLock()
        self.counted = threading.Condition(self.lock)
        self.transfers = Counter()
        self.waiting = []
        self.opened = None
        self.claims = {}
        self.unread = {}
        self.unsent = {}
        self.sent = set()
        self.verified = set()
        self.closed = threading.Event()
        self.reason = None

    def close(self, reason):
        with self.lock:
            if self.reason is None:
                self.stream.close()
                if self.fixture is not None:
                    self.fixture.close()
                self.reason = reason
                self.claims.clear()
                self.closed.set()

    def _require_active(self):
        if self.clock() >= self.deadline:
            self.close("expired")
        if self.reason is not None:
            raise Denied(410)

    def discover(self, job):
        with self.lock:
            self._require_active()
            if self.discovery not in (None, job):
                raise Denied(403)
            self.discovery = job
            return self.plan

    def claim(self, job, *, ios=False, turn=1):
        if ios != (self.platform == "ios"):
            raise Denied(403)
        # The signed identity has no matrix index. Check the four simulator
        # workers against the private dispatcher's live Actions inventory.
        if ios:
            if self.authorize_ios is None:
                raise Denied(403)
            try:
                index = self.authorize_ios(job)
            except ValueError:
                raise Denied(403) from None
        with self.lock:
            self._wait_for_turn(turn)
            if self.discovery in (None, job):
                raise Denied(403)
            if job in self.claims or len(self.claims) >= self.expected:
                raise Denied(409)
            if ios:
                if type(index) is not int or index not in range(1, 5) or index in self.ios_claims.values():
                    raise Denied(403)
                self.ios_claims[job] = index
            return self._open(job)

    def _wait_for_turn(self, turn):
        """Workers with a lower turn go first. Turn 1 is for the longest tests."""
        start = time.monotonic()
        # Leave the first places to workers of turn 1 that are still on their way.
        self.opened = self.opened or start + ARRIVAL_SECONDS
        self.waiting.append(turn)
        try:
            while True:
                self._require_active()
                now = time.monotonic()
                next_one = turn == min(self.waiting) and (turn == 1 or now >= self.opened)
                if next_one and len(self.transfers) < DOWNLOADS:
                    return
                left = start + TURN_SECONDS - now
                if left <= 0:
                    raise Denied(429)
                self.counted.wait(min(1, left))
        finally:
            self.waiting.remove(turn)

    def leave(self, job):
        """Count a finished or broken transfer. A job without any makes room for the next one."""
        with self.lock:
            self.transfers[job] -= 1
            if not self.transfers[job]:
                del self.transfers[job]
                self.counted.notify_all()

    def _open(self, job):
        """The answer to a claim is part 0. The receipt opens each other part once."""
        self.transfers[job] += 1
        self.unread[job] = set(range(1, PARTS))
        self.unsent[job] = PARTS
        self.claims[job] = secrets.token_hex(32)
        return self.claims[job]

    def claim_part(self, job, receipt, part):
        with self.lock:
            self._require_active()
            if not self._owns(job, receipt):
                raise Denied(403)
            if part not in self.unread[job]:
                raise Denied(409)
            self.unread[job].remove(part)
            self.transfers[job] += 1

    def claim_fixture(self, job, receipt):
        # The signed check ID must identify a Cloud worker in this exact
        # matrix. Neither a suite name nor a refreshed JWT grants a new claim.
        with self.lock:
            self._require_active()
            if self.authorize_cloud is None or self.fixture is None:
                raise Denied(403)
            if self.platform == "ios" and self.ios_claims.get(job) != 4:
                raise Denied(403)
            if job in self.cloud_claims or job in self.verified:
                raise Denied(409)
            self._check_receipt(job, receipt)
        try:
            suite = self.authorize_cloud(job)
        except ValueError:
            raise Denied(403) from None
        with self.lock:
            self._require_active()
            if (job in self.cloud_claims or job in self.verified or suite in self.cloud_claims.values()
                    or suite not in self.fixture_jobs):
                raise Denied(409)
            self.cloud_claims[job] = suite
            self.sent.remove(job)
            return self._open(job)

    def part(self, job, index):
        """Return where a part starts and ends. All parts but the last have the same size."""
        size = self.fixture_size if job in self.cloud_claims else self.size
        step = -(-size // PARTS)
        return index * step, min((index + 1) * step, size)

    def _read(self, job, offset, size):
        if job not in self.cloud_claims:
            return os.pread(self.stream.fileno(), size, offset)
        if offset < len(self.template):
            return self.template[offset:offset + size]
        return os.pread(self.fixture.fileno(), size, offset - len(self.template))

    def send(self, job, output, index=0):
        offset, end = self.part(job, index)
        while offset < end:
            with self.lock:
                self._require_active()
                block = self._read(job, offset, min(256 * 1024, end - offset))
            if not block:
                raise OSError("Truncated archive")
            output.write(block)
            offset += len(block)
        with self.lock:
            self.unsent[job] -= 1
            if self.unsent[job] == 0:
                self.sent.add(job)
                self.counted.notify_all()

    def _owns(self, job, receipt):
        return (job in self.claims and re.fullmatch("[0-9a-f]{64}", receipt)
                and secrets.compare_digest(self.claims[job], receipt))

    def _check_receipt(self, job, receipt):
        if not self._owns(job, receipt):
            raise Denied(403)
        # A worker can answer before the threads that served its last parts have counted them.
        if self.unread[job] or not self.counted.wait_for(lambda: job in self.sent, timeout=5):
            raise Denied(403)

    def confirm(self, job, receipt):
        with self.lock:
            self._require_active()
            self._check_receipt(job, receipt)
            self.verified.add(job)
            if job in self.cloud_claims:
                self.cloud_verified[job] = self.cloud_claims[job]
                if len(self.cloud_verified) == len(self.fixture_jobs):
                    self.fixture.close()
            if len(self.verified) == self.expected:
                complete = set(self.cloud_verified.values()) == self.fixture_jobs
                self.close("verified" if complete else "missing fixture receipts")


class Handler(BaseHTTPRequestHandler):
    timeout = 15

    def log_message(self, *args):
        pass  # Never log request targets, tokens or receipts.

    def reply(self, status, size=0, receipt=None):
        self.send_response(status)
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Connection", "close")
        if status != 204:
            self.send_header("Content-Length", str(size))
        if receipt:
            # Keep the short header timeout until a worker owns this stream.
            self.connection.settimeout(SEND_SECONDS)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("X-Bundle-Receipt", receipt)
        self.end_headers()

    def transfer(self, bundle, job, receipt, index=0):
        start, end = bundle.part(job, index)
        try:
            self.reply(200, end - start, receipt)
            bundle.send(job, self.wfile, index)
            # A slow worker has received only a part by now. On a closed connection, the system
            # repeats lost packets for 100 seconds only. Wait until the other side has everything.
            self.connection.shutdown(socket.SHUT_WR)
            self.connection.recv(1)
        except (Denied, OSError):
            self.close_connection = True
        finally:
            bundle.leave(job)

    def do_GET(self):
        headers = self.headers.get_all("Authorization", [])
        if len(headers) != 1 or not headers[0].startswith("Bearer "):
            return self.reply(401)
        route = self.server.lookup(self.path.rpartition("/")[0])
        if route is None:
            # A second discovery can arrive while the controller is locating
            # its run ID. Only a plan request may retry that startup race.
            return self.reply(503 if self.path.endswith("/plan") else 404)
        bundle, identity = route
        try:
            job = identity(headers[0][7:])
        except ValueError:
            return self.reply(403)
        receipt = self.headers.get("X-Bundle-Receipt", "")
        try:
            if self.command == "GET" and self.path == bundle.path + "/plan":
                data = json.dumps(bundle.discover(job)).encode()
                self.reply(200, len(data))
                self.wfile.write(data)
            elif self.command == "GET" and self.path in (bundle.path + "/bundle", bundle.path + "/ios"):
                # Workers state their own turn. It decides only who waits.
                turn = re.fullmatch("[1-9]", self.headers.get("X-Bundle-Turn", ""))
                self.transfer(bundle, job, bundle.claim(job, ios=self.path.endswith("/ios"),
                                                        turn=int(turn[0]) if turn else 1))
            elif self.command == "POST" and self.path == bundle.path + "/fixture":
                self.transfer(bundle, job, bundle.claim_fixture(job, receipt))
            elif self.command == "POST" and (part := PART.fullmatch(self.path.removeprefix(bundle.path))):
                bundle.claim_part(job, receipt, int(part[1]))
                self.transfer(bundle, job, receipt, int(part[1]))
            elif self.command == "POST" and self.path == bundle.path + "/verified":
                bundle.confirm(job, receipt)
                self.reply(204)
            else:
                self.reply(404)
        except Denied as error:
            self.reply(error.args[0])

    do_POST = do_GET


class Server(ThreadingHTTPServer):
    # A full matrix opens all parts of its downloads within a few seconds.
    request_queue_size = 512
    daemon_threads = False

    def __init__(self, port):
        super().__init__(("127.0.0.1", port), Handler)
        self.routes = {}
        self.lock = threading.Lock()

    @contextmanager
    def register(self, bundle, identity):
        # A route owns its OIDC verifier for its whole lifetime. Never try a
        # different run's verifier after a mismatch or a route withdrawal.
        with self.lock:
            if bundle.path in self.routes:
                raise ValueError("Archive already registered")
            self.routes[bundle.path] = bundle, identity
        try:
            yield
        finally:
            with self.lock:
                del self.routes[bundle.path]
            bundle.close("stopped")

    def lookup(self, path):
        with self.lock:
            return self.routes.get(path)

    def handle_error(self, *args):
        # Disconnects should never print a request or a stack containing credentials.
        pass


@contextmanager
def serving_platforms(port):
    with Server(port) as http:
        worker = threading.Thread(target=http.serve_forever, args=(0.1,), daemon=True)
        worker.start()
        try:
            yield http
        finally:
            http.shutdown()
            worker.join()


@contextmanager
def serving(bundle, port, identity_for_port):
    with serving_platforms(port) as router:
        with router.register(bundle, identity_for_port(router.server_port)):
            yield router.server_port


def run_active(run_id, attempt, sha):
    # A read-only credential stays on the controller. Never follow a redirect with it.
    if not re.fullmatch(r"[1-9][0-9]{0,19}", run_id):
        raise ValueError("Invalid run ID")
    request = urllib.request.Request(
        f"https://api.github.com/repos/{REPOSITORY}/actions/runs/{run_id}",
        headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"], "Cache-Control": "no-cache"},
    )
    with urllib.request.build_opener(NoRedirect).open(request, timeout=5) as response:
        run = json.loads(response.read(512 << 10))
    return (str(run["id"]) == run_id and str(run["run_attempt"]) == attempt
            and run["head_sha"] == sha and run["event"] == "push"
            and run["path"] == ".github/workflows/desktop_flutter_public.yml"
            and run["status"] in {"queued", "in_progress", "waiting", "requested", "pending"}
            and run["conclusion"] is None)


def monitor(bundle, active, interval=5):
    # Expiry must not depend on GitHub availability or requests continuing to arrive.
    timer = threading.Timer(max(0, bundle.deadline - bundle.clock()), bundle.close, ["expired"])
    timer.daemon = True
    timer.start()
    try:
        while not bundle.closed.wait(interval):
            if not active():
                bundle.close("cancelled")
    finally:
        timer.cancel()
        bundle.close("stopped")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--consume", type=Path, required=True, help="Immediately unlink this disposable desktop.tar.{gz,xz}")
    parser.add_argument("--origin", required=True)
    parser.add_argument("--sha", required=True, help="Approved AppFlowy-CI commit")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--attempt", default="1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--mode", required=True, choices=("test", "smoke"))
    args = parser.parse_args()
    with consume(args.consume) as stream:
        bundle = Bundle(stream, smoke=args.mode == "smoke")
        ref = f"refs/tags/desktop_flutter_{args.mode}_{bundle.digest}"
        client = Client(args.origin, bundle.digest)
        identity = GitHubIdentity(audience=client.audience, ref=ref, sha=args.sha,
                                  run_id=args.run_id, attempt=args.attempt)

        def active():
            return run_active(args.run_id, args.attempt, args.sha)

        if not active():
            sys.exit("Expected an active run at the reviewed revision")
        with serving(bundle, args.port, lambda port: identity):
            monitor(bundle, active)
        if bundle.reason != "verified":
            sys.exit("Bundle retired without all receipts")
        print(f"Retired bundle after {len(bundle.verified)} verified downloads.")


if __name__ == "__main__":
    main()
