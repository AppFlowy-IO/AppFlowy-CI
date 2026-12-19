"""Render the committed workflow expressions against PR and post-merge events."""

import ast
import json
from pathlib import Path
import re
import unittest

import yaml


WORKFLOWS = Path(__file__).resolve().parents[1] / "workflows"
CI_REPO = "AppFlowy-IO/AppFlowy-CI"
DESKTOP_REPO = "AppFlowy-IO/AppFlowy-Premium"
CLOUD_REPO = "AppFlowy-IO/AppFlowy-Cloud-Premium"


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
            if node.func.id == "startsWith":
                value, prefix = arguments
                return str(value).casefold().startswith(str(prefix).casefold())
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

    def test_public_entry_points_are_limited_to_checks_and_isolated_flutter(self):
        # Include manual, webhook, scheduled and workflow_run paths in this check.
        for name, flow in self.workflows.items():
            with self.subTest(name=name):
                self.assertNotIn("ADMIN_GITHUB_TOKEN", str(flow))
                if name == "workflow_checks.yaml":
                    self.assertNotIn("secrets.", str(flow))
                    self.assertNotIn("AppFlowy-Cloud-Premium", str(flow))
                    checkout = flow["jobs"]["workflow-tests"]["steps"][0]
                    self.assertTrue(checkout["uses"].startswith("actions/checkout@"))
                    self.assertEqual(checkout["with"]["persist-credentials"], "false")
                elif name == "desktop_flutter_public.yml":
                    self.assertEqual(flow["on"], {"push": {
                        "branches": ["ci/desktop-synthetic"],
                        "tags": ["desktop_flutter_test_*", "desktop_flutter_smoke_*"],
                    }})
                    self.assertEqual(flow["permissions"], {"contents": "read"})
                    self.assertNotIn("Premium", str(flow))
                    # The public Cloud workers can authenticate only to Docker Hub.
                    startup = next(s for s in flow["jobs"]["test"]["steps"]
                                   if s.get("name") == "Prepare Cloud services")
                    self.assertEqual(startup["env"], {
                        name: "${{ secrets." + name + " }}"
                        for name in ("DOCKER_HUB_USERNAME", "DOCKER_HUB_ACCESS_TOKEN")
                    })
                    mobile = next(s for s in flow["jobs"]["ios"]["steps"]
                                  if s.get("name") == "Prepare iOS Cloud images")
                    self.assertEqual(mobile["env"], startup["env"])
                    self.assertEqual(str(flow).count("secrets"), 2 * len(startup["env"]))
                else:
                    self.assertEqual(set(flow["on"]), {"workflow_call"})

    def test_cloud_jobs_can_only_run_in_the_private_caller(self):
        expected = {"cloud_integration_ci.yaml", "cloud_commercial_integration_ci.yaml",
                    "cloud_test_execution_audit.yaml"}
        self.assertEqual({name for name in self.workflows if name.startswith("cloud_")}, expected)
        for name in expected:
            flow = self.workflows[name]
            self.assertNotIn("client_payload", str(flow))
            self.assertNotIn("cat .env", str(flow))
            self.assertNotIn("concurrency", flow)
            self.assertNotIn("repository-dispatch", str(flow))
            for key, job in flow["jobs"].items():
                with self.subTest(name=name, job=key):
                    guard = job["if"].strip().split(" && (", 1)[0]
                    self.assertTrue(guard.startswith("github.repository == 'AppFlowy-IO/AppFlowy-Cloud-Premium'"))
                    self.assertIn("github.event.repository.private", guard)
                    for caller, private in ((CI_REPO, True), (CLOUD_REPO, False), (CLOUD_REPO, True)):
                        ctx = {"github": {"repository": caller, "event": {"repository": {"private": private}}}}
                        self.assertEqual(bool(evaluate_expression(guard, ctx)), caller == CLOUD_REPO and private)
                    for step in job["steps"]:
                        self.assertNotIn("secrets.", step.get("run", ""))
                        if not step.get("uses", "").startswith("actions/checkout@"):
                            continue
                        args = step["with"]
                        self.assertEqual(args["persist-credentials"], "false")
                        self.assertIn(args["repository"], (CI_REPO, CLOUD_REPO, "${{ env.PRESENTATION_SERVICE_REPOSITORY }}"))
                        if args["repository"] == CI_REPO:
                            self.assertEqual(args["ref"], "${{ job.workflow_sha }}")
            self.assertNotIn("secrets: inherit", str(flow))

    def test_private_runner_preserves_the_compiler_working_directory(self):
        jobs = self.workflows["cloud_integration_ci.yaml"]["jobs"]
        self.assertIn("steps.guest.outputs.enabled",
                      jobs["verify_test_module_coverage"]["outputs"]["private_contracts"])
        job = jobs["test"]
        path = job["defaults"]["run"]["working-directory"]
        self.assertIn(f"WORKDIR {path}", (WORKFLOWS.parent / "docker/cloud-tests.Dockerfile").read_text())
        record = next(s for s in job["steps"] if s["name"] == "Record Cloud test source")
        self.assertEqual(record["working-directory"], ".")
        self.assertIn(f"directory={path}", record["run"])
        self.assertIn('mount --bind "$GITHUB_WORKSPACE" "$directory"', record["run"])
