"""Exercise public simulator commands on both architectures with local tool doubles."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import yaml

from test_pr_cleanup_workflows import render_expression


SCRIPT = Path(__file__).resolve().with_name("desktop_public_ios.py")
ACTION = SCRIPT.parents[1] / "actions/desktop-public-ios/action.yml"


class PublicIosTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="mobile ci ")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.temp = root / "temp"
        self.cloud = self.temp / "cloud"
        self.cloud.mkdir(parents=True)
        (self.cloud / "deploy.env").write_text("SCHEME=https\n")
        self.app = root / "desktop/frontend/appflowy_flutter"
        (self.app / "integration_test/shared").mkdir(parents=True)
        (self.app / "integration_test/shared/cloud_test_config.dart").write_text(
            "APPFLOWY_TEST_GOTRUE_ADMIN_EMAIL APPFLOWY_TEST_GOTRUE_ADMIN_PASSWORD")
        (self.app / "integration_test/mobile_row_page_cloud_runner.dart").touch()
        self.env = dict(PATH=f"{root}:{os.environ['PATH']}", HOME=str(root),
                        GITHUB_RUN_ID="917", GITHUB_ACTIONS="true", GITHUB_WORKSPACE=str(root),
                        GITHUB_REPOSITORY="AppFlowy-IO/AppFlowy-CI", RUNNER_OS="macOS",
                        RUNNER_TEMP=str(self.temp), RUNNER_ENVIRONMENT="github-hosted",
                        GITHUB_REF_NAME="desktop_flutter_test_" + "1" * 64,
                        DEVICE_UDID="fixture-simulator", DOCKER_HUB_USERNAME="test-user",
                        DOCKER_HUB_ACCESS_TOKEN="test-pass", ACTIONS_ID_TOKEN_REQUEST_TOKEN="fixture",
                        GITHUB_ENV="fixture", GITHUB_OUTPUT="fixture", GITHUB_PATH="fixture",
                        GITHUB_STEP_SUMMARY="fixture", AI_OPENAI_API_KEY="fixture")
        for name in ("docker", "xcrun", "flutter", "curl"):
            tool = root / name
            tool.write_text("""#!/bin/bash
