from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import yaml

import native_contract_plan as plan
import published_cloud_images as images
import private_image_lock as private_lock


class NativeContractPlanTests(unittest.TestCase):
    def test_selection_and_unknown_changes(self):
        root = Path.cwd()
        permission = "script/permission_model_test_runner.py"
        presentation = "tests/presentation_acceptance.rs"
        self.assertEqual(plan.select(["doc/context/ci/README.md"], root), set())
        self.assertEqual(plan.select([permission, presentation], root), {"permission", "presentation"})
        self.assertEqual(plan.select([permission, "Cargo.lock"], root), plan.ALL)
        self.assertEqual(plan.select(["doc/context/ci/config.json"], root), plan.ALL)
        self.assertEqual(plan.select([], root), plan.ALL)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            lock = root / "Cargo.lock"
            lock.write_text('[[package]]\nname="appflowy-ai"\n')
            path = ["services/appflowy-ai/src/image/open_ai_image.rs"]
            self.assertEqual(plan.select(path, root), {"presentation"})
            with lock.open("a") as output:
                output.write('[[package]]\nname="consumer"\ndependencies=["appflowy-ai 1.0.0"]\n')
            self.assertEqual(plan.select(path, root), plan.ALL)

    def test_immutable_diff_handles_races_renames_and_truncation(self):
        sha, base = "1" * 40, "2" * 40
        def diff(files, head=sha):
            request = Mock(side_effect=[{"head": {"sha": head}, "base": {"sha": base}},
                                        {"files": files}])
            value = plan.changed_paths(request, sha, "123")
            if head == sha:
                self.assertIn(f"compare/{base}...{sha}", request.call_args.args[0])
            return value
        renamed = {"status": "renamed", "filename": "doc/context/x.md", "previous_filename": "src/lib.rs"}
        self.assertEqual(diff([renamed]), ["doc/context/x.md", "src/lib.rs"])
        self.assertIsNone(diff([renamed], "3" * 40))
        self.assertIsNone(diff([renamed] * 300))
        self.assertIsNone(diff([]))

    def test_manual_runs_legacy_refs_and_unavailable_diffs_keep_all_work(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "outputs"
            env = {"GITHUB_OUTPUT": str(path), "AVAILABLE_PHASES": '["cache","permission"]',
                   "GITHUB_EVENT_NAME": "pull_request", "SOURCE_EVENT": "pr_sync",
                   "SOURCE_PR": "123", "SOURCE_SHA": "1" * 40}
            for event, phases, expected in (("workflow_dispatch", env["AVAILABLE_PHASES"], True),
                                            ("pull_request", '["all"]', False),
                                            ("pull_request", env["AVAILABLE_PHASES"], True)):
                with self.subTest(event=event, phases=phases), patch.dict(os.environ, dict(
                        env, GITHUB_EVENT_NAME=event, AVAILABLE_PHASES=phases)), \
                        patch.object(plan, "changed_paths", side_effect=OSError):
                    path.write_text("")
                    plan.main()
                    outputs = dict(line.split("=", 1) for line in path.read_text().splitlines())
                    self.assertEqual(json.loads(outputs["phases"]), json.loads(phases))
                    self.assertEqual(json.loads(outputs["matrix"]),
                                     [{"phase": phase, "slot": i % 2} for i, phase in enumerate(json.loads(phases))])
                    self.assertEqual(outputs["share"], str(expected).lower())
                    self.assertEqual(outputs["presentation"], "true")

    def run_plan(self, phases, shards=None, paths=None):
        """Plan a PR whose diff is `paths`, or unavailable when None."""
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "outputs"
            output.write_text("")
            env = {"GITHUB_OUTPUT": str(output), "AVAILABLE_PHASES": phases,
                   "GITHUB_EVENT_NAME": "pull_request", "SOURCE_EVENT": "pr_sync",
                   "SOURCE_PR": "123", "SOURCE_SHA": "1" * 40}
            diff = {"side_effect": OSError} if paths is None else {"return_value": paths}
            with patch.dict(os.environ, env), patch.object(plan, "changed_paths", **diff), \
                    redirect_stdout(io.StringIO()):
                os.environ.pop("PERMISSION_SHARDS", None)
                if shards is not None:
                    os.environ["PERMISSION_SHARDS"] = shards
                plan.main()
            return dict(line.split("=", 1) for line in output.read_text().splitlines())

    def test_sharded_permission_phase_runs_one_job_per_shard_with_the_same_selection(self):
        shards = [{"phase": "permission", "shard": f"{index}/4"} for index in range(1, 5)]
        for paths, cache, phases, entries, share in (
                (None, "true", ["cache", "permission"], [{"phase": "cache"}, *shards], "true"),
                (["script/permission_model_test_runner.py"], "true", ["permission"], shards, "false"),
                (["script/test_durable_recovery_services.py"], "true", ["cache"],
                 [{"phase": "cache"}], "false"),
                (["doc/context/ci/README.md"], "false", ["all"], [{"phase": "all"}], "false")):
            with self.subTest(paths=paths):
                outputs = self.run_plan('["cache","permission"]', "4", paths)
                self.assertEqual(outputs["cache"], cache)
                self.assertEqual(json.loads(outputs["phases"]), phases)
                self.assertEqual(json.loads(outputs["matrix"]),
                                 [dict(item, slot=i % 2) for i, item in enumerate(entries)])
                self.assertEqual(outputs["share"], share)
        outputs = self.run_plan('["cache","permission"]', "8")
        self.assertEqual([entry.get("shard") for entry in json.loads(outputs["matrix"])],
                         [None, *(f"{index}/8" for index in range(1, 9))])

    def test_sources_without_shards_keep_one_job_per_phase(self):
        for shards in (None, "", "0"):
            with self.subTest(shards=shards):
                outputs = self.run_plan('["cache","permission"]', shards)
                self.assertEqual(json.loads(outputs["matrix"]),
                                 [{"phase": "cache", "slot": 0}, {"phase": "permission", "slot": 1}])
                self.assertEqual(outputs["share"], "true")
                outputs = self.run_plan('["all"]', shards)
                self.assertEqual(json.loads(outputs["matrix"]), [{"phase": "all", "slot": 0}])
                self.assertEqual(outputs["share"], "false")

    def test_unsupported_shard_counts_fail_the_plan(self):
        for phases, shards in (('["cache","permission"]', "1"), ('["cache","permission"]', "9"),
                               ('["cache","permission"]', "-4"), ('["cache","permission"]', "four"),
                               ('["all"]', "4")):
            with self.subTest(phases=phases, shards=shards), self.assertRaises(ValueError):
                self.run_plan(phases, shards)


class PublishedImageTests(unittest.TestCase):
    def test_only_digest_pinned_registry_references_can_be_pulled(self):
        pinned = "docker.io/appflowyinc/fixture:latest@sha256:" + "c" * 64
        def lock(image, policy="never"):
            return {"services": {"fixture": {"image": image, "pull_policy": policy}}}
        self.assertEqual(images.references(lock(pinned), []), [pinned])
        for unsafe in (lock(pinned.replace("docker.io", "registry.invalid")), lock("fixture:latest"),
                       lock(pinned, "always")):
            with self.assertRaises(ValueError):
                images.references(unsafe, [])
        with self.assertRaises(KeyError):
            images.references(lock(pinned), ["missing"])

    def test_compose_fixtures_cannot_redirect_credentials_or_replace_locked_services(self):
        services = {name: {"image": image} for name, image in {
            "a": "redis", "b": "docker.io/library/postgres:16-alpine", "c": "pgvector/pgvector:pg15",
            "d": "nginx:latest", "locked": "redis", "other": "somebody/redis:latest",
            "redirect": "example.org/postgres:16", "nested": "docker.io/other/redis", "option": "--all",
            "malformed": "redis:tag\nbad", "data": "python:latest --secret", "unknown": "scratch",
        }.items()}
        services["local"] = {"build": ".", "image": "nginx"}
        fixtures = images.compose_fixtures(services, {"locked"})
        self.assertEqual(set(fixtures), {"a", "b", "c", "d"})
        for name, spec in fixtures.items():
            self.assertEqual(spec, dict(services[name], pull_policy="never"))

    def test_preload_uses_one_login_and_keeps_the_original_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp, "lock.json")
            ref = "appflowyinc/fixture@sha256:" + "c" * 64
            original = json.dumps({"services": {"locked": {"image": ref, "pull_policy": "never"}}})
            lock.write_text(original)
            def compose(cmd, **kwargs):
                self.assertNotIn("REGISTRY_TOKEN", os.environ)
                self.assertNotIn("REGISTRY_USER", os.environ)
                self.assertIn("--no-env-resolution", cmd)
                return json.dumps({"services": {"db": {"image": "redis", "environment": {"TEST": "private"}},
                                                "other": {"image": "redis"}, "locked": {"image": "nginx"}}})
            with (patch.dict(os.environ, RUNNER_TEMP=tmp, REGISTRY_TOKEN="token", REGISTRY_USER="example"),
                  patch("sys.argv", ["prepare", "--lock", str(lock), "--compose-fixtures"]),
                  patch.object(subprocess, "check_output", side_effect=compose),
                  patch.object(images, "pull_images") as pull):
                images.main()
                pull.assert_called_once_with([ref, "redis"], "example", "token")
            self.assertEqual(lock.read_text(), original)
            service = {"image": "redis", "pull_policy": "never"}
            self.assertEqual(json.loads(Path(tmp, "hub-fixtures.json").read_text()),
                             {"services": {"db": service, "other": service}})

    def test_standalone_fixture_has_a_fixed_image_and_requires_credentials(self):
        with (patch.dict(os.environ, REGISTRY_USER="example", REGISTRY_TOKEN="token"),
              patch("sys.argv", ["prepare", "--fixture", "redis:7-alpine"]),
              patch.object(images, "pull_images") as pull):
            images.main()
            pull.assert_called_once_with(["redis:7-alpine"], "example", "token")
        with (patch.dict(os.environ, RUNNER_TEMP="unused"), patch.object(subprocess, "run") as run):
            for user, token in (("", "token"), ("example", "")):
                with self.assertRaises(ValueError):
                    images.pull_images(["redis:7-alpine"], user, token)
            run.assert_not_called()

    def test_credentials_logs_and_config_are_isolated_on_success_and_failure(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, RUNNER_TEMP=tmp, REGISTRY_TOKEN="private"):
            for failure in (False, True):
                calls = []
                def run(cmd, **kwargs):
                    calls.append((cmd, kwargs))
                    self.assertNotIn("REGISTRY_TOKEN", kwargs["env"])
                    self.assertIs(kwargs["stdout"], subprocess.DEVNULL)
                    self.assertIs(kwargs["stderr"], subprocess.DEVNULL if "logout" in cmd else subprocess.PIPE)
                    self.assertTrue(Path(cmd[2], "config.json").is_file())
                    return subprocess.CompletedProcess(cmd, int(failure and "pull" in cmd), stderr="denied")
                with patch.object(images.subprocess, "run", side_effect=run):
                    if failure:
                        with self.assertRaises(RuntimeError):
                            images.pull_images(["pinned-image"], "user", "private")
                    else:
                        images.pull_images(["pinned-image"], "user", "private")
                self.assertEqual([c[0][3] for c in calls], ["login","pull","logout"])
                self.assertEqual(calls[0][1]["input"], "private\n")
                self.assertFalse(Path(calls[0][0][2]).exists())

    def test_transient_pull_only_retries_the_failed_image_without_logging_diagnostics(self):
        calls = []
        output = io.StringIO()

        def run(cmd, **kwargs):
            calls.append(cmd[3:])
            fail = "pull" in cmd and cmd[-1] == "fixture-b" and calls.count(cmd[3:]) == 1
            return subprocess.CompletedProcess(cmd, int(fail), stderr="fixture-b?token=secret: unexpected EOF")

        with (tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, RUNNER_TEMP=tmp),
              patch.object(images.subprocess, "run", side_effect=run),
              patch.object(images.time, "sleep") as sleep, redirect_stdout(output)):
            images.pull_images(["fixture-a", "fixture-b"], "user", "secret")
            self.assertFalse(list(Path(tmp).iterdir()))
        self.assertEqual(calls[0][0], "login")
        self.assertCountEqual(calls[1:-1], [["pull", "--quiet", name]
                                            for name in ("fixture-a", "fixture-b", "fixture-b")])
        self.assertEqual(calls[-1], ["logout"])
        sleep.assert_called_once_with(2)
        self.assertIn("Retrying", output.getvalue())
        self.assertNotIn("fixture-b", output.getvalue())
        self.assertNotIn("secret", output.getvalue())

    def test_registry_errors_expose_only_a_category_and_do_not_retry_login_or_permanent_errors(self):
        for operation, diagnostic, reason in [
            ("pull", "denied", "access denied"),
            ("pull", "unexpected status code: 403", "access denied"),
            ("pull", "TooManyRequests", "rate limited"),
            ("pull", "HTTP/1.1 429", "rate limited"),
            ("pull", "no matching manifest", "image unavailable"),
            ("pull", "no space left on device", "insufficient disk space"),
            ("pull", "HTTP/1.1 404", "image unavailable"),
            ("pull", "status code: 400", "request rejected"),
            ("pull", "x509: certificate expired", "image or registry verification failed"),
            ("login", "opaque failure", "unclassified registry failure"),
            ("login", "TLS handshake timeout", "temporary network or registry failure"),
        ]:
            failure = subprocess.CompletedProcess([], 1, stderr=f"{diagnostic} https://example.test/?key=secret")
            with (self.subTest(diagnostic=diagnostic), patch.object(images.subprocess, "run", return_value=failure) as run,
                  patch.object(images.time, "sleep") as sleep):
                with self.assertRaises(images.RegistryError) as caught:
                    images.registry_command(["docker"], [operation, "fixture"], {})
                self.assertEqual(str(caught.exception), f"Docker {operation} failed ({reason})")
                run.assert_called_once()
                sleep.assert_not_called()

    def test_opaque_pulls_get_one_bounded_retry_with_redacted_diagnostics(self):
        for diagnostic in (None, "", "opaque failure example.test:503/some/500?key=private"):
            failure = subprocess.CompletedProcess([], 1, stderr=diagnostic)
            success = subprocess.CompletedProcess([], 0)
            for second in (failure, success):
                output = io.StringIO()
                with (self.subTest(diagnostic=diagnostic, code=second.returncode),
                      patch.object(images.subprocess, "run", side_effect=[failure, second]) as run,
                      patch.object(images.time, "monotonic", side_effect=[0, 0, 110, 112]),
                      patch.object(images.time, "sleep") as sleep, redirect_stdout(output)):
                    if second.returncode:
                        with self.assertRaises(images.RegistryError) as caught:
                            images.registry_command(["docker"], ["pull", "private"], {})
                        self.assertEqual(str(caught.exception), "Docker pull failed (unclassified registry failure)")
                    else:
                        images.registry_command(["docker"], ["pull", "private"], {})
                    self.assertEqual([c.kwargs["timeout"] for c in run.call_args_list], [300, 188])
                    sleep.assert_called_once_with(2)
                    self.assertIn("unclassified registry failure", output.getvalue())
                    self.assertNotIn("private", output.getvalue())
                    self.assertNotIn("example.test", output.getvalue())

    def test_registry_retries_share_one_deadline_and_stop_after_three_attempts(self):
        failure = subprocess.CompletedProcess([], 1, stderr="503 Service Unavailable")
        with (patch.object(images.subprocess, "run", return_value=failure) as run,
              patch.object(images.time, "monotonic", side_effect=[0, 0, 10, 12, 15, 20]),
              patch.object(images.time, "sleep") as sleep, redirect_stdout(io.StringIO()),
              self.assertRaisesRegex(images.RegistryError, "temporary network or registry failure")):
            images.registry_command(["docker"], ["pull", "fixture"], {})
        self.assertEqual([call.kwargs["timeout"] for call in run.call_args_list], [300, 288, 280])
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [2, 5])

        # A different second failure cannot reset the budget established by the first.
        opaque = subprocess.CompletedProcess([], 1, stderr="")
        with (patch.object(images.subprocess, "run", side_effect=[opaque, failure]) as run,
              patch.object(images.time, "sleep") as sleep, redirect_stdout(io.StringIO()),
              self.assertRaisesRegex(images.RegistryError, "temporary network or registry failure")):
            images.registry_command(["docker"], ["pull", "fixture"], {})
        self.assertEqual(run.call_count, 2)
        sleep.assert_called_once_with(2)

        for outcome in (failure, subprocess.TimeoutExpired(["docker", "secret"], 300)):
            with (patch.object(images.subprocess, "run", side_effect=[outcome]) as run,
                  patch.object(images.time, "monotonic", side_effect=[0, 0, 299]),
                  patch.object(images.time, "sleep") as sleep,
                  self.assertRaises(images.RegistryError) as caught):
                images.registry_command(["docker"], ["pull", "fixture"], {})
            self.assertEqual(str(caught.exception), "Docker pull reached its time limit")
            run.assert_called_once()
            sleep.assert_not_called()

    def test_outage_aliases_must_match_the_pinned_repository(self):
        pinned = "docker.io/appflowyinc/example@sha256:" + "b" * 64
        tags = {"billing": {"image": "appflowyinc/example:stable"}}
        self.assertEqual(images.compose_tags(["billing"], [pinned], tags),
                         [(pinned, "appflowyinc/example:stable")])
        for tag in ["another/example:stable", "appflowyinc/example", "appflowyinc/example@sha256:1"]:
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                images.compose_tags(["billing"], [pinned], {"billing": {"image": tag}})

    def test_only_a_correlated_private_artifact_can_be_selected(self):
        sha = "1" * 40
        run = {"id": 42, "display_title": f"CI images 123-1 ({sha}) [PR #2]", "status": "in_progress"}
        artifact = {"name": "private-image-lock-123-1", "expired": False, "workflow_run": {"id": 42}}
        request = Mock(side_effect=[{"private": True}, {"workflow_runs": [run]}, {"artifacts": [artifact]}])
        self.assertEqual(private_lock.locate(sha,"123",2,"2",request=request), (42, artifact["name"]))
        with self.assertRaisesRegex(RuntimeError, "private producer"):
            private_lock.locate(sha,"123",1,"2",request=Mock(return_value={"private":False}))
        request = Mock(side_effect=[{"private":True},{"workflow_runs":[dict(run,status="completed")]},
                                    {"artifacts":[dict(artifact,workflow_run={"id": 99})]}])
        with self.assertRaisesRegex(RuntimeError, "without its dependency manifest"):
            private_lock.locate(sha,"123",1,"2",request=request)

    def test_manifest_survives_delayed_dispatch_and_queued_private_producer(self):
        source = "a" * 40
        elapsed = 0
        discovery = []
        polls = []
        run = {"id": 42, "status": "in_progress", "display_title": f"CI images 123-2 ({source}) [PR #4]"}
        artifact = {"name": "private-image-lock-123-2", "expired": False, "workflow_run": {"id": 42}}

        def request(method, path):
            self.assertEqual(method, "GET")
            if path == f"repos/{private_lock.REPOSITORY}":
                return {"private": True}
            if "/workflows/" in path:
                discovery.append(elapsed)
                return {"workflow_runs": [run] if elapsed >= 12 * 60 else []}
            if path.endswith("/runs/42"):
                return run
            if "/artifacts?" in path:
                return {"artifacts": [artifact] if elapsed >= 45 * 60 else []}
            if "/jobs?" in path:
                return {"jobs": [{"name": "Pin published dependencies for integration tests", "status": "queued"}]}
            self.fail(f"Unexpected endpoint {path}")

        def sleep(seconds):
            nonlocal elapsed
            elapsed += seconds
            polls.append(seconds)
            self.assertLessEqual(elapsed, 46 * 60)

        self.assertEqual(private_lock.locate(source, "123", 2, "4", request=request,
                                             now=lambda: elapsed, sleep=sleep),
                         (42, artifact["name"]))
        self.assertEqual(discovery[-1], 12 * 60)
        self.assertLess(len(polls), 55)
        self.assertEqual(elapsed, 45 * 60)

    def test_manifest_reports_failed_requester_or_publisher_before_deadline(self):
        source = "a" * 40
        run = {"id": 42, "status": "in_progress", "display_title": f"CI images 123-1 ({source})"}
        for name, responses in (
            ("Wait for standard services and Cloud test binaries", [{"workflow_runs": []}]),
            ("Pin published dependencies for integration tests", [{"workflow_runs": [run]}, {"artifacts": []}]),
        ):
            with self.subTest(name=name):
                failure = {"name": "integration / " + name, "status": "completed", "conclusion": "failure"}
                request = Mock(side_effect=[{"private": True}, *responses, {"jobs": [failure]}])
                with self.assertRaisesRegex(RuntimeError, f"{name} concluded failure"):
                    private_lock.locate(source, "123", 1, "", request=request,
                                        sleep=lambda _: self.fail("Failed producer must stop the wait"))

    def test_manifest_stops_when_dispatch_never_arrives(self):
        elapsed = 0

        def sleep(seconds):
            nonlocal elapsed
            elapsed += seconds
            self.assertLessEqual(elapsed, 360 * 60)

        def request(method, path):
            if "/workflows/" in path:
                return {"workflow_runs": []}
            if "/jobs?" in path:
                return {"jobs": []}
            return {"private": True}

        with self.assertRaisesRegex(TimeoutError, "in time"):
            private_lock.locate("a" * 40, "123", 1, "", request=request,
                                now=lambda: elapsed, sleep=sleep)
        jobs = yaml.safe_load((Path(__file__).resolve().parents[1] / "workflows/cloud_integration_ci.yaml").read_text())["jobs"]
        self.assertGreaterEqual(elapsed, 330 * 60)
        self.assertLess(elapsed, jobs["published_images"]["timeout-minutes"] * 60)
        self.assertEqual(jobs["published_images"]["timeout-minutes"], jobs["build_self_hosted"]["timeout-minutes"])

    def test_manifest_is_available_while_private_run_is_still_queued(self):
        sha = "a" * 40
        run = {"id": 42, "display_title": f"CI images 123-1 ({sha})", "status": "queued"}
        artifact = {"name": "private-image-lock-123-1", "expired": False, "workflow_run": {"id": 42}}
        request = Mock(side_effect=[{"private": True}, {"workflow_runs": [run]}, {"artifacts": [artifact]}])
        self.assertEqual(private_lock.locate(sha, "123", 1, "", request=request,
                                             sleep=lambda _: self.fail("The artifact is already published")),
                         (42, artifact["name"]))

    def test_manifest_recovers_transient_reads_and_new_endpoint_visibility(self):
        sha = "a" * 40
        run = {"id": 42, "status": "queued", "display_title": f"CI images 123-1 ({sha})"}
        artifact = {"name": "private-image-lock-123-1", "expired": False, "workflow_run": {"id": 42}}
        invisible = private_lock.GitHubAPIError("GET", "new", status=404)
        server = private_lock.GitHubAPIError("GET", "list", status=503)
        limited = private_lock.GitHubAPIError("GET", "artifacts", status=429, headers={"Retry-After": "70"})
        request = Mock(side_effect=[
            {"private": True}, server, {"workflow_runs": []}, invisible,  # caller attempt jobs
            {"workflow_runs": [run]}, invisible,                        # private artifacts
            invisible,                                                  # private run endpoint
            run, limited, {"artifacts": []}, invisible,                 # private job list
            run, {"artifacts": [artifact]},
        ])
        delays = []
        self.assertEqual(private_lock.locate(sha, "123", 1, "", request=request,
                                             now=lambda: sum(delays), sleep=delays.append),
                         (42, artifact["name"]))
        self.assertIn(2, delays)
        self.assertIn(70, delays)

    def test_manifest_denied_or_persistently_missing_endpoint_fails(self):
        sha = "a" * 40
        def request(_, path):
            if "/attempts/" in path:
                raise private_lock.GitHubAPIError("GET", path, status=404)
            return {"workflow_runs": []} if "/workflows/" in path else {"private": True}

        elapsed = []
        with self.assertRaises(private_lock.GitHubAPIError) as caught:
            private_lock.locate(sha, "123", 1, "", request=request,
                                now=lambda: sum(elapsed), sleep=elapsed.append)
        self.assertEqual(caught.exception.status, 404)
        self.assertEqual(sum(elapsed), 180)
        denied = private_lock.GitHubAPIError("GET", "repository", status=403)
        with self.assertRaises(private_lock.GitHubAPIError):
            private_lock.locate(sha, "123", 1, "", request=Mock(side_effect=denied),
                                sleep=lambda _: self.fail("Denied access must fail promptly"))

    def test_manifest_rate_limit_backoff_cannot_exceed_overall_deadline(self):
        limited = private_lock.GitHubAPIError("GET", "runs", status=429, headers={"Retry-After": "86400"})
        elapsed = []
        request = Mock(side_effect=[{"private": True}, limited])
        with self.assertRaisesRegex(TimeoutError, "in time"):
            private_lock.locate("a" * 40, "123", 1, "", request=request,
                                now=lambda: sum(elapsed), sleep=elapsed.append)
        self.assertEqual(elapsed, [350 * 60])
        self.assertEqual(request.call_count, 2)
