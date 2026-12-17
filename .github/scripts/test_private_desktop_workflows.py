"""Verify the boundary between shared workflow definitions and Desktop runs."""

from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import unittest

import yaml

from test_pr_cleanup_workflows import DESKTOP_REPO, evaluate_expression
from with_private_cargo_auth import command_environment


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ("flutter_ci.yaml", "rust_ci.yaml", "ios_ci.yaml", "rust_coverage.yml", "ios_ci_test.yaml")


class DesktopWorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflows = {name: yaml.safe_load((ROOT / "workflows" / name).read_text())
                         for name in WORKFLOWS}

    def test_private_caller_only_even_for_always_jobs(self):
        for name, flow in self.workflows.items():
            self.assertEqual(set(flow[True]), {"workflow_call"})
            self.assertNotIn("concurrency", flow)
            self.assertEqual(flow["permissions"], {"contents": "read"})
            self.assertNotIn("client_payload", str(flow))
            self.assertNotIn("ADMIN_GITHUB_TOKEN", str(flow))
            self.assertNotIn(".git-credentials", str(flow))
            self.assertNotIn("cat .env", str(flow))
            self.assertTrue(flow[True]["workflow_call"]["inputs"]["pr_ref"]["required"])
            for identifier, job in flow["jobs"].items():
                for repo, private in ((DESKTOP_REPO, False), ("other/repo", True), (DESKTOP_REPO, True)):
                    with self.subTest(name=name, job=identifier, repo=repo, private=private):
                        ctx = {"github": {"repository": repo, "event": {"repository": {"private": private}}},
                               "inputs": {"automation_editor_only": False}, "needs": {}}
                        expr = job["if"].replace("needs.prepare-linux", "needs.prepare_linux")
                        self.assertEqual(bool(evaluate_expression(expr, ctx)), private and repo == DESKTOP_REPO)

    def test_checkouts_and_status_permissions(self):
        for name, flow in self.workflows.items():
            for identifier, job in flow["jobs"].items():
                with self.subTest(name=name, job=identifier):
                    steps = job["steps"]
                    checkouts = [s["with"] for s in steps if s.get("uses", "").startswith("actions/checkout@")]
                    self.assertTrue(all(c["persist-credentials"] is False for c in checkouts))
                    self.assertEqual(checkouts[0], {"ref": "${{ inputs.pr_ref }}", "persist-credentials": False})
                    tools, = [c for c in checkouts if c.get("repository") == "AppFlowy-IO/AppFlowy-CI"]
                    self.assertEqual(tools["ref"], "${{ job.workflow_sha }}")
                    self.assertEqual(checkouts, [checkouts[0], tools])
                    pdf = [s for s in steps if "desktop_pdf_status.py" in s.get("run", "")]
                    permissions = {"contents": "read"}
                    if any(s.get("uses", "").endswith("/desktop-cloud-fixture") for s in steps):
                        permissions["packages"] = "read"
                    if pdf:
                        permissions.update({"statuses": "write", "pull-requests": "read"})
                        for step in pdf:
                            self.assertEqual(step["env"]["GH_TOKEN"], "${{ github.token }}")
                    self.assertEqual(job.get("permissions", flow["permissions"]), permissions)
                    for step in steps:
                        if step.get("uses", "").endswith("/desktop-cloud-runtime"):
                            self.assertEqual(step["with"]["ci-tools-ref"], tools["ref"])
                            self.assertEqual(step["with"]["desktop-ref"], checkouts[0]["ref"])
                            self.assertEqual(step["with"]["github-token"], "${{ secrets.CLOUD_READ_TOKEN }}")
                            self.assertEqual(step["with"]["client-token"],
                                             "${{ inputs.cloud_source_sha && secrets.CLIENT_READ_TOKEN || '' }}")

    def test_all_cloud_jobs_use_the_same_fixture_before_startup(self):
        for name, job in (("rust_ci.yaml", "test"), ("flutter_ci.yaml", "cloud_integration_test"),
                          ("ios_ci.yaml", "integration-tests"), ("ios_ci_test.yaml", "cloud-integration-test")):
            with self.subTest(name=name):
                steps = self.workflows[name]["jobs"][job]["steps"]
                fixture, = [s for s in steps if s.get("uses", "").endswith("/desktop-cloud-fixture")]
                self.assertNotIn("CLIENT_READ_TOKEN", str(fixture))
                self.assertNotIn("continue-on-error", fixture)
                if name == "ios_ci_test.yaml":
                    self.assertNotIn("cloud-source-sha", fixture["with"])
                else:
                    self.assertEqual(fixture["with"]["cloud-source-sha"], "${{ inputs.cloud_source_sha }}")
                    self.assertEqual(fixture["with"]["cloud-token"], "${{ secrets.CLOUD_READ_TOKEN }}")
                # Reminder tests discover Postgres using the default Compose project name.
                path = ".mobile-cloud" if name == "ios_ci.yaml" else "AppFlowy-Cloud-Premium"
                self.assertEqual(fixture["with"]["path"], path)
                first_use = next(s for s in steps if s.get("working-directory") == path)
                self.assertLess(steps.index(fixture), steps.index(first_use))

    def test_external_actions_and_secrets_are_explicit(self):
        for name, flow in self.workflows.items():
            with self.subTest(name=name):
                keys = set(flow[True]["workflow_call"]["secrets"])
                self.assertEqual(keys, set(re.findall(r"secrets\.(\w+)", str(flow["jobs"]))))
                for job in flow["jobs"].values():
                    for step in job["steps"]:
                        uses = step.get("uses")
                        if uses and not uses.startswith("./"):
                            self.assertRegex(uses, r"@[a-f0-9]{40}$")
                        self.assertNotIn("${{ secrets.", step.get("run", ""))
                        self.assertNotIn("$OPENAI_KEY", step.get("run", ""))
                        if "CARGO_GIT_TOKEN" in step.get("env", {}):
                            self.assertEqual(step["env"]["CARGO_GIT_TOKEN"], "${{ secrets.CLIENT_READ_TOKEN }}")
                            self.assertTrue(step["run"].strip().endswith('with_private_cargo_auth.py" cargo fetch --locked'))
        env, _ = command_environment({"CARGO_GIT_TOKEN": "fixture"})
        self.assertNotIn("CARGO_GIT_TOKEN", env)
        self.assertEqual(env["CARGO_NET_GIT_FETCH_WITH_CLI"], "true")

    def test_flutter_handoff_omits_unchanged_tracked_files(self):
        steps = self.workflows["flutter_ci.yaml"]["jobs"]["prepare-linux"]["steps"]
        package = next(s["run"] for s in steps if s.get("name") == "Package generated Flutter files")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "frontend/appflowy_flutter"
            project.mkdir(parents=True)
            (project / ".gitignore").write_text("build/\n")
            (project / "source.dart").write_text("tracked")
            (project / "generated.dart").write_text("before generation")
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "add", "."], cwd=root, check=True)
            (project / "generated.dart").write_text("after generation")
            (project / "build").mkdir()
            (project / "build/runtime lib.so").write_text("generated")
            (root / "outside.txt").write_text("outside Flutter")
            subprocess.run(["bash", "-eo", "pipefail", "-c", package], cwd=root, check=True)
            with tarfile.open(root / "appflowy_flutter.tar.gz") as archive:
                self.assertEqual(set(archive.getnames()), {
                    "frontend/appflowy_flutter/generated.dart",
                    "frontend/appflowy_flutter/build/runtime lib.so",
                })


if __name__ == "__main__":
    unittest.main()
