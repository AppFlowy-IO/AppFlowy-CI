"""Exercise trusted Flutter unit runner selection and manual unit-only dispatches."""

from pathlib import Path
import unittest

import yaml

from test_pr_cleanup_workflows import DESKTOP_REPO, evaluate_expression, render_expression


WORKFLOW = Path(__file__).resolve().parents[1] / "workflows/flutter_ci.yaml"
HOSTED = "ubuntu-latest"
SELF_HOSTED = "desktop-flutter-linux-x64"
SHA = "a" * 40


def enabled(item, context):
    # The expression evaluator uses Python attribute names for job IDs.
    guard = item.get("if", "true").replace("needs.prepare-linux", "needs.prepare_linux")
    return evaluate_expression(guard, context)


class DesktopFlutterRunnerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        workflow = yaml.safe_load(WORKFLOW.read_text())
        cls.inputs = workflow[True]["workflow_call"]["inputs"]
        cls.jobs = workflow["jobs"]
        cls.unit = cls.jobs["unit_test"]

    @staticmethod
    def context(event, **inputs):
        outputs = {"linux_apt_artifact": "123", "cloud_test_suites": '["workspace"]'}
        return {
            "github": {"repository": DESKTOP_REPO, "event": {"repository": {"private": True}},
                       "run_attempt": "1", "sha": SHA, "run_id": 42, **event},
            "inputs": {"pr_ref": SHA, "self_hosted_unit": True, **inputs},
            "matrix": {"os": HOSTED, "shard": 1},
            "needs": {"prepare_linux": {"outputs": outputs}},
        }

    def test_only_shard_one_can_opt_in_on_trusted_revisions(self):
        for name in ("self_hosted_unit", "unit_only"):
            option = self.inputs[name]
            self.assertEqual(option["type"], "boolean")
            self.assertFalse(option.get("required", False))
            self.assertIs(option["default"], False)
        matrix = self.unit["strategy"]["matrix"]
        self.assertEqual(matrix["os"], [HOSTED])
        self.assertEqual(matrix["shard"], [0, 1, 2, 3])
        push = dict(event_name="push", ref="refs/heads/main", ref_type="branch", ref_protected=True)
        manual = dict(event_name="workflow_dispatch", ref="refs/heads/feature", ref_type="branch")
        cases = [
            (push, {}, SELF_HOSTED),
            (manual, {"unit_only": True}, SELF_HOSTED),
            (manual, {}, SELF_HOSTED),
            (dict(push, ref_protected=False), {}, HOSTED),
            (dict(push, ref="refs/heads/feature"), {}, HOSTED),
            (dict(manual, ref_type="tag", ref="refs/tags/v1"), {}, HOSTED),
            (dict(push, event_name="pull_request"), {"unit_only": True}, HOSTED),
            (dict(push, event_name="pull_request_target"), {}, HOSTED),
        ]
        for event in (push, manual):
            cases.extend([
                (event, {"self_hosted_unit": False}, HOSTED),
                (dict(event, run_attempt="2"), {}, HOSTED),
                (event, {"pr_ref": "b" * 40}, HOSTED),
                (event, {"cloud_source_sha": SHA}, HOSTED),
                (event, {"cloud_image_run_id": "42"}, HOSTED),
                (event, {"timeline_cloud_image": "custom"}, HOSTED),
                (event, {"require_workspace_webhook_policy": True}, HOSTED),
                (event, {"automation_editor_only": True}, HOSTED),
            ])
        self.assertFalse(enabled(self.unit, self.context(dict(manual, repository="other/repo"))))
        self.assertFalse(enabled(self.unit, self.context(dict(push, event={"repository": {"private": False}}))))
        for event, inputs, expected in cases:
            context = self.context(event, **inputs)
            with self.subTest(event=event, inputs=inputs):
                self.assertEqual(enabled(self.unit, context), not inputs.get("automation_editor_only"))
                for shard in matrix["shard"]:
                    context["matrix"]["shard"] = shard
                    self.assertEqual(render_expression(self.unit["runs-on"], context), expected if shard == 1 else HOSTED)

    def test_only_manual_dispatch_can_skip_analysis_pdf_and_integration(self):
        analyzer = next(step for step in self.jobs["prepare-linux"]["steps"] if step.get("name") == "Flutter Analyzer")
        for event in ("workflow_dispatch", "pull_request", "pull_request_target", "push"):
            for unit_only in (False, True):
                with self.subTest(event=event, unit_only=unit_only):
                    context = self.context({"event_name": event}, unit_only=unit_only)
                    full = event != "workflow_dispatch" or not unit_only
                    self.assertEqual(enabled(analyzer, context), full)
                    for name in ("prepare-linux", "unit_test"):
                        self.assertTrue(enabled(self.jobs[name], context), name)
                    for name in ("pdf_export_ui", "pdf_cloud_ui_availability",
                                 "cloud_integration_test", "integration_test"):
                        self.assertEqual(enabled(self.jobs[name], context), full, name)

    def test_setup_is_isolated_and_both_runners_use_the_same_prepared_app(self):
        context = self.context({"event_name": "workflow_dispatch"}, unit_only=True)
        for environment in ("self-hosted", "github-hosted"):
            with self.subTest(environment=environment):
                context["runner"] = {"environment": environment, "os": "Linux"}
                steps = [step for step in self.unit["steps"] if enabled(step, context)]
                names = [step.get("name", step.get("uses", "").partition("@")[0]) for step in steps]
                hosted = environment == "github-hosted"
                for name in ("Download prepared Ubuntu packages", "Configure Ubuntu package downloads",
                             "Install prerequisites", "Enable Flutter Desktop", "Install Rust toolchain",
                             "Install flutter", "Swatinem/rust-cache", "taiki-e/install-action"):
                    self.assertEqual(name in names, hosted, name)
                setup = "Prepare the self-hosted Flutter runner"
                self.assertEqual(setup in names, not hosted)
                if not hosted:
                    host = steps[names.index(setup)]
                    self.assertEqual(host["run"], "bash .desktop-ci-tools/.github/scripts/desktop_flutter_host.sh")
                    self.assertFalse(host.get("continue-on-error"))
                    self.assertLess(names.index("Check out the exact CI runtime tools"), names.index(setup))
                    pin = "Use the Flutter version pinned by the tested Desktop source"
                    self.assertLess(names.index(pin), names.index(setup))
                    self.assertLess(names.index(setup), names.index("actions/download-artifact"))
                    self.assertNotRegex(str(steps), r"sudo |apt-get |flutter config |git config --system|rm -rf |secrets\.")
                download = steps[names.index("actions/download-artifact")]
                self.assertEqual(render_expression(download["with"]["name"], context), "42-ubuntu-latest")
                self.assertLess(steps.index(download), names.index("Uncompress appflowy_flutter"))
                self.assertLess(names.index("Uncompress appflowy_flutter"), names.index("Run flutter pub get"))
                self.assertLess(names.index("Run flutter pub get"), names.index("Run Flutter unit tests"))
                self.assertLess(names.index("Run Flutter unit tests"), names.index("Upload unit test output"))


if __name__ == "__main__":
    unittest.main()
