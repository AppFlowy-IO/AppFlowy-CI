"""Exercise public Desktop workflow steps with synthetic inputs and a fake Flutter CLI."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import yaml

from test_pr_cleanup_workflows import CI_REPO, evaluate_expression


ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/desktop_flutter_public.yml"
FLOW = yaml.safe_load(WORKFLOW.read_text())
JOBS = FLOW["jobs"]
STEPS = {s.get("name"): s for job in JOBS.values() for s in job["steps"]}
FULL = "desktop_flutter_test_" + "a" * 64
SMOKE = "desktop_flutter_smoke_" + "b" * 64
SYNTHETIC = "ci/desktop-synthetic"
ORIGIN = "https://ci.example.ts.net"
VALIDATE = "Check the archive digest tag"
PLAN = "Discover Linux tests and Flutter version"
SYNTHETIC_PLAN = "Plan the synthetic smoke test"
DOWNLOAD = "Download and verify the temporary project and native libraries"
FIXTURE = "Generate the synthetic Flutter project"
JOIN = "Join the private Desktop network"
READY = "Wait for private HTTPS"
LEAVE = "Disconnect from the private Desktop network"
START = "Prepare Cloud services"
CLOUD = "Run Cloud integration tests"
SUMMARY = "Summarize failed tests without publishing test output"
CLEANUP = "Clean up Cloud services"
IOS_IMAGES = "Prepare iOS Cloud images"
IOS_CLEANUP = "Clean up iOS Cloud services"
SUITES = ["sidebar", "pdf_export", *(f"case_{i}" for i in range(22))]
CALENDAR = "Run calendar package tests"
UNIT = "Run unit tests"
PDF = "Run the required Linux PDF UI tests"
DESKTOP = "Run the desktop integration tests"
PACKAGES = "Start to download the Linux dependencies"
RESULTS = 'python3 -I -B "$GITHUB_WORKSPACE/.github/scripts/desktop_public_results.py" "$RUNNER_TEMP/'


class PublicDesktopWorkflowTest(unittest.TestCase):
    def test_only_public_digest_tags_can_access_the_temporary_bundle(self):
        self.assertEqual(FLOW[True], {"push": {"branches": [SYNTHETIC],
                                               "tags": ["desktop_flutter_test_*", "desktop_flutter_smoke_*"]}})
        self.assertEqual(FLOW["permissions"], {"contents": "read"})
        self.assertNotRegex(str(FLOW), r"github\.token|Premium|cargo |upload-artifact|download-artifact")
        self.assertEqual(set(JOBS), {"discover", "test", "ios"})
        self.assertEqual({name for name, step in STEPS.items() if "DESKTOP_BUNDLE_ORIGIN" in str(step)},
                         {VALIDATE, JOIN, READY, PLAN, DOWNLOAD})
        for name in (VALIDATE, READY, PLAN):
            self.assertEqual(STEPS[name]["env"], {"DESKTOP_BUNDLE_ORIGIN": "${{ vars.DESKTOP_BUNDLE_ORIGIN }}"})
        self.assertEqual(STEPS[DOWNLOAD]["env"], {
            "DESKTOP_BUNDLE_ORIGIN": "${{ vars.DESKTOP_BUNDLE_ORIGIN }}",
            "CLOUD_TEST_SUITE": "${{ matrix.suite == 'cloud' && matrix.index || "
                                "matrix.suite == 'ios' && matrix.index == 4 && 'ios-4' || '' }}",
            "DESKTOP_TURN": "${{ matrix.turn }}",
        })
        self.assertEqual(str(FLOW).count("CLOUD_TEST_SUITE"), 2)
        self.assertEqual([step["name"] for step in JOBS["discover"]["steps"][2:]],
                         [JOIN, READY, SYNTHETIC_PLAN, PLAN, LEAVE])
        self.assertEqual([step["name"] for step in JOBS["test"]["steps"][2:9]],
                         [JOIN, READY, PACKAGES, DOWNLOAD, LEAVE, FIXTURE, "Install Flutter"])
        self.assertEqual(JOBS["discover"]["outputs"], {
            key: "${{ steps.plan.outputs." + key + " || steps.synthetic.outputs." + key + " }}"
            for key in ("flutter", "matrix", "platform")
        })
        for job_id, job in JOBS.items():
            self.assertEqual(job["permissions"], {"contents": "read", "id-token": "write"})
            if job_id != "ios":
                self.assertEqual(job["runs-on"], "ubuntu-latest")
            validate, checkout = job["steps"][:2]
            for repo, ref, private, deleted, active in (
                (CI_REPO, "refs/tags/" + FULL, False, False, True),
                (CI_REPO, "refs/tags/" + SMOKE, False, False, True),
                (CI_REPO, "refs/tags/" + FULL, False, True, False),
                (CI_REPO, "refs/heads/main", False, False, False),
                (CI_REPO, "refs/heads/" + SYNTHETIC, False, False, True),
                (CI_REPO, "refs/heads/" + SYNTHETIC, False, True, False),
                (CI_REPO, "refs/tags/" + FULL, True, False, False),
                ("other/repo", "refs/tags/" + FULL, False, False, False),
            ):
                tag = ref.startswith("refs/tags/")
                github = {"repository": repo, "ref": ref, "ref_type": "tag" if tag else "branch",
                          "event": {"deleted": deleted, "repository": {"private": private}}}
                active = active and (job_id != "ios" or ref == "refs/tags/" + FULL)
                platform = "ios" if job_id == "ios" else "linux"
                context = {"github": github, "needs": {"discover": {"outputs": {"platform": platform}}}}
                self.assertEqual(evaluate_expression(job["if"], context), active)
                if active:
                    self.assertEqual(evaluate_expression(validate["if"], {"github": github}), tag)
                    for step in job["steps"]:
                        if step.get("name") in (PLAN, DOWNLOAD, SYNTHETIC_PLAN, FIXTURE):
                            self.assertEqual(evaluate_expression(step["if"], {"github": github}),
                                             tag == (step["name"] in (PLAN, DOWNLOAD)))
            self.assertEqual(validate["name"], VALIDATE)
            self.assertEqual(checkout["with"], {"ref": "${{ github.sha }}", "persist-credentials": False})
            for step in job["steps"]:
                if step.get("uses", "").startswith("./"):
                    self.assertEqual(job_id, "ios")
                    self.assertIn(step["uses"], {"./.github/actions/macos-docker", "./.github/actions/desktop-public-ios"})
                elif "uses" in step:
                    self.assertRegex(step["uses"],
                                     r"^(actions/checkout|actions/setup-python|subosito/flutter-action|"
                                     r"tailscale/github-action)@[0-9a-f]{40}$")
        self.assertEqual(STEPS[DOWNLOAD]["working-directory"], ".")
        self.assertEqual(STEPS[DOWNLOAD]["run"], "python3 -I -B .github/scripts/verify_desktop_flutter.py desktop")
        fixture = STEPS[FIXTURE]
        self.assertEqual(fixture["working-directory"], ".")
        self.assertNotIn("env", fixture)
        self.assertIn('python3 -m venv "$RUNNER_TEMP/fixture"', fixture["run"])
        self.assertIn('pip install --no-cache-dir -r .github/scripts/desktop_bundle_requirements.txt', fixture["run"])
        self.assertIn('"$RUNNER_TEMP/fixture/bin/python3" -I -B .github/scripts/desktop_flutter_fixture.py desktop',
                      fixture["run"])
        self.assertEqual(JOBS["test"]["needs"], "discover")
        self.assertFalse(JOBS["test"]["strategy"]["fail-fast"])
        self.assertEqual(JOBS["test"]["strategy"]["matrix"], "${{ fromJSON(needs.discover.outputs.matrix) }}")
        self.assertEqual(STEPS["Install Flutter"]["with"]["flutter-version"], "${{ needs.discover.outputs.flutter }}")
        for cache in ("cache", "pub-cache"):
            self.assertFalse(STEPS["Install Flutter"]["with"][cache])

    def test_one_platform_per_tag_and_stable_names(self):
        github = {"repository": CI_REPO, "ref": "refs/tags/" + FULL, "ref_type": "tag",
                  "event": {"deleted": False, "repository": {"private": False}}}
        for platform, expected in (("linux", ["test"]), ("ios", ["ios"]), ("invalid", []), ("", [])):
            ctx = {"github": github, "needs": {"discover": {"outputs": {"platform": platform}}}}
            self.assertEqual([name for name in ("test", "ios")
                              if evaluate_expression(JOBS[name]["if"], ctx)], expected)
        for job, matrix, name in (
            ("test", {"suite": "unit", "index": 0}, "unit 0"),
            ("test", {"suite": "cloud", "index": "pdf_export"}, "cloud pdf_export"),
            ("test", {"suite": "PDF", "index": "UI"}, "PDF UI"),
            ("test", {"suite": "desktop", "index": 4}, "desktop 4"),
            ("ios", {"suite": "ios", "index": 4}, "Mobile integration tests (runner 4)"),
            ("test", {}, "Linux tests"),
            ("ios", {}, "iOS tests"),
        ):
            self.assertEqual(evaluate_expression(JOBS[job]["name"][3:-2], {"matrix": matrix}), name)

    def test_ios_only_runs_full_delivery_and_only_intel_gets_cloud_access(self):
        ios = JOBS["ios"]
        self.assertEqual(ios["needs"], "discover")
        self.assertEqual(ios["strategy"], {"fail-fast": False,
                                          "matrix": {"suite": ["ios"], "index": [1, 2, 3, 4]}})
        self.assertEqual(ios["env"]["TEST_INDEX"], "${{ matrix.index }}")
        self.assertEqual(ios["defaults"]["run"]["shell"], JOBS["test"]["defaults"]["run"]["shell"])
        steps = ios["steps"]
        self.assertEqual(steps[:4], JOBS["test"]["steps"][:4])
        self.assertTrue(steps[4]["uses"].startswith("actions/setup-python@"))
        self.assertEqual(steps[4]["with"]["python-version"], "3.12")
        self.assertEqual(steps[5:7], JOBS["test"]["steps"][5:7])
        self.assertEqual(steps[7], STEPS["Install Flutter"])
        boot, runtime, images, test, cleanup = steps[8:]
        self.assertEqual(boot, {"name": "Boot iOS simulator", "timeout-minutes": 15,
                                "run": "python3 -I -B .github/scripts/boot_ios_simulator.py"})
        self.assertEqual(runtime["uses"], "./.github/actions/macos-docker")
        self.assertEqual(test["uses"], "./.github/actions/desktop-public-ios")
        self.assertNotIn("if", test)
        self.assertEqual([s.get("name") for s in steps if "secrets" in str(s)], [IOS_IMAGES])
        self.assertEqual(images["env"], STEPS[START]["env"])
        self.assertEqual(cleanup["name"], IOS_CLEANUP)
        for step, stage in ((images, "cloud-start"), (cleanup, "cleanup")):
            self.assertIn("unset GITHUB_ENV", step["run"])
            self.assertTrue(step["run"].startswith('exec >"$RUNNER_TEMP/'))
            self.assertIn('desktop_public_ios.py" ' + stage, step["run"])
        for step in steps:
            self.assertNotIn("continue-on-error", step)

        selector = STEPS[DOWNLOAD]["env"]["CLOUD_TEST_SUITE"][3:-2]
        for index in range(1, 5):
            ctx = {"matrix": {"suite": "ios", "index": index}}
            intel = index == 4
            self.assertEqual(evaluate_expression(ios["runs-on"][3:-2], ctx),
                             "macos-15-intel" if intel else "macos-latest")
            self.assertEqual(evaluate_expression(ios["timeout-minutes"][3:-2], ctx), 210 if intel else 120)
            self.assertEqual(evaluate_expression(runtime["if"], ctx), intel)
            self.assertEqual(evaluate_expression(selector, ctx), "ios-4" if intel else "")
            for tag, transfer, disconnect in ((FULL, "success", "success"), (FULL, "failure", "success"),
                                              (FULL, "success", "skipped"), (FULL, "success", "failure"),
                                              (SMOKE, "success", "success")):
                ctx["github"] = {"ref": "refs/tags/" + tag}
                ctx["steps"] = {"transfer": {"outcome": transfer}, "disconnect": {"outcome": disconnect}}
                self.assertEqual(evaluate_expression(images["if"], ctx),
                                 intel and tag == FULL and transfer == disconnect == "success")
                self.assertEqual(evaluate_expression(cleanup["if"], ctx), intel and transfer == "success")
        self.assertIn("always()", cleanup["if"])

    def test_manual_macos_probe_boots_the_same_simulators_as_the_public_workers(self):
        checks = yaml.safe_load((WORKFLOW.parent / "workflow_checks.yaml").read_text())
        job = checks["jobs"]["macos-transfer-check"]
        self.assertIn("github.event_name == 'workflow_dispatch'", job["if"])
        probe = job["steps"][-1]
        self.assertEqual(probe["run"], STEPS["Boot iOS simulator"]["run"])
        for os_name, index in (("macos-15-intel", "4"), ("macos-latest", "1")):
            self.assertIn(os_name, job["strategy"]["matrix"]["os"])
            self.assertEqual(evaluate_expression(probe["env"]["TEST_INDEX"][3:-2], {"matrix": {"os": os_name}}),
                             index)

    def test_tag_jobs_use_scoped_federation_before_contacting_the_service(self):
        for job in JOBS.values():
            join, ready = job["steps"][2:4]
            self.assertEqual(join["if"], ready["if"])
            self.assertEqual(join["id"], "tailnet")
            self.assertEqual(join["if"], "github.ref_type == 'tag' && "
                             "endsWith(vars.DESKTOP_BUNDLE_ORIGIN, '.ts.net')")
            self.assertEqual(join["uses"], "tailscale/github-action@064b10558093f38325e838ddea35486bdc6b1d5c")
            self.assertEqual(join["with"]["tags"], "tag:desktop-ci")
            self.assertEqual(join["with"]["args"], "--shields-up")
            for key, suffix in (("oauth-client-id", "CLIENT_ID"), ("audience", "AUDIENCE")):
                self.assertEqual(join["with"][key],
                                 "${{ vars[startsWith(github.ref_name, 'desktop_flutter_test_') && "
                                 f"'DESKTOP_TS_SPLIT_{suffix}' || 'DESKTOP_TS_{suffix}'" + "] }}")
            self.assertFalse(join["with"]["use-cache"])
            self.assertEqual(join["with"]["log-mode"], "quiet")
            self.assertEqual(ready["working-directory"], ".")
            self.assertEqual(ready["timeout-minutes"], 2)

    def test_full_dispatch_requires_private_https_before_federation(self):
        for origin in ("", "https://public.example.com", "http://ci.example.ts.net", ORIGIN + "/",
                       ORIGIN + ".evil.net", ORIGIN + ":443", ORIGIN + "/other.ts.net",
                       "https://foo@ci.example.ts.net", "https://ci.ts.net", "https://ci..ts.net"):
            with self.subTest(origin=origin):
                self.assertNotEqual(self.step(VALIDATE, origin=origin), 0)
        self.assertEqual(self.step(VALIDATE, origin=ORIGIN), 0)
        self.assertEqual(self.step(VALIDATE, tag=SMOKE, origin="https://smoke.example.com"), 0)

    def test_logout_fails_closed_and_runs_even_after_an_unsuccessful_transfer(self):
        self.stub("sudo", '[[ "$*" == "tailscale logout" ]] || exit 1; exit "$RESULT"')
        for job in JOBS.values():
            leave = next(step for step in job["steps"] if step.get("name") == LEAVE)
            self.assertIn("always()", leave["if"])
            self.assertEqual(leave["working-directory"], ".")
            self.assertNotIn("continue-on-error", leave)
            for outcome in ("success", "skipped", "failure"):
                context = {"steps": {"tailnet": {"outcome": outcome}}, "cancelled": True}
                self.assertEqual(evaluate_expression(leave["if"], context), outcome == "success")
        for result in (0, 42):
            self.assertEqual(self.step(LEAVE, result=result), result)

    def test_hosted_mac_scopes_magic_dns_before_the_private_probe(self):
        self.stub("sudo", """
            echo "$*" >> "$RUNNER_TEMP/calls"
            if [[ $1 == tee ]]; then
                while read -r line; do echo "$line" >> "$RUNNER_TEMP/calls"; done
            fi
            [[ $1 != "$FAIL" ]]
        """)
        self.stub("networksetup", 'echo "$*" >> "$RUNNER_TEMP/calls"; [[ $1 != "$FAIL" ]]')
        self.stub("curl", 'echo probe >> "$RUNNER_TEMP/calls"; echo 401')
        calls = self.root / "calls"
        for system, host in (("macOS", "github-hosted"), ("macOS", "self-hosted"), ("Linux", "github-hosted")):
            expected = ["tailscale set --accept-routes=false"]
            if system == "macOS" and host == "github-hosted":
                expected += ["mkdir -p /etc/resolver", "tee /etc/resolver/appflowy-desktop-ci",
                             "domain example.ts.net", "nameserver 100.100.100.100",
                             "-setdnsservers Ethernet Empty", "-setsearchdomains Ethernet Empty"]
            for fail in ("", "tee", "-setdnsservers", "-setsearchdomains"):
                with self.subTest(system=system, host=host, fail=fail):
                    calls.unlink(missing_ok=True)
                    env = {"PATH": str(self.root), "RUNNER_TEMP": str(self.root), "RUNNER_OS": system,
                           "RUNNER_ENVIRONMENT": host, "DESKTOP_BUNDLE_ORIGIN": ORIGIN, "FAIL": fail}
                    result = subprocess.run(["/bin/bash", "-eo", "pipefail", "-c", STEPS[READY]["run"]],
                                            cwd=ROOT, env=env, capture_output=True, timeout=5)
                    if fail and any(call.startswith(fail) for call in expected):
                        self.assertNotEqual(result.returncode, 0)
                        self.assertNotIn("probe", calls.read_text())
                    else:
                        self.assertEqual(result.returncode, 0)
                        self.assertEqual(calls.read_text().splitlines(), [*expected, "probe"])

    def test_mac_early_disconnect_restores_dns_and_always_attempts_logout(self):
        # No system tools on PATH, including when this test runs on a real Mac.
        self.stub("networksetup", 'echo "$*" >> "$RUNNER_TEMP/calls"; [[ $1 != "$FAIL" ]]')
        self.stub("sudo", 'echo "$*" >> "$RUNNER_TEMP/calls"; [[ $2 != "$FAIL" ]]')
        calls = self.root / "calls"
        for system, host in (("macOS", "github-hosted"), ("macOS", "self-hosted"), ("Linux", "github-hosted")):
            expected = ["tailscale logout"]
            if system == "macOS" and host == "github-hosted":
                expected = ["rm -f /etc/resolver/appflowy-desktop-ci",
                            "-setdnsservers Ethernet Empty", "-setsearchdomains Ethernet Empty", *expected]
            for fail in ("", "-f", "-setdnsservers", "-setsearchdomains", "logout"):
                with self.subTest(system=system, host=host, fail=fail):
                    calls.unlink(missing_ok=True)
                    env = {"PATH": str(self.root), "RUNNER_TEMP": str(self.root), "RUNNER_OS": system,
                           "RUNNER_ENVIRONMENT": host, "FAIL": fail}
                    result = subprocess.run(["/bin/bash", "-eo", "pipefail", "-c", STEPS[LEAVE]["run"]],
                                            cwd=ROOT, env=env, capture_output=True, timeout=5)
                    self.assertEqual(calls.read_text().splitlines(), expected)
                    self.assertEqual(result.returncode != 0, bool(fail) and fail in " ".join(expected))

    def test_private_probe_requires_401_without_authentication_or_claiming_the_file(self):
        self.stub("sudo", '[[ "$*" == "tailscale set --accept-routes=false" ]] && echo yes > "$RUNNER_TEMP/routes-off"')
        self.stub("curl", '[[ -f "$RUNNER_TEMP/routes-off" ]] || exit 1\n'
                          'printf "%s\\n" "$@" > "$RUNNER_TEMP/curl-args"; echo "$RESPONSE"')
        self.stub("sleep", "exit 0")
        for code in ("401", "200", "503"):
            env = {"PATH": str(self.root), "RUNNER_TEMP": str(self.root), "RESPONSE": code,
                   "DESKTOP_BUNDLE_ORIGIN": ORIGIN}
            result = subprocess.run(["/bin/bash", "-eo", "pipefail", "-c", STEPS[READY]["run"]],
                                    cwd=self.root, env=env, capture_output=True)
            self.assertEqual(result.returncode == 0, code == "401")
            args = (self.root / "curl-args").read_text().splitlines()
            self.assertEqual(args[-1], ORIGIN + "/v1/")
            self.assertNotIn("Authorization", str(args))
        self.stub("curl", 'if [[ -f "$RUNNER_TEMP/retried" ]]; then echo 401; else '
                          'echo yes > "$RUNNER_TEMP/retried"; exit 7; fi')
        self.assertEqual(self.step(READY), 0)

    def test_application_commands_do_not_inherit_oidc_credentials(self):
        shell = JOBS["test"]["defaults"]["run"]["shell"]
        for variable in ("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_URL",
                         "GITHUB_STEP_SUMMARY", "GITHUB_OUTPUT", "GITHUB_PATH"):
            self.assertIn("-u " + variable, shell)
        tests = (CALENDAR, UNIT, PDF, DESKTOP, CLOUD)
        for name in ("Resolve Flutter dependencies", START, CLEANUP, *tests):
            run = STEPS[name]["run"]
            self.assertIn("unset GITHUB_ENV", run)
            if name in tests:
                # Only the list of results starts before a step hides its output.
                results, run = run.split("\n", 1)
                self.assertTrue(results.startswith(RESULTS))
                self.assertRegex(results, r'events(\.jsonl"|-\{1,2\}\.jsonl) \$\$ &$')
            self.assertTrue(run.startswith('exec >"$RUNNER_TEMP/'))
        for step in JOBS["test"]["steps"]:
            if step.get("shell") == "bash":
                self.assertIn(step["name"], {VALIDATE,
                              "Download and verify the temporary project and native libraries",
                              "Generate the synthetic Flutter project"})
            else:
                self.assertNotIn("shell", step)

    def test_only_verified_cloud_transfers_may_use_registry_credentials(self):
        steps = JOBS["test"]["steps"]
        self.assertEqual([s.get("name") for s in steps if "secrets" in str(s)], [START])
        self.assertEqual(STEPS[START]["env"], {
            "DOCKER_HUB_USERNAME": "${{ secrets.DOCKER_HUB_USERNAME }}",
            "DOCKER_HUB_ACCESS_TOKEN": "${{ secrets.DOCKER_HUB_ACCESS_TOKEN }}",
        })
        self.assertEqual(str(FLOW).count("secrets"), 4)
        self.assertEqual(STEPS[DOWNLOAD]["id"], "transfer")
        self.assertEqual(STEPS[LEAVE]["id"], "disconnect")
        self.assertEqual(STEPS[START]["id"], "cloud")
        order = [steps.index(STEPS[name]) for name in (
            DOWNLOAD, LEAVE, "Make space for Cloud images", "Install Linux dependencies", START, "Resolve Flutter dependencies",
            "Prepare PDFium", CLOUD, SUMMARY, CLEANUP)]
        self.assertEqual(order, sorted(order))
        self.assertIn("always()", STEPS[CLEANUP]["if"])
        for name, mode in ((START, "start"), (CLOUD, "test"), (CLEANUP, "cleanup")):
            self.assertIn('bash "$GITHUB_WORKSPACE/.github/scripts/desktop_public_cloud.sh" ' + mode,
                          STEPS[name]["run"])
            self.assertNotIn("continue-on-error", STEPS[name])

        for tag, suite, transfer, disconnect, allowed in (
            (FULL, "cloud", "success", "success", True),
            (FULL, "cloud", "failure", "success", False),
            (FULL, "cloud", "success", "skipped", False),
            (FULL, "cloud", "success", "failure", False),
            (FULL, "unit", "success", "success", False),
            (FULL, "desktop", "success", "success", False),
            (FULL, "PDF", "success", "success", False),
            (SMOKE, "cloud", "success", "success", False),
        ):
            ctx = {"matrix": {"suite": suite}, "github": {"ref": "refs/tags/" + tag},
                   "steps": {"transfer": {"outcome": transfer}, "disconnect": {"outcome": disconnect},
                             "cloud": {"outcome": "success" if allowed else "skipped"}}}
            with self.subTest(context=ctx):
                self.assertEqual(evaluate_expression(STEPS[START]["if"], ctx), allowed)
                self.assertEqual(evaluate_expression(STEPS[CLOUD]["if"], ctx), allowed)
                ctx["steps"]["cloud"]["outcome"] = "failure"
                self.assertFalse(evaluate_expression(STEPS[CLOUD]["if"], ctx))
                self.assertEqual(evaluate_expression(STEPS[CLEANUP]["if"], ctx),
                                 suite == "cloud" and transfer == "success")

    def test_only_disposable_hosted_cloud_workers_can_release_unused_sdks(self):
        guard = STEPS["Make space for Cloud images"]["if"]
        for environment in ("self-hosted", "github-hosted"):
            for suite in ("cloud", "unit", "desktop", "PDF"):
                ctx = {"matrix": {"suite": suite}, "runner": {"environment": environment, "os": "Linux"}}
                self.assertEqual(evaluate_expression(guard, ctx),
                                 suite == "cloud" and environment == "github-hosted")

    def test_rejects_malformed_tags_before_the_verifier(self):
        for tag in (FULL, SMOKE, FULL[:-1], SMOKE + "a", FULL.upper(), FULL[:-1] + "G",
                    "other_" + "1" * 64, "desktop_flutter_test_$(false)"):
            with self.subTest(tag=tag):
                self.assertEqual(self.step(VALIDATE, tag=tag) == 0, tag in (FULL, SMOKE))

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="public flutter ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.app = self.root / "desktop/frontend/appflowy_flutter"
        self.app.mkdir(parents=True)
        self.stub("flutter", 'printf "%s\\\\0" "$@" > "$RUNNER_TEMP/args"; echo diagnostic; exit "$RESULT"')
        self.stub("xvfb-run", 'while [[ $1 == -* ]]; do [[ $1 == -a ]] || shift; shift; done; exec "$@"')
        self.stub("dbus-run-session", '[[ $1 == -- ]] && shift && BUS=$$ exec "$@"')
        self.stub("dart", "exit 0")

    def stub(self, name, script):
        path = self.root / name
        path.write_text("#!/bin/bash\n" + script + "\n")
        path.chmod(0o755)

    def step(self, name, index=0, result=0, tag=FULL, origin=ORIGIN):
        step = STEPS[name]
        env = {**FLOW["env"], "TEST_INDEX": str(index), "RESULT": str(result),
               "DESKTOP_BUNDLE_ORIGIN": origin,
               "PATH": f"{self.root}:{os.environ['PATH']}", "GITHUB_WORKSPACE": str(ROOT),
               "GITHUB_OUTPUT": str(self.root / "outputs"), "RUNNER_TEMP": str(self.root),
               "GITHUB_REF_NAME": tag, "GITHUB_REF": ("refs/heads/" if tag == SYNTHETIC else "refs/tags/") + tag}
        run = subprocess.run(["bash", "-eo", "pipefail", "-c", step["run"]], env=env,
                             cwd=self.root if step.get("id") in ("plan", "synthetic") else self.app,
                             capture_output=True, text=True, timeout=10)
        self.assertNotIn("diagnostic", run.stdout + run.stderr)
        self.output = run.stdout + run.stderr
        return run.returncode

    def test_only_synthetic_dependencies_can_resolve_without_a_lockfile(self):
        for name in (PACKAGES, "Install Linux dependencies"):
            self.assertEqual(STEPS[name]["if"], "github.ref_type == 'tag'")
        for ref in (SMOKE, FULL, SYNTHETIC):
            self.assertEqual(self.step("Resolve Flutter dependencies", tag=ref), 0)
            args = (self.root / "args").read_text().split("\0")[:-1]
            self.assertEqual(args, ["pub", "get"] + ([] if ref == SYNTHETIC else ["--enforce-lockfile"]))

    def test_locked_dependencies_retry_unavailable_once_only(self):
        self.stub("sleep", '[[ "$1" == 10 ]]')
        self.stub("flutter", """
            if [[ $1 == config ]]; then exit 0; fi
            echo "$*" >> "$RUNNER_TEMP/calls"
            if [[ $RESULT == 0 && $(wc -l < "$RUNNER_TEMP/calls") -eq 1 ]]; then exit 69; fi
            exit "$RESULT"
        """)
        calls = self.root / "calls"
        for result, attempts in ((0, 2), (69, 2), (65, 1)):
            with self.subTest(result=result):
                self.assertEqual(self.step("Resolve Flutter dependencies", result=result), result)
                self.assertEqual(calls.read_text().splitlines(), ["pub get --enforce-lockfile"] * attempts)
                calls.unlink()

    def plan_client(self, plan):
        verifier = self.root / ".github/scripts/verify_desktop_flutter.py"
        verifier.parent.mkdir(parents=True, exist_ok=True)
        verifier.write_text("class Client:\n"
                            "    @classmethod\n"
                            "    def from_env(cls): return cls()\n"
                            "    def plan(self): return " + repr(plan) + "\n")

    def test_discovery_uses_only_metadata_and_no_project_checkout(self):
        self.assertEqual(self.step(SYNTHETIC_PLAN, tag=SYNTHETIC), 0)
        smoke_matrix = {"include": [{"suite": "unit", "index": 1}]}
        outputs = dict(line.split("=", 1) for line in (self.root / "outputs").read_text().splitlines())
        self.assertEqual(json.loads(outputs["matrix"]), smoke_matrix)
        self.assertEqual(outputs["flutter"], "3.44.9")
        self.assertEqual(outputs["platform"], "linux")
        self.plan_client({"flutter": "3.4.5", "runners": []})
        self.assertEqual(self.step(PLAN, tag=SMOKE), 0)
        outputs = dict(line.split("=", 1) for line in (self.root / "outputs").read_text().splitlines())
        self.assertEqual(json.loads(outputs["matrix"]), smoke_matrix)
        self.assertEqual(outputs["flutter"], "3.4.5")
        self.assertEqual(outputs["platform"], "linux")
        self.plan_client({"flutter": "3.4.5", "runners": [12, 2], "cloud": SUITES, "platform": "linux"})
        self.assertEqual(self.step(PLAN), 0)
        outputs = dict(line.split("=", 1) for line in (self.root / "outputs").read_text().splitlines())
        self.assertEqual(outputs["flutter"], "3.4.5")
        self.assertEqual(outputs["platform"], "linux")
        cases = json.loads(outputs["matrix"])["include"]
        long = [name for name in SUITES if name != "pdf_export"]
        self.assertEqual([(case["turn"], case["suite"], case["index"]) for case in cases], [
            *((1, "unit", index) for index in range(4)), *((1, "cloud", name) for name in long),
            (2, "desktop", 2), (2, "desktop", 12), (3, "PDF", "UI"), (3, "cloud", "pdf_export"),
        ])
        selector = STEPS[DOWNLOAD]["env"]["CLOUD_TEST_SUITE"][3:-2]
        self.assertEqual([evaluate_expression(selector, {"matrix": case}) for case in cases],
                         [""] * 4 + long + [""] * 3 + ["pdf_export"])
        guard = STEPS["Run calendar package tests"]["if"]
        self.assertEqual([case for case in cases if evaluate_expression(guard, {"matrix": case})], [cases[0]])

    def test_rejects_invalid_plans_without_writing_outputs(self):
        self.plan_client({"flutter": "3.4.5", "runners": []})
        self.assertNotEqual(self.step(PLAN), 0)
        invalid = [{}, {"flutter": "stable", "runners": [1]}, {"flutter": "3.4.5\ninject=1", "runners": [1]}]
        for runners in (None, "1", [0], [-1], [True], ["1"], [1, 1], list(range(1, 202))):
            invalid.append({"flutter": "3.4.5", "runners": runners})
        for tag in (SMOKE, FULL):
            for plan in invalid:
                with self.subTest(tag=tag, plan=plan):
                    self.plan_client(plan if tag == SMOKE else {**plan, "platform": "linux", "cloud": SUITES})
                    self.assertNotEqual(self.step(PLAN, tag=tag), 0)
        self.assertFalse((self.root / "outputs").exists())

    def test_ios_plan_does_not_require_or_schedule_linux_jobs(self):
        self.plan_client({"flutter": "3.4.5", "platform": "ios"})
        self.assertEqual(self.step(PLAN), 0)
        outputs = dict(line.split("=", 1) for line in (self.root / "outputs").read_text().splitlines())
        self.assertEqual(outputs, {"platform": "ios", "flutter": "3.4.5"})

    def test_full_dispatch_requires_one_platform_and_a_matching_plan(self):
        for platform in ("", "ios", "macos", "linux\nplatform=ios", None):
            self.plan_client({"flutter": "3.4.5", "runners": [1], "cloud": SUITES, "platform": platform})
            self.assertNotEqual(self.step(PLAN), 0)
        self.assertFalse((self.root / "outputs").exists())

    def test_full_dispatch_rejects_unreviewed_cloud_plans_before_writing_outputs(self):
        for cloud in (None, [], "sidebar", SUITES[:-1], SUITES + ["extra"], ["sidebar", *SUITES[1:-1], "sidebar"],
                      ["sidebar", "missing_pdf", *SUITES[2:]], [None, *SUITES[1:]], [["x"], *SUITES[1:]],
                      ["bad\nname", *SUITES[1:]], ["bad;cmd", *SUITES[1:]], ["x" * 65, *SUITES[1:]]):
            with self.subTest(cloud=cloud):
                self.plan_client({"flutter": "3.4.5", "runners": [1], "cloud": cloud, "platform": "linux"})
                self.assertNotEqual(self.step(PLAN), 0)
        self.assertFalse((self.root / "outputs").exists())

    def test_unit_files_run_exactly_once_and_test_failures_propagate(self):
        library = self.app / "linux/flutter/dart_ffi/libdart_ffi.so"
        library.parent.mkdir(parents=True)
        library.write_bytes(b"fixture")
        (self.app / "test").mkdir()
        private = self.root / "desktop/private-tests.json"
        files = [f"test/example {n}_test.dart" for n in range(20)]
        omitted = files[2:7]
        private.write_text(json.dumps(omitted))
        self.assertNotEqual(self.step("Run unit tests"), 0)
        for name in set(files) - set(omitted):
            (self.app / name).touch()
        for index in range(4):
            self.assertEqual(self.step("Run unit tests", index, 17), 17)
            args = (self.root / "args").read_text().split("\0")
            selected = [p for p in sorted(files)[index::4] if p not in omitted]
            self.assertEqual([a for a in args if a.startswith("test/")], selected)
            self.assertEqual(json.loads((self.root / "unit-files.json").read_text()), selected)
            self.assertIn(f"--file-reporter=json:{self.root}/unit-events.jsonl", args)
        for invalid in ([], omitted[:4], omitted[:4] + ["../other_test.dart"], [omitted[0]] * 5):
            private.write_text(json.dumps(invalid))
            self.assertNotEqual(self.step("Run unit tests"), 0)
        self.assertEqual((self.app / ".sandbox/libdart_ffi.so").read_bytes(), b"fixture")
        (self.app / "packages/appflowy_calendar").mkdir(parents=True)
        self.assertEqual(self.step("Run calendar package tests", result=19), 19)

    def test_desktop_tests_run_in_two_apps_at_a_time(self):
        contract = "rust-lib/integration-test/pdf_export_contract.json"
        (self.app.parent / contract).parent.mkdir(parents=True)
        (self.app.parent / contract).touch()
        self.stub("flutter", """
            for argument in "$@"; do
              if [[ $argument == --shard-index=* ]]; then half=$((${argument#*=} + 1)); fi
            done
            printf '%s\\n' "$PWD" "$BUS" "$TMPDIR" "$XDG_DATA_HOME" "$XDG_CACHE_HOME" "$@" > "$RUNNER_TEMP/half-$half"
            # Neither half can pass before the other one has started.
            for _ in {1..80}; do [[ -e $RUNNER_TEMP/half-$((3 - half)) ]] && break; sleep 0.1; done
            [[ -e $RUNNER_TEMP/half-$((3 - half)) ]] || exit 99
            echo diagnostic
            sleep "0.$half"
            echo "half $half ended" >> "$RUNNER_TEMP/calls"
            [[ $half != "$(cat "$RUNNER_TEMP/broken")" ]] || exit "$RESULT"
        """)
        self.stub("dart", 'echo "$*" >> "$RUNNER_TEMP/calls"')
        other = self.root / "desktop/frontend-2/appflowy_flutter"
        for broken in (0, 1, 2):
            with self.subTest(broken=broken):
                (self.root / "broken").write_text(str(broken))
                self.assertEqual(self.step(DESKTOP, 12, 23), 23 if broken else 0)
                halves = [(self.root / f"half-{half}").read_text().splitlines() for half in (1, 2)]
                for half, (folder, app, lines) in enumerate(zip((self.app, other), ("1", "2"), halves), 1):
                    self.assertEqual(Path(lines[0]), folder.resolve())
                    self.assertTrue((folder.parent / contract).is_file())
                    self.assertTrue(all(Path(path).is_dir() and f"desktop-app-{app}/" in path for path in lines[2:5]))
                    self.assertEqual(lines[5:], [
                        "test", "integration_test/desktop_runner_12.dart", "-d", "linux", "--no-pub",
                        "--total-shards=2", f"--shard-index={half - 1}",
                        f"--file-reporter=json:{self.root}/desktop-events-{half}.jsonl"])
                # The app allows one instance per session bus.
                self.assertNotEqual(halves[0][1], halves[1][1])
                # Both apps use the package that this changes, so restore it after the last one.
                before, *ended, after = (self.root / "calls").read_text().splitlines()
                self.assertEqual((before, sorted(ended), after), (
                    "run pdfrx:remove_wasm_modules", ["half 1 ended", "half 2 ended"],
                    "run pdfrx:remove_wasm_modules --revert"))
                (self.root / "calls").unlink()
                shutil.rmtree(other.parent)
                for half in (1, 2):
                    (self.root / f"half-{half}").unlink()

    def test_each_test_step_lists_the_results_of_its_own_report(self):
        (self.app / "packages/appflowy_calendar").mkdir(parents=True)
        library = self.app / "linux/flutter/dart_ffi/libdart_ffi.so"
        library.parent.mkdir(parents=True)
        library.touch()
        (self.app / "test").mkdir()
        (self.app / "test/a_test.dart").touch()
        (self.root / "desktop/private-tests.json").write_text(json.dumps([f"test/{i}_test.dart" for i in range(5, 10)]))
        contract = self.app.parent / "rust-lib/integration-test/pdf_export_contract.json"
        contract.parent.mkdir(parents=True)
        contract.write_text(json.dumps({"ui": {"entrypoint": "ui_test.dart", "required_tests": ["demo"]}}))
        (self.app / "ui_test.dart").touch()
        self.stub("git", "echo " + "a" * 40)
        self.stub("flutter", """
            for argument in "$@"; do
              if [[ $argument == --file-reporter=json:* ]]; then cp "$RUNNER_TEMP/events" "${argument#*:}"; fi
            done
            echo diagnostic
            exit 1
        """)
        for number, name in enumerate((CALENDAR, UNIT, PDF, DESKTOP)):
            with self.subTest(step=name):
                events = [{"type": "suite", "suite": {"id": 0, "path": "integration_test/runner.dart"}},
                          {"type": "testStart", "test": {"id": 1, "name": f"test {number}", "suiteID": 0}, "time": 0},
                          {"type": "print", "testID": 1, "message": "diagnostic"},
                          {"type": "testDone", "testID": 1, "result": "failure", "hidden": False, "skipped": False},
                          {"type": "done", "success": False}]
                (self.root / "events").write_text("".join(json.dumps(event) + "\n" for event in events))
                # The sixth unit test file belongs to shard 1.
                self.assertNotEqual(self.step(name, index=1), 0)
                count = 2 if name == DESKTOP else 1
                self.assertEqual(self.output, f"❌ test {number} (failed)\n" * count +
                                 f"\n❌ Tests: {count} failed\n" + f"❌ test {number}\n" * count)

    def test_window_manager_is_scoped_to_settings_and_preserves_flutter_exit_status(self):
        self.stub("flutter", '[[ $FLUTTER_LINUX_RENDERER == software ]] || exit 1; '
                             'echo started > "$RUNNER_TEMP/args"; exit "$RESULT"')
        self.stub("openbox", 'exec /bin/sleep 30')
        self.stub("xprop", 'echo "_NET_SUPPORTING_WM_CHECK(WINDOW): window id # 0x20008"')
        command = ["/bin/bash", ROOT / ".github/scripts/desktop_public_display.sh", "flutter", "test"]
        env = {"RUNNER_TEMP": str(self.root), "DESKTOP_WINDOW_MANAGER": "openbox",
               "PATH": f"{self.root}:{os.environ['PATH']}", "RESULT": "23"}
        result = subprocess.run(command, env=env, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 23)
        (self.root / "args").unlink()
        self.stub("xprop", "exit 1")
        self.stub("sleep", "exit 0")
        result = subprocess.run(command, env=env, capture_output=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / "args").exists())

    def packages(self, mode, suite="unit", index=3):
        """Run one mode of the package script. Return its calls of the APT helper and of apt-get."""
        calls = self.root / "calls"
        calls.write_text("")
        subprocess.run(["/bin/bash", ROOT / ".github/scripts/desktop_public_apt.sh", mode], cwd=self.root,
                       env={"PATH": f"{self.root}:{os.environ['PATH']}", "RUNNER_TEMP": str(self.root),
                            "GITHUB_ENV": str(self.root / "env"), "TEST_SUITE": suite, "TEST_INDEX": str(index)},
                       capture_output=True, timeout=10)
        return [line.rpartition("configure_flutter_apt.py ")[2] for line in calls.read_text().splitlines()]

    def test_packages_are_fetched_early_and_installed_after_the_transfer(self):
        for name, mode in ((PACKAGES, "download"), ("Install Linux dependencies", "install")):
            self.assertIn("bash .github/scripts/desktop_public_apt.sh " + mode, STEPS[name]["run"])
            self.assertEqual(STEPS[name]["env"], {"TEST_SUITE": "${{ matrix.suite }}"})
        # The step ends at once and leaves the download running.
        self.assertRegex(STEPS[PACKAGES]["run"], r'(?s)^nohup .*> "\$RUNNER_TEMP/apt-download.log" 2>&1 < /dev/null &\n$')
        runner = self.root / "desktop/frontend/appflowy_flutter/integration_test/desktop_runner_3.dart"
        runner.parent.mkdir(parents=True)
        runner.write_text("import 'desktop/settings/settings_runner.dart' as settings;")
        runner.with_name("desktop_runner_4.dart").write_text("")
        (self.root / "apt-download.log").touch()
        self.stub("flock", "exit 0")
        self.stub("sudo", '''echo "$*" >> "$RUNNER_TEMP/calls"; [[ "$*" != *"--fetch update" || ! -e $RUNNER_TEMP/offline ]]''')

        (self.root / "offline").touch()
        self.assertEqual(self.packages("download"), ["--network-only", "--fetch update"])
        (self.root / "offline").unlink()
        calls = self.packages("download", "cloud")
        self.assertEqual(calls[:2], ["--network-only", "--fetch update"])
        self.assertRegex(calls[2], "^--fetch install -y --download-only .* postgresql-client$")
        self.assertEqual(len(calls), 3)
        for suite, index, extra in (("cloud", 3, "postgresql-client"), ("desktop", 3, "openbox x11-utils"),
                                    ("desktop", 4, "meson"), ("unit", 3, "meson")):
            with self.subTest(suite=suite, index=index):
                (self.root / "env").write_text("")
                fetch, install, clean = self.packages("install", suite, index)
                self.assertRegex(fetch, f"^--fetch install -y --download-only .* {extra}$")
                self.assertRegex(install, f"^apt-get install -y .* {extra}$")
                self.assertEqual(clean, "apt-get clean")
                self.assertEqual((self.root / "env").read_text(),
                                 "DESKTOP_WINDOW_MANAGER=openbox\n" if "openbox" in extra else "")
        # Without the early download, the install step fetches everything itself.
        (self.root / "apt-updated").unlink()
        self.assertEqual(self.packages("install")[:2], ["--network-only", "--fetch update"])

    def summary(self, suite):
        step = STEPS[SUMMARY]
        self.assertEqual(step["env"], {"TEST_SUITE": "${{ matrix.suite }}"})
        self.assertIn(f"steps.{suite}_tests.outcome == 'failure'", step["if"])
        self.stub("sudo", '[[ "$*" == "-n dmesg" ]] && cat "$RUNNER_TEMP/kernel"')
        result = subprocess.run(["/bin/bash", "-e", "-c", step["run"]], cwd=ROOT, check=True,
                                env={"PATH": f"{self.root}:{os.environ['PATH']}", "RUNNER_TEMP": str(self.root),
                                     "GITHUB_WORKSPACE": str(self.root), "TEST_SUITE": suite},
                                text=True, capture_output=True, timeout=5)
        self.assertEqual(result.stderr, "")
        return result.stdout.strip()

    def test_desktop_failure_summary_does_not_publish_names_or_error_text(self):
        events = [
            {"type": "testStart", "test": {"id": 2, "name": "loading /private/path"}},
            {"type": "testStart", "test": {"id": 6, "name": "private group (setUpAll)"}},
            {"type": "testStart", "test": {"id": 7, "name": "private test"}},
            {"type": "print", "testID": 7, "message": "[integration_test:phase] private"},
            {"type": "testDone", "testID": 7, "result": "error"},
            {"type": "testStart", "test": {"id": 8, "name": "private late test"}},
            {"type": "testStart", "test": {"id": 9, "name": "private test that passes on its second try"}},
            {"type": "error", "testID": 9, "error": "private"},
            {"type": "testDone", "testID": 9, "result": "success"},
            {"type": "done", "success": None},
        ]
        (self.root / "desktop-events-1.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in events) + '{"private":')
        (self.root / "desktop-1.log").write_text("Lost connection to device /private/path\n::error::private")
        self.assertEqual(self.summary("desktop"), "Desktop cases enumerated=3, last case with app phase=1,0, "
                         "failed ordinals=1, first failed case=1, failed=1, report=missing, "
                         "categories=device disconnected")
        # The second app's report uses the same IDs. Its first test is number 4 of this runner.
        events[4:5] = [{"type": "error", "testID": 7, "error": "private"},
                       {"type": "testDone", "testID": 7, "result": "failure"}]
        events[-1]["success"] = False
        (self.root / "desktop-events-2.jsonl").write_text("\n".join(map(json.dumps, events)))
        (self.root / "desktop-2.log").write_text("Expected: private")
        self.assertEqual(self.summary("desktop"), "Desktop cases enumerated=6, last case with app phase=1,4, "
                         "failed ordinals=1,4, first failed case=1, failed=2, report=interrupted, "
                         "categories=assertion, device disconnected")

    def test_unit_failure_summary_uses_shard_file_positions_and_case_numbers(self):
        files = ["test/private_one.dart", "test/::warning::two.dart"]
        (self.root / "unit-files.json").write_text(json.dumps(files))
        events = [
            {"type": "suite", "suite": {"id": 543, "path": str(self.app / files[1])}},
            {"type": "testStart", "test": {"id": 77, "suiteID": 543, "name": "loading /private"}},
            {"type": "testStart", "test": {"id": 78, "suiteID": 543, "name": "loading content", "groupIDs": [465]}},
            {"type": "testStart", "test": {"id": 79, "suiteID": 543, "name": "::warning::private"}},
            {"type": "error", "testID": 79, "error": "private"},
            {"type": "testDone", "testID": 79, "result": "error"},
            {"type": "suite", "suite": {"id": 842, "path": files[0]}},
            {"type": "testStart", "test": {"id": 80, "suiteID": 842, "name": "loading /private"}},
            {"type": "testDone", "testID": 80, "result": "failure"},
            {"type": "done", "success": False},
        ]
        (self.root / "unit-events.jsonl").write_text("\n".join(map(json.dumps, events)))
        (self.root / "unit.log").write_text("Expected: private\n::error::private")
        self.assertEqual(self.summary("unit"), "Unit cases enumerated=2, failed file:case=1:0,2:2, "
                         "first failed case=2, failed=1, report=failed, categories=assertion")

    def test_cloud_summary_bounds_output_even_for_truncated_events(self):
        results = self.root / "desktop-cloud/results"
        results.mkdir(parents=True)
        events = []
        for key in range(100, 114):
            events.extend([{"type": "testStart", "test": {"id": key, "name": "private"}},
                           {"type": "error", "testID": key, "error": "::error::private"}])
        (results / "test-events.jsonl").write_text("\n".join(map(json.dumps, events)) + '\n{"private":')
        (results / "test.log").write_text("TimeoutException: private\n::error::private")
        self.assertEqual(self.summary("cloud"), "Cloud cases enumerated=14, last case with app phase=0, "
                         "failed ordinals=1,2,3,4,5,6,7,8,9,10,11,12, first failed case=1, failed=14, "
                         "report=missing, categories=timeout")

    def test_summary_names_the_signal_that_ended_an_app(self):
        log = STEPS["Let the kernel log crashes"]
        self.assertEqual(log["run"], "sudo sysctl -q kernel.print-fatal-signals=1 || true")
        self.assertEqual(log["if"], "matrix.suite == 'cloud' || matrix.suite == 'desktop'")
        names = list(STEPS)
        self.assertLess(names.index("Let the kernel log crashes"), min(names.index(DESKTOP), names.index(CLOUD)))
        (self.root / "desktop-events-1.jsonl").touch()
        (self.root / "kernel").write_text("""\
[    1.000000] systemd[1]: Started a service.
[  486.035815] tokio-runtime-w[680911]: segfault at 8 ip 000079d22c982ac1 sp 00007ffe36d00898 error 6 in \
libdart_ffi.so[79d22c000000+5a00000] likely on CPU 1 (core 0, socket 0)
[  486.035834] AppFlowy: tokio-runtime-w: potentially unexpected fatal signal 11.
[  486.035837] CPU: 1 PID: 680911 Comm: tokio-runtime-w Not tainted 6.8.0-155-generic #155-Ubuntu
[  487.035815] DartWorker[42]: segfault at 8 ip 000079d22c982ac1 sp 00007ffe36d00898 error 6 likely on CPU 1
[  488.035815] AppFlowy[43]: segfault at 7f0c1a400000 ip 00007f0c1a385f3b sp 00007ffe36d00898 error 4 in \
libc.so.6[185f3b,7f0c1a228000+195000] likely on CPU 1 (core 0, socket 0)
[  488.879825] AppFlowy: ::error::a: potentially unexpected fatal signal 6.
[  489.000000] Out of memory: Killed process 77 (AppFlowy) total-vm:9000kB, anon-rss:8000kB
""")
        self.assertEqual(self.summary("desktop").partition("categories=")[2],
                         "out of memory in AppFlowy, segfault in libc.so.6+185f3b of AppFlowy, "
                         "segfault in libdart_ffi.so+982ac1 of tokio-runtime-w, "
                         "segfault in unknown code of DartWorker, signal 6 in --error--a")

    def test_pdf_ui_gate_requires_the_actual_non_skipped_test(self):
        gate = "Run the required Linux PDF UI tests"
        self.assertNotEqual(self.step(gate), 0)
        contract = self.app.parent / "rust-lib/integration-test/pdf_export_contract.json"
        contract.parent.mkdir(parents=True)
        contract.write_text(json.dumps({"ui": {"entrypoint": "demo_test.dart", "required_tests": ["demo"]}}))
        (self.app / "demo_test.dart").touch()
        self.stub("git", "echo " + "a" * 40)
        self.stub("flutter", 'cp "$RUNNER_TEMP/events" "$RUNNER_TEMP/pdf/test-events.jsonl"')
        for skipped in (False, True):
            events = [{"type": "testStart", "test": {"id": 1, "name": "demo"}},
                      {"type": "testDone", "testID": 1, "result": "success", "skipped": skipped},
                      {"type": "done", "success": True}]
            (self.root / "events").write_text("\n".join(map(json.dumps, events)))
            self.assertEqual(self.step(gate) == 0, not skipped)

    def test_media_runner_checks_bundled_library_and_alias(self):
        self.assertIn("APPFLOWY_PDFIUM_MODULE_PATH", STEPS["Prepare PDFium"]["run"])
        self.assertIn("prepare_linux_mpv.py", STEPS["Build fixed libmpv for media tests"]["run"])
        manifest = self.root / "linux-media-runtime/manifest.json"
        manifest.parent.mkdir()
        manifest.write_text(json.dumps({"library_sha256": hashlib.sha256(b"fixture").hexdigest()}))
        gate = "Verify bundled media runtime"
        for app in (self.app, self.root / "desktop/frontend-2/appflowy_flutter"):
            library = app / "build/linux/x64/debug/bundle/lib/libmpv.so.2"
            library.parent.mkdir(parents=True)
            library.write_bytes(b"fixture")
            self.assertNotEqual(self.step(gate), 0)
            library.with_name("libmpv.so").symlink_to(library.name)
        self.assertEqual(self.step(gate), 0)
        library.write_bytes(b"changed")
        self.assertNotEqual(self.step(gate), 0)


if __name__ == "__main__":
    unittest.main()
