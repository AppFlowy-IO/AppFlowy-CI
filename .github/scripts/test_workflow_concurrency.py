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
    def test_two_guest_slots_are_shared_across_runs_and_hosted_shards_are_independent(self):
        from native_contract_plan import matrix_entries
        workflow = yaml.safe_load((WORKFLOWS / "cloud_integration_ci.yaml").read_text())
        job = workflow["jobs"]["cache-contracts"]
        self.assertEqual(job["concurrency"]["queue"], "max")
        for private in ("true", "false"):
            groups = []
            for run_id in (810, 811):
                context = event_context(workflow, event="pull_request")
                context["github"]["run_id"] = run_id
                context["needs"] = {"verify_test_module_coverage": {"outputs": {"private_contracts": private}}}
                for entry in matrix_entries(["cache", "permission"], 4):
                    context["matrix"] = entry
                    groups.append(render_expression(job["concurrency"]["group"], context))
            if private == "true":
                self.assertEqual(set(groups), {"private-contract-atom-0", "private-contract-atom-1"})
            else:
                self.assertEqual(len(set(groups)), 10)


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
