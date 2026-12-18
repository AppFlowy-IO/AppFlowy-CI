"""Exercise the complete PDF target selection and its cross-repository status boundary."""

import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import yaml

import desktop_pdf_status as status
import run_desktop_pdf_tests as gate
import run_desktop_pdf_ui_tests as ui_gate
import select_desktop_toolchain as toolchain
from test_pr_cleanup_workflows import evaluate_expression


WORKFLOWS = Path(__file__).resolve().parents[1] / "workflows"
NAMES = ["wide_pdf_repeats_the_name_column_on_readable_pages",
         "af_cloud_incomplete_rows_refuse_export"]


class PdfStatusHTTPTest(unittest.TestCase):
    @staticmethod
    def rejected(code, headers, message):
        return status.urllib.error.HTTPError(
            "https://api.github.com/example", code, "Rejected", headers,
            io.BytesIO(json.dumps({"message": message}).encode()),
        )

    def test_explicit_quota_rejection_can_retry_the_same_status_once(self):
        rejection = self.rejected(403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1070"},
                                  "API rate limit exceeded")
        accepted = io.BytesIO(b'{"state":"pending"}')
        accepted.status = 201
        with patch.dict(os.environ, GH_TOKEN="fixture"), \
             patch.object(status.time, "time", return_value=1000), \
             patch.object(status.time, "sleep") as wait, \
             patch.object(status.urllib.request, "urlopen", side_effect=[rejection, accepted]) as send:
            self.assertEqual(status.github_json("POST", "statuses/test", {"state": "pending"}),
                             {"state": "pending"})
        wait.assert_called_once_with(71)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(send.call_args_list[0], send.call_args_list[1])

    def test_permissions_oversized_rate_waits_and_ambiguous_posts_fail_promptly(self):
        for rejection in (self.rejected(403, {"X-GitHub-Request-Id": "abc"}, "Resource not accessible"),
                          self.rejected(429, {"Retry-After": "999"}, "rate limit"),
                          self.rejected(502, {}, "gateway error")):
            with self.subTest(code=rejection.code), patch.dict(os.environ, GH_TOKEN="fixture"), \
                 patch.object(status.time, "sleep") as wait, \
                 patch.object(status.urllib.request, "urlopen", side_effect=rejection) as send:
                with self.assertRaisesRegex(status.GitHubAPIError, f"HTTP {rejection.code}") as error:
                    status.github_json("POST", "statuses/test", {"state": "failure"})
                if rejection.code == 403:
                    self.assertIn("x-github-request-id=abc", str(error.exception))
                wait.assert_not_called()
                send.assert_called_once()

    def test_wrong_tls_peer_fails_once_and_names_the_resolved_address(self):
        mismatch = status.urllib.error.URLError(status.ssl.SSLCertVerificationError(
            1, "certificate verify failed: Hostname mismatch"))
        address = [(2, 1, 6, "", ("10.1.0.9", 443))]
        with patch.dict(os.environ, GH_TOKEN="fixture"), patch.object(status.time, "sleep") as wait, \
             patch.object(status.socket, "getaddrinfo", return_value=address), \
             patch.object(status.urllib.request, "urlopen", side_effect=mismatch) as send:
            with self.assertRaisesRegex(OSError, "Hostname mismatch.*resolved to 10.1.0.9"):
                status.github_json("POST", "statuses/test", {"state": "success"})
        wait.assert_not_called()
        send.assert_called_once()

    def test_second_quota_rejection_stops_after_one_wait(self):
        errors = [self.rejected(429, {"Retry-After": "4"}, "rate limit") for _ in range(2)]
        with patch.dict(os.environ, GH_TOKEN="fixture"), patch.object(status.time, "sleep") as wait, \
             patch.object(status.urllib.request, "urlopen", side_effect=errors):
            with self.assertRaisesRegex(status.GitHubAPIError, "HTTP 429"):
                status.github_json("GET", "pulls/1")
        wait.assert_called_once_with(4)


class PdfGateTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="desktop-pdf-gate-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.workspace, self.output = self.root / "rust-lib", self.root / "evidence"
        self.source = self.workspace / gate.TEST_SOURCE
        self.component_source = self.workspace / "flowy-database2/tests/pdf_export_columns.rs"
        for path in (self.source, self.component_source):
            path.parent.mkdir(parents=True)
            path.write_text("// fixture target\n")
        self.contract = self.workspace / gate.CONTRACT
        component_names = ["pdf_export_refreshes_valid_but_empty_blob_rows_before_filtering",
                           "pdf_export_preserves_current_read_failures_and_concurrent_local_edits"]
        self.contract_data = {"version": 1, "package": gate.PACKAGE, "target": gate.TARGET,
                              "required_tests": list(NAMES), "components": {
                                  "package": "flowy-database2", "target": "pdf_export_columns",
                                  "required_tests": component_names}}
        self.write_contract()
        self.fixtures = {gate.TARGET: {"package": gate.PACKAGE, "names": list(NAMES), "ignored": [],
                                      "exit": 0, "count": len(NAMES)},
                         "pdf_export_columns": {"package": "flowy-database2", "names": list(component_names),
                                                "ignored": [], "exit": 0, "count": len(component_names)}}
        self.events, self.components = self.fixtures[gate.TARGET], self.fixtures["pdf_export_columns"]
        self.allow_legacy_paths = False
        self.commands = []

    def write_contract(self):
        self.contract.write_text(json.dumps(self.contract_data))

    def cargo(self, command, **kwargs):
        self.commands.append(command)
        targets = [command[index + 1] for index, arg in enumerate(command) if arg == "--test"]
        packages = [command[index + 1] for index, arg in enumerate(command) if arg == "-p"]
        expected_packages = [gate.PACKAGE]
        if self.component_source.exists():
            expected_packages.append("flowy-database2")
        self.assertEqual(packages, expected_packages)
        self.assertEqual(kwargs["cwd"], self.workspace.resolve())
        if "--no-run" in command:
            self.assertEqual(command[-1], "--no-run")
            for target in targets:
                kwargs["stdout"].write(f"Compiled {target}\n")
            code = next((self.fixtures[target]["exit"] for target in targets
                         if self.fixtures[target]["exit"]), 0)
            return subprocess.CompletedProcess(command, code)
        self.assertEqual(len(targets), 1, "each runtime report must contain exactly one target")
        target = targets[0]
        fixture = self.fixtures[target]
        if "--list" in command:
            names = fixture["ignored"] if "--ignored" in command else fixture["names"]
            return subprocess.CompletedProcess(command, 0, "".join(f"{n}: test\n" for n in names))
        self.assertEqual(command[-2:], ["--", "--test-threads=1"])
        expected = self.output / f"{fixture['package']}-{target}" / "saved-exports"
        if not self.allow_legacy_paths:
            self.assertEqual(kwargs["env"]["APPFLOWY_PDF_TEST_OUTPUT_DIR"], str(expected.resolve()))
        kwargs["stdout"].write(f"test result: ok. {fixture['count']} passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.01s\n")
        return subprocess.CompletedProcess(command, fixture["exit"])

    def run_gate(self):
        with patch.object(gate.subprocess, "run", side_effect=self.cargo), \
             patch.object(gate, "desktop_revision", return_value="a" * 40):
            code = gate.run(self.workspace, self.output)
        self.result = json.loads((self.output / "gate-result.json").read_text())
        return code

    def test_runs_every_event_and_component_without_a_name_filter(self):
        self.assertEqual(self.run_gate(), 0)
        self.assertEqual(len(self.commands), 6)
        self.assertEqual(self.result["suites"][0]["tests"], sorted(NAMES))
        self.assertEqual(self.result["status"], "passed")
        self.assertEqual(self.result["runnable_count"], 4)
        for report in self.result["suites"]:
            self.assertEqual(report["command"], ["cargo", "test", "-p", gate.PACKAGE,
                                                  "-p", "flowy-database2",
                                                  "--test", report["target"], "--", "--test-threads=1"])

    def build_gate(self):
        with patch.object(gate.subprocess, "run", side_effect=self.cargo), \
             patch.object(gate, "desktop_revision", return_value="a" * 40):
            code = gate.build(self.workspace, self.output)
        self.build_result = json.loads((self.output / "build-result.json").read_text())
        return code

    def test_builds_every_contracted_target_without_publishing_a_passing_test_result(self):
        self.output.mkdir()
        (self.output / "gate-result.json").write_text('{"status":"passed"}')
        self.assertEqual(self.build_gate(), 0)
        self.assertEqual(self.build_result["status"], "built")
        self.assertFalse((self.output / "gate-result.json").exists())
        self.assertEqual(self.commands, [["cargo", "test", "-p", gate.PACKAGE,
                                          "-p", "flowy-database2", "--test", gate.TARGET,
                                          "--test", "pdf_export_columns", "--no-run"]])
        for suite in gate.suites(self.workspace):
            self.assertIn(f"Compiled {suite.target}", (self.output / "build.log").read_text())
        self.commands.clear()
        self.assertEqual(self.run_gate(), 0)
        self.assertEqual(len(self.commands), 6)
        self.assertEqual(self.result["runnable_count"], 4)

    def test_compile_failure_retains_diagnostics_and_cannot_publish_test_success(self):
        self.components["exit"] = 101
        self.assertEqual(self.build_gate(), 101)
        self.assertEqual(self.build_result["status"], "failed")
        self.assertEqual(self.build_result["exit_code"], 101)
        self.assertFalse((self.output / "gate-result.json").exists())
        self.assertTrue((self.output / "build.log").exists())

    def test_build_cannot_bypass_the_source_owned_contract(self):
        self.component_source.unlink()
        self.assertEqual(self.build_gate(), 1)
        self.assertEqual(self.commands, [])
        self.assertIn("missing", self.build_result["error"])

    def test_twelve_events_and_seven_components_aggregate_as_nineteen_required_checks(self):
        self.events["names"] += [f"event_case_{n}" for n in range(10)]
        self.events["count"] = 12
        self.components["names"] += [f"component_case_{n}" for n in range(5)]
        self.components["count"] = 7
        self.assertEqual(self.run_gate(), 0)
        self.assertEqual(self.result["runnable_count"], 19)

    def test_new_cases_run_without_having_to_edit_the_contract(self):
        self.events["names"].append("new_field_type_regression")
        self.events["count"] += 1
        self.assertEqual(self.run_gate(), 0)
        self.assertIn("new_field_type_regression", self.result["suites"][0]["tests"])

    def test_missing_required_event_fails_before_its_execution(self):
        self.events["names"].pop()
        self.assertEqual(self.run_gate(), 1)
        self.assertIn("missing=", self.result["suites"][0]["error"])
        self.assertEqual(self.result["suites"][1]["status"], "passed")

    def test_ignored_required_event_fails_before_its_execution(self):
        self.events["ignored"] = [NAMES[0]]
        self.assertEqual(self.run_gate(), 1)
        self.assertIn("ignored=", self.result["suites"][0]["error"])

    def test_zero_inventory_is_not_a_passing_gate(self):
        self.events["names"] = []
        self.assertEqual(self.run_gate(), 1)
        self.assertIn("no non-ignored tests", self.result["suites"][0]["error"])

    def test_zero_executed_tests_cannot_pass_after_nonzero_inventory(self):
        self.events["count"] = 0
        self.assertEqual(self.run_gate(), 1)
        self.assertEqual(self.result["status"], "failed")

    def test_native_failure_is_preserved_with_artifacts(self):
        self.events["exit"] = 101
        self.assertEqual(self.run_gate(), 101)
        self.assertEqual(self.result["status"], "failed")
        self.assertTrue((self.output / "event-integration-test-database_pdf_export/test.log").exists())

    def test_component_failure_cannot_hide_behind_passing_events(self):
        self.components["exit"] = 101
        self.assertEqual(self.run_gate(), 101)
        self.assertEqual(self.result["suites"][0]["status"], "passed")
        self.assertEqual(self.result["suites"][1]["status"], "failed")
        self.assertEqual(self.result["status"], "failed")

    def test_missing_or_ignored_component_fails_the_same_required_gate(self):
        for mode in ("missing", "ignored"):
            with self.subTest(mode=mode):
                self.components["names"] = list(self.contract_data["components"]["required_tests"])
                self.components["ignored"] = []
                if mode == "missing":
                    self.components["names"].pop()
                else:
                    self.components["ignored"] = [self.components["names"][0]]
                self.assertEqual(self.run_gate(), 1)
                self.assertEqual(self.result["suites"][0]["status"], "passed")
                self.assertEqual(self.result["suites"][1]["status"], "failed")

    def test_contract_cannot_drop_its_component_suite(self):
        del self.contract_data["components"]
        self.write_contract()
        self.assertEqual(self.run_gate(), 1)
        self.assertIn("component target", self.result["error"])
        self.assertEqual(self.commands, [])

    def test_deleting_either_contracted_target_fails(self):
        for source in (self.source, self.component_source):
            with self.subTest(source=source):
                source.unlink()
                self.assertEqual(self.run_gate(), 1)
                self.assertEqual(self.commands, [])
                source.touch()

    def test_failed_setup_replaces_a_previous_successful_result(self):
        self.output.mkdir()
        (self.output / "gate-result.json").write_text('{"status":"passed"}')
        self.source.unlink()
        self.assertEqual(self.run_gate(), 1)
        self.assertEqual(self.result["status"], "failed")

    def test_legacy_refs_without_target_or_contract_are_explicitly_skipped(self):
        self.source.unlink()
        self.contract.unlink()
        self.assertEqual(self.run_gate(), 0)
        self.assertEqual(self.result["status"], "legacy_skipped")
        self.assertEqual(self.commands, [])

    def test_legacy_targets_without_contract_still_run_all_discovered_cases(self):
        self.contract.unlink()
        self.assertEqual(self.run_gate(), 0)
        self.assertEqual(len(self.commands), 6)

    def test_legacy_event_target_without_component_source_is_supported(self):
        self.contract.unlink()
        self.component_source.unlink()
        self.assertEqual(self.run_gate(), 0)
        self.assertEqual(len(self.commands), 3)

    def test_legacy_event_only_build_selects_no_unavailable_component(self):
        self.contract.unlink()
        self.component_source.unlink()
        self.assertEqual(self.build_gate(), 0)
        self.assertEqual(self.commands, [["cargo", "test", "-p", gate.PACKAGE,
                                          "--test", gate.TARGET, "--no-run"]])

    def test_legacy_build_without_targets_does_not_invoke_cargo_or_pass_the_gate(self):
        self.contract.unlink()
        self.source.unlink()
        self.assertEqual(self.build_gate(), 0)
        self.assertEqual(self.build_result["status"], "legacy_skipped")
        self.assertEqual(self.commands, [])
        self.assertFalse((self.output / "gate-result.json").exists())


class PdfStatusTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="desktop-pdf-status-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / gate.TEST_SOURCE).parent.mkdir(parents=True)
        (self.root / gate.TEST_SOURCE).touch()
        self.sha = "a" * 40
        self.event = {"repository": {"full_name": status.REPOSITORY},
                      "pull_request": {"number": 1545, "head": {"sha": self.sha}}}
        self.pages = {1: []}
        self.posts = []

    def api(self, method, path, data=None):
        if method == "POST":
            self.posts.append((path, data))
            return {}
        if "files?" in path:
            return self.pages[int(path.rsplit("=", 1)[1])]
        return {"head": {"sha": self.sha}}

    def publish(self, *, state="completed", result=None, actual_pr_sha=None):
        event_path = self.root / "event.json"
        event_path.write_text(json.dumps(self.event))
        result_path = self.root / "gate.json"
        if result is not None:
            result_path.write_text(json.dumps(result))
        environment = {"GITHUB_EVENT_PATH": str(event_path), "GITHUB_EVENT_NAME": "pull_request",
                       "GITHUB_REPOSITORY": status.REPOSITORY, "GITHUB_RUN_ID": "123",
                       "GH_TOKEN": "fixture-token"}
        def api(method, path, data=None):
            if actual_pr_sha is not None and method == "GET" and "files?" not in path:
                return {"head": {"sha": actual_pr_sha}}
            return self.api(method, path, data)
        with patch.dict(os.environ, environment), \
             patch.object(status.subprocess, "check_output", return_value=self.sha), \
             patch.object(status, "github_json", side_effect=api):
            status.publish(self.root, state, result_path)

    def source_sha(self, actual=None, event_name="pull_request"):
        with patch.object(status.subprocess, "check_output", return_value=(actual or self.sha) + "\n"):
            revision = status.pr_revision(self.root, self.event, event_name)
            return revision[1] if revision else None

    def test_actual_checkout_must_match_immutable_requested_sha(self):
        self.assertEqual(self.source_sha(), self.sha)
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.source_sha("b" * 40)

    def test_mutable_branch_cannot_receive_a_required_passing_status(self):
        self.event["pull_request"]["head"]["sha"] = "main"
        with self.assertRaisesRegex(ValueError, "immutable"):
            self.source_sha()

    def test_only_native_desktop_prs_publish_statuses(self):
        for event in ("push", "workflow_dispatch", "repository_dispatch", "pull_request_target"):
            self.assertIsNone(self.source_sha(event_name=event))
        self.event["repository"]["full_name"] = "AppFlowy-IO/AppFlowy-CI"
        self.assertIsNone(self.source_sha(event_name="pull_request"))

    def test_legacy_ref_without_pdf_target_has_explicit_not_applicable_status(self):
        (self.root / gate.TEST_SOURCE).unlink()
        self.assertEqual(self.source_sha(), self.sha)
        state, description = status.outcome(self.root, "rust", "completed", {}, self.sha, "success")
        self.assertEqual(state, "success")
        self.assertIn("Not applicable", description)

    def test_current_gate_cannot_report_success_for_wrong_revision_kind_or_empty_run(self):
        result = {"status": "passed", "exit_code": 0, "kind": "rust", "desktop_sha": self.sha,
                  "runnable_count": 12}
        self.assertEqual(status.outcome(self.root, "rust", "completed", result, self.sha, "success")[0], "success")
        for changed in ({"desktop_sha": "b" * 40}, {"kind": "ui"}, {"runnable_count": 0},
                        {"status": "legacy_skipped"}, {"exit_code": 101}):
            with self.subTest(changed=changed):
                self.assertEqual(status.outcome(self.root, "rust", "completed", {**result, **changed}, self.sha, "success")[0], "failure")
        self.assertEqual(status.outcome(self.root, "rust", "completed", result, self.sha, "failure")[0], "failure")
        for step_outcome in ("skipped", "failure", "cancelled", ""):
            self.assertEqual(status.outcome(self.root, "rust", "completed", result, self.sha,
                                            "success", step_outcome)[0], "failure")

    def test_missing_contracted_target_never_becomes_not_applicable(self):
        (self.root / gate.TEST_SOURCE).unlink()
        (self.root / gate.CONTRACT).write_text("{}")
        state, description = status.outcome(self.root, "rust", "completed", {}, self.sha, "success")
        self.assertEqual(state, "failure")
        self.assertNotIn("Not applicable", description)

    def test_missing_result_reports_failure_even_if_other_steps_passed(self):
        self.publish()
        body = self.posts[0][1]
        self.assertEqual(body["state"], "failure")
        self.assertEqual(body["context"], "PDF export regression (Rust)")

    def test_legacy_success_is_explicit_and_bound_to_the_pr_sha(self):
        (self.root / gate.TEST_SOURCE).unlink()
        self.publish()
        self.assertEqual(self.posts[0][0], f"statuses/{self.sha}")
        self.assertEqual(self.posts[0][1]["state"], "success")
        self.assertIn("Not applicable", self.posts[0][1]["description"])

    def test_removed_contract_target_or_bdd_never_becomes_legacy_success(self):
        (self.root / gate.TEST_SOURCE).unlink()
        for path in status.PROTECTED:
            with self.subTest(path=path):
                self.posts = []
                self.pages = {1: [{"filename": path, "status": "removed"}]}
                self.publish()
                self.assertEqual(self.posts[0][1]["state"], "failure")

    def test_protected_removal_on_a_later_changed_files_page_is_checked(self):
        (self.root / gate.TEST_SOURCE).unlink()
        self.pages = {1: [{"filename": f"file-{n}", "status": "modified"} for n in range(100)],
                      2: [{"filename": next(iter(status.PROTECTED)), "status": "removed"}]}
        self.publish()
        self.assertEqual(self.posts[0][1]["state"], "failure")

    def test_old_run_does_not_publish_after_the_pr_has_advanced(self):
        self.publish(actual_pr_sha="b" * 40)
        self.assertEqual(self.posts, [])


class PdfUiGateTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="desktop-pdf-ui-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.project = self.root / "frontend/appflowy_flutter"
        self.source = self.project / ui_gate.LEGACY_ENTRYPOINT
        self.source.parent.mkdir(parents=True)
        self.source.touch()
        self.output = self.root / "evidence"
        self.contract = self.project.parent / "rust-lib" / gate.CONTRACT
        self.contract.parent.mkdir(parents=True)
        self.name = "Database export all saved field values"
        self.contract.write_text(json.dumps({"ui": {"entrypoint": ui_gate.LEGACY_ENTRYPOINT,
                                                   "required_tests": [self.name]}}))
        self.skipped, self.suite_success, self.exit_code = False, True, 0
        self.extra_error = False
        self.emit_events = True
        self.commands = []
        self.device = "macos"

    def flutter(self, command, **kwargs):
        self.commands.append(command)
        self.assertEqual(command[:5], ["flutter", "test", ui_gate.LEGACY_ENTRYPOINT, "-d", self.device])
        events = Path(command[5].removeprefix("--file-reporter=json:"))
        data = [{"type": "testStart", "test": {"id": 1, "name": "(setUpAll)"}},
                {"type": "testDone", "testID": 1, "result": "success", "hidden": True},
                {"type": "testStart", "test": {"id": 2, "name": self.name}},
                {"type": "testDone", "testID": 2, "result": "success", "skipped": self.skipped},
                {"type": "done", "success": self.suite_success}]
        if self.extra_error:
            data.append({"type": "error", "error": "fixture native error"})
        if self.emit_events:
            events.write_text("".join(json.dumps(event) + "\n" for event in data))
        return subprocess.CompletedProcess(command, self.exit_code)

    def run_gate(self, device="macos"):
        self.device = device
        with patch.object(ui_gate.subprocess, "run", side_effect=self.flutter), \
             patch.object(ui_gate, "desktop_revision", return_value="a" * 40):
            code = ui_gate.run(self.project, self.output, device)
        self.result = json.loads((self.output / "gate-result.json").read_text())
        return code

    def test_real_bdd_requires_successful_machine_events_and_exact_source(self):
        self.assertEqual(self.run_gate(), 0)
        self.assertEqual(self.result["completed_tests"], [self.name])
        self.assertEqual(self.result["desktop_sha"], "a" * 40)

    def test_linux_uses_the_same_content_contract_and_native_failure_checks(self):
        self.assertEqual(self.run_gate(device="linux"), 0)
        self.assertEqual(self.result["device"], "linux")
        self.assertEqual(self.result["completed_tests"], [self.name])
        self.skipped = True
        self.assertEqual(self.run_gate(device="linux"), 1)
        self.skipped = False
        self.exit_code = 1
        self.assertEqual(self.run_gate(device="linux"), 1)

    def test_skipped_bdd_cannot_pass_even_with_successful_exit_and_suite(self):
        self.skipped = True
        self.assertEqual(self.run_gate(), 1)

    def test_successful_test_cannot_hide_failed_suite_or_native_error(self):
        for flag in ("suite_success", "extra_error"):
            with self.subTest(flag=flag):
                self.suite_success, self.extra_error = True, False
                setattr(self, flag, flag == "extra_error")
                self.assertEqual(self.run_gate(), 1)

    def test_native_process_failure_is_preserved(self):
        self.exit_code = 1
        self.assertEqual(self.run_gate(), 1)

    def test_stale_events_do_not_make_a_new_empty_run_pass(self):
        self.assertEqual(self.run_gate(), 0)
        self.emit_events = False
        self.assertEqual(self.run_gate(), 1)
        self.assertEqual(self.result["status"], "failed")

    def test_missing_contracted_entrypoint_fails_without_running_flutter(self):
        self.source.unlink()
        self.assertEqual(self.run_gate(), 1)
        self.assertEqual(self.commands, [])

    def test_legacy_refs_skip_without_installing_or_running_a_test(self):
        self.source.unlink()
        self.contract.unlink()
        self.assertEqual(self.run_gate(), 0)
        self.assertEqual(self.result["status"], "legacy_skipped")
        self.assertEqual(self.commands, [])


class CloudPdfEventsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="desktop-cloud-pdf-events-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.project = self.root / "frontend/appflowy_flutter"
        source = self.project / ui_gate.CLOUD_ENTRYPOINT
        source.parent.mkdir(parents=True)
        source.touch()
        contract = self.project.parent / "rust-lib" / gate.CONTRACT
        contract.parent.mkdir(parents=True)
        self.name = "Cloud database export A fresh reader exports all persisted values"
        contract.write_text(json.dumps({"cloud_ui": {"entrypoint": ui_gate.CLOUD_ENTRYPOINT,
                                                    "required_tests": [self.name]}}))
        self.events = self.root / "cloud-test-events.jsonl"
        self.output = self.root / "evidence"

    def verify(self, *, skipped=False, name=None, process_status=0):
        self.events.write_text("\n".join(json.dumps(event) for event in [
            {"type": "testStart", "test": {"id": 1, "name": name or self.name}},
            {"type": "testDone", "testID": 1, "result": "success", "skipped": skipped},
            {"type": "done", "success": True},
        ]))
        with patch.object(ui_gate, "desktop_revision", return_value="a" * 40):
            code = ui_gate.verify_cloud(self.project, self.output, self.events, process_status)
        self.result = json.loads((self.output / "gate-result.json").read_text())
        return code

    def test_actual_cloud_suite_events_must_include_the_contracted_scenario(self):
        self.assertEqual(self.verify(), 0)
        self.assertEqual(self.result["kind"], "cloud_ui")
        self.assertEqual(self.result["completed_tests"], [self.name])
        self.assertTrue((self.output / "test-events.jsonl").exists())

    def test_skipped_or_unregistered_cloud_scenario_cannot_report_success(self):
        self.assertEqual(self.verify(skipped=True), 1)
        self.assertEqual(self.verify(name="Unrelated smoke test"), 1)

    def test_native_failure_cannot_be_normalized_to_successful_events(self):
        self.assertEqual(self.verify(process_status=1), 1)
        self.assertEqual(self.result["status"], "failed")


class SourceToolchainTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="desktop-toolchain-")
        self.addCleanup(temporary.cleanup)
        self.frontend = Path(temporary.name) / "frontend"
        self.frontend.mkdir()

    def test_source_rust_pin_overrides_the_old_workflow_default(self):
        (self.frontend / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "1.98.0"\n')
        self.assertEqual(toolchain.select(self.frontend, "1.92.0"), {"RUST_TOOLCHAIN": "1.98.0"})

    def test_legacy_refs_keep_the_explicit_workflow_fallback(self):
        self.assertEqual(toolchain.select(self.frontend, "1.92.0"), {"RUST_TOOLCHAIN": "1.92.0"})

    def test_explicit_flutter_pin_is_honored_but_absence_does_not_invent_one(self):
        project = self.frontend / "appflowy_flutter"
        project.mkdir()
        (project / ".fvmrc").write_text('{"flutter": "3.41.9"}')
        self.assertEqual(toolchain.select(self.frontend, "1.92.0")["FLUTTER_VERSION"], "3.41.9")

    def test_nonpinned_or_environment_injecting_toolchain_is_rejected(self):
        for version in ("stable", "1.98.0\nGH_TOKEN=bad"):
            with self.subTest(version=version):
                with self.assertRaises(ValueError):
                    toolchain.pinned_version(version, "Rust")


class PdfWorkflowTest(unittest.TestCase):
    def test_pdf_target_has_a_dedicated_unfiltered_gate_and_retained_evidence(self):
        workflow = yaml.safe_load((WORKFLOWS / "rust_ci.yaml").read_text())
        steps = workflow["jobs"]["test"]["steps"]
        gates = [step for step in steps if step.get("id") == "pdf-regression"]
        self.assertEqual(len(gates), 1, "module filters must not substitute for the full PDF target")
        gate_step = gates[0]
        self.assertEqual(gate_step["if"], "matrix.test_group == 'integration_group2'")
        self.assertIn("run_desktop_pdf_tests.py", gate_step["run"])
        self.assertEqual(gate_step["timeout-minutes"], 45)
        self.assertNotIn("GH_TOKEN", gate_step.get("env", {}))
        artifact = next(step for step in steps if step.get("name") == "Upload PDF regression evidence")
        self.assertIn("always()", artifact["if"])
        self.assertEqual(artifact["with"]["retention-days"], 7)
        publications = [step for step in steps if "desktop_pdf_status.py" in step.get("run", "")]
        for environment in ("github-hosted", "self-hosted"):
            for row in workflow["jobs"]["test"]["strategy"]["matrix"]["include"]:
                context = {"matrix": row, "runner": {"environment": environment}}
                for step in [artifact, *publications]:
                    with self.subTest(runner=environment, group=row["test_group"], step=step["name"]):
                        self.assertEqual(evaluate_expression(step["if"], context),
                                         row["test_group"] == "integration_group2")

    def test_compile_budget_precedes_the_unchanged_execution_budget(self):
        steps = yaml.safe_load((WORKFLOWS / "rust_ci.yaml").read_text())["jobs"]["test"]["steps"]
        build_index = next(i for i, step in enumerate(steps)
                           if "--build-only" in step.get("run", ""))
        gate_index = next(i for i, step in enumerate(steps) if step.get("id") == "pdf-regression")
        self.assertLess(build_index, gate_index)
        self.assertEqual(steps[build_index]["if"], steps[gate_index]["if"])
        self.assertIn("run_desktop_pdf_tests.py", steps[build_index]["run"])
        self.assertIn('--output "$RUNNER_TEMP/pdf-regression"', steps[build_index]["run"])
        self.assertNotIn("--build-only", steps[gate_index]["run"])

    def test_sdk_selection_precedes_installs_in_both_rust_jobs(self):
        jobs = yaml.safe_load((WORKFLOWS / "rust_ci.yaml").read_text())["jobs"]
        for name in ("lint", "test"):
            with self.subTest(job=name):
                steps = jobs[name]["steps"]
                select = next(i for i, step in enumerate(steps) if step.get("name") == "Select SDK pins from the tested Desktop source")
                install = next(i for i, step in enumerate(steps) if step.get("name") == "Install Rust toolchain")
                self.assertLess(select, install)
                self.assertRegex(steps[install]["uses"], r"^dtolnay/rust-toolchain@[a-f0-9]{40}$")

    def test_focused_result_is_published_before_unrelated_module_tests(self):
        steps = yaml.safe_load((WORKFLOWS / "rust_ci.yaml").read_text())["jobs"]["test"]["steps"]
        gate_index = next(i for i, step in enumerate(steps) if step.get("id") == "pdf-regression")
        upload_index = next(i for i, step in enumerate(steps) if step.get("name") == "Upload PDF regression evidence")
        status_index = next(i for i, step in enumerate(steps) if step.get("name") == "Publish the Desktop PDF regression result")
        broad_index = next(i for i, step in enumerate(steps) if step.get("name") == "Run Tests")
        self.assertLess(gate_index, upload_index)
        self.assertLess(upload_index, status_index)
        self.assertLess(status_index, broad_index)

    def test_linux_pdf_job_reuses_linux_preparation_and_preserves_its_gate(self):
        jobs = yaml.safe_load((WORKFLOWS / "flutter_ci.yaml").read_text())["jobs"]
        prepare, job = jobs["prepare-linux"], jobs["pdf_export_ui"]
        self.assertNotIn("prepare-macos", jobs)
        self.assertNotIn("prepare-windows", jobs)
        self.assertEqual(job["runs-on"], "ubuntu-latest")
        self.assertEqual(job["needs"], ["prepare-linux"])
        self.assertTrue(job["if"].endswith("always() && !cancelled() && !inputs.automation_editor_only"))
        steps = job["steps"]
        checkout = next(step for step in steps if step.get("name") == "Checkout private repository")
        self.assertFalse(checkout["with"]["persist-credentials"])
        test = next(step for step in steps if step.get("id") == "pdf-ui-regression")
        self.assertIn("run_desktop_pdf_ui_tests.py", test["run"])
        self.assertIn("--device linux", test["run"])
        self.assertIn("xvfb-run", test["run"])
        self.assertEqual(test["if"], "steps.pdf-ui-source.outputs.enabled == 'true'")
        prepare_names = [step.get("name") for step in prepare["steps"]]
        self.assertLess(prepare_names.index("Build AppFlowy"),
                        prepare_names.index("Clean cargo build artifacts"))
        download = next(step for step in steps if step.get("uses", "").startswith("actions/download-artifact@")
                        and "name" in step["with"])
        self.assertEqual(download["with"]["name"], "${{ github.run_id }}-ubuntu-latest")
        upload = next(step for step in steps if step.get("name") == "Upload PDF UI regression evidence")
        self.assertEqual(upload["if"], "always()")

    def test_cloud_pdf_status_uses_actual_selected_suite_events_without_cleanup_override(self):
        jobs = yaml.safe_load((WORKFLOWS / "flutter_ci.yaml").read_text())["jobs"]
        steps = jobs["cloud_integration_test"]["steps"]
        test = next(step for step in steps if step.get("id") == "cloud-test-run")
        self.assertIn("--verify-cloud-events /tmp/cloud-test-events.jsonl", test["run"])
        self.assertIn("--process-status", test["run"])
        self.assertIn("!= pdf_export", test["run"])
        final = next(step for step in steps if step.get("name") == "Publish the Desktop cloud PDF UI result")
        self.assertEqual(final["if"], "always() && matrix.cloud_test_suite == 'pdf_export'")
        self.assertIn("steps.cloud-test-run.outcome", final["env"]["PDF_GATE_OUTCOME"])
        self.assertIn("--kind cloud_ui", final["run"])
        availability = jobs["pdf_cloud_ui_availability"]
        self.assertIn("'pdf_export'", availability["if"])
        self.assertIn("always()", availability["if"])

    def test_failed_preparation_reports_but_cancellation_does_not_queue_new_pdf_jobs(self):
        jobs = yaml.safe_load((WORKFLOWS / "flutter_ci.yaml").read_text())["jobs"]
        for name in ("pdf_export_ui", "pdf_cloud_ui_availability"):
            with self.subTest(job=name):
                condition = jobs[name]["if"]
                # Python AST attribute names cannot contain GitHub job-ID hyphens.
                condition = condition.replace("needs.prepare-linux", "needs.prepare_linux")
                for cancelled, focused, should_run in ((False, False, True), (True, False, False), (False, True, False)):
                    context = {"github": {"repository": status.REPOSITORY, "event": {"repository": {"private": True}}},
                               "cancelled": cancelled, "inputs": {"automation_editor_only": focused}, "needs": {
                        "prepare_linux": {"result": "cancelled" if cancelled else "failure", "outputs": {}},
                    }}
                    self.assertEqual(evaluate_expression(condition, context), should_run)

    def test_cloud_under_test_cannot_capture_the_status_publish(self):
        # Both jobs publish to api.github.com while their Cloud runs on the same
        # runner; Docker forwards a wildcard :443 binding for every local address.
        # Flutter needs https://localhost; Rust never uses TLS.
        for name, job_name, tls_port in (("flutter_ci.yaml", "cloud_integration_test", "127.0.0.1:443"),
                                         ("rust_ci.yaml", "test", "127.0.0.1:")):
            job = yaml.safe_load((WORKFLOWS / name).read_text())["jobs"][job_name]
            self.assertEqual(job["env"]["NGINX_TLS_PORT"], tls_port)
            steps = job["steps"]
            guard = next(step for step in steps
                         if step.get("name") == "Keep the Cloud TLS port off non-loopback addresses")
            ready = next(step for step in steps if step.get("name") == "Wait for appflowy cloud to be ready")
            final = next(step for step in steps if "--state completed" in step.get("run", ""))
            # Inspect the running stack, before the publish that it could capture.
            self.assertLess(steps.index(ready), steps.index(guard))
            self.assertLess(steps.index(guard), steps.index(final))
            list_containers = "ps --quiet"
            if name == "rust_ci.yaml":
                self.assertEqual(guard["working-directory"], "AppFlowy-Cloud-Premium")
                list_containers = "compose -f docker-compose-ci.yml ps --quiet"
            mock = (f'docker() {{ case "$*" in "{list_containers}") printf "%s" "$CONTAINERS";; '
                    '"inspect "*) printf "%s" "$BINDINGS";; *) return 2;; esac; }\n')
            for containers, bindings, allowed in (("nginx", "0.0.0.0:80 :::80 127.0.0.1:443 ", True),
                                                  ("nginx", "0.0.0.0:443 :::443 ", False),
                                                  ("nginx", ":::443 ", False),
                                                  ("nginx", "0.0.0.0:80 127.0.0.1:32768 ", True),
                                                  ("minio", "0.0.0.0:8443 ", True),
                                                  ("", "", True)):
                with self.subTest(workflow=name, bindings=bindings):
                    result = subprocess.run(
                        ["bash", "-e", "-o", "pipefail", "-c", mock + guard["run"]], capture_output=True, text=True,
                        env={**os.environ, "CONTAINERS": containers, "BINDINGS": bindings}, timeout=5)
                    self.assertEqual(result.returncode == 0, allowed, result.stdout + result.stderr)
                    self.assertEqual("::error::" in result.stdout, not allowed, result.stdout)

    def test_cloud_pdf_publish_runs_after_host_port_443_is_released(self):
        # The final publish is the job's last use of the network; with no
        # listener left on host :443 it cannot reach this job's nginx at all.
        steps = yaml.safe_load((WORKFLOWS / "flutter_ci.yaml").read_text())["jobs"]["cloud_integration_test"]["steps"]
        release = next(step for step in steps
                       if step.get("name") == "Release host port 443 before the final PDF publish")
        final = next(step for step in steps if "--state completed" in step.get("run", ""))
        self.assertEqual(steps.index(release) + 1, steps.index(final))
        self.assertEqual(release["if"], final["if"])
        mock = ('docker() { case "$1" in ps) printf "tls\\nother\\n";; '
                'port) if [ "$2" = tls ]; then printf "80/tcp -> 0.0.0.0:80\\n443/tcp -> 127.0.0.1:443\\n"; '
                'else printf "443/tcp -> 127.0.0.1:32768\\n"; fi;; stop) echo "stopped $2";; esac; }\n')
        for options in (["-e"], ["-e", "-o", "pipefail"]):
            with self.subTest(options=options):
                result = subprocess.run(["bash", *options, "-c", mock + release["run"]],
                                        capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout.splitlines(), ["stopped tls"])

    def test_both_gates_publish_pending_and_always_final_results(self):
        for name, job_name in (("rust_ci.yaml", "test"), ("flutter_ci.yaml", "pdf_export_ui")):
            with self.subTest(workflow=name):
                steps = yaml.safe_load((WORKFLOWS / name).read_text())["jobs"][job_name]["steps"]
                pending = next(step for step in steps if "--state pending" in step.get("run", ""))
                final = next(step for step in steps if "--state completed" in step.get("run", ""))
                self.assertLess(steps.index(pending), steps.index(final))
                self.assertIn("always()", final["if"])
                self.assertIn("--job-status", final["run"])


if __name__ == "__main__":
    unittest.main()
