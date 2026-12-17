"""Render the committed workflow expressions against PR and post-merge events."""

import ast
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

import yaml


WORKFLOWS = Path(__file__).resolve().parents[1] / "workflows"
CI_REPO = "AppFlowy-IO/AppFlowy-CI"
DESKTOP_REPO = "AppFlowy-IO/AppFlowy-Premium"
CLOUD_REPO = "AppFlowy-IO/AppFlowy-Cloud-Premium"
SOURCE_WORKFLOWS = {
    "mobile_ci.yml": DESKTOP_REPO,
    **dict.fromkeys(("cloud_backend_ci.yaml", "cloud_frontend_ci.yaml",
                     "cloud_docker_ci.yaml", "cloud_e2e_ci.yaml",
                     "cloud_integration_ci.yaml",
                     "cloud_commercial_integration_ci.yaml", "cloud_test_execution_audit.yaml"), CLOUD_REPO),
}


def evaluate_expression(expression, context):
    """Support only the literals, lookups, operators and functions used below.

    Translate tokens before parsing so operators inside quoted strings remain
    untouched. Unsupported syntax fails rather than approximating GitHub policy.
    """
    token_pattern = re.compile(r"\s*('(?:''|[^'])*'|&&|\|\||==|!=|!|[(),]|[A-Za-z_][\w.]*|[0-9]+)")
    tokens = []
    remaining = expression.strip()
    replacements = {"&&": "and", "||": "or", "!": "not", "true": "True", "false": "False", "null": "None"}
    while remaining:
        match = token_pattern.match(remaining)
        if not match:
            raise ValueError(f"Unsupported GitHub expression: {remaining}")
        token = match[1]
        tokens.append(json.dumps(token[1:-1].replace("''", "'"))
                      if token.startswith("'") else replacements.get(token, token))
        remaining = remaining[match.end():].lstrip()

    def truthy(value):
        # GitHub treats objects and arrays as truthy, including empty ones.
        return True if isinstance(value, (dict, list)) else bool(value)

    def visit(node):
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name) and node.id in context:
            return context[node.id]
        if isinstance(node, ast.Attribute):
            owner = visit(node.value)
            return owner.get(node.attr, "") if isinstance(owner, dict) else ""
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return not truthy(visit(node.operand))
        if isinstance(node, ast.BoolOp) and isinstance(node.op, (ast.And, ast.Or)):
            value = visit(node.values[0])
            for operand in node.values[1:]:
                if truthy(value) != isinstance(node.op, ast.And):
                    break
                value = visit(operand)
            return value
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            left, right = visit(node.left), visit(node.comparators[0])
            if isinstance(left, str) and isinstance(right, str):
                left, right = left.casefold(), right.casefold()
            if isinstance(node.ops[0], ast.Eq):
                return left == right
            if isinstance(node.ops[0], ast.NotEq):
                return left != right
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
            arguments = [visit(argument) for argument in node.args]
            if node.func.id == "always" and not arguments:
                return True
            if node.func.id == "cancelled" and not arguments:
                return bool(context.get("cancelled", False))
            if node.func.id == "format":
                return arguments[0].format(*arguments[1:])
            if node.func.id == "fromJSON":
                return json.loads(arguments[0])
            if node.func.id == "contains":
                values, sought = arguments
                if isinstance(values, str):
                    return str(sought).casefold() in values.casefold()
                return any(str(value).casefold() == str(sought).casefold() for value in values)
        raise ValueError(f"Unsupported GitHub expression node: {ast.dump(node)}")

    return visit(ast.parse(" ".join(tokens), mode="eval").body)


def render_expression(template, context):
    return re.sub(r"\$\{\{(.*?)\}\}",
                  lambda match: str(evaluate_expression(match[1], context)), template)


def event_context(workflow, *, event="repository_dispatch", payload=None, inputs=None,
                  action="", pull_request=None, conclusion="", ref="refs/heads/main"):
    return {
        "github": {
            "repository": CI_REPO, "workflow": workflow["name"], "event_name": event,
            "ref": ref, "run_id": 900, "run_attempt": 2,
            "event": {"action": action, "client_payload": payload or {}, "inputs": inputs or {},
                      "pull_request": pull_request or {}, "workflow_run": {"conclusion": conclusion},
                      "repository": {"default_branch": "main"}},
        },
        "inputs": inputs or {},
    }


class CleanupWorkflowPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflows = {path.name: yaml.load(path.read_text(), Loader=yaml.BaseLoader)
                         for path in WORKFLOWS.iterdir()}

    def assert_identity(self, name, source, pr, **event):
        workflow = self.workflows[name]
        title = render_expression(workflow["run-name"], event_context(workflow, **event))
        self.assertTrue(title.startswith(f"[ci-v2 source={source} pr={pr} parent="), title)
        return title

    def test_every_private_source_workflow_has_identity_coverage(self):
        actual = {name for name, workflow in self.workflows.items()
                  if name not in {"webhook_receiver.yaml", "cancel_obsolete_ci.yaml"}
                  and "repository_dispatch" in workflow.get("on", {})}
        self.assertEqual(actual, set(SOURCE_WORKFLOWS))

    def test_source_pr_dispatches_identify_the_correct_repository(self):
        for name, source in SOURCE_WORKFLOWS.items():
            for kind in ("pr_opened", "pr_sync"):
                with self.subTest(workflow=name, event=kind):
                    self.assert_identity(name, source, 41,
                                         payload={"event_type": kind, "pr_number": "41"})

    def test_post_merge_push_with_pr_attribution_is_not_a_pr_test(self):
        for name, source in SOURCE_WORKFLOWS.items():
            for kind in ("push", ""):
                with self.subTest(workflow=name, event=kind):
                    self.assert_identity(name, source, "none", payload={
                        "event_type": kind, "pr_number": "41", "pr_ref": "main",
                    })

    def test_manual_validation_requires_an_explicit_pr(self):
        for name, source in SOURCE_WORKFLOWS.items():
            if "workflow_dispatch" not in self.workflows[name]["on"]:
                continue
            with self.subTest(workflow=name):
                self.assert_identity(name, source, 41, event="workflow_dispatch",
                                     inputs={"pr_number": "41", "pr_ref": "main"})
                self.assert_identity(name, source, "none", event="workflow_dispatch",
                                     inputs={"pr_ref": "main"})

    def test_ci_pull_requests_only_run_workflow_checks(self):
        native = {name for name, workflow in self.workflows.items()
                  if "pull_request" in workflow.get("on", {})}
        self.assertEqual(native, {"workflow_checks.yaml"})
        trigger = self.workflows["workflow_checks.yaml"]["on"]["pull_request"] or {}
        # Every CI PR gets the same check, including documentation and Docker-only changes.
        self.assertNotIn("paths", trigger)
        self.assertNotIn("paths-ignore", trigger)
        self.assertIn("ready_for_review", trigger["types"])
        self.assertIn("converted_to_draft", trigger["types"])
        job = self.workflows["workflow_checks.yaml"]["jobs"]["workflow-tests"]
        for draft in (False, True):
            self.assertEqual(evaluate_expression(job["if"], {"github": {"event": {
                "pull_request": {"draft": draft}}}}), not draft)

    def test_receiver_dispatches_only_cloud_suites(self):
        receiver = self.workflows["webhook_receiver.yaml"]
        self.assertEqual(receiver["on"]["repository_dispatch"]["types"], ["cloud-premium-webhook"])
        self.assertNotIn("private-repo-", str(receiver))
        self.assertNotIn("AppFlowy-Premium", str(receiver))

    def test_legacy_senders_cannot_dispatch_lint_or_wait_for_it(self):
        self.assertNotIn("cloud_rustlint_ci.yaml", self.workflows)
        for name, workflow in self.workflows.items():
            if name.startswith("cloud_"):
                self.assertNotRegex(str(workflow), r"cargo (fmt|clippy)\b|\bcat \.env\b")
        receiver = self.workflows["webhook_receiver.yaml"]
        self.assertNotIn("cloud-premium-rustlint-ci", str(receiver))
        parser = next(step for step in receiver["jobs"]["dispatch-workflows"]["steps"]
                      if step.get("id") == "parse")
        for suites in ("rustlint,integration,commercial", "integration,commercial", "rustlint", "unknown"):
            with self.subTest(suites=suites), tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "output"
                result = subprocess.run(["bash", "-eo", "pipefail", "-c", parser["run"]],
                                        env={**os.environ, "WORKFLOWS": suites, "GITHUB_OUTPUT": str(output)})
                if suites.endswith("commercial"):
                    self.assertEqual(result.returncode, 0)
                    self.assertIn("workflows=integration,commercial", output.read_text().splitlines())
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(output.exists())

    def test_integration_title_retains_the_exact_parent_attempt(self):
        title = self.assert_identity("cloud_integration_ci.yaml", CLOUD_REPO, 41, payload={
            "event_type": "pr_sync", "pr_number": "41",
            "parent_run_id": "801", "parent_run_attempt": "2",
        })
        self.assertIn("parent=801-2]", title)

    def test_cloud_dispatch_preserves_the_verified_revision_in_every_peer(self):
        sha = "a" * 40
        receiver = self.workflows["webhook_receiver.yaml"]["jobs"]["dispatch-workflows"]
        parser = next(step for step in receiver["steps"] if step.get("id") == "parse")
        self.assertIn("steps.source_pr.outputs.validation_sha ||", parser["env"]["PR_REF"])
        names = ("backend", "frontend", "e2e", "cloud_docker", "integration", "commercial")
        paths = ("cloud_backend_ci.yaml", "cloud_frontend_ci.yaml", "cloud_e2e_ci.yaml",
                 "cloud_docker_ci.yaml", "cloud_integration_ci.yaml",
                 "cloud_commercial_integration_ci.yaml")
        for name, workflow in zip(names, paths):
            trigger = next(step for step in receiver["steps"] if f'"workflow_type": "{name}"'
                           in step.get("with", {}).get("client-payload", ""))
            args = json.loads(trigger["with"]["client-payload"])
            self.assertEqual(args["validation_sha"], "${{ steps.source_pr.outputs.validation_sha }}")
            self.assertEqual(args["pr_ref"], "${{ steps.parse.outputs.pr_ref }}")
            self.assertIn("github.run_id", args["parent_run_id"])
            self.assertIn("github.run_attempt", args["parent_run_attempt"])
            title = self.assert_identity(workflow, CLOUD_REPO, 41, payload={
                "event_type": "pr_sync", "pr_number": "41", "parent_run_id": "801",
                "parent_run_attempt": "2", "validation_sha": sha, "pr_ref": sha})
            self.assertIn(f"parent=801-2] [validation={sha}]", title)

    def test_receiver_concurrency_separates_cloud_pushes_and_prs(self):
        workflow = self.workflows["webhook_receiver.yaml"]

        def group(kind, number="41"):
            return render_expression(workflow["concurrency"]["group"], event_context(
                workflow, action="cloud-premium-webhook",
                payload={"event_type": kind, "pr_number": number, "pr_ref": "main"},
            )).casefold()

        for kind, expected in (("pr_opened", 41), ("pr_sync", 41), ("push", "none")):
            self.assert_identity("webhook_receiver.yaml", CLOUD_REPO, expected,
                                 action="cloud-premium-webhook",
                                 payload={"event_type": kind, "pr_number": "41"})
            self.assert_identity("webhook_receiver.yaml", CLOUD_REPO, expected,
                                 event="workflow_dispatch", inputs={"event_type": kind, "pr_number": "41"})
        self.assertEqual(group("pr_opened"), group("pr_sync"))
        self.assertNotEqual(group("pr_sync"), group("push"))
        self.assertNotEqual(group("pr_sync"), group("pr_sync", "42"))

    def test_approval_skips_only_an_identified_cloud_post_merge_push(self):
        workflow = self.workflows["webhook_receiver.yaml"]
        job = workflow["jobs"]["auto-approve-pr"]

        def enabled(**event):
            return bool(evaluate_expression(job["if"], event_context(workflow, **event)))

        for kind in ("pr_opened", "pr_sync", ""):
            self.assertTrue(enabled(action="cloud-premium-webhook",
                                    payload={"event_type": kind, "pr_number": 42}))
        self.assertFalse(enabled(action="cloud-premium-webhook",
                                 payload={"event_type": "push", "pr_number": 42}))
        self.assertEqual(workflow["on"]["workflow_dispatch"]["inputs"]["event_type"]["required"], "false")
        self.assertTrue(enabled(event="workflow_dispatch", inputs={"pr_number": "42"}))
        self.assertFalse(enabled(event="workflow_dispatch", inputs={}))
        for job_name in ("dispatch-workflows", "create-pr-comment"):
            self.assertNotIn("event_type", workflow["jobs"][job_name].get("if", ""))

    def test_merged_queue_entry_skips_fanout_discovery_pr_comment_and_review(self):
        workflow = self.workflows["webhook_receiver.yaml"]
        jobs = workflow["jobs"]
        dispatch = jobs["dispatch-workflows"]
        steps = dispatch["steps"]
        by_id = {step["id"]: step for step in steps if "id" in step}
        gate = by_id["source_pr"]
        self.assertEqual(steps[0]["with"]["ref"], "${{ github.event.repository.default_branch }}")
        self.assertEqual(steps[1], gate)
        self.assertEqual(gate["env"]["GH_TOKEN"], "${{ secrets.ADMIN_GITHUB_TOKEN }}")
        for kind in ("pr_opened", "pr_sync", "push", ""):
            for ctx in (event_context(workflow, payload={"event_type": kind, "pr_number": 42}),
                        event_context(workflow, event="workflow_dispatch", inputs={"event_type": kind})):
                self.assertEqual(evaluate_expression(gate["if"], ctx), kind in ("pr_opened", "pr_sync"))
        for outputs, expected in (({"merged": "true"}, False), ({"skip": "true"}, False),
                                  ({"merged": "false", "skip": "false"}, True), ({}, True)):
            ctx = {"steps": {"source_pr": {"outputs": outputs}}}
            parse = evaluate_expression(by_id["parse"]["if"], ctx)
            self.assertEqual(parse, expected)
            ctx["steps"]["parse"] = {"outcome": "success" if parse else "skipped", "outputs": {}}
            self.assertEqual(evaluate_expression(by_id["get_run_urls"]["if"], ctx), parse)
            if not parse:
                triggers = [s for s in steps if "repository-dispatch@" in s.get("uses", "")]
                self.assertTrue(triggers)
                for trigger in triggers:
                    self.assertFalse(evaluate_expression(trigger["if"], ctx), trigger["name"])
        self.assertEqual(dispatch["outputs"]["pr_number"], "${{ steps.parse.outputs.pr_number }}")
        self.assertEqual(jobs["create-pr-comment"]["if"], "needs.dispatch-workflows.outputs.pr_number")
        self.assertIn("create-pr-comment", jobs["auto-approve-pr"]["needs"])
        self.assertNotIn("always()", jobs["auto-approve-pr"]["if"])

    def test_approval_reads_public_actions_with_the_repo_token(self):
        jobs = self.workflows["webhook_receiver.yaml"]["jobs"]
        self.assertEqual(jobs["auto-approve-pr"]["permissions"],
                         {"actions": "read", "contents": "read"})
        steps = jobs["auto-approve-pr"]["steps"]
        self.assertEqual(steps[0]["with"]["ref"], "${{ github.event.repository.default_branch }}")
        self.assertEqual(steps[0]["with"]["persist-credentials"], "false")
        monitor = next(step for step in steps if "webhook_monitor.py" in step.get("run", ""))
        self.assertEqual(monitor["env"]["GH_TOKEN"], "${{ github.token }}")
        self.assertNotIn("ADMIN_GITHUB_TOKEN", str(monitor))
        discover = next(step for step in jobs["dispatch-workflows"]["steps"]
                        if step.get("id") == "get_run_urls")
        self.assertEqual(discover["env"]["GH_TOKEN"], "${{ github.token }}")
        actions = [step for step in jobs["dispatch-workflows"]["steps"]
                   if "repository-dispatch@" in step.get("uses", "")]
        self.assertTrue(actions)
        self.assertTrue(all(step["with"]["token"] == "${{ secrets.ADMIN_GITHUB_TOKEN }}"
                            for step in actions))

    def test_cleanup_triggers_on_main_updates_and_only_trusted_source_notifications(self):
        workflow = self.workflows["cancel_obsolete_ci.yaml"]
        self.assertEqual(workflow["on"]["push"], {"branches": ["main"]})
        self.assertNotIn("pull_request_target", workflow["on"])
        self.assertNotIn("pull_request", workflow["on"])
        self.assertEqual(workflow["on"]["repository_dispatch"]["types"], ["ci-pr-closed", "ci-pr-drafted"])

        def enabled(**event):
            return evaluate_expression(workflow["jobs"]["cancel"]["if"],
                                       event_context(workflow, **event))

        self.assertTrue(enabled(event="push", ref="refs/heads/main"))
        self.assertTrue(enabled(payload={"source_repository": CLOUD_REPO}))
        self.assertFalse(enabled(payload={"source_repository": DESKTOP_REPO}))
        self.assertFalse(enabled(payload={"source_repository": "unrelated/repository"}))
        self.assertFalse(enabled(payload={}))
        self.assertTrue(enabled(event="schedule"))
        for conclusion in ("cancelled", "timed_out"):
            self.assertTrue(enabled(event="workflow_run", conclusion=conclusion))
        self.assertFalse(enabled(event="workflow_run", conclusion="success"))

    def test_privileged_cleanup_checks_out_only_the_default_branch(self):
        steps = self.workflows["cancel_obsolete_ci.yaml"]["jobs"]["cancel"]["steps"]
        checkouts = [step for step in steps if step.get("uses", "").startswith("actions/checkout@")]
        self.assertEqual(len(checkouts), 1)
        self.assertEqual(checkouts[0]["with"]["ref"], "${{ github.event.repository.default_branch }}")
        self.assertEqual(checkouts[0]["with"]["persist-credentials"], "false")
        self.assertFalse(any(step.get("uses", "").startswith("actions/download-artifact@") for step in steps))


if __name__ == "__main__":
    unittest.main()
