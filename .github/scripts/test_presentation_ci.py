"""Presentation coverage must execute bodies, keep owner graphs, and fail missing fixtures."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import yaml

import presentation_acceptance_runner as acceptance
import presentation_gateway_protocol as protocol
import presentation_test_runner as runner
import cloud_test_binaries as archive
from test_pr_cleanup_workflows import evaluate_expression, event_context


REPO = Path(__file__).resolve().parents[2]
WORKFLOW = yaml.safe_load((REPO / ".github/workflows/cloud_integration_ci.yaml").read_text())


def completed(args, output=""):
    return subprocess.CompletedProcess(args, 0, output, "")


def local_run(args, *, environment=None, capture_output=False, inherit_stderr=False,
              cwd=None, check=False, timeout):
    return subprocess.run(args, cwd=cwd, env=environment, text=True,
                          stdout=subprocess.PIPE if capture_output else None,
                          stderr=None if inherit_stderr else subprocess.PIPE,
                          check=check, timeout=timeout)


class CoverageGuardsTest(unittest.TestCase):
    def test_instruction_revision_source_requires_all_ten_database_redis_contracts(self):
        package = "appflowy-ai"
        original = json.loads(json.dumps(runner.POLICIES[package]))
        update = original["source_updates"][0]
        with tempfile.TemporaryDirectory() as directory:
            owner = Path(directory)
            binaries = [runner.Binary(owner / "libtest", owner)]
            self.assertEqual(runner.policy_for_source(package, binaries), original)
            source = owner / update["when_file"]
            source.parent.mkdir(parents=True)
            source.write_text("// older instruction persistence without revision fencing\n")
            self.assertEqual(runner.policy_for_source(package, binaries), original)

            # A production marker remains present if any regression test is deleted or renamed.
            source.write_text("SELECT nextval('af_user_instructions_revision_seq')\n")
            current = runner.policy_for_source(package, binaries)
            self.assertEqual(len(update["database"]), 10)
            self.assertEqual(len(set(update["database"])), 10)
            self.assertEqual(current["database"], original["database"] + update["database"])
            self.assertEqual(len(current["database"]), 18)
            self.assertEqual(current["external"], original["external"])
            self.assertTrue(all(name.startswith("tool::update_user_instructions::component_tests::")
                                for name in update["database"]))
            for name in update["database"]:
                with self.subTest(missing=name), self.assertRaisesRegex(RuntimeError, name):
                    runner.require_tests("instruction ordering", set(current["database"]) - {name},
                                         len(current["database"]), required=current["database"])
            self.assertEqual(runner.POLICIES[package], original)

    def test_admin_model_probe_belongs_to_the_ollama_runner_on_sources_that_ship_it(self):
        name = "api::models::probe::tests::ollama_chat_with_admin_defaults"
        with tempfile.TemporaryDirectory() as directory:
            owner = Path(directory)
            binaries = [runner.Binary(owner / "appflowy_ai", owner)]
            baseline = runner.policy_for_source("appflowy-ai", binaries)
            self.assertNotIn(name, baseline["external"])
            probe = owner / "src/api/models/probe.rs"
            probe.parent.mkdir(parents=True)
            probe.touch()
            current = runner.policy_for_source("appflowy-ai", binaries)
            self.assertEqual(current["external"], baseline["external"] + [name])
            self.assertEqual(current["database"], baseline["database"])

    def test_production_source_selects_required_followup_contracts_without_mutating_baseline(self):
        with tempfile.TemporaryDirectory() as directory:
            owner = Path(directory)
            binaries = [runner.Binary(owner / "libtest", owner)]
            package = "appflowy-cloud-ai"
            baseline = runner.POLICIES[package]
            original = json.loads(json.dumps(baseline))
            self.assertEqual(runner.policy_for_source(package, binaries), baseline)
            update = baseline["source_updates"][0]
            marker = owner / update["when_file"]
            marker.parent.mkdir(parents=True)
            marker.write_text("// production read authority exists\n")
            current = runner.policy_for_source(package, binaries)
            self.assertEqual(len(current["database"]), 77)
            self.assertTrue(set(update["database"]).issubset(current["database"]))
            self.assertFalse(set(update["remove_database"]) & set(current["database"]))
            self.assertEqual(runner.POLICIES[package], original)
            # The production marker stays present if a regression body disappears.
            with self.assertRaises(RuntimeError):
                runner.require_tests("followup", set(current["database"]) - {update["database"][0]},
                                     len(current["database"]), required=current["database"])

    def test_template_reuse_inventory_requires_the_production_layout_validation_call(self):
        package = "appflowy-cloud-ai"
        original = json.loads(json.dumps(runner.POLICIES[package]))
        name = ("biz::presentation::tests::acceptance::"
                "template_reuse_skips_historical_results_without_layout_bindings")
        with tempfile.TemporaryDirectory() as directory:
            owner = Path(directory)
            binaries = [runner.Binary(owner / "libtest", owner)]
            followup = owner / original["source_updates"][0]["when_file"]
            followup.parent.mkdir(parents=True)
            followup.write_text("// production read authority exists\n")
            legacy = runner.policy_for_source(package, binaries)
            self.assertEqual(len(legacy["database"]), 77)
            self.assertNotIn(name, legacy["database"])

            # This production file predates layout validation, so existence is insufficient.
            source = owner / "src/biz/presentation/reuse.rs"
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text("// historical template jobs could be reused\n")
            self.assertEqual(runner.policy_for_source(package, binaries), legacy)
            source.write_text("validate_generated_template_layouts(&plan, &context.style)?;\n")
            current = runner.policy_for_source(package, binaries)
            self.assertEqual(current["database"], legacy["database"] + [name])
            self.assertEqual(len(current["database"]), 78)
            self.assertEqual(runner.POLICIES[package], original)
            # Keep the production call while removing the body from libtest discovery.
            with self.assertRaisesRegex(RuntimeError, name):
                runner.require_tests("template reuse", set(current["database"]) - {name},
                                     len(current["database"]), required=current["database"])

    def test_retired_map_pointer_source_replaces_the_narrative_contracts(self):
        package = "appflowy-cloud-ai"
        original = json.loads(json.dumps(runner.POLICIES[package]))
        update = original["source_updates"][2]
        with tempfile.TemporaryDirectory() as directory:
            owner = Path(directory)
            binaries = [runner.Binary(owner / "libtest", owner)]
            for earlier in original["source_updates"][:2]:
                source = owner / earlier["when_file"]
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_text(earlier.get("when_contains", "// production read authority") + "\n")

            # This production file predates the retirement, so existence is insufficient: a
            # source that still follows a saved mind map keeps its two narrative contracts.
            service = owner / update["when_file"]
            service.write_text("let narrative = request.narrative.as_ref();\n")
            legacy = runner.policy_for_source(package, binaries)
            self.assertEqual(len(legacy["database"]), 78)
            self.assertTrue(set(update["remove_database"]).issubset(legacy["database"]))
            self.assertFalse(set(update["database"]) & set(legacy["database"]))

            service.write_text("let legacy_narrative = request.narrative.take();\n")
            current = runner.policy_for_source(package, binaries)
            self.assertEqual(len(update["remove_database"]), 2)
            self.assertEqual(len(set(update["database"])), 16)
            self.assertEqual(len(current["database"]), 92)
            self.assertEqual(len(set(current["database"])), 92)
            self.assertFalse(set(update["remove_database"]) & set(current["database"]))
            self.assertTrue(set(update["database"]).issubset(current["database"]))
            self.assertEqual(runner.POLICIES[package], original)
            # Each replacement stays required while the production statement is present.
            for name in update["database"]:
                with self.subTest(missing=name), self.assertRaisesRegex(RuntimeError, name):
                    runner.require_tests("retired map pointer", set(current["database"]) - {name},
                                         len(current["database"]), required=current["database"])

    def test_private_package_can_add_required_database_tests_only(self):
        package = "appflowy-cloud-ai"
        with tempfile.TemporaryDirectory() as directory:
            owner = Path(directory)
            binaries = [runner.Binary(owner / "libtest", owner)]
            baseline = runner.policy_for_source(package, binaries)
            inventory = owner / "ci/presentation_database_tests.txt"
            inventory.parent.mkdir()
            name = "suite::fixture::extra"
            inventory.write_text(name + "\n")
            policy = runner.policy_for_source(package, binaries)
            self.assertEqual(policy, {**baseline, "database": [*baseline["database"], name]})
            for invalid in ("", "--ignored", "a::b\na::b", baseline["database"][0]):
                inventory.write_text(invalid)
                with self.subTest(invalid=invalid), self.assertRaisesRegex(RuntimeError, "inventory"):
                    runner.policy_for_source(package, binaries)

    def test_content_markers_reject_package_binaries_from_inconsistent_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            binaries = []
            for index, content in enumerate(("// legacy reuse\n",
                                             "validate_generated_template_layouts(&plan, &style)?;\n")):
                owner = Path(directory) / str(index)
                source = owner / "src/biz/presentation/reuse.rs"
                source.parent.mkdir(parents=True)
                source.write_text(content)
                binaries.append(runner.Binary(owner / "libtest", owner))
            with self.assertRaisesRegex(RuntimeError, "Inconsistent source inventory"):
                runner.policy_for_source("appflowy-cloud-ai", binaries)

    def test_discovery_requires_counts_and_each_required_name(self):
        for selected, minimum, required in [(set(), 1, ()), ({"a"}, 2, ()), ({"a"}, 1, ("b",))]:
            with self.subTest(selected=selected), self.assertRaises(RuntimeError):
                runner.require_tests("fixture", selected, minimum, required=required)
        runner.require_tests("fixture", {"a", "b"}, 2, required=["a"])

    def test_execution_cannot_pass_zero_or_ignored_tests(self):
        for output in ("", "test result: ok. 0 passed; 0 failed; 1 ignored;",
                       "test result: ok. 0 passed; 0 failed; 0 ignored;",
                       "test result: ok. 1 passed; 1 failed; 0 ignored;"):
            with self.subTest(output=output), self.assertRaises(RuntimeError):
                runner.require_passed(output, 1)
        runner.require_passed("test result: ok. 1 passed; 0 failed; 0 ignored;", 1)

    def exercise(self, *, missing=(), extra=(), zero_execution=False, crash=False):
        policy = {"ordinary_minimum": 1, "database": ["db"], "media": ["media"],
                  "acceptance": ["native", "gateway"], "external": ["provider"]}
        ignored = (set(policy["database"] + policy["media"] + policy["acceptance"] + policy["external"])
                   - set(missing)) | set(extra)
        executions = []

        def run(args, **kwargs):
            if "--list" in args:
                if "--exact" in args:
                    names = {args[1]} & ignored
                elif "--ignored" in args:
                    names = ignored
                elif "--skip" in args:
                    names = {"unit"}
                else:
                    names = ignored | {"unit"}
                return completed(args, "\n".join(name + ": test" for name in sorted(names)))
            executions.append(args)
            if crash:
                raise subprocess.CalledProcessError(42, args)
            return completed(args, f"test result: ok. {int(not zero_execution)} passed; 0 failed; 0 ignored;")

        with patch.dict(runner.POLICIES, fixture=policy):
            runner.run_contracts("fixture", [runner.Binary(Path("/libtest"), Path("/owner"))], run, {})
        return executions

    def test_only_explicit_database_and_provisioned_media_ignored_tests_execute(self):
        commands = self.exercise()
        self.assertEqual(len(commands), 3)
        ignored = [cmd for cmd in commands if "--ignored" in cmd]
        self.assertEqual({cmd[1] for cmd in ignored}, {"db", "media"})
        self.assertTrue(all("--exact" in cmd and "--test-threads=1" in cmd for cmd in ignored))

    def test_missing_and_new_unclassified_ignored_tests_fail_before_execution(self):
        for options in ({"missing": ["db"]}, {"missing": ["native"]}, {"extra": ["new_special"]}):
            with self.subTest(options=options), self.assertRaises(RuntimeError):
                self.exercise(**options)

    def test_empty_execution_and_test_process_failure_propagate(self):
        with self.assertRaises(RuntimeError):
            self.exercise(zero_execution=True)
        with self.assertRaises(subprocess.CalledProcessError):
            self.exercise(crash=True)

    def test_database_is_explicit_loopback_owned_fixture_with_all_three_dsns(self):
        dsn = "postgres://postgres:password@127.0.0.1:5432/presentation_ci"
        valid = dict(DATABASE_URL=dsn, TEST_DATABASE_URL=dsn,
                     APPFLOWY_PRESENTATION_TEST_DATABASE_URL=dsn,
                     APPFLOWY_PRESENTATION_CI_OWNED_POSTGRES="1")
        runner.check_database(valid, lambda *args, **kwargs: completed(args, "t\n"))
        for change in ({"DATABASE_URL": dsn.replace("127.0.0.1", "production")},
                       {"APPFLOWY_PRESENTATION_CI_OWNED_POSTGRES": "0"},
                       {"TEST_DATABASE_URL": ""}, {"DATABASE_URL": dsn.replace("presentation_ci", "postgres")}):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                runner.check_database({**valid, **change}, lambda *a, **k: self.fail("must reject before psql"))

    def test_missing_media_tools_fail_and_installed_paths_are_passed_explicitly(self):
        with patch.object(runner.shutil, "which", return_value=None), self.assertRaises(RuntimeError):
            runner.configure_media({}, lambda *a, **k: self.fail("cannot run a missing tool"))
        environment, calls = {}, []
        with patch.object(runner.shutil, "which", side_effect=lambda name: "/usr/bin/" + name):
            runner.configure_media(environment, lambda args, **k: calls.append(args))
        self.assertEqual(len(calls), 3)
        self.assertEqual(environment["APPFLOWY_PRESENTATION_TEST_FFPROBE"], "/usr/bin/ffprobe")


class ArchiveOwnershipTest(unittest.TestCase):
    def test_generic_archive_execution_excludes_acceptance_and_explicit_run_requires_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "target").mkdir()
            manifest = {"features": [], "env": {}, "library_paths": [], "tests": [
                {"name": "main", "path": "target/main", "kind": ["test"]},
                {"name": "presentation_acceptance", "path": "target/acceptance", "kind": ["test"]},
            ]}
            (root / archive.MANIFEST).write_text(json.dumps(manifest))
            with patch.object(archive.Path, "cwd", return_value=root), \
                    patch.object(archive, "validate_manifest"), \
                    patch.object(archive.subprocess, "run", return_value=completed([])) as run:
                self.assertEqual(archive.run(["test", "--locked", "--", "--test-threads=1"]), 0)
                self.assertEqual(run.call_count, 1)
                self.assertEqual(run.call_args.args[0][0], str(root / "target/main"))
                run.reset_mock()
                with self.assertRaisesRegex(ValueError, "owned fixture runner"):
                    archive.run(["test", "--test", "presentation_acceptance"])
                run.assert_not_called()
                self.assertEqual(archive.run(["test", "--test", "presentation_acceptance", "--", "--ignored"]), 0)
                self.assertEqual(run.call_args.args[0][0], str(root / "target/acceptance"))


@unittest.skipUnless(shutil.which("cargo") and shutil.which("cc"), "requires Rust and a C compiler")
class RealPackageArtifactsTest(unittest.TestCase):
    def test_real_cargo_all_targets_cwd_default_features_and_ignored_execution(self):
        with tempfile.TemporaryDirectory(prefix="presentation-package-") as directory:
            source = Path(directory).resolve()
            files = {
                "Cargo.toml": '''[workspace]
members = ["owner"]
resolver = "2"
[profile.ci]
inherits = "dev"
debug = 0
''',
                "owner/Cargo.toml": '''[package]
name = "fixture"
version = "0.1.0"
edition = "2021"
[features]
default = ["contract"]
contract = []
self-host-af = []
''',
                "owner/src/lib.rs": '''#[test]
fn ordinary() { assert!(cfg!(feature = "contract")); assert!(!cfg!(feature = "self-host-af")); }
#[test]
#[ignore]
fn owned_database_contract() { std::fs::write("ignored-body-ran", "yes").unwrap(); }
''',
                "owner/tests/contract.rs": '''#[test]
fn relative_fixture() { assert_eq!(std::fs::read_to_string("relative-fixture").unwrap(), "owned"); }
''',
                "owner/relative-fixture": "owned",
            }
            for name, content in files.items():
                path = source / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)
            environment = {**os.environ, "RUSTC_WRAPPER": "", "CARGO_TARGET_DIR": str(source / "target")}
            local_run(["cargo", "generate-lockfile", "--offline"], cwd=source,
                      environment=environment, check=True, timeout=60)

            def run(args, **kwargs):
                kwargs.setdefault("environment", environment)
                return local_run(args, **kwargs)

            binaries = runner.build_artifacts(source, "fixture", "ci", run)
            self.assertEqual(len(binaries), 2, "library and Cargo integration target must both run")
            self.assertTrue(all(binary.cwd == source / "owner" for binary in binaries))
            policy = {"ordinary_minimum": 2, "database": ["owned_database_contract"],
                      "media": [], "acceptance": [], "external": []}
            with patch.dict(runner.POLICIES, fixture=policy):
                runner.run_contracts("fixture", binaries, run, environment)
            self.assertEqual((source / "owner/ignored-body-ran").read_text(), "yes")


class AcceptanceTest(unittest.TestCase):

    def test_published_services_keep_the_exact_cloud_inventory_and_skip_the_service_build(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            (source / "script").mkdir()
            (source / "script/presentation_service_images.py").touch()
            lock = source / "images.json"
            lock.write_text('{"services": {}}')
            def build(_source, package, *_args, **_kwargs):
                self.assertIn(package, ("appflowy-cloud", "appflowy-cloud-ai"))
                return [runner.Binary(Path("/" + package), source)]
            for marker, count in ((True, 4), (False, 4), (True, 3)):
                def run(args, **_kwargs):
                    if "--list" in args:
                        cases = acceptance.ROOT_TESTS if args[0] == "/appflowy-cloud" else (
                            *acceptance.NATIVE_TESTS, acceptance.CLOUD_BRIDGE)
                        return completed(args, "\n".join(case + ": test" for case in cases))
                    if "--published-services" in args:
                        self.assertNotIn("--service-root", args)
                        self.assertIn("--cloud-ai-test-binary", args)
                        return completed(args, f"test result: ok. {count} passed; 0 failed; 0 ignored;\n"
                                         + (acceptance.PUBLISHED_MARKER if marker else ""))
                    self.assertEqual(args[0], "/appflowy-cloud-ai")
                    return completed(args, "test result: ok. 1 passed; 0 failed; 0 ignored;")
                with self.subTest(marker=marker, count=count), patch.object(acceptance, "build_artifacts", side_effect=build), \
                        patch.object(acceptance, "check_database"), \
                        patch.dict(os.environ, PUBLISHED_IMAGE_LOCK=str(lock)):
                    if marker and count == 4:
                        acceptance.run_acceptance(source, None, "ci", run)
                    else:
                        with self.assertRaises(RuntimeError):
                            acceptance.run_acceptance(source, None, "ci", run)
    @unittest.skipUnless(shutil.which("cargo") and shutil.which("cc"), "requires Rust and a C compiler")
    def test_gateway_build_uses_its_own_binary_target_and_both_bridge_protocols(self):
        with tempfile.TemporaryDirectory(prefix="presentation-service-profile-") as directory:
            service = Path(directory).resolve()
            gateway = service / "appflowy-cloud-gateway"
            (gateway / "src").mkdir(parents=True)
            (service / "Cargo.toml").write_text(
                '[workspace]\nmembers = ["appflowy-cloud-gateway"]\nresolver = "2"\n')
            (gateway / "Cargo.toml").write_text(
                '[package]\nname = "appflowy-cloud-gateway"\nversion = "0.1.0"\nedition = "2021"\n')
            # Match Service: its public library has no API router; the bridge belongs to main.rs.
            (gateway / "src/lib.rs").write_text('pub fn library_without_http_router() {}\n')
            (gateway / "src/main.rs").write_text("""fn main() {}
