"""Run the public Cloud helper with synthetic fixtures and no real Docker or Flutter."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


SCRIPT = Path(__file__).resolve().with_name("desktop_public_cloud.sh")
WORKFLOW = SCRIPT.parents[1] / "workflows/desktop_flutter_public.yml"


class PublicCloudTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="desktop cloud ")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        (root / ".github").mkdir()
        (root / ".github/scripts").symlink_to(SCRIPT.parent, target_is_directory=True)
        self.project = root / "desktop/frontend/appflowy_flutter"
        self.project.mkdir(parents=True)
        self.temp = root / "temp"
        self.state = self.temp / "desktop-cloud"
        self.cloud = self.temp / "cloud"
        (self.cloud / "nginx/ssl").mkdir(parents=True)
        (self.cloud / "nginx/api-limits-self-host-ci.conf").touch()
        (self.cloud / "deploy.env").write_text(
            "SCHEME=http\nWS_SCHEME=ws\nGOTRUE_EXTERNAL_GOOGLE_ENABLED=false\n"
            "API_EXTERNAL_URL=http://localhost\nAPPFLOWY_S3_PRESIGNED_URL_ENDPOINT=http://localhost\n"
            "GOTRUE_JWT_SECRET=synthetic\n"
        )
        self.env = dict(PATH=f"{root}:{os.environ['PATH']}", HOME=str(root),
                        GITHUB_ACTIONS="true", RUNNER_OS="Linux", GITHUB_RUN_ID="789",
                        GITHUB_REF_NAME="desktop_flutter_test_" + "a" * 64,
                        GITHUB_WORKSPACE=str(root), GITHUB_REPOSITORY="AppFlowy-IO/AppFlowy-CI",
                        RUNNER_TEMP=str(self.temp), TEST_INDEX="workspace",
                        GITHUB_ENV="hidden", ACTIONS_ID_TOKEN_REQUEST_TOKEN="hidden",
                        DOCKER_HUB_USERNAME="test-user", DOCKER_HUB_ACCESS_TOKEN="test-password",
                        CI_OPENAI_API_KEY="hidden", AI_OPENAI_API_KEY="hidden")
        self.calls = self.temp / "calls"

        def stub(name, body):
            tool = root / name
            tool.write_text("""#!/bin/bash
set -eo pipefail
[[ -z $DOCKER_HUB_USERNAME$DOCKER_HUB_ACCESS_TOKEN$GITHUB_ENV$ACTIONS_ID_TOKEN_REQUEST_TOKEN ]] || exit 10
[[ -z $CI_OPENAI_API_KEY$AI_OPENAI_API_KEY ]] || exit 11
echo "$COMPOSE_PROJECT_NAME: ${0##*/} $*" >> "$RUNNER_TEMP/calls"
echo 'simulated private output' >&2
""" + body + "\n")
            tool.chmod(0o755)

        stub("sudo", '[[ "$1" == install || "$1" == update-ca-certificates ]]')
        stub("sleep", "exit 0")
        stub("docker", r"""
case "$*" in
  'login --username test-user --password-stdin')
    [[ $DOCKER_CONFIG == "$RUNNER_TEMP/desktop-cloud/docker" ]] || exit 12
    read -r token
    [[ $token == test-password ]] || exit 13
    echo "$token" > "$DOCKER_CONFIG/config.json"
    ;;
  *' pull --quiet')
    [[ $TEST_INDEX != timeline || -f $APPFLOWY_CI_API_LIMITS_NGINX_CONFIG ]] || exit 14
    [[ $FAIL != pull ]]
    ;;
  *' up -d --no-build --pull never') ;;
  *' port nginx 443') echo "${BINDING:-$NGINX_TLS_PORT}" ;;
  *' down --volumes --remove-orphans --timeout 0') [[ $FAIL != teardown ]] ;;
  *) exit 20 ;;
esac
""")
        stub("curl", r"""
case "$*" in
  *https://localhost/api/health) [[ $FAIL != health ]] ;;
  *https://localhost/api/server-info) echo '{"data":{"self_hosted":'${SELF_HOSTED:-true}'}}' ;;
  *http://localhost:9000/minio/health/ready) [[ $FAIL != minio ]] ;;
  *) exit 20 ;;
