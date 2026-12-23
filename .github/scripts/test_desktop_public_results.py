"""List test results from Flutter's records while a step hides the rest of its output."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import unittest


SCRIPT = Path(__file__).resolve().with_name("desktop_public_results.py")


def suite(key, path):
    return {"type": "suite", "suite": {"id": key, "platform": "vm", "path": str(path)}}


def start(key, name, suite=0, time=1000):
    return {"type": "testStart", "test": {"id": key, "name": name, "suiteID": suite, "groupIDs": []}, "time": time}


def done(key, result="success", hidden=False, skipped=False, time=1400):
    return {"type": "testDone", "testID": key, "result": result, "hidden": hidden, "skipped": skipped, "time": time}


def error(key):
    return {"type": "error", "testID": key, "error": "private error", "stackTrace": "private trace"}


def message(key, text):
    return {"type": "print", "testID": key, "messageType": "print", "message": text}


class PublicResultsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="flutter results ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def write(self, *records, report="events.jsonl"):
        with (self.root / report).open("a") as stream:
            stream.writelines(json.dumps(record) + "\n" for record in records)

    def step(self, tests, reports="events.jsonl"):
        """Run tests like a step of the public workflow: only the list of results is printed."""
        script = f'"$0" -I -B "$1" {reports} $$ &\nexec >private.log 2>&1\necho private\n{tests}'
        step = subprocess.Popen(["bash", "-e", "-c", script, sys.executable, SCRIPT], cwd=self.root,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8",
                                start_new_session=True)
        self.addCleanup(step.wait)
        self.addCleanup(step.stdout.close)
        limit = threading.Timer(30, os.killpg, (step.pid, signal.SIGKILL))
        limit.start()
        self.addCleanup(limit.cancel)
        return step

    def test_lists_every_test_with_its_final_result(self):
        self.write(
            suite(0, self.root / "test/a_test.dart"),
            start(1, f"loading {self.root}/test/a_test.dart"), done(1, hidden=True),
            start(2, "group (setUpAll)"), message(2, "private output"), done(2, hidden=True),
            start(3, "group passes"), message(3, "❌ private output"), done(3, time=13400),
            start(4, "group fails"), error(4), message(4, "Retry: group fails"), error(4), done(4, "failure"),
            start(5, "group needs a retry"), error(5), message(5, "Retry: group needs a retry"), done(5, time=62000),
            start(6, "group is skipped"), message(6, "Skip: private reason"), done(6, skipped=True),
            start(7, "::error::a name\n  with ##[error]commands"), error(7), message(7, "Retry: "), done(7),
            error(3), error(3),
            suite(8, self.root / "test/b_test.dart"),
            start(9, f"loading {self.root}/test/b_test.dart", 8), error(9), done(9, "error"),
            suite(10, self.root / "integration_test/desktop_runner_1.dart"),
            start(11, "a test in a runner for many files", 10), done(11),
            {"type": "done", "success": False},
        )
        step = self.step("exit 7")
        self.assertEqual(step.stdout.read().splitlines(), [
            "✅ test/a_test.dart: group passes (12 s)",
            "❌ test/a_test.dart: group fails (failed)",
            "✅ test/a_test.dart: group needs a retry (61 s, passed on try 2)",
            "⏭️ test/a_test.dart: group is skipped (skipped)",
            "✅ test/a_test.dart: ::error::a name with [error]commands (passed on try 2)",
            "❌ test/a_test.dart: group passes (failed after its end)",
            "❌ loading test/b_test.dart (failed)",
            "✅ a test in a runner for many files",
            "",
            "❌ Tests: 3 passed, 3 failed, 1 skipped",
            "❌ test/a_test.dart: group passes",
            "❌ test/a_test.dart: group fails",
            "❌ loading test/b_test.dart",
        ])
        self.assertEqual(step.wait(), 7)

    def test_an_app_that_ends_midway_fails_only_its_current_test(self):
        # Flutter 3.44 writes these records when the app crashes in the second test.
        self.write(
            suite(0, "integration_test/runner.dart"),
            start(1, "first"), done(1),
            start(2, "second"), message(2, "private output"), done(2, "error"),
            start(3, "third"), done(3, "error"),
            start(4, "fourth"), done(4, "error"),
            {"type": "done", "success": False},
        )
        self.assertEqual(self.step("exit 1").stdout.read(), "✅ first\n❌ second (failed, the app ended)\n\n"
                         "❌ Tests: 1 passed, 1 failed, 2 not run\n❌ second\n")

    def test_two_apps_at_a_time_share_one_list(self):
        both = "events-1.jsonl events-2.jsonl"
        step = self.step("while [[ ! -e finished ]]; do sleep 0.1; done; exit 1", both)
        # Each report counts its tests from zero.
        path = "integration_test/runner.dart"
        self.write(suite(0, path), start(1, "first"), done(1), start(2, "second"), report="events-1.jsonl")
        self.assertEqual(step.stdout.readline(), "✅ first\n")
        self.write(suite(0, path), start(1, "third"), error(1), done(1, "failure"), start(2, "fourth"), done(2),
                   start(3, "fifth"), done(3), {"type": "done", "success": False}, report="events-2.jsonl")
        self.assertEqual([step.stdout.readline() for _ in range(3)], ["❌ third (failed)\n", "✅ fourth\n", "✅ fifth\n"])
        self.assertIsNone(step.poll())
        self.write(done(2, "error"), start(3, "sixth"), done(3, "error"), {"type": "done", "success": False},
                   report="events-1.jsonl")
        (self.root / "finished").touch()
        self.assertEqual(step.stdout.read(), "❌ second (failed, the app ended)\n\n"
                         "❌ Tests: 3 passed, 2 failed, 1 not run\n❌ third\n❌ second\n")

    def test_results_appear_at_once_and_a_stopped_step_names_the_running_test(self):
        step = self.step("while :; do sleep 0.1; done")
        self.write(suite(0, "integration_test/runner.dart"), start(1, "first"), done(1), start(2, "second"))
        self.assertEqual(step.stdout.readline(), "✅ first\n")
        self.assertIsNone(step.poll())
        with (self.root / "events.jsonl").open("a") as report:
            report.write('{"type": "print", "message": "private')
        # GitHub ends the shell like this at a step's time limit.
        step.terminate()
        self.assertEqual(step.stdout.read(), "⏳ second (did not finish)\n\n"
                         "❌ Tests: 1 passed, 1 unfinished\n⏳ second\n")

    def test_successful_and_missing_reports_have_a_plain_total(self):
        self.assertEqual(self.step("exit 1").stdout.read(), "\n❌ Tests: none ran\n")
        self.write(suite(0, "integration_test/runner.dart"), start(1, "first"), done(1),
                   {"type": "done", "success": True})
        self.assertEqual(self.step("exit 0").stdout.read(), "✅ first\n\n🎉 Tests: 1 passed\n")

    def test_unexpected_records_are_not_quoted(self):
        for record in ('{"private": 1}', '{"private"', '{"type": "testDone", "testID": "private"}'):
            with self.subTest(record=record):
                (self.root / "events.jsonl").write_text(record + "\n")
                self.assertEqual(self.step("exit 0").stdout.read(), "Test results unavailable\n")


if __name__ == "__main__":
    unittest.main()
