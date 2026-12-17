import contextlib
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ci_run_lifecycle import CHILD_WORKFLOWS, CI_REPO, CLIENT_REPO, CLOUD_REPO
from request_image_build import GitHubAPIError
from webhook_monitor import discover_runs, main, observe_children, requested_runs, source_pr, verify_private_lint


IDS = {"rustlint": 10, "integration": 20, "commercial": 30}


def run(name, state, attempt=1, *, pr="42"):
    parent = "90-1" if name == "integration" else "none"
    pending = state in {"in_progress", "queued"}
    return {
        "id": IDS[name], "event": "repository_dispatch", "run_attempt": attempt,
        "status": state if pending else "completed", "conclusion": None if pending else state,
        "path": f".github/workflows/{CHILD_WORKFLOWS[name]}",
        "display_title": f"[ci-v2 source={CLOUD_REPO} pr={pr} parent={parent}] Child",
    }


class WebhookMonitorTests(unittest.TestCase):
    def test_approval_requires_a_successful_private_lint_job_and_current_revision(self):
        sha = "a" * 40
        base = f"repos/{CLOUD_REPO}/actions/runs/701"
        sender = {"id": 701, "path": ".github/workflows/trigger_public_ci.yml",
                  "event": "pull_request", "head_sha": sha, "status": "completed",
                  "run_attempt": 2, "conclusion": "success", "repository": {"private": True}}
        pr = {"state": "open", "draft": False, "head": {"sha": sha, "ref": "feature"}}
        lint = {"name": "Cloud Rust lint", "conclusion": "success"}
        def check(run=sender, latest=pr, jobs=(lint,)):
            def request(method, path):
                self.assertEqual(method, "GET")
                return {base: run, f"{base}/attempts/2/jobs": {"jobs": jobs},
                        f"repos/{CLOUD_REPO}/pulls/42": latest}[path]
            verify_private_lint("42", sha, "701", request)
        check()
        for change in ({"head_sha": "b" * 40}, {"path": "other.yml"}, {"id": 702},
                       {"event": "push"}, {"status": "queued"}, {"conclusion": "failure"},
                       {"repository": {"private": False}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                check(run={**sender, **change})
        for change in ({"state": "closed"}, {"draft": True}, {"head": {"sha": "b" * 40}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                check(latest={**pr, **change})
        for jobs in ([], [lint, lint], [{**lint, "conclusion": "skipped"}]):
            with self.subTest(jobs=jobs), self.assertRaises(ValueError):
                check(jobs=jobs)

    def test_dispatch_checks_only_known_pr_events_and_source(self):
        calls = []
        def verify(method, path):
            calls.append((method, path))
            return {"state": "closed", "merged": True}
        for source in (CLIENT_REPO, CLOUD_REPO):
            for kind in ("pr_opened", "pr_sync"):
                self.assertTrue(source_pr(source, "42", kind, "", verify)[0])
                self.assertEqual(calls.pop(), ("GET", f"repos/{source}/pulls/42"))
            for kind, number in [("push", "42"), ("push", ""), ("", ""), ("", "42")]:
                self.assertFalse(source_pr(source, number, kind, "", verify)[0])
        for source, number in [(CI_REPO, "42"), ("other/repo", "42"), (CLIENT_REPO, ""),
                               (CLOUD_REPO, "-1"), (CLIENT_REPO, "1/2")]:
            with self.assertRaises(ValueError):
                source_pr(source, number, "pr_sync", "", verify)
        self.assertEqual(calls, [])

    def test_open_closed_unmerged_and_failed_reads_cannot_report_a_merge(self):
        for state in ("open", "closed"):
            self.assertFalse(source_pr(CLOUD_REPO, "42", "pr_opened", "",
                             lambda *_: {"state": state, "merged": False, "merged_at": None})[0])
        for status in (403, 404, 503):
            def unavailable(method, path):
                raise GitHubAPIError(method, path, status=status)
            with self.subTest(status=status), self.assertRaises(GitHubAPIError):
                source_pr(CLOUD_REPO, "42", "pr_sync", "", unavailable)

    def test_pin_the_cloud_pr_head_once_and_preserve_explicit_other_refs(self):
        sha = "a" * 40
        pr = {"state": "open", "head": {"sha": sha, "ref": "feature"}}
        reads = []
        def request(method, path):
            reads.append((method, path))
            return pr
        for ref in ("feature", "refs/heads/feature", "refs/pull/42/head", sha, "other-ref"):
            self.assertEqual(source_pr(CLOUD_REPO, "42", "pr_sync", ref, request),
                             ("", "" if ref == "other-ref" else sha))
        self.assertEqual(reads, [("GET", f"repos/{CLOUD_REPO}/pulls/42")] * 5)
        self.assertEqual(source_pr(CLIENT_REPO, "42", "pr_opened", "feature", request), ("", ""))

    def test_queued_desktop_dispatch_rechecks_draft_status(self):
        pr = {"state": "open", "draft": True}
        for event in ("pr_opened", "pr_sync"):
            self.assertEqual(source_pr(CLIENT_REPO, "42", event, "", lambda *_: pr), ("draft", ""))
        self.assertEqual(source_pr(CLOUD_REPO, "42", "pr_sync", "", lambda *_: pr), ("", ""))
        pr["draft"] = False
        self.assertEqual(source_pr(CLIENT_REPO, "42", "pr_sync", "", lambda *_: pr), ("", ""))

    def test_draft_blocks_queued_receivers_using_either_output_name(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "outputs"
            env = {"SOURCE_REPO": CLIENT_REPO, "PR_NUMBER": "42", "EVENT_TYPE": "pr_sync",
                   "GITHUB_OUTPUT": str(output)}
            with patch.dict(os.environ, env), patch("sys.argv", ["monitor", "--check-source-pr"]), \
                    patch("webhook_monitor.source_pr", return_value=("draft", "")):
                main()
            self.assertEqual(output.read_text().splitlines(), ["skip=true", "merged=true", "validation_sha="])

    def observe(self, responses, *, event="pr_sync", timeout=7200, parent=(90, 1)):
        self.reads, self.sleeps = [], []
        clock = 0

        def wait(delay):
            nonlocal clock
            self.sleeps.append(delay)
            clock += delay

        def request(method, path, *, timeout):
            self.assertEqual(method, "GET")
            self.assertGreater(timeout, 0)
            run_id = int(path.rsplit("/", 1)[1])
            name = next(name for name, value in IDS.items() if value == run_id)
            self.reads.append(name)
            answer = responses[name].pop(0)
            if isinstance(answer, Exception):
                raise answer
            return run(name, answer) if isinstance(answer, str) else answer

        with contextlib.redirect_stdout(io.StringIO()):
            return observe_children({name: IDS[name] for name in responses}, CLOUD_REPO, "42",
                                    event, parent, request=request, now=lambda: clock,
                                    wall_time=lambda: 1000 + clock, wait=wait, timeout=timeout)

    def test_discovery_selects_only_matching_source_pr_and_integration_parent(self):
        parent = (90, 1)
        good = [run(name, "queued") for name in IDS]
        candidates = [{**run(name, "queued", pr="43"), "id": 100 + id_} for name, id_ in IDS.items()]
        candidates += [{**good[0], "id": 210,
                        "display_title": good[0]["display_title"].replace(CLOUD_REPO, CLIENT_REPO)},
                       {**good[1], "id": 220, "display_title": good[1]["display_title"].replace("90-1", "90-2")}]
        reads = []

        def request(method, path):
            reads.append(path)
            self.assertEqual(method, "GET")
            self.assertIn("created=%3E%3D2026-12-04T07%3A22%3A00Z", path)
            return {"workflow_runs": candidates + (good[:1] if len(reads) == 1 else good)}

        with contextlib.redirect_stdout(io.StringIO()):
            found = discover_runs(IDS, CLOUD_REPO, "42", "pr_sync", parent, "2026-12-04T07:22:00Z",
                                  request=request, wait=lambda seconds: self.assertEqual(seconds, 10))
        self.assertEqual(found, IDS)
        self.assertEqual(len(reads), 2)

    def test_new_cloud_peer_discovery_requires_both_original_receiver_and_pinned_revision(self):
        from test_manifest_peers import SHA, run as tagged
        rows = [tagged(10, "cloud_rustlint_ci"), tagged(12, "cloud_rustlint_ci", sha="c" * 40),
                tagged(14, "cloud_rustlint_ci", parent="90-2"), tagged(16, "cloud_rustlint_ci", sha="")]
        found = discover_runs(["rustlint"], CLOUD_REPO, "42", "pr_sync", (90, 1), "now", revision=SHA,
                              request=lambda *_: {"workflow_runs": rows})
        self.assertEqual(found, {"rustlint": 10})

    def test_ambiguous_unparented_runs_keep_other_links(self):
        first = run("rustlint", "success")
        rows = [first, {**first, "id": 31}, run("integration", "success")]
        with contextlib.redirect_stdout(io.StringIO()):
            found = discover_runs(["rustlint", "integration"], CLOUD_REPO, "42", "pr_opened",
                                  (90, 1), "now", request=lambda *_: {"workflow_runs": rows})
        self.assertEqual(found, {"integration": IDS["integration"]})

    def test_desktop_manual_and_post_merge_discovery_match_unattributed_child_titles(self):
        row = {**run("rustlint", "success"), "path": ".github/workflows/flutter_ci.yaml",
               "display_title": f"[ci-v2 source={CLIENT_REPO} pr=none parent=none] Flutter"}
        for event, number in [("", "42"), ("push", ""), ("legacy", "42")]:
            with self.subTest(event=event):
                self.assertEqual(discover_runs(["flutter"], CLIENT_REPO, number, event, (90, 1),
                                               "now", request=lambda *_: {"workflow_runs": [row]}),
                                 {"flutter": 10})

    def test_polls_unfinished_then_verifies_every_latest_attempt(self):
        self.assertTrue(self.observe({"rustlint": ["success"] * 2,
                                      "integration": ["queued", "in_progress", "success", "success"]}))
        self.assertEqual(self.reads, ["rustlint", "integration", "integration", "integration",
                                      "rustlint", "integration"])
        self.assertEqual(self.sleeps, [60, 60])

    def test_new_attempt_during_final_check_is_followed_to_completion(self):
        self.assertFalse(self.observe({
            "rustlint": ["success", run("rustlint", "queued", 2), run("rustlint", "failure", 2),
                         run("rustlint", "failure", 2)],
            "integration": ["success"] * 3,
        }))
        self.assertEqual(self.sleeps, [60])
        for conclusion in ["failure", "cancelled", "timed_out", "skipped"]:
            with self.subTest(conclusion=conclusion):
                self.assertFalse(self.observe({"integration": [conclusion, conclusion]}))

    def test_throttle_pauses_all_siblings_and_obeys_github_reset(self):
        primary = GitHubAPIError("GET", "run", status=403, headers={
            "x-ratelimit-remaining": "0", "x-ratelimit-reset": "1199"})
        secondary = GitHubAPIError("GET", "run", status=429)
        self.assertTrue(self.observe({"rustlint": ["success"] * 2,
                                     "integration": [primary, secondary, "success", "success"],
                                     "commercial": ["success"] * 2}))
        self.assertEqual(self.reads[:5], ["rustlint", "integration", "integration", "integration",
                                         "commercial"])
        self.assertEqual(self.sleeps, [200, 120])

    def test_confirmed_failure_reports_without_waiting_for_or_cancelling_the_other_suite(self):
        self.assertFalse(self.observe({"integration": ["in_progress", "in_progress"],
                                       "commercial": ["failure", "failure"]}))
        self.assertEqual(self.sleeps, [])

    def test_a_retry_started_before_failure_confirmation_is_followed(self):
        self.assertTrue(self.observe({
            "integration": ["in_progress", "success", "success"],
            "commercial": ["failure", run("commercial", "in_progress", 2),
                           run("commercial", "success", 2), run("commercial", "success", 2)],
        }))
        self.assertEqual(self.sleeps, [60])

    def test_throttled_verification_rechecks_previously_read_siblings(self):
        throttled = GitHubAPIError("GET", "run", status=429, headers={"retry-after": "80"})
        self.assertFalse(self.observe({
            "rustlint": ["success", "success", run("rustlint", "failure", 2)],
            "integration": ["success", throttled, "success"],
        }))
        self.assertEqual(self.sleeps, [80])

    def test_observation_failure_is_distinct_from_a_failed_child(self):
        with self.assertRaises(GitHubAPIError):
            self.observe({"integration": [GitHubAPIError("GET", "run", status=403)]})
        self.assertEqual(self.sleeps, [])
        with self.assertRaises(TimeoutError):
            self.observe({"integration": ["queued"]}, timeout=30)
        self.assertEqual(self.sleeps, [30])

    def test_wrong_run_or_incomplete_data_cannot_pass(self):
        base = run("integration", "success")
        for fields in [
            {"id": 32}, {"path": ".github/workflows/cloud_rustlint_ci.yaml"}, {"event": "push"},
            {"display_title": base["display_title"].replace("pr=42", "pr=41")},
            {"display_title": base["display_title"].replace("parent=90-1", "parent=90-2")},
            {"conclusion": None}, {"conclusion": "unknown"}, {"run_attempt": 0},
        ]:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.observe({"integration": [{**base, **fields}]})

    def test_manual_event_without_pr_kind_matches_child_title(self):
        self.assertTrue(self.observe({"integration": [run("integration", "success", pr="none")] * 2},
                                     event=""))

    def test_every_requested_child_requires_its_own_exact_ci_run_url(self):
        url = f"https://github.com/{CI_REPO}/actions/runs/10"
        urls = {"rustlint_run_url": url, "integration_run_url": url}
        self.assertEqual(requested_runs("rustlint", urls), {"rustlint": 10})
        for names in ["rustlint,commercial", "rustlint,integration", "rustlint,rustlint", "unknown", ""]:
            with self.subTest(names=names), self.assertRaises(ValueError):
                requested_runs(names, urls)
        for invalid in ["", url + "/attempts/1", url + "?source=ci", url.replace(CI_REPO, CLOUD_REPO)]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                requested_runs("rustlint", {"rustlint_run_url": invalid})


if __name__ == "__main__":
    unittest.main()
