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
# These workflows received unversioned metadata in #42. Those old titles did
# not distinguish PR dispatches from pushes and must remain outside PR cleanup.
UNRELATED_WORKFLOWS = {
    CLIENT_REPO: (
        "flutter_ci.yaml", "ios_ci.yaml", "rust_ci.yaml", "mobile_ci.yml",
        "rust_coverage.yml", "webhook_receiver.yaml",
    ),
    lifecycle.CI_REPO: (
        "flutter_ci.yaml", "ios_ci.yaml", "rust_ci.yaml", "workflow_checks.yaml",
    ),
    lifecycle.CLOUD_REPO: (
        "cloud_backend_ci.yaml", "cloud_commercial_integration_ci.yaml",
        "cloud_docker_ci.yaml", "cloud_e2e_ci.yaml", "cloud_frontend_ci.yaml",
        "cloud_rustlint_ci.yaml", "webhook_receiver.yaml",
    ),
}


def run(run_id, *, source=lifecycle.CLOUD_REPO, pr=123, parent=None,
        workflow="cloud_integration_ci.yaml", event="repository_dispatch", status="queued",
        attempt=1, legacy=False):
    return {
        "id": run_id, "run_attempt": attempt, "status": status, "event": event,
        "path": f".github/workflows/{workflow}",
        "display_title": (
            f"[{'ci' if legacy else 'ci-v2'} source={source} pr={pr or 'none'} "
            f"parent={f'{parent[0]}-{parent[1]}' if parent else 'none'}] Example"
        ),
    }