set -eo pipefail
echo "private diagnostic" >&2
[[ -z $DOCKER_HUB_USERNAME$DOCKER_HUB_ACCESS_TOKEN$ACTIONS_ID_TOKEN_REQUEST_TOKEN ]] || exit 10
[[ -z $AI_OPENAI_API_KEY$GITHUB_ENV$GITHUB_OUTPUT$GITHUB_PATH$GITHUB_STEP_SUMMARY ]] || exit 11
echo "${0##*/}: $*" >> "$RUNNER_TEMP/calls"
case ${0##*/} in
  docker)
    [[ "$COMPOSE_PROJECT_NAME" == ios-row-917 && "$PWD" == "$RUNNER_TEMP/cloud" ]] || exit 12
    [[ "$NGINX_PORT" == 127.0.0.1:80 && "$NGINX_TLS_PORT" == 127.0.0.1:443 ]] || exit 13
    [[ "$DOCKER_HOST" == "unix://$RUNNER_TEMP/appflowy-macos-docker/colima/default/docker.sock" ]] || exit 14
    if [[ ${!#} == pull ]]; then
      echo "$DOCKER_CONFIG" > "$RUNNER_TEMP/registry"
      [[ -L "$DOCKER_CONFIG/cli-plugins" ]] || exit 15
      grep -q 'dGVzdC11c2VyOnRlc3QtcGFzcw==' "$DOCKER_CONFIG/config.json" || exit 16
    else
      [[ ! -e $(cat "$RUNNER_TEMP/registry") ]] || exit 17
    fi ;;
  flutter)
    [[ "$PWD" == "$GITHUB_WORKSPACE/desktop/frontend/appflowy_flutter" ]] || exit 18
    if [[ $TEST_INDEX == 4 && $1 != pub ]]; then
      [[ "$XCODE_XCCONFIG_FILE" == "$RUNNER_TEMP/mobile-intel-simulator.xcconfig" ]] || exit 19
      [[ -s $XCODE_XCCONFIG_FILE ]] || exit 20
    else
      [[ -z $XCODE_XCCONFIG_FILE ]] || exit 21
    fi ;;
esac
if [[ -n $FAIL && "$*" == *"$FAIL"* ]]; then exit 7; fi
""")
            tool.chmod(0o755)

    def invoke(self, stage, index=4, success=True, **changes):
        arch = "x86_64" if index == 4 else "arm64"
        command = ("import platform,runpy,sys; platform.machine = lambda value=sys.argv[1]: value; "
                   "del sys.argv[:2]; runpy.run_path(sys.argv[0], run_name='__main__')")
        result = subprocess.run([sys.executable, "-I", "-B", "-c", command, arch, SCRIPT, stage],
                                env={**self.env, "TEST_INDEX": str(index), **changes},
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(result.stdout + result.stderr, "")
        self.assertEqual(result.returncode == 0, success, (stage, result.returncode))

    def calls(self):
        return (self.temp / "calls").read_text()

    def test_simulator_architecture_and_local_runner_selection(self):
        for i in range(1, 5):
            with self.subTest(index=i):
                self.invoke("prepare", i)
                self.invoke("build", i)
                self.invoke("local", i)
                commands = self.calls()
                self.assertEqual(commands.splitlines()[:4], [
                    f"xcrun: lipo {library} -verify_arch {arch}"
                    for library in ("packages/appflowy_backend/ios/libdart_ffi.a",
                                    "packages/super_native_extensions/ios/libsuper_native_extensions.a")
                    for arch in ("arm64", "x86_64")
                ])
                self.assertIn("pub get --enforce-lockfile", commands)
                self.assertIn("build ios --simulator --debug --no-pub", commands)
                self.assertEqual("--target integration_test/mobile_runner_4.dart -d fixture-simulator" in commands, i == 4)
                self.assertIn(f"test integration_test/mobile_runner_{i}.dart -d fixture-simulator --no-pub", commands)
                self.assertNotIn("docker", commands)
                (self.temp / "calls").unlink()
        self.assertEqual((self.temp / "mobile-intel-simulator.xcconfig").read_text().splitlines(), [
            "ARCHS[sdk=iphonesimulator*] = x86_64", "EXCLUDED_ARCHS[sdk=iphonesimulator*] = i386 arm64",
        ])

    def test_registry_auth_removed_before_hooks_and_services_wait_for_local(self):
        self.invoke("cloud-start")
        self.assertNotIn(" up ", self.calls())
        self.assertFalse(Path((self.temp / "registry").read_text().strip()).exists())
        self.invoke("prepare")
        self.invoke("local", success=False, FAIL="mobile_runner_4")
        self.invoke("cloud", success=False)
        self.invoke("services")
        self.invoke("cloud")
        defines = self.temp / "mobile-row-cloud-defines.json"
        admin = json.loads(defines.read_text())["APPFLOWY_TEST_GOTRUE_ADMIN_PASSWORD"]
        self.assertIn(admin, (self.cloud / ".env").read_text())
        self.assertNotIn(admin, self.calls())
        self.invoke("cleanup")
        commands = self.calls()
        self.assertIn(" up -d --no-build --pull never", commands)
        self.assertIn("http://localhost/api/health", commands)
        self.assertIn("http://localhost:9000/minio/health/ready", commands)
        self.assertIn("test integration_test/mobile_row_page_cloud_runner.dart -d fixture-simulator", commands)
        self.assertIn(f"--dart-define-from-file={defines}", commands)
        self.assertIn("down --volumes --remove-orphans", commands)
        self.assertFalse(defines.exists())
        self.assertFalse(self.cloud.exists())

    def test_failed_pull_purges_registry_and_blocks_cloud(self):
        self.invoke("cloud-start", success=False, FAIL="pull")
        self.assertFalse(Path((self.temp / "registry").read_text().strip()).exists())
        self.invoke("services", success=False)
        self.invoke("cloud", success=False)
        self.invoke("cleanup")
        self.assertNotIn(" up ", self.calls())
        self.assertNotIn("flutter", self.calls())

    def test_missing_arch_test_and_service_failures_propagate(self):
        self.invoke("prepare", 2, success=False, FAIL="libsuper_native_extensions.a")
        self.assertNotIn("pub get", self.calls())
        self.invoke("cloud-start")
        self.invoke("services", success=False, FAIL="--no-build")
        self.invoke("cloud", success=False)
        self.invoke("cleanup", success=False, FAIL="--volumes")
        self.assertFalse(self.cloud.exists())
        self.assertFalse((self.temp / "mobile-row-cloud-defines.json").exists())

    def test_only_trusted_hosted_intel_worker_can_start_services(self):
        self.invoke("cloud-start", 1, success=False)
        self.invoke("cloud-start", success=False, RUNNER_ENVIRONMENT="self-hosted")
        self.invoke("cloud-start", success=False, GITHUB_REF_NAME="desktop_flutter_smoke_" + "f" * 64)
        self.invoke("cloud-start", success=False, DOCKER_HUB_USERNAME="")
        self.assertFalse((self.temp / "calls").exists())

    def test_no_project_output_or_secrets_and_cloud_follows_failed_local(self):
        action = yaml.safe_load(ACTION.read_text())
        steps = action["runs"]["steps"]
        for value in ("secrets.", "upload-artifact", "checkout@", "continue-on-error", "cargo "):
            self.assertNotIn(value, str(steps))
        for step in steps:
            if "run" in step:
                self.assertTrue(step["run"].startswith("exec >/dev/null 2>&1"))
                self.assertIn("unset ACTIONS_ID_TOKEN_REQUEST_TOKEN", step["run"])
        for i in range(1, 5):
            ctx = {"env": {"TEST_INDEX": str(i)}, "steps": {}}
            self.assertEqual(render_expression(steps[1]["with"]["model"], ctx),
                             "iPhone 16 Pro" if i == 4 else "iPhone 17 Pro")
            for status in ("success", "failure", "skipped", "cancelled"):
                ctx["steps"] = {"local": {"outcome": status}, "services": {"outcome": status}}
                self.assertEqual(render_expression(steps[-2]["if"], ctx),
                                 str(i == 4 and status in ("success", "failure")))
                self.assertEqual(render_expression(steps[-1]["if"], ctx),
                                 str(i == 4 and status == "success"))


if __name__ == "__main__":
    unittest.main()
