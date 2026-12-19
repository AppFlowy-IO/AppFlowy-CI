"""Exercise Git's URL matching and the real child-process authentication boundary."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from with_private_cargo_auth import command_environment


ROOT = Path(__file__).resolve().parents[2]
WRAPPER = ROOT / ".github/scripts/with_private_cargo_auth.py"


class PrivateCargoAuthTest(unittest.TestCase):
    def test_desktop_credentials_are_limited_to_client(self):
        environment, credential = command_environment({
            "PATH": os.environ["PATH"], "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "CARGO_GIT_TOKEN": "client-token", "PRESENTATION_CARGO_TOKEN": "unrelated",
        })
        self.assertNotIn("CARGO_GIT_TOKEN", environment)
        self.assertNotIn("PRESENTATION_CARGO_TOKEN", environment)
        # Disabling system and global config still leaves the checkout's local HTTP headers.
        # Query Git in a test-owned repository so the only header comes from the wrapper.
        directory = self.enterContext(tempfile.TemporaryDirectory())
        subprocess.run(["git", "init", "--quiet", directory], check=True, env=environment)
        for repo in ("AppFlowy-Client", "AppFlowy-Client.git", "AppFlowy-Cloud-Premium",
                     "AppFlowy-Client-fork", "AppFlowy-Premium", "AppFlowy-CI"):
            with self.subTest(repo=repo):
                url = f"https://github.com/AppFlowy-IO/{repo}/info/refs"
                run = subprocess.run(["git", "config", "--get-urlmatch", "http.extraheader", url],
                                     cwd=directory, env=environment, text=True, capture_output=True)
                allowed = repo in ("AppFlowy-Client", "AppFlowy-Client.git")
                self.assertEqual(run.returncode, 0 if allowed else 1)
                self.assertEqual(run.stdout.strip(), f"AUTHORIZATION: basic {credential}" if allowed else "")

    def test_git_scopes_the_header_and_keeps_inherited_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "gitconfig"
            config.write_text("[user]\nname = unchanged\n")
            before = config.read_bytes()
            inherited = {
                **os.environ, "CARGO_GIT_TOKEN": "test-token",
                "GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "test.preserved",
                "GIT_CONFIG_VALUE_0": "yes",
            }
            environment, credential = command_environment(inherited)
            self.assertEqual(inherited["GIT_CONFIG_COUNT"], "1")
            self.assertNotIn("CARGO_GIT_TOKEN", environment)
            self.assertEqual(environment["CARGO_NET_GIT_FETCH_WITH_CLI"], "true")
            for url, allowed in [
                ("https://github.com/AppFlowy-IO/AppFlowy-Cloud-Premium.git", False),
                ("https://github.com/AppFlowy-IO/AppFlowy-Client", True),
                ("https://github.com/another-owner/repo", False),
                ("https://github.com/AppFlowy-IO-other/repo", False),
                ("https://github.com.evil.example/AppFlowy-IO/repo", False),
                ("http://github.com/AppFlowy-IO/repo", False),
            ]:
                with self.subTest(url=url):
                    result = subprocess.run(
                        ["git", "config", "--get-urlmatch", "http.extraheader", url],
                        cwd=directory, env=environment, text=True, capture_output=True,
                        check=False,
                    )
                    self.assertEqual(result.returncode, 0 if allowed else 1)
                    self.assertEqual(result.stdout.strip(),
                                     f"AUTHORIZATION: basic {credential}" if allowed else "")
            result = subprocess.check_output(
                ["git", "config", "test.preserved"], cwd=directory, env=environment, text=True)
            self.assertEqual(result.strip(), "yes")
            self.assertEqual(config.read_bytes(), before)

    def test_missing_secret_fails_before_the_child_starts(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "started"
            environment = {**os.environ, "CARGO_GIT_TOKEN": ""}
            result = subprocess.run(
                [sys.executable, str(WRAPPER), sys.executable, "-c",
                 f"from pathlib import Path; Path({str(marker)!r}).touch()"],
                env=environment, text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 1)
            self.assertFalse(marker.exists())

    def test_child_failure_is_preserved_without_logging_the_secret(self):
        environment = {**os.environ, "CARGO_GIT_TOKEN": "test-token",
                       "GITHUB_ACTIONS": "false"}
        result = subprocess.run(
            [sys.executable, str(WRAPPER), sys.executable, "-c", "raise SystemExit(17)"],
            env=environment, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 17)
        self.assertEqual(result.stdout + result.stderr, "")


if __name__ == "__main__":
    unittest.main()
