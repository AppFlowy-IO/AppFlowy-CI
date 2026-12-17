"""Exercise the actual concurrency expressions without GitHub jobs."""

from pathlib import Path
import unittest

import yaml

from test_pr_cleanup_workflows import SOURCE_WORKFLOWS, event_context, render_expression


WORKFLOWS = Path(__file__).resolve().parents[1] / "workflows"


def concurrency_group(workflow, *, payload=None, inputs=None, ref="refs/heads/main",
                      event="repository_dispatch", pull_request=None):
    context = event_context(workflow, payload=payload, inputs=inputs, ref=ref,
                            event=event, pull_request=pull_request)
    rendered = render_expression(workflow["concurrency"]["group"], context)
    # GitHub compares concurrency groups case-insensitively.
    return rendered.lower()


def cancels_in_progress(workflow, **event):
    policy = workflow["concurrency"]["cancel-in-progress"]
    return render_expression(policy, event_context(workflow, **event)).lower() == "true"


class SourceDispatchConcurrencyTest(unittest.TestCase):
    def test_late_pr_dispatch_cannot_cancel_post_merge_push_for_any_source_workflow(self):
        for name in SOURCE_WORKFLOWS:
            workflow = yaml.safe_load((WORKFLOWS / name).read_text())
            with self.subTest(workflow=name):
                push = concurrency_group(workflow, payload={
                    "event_type": "push", "pr_number": "1329", "pr_ref": "main",
                })
                groups = [concurrency_group(workflow, payload={
                    "event_type": kind, "pr_number": "1329", "pr_ref": "old-sha",
                }) for kind in ("pr_opened", "pr_sync")]
                self.assertNotIn(push, groups)
                self.assertEqual(groups[0], groups[1])


class CloudContractConcurrencyTest(unittest.TestCase):
    def test_only_private_merged_pushes_limit_cache_and_permission_fanout(self):
        workflow = yaml.safe_load((WORKFLOWS / "cloud_integration_ci.yaml").read_text())
        expression = workflow["jobs"]["cache-contracts"]["strategy"]["max-parallel"]
        cases = (
            ("repository_dispatch", "push", "1742", "true", 2),
            ("repository_dispatch", "pr_opened", "1742", "true", 9),
            ("repository_dispatch", "pr_sync", "1742", "true", 9),
            ("repository_dispatch", "push", "", "true", 9),
            ("repository_dispatch", "push", "1742", "false", 9),
            ("workflow_dispatch", "push", "1742", "true", 9),
        )
        for event, kind, pr, private, expected in cases:
            with self.subTest(event=event, kind=kind, pr=pr, private=private):
                request = {"event_type": kind, "pr_number": pr}
                argument = "inputs" if event == "workflow_dispatch" else "payload"
                context = event_context(workflow, event=event, **{argument: request})
                context["needs"] = {"verify_test_module_coverage": {"outputs": {"private_contracts": private}}}
                self.assertEqual(int(render_expression(expression, context)), expected)


class PostMergeConcurrencyTest(unittest.TestCase):
    """Merges to a branch wait for its running post-merge run; the newest waiting one wins."""

    @classmethod
    def setUpClass(cls):
        cls.workflows = {name: yaml.safe_load((WORKFLOWS / name).read_text())
                         for name in ("cloud_integration_ci.yaml", "cloud_commercial_integration_ci.yaml")}

    def test_merges_to_one_branch_share_a_group_that_lets_the_running_run_finish(self):
        for name, workflow in self.workflows.items():
            with self.subTest(workflow=name):
                merge = {"event_type": "push", "pr_number": "1752", "pr_ref": "main"}
                newer = {**merge, "pr_number": "1754"}
                release = {**newer, "pr_ref": "release/0.18"}
                self.assertEqual(concurrency_group(workflow, payload=merge),
                                 concurrency_group(workflow, payload=newer))
                self.assertNotEqual(concurrency_group(workflow, payload=newer),
                                    concurrency_group(workflow, payload=release))
                self.assertFalse(cancels_in_progress(workflow, payload=newer))

    def test_pull_request_and_manual_runs_still_cancel_superseded_runs(self):
        for name, workflow in self.workflows.items():
            with self.subTest(workflow=name):
                for kind in ("pr_opened", "pr_sync"):
                    self.assertTrue(cancels_in_progress(workflow, payload={
                        "event_type": kind, "pr_number": "1754", "pr_ref": "a" * 40}))
                self.assertTrue(cancels_in_progress(workflow, event="workflow_dispatch", inputs={
                    "pr_number": "1754", "pr_ref": "a" * 40}))
                self.assertNotEqual(
                    concurrency_group(workflow, payload={"event_type": "pr_sync", "pr_number": "1752"}),
                    concurrency_group(workflow, payload={"event_type": "pr_sync", "pr_number": "1754"}))


class WorkflowChecksConcurrencyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = yaml.safe_load((WORKFLOWS / "workflow_checks.yaml").read_text())

    def test_new_commits_supersede_only_the_same_ci_pr(self):
        self.assertTrue(self.workflow["concurrency"]["cancel-in-progress"])
        first = concurrency_group(self.workflow, event="pull_request",
                                  pull_request={"number": 97}, ref="refs/pull/97/merge")
        same_pr = concurrency_group(self.workflow, event="pull_request",
                                    pull_request={"number": 97}, ref="refs/pull/97/head")
        other_pr = concurrency_group(self.workflow, event="pull_request",
                                     pull_request={"number": 98}, ref="refs/pull/98/merge")
        self.assertEqual(first, same_pr)
        self.assertNotEqual(first, other_pr)

    def test_main_push_and_manual_validation_do_not_cancel_each_other(self):
        groups = {
            concurrency_group(self.workflow, event=event, ref="refs/heads/main")
            for event in ("push", "workflow_dispatch")
        }
        self.assertEqual(len(groups), 2)


if __name__ == "__main__":
    unittest.main()
