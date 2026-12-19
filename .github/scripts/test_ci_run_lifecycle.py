"""Exercise PR and parent-attempt cancellation without contacting GitHub."""

from contextlib import redirect_stdout
import copy
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs

import ci_run_lifecycle as lifecycle


CLIENT_REPO = "AppFlowy-IO/AppFlowy-Premium"


def run(run_id, *, source=CLIENT_REPO, pr=123, parent=None,
        workflow="rust_coverage.yml", event="repository_dispatch", status="queued",
        attempt=1, legacy=False):
    return {
        "id": run_id, "run_attempt": attempt, "status": status, "event": event,
        "path": f".github/workflows/{workflow}",
        "display_title": (
            f"[{'ci' if legacy else 'ci-v2'} source={source} pr={pr or 'none'} "
            f"parent={f'{parent[0]}-{parent[1]}' if parent else 'none'}] Example"
        ),
    }


def native_run(run_id, *, pr=90, workflow="workflow_checks.yaml", base_repo=lifecycle.CI_REPO, **kwargs):
    result = run(
        run_id, source=lifecycle.CI_REPO, pr=pr, workflow=workflow,
        event="pull_request", **kwargs,
    )
    result["display_title"] = "An ordinary PR title, unrelated to lifecycle metadata"
    result["pull_requests"] = [{
        "number": pr,
        "url": f"https://api.github.com/repos/{base_repo}/pulls/{pr}",
        "base": {"repo": {"url": f"https://api.github.com/repos/{base_repo}"}},
    }]
    return result


def merged_native_fixture():
    # Minimal fields captured from run 39962255688 and commit-to-PR lookup
    # after PR #90 merged. GitHub had removed run.pull_requests by then.
    repo = {
        "id": 992973801,
        "full_name": "AppFlowy-IO/AppFlowy-CI",
        "url": "https://api.github.com/repos/AppFlowy-IO/AppFlowy-CI",
    }
    head_sha = "20ff58d2be365063e91aa070ef1d4b443c7d0187"
    head_ref = "codex/fix-flutter-apt-mirrorlist-20261023"
    candidate = {
        "id": 39962255688, "run_attempt": 1, "status": "queued",
        "event": "pull_request", "path": ".github/workflows/ios_ci.yaml",
        "display_title": "iOS-CI", "pull_requests": [],
        "head_sha": head_sha, "head_branch": head_ref,
        "head_repository": copy.deepcopy(repo),
    }
    pr = {
        "number": 90,
        "url": f"{repo['url']}/pulls/90",
        "state": "closed", "merged_at": "2026-10-23T15:52:52Z",
        "base": {"repo": copy.deepcopy(repo)},
        "head": {"sha": head_sha, "ref": head_ref, "repo": copy.deepcopy(repo)},
    }
    return candidate, pr


