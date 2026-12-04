"""Exercise the public failed-only retry against immutable private run metadata."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import selected_image_build as selected
from request_image_build import API_ROOT, ARTIFACTS, REPOSITORY, WORKFLOW, GitHubAPIError


SOURCE = "a" * 40
BUILDER = "b" * 40
LOCK = "private-image-lock-1234-1"
DIGEST = "sha256:" + "d" * 64
PATH = f"{API_ROOT}/runs/42"


def run(status="completed", conclusion="success", attempt=1):
    repo = {"full_name": REPOSITORY, "private": True}
    return {"id": 42, "path": f".github/workflows/{WORKFLOW}", "event": "workflow_dispatch",
            "display_title": f"CI images 1234-1 ({SOURCE}) [PR #21]", "repository": repo,
            "head_repository": repo, "head_sha": BUILDER, "head_branch": "main",
            "status": status, "conclusion": conclusion, "run_attempt": attempt,
            "html_url": "https://github.com/" + REPOSITORY + "/actions/runs/42"}


class HandoffTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.env = {
            "GITHUB_RUN_ID": "1234", "GITHUB_RUN_ATTEMPT": "2",
            "PRIVATE_BUILD_REQUEST": "1234-1", "PRIVATE_BUILD_RUN_ID": "42",
            "PRIVATE_BUILDER_SHA": BUILDER, "PRIVATE_MANIFEST_NAME": LOCK,
            "PRIVATE_MANIFEST_DIGEST": DIGEST, "SOURCE_SHA": SOURCE, "SOURCE_HAS_AI": "true",
            "IMAGE_WORKFLOW_REF": "main", "PR_NUMBER": "21", "GITHUB_OUTPUT": str(self.root / "output"),
            "GITHUB_STEP_SUMMARY": str(self.root / "summary"),
        }
        self.states = [run()]
        self.artifacts = [
            {"name": name, "id": i, "workflow_run": {"id": 42}, "expired": False,
             "digest": DIGEST, "size_in_bytes": 100}
            for i, name in enumerate(sorted(ARTIFACTS | {LOCK, f"cloud-test-binaries-{SOURCE}", "docker-image-ai"}), 1)
        ]
        self.owner = {"id": 1234, "run_attempt": 1, "status": "completed", "conclusion": "failure",
                      "event": "repository_dispatch", "path": ".github/workflows/cloud_integration_ci.yaml",
                      "display_title": f"[ci-v2 source={REPOSITORY} pr=21 parent=none] Cloud integration"}
        self.merged = False
        self.writes = []
        self.elapsed = 0
        self.post_error = None

    def request(self, method, path):
        if method == "POST":
            self.writes.append(path)
            if self.post_error:
                raise self.post_error
        elif path == PATH:
            return self.states.pop(0) if len(self.states) > 1 else self.states[0]
        elif path.endswith("/runs/42/artifacts?per_page=100"):
            return {"total_count": len(self.artifacts), "artifacts": self.artifacts}
        elif path.endswith("/actions/runs/1234/attempts/1"):
            return self.owner
        elif path.endswith("/pulls/21"):
            return {"state": "closed" if self.merged else "open", "merged": self.merged}
        else:
            self.fail(f"Unexpected read: {path}")

    def sleep(self, seconds):
        self.elapsed += seconds

    def verify(self, wait=None, request=None):
        selected.wait_for_selected(self.env, now=lambda: self.elapsed, wait=wait or self.sleep,
                                   request=request or self.request)

    def test_completed_producer_is_reused_even_after_independent_repair(self):
        self.states = [run(attempt=2)]
        self.owner["conclusion"] = "cancelled"
        self.verify()
        self.assertEqual((self.root / "output").read_text(), "run_id=42\n")
        self.assertEqual(self.writes, [])

    def test_legacy_source_does_not_require_ai(self):
        self.artifacts = [a for a in self.artifacts if a["name"] != "docker-image-ai"]
        with self.assertRaisesRegex(ValueError, "docker-image-ai.*Re-run all jobs"):
            self.verify()
        self.env["SOURCE_HAS_AI"] = "false"
        self.verify()
        self.assertEqual(self.writes, [])

    def test_require_original_manifest_and_every_valid_artifact(self):
        for update in ({"expired": True}, {"digest": "sha256:" + "f" * 64}, {"id": 0},
                       {"workflow_run": {"id": 99}}, {"size_in_bytes": 0}, {"digest": None}):
            with self.subTest(update=update):
                original = next(a for a in self.artifacts if a["name"] == LOCK)
                before = original.copy()
                original.update(update)
                with self.assertRaisesRegex(ValueError, "Re-run all jobs"):
                    self.verify()
                original.update(before)
        self.artifacts.extend([self.artifacts[0]])
        with self.assertRaisesRegex(ValueError, "exactly one"):
            self.verify()
        self.assertEqual(self.writes, [])

    def test_require_same_public_run_and_trusted_source_request_and_builder(self):
        for requested in ("1235-1", "1234-3", "1234-0"):
            with self.subTest(requested=requested), self.assertRaises(ValueError):
                self.env["PRIVATE_BUILD_REQUEST"] = requested
                self.verify()
        self.env["PRIVATE_BUILD_REQUEST"] = "1234-1"
        for field, value in (("display_title", "other request"), ("path", "other.yml"),
                             ("event", "push"), ("head_branch", "other"), ("head_sha", SOURCE)):
            self.states = [dict(run(), **{field: value})]
            with self.subTest(field=field), self.assertRaisesRegex(RuntimeError, "no longer matches"):
                self.verify()
        self.assertEqual(self.writes, [])

    def test_retry_once_then_wait_for_new_completion_even_if_github_shows_stale_attempt(self):
        for error in (None, GitHubAPIError("POST", PATH, status=409),
                      GitHubAPIError("POST", PATH, transport=True)):
            with self.subTest(error=error):
                self.post_error = error
                self.states = [run(conclusion="failure"), run(conclusion="failure"),
                               run("queued", None), run(conclusion="failure"),
                               run("in_progress", None, 2), run(attempt=2)]
                self.verify()
                self.assertEqual(self.writes, [f"{PATH}/rerun-failed-jobs"])
                self.writes.clear()

    def test_failed_build_with_expired_manifest_does_not_start_a_retry(self):
        self.states = [run(conclusion="failure")]
        next(a for a in self.artifacts if a["name"] == LOCK)["expired"] = True
        with self.assertRaisesRegex(ValueError, "Re-run all jobs"):
            self.verify()
        self.assertEqual(self.writes, [])

    def test_ambiguous_mutation_that_never_appears_does_not_dispatch_again(self):
        self.states = [run(conclusion="failure")]
        self.post_error = GitHubAPIError("POST", PATH, transport=True)
        with self.assertRaisesRegex(RuntimeError, "did not confirm"):
            self.verify()
        self.assertEqual(self.writes, [f"{PATH}/rerun-failed-jobs"])
        self.assertEqual(self.elapsed, 180)

    def test_only_retry_a_live_request_whose_owner_failed(self):
        self.states = [run(conclusion="failure")]
        for conclusion in ("cancelled", "timed_out"):
            self.owner["conclusion"] = conclusion
            with self.subTest(conclusion=conclusion), self.assertRaisesRegex(RuntimeError, "Re-run all jobs"):
                self.verify()
        self.owner["conclusion"] = "failure"
        self.merged = True
        with self.assertRaisesRegex(RuntimeError, "PR merged"):
            self.verify()
        self.env["GITHUB_RUN_ATTEMPT"] = "1"
        with self.assertRaisesRegex(RuntimeError, "concluded failure"):
            self.verify()
        self.assertEqual(self.writes, [])

    def test_unavailable_api_does_not_refresh_or_cancel(self):
        def unavailable(method, path):
            if path.endswith("artifacts?per_page=100"):
                raise GitHubAPIError(method, path, status=404)
            return self.request(method, path)
        with self.assertRaises(GitHubAPIError):
            self.verify(request=unavailable)
        self.assertEqual(self.writes, [])

    def test_interrupt_only_cancels_original_private_attempt_owned_by_current_job(self):
        def stop(_):
            raise InterruptedError()
        for public, before, after, cancels in [(2, 1, 1, False), (1, 1, 1, True),
                                               (1, 1, 2, False), (1, 2, 2, False)]:
            self.env["GITHUB_RUN_ATTEMPT"] = str(public)
            self.states = [run("in_progress", None, before), run("queued", None, after)]
            with self.subTest(public=public, before=before, after=after), self.assertRaises(InterruptedError):
                self.verify(wait=stop)
            self.assertEqual(self.writes, [f"{PATH}/cancel"] if cancels else [])
            self.writes.clear()

    def test_manifest_cli_releases_its_owned_build_when_manifest_job_failed(self):
        # Exercise the real CLI/module import path. Both stages must share exception types.
        responses = {"repository": {"private": True}, "list": {"workflow_runs": []},
                     "dispatch": {"workflow_run_id": 42},
                     "run": run("in_progress", None), "artifacts": {"artifacts": []},
                     "jobs": {"jobs": [{"name": "Pin published dependencies for integration tests",
                                         "status": "completed", "conclusion": "failure"}]}}
        (self.root / "data").write_text(json.dumps(responses))
        gh = self.root / "gh"
        gh.write_text(f"#!{sys.executable}\n" + """import json, pathlib, sys
