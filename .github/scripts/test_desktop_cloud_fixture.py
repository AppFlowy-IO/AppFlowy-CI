"""Exercise fixture installation with a local archive and fake registry credentials."""

import hashlib
from io import BytesIO
import os
from pathlib import Path
import stat
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import yaml

import desktop_cloud_fixture as fixture


class DesktopCloudFixtureTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = self.root / ".github/desktop-ci"
        self.config.mkdir(parents=True)
        self.template = self.config / "cloud.env.template"
        self.template.write_text("FQDN=localhost\n")
        self.archive = self.root / "fixture.tar"
        self.target = self.root / ".mobile-cloud"

    def bundle(self, extra=None):
        with tarfile.open(self.archive, "w") as stream:
            for name in ("docker-compose-ci.yml", "nginx/nginx.conf", "docker/postgres/init/restore.sh",
                         "backup/af_server_20250101.zip", "fixture-revision"):
                file = tarfile.TarInfo(name)
                file.size = 40
                if name.endswith(".sh"):
                    file.mode = 0o755
                stream.addfile(file, BytesIO(b"a" * 40))
            if extra is not None:
                stream.addfile(extra)
        return hashlib.sha256(self.archive.read_bytes()).hexdigest()

    def test_fetches_only_the_pinned_blob_and_keeps_credentials_out_of_child_environment(self):
        digest = self.bundle()
        (self.config / "fixture.sha256").write_text(digest + "\n")

        def run(args, **kwargs):
            self.assertNotIn("PACKAGE_TOKEN", os.environ)
            if args[0] == "openssl":
                self.assertNotIn("input", kwargs)
                return
            self.assertEqual(args[:3], ["oras", "blob", "fetch"])
            self.assertEqual(args[-1], f"{fixture.PACKAGE}@sha256:{digest}")
            self.assertNotIn("fixture-password", str(args))
            self.assertEqual(kwargs["input"], b"fixture-password")
            Path(args[args.index("--output") + 1]).write_bytes(self.archive.read_bytes())

        environment = {"GITHUB_WORKSPACE": str(self.root), "RUNNER_TEMP": str(self.root),
                       "GITHUB_ACTOR": "test", "PACKAGE_TOKEN": "fixture-password"}
        with patch.dict(os.environ, environment, clear=True), patch.object(fixture.subprocess, "run", run):
            fixture.main(self.target.name)
        self.assertTrue(os.access(self.target / "docker/postgres/init/restore.sh", os.X_OK))
        env = self.target / "deploy.env"
        self.assertEqual(stat.S_IMODE(env.stat().st_mode), 0o600)
        self.assertRegex(env.read_text(), r"^FQDN=localhost\nGOTRUE_JWT_SECRET=[a-f0-9]{64}\n$")
        self.assertFalse((self.target / ".env").exists())

    def test_digest_mismatch_and_existing_destination_fail_before_extraction(self):
        digest = self.bundle()
        with self.assertRaisesRegex(ValueError, "digest"):
            fixture.install(self.archive, "0" * 64, self.target, self.template)
        self.assertFalse(self.target.exists())
        self.target.mkdir()
        with self.assertRaises(FileExistsError):
            fixture.install(self.archive, digest, self.target, self.template)
        self.assertEqual(list(self.target.iterdir()), [])

    def test_paths_cannot_escape_the_new_project(self):
        for index, extra in enumerate((tarfile.TarInfo("../escape"), tarfile.TarInfo("/escape"),
                                       tarfile.TarInfo("link"))):
            if extra.name == "link":
                extra.type = tarfile.SYMTYPE
                extra.linkname = "../escape"
            with self.subTest(name=extra.name), self.assertRaisesRegex(ValueError, "Unsafe"):
                fixture.install(self.archive, self.bundle(extra), self.root / str(index), self.template)
        self.assertFalse((self.root / "escape").exists())

    def test_normal_runs_have_no_server_checkout_or_server_credentials(self):
        action = Path(__file__).resolve().parents[1] / "actions/desktop-cloud-fixture/action.yml"
        setup, download, checkout = yaml.safe_load(action.read_text())["runs"]["steps"]
        for step in (setup, download):
            self.assertEqual(step["if"], "inputs.cloud-source-sha == ''")
            self.assertNotIn("cloud-token", str(step))
        self.assertEqual(download["env"]["PACKAGE_TOKEN"], "${{ github.token }}")
        self.assertEqual(checkout["if"], "inputs.cloud-source-sha != ''")
        self.assertEqual(checkout["with"]["ref"], "${{ inputs.cloud-source-sha }}")
        self.assertEqual(checkout["with"]["token"], "${{ inputs.cloud-token }}")
        self.assertFalse(checkout["with"]["persist-credentials"])


if __name__ == "__main__":
    unittest.main()