class FakeGitHub:
    def __init__(self):
        self.runs = {repo: [] for repo in (lifecycle.CI_REPO,
                                           CLIENT_REPO, lifecycle.WEB_REPO)}
        self.prs = {}
        self.parents = {}
        self.calls = []
        self.failed_cancels = {}
        self.current = {}
        self.commit_prs = {}

    def request(self, method, path):
        self.calls.append((method, path))
        route, _, query = path.partition("?")
        parts = route.split("/")
        repo = "/".join(parts[1:3])
        if method == "POST":
            run_id = int(parts[-2])
            if run_id in self.failed_cancels:
                raise lifecycle.ApiError("cancellation failed")
            return None
        if parts[3] == "pulls":
            value = self.prs[(repo, int(parts[4]))]
            return copy.deepcopy(value) if isinstance(value, dict) else {"state": value}
        if parts[3] == "commits":
            return copy.deepcopy(self.commit_prs[(repo, parts[4])])
        if "/attempts/" in path:
            return copy.deepcopy(self.parents[(int(parts[5]), int(parts[7]))])
        if not query:
            run_id = int(parts[-1])
            if run_id in self.current:
                return self.current[run_id]
            if (run_id in self.failed_cancels and
                    ("POST", path + "/cancel") in self.calls):
                return {"status": self.failed_cancels[run_id]}
            return next(r for r in self.runs[repo] if r["id"] == run_id)
        params = parse_qs(query)
        runs = self.runs[repo]
        if "status" in params:
            runs = [r for r in runs if r["status"] == params["status"][0]]
        page = int(params.get("page", ["1"])[0])
        return {"workflow_runs": copy.deepcopy(runs[(page - 1) * 100:page * 100])}

    @property
    def cancellations(self):
        return [path for method, path in self.calls if method == "POST"]


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeGitHub()
        self.api.prs[(lifecycle.CI_REPO, 90)] = {
            "state": "closed", "merged": True, "merged_at": "2026-10-23T13:00:00Z",
        }

    def cleanup(self, apply=True, desktop=False):
        with redirect_stdout(io.StringIO()):
            return lifecycle.cleanup(self.api.request, apply=apply, desktop_drafts=desktop)

    def test_draft_cancels_only_this_desktop_pr_and_its_web_child(self):
        self.api.prs[(CLIENT_REPO, 42)] = {"state": "open", "draft": True}
        self.api.prs[(CLIENT_REPO, 43)] = {"state": "open", "draft": False}
        self.api.runs[lifecycle.CI_REPO] = [
            run(1, source=CLIENT_REPO, pr=42, workflow="webhook_receiver.yaml"),
            run(2, source=CLIENT_REPO, pr=42, workflow="flutter_ci.yaml", status="in_progress"),
            run(3, source=CLIENT_REPO, pr=43, workflow="ios_ci.yaml"),
            run(4, source=CLIENT_REPO, pr=None, workflow="rust_ci.yaml"),
        ]
        parent = native_run(10, base_repo=CLIENT_REPO, pr=42, workflow="desktop_template_interop.yml")
        self.api.runs[CLIENT_REPO] = [
            parent,
            dict(native_run(11, base_repo=CLIENT_REPO, pr=42, workflow="ninja_i18n.yml"),
                 event="pull_request_target"),
            dict(native_run(12, base_repo=CLIENT_REPO, pr=42, workflow="cancel_public_ci.yml"),
                 event="pull_request_target"),
            dict(parent, id=13, event="push"),
            native_run(14, base_repo=CLIENT_REPO, pr=43),
        ]
        web_child = dict(run(20, workflow="playwright-test.yml", event="workflow_dispatch"),
                         head_branch="main", display_title="desktop-template-10-1")
        self.api.parents[(10, 1)] = parent
        self.api.parents[(13, 1)] = self.api.runs[CLIENT_REPO][3]
        self.api.runs[lifecycle.WEB_REPO] = [
            web_child, dict(web_child, id=21, display_title="desktop-template-13-1"),
            dict(web_child, id=22, display_title="manual test"), dict(web_child, id=23, event="schedule"),
        ]
        self.assertEqual(self.cleanup(), [])
        self.assertFalse(any(CLIENT_REPO in path or lifecycle.WEB_REPO in path for _, path in self.api.calls))
        self.api.calls.clear()
        expected = {(CLIENT_REPO, 10), (CLIENT_REPO, 11), (lifecycle.WEB_REPO, 20)}
        self.assertCountEqual(self.cleanup(desktop=True), expected)
        self.assertFalse(any(lifecycle.CI_REPO in path for _, path in self.api.calls))
        # A child can enter GitHub's queue after the parent is already cancelled.
        self.api.runs[CLIENT_REPO] = []
        self.api.runs[lifecycle.CI_REPO] = []
        self.assertEqual(self.cleanup(desktop=True), [(lifecycle.WEB_REPO, 20)])
        self.api.prs[(CLIENT_REPO, 42)]["draft"] = False
        self.assertEqual(self.cleanup(desktop=True), [])

    def test_a_pr_marked_ready_during_a_cleanup_keeps_its_run(self):
        self.api.runs[CLIENT_REPO] = [native_run(1, pr=123, base_repo=CLIENT_REPO, workflow="desktop_ci.yml")]
        states = iter((True, False))

        def mark_ready(method, path):
            if path == f"repos/{CLIENT_REPO}/pulls/123":
                return {"state": "open", "draft": next(states)}
            return self.api.request(method, path)

        self.assertEqual(lifecycle.cleanup(mark_ready, apply=True, desktop_drafts=True), [])
        self.assertEqual(self.api.cancellations, [])

    def test_native_pr_cannot_claim_private_source_identity(self):
        self.api.runs[lifecycle.CI_REPO] = [
            run(1, event="pull_request"),
        ]
        self.assertEqual(self.cleanup(), [])

    def test_native_ci_pr_title_without_api_association_is_not_trusted(self):
        self.api.prs[(lifecycle.CI_REPO, 123)] = "closed"
        self.api.runs[lifecycle.CI_REPO] = [
            run(1, source=lifecycle.CI_REPO, event="pull_request", workflow="flutter_ci.yaml"),
            run(2, source=lifecycle.CI_REPO, event="pull_request", workflow="workflow_checks.yaml"),
        ]
        self.assertEqual(self.cleanup(), [])
        self.assertFalse(any("/pulls/" in path for _, path in self.api.calls))

    def test_merged_native_pr_cancels_all_its_workflows_using_api_associations(self):
        workflows = (
            "flutter_ci.yaml", "rust_ci.yaml", "ios_ci.yaml",
            "workflow_checks.yaml", "rust_coverage.yml",
        )
        self.api.runs[lifecycle.CI_REPO] = [
            native_run(index, workflow=workflow, status=status)
            for index, (workflow, status) in enumerate(zip(workflows, lifecycle.ACTIVE), 1)
        ]
        self.assertEqual(self.cleanup(), [(lifecycle.CI_REPO, index) for index in range(1, 6)])
        self.assertEqual(
            [path for _, path in self.api.calls if "/pulls/" in path],
            [f"repos/{lifecycle.CI_REPO}/pulls/90"],
        )

    def test_native_pr_requires_a_fresh_closed_and_merged_response(self):
        for response in (
            {"state": "open", "merged": False},
            {"state": "open", "merged": True},
            {"state": "closed", "merged": False, "merged_at": None},
            {"state": "closed"},
            {"state": "closed", "merged": "true", "merged_at": ""},
            {"merged": True},
        ):
            with self.subTest(response=response):
                self.api.calls.clear()
                self.api.prs[(lifecycle.CI_REPO, 90)] = response
                self.api.runs[lifecycle.CI_REPO] = [native_run(1)]
                self.assertEqual(self.cleanup(), [])
                self.assertEqual(self.api.cancellations, [])
                self.assertIn(("GET", f"repos/{lifecycle.CI_REPO}/pulls/90"), self.api.calls)

        for marker in ({"merged": True}, {"merged_at": "2026-10-23T13:00:00Z"}):
            with self.subTest(marker=marker):
                self.api.prs[(lifecycle.CI_REPO, 90)] = {"state": "closed", **marker}
                self.assertEqual(self.cleanup(), [(lifecycle.CI_REPO, 1)])

    def test_non_native_events_cannot_claim_a_merged_native_association(self):
        for event in ("push", "release", "workflow_dispatch", "repository_dispatch",
                      "pull_request_target", "schedule"):
            with self.subTest(event=event):
                self.api.calls.clear()
                candidate = native_run(1)
                candidate["event"] = event
                self.api.runs[lifecycle.CI_REPO] = [candidate]
                self.assertEqual(self.cleanup(), [])
                self.assertFalse(any("/pulls/" in path for _, path in self.api.calls))

    def test_missing_malformed_ambiguous_and_foreign_native_associations_are_skipped(self):
        valid = native_run(1)["pull_requests"][0]
        invalid_associations = [None, [], {}, "90", [None], [valid, valid]]
        for number in (None, True, 0, -1, "90", "90/../../actions/runs"):
            invalid_associations.append([{**valid, "number": number}])
        for url in (
            None, "https://api.github.com/repos/other/repo/pulls/90",
            f"https://api.github.com/repos/{lifecycle.CI_REPO}/pulls/91",
            f"https://github.com/{lifecycle.CI_REPO}/pull/90",
        ):
            invalid_associations.append([{**valid, "url": url}])
        for base in (
            None, {}, {"repo": None}, {"repo": {"url": "https://api.github.com/repos/other/repo"}},
            {"repo": {"url": f"https://api.github.com/repos/{lifecycle.CI_REPO}.other"}},
        ):
            invalid_associations.append([{**valid, "base": base}])
        for association in invalid_associations:
            with self.subTest(association=association):
                self.api.calls.clear()
                candidate = native_run(1)
                candidate["pull_requests"] = association
                self.api.runs[lifecycle.CI_REPO] = [candidate]
                self.assertEqual(self.cleanup(), [])
                self.assertFalse(any("/pulls/" in path for _, path in self.api.calls))

    def test_native_run_is_rechecked_for_retry_completion_and_association_changes(self):
        original = native_run(1)
        changed_event = {**original, "event": "push"}
        missing_association = {**original, "pull_requests": []}
        for current in (
            native_run(1, attempt=2), native_run(1, status="completed"),
            native_run(1, pr=91), changed_event, missing_association,
        ):
            with self.subTest(current=current):
                self.api.calls.clear()
                self.api.runs[lifecycle.CI_REPO] = [original]
                self.api.current[1] = current
                self.assertEqual(self.cleanup(), [])
                self.assertEqual(self.api.cancellations, [])

    def test_native_pr_pagination_and_other_pr_are_preserved(self):
        self.api.runs[lifecycle.CI_REPO] = [native_run(index) for index in range(1, 102)]
        self.api.runs[lifecycle.CI_REPO].append(native_run(102, pr=91))
        self.api.prs[(lifecycle.CI_REPO, 91)] = {"state": "open", "merged": False}
        self.assertEqual(self.cleanup(), [(lifecycle.CI_REPO, index) for index in range(1, 102)])
        self.assertEqual(sum("/pulls/" in path for _, path in self.api.calls), 2)

    def test_native_dry_run_does_not_write(self):
        self.api.runs[lifecycle.CI_REPO] = [native_run(1)]
        self.assertEqual(self.cleanup(apply=False), [(lifecycle.CI_REPO, 1)])
        self.assertEqual(self.api.cancellations, [])

    def test_rejects_unexpected_source_and_invalid_pr_before_request(self):
        for source, number in (
            ("evil/repo", 123), (CLIENT_REPO, "123/../../runs"),
            (CLIENT_REPO, True), (lifecycle.CI_REPO, 0),
        ):
            with self.assertRaises(ValueError):
                lifecycle.pr_is_merged(source, number, self.api.request)
        self.assertEqual(self.api.calls, [])


class NativeCommitFallbackTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeGitHub()
        self.run, self.pr = merged_native_fixture()
        self.api.runs[lifecycle.CI_REPO] = [self.run]
        self.api.commit_prs[(lifecycle.CI_REPO, self.run["head_sha"])] = [self.pr]
        self.api.prs[(lifecycle.CI_REPO, 90)] = {**self.pr, "merged": True}

    def cleanup(self, apply=True, request=None):
        with redirect_stdout(io.StringIO()):
            return lifecycle.cleanup(request or self.api.request, apply=apply)

    def test_actual_post_merge_run_uses_exact_commit_and_rechecks_before_cancel(self):
        self.assertEqual(self.cleanup(), [(lifecycle.CI_REPO, self.run["id"])])
        lookups = [path for method, path in self.api.calls if "/commits/" in path]
        self.assertEqual(len(lookups), 2)
        self.assertTrue(all(
            path.startswith(f"repos/{lifecycle.CI_REPO}/commits/{self.run['head_sha']}/pulls?")
            for path in lookups
        ))
        self.assertIn(("GET", f"repos/{lifecycle.CI_REPO}/pulls/90"), self.api.calls)
        self.assertEqual(self.api.cancellations, [
            f"repos/{lifecycle.CI_REPO}/actions/runs/{self.run['id']}/cancel",
        ])

    def test_fallback_dry_run_permits_only_get_requests(self):
        def read_only(method, path):
            self.assertEqual(method, "GET", "A dry run must never reach a write API")
            return self.api.request(method, path)

        self.assertEqual(self.cleanup(apply=False, request=read_only), [
            (lifecycle.CI_REPO, self.run["id"]),
        ])
        self.assertEqual(self.api.cancellations, [])

    def test_fallback_is_only_for_native_empty_associations_and_valid_run_identity(self):
        cases = []
        for event in ("push", "workflow_dispatch", "repository_dispatch", "pull_request_target"):
            cases.append({"event": event})
        for value in (None, {}, "[]", [None], native_run(1)["pull_requests"] * 2):
            cases.append({"pull_requests": value})
        for value in (None, "main", "a" * 39, "A" * 40, "a" * 40 + "\n", "../../pulls/90"):
            cases.append({"head_sha": value})
        for value in (None, "", 123):
            cases.append({"head_branch": value})
        for value in (None, {}, {**self.run["head_repository"], "id": True},
                      {**self.run["head_repository"], "url": "https://evil.example/repo"},
                      {**self.run["head_repository"], "full_name": "owner/repo/extra"}):
            cases.append({"head_repository": value})
        foreign = copy.deepcopy(native_run(1)["pull_requests"])
        foreign[0]["base"]["repo"]["url"] = "https://api.github.com/repos/other/repo"
        cases.append({"pull_requests": foreign})
        for change in cases:
            with self.subTest(change=change):
                self.api.calls.clear()
                self.api.runs[lifecycle.CI_REPO] = [{**self.run, **change}]
                self.assertEqual(self.cleanup(), [])
                self.assertFalse(any("/commits/" in path for _, path in self.api.calls))
                self.assertEqual(self.api.cancellations, [])

    def test_fallback_rejects_missing_ambiguous_and_mismatched_candidates(self):
        other = copy.deepcopy(self.pr)
        other.update(number=91, url=self.pr["url"].replace("/90", "/91"),
                     state="open", merged_at=None)
        cases = [None, {}, [], [None], [self.pr, self.pr], [self.pr, other], [other, self.pr]]
        for path, value in (
            (("number",), True), (("number",), 0),
            (("url",), "https://api.github.com/repos/other/repo/pulls/90"),
            (("url",), self.pr["url"] + "?other=1"),
            (("base", "repo", "url"), "https://api.github.com/repos/other/repo"),
            (("head",), None), (("head", "sha"), "b" * 40),
            (("head", "ref"), "other-branch"), (("head", "repo"), None),
            (("head", "repo", "id"), 123),
            (("head", "repo", "url"), "https://api.github.com/repos/other/repo"),
            (("head", "repo", "full_name"), "other/repo"),
        ):
            candidate = copy.deepcopy(self.pr)
            target = candidate
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
            cases.append([candidate])
        for candidates in cases:
            with self.subTest(candidates=candidates):
                self.api.calls.clear()
                self.api.commit_prs[(lifecycle.CI_REPO, self.run["head_sha"])] = candidates
                self.assertEqual(self.cleanup(), [])
                self.assertNotIn(("GET", f"repos/{lifecycle.CI_REPO}/pulls/90"), self.api.calls)
                self.assertEqual(self.api.cancellations, [])

    def test_fallback_requires_fresh_merged_status_not_commit_list_status(self):
        for response in ({"state": "open", "merged": False},
                         {"state": "closed", "merged": False, "merged_at": None}):
            with self.subTest(response=response):
                self.api.calls.clear()
                self.api.prs[(lifecycle.CI_REPO, 90)] = response
                self.assertEqual(self.cleanup(), [])
                self.assertIn(("GET", f"repos/{lifecycle.CI_REPO}/pulls/90"), self.api.calls)
                self.assertEqual(self.api.cancellations, [])

    def test_fallback_rechecks_attempt_event_head_and_associations_before_post(self):
        for change in (
            {"run_attempt": 2}, {"status": "completed"}, {"event": "push"},
            {"head_sha": "b" * 40}, {"head_branch": "another-pr"},
            {"head_repository": {**self.run["head_repository"], "id": 123}},
            {"pull_requests": native_run(1, pr=91)["pull_requests"]},
        ):
            with self.subTest(change=change):
                self.api.calls.clear()
                self.api.current[self.run["id"]] = {**self.run, **change}
                self.assertEqual(self.cleanup(), [])
                self.assertEqual(self.api.cancellations, [])

    def test_fallback_commit_association_is_refetched_before_post(self):
        commit_reads = 0

        def changed_association(method, path):
            nonlocal commit_reads
            if "/commits/" in path:
                commit_reads += 1
                if commit_reads == 2:
                    self.api.calls.append((method, path))
                    return []
            return self.api.request(method, path)

        self.assertEqual(self.cleanup(request=changed_association), [])
        self.assertEqual(commit_reads, 2)
        self.assertEqual(self.api.cancellations, [])

    def test_fallback_api_failures_stay_visible_without_cancelling_the_native_run(self):
        for failure_read in (1, 2):
            with self.subTest(failure_read=failure_read):
                self.api.calls.clear()
                reads = 0

                def failed_lookup(method, path):
                    nonlocal reads
                    if "/commits/" in path:
                        reads += 1
                        if reads == failure_read:
                            self.api.calls.append((method, path))
                            raise lifecycle.ApiError("commit association unavailable")
                    return self.api.request(method, path)

                with self.assertRaisesRegex(RuntimeError, "commit association unavailable"):
                    self.cleanup(request=failed_lookup)
                self.assertEqual(self.api.cancellations, [])

class LegacyDispatcherTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeGitHub()
        self.api.parents[(9, 2)] = {"run_started_at": "2026-09-29T00:00:00Z"}

    def test_old_client_dispatcher_prefers_exact_metadata_when_available(self):
        restored = run(1, source=CLIENT_REPO, workflow="flutter_ci.yaml")
        restored["display_title"] = "private-repo-flutter-ci"
        self.api.runs[lifecycle.CI_REPO] = [
            restored, run(2, source=CLIENT_REPO, workflow="flutter_ci.yaml", parent=(9, 2)),
        ]
        self.assertEqual(
            lifecycle.find_children(["flutter"], (9, 2), self.api.request),
            {"flutter": 2},
        )
        self.assertEqual(self.api.cancellations, [])

    def test_old_pr_gate_does_not_read_client_prs_or_cancel_anything(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "outputs"
            with patch.dict("os.environ", {"GITHUB_OUTPUT": str(output)}, clear=True):
                with patch("sys.argv", ["ci_run_lifecycle.py", "--check-pr"]):
                    with patch.object(lifecycle, "api") as api:
                        with patch.object(lifecycle, "cleanup") as cleanup:
                            lifecycle.main()
                        cleanup.assert_not_called()
                    api.assert_not_called()
            self.assertEqual(output.read_text(), "active=true\n")


if __name__ == "__main__":
    unittest.main()
