"""Exercise the persistent runner helper without connecting to a Docker daemon."""
from pathlib import Path
import os
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).with_name("desktop_rust_host.sh")


class DesktopRustHostTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.env = dict(PATH=f"{self.root}:/usr/bin:/bin", HOME=folder.name, RUNNER_TEMP=folder.name,
                        GITHUB_RUN_ID="123", GITHUB_RUN_ATTEMPT="1", RUST_TOOLCHAIN="1.2.3",
                        GITHUB_ENV=str(self.root / "env"), GITHUB_PATH=str(self.root / "path"))
        for name, value in {"id": "1000", "df": "99999999999", "uname": "Linux x86_64",
                            "rustc": "rustc 1.2.3 (test)"}.items():
            self.tool(name, f"echo '{value}'")
        for name in ("cargo", "cargo-clippy", "rustfmt", "dart", "protoc-gen-dart", "psql", "python3"):
            self.tool(name, "exit 0")
        self.tool("docker", """
echo "$@" >> "$HOME/calls"
case "$1 $2" in
  "info --format") echo '["name=rootless"]' ;;
  *" ls") echo "our-$1" ;;
esac""")

    def tool(self, name, command):
        path = self.root / name
        path.write_text("#!/bin/sh\n" + command + "\n")
        path.chmod(0o755)

    def invoke(self, *args, ok=True, **env):
        result = subprocess.run(["bash", SCRIPT, *args], env={**self.env, **env},
                                capture_output=True, text=True)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)

    def test_lint_and_unfinished_setup_never_need_docker(self):
        self.invoke("setup", "lint")
        self.invoke("cleanup")
        self.assertNotIn("DOCKER", (self.root / "env").read_text())
        self.assertFalse((self.root / "calls").exists())

    def test_cleanup_is_limited_to_the_current_project_after_partial_startup(self):
        for group in ("integration_group1", "integration_group2", "other_crates"):
            self.invoke("setup", group)
            env = dict(line.split("=", 1) for line in (self.root / "env").read_text().splitlines())
            project = f"desktop-rust-123-1-{group}"
            self.assertEqual(env["COMPOSE_PROJECT_NAME"], project)
            self.assertEqual(env["DOCKER_HOST"], "unix:///run/user/1000/docker.sock")
            config = self.root / project
            self.assertEqual(env["DOCKER_CONFIG"], str(config))
            self.assertEqual(config.stat().st_mode & 0o777, 0o700)
            credentials = config / "config.json"
            credentials.touch()
            calls = self.root / "calls"
            calls.unlink()
            self.invoke("cleanup", **env)
            self.assertFalse(credentials.exists())
            label = f"--filter label=com.docker.compose.project={project}"
            self.assertEqual(calls.read_text().splitlines(), [
                f"container ls -aq {label}", "container rm -fv -- our-container",
                f"network ls -q {label}", "network rm -- our-network",
                f"volume ls -q {label}", "volume rm -- our-volume",
            ])

    def test_invalid_scope_cannot_delete_credentials_or_call_docker(self):
        self.invoke("setup", "../unsafe", ok=False)
        project = "desktop-rust-123-1-other_crates"
        config = self.root / project
        config.mkdir()
        credentials = config / "config.json"
        credentials.touch()
        for override in ({"GITHUB_RUN_ATTEMPT": "2"}, {"GITHUB_RUN_ID": ".*"},
                         {"DOCKER_CONFIG": str(self.root)}, {"COMPOSE_PROJECT_NAME": "other"}):
            env = dict(COMPOSE_PROJECT_NAME=project, DOCKER_CONFIG=str(config))
            self.invoke("cleanup", ok=False, **{**env, **override})
        self.assertTrue(credentials.exists())
        self.assertFalse((self.root / "calls").exists())

    def test_refuse_rootful_docker(self):
        self.tool("docker", "echo '[]'")
        self.invoke("setup", "integration_group1", ok=False)
        self.assertNotIn("COMPOSE_PROJECT_NAME", (self.root / "env").read_text())


if __name__ == "__main__":
    unittest.main()
