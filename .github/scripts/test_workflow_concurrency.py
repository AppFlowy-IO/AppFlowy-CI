"""Exercise the actual concurrency expressions without GitHub jobs."""

from pathlib import Path
import unittest

import yaml

from test_pr_cleanup_workflows import event_context, render_expression


WORKFLOWS = Path(__file__).resolve().parents[1] / "workflows"


def concurrency_group(workflow, *, payload=None, inputs=None, ref="refs/heads/main",
                      event="repository_dispatch", pull_request=None):
    context = event_context(workflow, payload=payload, inputs=inputs, ref=ref,
                            event=event, pull_request=pull_request)
    rendered = render_expression(workflow["concurrency"]["group"], context)
    # GitHub compares concurrency groups case-insensitively.
    return rendered.lower()


class CloudContractConcurrencyTest(unittest.TestCase):
    def test_only_private_merged_pushes_limit_cache_and_permission_fanout(self):
        workflow = yaml.safe_load((WORKFLOWS / "cloud_integration_ci.yaml").read_text())
        expression = workflow["jobs"]["cache-contracts"]["strategy"]["max-parallel"]
        cases = (
            ("push", "push", "1742", "true", 2),
            ("pull_request", "pr_opened", "1742", "true", 9),
            ("pull_request", "pr_sync", "1742", "true", 9),
            ("push", "push", "", "true", 9),
            ("push", "push", "1742", "false", 9),
            ("workflow_dispatch", "push", "1742", "true", 9),
        )
        for event, kind, pr, private, expected in cases:
            with self.subTest(event=event, kind=kind, pr=pr, private=private):
                request = {"event_type": kind, "pr_number": pr}
                argument = "inputs"
                context = event_context(workflow, event=event, **{argument: request})
                context["needs"] = {"verify_test_module_coverage": {"outputs": {"private_contracts": private}}}
                self.assertEqual(int(render_expression(expression, context)), expected)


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
