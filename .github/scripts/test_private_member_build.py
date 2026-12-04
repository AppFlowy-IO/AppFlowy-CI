import unittest
from pathlib import Path
from unittest.mock import Mock

import yaml

import private_member_build as member
from test_pr_cleanup_workflows import evaluate_expression


INPUTS = {"source_sha": "a" * 40, "ci_tools_sha": "b" * 40, "request_id": "123-2",
          "rust_toolchain": "1.98.1", "pr_number": "45"}
BUILDER = "c" * 40
RUN = {"id": 81, "head_sha": BUILDER, "display_title": "CI member tests 123-2 (" + "a" * 40 + ") [PR #45]",
       "event": "workflow_dispatch", "head_branch": "main", "path": f".github/workflows/{member.WORKFLOW}",
       "run_attempt": 1, "status": "completed", "conclusion": "success"}
ART = {"name": "cloud-member-test-binaries-" + INPUTS["source_sha"], "id": 92, "workflow_run": {"id": 81},
       "expired": False, "size_in_bytes": 128, "digest": "sha256:" + "e" * 64}


class PrivateMemberBuildTest(unittest.TestCase):
    def test_exact_dispatch_waits_for_placeholder_metadata_without_redispatching(self):
        for placeholder in ({"id": 81}, dict(RUN, display_title=member.WORKFLOW), dict(RUN, run_attempt=0),
                            dict(RUN, head_sha="0" * 40), dict(RUN, path="")):
            with self.subTest(placeholder=placeholder):
                request = Mock(side_effect=[{"workflow_runs": []}, {"workflow_run_id": 81}, placeholder, RUN])
                self.assertEqual(member.dispatch(INPUTS, request, sleep=lambda _: None), (81, BUILDER))
                self.assertEqual([call.args[:2] for call in request.call_args_list[2:]],
                                 [("GET", f"{member.API_ROOT}/runs/81")] * 2)

    def test_existing_title_with_partial_list_record_is_hydrated_without_a_post(self):
        found = {"display_title": RUN["display_title"], "id": 81}
        request = Mock(side_effect=[{"workflow_runs": [{"id": 82}, found]}, RUN])
        self.assertEqual(member.dispatch(INPUTS, request, sleep=lambda _: None), (81, BUILDER))
        self.assertEqual([call.args[0] for call in request.call_args_list], ["GET", "GET"])

    def test_persistent_invalid_metadata_expires_without_accepting_another_run(self):
        for field, wrong in (("id", 82), ("display_title", "other request"), ("event", "push"),
                             ("head_branch", "elsewhere"), ("path", "other.yml"), ("head_sha", ""), ("run_attempt", 0)):
            with self.subTest(field=field):
                elapsed = 0
                def advance(seconds):
                    nonlocal elapsed
                    elapsed += seconds
                def response(method, path, *_):
                    if "?" in path:
                        return {"workflow_runs": []}
                    if method == "POST":
                        return {"workflow_run_id": 81}
                    self.assertEqual(path, f"{member.API_ROOT}/runs/81")
                    return dict(RUN, **{field: wrong})
                request = Mock(side_effect=response)
                with self.assertRaisesRegex(ValueError, field):
                    member.dispatch(INPUTS, request, now=lambda: elapsed, sleep=advance)
                self.assertEqual(elapsed, 180)
                self.assertEqual([call.args[0] for call in request.call_args_list].count("POST"), 1)

    def test_dispatch_returns_exact_id_with_sha_inputs_even_if_visibility_is_delayed(self):
        unseen = member.GitHubAPIError("GET", "run", status=404)
        overloaded = member.GitHubAPIError("GET", "run", status=503)
        request = Mock(side_effect=[{"workflow_runs": []}, {"workflow_run_id": 81}, unseen, overloaded, RUN])
        self.assertEqual(member.dispatch(INPUTS, request, sleep=lambda _: None), (81, BUILDER))
        post = request.call_args_list[1].args
        self.assertEqual(post, ("POST", f"{member.API_ROOT}/workflows/{member.WORKFLOW}/dispatches",
                                {"ref": "main", "return_run_details": True, "inputs": INPUTS}))

    def test_recovers_existing_or_ambiguously_dispatched_run_without_duplicate_mutation(self):
        existing = Mock(return_value={"workflow_runs": [RUN]})
        self.assertEqual(member.dispatch(INPUTS, existing), (81, BUILDER))
        self.assertEqual(existing.call_count, 1)
        transport = member.GitHubAPIError("POST", "dispatches", transport=True)
        lost = Mock(side_effect=[{"workflow_runs": []}, transport,
                                 {"workflow_runs": [dict(RUN, display_title="unrelated")]},
                                 {"workflow_runs": [RUN]}, RUN])
        self.assertEqual(member.dispatch(INPUTS, lost, sleep=lambda _: None), (81, BUILDER))
        self.assertEqual([call.args[0] for call in lost.call_args_list].count("POST"), 1)
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            member.dispatch(INPUTS, Mock(return_value={"workflow_runs": [RUN, dict(RUN, id=82)]}))
        for bad in (0, False, None, "81"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "run ID"):
                member.dispatch(INPUTS, Mock(return_value={"workflow_runs": [dict(RUN, id=bad)]}))

    def test_invalid_pins_and_run_identity_fail_closed(self):
        for key, value in (("source_sha", "main"), ("ci_tools_sha", ""), ("request_id", "123"),
                           ("rust_toolchain", "stable"), ("pr_number", "4\n")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                member.dispatch(dict(INPUTS, **{key: value}), Mock())
        for key, value in (("head_sha", "d" * 40), ("display_title", "another request"),
                           ("head_branch", "other"), ("id", 82), ("event", "push"), ("path", "image.yml")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                member.wait_for_archive(INPUTS, "81", BUILDER, Mock(return_value=dict(RUN, **{key: value})))

    def test_only_successful_exact_run_can_supply_one_live_artifact_with_digest(self):
        for updates in ({"expired": True}, {"workflow_run": {"id": 82}}, {"digest": ""}):
            request = Mock(side_effect=[RUN, {"total_count": 1, "artifacts": [dict(ART, **updates)]}])
            with self.subTest(updates=updates), self.assertRaises(ValueError):
                member.wait_for_archive(INPUTS, "81", BUILDER, request)
        for artifacts in ([], [ART, ART]):
            with self.subTest(n=len(artifacts)), self.assertRaises(ValueError):
                member.wait_for_archive(INPUTS, "81", BUILDER,
                                        Mock(side_effect=[RUN, {"total_count": len(artifacts), "artifacts": artifacts}]))
        with self.assertRaisesRegex(RuntimeError, "failure"):
            member.wait_for_archive(INPUTS, "81", BUILDER, Mock(return_value=dict(RUN, conclusion="failure")))
        request = Mock(side_effect=[dict(RUN, status="queued"), RUN, {"total_count": 1, "artifacts": [ART]}])
        self.assertEqual(member.wait_for_archive(INPUTS, "81", BUILDER, request, sleep=lambda _: None), ART)

    def test_only_members_wait_for_artifacts_and_reuse_dispatch_identity_on_retry(self):
        workflow = Path(__file__).resolve().parents[1] / "workflows/cloud_integration_ci.yaml"
        config = yaml.safe_load(workflow.read_text())
        jobs = config["jobs"]
        inputs = config[True]["workflow_dispatch"]["inputs"]
        self.assertIs(inputs["shared_member_tests"]["default"], False)
        self.assertEqual(inputs["shared_member_tests"]["type"], "boolean")
        dispatch = jobs["request_member_tests"]
        self.assertEqual(set(dispatch["needs"]), {"image_source", "published_images"})
        self.assertIn("github.ref == 'refs/heads/main'", dispatch["if"])
        self.assertIn("inputs.image_workflow_ref == 'main'", dispatch["if"])
        self.assertIn("(vars.CLOUD_SHARED_MEMBER_TESTS == 'true' || "
                      "(github.event_name == 'workflow_dispatch' && inputs.shared_member_tests))", dispatch["if"])
        self.assertIn("request_member_tests", jobs["notify-webhook"]["needs"])
        job = jobs["test"]
        self.assertIn("request_member_tests", job["needs"])
        self.assertNotIn("needs.request_member_tests", job["if"])
        self.assertIn("matrix.member_shard && needs.request_member_tests.result != 'skipped'", job["env"]["CLOUD_MEMBER_PREBUILT"])
        self.assertIn("!matrix.member_shard || matrix.member_shard == '1/4' || needs.request_member_tests.result == 'skipped'",
                      job["env"]["CLOUD_COMPILE_TESTS"])
        toolchain = next(s for s in job["steps"] if s.get("uses", "").startswith("dtolnay/rust-toolchain"))
        self.assertIn("env.CLOUD_MEMBER_PREBUILT == 'true'", toolchain["if"])
        self.assertIn("needs.image_source.outputs.rust_toolchain", toolchain["with"]["toolchain"])
        for step_id in ("cargo_cache", "sccache", "sccache_config"):
            step = next(s for s in job["steps"] if s.get("id") == step_id)
            self.assertEqual(step["if"], "env.CLOUD_COMPILE_TESTS == 'true'")
        download = next(s for s in job["steps"] if "private_member_build.py download" in s.get("run", ""))
        restore = next(s for s in job["steps"] if "cloud_member_binaries.py restore" in s.get("run", ""))
        self.assertEqual(download["if"], "env.CLOUD_MEMBER_PREBUILT == 'true'")
        self.assertEqual(restore["if"], download["if"])
        self.assertEqual(download["env"]["MEMBER_REQUEST_ID"], "${{ needs.request_member_tests.outputs.request_id }}")
        self.assertNotIn("GH_TOKEN", restore.get("env", {}))
        self.assertLess(job["steps"].index(download), job["steps"].index(restore))

    def test_failed_member_request_stops_enabled_shards_before_checkout(self):
        job = yaml.safe_load((Path(__file__).resolve().parents[1] / "workflows/cloud_integration_ci.yaml").read_text())["jobs"]["test"]
        guard = job["steps"][0]
        self.assertEqual(guard["name"], "Require the shared member compiler request")
        self.assertIn("exit 1", guard["run"])
        outputs = dict(run_id="81", builder_sha=BUILDER, request_id="123-2")
        for enabled, result, data, stops in (
            (True, "success", outputs, False), (False, "skipped", {}, False),
            (False, "failure", {}, False), (True, "failure", {}, True),
            *((True, "success", dict(outputs, **{key: ""}), True) for key in outputs),
        ):
            context = {"env": {"CLOUD_MEMBER_PREBUILT": str(enabled).lower()},
                       "needs": {"request_member_tests": {"result": result, "outputs": data}}}
            self.assertEqual(bool(evaluate_expression(guard["if"], context)), stops)


if __name__ == "__main__":
    unittest.main()