esac
""")
        stub("xvfb-run", 'shift 3; exec "$@"')
        stub("dart", '[[ $* == "run pdfrx:remove_wasm_modules"* ]]')
        stub("git", '[[ "$*" == "rev-parse HEAD" ]]; echo ' + "a" * 40)
        stub("flutter", r"""
[[ ! -e $RUNNER_TEMP/desktop-cloud/docker && -z $DOCKER_CONFIG ]] || exit 15
[[ $APPFLOWY_TEST_DATABASE_URL == postgres://postgres:password@127.0.0.1:5432/postgres ]] || exit 16
if [[ $TEST_INDEX == pdf_export ]]; then
  [[ -d $APPFLOWY_PDF_TEST_OUTPUT_DIR ]] || exit 17
  for arg in "$@"; do
    if [[ $arg == --file-reporter=json:* ]]; then
      cat > "${arg#--file-reporter=json:}" <<EOF
{"type":"suite","suite":{"path":"integration_test/desktop/cloud/cloud_runner.dart","id":0}}
{"type":"testStart","test":{"name":"pdf contract","id":1,"suiteID":0},"time":2000}
{"type":"testDone","testID":1,"result":"success","skipped":${SKIPPED:-false},"time":9000}
{"type":"done","success":true}
EOF
    fi
  done
fi
[[ -z $REPORT ]] || echo "$REPORT" > "$RUNNER_TEMP/desktop-cloud/results/test-events.jsonl"
echo "$MESSAGE"
exit "${FLUTTER_EXIT:-0}"
""")

    def invoke(self, stage, success=True, **changes):
        result = subprocess.run(["bash", SCRIPT, stage], env={**self.env, **changes}, cwd=self.project,
                                capture_output=True, timeout=15)
        self.assertEqual(result.stdout + result.stderr, b"")
        self.assertEqual(result.returncode == 0, success, stage)

    def test_authenticated_start_test_and_cleanup_are_job_scoped(self):
        self.invoke("start")
        config = (self.cloud / ".env").read_text().splitlines()
        for setting in ("SCHEME=https", "WS_SCHEME=wss", "GOTRUE_JWT_SECRET=synthetic",
                        "API_EXTERNAL_URL=https://localhost", "APPFLOWY_PAGE_HISTORY_ENABLE=true",
                        "APPFLOWY_S3_PRESIGNED_URL_ENDPOINT=https://localhost/minio-api"):
            self.assertIn(setting, config)
        self.assertFalse((self.state / "docker").exists())
        self.assertFalse((self.state / "ca.key").exists())
        self.invoke("test")
        self.invoke("cleanup")
        self.assertFalse(self.state.exists())
        self.assertFalse(self.cloud.exists())
        calls = self.calls.read_text()
        self.assertIn("docker login --username test-user --password-stdin", calls)
        self.assertNotIn("test-password", calls)
        self.assertIn("up -d --no-build --pull never", calls)
        self.assertIn("--dart-define=CLOUD_TEST_SUITE=workspace --dart-define=APPFLOWY_CLOUD_URL=https://localhost", calls)
        self.assertIn("integration_test/desktop/cloud/cloud_runner.dart", calls)
        self.assertIn("dart run pdfrx:remove_wasm_modules --revert", calls)
        self.assertIn("down --volumes --remove-orphans --timeout 0", calls)
        self.assertNotIn("prune", calls)
        self.assertTrue(all(line.startswith("desktop-789: ") for line in calls.splitlines()))

    def test_timeline_demands_self_hosted_image_and_server_info(self):
        self.env.update(TEST_INDEX="timeline", DOCKER_HUB_USERNAME="", DOCKER_HUB_ACCESS_TOKEN="")
        self.invoke("start", success=False, SELF_HOSTED="false")
        override = json.loads((self.cloud / "desktop-timeline-image.compose.json").read_text())
        self.assertEqual(override["services"]["appflowy_cloud"]["image"], "appflowyinc/appflowy_cloud:latest-amd64")
        self.assertNotIn("login", self.calls.read_text())
        self.invoke("test", success=False)
        self.invoke("cleanup")

    def test_failed_pull_disposes_login_and_teardown_failure_still_removes_fixture(self):
        self.invoke("start", success=False, FAIL="pull")
        self.assertFalse((self.state / "docker").exists())
        self.invoke("test", success=False)
        self.invoke("cleanup", success=False, FAIL="teardown")
        self.assertFalse(self.state.exists())
        self.assertFalse(self.cloud.exists())

    def test_incomplete_credentials_fail_closed(self):
        self.invoke("start", success=False, DOCKER_HUB_ACCESS_TOKEN="")
        self.assertFalse((self.state / "docker").exists())
        self.invoke("cleanup")
        self.assertFalse(self.calls.exists())

    def test_cleanup_before_start_and_wrong_tag(self):
        self.invoke("start", success=False, GITHUB_REF_NAME="desktop_flutter_smoke_" + "a" * 64)
        self.invoke("cleanup")
        self.assertFalse(self.calls.exists())
        self.assertFalse(self.cloud.exists())

    def test_broad_tls_binding_fails_before_testing(self):
        self.invoke("start", success=False, BINDING="0.0.0.0:443")
        self.assertNotIn("curl", self.calls.read_text())
        self.invoke("test", success=False)

    def test_anonymous_start_requires_ready_minio(self):
        self.invoke("start", success=False, DOCKER_HUB_USERNAME="", DOCKER_HUB_ACCESS_TOKEN="", FAIL="minio")
        calls = self.calls.read_text()
        self.assertNotIn("login", calls)
        self.assertEqual(calls.count("minio/health/ready"), 30)
        self.invoke("test", success=False)

    def prepare_pdf_suite(self):
        contract = self.project.parent / "rust-lib/integration-test/pdf_export_contract.json"
        contract.parent.mkdir(parents=True)
        contract.write_text(json.dumps({"cloud_ui": {"entrypoint": "pdf_test.dart",
                                                      "required_tests": ["pdf contract"]}}))
        (self.project / "pdf_test.dart").touch()
        self.state.mkdir()
        (self.state / "ready").touch()

    def test_pdf_requires_real_success_events(self):
        self.prepare_pdf_suite()
        for skipped, status in (("false", "0"), ("true", "0"), ("false", "1")):
            with self.subTest(skipped=skipped, status=status):
                self.invoke("test", success=skipped == "false" and status == "0", TEST_INDEX="pdf_export",
                            SKIPPED=skipped, FLUTTER_EXIT=status)
                (self.state / "results").rename(self.state / f"results-{skipped}-{status}")

    def test_workflow_step_lists_the_results_and_nothing_else(self):
        self.prepare_pdf_suite()
        step = next(step for step in yaml.safe_load(WORKFLOW.read_text())["jobs"]["test"]["steps"]
                    if step.get("id") == "cloud_tests")
        result = subprocess.run(["bash", "-eo", "pipefail", "-c", step["run"]], cwd=self.project, timeout=15,
                                env={**self.env, "TEST_INDEX": "pdf_export", "MESSAGE": "private output"},
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8")
        self.assertEqual(result.stdout, "✅ pdf contract (7 s)\n\n🎉 Tests: 1 passed\n")
        self.assertEqual(result.returncode, 0)

    def test_only_known_listener_cleanup_failure_is_tolerated(self):
        self.state.mkdir()
        (self.state / "ready").touch()
        message = ("🎉 2 tests passed.\nunhandled error during finalization of test\n"
                   "PathNotFoundException: Deletion failed /tmp/flutter_test_listener")
        self.invoke("test", MESSAGE=message, FLUTTER_EXIT="1")
        (self.state / "results").rename(self.state / "first")
        self.invoke("test", success=False, MESSAGE=message + "\n❌ case (failed)", FLUTTER_EXIT="1")
        (self.state / "results").rename(self.state / "second")
        # The app ended midway. Flutter's text doesn't tell.
        self.invoke("test", success=False, MESSAGE=message, FLUTTER_EXIT="1",
                    REPORT='{"testID":1,"result":"error","skipped":false,"hidden":false,"type":"testDone","time":9}')


if __name__ == "__main__":
    unittest.main()