def image(run_id, parent, *, attempt=1, pr_number=None, **kwargs):
    result = run(
        run_id, workflow="build_ci_images_self_hosted.yml", event="workflow_dispatch", **kwargs,
    )
    suffix = f" [PR #{pr_number}]" if pr_number else ""
    result["display_title"] = f"CI images {parent}-{attempt} ({'a' * 40}){suffix}"
    return result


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
        self.runs = {repo: [] for repo in (lifecycle.CI_REPO, lifecycle.CLOUD_REPO,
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
        self.api.prs[(lifecycle.CLOUD_REPO, 123)] = {"state": "closed", "merged": True}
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
        self.assertFalse(any(lifecycle.CI_REPO in path or lifecycle.CLOUD_REPO in path for _, path in self.api.calls))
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

    def test_merged_pr_cancels_running_and_queued_jobs_and_laptop_build(self):
        self.api.runs[lifecycle.CI_REPO] = [
            run(1), run(2, status="in_progress"), run(3, status="pending"),
        ]
        self.api.runs[lifecycle.CLOUD_REPO] = [image(10, 1, pr_number=123)]
        self.assertEqual(self.cleanup(), [
            (lifecycle.CI_REPO, 1), (lifecycle.CI_REPO, 2), (lifecycle.CI_REPO, 3),
            (lifecycle.CLOUD_REPO, 10),
        ])

    def test_client_source_cannot_claim_cloud_integration_workflow(self):
        self.api.prs[(CLIENT_REPO, 123)] = "closed"
        self.api.runs[lifecycle.CI_REPO] = [
            run(1),
            run(2, source=CLIENT_REPO),
        ]
        self.assertEqual(self.cleanup(), [(lifecycle.CI_REPO, 1)])
        self.assertFalse(any(f"{CLIENT_REPO}/pulls/" in path for _, path in self.api.calls))

    def test_unrelated_old_metadata_survives_closed_pr_and_cancelled_parent(self):
        self.api.parents[(9, 1)] = {"status": "completed", "conclusion": "cancelled"}
        for source, workflows in UNRELATED_WORKFLOWS.items():
            for workflow in workflows:
                with self.subTest(source=source, workflow=workflow):
                    self.api.calls.clear()
                    self.api.prs[(source, 123)] = "closed"
                    self.api.runs[lifecycle.CI_REPO] = [
                        run(1, source=source, workflow=workflow, parent=(9, 1), legacy=True),
                    ]
                    self.assertEqual(self.cleanup(), [])
                    self.assertFalse(any(
                        "/pulls/" in path or "/attempts/" in path
                        for _, path in self.api.calls
                    ))

    def test_main_push_manual_build_release_and_unknown_legacy_title_survive(self):
        legacy = run(4)
        legacy["display_title"] = "cloud-premium-integration-ci"
        self.api.runs[lifecycle.CI_REPO] = [
            run(1, pr=None), run(2, pr=None, event="workflow_dispatch"), legacy,
        ]
        self.api.runs[lifecycle.CLOUD_REPO] = [
            run(3, workflow="build_docker_self_hosted.yml", event="workflow_dispatch"),
        ]
        self.assertEqual(self.cleanup(), [])

    def test_reopened_pr_is_not_cancelled(self):
        self.api.prs[(lifecycle.CLOUD_REPO, 123)] = "open"
        self.api.runs[lifecycle.CI_REPO] = [run(1)]
        self.assertEqual(self.cleanup(), [])

    def test_v2_allowlisted_source_workflows_are_cancelled_only_after_merge(self):
        for source, workflows in lifecycle.SOURCE_WORKFLOWS.items():
            for workflow in workflows:
                with self.subTest(source=source, workflow=workflow):
                    self.api.calls.clear()
                    self.api.runs[lifecycle.CI_REPO] = [run(1, source=source, workflow=workflow)]
                    self.api.prs[(source, 123)] = {"state": "closed", "merged": False}
                    self.assertEqual(self.cleanup(), [])
                    self.assertEqual(self.api.cancellations, [])
                    self.api.prs[(source, 123)] = {"state": "closed", "merged": True}
                    self.assertEqual(self.cleanup(), [] if source == CLIENT_REPO else [(lifecycle.CI_REPO, 1)])

    def test_v2_rejects_unlisted_sources_workflows_and_events(self):
        for source, workflow, event in (
            (lifecycle.CI_REPO, "workflow_checks.yaml", "repository_dispatch"),
            ("AppFlowy-IO/other", "flutter_ci.yaml", "repository_dispatch"),
            (CLIENT_REPO, "cloud_backend_ci.yaml", "repository_dispatch"),
            (lifecycle.CLOUD_REPO, "flutter_ci.yaml", "repository_dispatch"),
            (CLIENT_REPO, "flutter_ci.yaml", "push"),
            (lifecycle.CLOUD_REPO, "cloud_integration_ci.yaml", "release"),
            (lifecycle.CLOUD_REPO, "cloud_integration_ci.yaml", "pull_request_target"),
        ):
            with self.subTest(source=source, workflow=workflow, event=event):
                self.api.calls.clear()
                self.api.runs[lifecycle.CI_REPO] = [run(1, source=source, workflow=workflow, event=event)]
                self.assertEqual(self.cleanup(), [])
                self.assertFalse(any("/pulls/" in path for _, path in self.api.calls))

    def test_equal_pr_numbers_in_different_repositories_are_independent(self):
        sources = (lifecycle.CI_REPO, CLIENT_REPO, lifecycle.CLOUD_REPO)
        self.api.runs[lifecycle.CI_REPO] = [
            native_run(1, pr=123),
            run(2, source=CLIENT_REPO, workflow="flutter_ci.yaml"),
            run(3, workflow="cloud_backend_ci.yaml"),
        ]
        for run_id, merged_source in enumerate(sources, 1):
            with self.subTest(merged_source=merged_source):
                self.api.calls.clear()
                for source in sources:
                    merged = source == merged_source
                    self.api.prs[(source, 123)] = {
                        "state": "closed" if merged else "open", "merged": merged,
                    }
                self.assertEqual(self.cleanup(), [] if merged_source == CLIENT_REPO else [(lifecycle.CI_REPO, run_id)])

    def test_legacy_cloud_pr_number_cannot_authorize_pr_cleanup(self):
        self.api.runs[lifecycle.CI_REPO] = [run(1, legacy=True)]
        self.assertEqual(self.cleanup(), [])
        self.assertFalse(any("/pulls/" in path for _, path in self.api.calls))

    def test_legacy_cloud_parent_cancellation_still_cascades_to_images(self):
        self.api.parents[(9, 1)] = {"status": "completed", "conclusion": "cancelled"}
        self.api.runs[lifecycle.CI_REPO] = [run(1, parent=(9, 1), legacy=True)]
        self.api.runs[lifecycle.CLOUD_REPO] = [image(10, 1)]
        self.assertEqual(self.cleanup(), [(lifecycle.CI_REPO, 1), (lifecycle.CLOUD_REPO, 10)])
        self.assertFalse(any("/pulls/" in path for _, path in self.api.calls))

    def test_other_v2_workflows_cannot_authorize_image_or_parent_cancellation(self):
        for source, workflow in (
            (CLIENT_REPO, "flutter_ci.yaml"), (lifecycle.CLOUD_REPO, "cloud_backend_ci.yaml"),
        ):
            with self.subTest(source=source, workflow=workflow):
                self.api.calls.clear()
                self.api.prs[(source, 123)] = {"state": "closed", "merged": True}
                candidate = run(1, source=source, workflow=workflow)
                self.api.runs[lifecycle.CI_REPO] = [candidate, run(2, pr=None, parent=(1, 1))]
                self.api.parents[(1, 1)] = candidate
                self.api.runs[lifecycle.CLOUD_REPO] = [image(10, 1)]
                self.assertEqual(self.cleanup(), [] if source == CLIENT_REPO else [(lifecycle.CI_REPO, 1)])

    def test_completed_runs_are_not_cancelled(self):
        self.api.runs[lifecycle.CI_REPO] = [run(1, status="completed")]
        self.assertEqual(self.cleanup(), [])

    def test_cancellation_of_parent_cascades_to_child_and_image(self):
        self.api.parents[(9, 1)] = {"status": "completed", "conclusion": "cancelled"}
        self.api.runs[lifecycle.CI_REPO] = [run(1, pr=None, parent=(9, 1))]
        self.api.runs[lifecycle.CLOUD_REPO] = [image(10, 1)]
        self.assertEqual(self.cleanup(), [(lifecycle.CI_REPO, 1), (lifecycle.CLOUD_REPO, 10)])

    def test_backup_restore_survives_parent_cancellation_and_pr_close(self):
        self.api.parents[(9, 1)] = {"status": "completed", "conclusion": "cancelled"}
        self.api.runs[lifecycle.CI_REPO] = [run(1, parent=(9, 1))]
        backup = run(11, workflow="backup-release-tests.yml", event="workflow_dispatch",
                     status="in_progress")
        backup["display_title"] = f"CI backup 1-1 ({'a' * 40})"
        self.api.runs[lifecycle.CLOUD_REPO] = [image(10, 1), backup]
        self.assertEqual(self.cleanup(), [(lifecycle.CI_REPO, 1), (lifecycle.CLOUD_REPO, 10)])
        self.assertFalse(any("runs/11" in path for path in self.api.cancellations))

    def test_cancelled_attempt_does_not_cancel_retry(self):
        self.api.prs[(lifecycle.CLOUD_REPO, 123)] = {"state": "open", "merged": False}
        self.api.parents[(9, 1)] = {"status": "completed", "conclusion": "cancelled"}
        self.api.parents[(9, 2)] = {
            **run(9, attempt=2, status="in_progress"), "conclusion": None,
        }
        self.api.runs[lifecycle.CI_REPO] = [
            run(1, pr=None, parent=(9, 1)), run(2, pr=None, parent=(9, 2)),
        ]
        self.api.runs[lifecycle.CLOUD_REPO] = [image(10, 9, attempt=2)]
        self.assertEqual(self.cleanup(), [(lifecycle.CI_REPO, 1)])

    def test_completed_dispatcher_does_not_cancel_its_children(self):
        self.api.parents[(9, 1)] = {"status": "completed", "conclusion": "success"}
        self.api.runs[lifecycle.CI_REPO] = [run(1, pr=None, parent=(9, 1))]
        self.assertEqual(self.cleanup(), [])

    def test_late_private_dispatch_is_found_by_next_cleanup(self):
        self.api.parents[(9, 1)] = {
            **run(9, status="completed"), "conclusion": "cancelled",
            "display_title": "cloud-premium-integration-ci",
        }
        self.assertEqual(self.cleanup(), [])
        self.api.runs[lifecycle.CLOUD_REPO] = [image(10, 9)]
        self.assertEqual(self.cleanup(), [(lifecycle.CLOUD_REPO, 10)])

    def test_commercial_images_only_follow_their_commercial_parent(self):
        private = image(10, 9)
        private["display_title"] = private["display_title"].replace("(", "[").replace(")", "]")
        self.api.runs[lifecycle.CLOUD_REPO] = [private]
        for workflow in ["cloud_integration_ci.yaml", "cloud_commercial_integration_ci.yaml"]:
            self.api.parents[(9, 1)] = dict(run(9, workflow=workflow, status="completed"),
                                             conclusion="cancelled")
            expected = [] if workflow == "cloud_integration_ci.yaml" else [(lifecycle.CLOUD_REPO, 10)]
            self.assertEqual(self.cleanup(), expected)

    def test_private_image_request_must_belong_to_cloud_integration(self):
        self.api.parents[(9, 1)] = {
            **run(9, source=CLIENT_REPO, workflow="flutter_ci.yaml", status="completed"),
            "conclusion": "cancelled",
        }
        self.api.runs[lifecycle.CLOUD_REPO] = [image(10, 9)]
        self.assertEqual(self.cleanup(), [])

    def test_member_compiler_cleanup_for_open_pr_requires_its_own_workflow_and_cancelled_integration_parent(self):
        self.api.prs[(lifecycle.CLOUD_REPO, 123)] = {"state": "open", "merged": False}
        self.api.parents[(9, 1)] = {
            **run(9, workflow="cloud_integration_ci.yaml", status="completed"),
            "conclusion": "cancelled",
        }
        self.api.parents[(11, 1)] = {
            **run(11, workflow="cloud_integration_ci.yaml", status="completed"),
            "conclusion": "success",
        }
        def member(run_id, parent):
            child = image(run_id, parent)
            child["path"] = ".github/workflows/build_ci_member_tests.yml"
            child["display_title"] = child["display_title"].replace("CI images ", "CI member tests ")
            return child
        valid = member(12, 9)
        self.api.runs[lifecycle.CLOUD_REPO] = [
            valid, member(13, 11), {**member(14, 9), "path": image(14, 9)["path"]},
            {**member(15, 9), "display_title": image(15, 9)["display_title"]},
        ]
        self.assertEqual(self.cleanup(), [(lifecycle.CLOUD_REPO, 12)])

    def test_cloud_native_dispatcher_and_checks_require_own_merged_pr(self):
        cloud = lifecycle.CLOUD_REPO
        dispatcher = native_run(1, base_repo=cloud, pr=123, workflow="trigger_public_ci.yml")
        check = native_run(2, base_repo=cloud, pr=123, workflow="recent-topic-contracts.yml")
        self.api.runs[cloud] = [
            dispatcher, check, native_run(3, base_repo=cloud, pr=124),
            native_run(4, base_repo=lifecycle.CI_REPO, pr=123),
            {**dispatcher, "id": 5, "event": "push"},
            {**dispatcher, "id": 6, "event": "workflow_dispatch"},
            {**dispatcher, "id": 7, "event": "pull_request_target"},
        ]
        self.api.prs[(cloud, 124)] = {"state": "open", "merged": False}
        self.assertEqual(self.cleanup(apply=False), [(cloud, 1), (cloud, 2)])
        self.assertEqual(self.api.cancellations, [])
        self.api.current[1] = native_run(1, base_repo=cloud, pr=124, workflow="trigger_public_ci.yml")
        self.api.current[2] = {**check, "run_attempt": 2}
        self.assertEqual(self.cleanup(), [])
        self.assertEqual(self.api.cancellations, [])

    def test_cloud_native_empty_association_resolves_only_exact_head_in_cloud(self):
        cloud = lifecycle.CLOUD_REPO
        candidate, pr = merged_native_fixture()
        number = pr["number"]
        association = native_run(1, pr=number, base_repo=cloud)["pull_requests"][0]
        self.api.runs[cloud] = [candidate]
        self.api.commit_prs[(cloud, candidate["head_sha"])] = [{**pr, **association}]
        self.api.prs[(cloud, number)] = {"state": "closed", "merged": True}
        self.assertEqual(self.cleanup(), [(cloud, candidate["id"])])
        lookups = [path for _, path in self.api.calls if "/commits/" in path]
        self.assertEqual(lookups, [f"repos/{cloud}/commits/{candidate['head_sha']}/pulls?per_page=2"] * 2)
        self.api.commit_prs[(cloud, candidate["head_sha"])] *= 2
        self.assertEqual(self.cleanup(), [])

    def test_private_children_of_finished_merged_parent_are_reclaimed(self):
        cloud = lifecycle.CLOUD_REPO
        parent = {**run(9, attempt=2, status="completed"), "conclusion": "failure"}
        commercial = {**parent, "id": 8, "path": ".github/workflows/cloud_commercial_integration_ci.yaml"}
        self.api.parents[(9, 2)] = parent
        self.api.parents[(8, 2)] = commercial
        hosted = image(1, 9, attempt=2)
        member = {**hosted, "id": 2, "path": ".github/workflows/build_ci_member_tests.yml",
                  "display_title": hosted["display_title"].replace("CI images", "CI member tests")}
        contract = {**hosted, "id": 3, "head_branch": "main", "path": lifecycle.CONTRACT_WORKFLOW_PATH,
                    "display_title": f"Native contract permission 2/4 · {'a' * 40} · 9-2"}
        commercial_image = image(4, 8, attempt=2)
        commercial_image["display_title"] = commercial_image["display_title"].replace("(", "[").replace(")", "]")
        self.api.runs[cloud] = [hosted, member, contract, commercial_image]
        for kind in ("permission 2/4", "permission ", "cache ", "presentation ", "all "):
            with self.subTest(kind=kind):
                contract["display_title"] = f"Native contract {kind} · {'a' * 40} · 9-2"
                self.assertEqual(self.cleanup(), [(cloud, 1), (cloud, 2), (cloud, 3), (cloud, 4)])

    def test_contract_requires_main_exact_requester_attempt_and_verified_merge(self):
        cloud = lifecycle.CLOUD_REPO
        child = run(1, event="workflow_dispatch", workflow="native_contract_self_hosted.yml")
        child.update(head_branch="main", display_title=f"Native contract cache  · {'a' * 40} · 9-1")
        self.api.runs[cloud] = [child]
        parent = {**run(9, status="completed"), "conclusion": "cancelled"}
        for change in [
            {"id": 7}, {"run_attempt": 2}, {"event": "push"}, {"path": ".github/workflows/rust_ci.yaml"},
            {"display_title": parent["display_title"].replace("pr=123", "pr=none")},
            # Actual Cloud main push receiver's integration identity (request 47271071716-1).
            {"display_title": "[ci-v2 source=AppFlowy-IO/AppFlowy-Cloud-Premium pr=none "
                              "parent=47271057294-1] AppFlowy-Cloud Integration Tests"},
            {"display_title": parent["display_title"].replace("ci-v2", "ci")},
        ]:
            with self.subTest(change=change):
                self.api.parents[(9, 1)] = {**parent, **change}
                self.assertEqual(self.cleanup(), [])
        self.api.parents[(9, 1)] = parent
        self.api.prs[(cloud, 123)] = {"state": "open", "merged": False}
        self.assertEqual(self.cleanup(), [])
        self.api.prs[(cloud, 123)] = {"state": "closed", "merged": True}
        for change in [{"head_branch": "feature"}, {"event": "push"}, {"display_title": "unrelated"},
                       {"path": ".github/workflows/a_different_workflow.yml"}]:
            self.api.runs[cloud] = [{**child, **change}]
            self.assertEqual(self.cleanup(), [])
        self.api.runs[cloud] = [child]
        for change in [{"display_title": child["display_title"] + " changed"},
                       {"head_branch": "feature"}, {"run_attempt": 2},
                       {"path": ".github/workflows/a_different_workflow.yml"}]:
            self.api.current[child["id"]] = {**child, **change}
            self.assertEqual(self.cleanup(), [])

    def test_all_active_statuses_and_pages_are_visited(self):
        self.api.runs[lifecycle.CI_REPO] = [run(n) for n in range(1, 102)]
        self.api.runs[lifecycle.CI_REPO] += [
            run(200, status="waiting"), run(201, status="requested"),
        ]
        self.assertEqual(len(self.cleanup()), 103)
        self.assertEqual(sum("/pulls/" in p for _, p in self.api.calls), 1)

    def test_dry_run_identifies_complete_chain_without_writes(self):
        self.api.runs[lifecycle.CI_REPO] = [run(1)]
        self.api.runs[lifecycle.CLOUD_REPO] = [image(10, 1)]
        self.assertEqual(len(self.cleanup(apply=False)), 2)
        self.assertEqual(self.api.cancellations, [])

    def test_finish_during_cancel_is_harmless(self):
        self.api.runs[lifecycle.CI_REPO] = [run(1)]
        self.api.failed_cancels[1] = "completed"
        self.assertEqual(self.cleanup(), [])

    def test_retry_started_after_snapshot_is_not_cancelled(self):
        self.api.parents[(9, 1)] = {"status": "completed", "conclusion": "cancelled"}
        self.api.runs[lifecycle.CI_REPO] = [run(1, pr=None, parent=(9, 1))]
        self.api.current[1] = {"status": "in_progress", "run_attempt": 2}
        self.assertEqual(self.cleanup(), [])
        self.assertEqual(self.api.cancellations, [])

    def test_completion_before_cancel_is_not_written(self):
        self.api.runs[lifecycle.CI_REPO] = [run(1)]
        self.api.current[1] = {"status": "completed", "run_attempt": 1}
        self.assertEqual(self.cleanup(), [])
        self.assertEqual(self.api.cancellations, [])

    def test_one_failed_cancellation_does_not_skip_other_runs(self):
        self.api.runs[lifecycle.CI_REPO] = [run(1), run(2)]
        self.api.failed_cancels[1] = "in_progress"
        with self.assertRaisesRegex(RuntimeError, "cancellation failed"):
            self.cleanup()
        self.assertEqual(len(self.api.cancellations), 2)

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
            "workflow_checks.yaml", "cloud_integration_ci.yaml",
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

    def test_native_cancellation_does_not_authorize_a_private_image_cancellation(self):
        for workflow in ("workflow_checks.yaml", "cloud_integration_ci.yaml"):
            with self.subTest(workflow=workflow):
                native = native_run(1, workflow=workflow)
                self.api.runs[lifecycle.CI_REPO] = [native]
                self.api.parents[(1, 1)] = {**native, "status": "completed", "conclusion": "cancelled"}
                self.api.runs[lifecycle.CLOUD_REPO] = [image(10, 1)]
                self.assertEqual(self.cleanup(), [(lifecycle.CI_REPO, 1)])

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
            ("evil/repo", 123), (lifecycle.CLOUD_REPO, "123/../../runs"),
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

    def test_fallback_native_cancellation_does_not_authorize_private_images(self):
        self.run["path"] = f".github/workflows/{lifecycle.INTEGRATION_WORKFLOW}"
        self.api.parents[(self.run["id"], 1)] = {
            **self.run, "status": "completed", "conclusion": "cancelled",
        }
        self.api.runs[lifecycle.CLOUD_REPO] = [image(10, self.run["id"])]
        self.assertEqual(self.cleanup(), [(lifecycle.CI_REPO, self.run["id"])])
        self.assertFalse(any(lifecycle.CLOUD_REPO in path for path in self.api.cancellations))


class ManifestFailureTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeGitHub()
        self.sha = "a" * 40
        self.owner = dict(run(90, parent=(80, 1), status="in_progress"), head_branch="main",
                          head_sha="b" * 40, created_at="2026-12-04T09:01:00Z")
        self.owner["display_title"] = self.owner["display_title"].replace("] Example", f"] [validation={self.sha}] Example")
        self.api.parents[90, 1] = self.owner
        self.api.current[90] = self.owner
        self.api.parents[80, 1] = self.api.current[80] = dict(run(80, workflow="webhook_receiver.yaml"),
                                                             head_branch="main", head_sha=self.owner["head_sha"],
                                                             created_at="2026-12-04T09:00:08Z", run_started_at="2026-12-04T09:00:10Z")
        self.api.prs[lifecycle.CLOUD_REPO, 123] = {"state": "open", "head": {"sha": self.sha}}
        self.image = dict(image(1, 90, pr_number=123), head_branch="main")
        self.member = {**self.image, "id": 2, "path": ".github/workflows/build_ci_member_tests.yml",
                       "display_title": self.image["display_title"].replace("CI images", "CI member tests")}
        self.contract = {**self.image, "id": 3, "path": lifecycle.CONTRACT_WORKFLOW_PATH,
                         "display_title": f"Native contract permission 2/4 · {self.sha} · 90-1"}
        self.native = dict(native_run(4, pr=123, workflow="recovery-components.yml", base_repo=lifecycle.CLOUD_REPO),
                           head_sha=self.sha, created_at="2026-12-04T09:00:00Z")
        self.jobs = [{"run_id": 90, "run_attempt": 1, "name": lifecycle.MANIFEST_JOB,
                      "status": "completed", "conclusion": "failure"},
                     {"run_id": 90, "run_attempt": 1, "name": lifecycle.MANIFEST_CLEANUP_JOB,
                      "status": "in_progress", "conclusion": None}]
        self.pages = []
        self.peer_calls = []
        self.failed_runs = []
        public = {"full_name": lifecycle.CI_REPO}
        private = {"full_name": lifecycle.CLOUD_REPO}
        self.pushes = [{"head_sha": self.owner["head_sha"], "event": "push", "head_branch": "main",
                        "path": ".github/workflows/cancel_obsolete_ci.yaml", "repository": public,
                        "head_repository": public, "created_at": "2026-12-04T08:20:00Z"}]
        self.triggers = [dict(self.native, id=5, path=".github/workflows/trigger_public_ci.yml",
                              repository=private, head_repository=private)]
        self.evidence_reads = []

    def peers(self, owner, request, **options):
        self.peer_calls.append((owner["id"], options))
        return []

    def request(self, method, path):
        if "/actions/workflows/cloud_integration_ci.yaml/runs?" in path:
            outcome = parse_qs(path.partition("?")[2])["status"][0]
            self.assertIn(outcome, lifecycle.FATAL_MANIFEST)
            return {"workflow_runs": [r for r in self.failed_runs if r["conclusion"] == outcome]}
        for workflow, events in (("cancel_obsolete_ci.yaml", self.pushes), ("trigger_public_ci.yml", self.triggers)):
            if f"/actions/workflows/{workflow}/runs?" in path:
                self.evidence_reads.append(workflow)
                return {"total_count": len(events), "workflow_runs": events}
        if "/jobs?" in path:
            self.assertIn("/actions/runs/90/attempts/1/jobs?", path)
            page = int(parse_qs(path.partition("?")[2])["page"][0])
            self.pages.append(page)
            return {"jobs": self.jobs[(page - 1) * 100:page * 100]}
        return self.api.request(method, path)

    def stop(self, apply=True):
        with redirect_stdout(io.StringIO()):
            return lifecycle.stop_failed_manifest(90, 1, self.sha, self.request, apply=apply, peers=self.peers)

    def test_requires_opted_in_current_attempt_and_an_actual_failed_manifest(self):
        self.jobs = [{"name": "test"}] * 100 + self.jobs
        self.assertTrue(lifecycle.failed_manifest(self.owner, self.request))
        self.assertEqual(self.pages, [1, 2])
        self.jobs[-2]["conclusion"] = "success"
        self.jobs[-1]["conclusion"] = "skipped"
        self.assertEqual(lifecycle.manifest_gate_state(self.owner, self.request), "success")
        self.jobs[-2]["conclusion"] = "failure"
        self.assertFalse(lifecycle.failed_manifest(self.owner, self.request))
        self.jobs[-1]["conclusion"] = None
        self.api.current[90] = {**self.owner, "run_attempt": 2}
        self.assertFalse(lifecycle.failed_manifest(self.owner, self.request))
        for change in ({"head_branch": "other"}, {"event": "workflow_dispatch"}, {"display_title": run(90)["display_title"]}):
            self.assertIsNone(lifecycle.validation_sha({**self.owner, **change}))
        self.assertEqual(self.api.cancellations, [])

    def test_cancels_only_exact_owned_children_and_first_attempt_native_checks(self):
        other = [dict(self.image, id=8, run_attempt=2), dict(image(9, 91), head_branch="main"),
                 dict(self.image, id=10, display_title=self.image["display_title"].replace(self.sha, "c" * 40)),
                 dict(self.native, id=11, event="push"), dict(self.native, id=12, run_attempt=2),
                 dict(self.native, id=13, path=".github/workflows/test-execution-audit-dispatch.yml"),
                 dict(self.native, id=14, head_sha="c" * 40),
                 dict(self.native, id=15, created_at="2026-12-04T09:01:30Z"),
                 dict(self.native, id=16, pull_requests=[])]
        self.api.runs[lifecycle.CLOUD_REPO] = [self.image, self.member, self.contract, self.native, *other]
        expected = [(lifecycle.CLOUD_REPO, i) for i in (1, 2, 3, 4)]
        self.assertEqual(self.stop(False), expected)
        self.assertEqual(self.api.cancellations, [])
        self.assertEqual(self.stop(), expected)
        self.assertEqual(len(self.api.cancellations), 4)

    def test_source_native_skips_new_head_or_receiver_attempt_and_independent_associations(self):
        self.api.runs[lifecycle.CLOUD_REPO] = [self.native]
        self.api.prs[lifecycle.CLOUD_REPO, 123]["head"]["sha"] = "d" * 40
        self.assertEqual(self.stop(), [])
        self.api.prs[lifecycle.CLOUD_REPO, 123]["head"]["sha"] = self.sha
        self.api.current[80]["run_attempt"] = 2
        self.assertEqual(self.stop(), [])
        self.api.current[80]["run_attempt"] = 1
        self.api.current[4] = dict(self.native, pull_requests=native_run(4, pr=124, base_repo=lifecycle.CLOUD_REPO)["pull_requests"])
        self.assertEqual(self.stop(), [])
        self.assertEqual(self.api.cancellations, [])

    def test_sweeper_recovers_late_children_with_one_job_listing(self):
        self.api.runs[lifecycle.CLOUD_REPO] = [self.image, self.member, self.contract]
        self.owner.update(status="completed", conclusion="failure")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(lifecycle.cleanup(self.request, apply=True), [(lifecycle.CLOUD_REPO, i) for i in (1, 2, 3)])
        self.assertEqual(self.pages, [1])

    def test_another_attempts_jobs_or_a_replaced_head_cannot_authorize_native_cleanup(self):
        self.jobs[0]["run_attempt"] = 2
        with self.assertRaises(ValueError):
            self.stop()
        self.jobs[0]["run_attempt"] = 1
        with self.assertRaises(ValueError):
            lifecycle.stop_failed_manifest(90, 1, "f" * 40, self.request, apply=True, peers=self.peers)
        self.assertFalse(self.api.cancellations)
        self.assertFalse(self.peer_calls)

    def test_commercial_private_follows_only_its_current_exact_cancelled_commercial_owner(self):
        commercial = dict(self.owner, id=91, status="completed", conclusion="cancelled",
                          path=".github/workflows/cloud_commercial_integration_ci.yaml")
        self.api.parents[91, 1] = self.api.current[91] = commercial
        producer = dict(self.image, display_title=f"CI images 91-1 [{self.sha}] [PR #123]")
        self.api.runs[lifecycle.CLOUD_REPO] = [producer, dict(producer, id=2, run_attempt=2),
                                              dict(producer, id=3, display_title=producer["display_title"].replace(self.sha, "c" * 40))]
        with redirect_stdout(io.StringIO()):
            self.assertEqual(lifecycle.cleanup(self.request, apply=True), [(lifecycle.CLOUD_REPO, 1)])
        self.api.current[91] = dict(commercial, run_attempt=2, status="in_progress")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(lifecycle.cleanup(self.request, apply=True), [])

    def test_failed_commercial_sibling_releases_its_late_queued_private_image(self):
        commercial = dict(self.owner, id=91, status="completed", conclusion="failure",
                          path=".github/workflows/cloud_commercial_integration_ci.yaml")
        self.api.parents[91, 1] = self.api.current[91] = commercial
        different = dict(commercial, id=92, display_title=commercial["display_title"].replace("parent=80-1", "parent=81-1"))
        self.api.parents[92, 1] = self.api.current[92] = different
        self.api.parents[81, 1] = {**self.api.current[80], "id": 81}
        producer = dict(self.image, display_title=f"CI images 91-1 [{self.sha}] [PR #123]")
        self.api.runs[lifecycle.CLOUD_REPO] = [
            producer, dict(producer, id=2, display_title=f"CI images 92-1 [{self.sha}] [PR #123]"),
            dict(producer, id=3, run_attempt=2), dict(producer, id=4, display_title=f"CI images 91-2 [{self.sha}] [PR #123]"),
        ]
        self.assertEqual(self.stop(), [(lifecycle.CLOUD_REPO, 1)])
        self.owner.update(status="completed", conclusion="failure")
        self.failed_runs = [self.owner]
        # Do not enumerate an unrelated manually retried commercial public owner in this fixture.
        self.api.parents[91, 2] = dict(commercial, run_attempt=2, status="in_progress", conclusion=None)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(lifecycle.cleanup(self.request, apply=True, peers=self.peers), [(lifecycle.CLOUD_REPO, 1)])
        self.api.current[91] = self.api.parents[91, 2]
        self.assertEqual(self.stop(), [])
        self.api.current[91] = commercial
        self.api.current[80] = dict(self.api.current[80], run_attempt=2)
        self.assertEqual(self.stop(), [])

    def test_terminal_sweep_discovers_late_public_peer_and_native_check_by_exact_validation(self):
        self.owner.update(status="completed", conclusion="failure")
        self.failed_runs = [self.owner, {**self.owner, "id": 95, "display_title": self.owner["display_title"].replace("a" * 40, "d" * 40)}]
        receiver = dict(self.api.current[80], run_started_at="2026-12-04T09:00:10Z")
        self.api.parents[80, 1] = receiver
        self.api.runs[lifecycle.CI_REPO] = [{**self.owner, "id": 91, "status": "in_progress",
                                             "path": ".github/workflows/cloud_commercial_integration_ci.yaml"}]
        self.api.runs[lifecycle.CLOUD_REPO] = [self.native]
        with redirect_stdout(io.StringIO()):
            self.assertEqual(lifecycle.cleanup(self.request, apply=True, peers=self.peers), [(lifecycle.CLOUD_REPO, 4)])
        self.assertEqual(self.peer_calls, [(90, {"apply": True, "wait_for_dispatch": False})])
        self.assertEqual(self.pages, [1])

    def test_restarted_owner_or_private_child_is_preserved_before_cancellation(self):
        self.api.runs[lifecycle.CLOUD_REPO] = [self.image, self.member]
        self.api.current[1] = dict(self.image, run_attempt=2)
        calls = 0
        def race(method, path):
            nonlocal calls
            if path.endswith(f"/{lifecycle.CI_REPO}/actions/runs/90"):
                calls += 1
                if calls == 2:
                    self.api.current[90] = {**self.owner, "run_attempt": 2}
            return self.request(method, path)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(lifecycle.stop_failed_manifest(90, 1, self.sha, race, apply=True, peers=self.peers), [])
        self.assertEqual(self.api.cancellations, [])

    def test_native_cleanup_excludes_pre_rollout_checks_and_ambiguous_dispatch_history(self):
        self.api.runs[lifecycle.CLOUD_REPO] = [
            dict(self.native, id=6, created_at="2026-12-04T08:19:59Z"),
            dict(self.native, id=7, created_at=self.pushes[0]["created_at"]),
            self.native, dict(self.native, id=8),
        ]
        self.assertEqual(self.stop(), [(lifecycle.CLOUD_REPO, 4), (lifecycle.CLOUD_REPO, 8)])
        self.assertEqual(self.evidence_reads, ["cancel_obsolete_ci.yaml", "trigger_public_ci.yml"])
        self.triggers.append(dict(self.triggers[0], id=9))
        self.assertEqual(self.stop(), [])
        self.triggers.pop()
        self.pushes.clear()
        self.assertEqual(self.stop(), [])

    def test_timeout_is_fatal_and_can_reconcile_a_late_backend_only_after_its_owner_times_out(self):
        for excluded in ("skipped", "cancelled", "neutral"):
            self.jobs[0]["conclusion"] = excluded
            self.assertFalse(lifecycle.failed_manifest(self.owner, self.request))
        self.jobs[0]["conclusion"] = "timed_out"
        self.owner.update(status="completed", conclusion="timed_out")
        self.failed_runs = [self.owner]
        self.api.runs[lifecycle.CI_REPO] = [{**self.owner, "id": 91, "status": "in_progress", "conclusion": None,
                                             "path": ".github/workflows/cloud_backend_ci.yaml"}]
        with redirect_stdout(io.StringIO()):
            lifecycle.cleanup(self.request, apply=True, peers=self.peers)
        self.assertEqual(self.peer_calls, [(90, {"apply": True, "wait_for_dispatch": False})])


class LegacyDispatcherTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeGitHub()
        self.api.parents[(9, 2)] = {"run_started_at": "2026-09-29T00:00:00Z"}

    def test_finds_exact_parent_attempt_among_concurrent_dispatches(self):
        self.api.runs[lifecycle.CI_REPO] = [
            run(1, parent=(9, 1)), run(2, parent=(10, 2)), run(3, parent=(9, 2)),
        ]
        self.assertEqual(
            lifecycle.find_children(["integration"], (9, 2), self.api.request),
            {"integration": 3},
        )

    def test_waits_for_delayed_children(self):
        waits = []

        def wait(seconds):
            waits.append(seconds)
            self.api.runs[lifecycle.CI_REPO] = [run(3, parent=(9, 2))]

        self.assertEqual(
            lifecycle.find_children(["integration"], (9, 2), self.api.request, wait=wait),
            {"integration": 3},
        )
        self.assertEqual(waits, [5])

    def test_duplicate_dispatch_fails_instead_of_monitoring_wrong_run(self):
        self.api.runs[lifecycle.CI_REPO] = [run(1, parent=(9, 2)), run(2, parent=(9, 2))]
        with self.assertRaisesRegex(RuntimeError, "Multiple integration"):
            lifecycle.find_children(["integration"], (9, 2), self.api.request)

    def test_old_dispatcher_finds_restored_workflows_without_metadata(self):
        restored = run(1, workflow="cloud_rustlint_ci.yaml")
        restored["display_title"] = "cloud-premium-rustlint-ci"
        self.api.runs[lifecycle.CI_REPO] = [
            restored, run(2, parent=(9, 2)), run(3, parent=(10, 2)),
        ]
        self.assertEqual(
            lifecycle.find_children(["rustlint", "integration"], (9, 2), self.api.request),
            {"rustlint": 1, "integration": 2},
        )
        self.assertEqual(self.api.cancellations, [])

    def test_old_dispatcher_finds_v2_workflows_without_parent_metadata(self):
        self.api.runs[lifecycle.CI_REPO] = [
            run(1, workflow="cloud_rustlint_ci.yaml"), run(2, parent=(9, 2)),
        ]
        self.assertEqual(
            lifecycle.find_children(
                ["rustlint", "integration"], (9, 2), self.api.request,
                now=iter((0, 181)).__next__,
            ),
            {"rustlint": 1, "integration": 2},
        )
        self.assertEqual(self.api.cancellations, [])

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
