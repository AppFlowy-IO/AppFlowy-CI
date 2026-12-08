import unittest
from unittest.mock import patch

from ci_run_lifecycle import CI_REPO, CLOUD_REPO, ApiError
from manifest_peers import RUNS, cancel_public_peers


SHA = "a" * 40
CI_SHA = "b" * 40


def run(id_, workflow, *, parent="90-1", sha=SHA, number=42, attempt=1, status="in_progress"):
    tag = f" [validation={sha}]" if sha else ""
    return {"id": id_, "run_attempt": attempt, "head_sha": CI_SHA, "head_branch": "main",
            "event": "repository_dispatch", "status": status, "conclusion": None,
            "path": f".github/workflows/{workflow}.yaml", "run_started_at": "2026-12-06T09:30:00Z",
            "repository": {"full_name": CI_REPO}, "head_repository": {"full_name": CI_REPO},
            "display_title": f"[ci-v2 source={CLOUD_REPO} pr={number} parent={parent}]{tag} {workflow}"}


class ManifestPeerTests(unittest.TestCase):
    def setUp(self):
        self.gate = run(20, "cloud_integration_ci")
        self.rustlint = run(10, "cloud_rustlint_ci")
        self.commercial = run(30, "cloud_commercial_integration_ci")
        self.rows = {r["id"]: r for r in (self.gate, self.rustlint, self.commercial,
                    run(90, "webhook_receiver", parent="none", sha=""))}
        self.candidates = [self.rustlint, self.commercial]
        self.posts = []
        self.scans = 0

    def request(self, method, path):
        if path.startswith(RUNS + "?"):
            self.assertEqual(method, "GET")
            self.scans += 1
            return {"workflow_runs": self.candidates}
        if method == "GET":
            return self.rows[int(path.rsplit("/", 1)[-1])]
        self.assertEqual(method, "POST")
        self.posts.append(path)
        return None

    def reconcile(self, *, enabled=True, wait=None, request=None, apply=True):
        with patch("manifest_peers.failed_manifest", return_value=enabled):
            return cancel_public_peers(self.gate, request or self.request, apply=apply,
                                       wait_for_dispatch=wait is not None, wait=wait)

    def test_only_exact_revision_and_receiver_are_cancelled(self):
        others = [run(40, "cloud_docker_ci", sha="c" * 40),
                  run(41, "cloud_docker_ci", parent="91-1"), run(42, "cloud_docker_ci", parent="90-2"),
                  run(43, "cloud_docker_ci", number=43), run(44, "cloud_docker_ci", sha=""),
                  run(45, "cloud_test_execution_audit"), run(46, "cloud_backend_ci", attempt=2),
                  run(47, "cloud_e2e_ci", status="completed"), run(48, "cloud_integration_ci"),
                  dict(run(49, "cloud_rustlint_ci"), event="workflow_dispatch")]
        self.candidates.extend(others)
        self.assertEqual(self.reconcile(), [(CI_REPO, 10), (CI_REPO, 30)])
        self.assertEqual(self.posts, [RUNS + "/10/cancel", RUNS + "/30/cancel"])

    def test_visibility_revisit_releases_late_sibling_once(self):
        self.candidates = [self.rustlint]
        def wait(seconds):
            self.assertGreater(seconds, 0)
            self.candidates.append(self.commercial)
        self.reconcile(wait=wait)
        self.assertEqual(self.scans, 2)
        self.assertEqual(self.posts, [RUNS + "/10/cancel", RUNS + "/30/cancel"])

    def test_require_evidence_and_latest_origin_receiver_and_peer_attempts(self):
        self.assertEqual(self.reconcile(enabled=False), [])
        self.assertEqual(self.scans, 0)
        for id_ in (20, 90, 10):
            with self.subTest(id=id_):
                before = self.rows[id_]
                self.rows[id_] = dict(before, run_attempt=2)
                self.candidates = [self.rustlint]
                self.assertEqual(self.reconcile(), [])
                self.rows[id_] = before
        self.gate = dict(self.gate, display_title=self.gate["display_title"].replace(f" [validation={SHA}]", ""))
        self.assertEqual(self.reconcile(), [])
        self.assertEqual(self.posts, [])

    def test_cancel_conflict_is_benign_only_if_target_finished_or_was_retried(self):
        self.candidates = [self.commercial]
        def request(method, path):
            if method == "POST":
                self.rows[30] = dict(self.commercial, status="completed")
                raise ApiError("conflict")
            return self.request(method, path)
        self.assertEqual(self.reconcile(request=request), [])

    def test_dry_run_never_mutates(self):
        self.assertEqual(self.reconcile(apply=False), [(CI_REPO, 10), (CI_REPO, 30)])
        self.assertEqual(self.posts, [])