mod api { mod ai_usage_tests { mod bridge {
#[test]
#[ignore]
fn presentation_gateway_contract_bridge() {
    std::fs::write("gateway-bridge-ran", "yes").unwrap();
}
}}}
""")
            environment = {**os.environ, "RUSTC_WRAPPER": "", "CARGO_NET_OFFLINE": "true",
                           "CARGO_TARGET_DIR": str(service / "target")}
            local_run(["cargo", "generate-lockfile", "--offline"], cwd=service,
                      environment=environment, check=True, timeout=60)
            source = service / "cloud"
            script = source / "script/test_presentation_gateway_contract.py"
            script.parent.mkdir(parents=True)
            for mode in (protocol.LEGACY, protocol.INGRESS):
                with self.subTest(mode=mode.service_sha):
                    script.write_text("PRESENTATION_CLOUD_BRIDGE_ADDRESS" if mode == protocol.INGRESS
                                      else "legacy signed-accounting bridge")
                    profiles, gateway_binaries = {}, []

                    def run(args, **kwargs):
                        if args[0] == "cargo" or args[0] in [str(b.path) for b in gateway_binaries]:
                            return local_run(args, **{**kwargs, "environment": environment})
                        if "--list" in args:
                            names = (acceptance.ROOT_TESTS if args[0] == "/appflowy-cloud" else
                                     [*acceptance.NATIVE_TESTS, acceptance.CLOUD_BRIDGE])
                            return completed(args, "\n".join(name + ": test" for name in names))
                        fullstack = "test_presentation_acceptance.py" in " ".join(args)
                        if "test_presentation_gateway_contract.py" in " ".join(args):
                            binary = gateway_binaries[0]
                            result = local_run([str(binary.path), acceptance.GATEWAY_BRIDGE,
                                                "--exact", "--ignored"], cwd=binary.cwd,
                                               environment=environment, capture_output=True,
                                               check=True, timeout=30)
                            return completed(args, result.stdout + mode.completion_marker)
                        return completed(args, f"test result: ok. {3 if fullstack else 1} passed; 0 failed; 0 ignored;")

                    def build(source, package, profile, builder, **kwargs):
                        profiles[package] = profile
                        if package == "appflowy-cloud-gateway":
                            gateway_binaries.extend(runner.build_artifacts(source, package, profile,
                                                                          builder, **kwargs))
                            return gateway_binaries
                        return [runner.Binary(Path("/" + package), Path("/owner"))]

                    with patch.object(acceptance, "build_artifacts", side_effect=build), \
                            patch.object(acceptance, "check_database"):
                        acceptance.run_acceptance(source, service, "ci", run)
                    self.assertEqual(profiles, {"appflowy-cloud": "ci", "appflowy-cloud-ai": "ci",
                                                "appflowy-cloud-gateway": "test"})
                    self.assertEqual((gateway / "gateway-bridge-ran").read_text(), "yes")
                    (gateway / "gateway-bridge-ran").unlink()

    def test_missing_service_revision_or_migrations_are_failing_prerequisites(self):
        for revision in (None, "main", "a" * 40):
            with self.subTest(revision=revision), self.assertRaises(RuntimeError):
                acceptance.prerequisites(Path("/absent-cloud"), Path("/absent-service"), revision)

    def test_zero_execution_and_mismatched_protocol_completion_markers_fail(self):
        for mode in (protocol.LEGACY, protocol.INGRESS):
            for failed_phase in ("fullstack", "native", "gateway", "marker", None):
                with self.subTest(mode=mode.service_sha, failed_phase=failed_phase):
                    def run(args, **kwargs):
                        if "--list" in args:
                            names = (acceptance.ROOT_TESTS if args[0] == "/appflowy-cloud" else
                                     [acceptance.GATEWAY_BRIDGE] if args[0] == "/appflowy-cloud-gateway" else
                                     [*acceptance.NATIVE_TESTS, acceptance.CLOUD_BRIDGE])
                            return completed(args, "\n".join(name + ": test" for name in names))
                        fullstack = "test_presentation_acceptance.py" in " ".join(args)
                        phase = "fullstack" if fullstack else "native" if args[0] == "/appflowy-cloud-ai" else "gateway"
                        count = 0 if phase == failed_phase else 3 if fullstack else 1
                        other = protocol.INGRESS if mode == protocol.LEGACY else protocol.LEGACY
                        marker = other.completion_marker if failed_phase == "marker" else mode.completion_marker
                        return completed(args, f"test result: ok. {count} passed; 0 failed; 0 ignored;\n{marker}")
                    def build(source, package, *args, **kwargs):
                        return [runner.Binary(Path("/" + package), Path("/owner"))]
                    with patch.object(acceptance, "build_artifacts", side_effect=build), \
                            patch.object(acceptance, "check_database"), \
                            patch.object(acceptance, "gateway_protocol", return_value=mode):
                        if failed_phase:
                            with self.assertRaises(RuntimeError):
                                acceptance.run_acceptance(Path("/cloud"), Path("/service"), "ci", run)
                        else:
                            acceptance.run_acceptance(Path("/cloud"), Path("/service"), "ci", run)

    def test_new_ignored_root_acceptance_case_requires_reviewed_execution(self):
        names = [*acceptance.ROOT_TESTS, "unowned_case"]
        binary = runner.Binary(Path("/root"), Path("/owner"))
        def run(args, **kwargs):
            return completed(args, "\n".join(name + ": test" for name in names))
        with self.assertRaises(RuntimeError):
            acceptance.exact_ignored(binary, acceptance.ROOT_TESTS, run, {}, complete=True)

    def test_new_ordinary_root_acceptance_case_also_requires_an_owner_selection(self):
        def run(args, **kwargs):
            names = [*acceptance.ROOT_TESTS, *([] if "--ignored" in args else ["new_ordinary"])]
            return completed(args, "\n".join(name + ": test" for name in names))
        binary = runner.Binary(Path("/root"), Path("/owner"))
        with self.assertRaises(RuntimeError):
            acceptance.exact_ignored(binary, acceptance.ROOT_TESTS, run, {}, complete=True)

    def test_service_checkout_must_match_pinned_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("script/test_presentation_acceptance.py", "script/test_presentation_gateway_contract.py",
                         "appflowy-cloud-gateway/Cargo.toml", "appflowy-cloud-billing/migrations/placeholder",
                         "appflowy-cloud-gateway/migrations/placeholder"):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            with patch.object(acceptance.subprocess, "check_output", return_value="b" * 40):
                with self.assertRaises(RuntimeError):
                    acceptance.prerequisites(root, root, "a" * 40)
            with patch.object(acceptance.subprocess, "check_output", return_value="a" * 40):
                acceptance.prerequisites(root, root, "a" * 40)


class PresentationWorkflowTest(unittest.TestCase):
    def test_prerequisites_configure_bounded_runner_downloads_before_using_apt(self):
        for name in ("presentation-contracts", "presentation-acceptance"):
            with self.subTest(job=name):
                steps = WORKFLOW["jobs"][name]["steps"]
                tools = next(step for step in steps if step.get("name") == "Checkout pinned CI tools")
                install = next(step for step in steps if step.get("name") == "Install presentation test prerequisites")
                self.assertEqual(tools["with"]["ref"], "${{ job.workflow_sha }}")
                self.assertLess(steps.index(tools), steps.index(install))
                script = tools["with"]["path"] + '/.github/scripts/configure_flutter_apt.py" --network-only'
                self.assertLess(install["run"].index(script), install["run"].index("apt-get update"))
                self.assertLess(install["run"].index("apt-get update"), install["run"].index("apt-get install"))
                self.assertIn("apt-get install -o DPkg::Lock::Timeout=180 -y", install["run"])
                self.assertGreater(install["timeout-minutes"], 0)
                limit = WORKFLOW["jobs"][name]["timeout-minutes"]
                if name == "presentation-acceptance":
                    self.assertIn("private_contracts == 'true' && 200 || 180", limit)
                    limit = 180
                self.assertLess(install["timeout-minutes"], limit)

    def test_ai_instruction_contracts_have_owned_bounded_redis_and_explicit_loopback_dsn(self):
        job = WORKFLOW["jobs"]["presentation-contracts"]
        redis = job["services"]["redis"]
        hosted = "needs.verify_test_module_coverage.outputs.private_packages != 'true'"
        self.assertEqual(redis["image"],
                         "${{ " + hosted + " && matrix.package == 'appflowy-ai' && 'redis:7-alpine' || '' }}")
        self.assertEqual(redis["ports"], ["6379/tcp"])
        for option in ("--memory 256m", "--memory-swap 256m", '--health-cmd "redis-cli ping"',
                       "--health-interval 2s", "--health-timeout 2s", "--health-retries 20"):
            self.assertIn(option, redis["options"])
        # GitHub exposes service ports to steps, not to the job-level env context.
        self.assertEqual(job["env"]["TEST_REDIS_URL"], "")
        steps = job["steps"]
        setup = next(i for i, step in enumerate(steps)
                     if step.get("name") == "Configure the owned AI instruction Redis fixture")
        execute = next(i for i, step in enumerate(steps)
                       if step.get("name") == "Run ordinary and explicitly owned ignored package contracts")
        self.assertLess(setup, execute)
        self.assertEqual(steps[setup]["if"], hosted + " && matrix.package == 'appflowy-ai'")
        self.assertEqual(steps[setup]["env"]["TEST_REDIS_URL"],
                         "${{ format('redis://127.0.0.1:{0}', job.services.redis.ports['6379']) }}")
        self.assertIn('redis-cli -u "$TEST_REDIS_URL" CONFIG SET maxmemory 134217728 '
                      'maxmemory-policy noeviction', steps[setup]["run"])
        self.assertIn('test "$(redis-cli -u "$TEST_REDIS_URL" PING)" = PONG', steps[setup]["run"])
        export = 'printf \'TEST_REDIS_URL=%s\\n\' "$TEST_REDIS_URL" >> "$GITHUB_ENV"'
        self.assertIn(export, steps[setup]["run"])
        self.assertLess(steps[setup]["run"].index("PING"), steps[setup]["run"].index(export))

    def test_four_packages_have_independent_default_feature_builds_and_owned_database(self):
        job = WORKFLOW["jobs"]["presentation-contracts"]
        self.assertEqual(set(job["needs"]), {"image_source", "verify_test_module_coverage"})
        self.assertIn("needs.verify_test_module_coverage.outputs.presentation_available == 'true'", job["if"])
        context = event_context(WORKFLOW)
        context["needs"] = {"verify_test_module_coverage": {"outputs": {"private_packages": "false"}}}
        packages = evaluate_expression(job["strategy"]["matrix"]["package"].strip()[3:-2], context)
        self.assertCountEqual(packages, runner.POLICIES)
        self.assertFalse(job["strategy"]["fail-fast"])
        self.assertIn("presentation-contracts", WORKFLOW["jobs"]["results"]["needs"])
        self.assertEqual(job["services"]["postgres"]["ports"], ["5432:5432"])
        self.assertEqual(job["services"]["postgres"]["env"]["POSTGRES_DB"], "presentation_ci")
        self.assertIn("pg_isready -h 127.0.0.1 -U postgres -d presentation_ci",
                      job["services"]["postgres"]["options"])
        self.assertEqual(job["env"]["DATABASE_URL"], job["env"]["TEST_DATABASE_URL"])
        checkout = next(step for step in job["steps"] if step.get("name") == "Checkout exact Cloud source")
        self.assertEqual(checkout["with"]["ref"], "${{ needs.image_source.outputs.sha }}")
        cache = next(step for step in WORKFLOW["jobs"]["test"]["steps"]
                     if step.get("id") == "cargo_cache")
        self.assertIs(cache["with"]["cache-targets"], False)

    def test_standalone_loop_routes_presentation_to_the_required_owner(self):
        job = WORKFLOW["jobs"]["test"]
        step = next(s for s in job["steps"] if s.get("name") == "Run Tests")
        script = step["run"].replace("${{ matrix.test_service }}", "standalone").replace("${{ matrix.test_modules }}", "")
        metadata = {"packages": [{"name": "appflowy-cloud", "targets": [
            {"name": "ordinary", "kind": ["test"]},
            {"name": "presentation_acceptance", "kind": ["test"]}]}]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake = root / "cargo"
            fake.write_text("#!/usr/bin/env python3\nimport json,os,sys\n"
                            f"metadata={metadata!r}\n"
                            "if sys.argv[1]=='metadata': print(json.dumps(metadata))\n"
                            "else:\n with open(os.environ['CALLS'],'a') as f: f.write(json.dumps(sys.argv[1:])+'\\n')\n")
            fake.chmod(0o755)
            result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", script], cwd=root,
                                    env={**os.environ, "PATH": str(root) + ":" + os.environ["PATH"],
                                         "TEST_TARGETS": "*", "CLOUD_RUN_ROOT": "false", "CALLS": str(root / "calls")},
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            commands = (root / "calls").read_text()
            self.assertIn('"ordinary"', commands)
            self.assertNotIn('"presentation_acceptance"', commands)

    def test_acceptance_is_required_and_unconfigured_service_cannot_skip_green(self):
        job = WORKFLOW["jobs"]["presentation-acceptance"]
        self.assertEqual(job["env"]["OWNED_TEST_TARGETS"], "presentation_acceptance")
        self.assertEqual(job["env"]["PRESENTATION_SERVICE_REPOSITORY"],
                         "${{ vars.PRESENTATION_SERVICE_REPOSITORY || 'AppFlowy-IO/AppFlowy-Cloud-Service' }}")
        self.assertEqual(job["env"]["PRESENTATION_SERVICE_SHA"], "${{ vars.PRESENTATION_SERVICE_SHA }}")
        steps = job["steps"]
        resolve = next(i for i, step in enumerate(steps)
                       if step.get("name") == "Resolve the Service revision for this Cloud bridge protocol")
        cloud = next(i for i, step in enumerate(steps) if step.get("name") == "Checkout exact Cloud source")
        tools = next(i for i, step in enumerate(steps) if step.get("name") == "Checkout pinned CI tools")
        service = next(i for i, step in enumerate(steps) if step.get("name") == "Checkout pinned Billing and Gateway source")
        self.assertLess(max(cloud, tools), resolve)
        self.assertLess(resolve, service)
        self.assertIn('presentation_gateway_protocol.py', steps[resolve]["run"])
        self.assertIn('--github-env "$GITHUB_ENV"', steps[resolve]["run"])
        self.assertEqual(steps[service]["with"]["ref"], "${{ env.PRESENTATION_SERVICE_SHA }}")
        cache = next(step for step in job["steps"] if step.get("uses") == "Swatinem/rust-cache@v2")
        self.assertEqual(cache["with"]["key"], "presentation-acceptance-ci-${{ env.PRESENTATION_SERVICE_SHA }}")
        self.assertIn("presentation-acceptance", WORKFLOW["jobs"]["results"]["needs"])
        script = job["steps"][0]["run"]
        env = {**os.environ, "PRESENTATION_SERVICE_REPOSITORY": "", "PRESENTATION_SERVICE_SHA": ""}
        result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", script],
                                env=env, text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("::error::", result.stdout)
        env.update(PRESENTATION_SERVICE_REPOSITORY="owner/service", PRESENTATION_SERVICE_SHA="a" * 40)
        result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", script],
                                env=env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_partial_capability_fails_and_only_true_prefeature_sources_are_exempt(self):
        script = next(s for s in WORKFLOW["jobs"]["verify_test_module_coverage"]["steps"]
                      if s.get("id") == "presentation")["run"]
        files = ("libs/appflowy-presentation/Cargo.toml", "tests/presentation_acceptance.rs",
                 "script/test_presentation_acceptance.py", "script/test_presentation_gateway_contract.py")
        for count in (0, 1, 3, 4):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                for name in files[:count]:
                    path = root / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.touch()
                output = root / "output"
                output.touch()
                result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", script], cwd=root,
                                        env={**os.environ, "GITHUB_OUTPUT": str(output)},
                                        text=True, capture_output=True)
                self.assertEqual(result.returncode == 0, count in (0, 4), result.stdout + result.stderr)
                if count in (0, 4):
                    self.assertEqual(output.read_text().strip(), f"enabled={str(count == 4).lower()}")

    def test_inventory_retains_database_coverage_and_explicit_special_cases(self):
        self.assertGreaterEqual(sum(len(policy["database"]) for policy in runner.POLICIES.values()), 100)
        self.assertEqual(len(runner.POLICIES["appflowy-cloud-ai"]["media"]), 2)
        for policy in runner.POLICIES.values():
            names = sum((policy[key] for key in ("database", "media", "acceptance", "external")), [])
            self.assertEqual(len(names), len(set(names)))


if __name__ == "__main__":
    unittest.main()
