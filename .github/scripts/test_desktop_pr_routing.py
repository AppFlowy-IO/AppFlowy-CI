"""Exercise both private runner selectors against real pull_request event shapes."""

from pathlib import Path
import unittest

import yaml

from test_pr_cleanup_workflows import DESKTOP_REPO, evaluate_expression, render_expression


WORKFLOWS = Path(__file__).resolve().parents[1] / "workflows"
HEAD = "a" * 40
MERGE = "b" * 40


class DesktopPullRequestRoutingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.jobs = {
            name: yaml.safe_load((WORKFLOWS / f"{name}_ci.yaml").read_text())["jobs"]
            for name in ("flutter", "rust")
        }

    def check_route(self, *, eligible=False, github=None, event=None, pr=None, inputs=None):
        pull_request = {
            "head": {"repo": {"full_name": DESKTOP_REPO}, "sha": HEAD},
            "user": {"login": "maintainer"}, "author_association": "MEMBER",
            "state": "open", "draft": False, **(pr or {}),
        }
        context = {
            "github": {
                "repository": DESKTOP_REPO, "event_name": "pull_request", "actor": "maintainer",
                "sha": MERGE, "run_attempt": "1",
                "event": {"repository": {"private": True}, "action": "synchronize",
                          "pull_request": pull_request, **(event or {})},
                **(github or {}),
            },
            "inputs": {"pr_ref": HEAD, "self_hosted": True, "self_hosted_unit": True, **(inputs or {})},
        }
        for workflow, name, shard in (("rust", "lint", None), ("rust", "test", None),
                                      *(("flutter", "unit_test", i) for i in range(4))):
            with self.subTest(workflow=workflow, job=name, shard=shard):
                job = self.jobs[workflow][name]
                context["matrix"] = {"os": "ubuntu-latest", "shard": shard}
                self.assertTrue(evaluate_expression(job["if"], context))
                expected = "ubuntu-latest"
                if eligible and (workflow == "rust" or shard == 1):
                    expected = f"desktop-{workflow}-linux-x64"
                self.assertEqual(render_expression(job["runs-on"], context), expected)

    def test_trusted_pr_checks_out_head_not_merge_commit(self):
        self.check_route(eligible=True)
        self.check_route(eligible=True, event={"action": "ready_for_review"})
        self.check_route(inputs={"pr_ref": MERGE})
        self.check_route(inputs={"pr_ref": "c" * 40})
        self.check_route(inputs={"self_hosted": False, "self_hosted_unit": False})
        self.check_route(inputs={"cloud_source_sha": HEAD})
        self.check_route(github={"run_attempt": "2"})

    def test_untrusted_pr_never_uses_a_persistent_runner(self):
        self.check_route(github={"event_name": "pull_request_target"})
        self.check_route(github={"actor": "someone-else"})
        self.check_route(pr={"head": {"repo": {"full_name": "other/fork"}, "sha": HEAD}})
        self.check_route(pr={"author_association": "CONTRIBUTOR"})
        self.check_route(pr={"draft": True})
        self.check_route(pr={"state": "closed"})
