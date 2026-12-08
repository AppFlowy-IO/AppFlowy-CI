"""Exercise the Shared libraries shard runner the way Cargo starts it, without compiling."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import textwrap
import unittest


REPO = Path(__file__).resolve().parents[2]
RUNNER = REPO / ".github/scripts/cloud_member_shard_runner.sh"
MEMBERS = REPO / ".github/scripts/cloud_member_tests.sh"
# Every package the member helper can select, plus one it does not know yet.
PACKAGES = sorted(set(re.findall(r"-p ([a-z0-9-]+)", MEMBERS.read_text())) | {"new-package"})
HEAVY = {"database": 1, "collab-storage": 1, "appflowy-cloud-pages": 2, "server-infra": 2,
         "pdf-exporter": 3}


class CloudMemberShardRunnerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temporary.name)
        # A test executable that records where it ran, with which arguments and under which
        # parent process, and exits with the status it is asked for.
        cls.binary = cls.root / "fake-test-binary"
        cls.binary.write_text(textwrap.dedent("""\
            #!/bin/sh
            printf '%s\\n' "$(basename "$PWD")" >> "$EXECUTED"
            printf '[%s]' "$@"
            printf '\\nparent=%s\\n' "$PPID"
            exit "${FAKE_EXIT:-0}"
            """))
        cls.binary.chmod(0o755)
        for package in PACKAGES:
            (cls.root / "packages" / package).mkdir(parents=True)

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def start(self, package, shard, *args, executed=None, fake_exit=0):
        env = {name: value for name, value in os.environ.items() if name != "CLOUD_MEMBER_SHARD"}
        if shard is not None:
            env["CLOUD_MEMBER_SHARD"] = shard
        env["EXECUTED"] = str(executed or self.root / "unused")
        env["FAKE_EXIT"] = str(fake_exit)
        return subprocess.run([str(RUNNER), *args], cwd=self.root / "packages" / package, env=env,
                              text=True, capture_output=True, timeout=10, check=False)

    def test_cargo_can_start_the_runner_directly(self):
        self.assertTrue(os.access(RUNNER, os.X_OK), "Cargo executes the runner without bash")

    def test_every_package_runs_in_exactly_one_shard_for_any_shard_count(self):
        for count in range(1, 7):
            with self.subTest(count=count):
                executed = self.root / f"executed-{count}"
                for index in range(1, count + 1):
                    for package in PACKAGES:
                        result = self.start(package, f"{index}/{count}", str(self.binary),
                                            executed=executed)
                        self.assertEqual(result.returncode, 0, result.stderr)
                runs = executed.read_text().split()
                self.assertEqual(sorted(runs), PACKAGES)

    def owner(self, package, count):
        executed = self.root / "owner"
        executed.unlink(missing_ok=True)
        owners = []
        for index in range(1, count + 1):
            self.start(package, f"{index}/{count}", str(self.binary), executed=executed)
            if executed.exists():
                owners.append(index)
                executed.unlink()
        self.assertEqual(len(owners), 1, (package, count, owners))
        return owners[0]

    def test_four_shards_spread_the_slowest_packages(self):
        for package in PACKAGES:
            with self.subTest(package=package):
                self.assertEqual(self.owner(package, 4), HEAVY.get(package, 4))

    def test_a_preferred_shard_past_the_count_falls_to_the_last_shard(self):
        self.assertEqual(self.owner("pdf-exporter", 2), 2)
        self.assertEqual(self.owner("database", 2), 1)
        self.assertEqual(self.owner("new-package", 6), 6)
        self.assertEqual({self.owner(package, 1) for package in HEAVY}, {1})

    def test_an_owned_executable_replaces_the_runner_with_its_arguments_and_status(self):
        for status in (0, 101):
            with self.subTest(status=status):
                executed = self.root / f"owned-{status}"
                result = self.start("pdf-exporter", "3/4", str(self.binary), "--test-threads=1",
                                    "two words", "", executed=executed, fake_exit=status)
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertEqual(executed.read_text(), "pdf-exporter\n")
                self.assertEqual(result.stdout.splitlines()[0], "[--test-threads=1][two words][]")
                # exec: the executable's parent is this test, not a shell left waiting for it.
                self.assertIn(f"parent={os.getpid()}", result.stdout)

    def test_another_shards_executable_is_skipped_successfully(self):
        executed = self.root / "skipped"
        result = self.start("pdf-exporter", "1/4", str(self.binary), "--test-threads=1",
                            executed=executed, fake_exit=101)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(executed.exists())
        self.assertEqual(result.stdout,
                         "==> Skipped pdf-exporter's fake-test-binary: "
                         "Shared libraries shard 3/4 runs it\n")

    def test_invalid_shards_are_rejected_without_running_anything(self):
        for shard in (None, "", "0/4", "5/4", "4/0", "1/0", "-1/4", "01/4", "1/04", "1/4/4",
                      " 1/4", "1/4 ", "1/4\n2/4", "a/4", "1.0/4", "1/", "/4", "1:4",
                      "1/99999999999999999999"):
            with self.subTest(shard=shard):
                executed = self.root / "invalid"
                result = self.start("database", shard, str(self.binary), executed=executed)
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertIn("::error::CLOUD_MEMBER_SHARD must be <index>/<count>", result.stderr)
                self.assertFalse(executed.exists())
                self.assertEqual(self.start("database", shard, "--index").returncode, 2)

    def test_index_prints_the_validated_index(self):
        for shard, index in [("1/1", "1"), ("2/4", "2"), ("4/4", "4"), ("12/20", "12")]:
            with self.subTest(shard=shard):
                result = self.start("database", shard, "--index")
                self.assertEqual((result.returncode, result.stdout), (0, f"{index}\n"))

    def test_usage_errors(self):
        for args in [(), ("--index", "extra")]:
            with self.subTest(args=args):
                result = self.start("database", "1/4", *args)
                self.assertEqual(result.returncode, 2)
                self.assertIn("Usage:", result.stderr)


if __name__ == "__main__":
    unittest.main()
