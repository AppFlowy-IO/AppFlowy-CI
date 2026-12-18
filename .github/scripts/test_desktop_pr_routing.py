"""Exercise both private runner selectors against real pull_request event shapes."""

from pathlib import Path
import subprocess
import tempfile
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
            "state": "open", "draft": False, **(pr or {}),
        }
        context = {
            "github": {
                "repository": DESKTOP_REPO, "event_name": "pull_request",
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

    def test_reused_runner_restores_all_files_after_a_sparse_checkout(self):
        guards = []
        for workflow, job in (("rust", "lint"), ("rust", "test"), ("flutter", "unit_test")):
            steps = self.jobs[workflow][job]["steps"]
            checkout = next(i for i, step in enumerate(steps)
                            if step.get("name") == "Checkout private repository")
            guard = steps[checkout - 1]
            self.assertEqual(guard["if"], "runner.environment == 'self-hosted'")
            guards.append(guard["run"])
        self.assertEqual(len(set(guards)), 1)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)

            def git(*args):
                subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)

            def prepare():
                subprocess.run(["bash", "-eo", "pipefail", "-c", guards[0]], cwd=root, check=True)

            prepare()  # Fresh runner.
            git("init", "-q")
            cargo = root / "frontend/rust-lib/Cargo.toml"
            cargo.parent.mkdir(parents=True)
            cargo.touch()
            (root / "smoke").touch()
            git("add", ".")
            git("-c", "user.name=CI", "-c", "user.email=ci@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")

            # Reproduce checkout v4's non-cone checkout followed by a full one.
            (root / ".git/info").mkdir(exist_ok=True)
            for _ in range(2):
                git("config", "--local", "core.sparseCheckout", "true")
                with (root / ".git/info/sparse-checkout").open("a") as patterns:
                    patterns.write("/smoke\n")
                git("checkout", "--force", "HEAD")
                self.assertFalse(cargo.exists())
                prepare()
                git("sparse-checkout", "disable")
                git("config", "--local", "--unset-all", "extensions.worktreeConfig")
                git("checkout", "--force", "HEAD")
                self.assertTrue(cargo.exists())
                prepare()  # Full checkout is already clean.

    def test_trusted_pr_checks_out_head_not_merge_commit(self):
        self.check_route(eligible=True)
        for action in ("ready_for_review", "opened", "reopened"):
            self.check_route(eligible=True, event={"action": action})
        self.check_route(eligible=True, pr={"author_association": "NONE"})
        self.check_route(inputs={"pr_ref": MERGE})
        self.check_route(inputs={"pr_ref": "c" * 40})
        self.check_route(inputs={"self_hosted": False, "self_hosted_unit": False})
        self.check_route(inputs={"cloud_source_sha": HEAD})
        self.check_route(github={"run_attempt": "2"})

    def test_untrusted_pr_never_uses_a_persistent_runner(self):
        self.check_route(github={"event_name": "pull_request_target"})
        self.check_route(pr={"head": {"repo": {"full_name": "other/fork"}, "sha": HEAD}})
        self.check_route(inputs={"cloud_image_run_id": "123"})
        self.check_route(pr={"draft": True})
        for action in ("closed", "converted_to_draft", "edited", ""):
            self.check_route(event={"action": action})
        self.check_route(pr={"head": {"repo": {"full_name": DESKTOP_REPO}}}, inputs={"pr_ref": ""})