root = pathlib.Path(__file__).parent
verb, path = sys.argv[sys.argv.index('--method')+1:][:2]
if path.endswith('/dispatches'):
    body = json.load(sys.stdin)
    assert body['return_run_details'] is True
    assert body['inputs']['test_features'] == 'ci-test'
with (root / 'calls').open('a') as calls:
    print(verb, path, file=calls)
key = ('dispatch' if path.endswith('/dispatches') else 'list' if '/workflows/' in path else 'artifacts' if '/artifacts?' in path else
       'jobs' if '/jobs?' in path else 'run' if path.endswith('/runs/42') else 'repository')
print('HTTP/2 200 OK\\n')
print(json.dumps(json.loads((root / 'data').read_text())[key]))
""")
        gh.chmod(0o755)
        env = dict(os.environ, **self.env)
        env.update(GITHUB_RUN_ATTEMPT="1", LOCK_PUBLISHED_IMAGES="true", CI_TOOLS_SHA="c" * 40,
                   CLOUD_TEST_FEATURES="ci-test", RUST_TOOLCHAIN="1.98.1",
                   PATH=str(self.root) + os.pathsep + os.environ["PATH"])
        cli = Path(selected.__file__)
        result = subprocess.run([sys.executable, "-B", str(cli), "manifest"], env=env,
                                capture_output=True, text=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ManifestFailed", result.stderr)
        writes = [line for line in (self.root / "calls").read_text().splitlines() if line.startswith("POST")]
        self.assertEqual(writes, [f"POST {API_ROOT}/workflows/{WORKFLOW}/dispatches", f"POST {PATH}/cancel"])
