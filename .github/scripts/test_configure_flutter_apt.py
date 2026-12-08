"""Exercise APT configuration against disposable files, without root or network."""

import hashlib
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from configure_flutter_apt import (
    ARCHIVES,
    configure_apt,
    fetch,
    prefer_independent_mirror,
    restore_archives,
)

FALLBACK_LINES = (
    "https://mirrors.edge.kernel.org/ubuntu/\tpriority:20\n"
    "https://ftp.osuosl.org/pub/ubuntu/\tpriority:21\n"
)


class FlutterAptConfigurationTest(unittest.TestCase):
    def test_runner_mirrorlist_uses_primary_archive_without_changing_sources(self):
        # GitHub's Ubuntu images select mirrors through this file, rather than
        # embedding the Azure archive URL in sources.list or ubuntu.sources.
        mirrorlist = (
            "http://azure.archive.ubuntu.com/ubuntu/\tpriority:1\n"
            "https://archive.ubuntu.com/ubuntu/\tpriority:2\n"
            "https://security.ubuntu.com/ubuntu/\tpriority:3\n"
        )
        source_layouts = {
            "sources.list": (
                "deb mirror+file:/etc/apt/apt-mirrors.txt noble main universe\n"
                "deb mirror+file:/etc/apt/apt-mirrors.txt noble-security main\n"
            ),
            "sources.list.d/ubuntu.sources": (
                "Types: deb\nURIs: mirror+file:/etc/apt/apt-mirrors.txt\n"
                "Suites: noble noble-updates noble-backports noble-security\n"
                "Components: main universe restricted multiverse\n"
                "Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg\n"
            ),
        }
        for source_name, contents in source_layouts.items():
            with self.subTest(source_name=source_name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source = root / source_name
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_text(contents)
                mirrors = root / "apt-mirrors.txt"
                mirrors.write_text(mirrorlist)
                backup = root / "apt-mirrors.txt.bak"
                backup.write_text(mirrorlist)

                self.assertEqual(configure_apt(root), 1)

                self.assertEqual(source.read_text(), contents)
                self.assertEqual(
                    mirrors.read_text(),
                    mirrorlist.replace(
                        "http://azure.archive.ubuntu.com/",
                        "https://archive.ubuntu.com/",
                    ) + FALLBACK_LINES,
                )
                self.assertEqual(backup.read_text(), mirrorlist)
                self.assertEqual(configure_apt(root), 0)

    def test_resolute_runner_skips_every_regional_ec2_mirror(self):
        # AWS-hosted runners prefer the archive of their own region; us-east-2 and
        # us-west-2 both trickled packages past the 10-minute setup budget.
        for region in ("us-east-2", "us-west-2", "us-east-1", "eu-central-1", "us-gov-west-1"):
            with self.subTest(region=region), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                mirrors = root / "apt-mirrors.txt"
                others = (
                    "https://archive.ubuntu.com/ubuntu/\tpriority:2\n"
                    "https://security.ubuntu.com/ubuntu/\tpriority:3\n"
                )
                mirrors.write_text(f"http://{region}.ec2.archive.ubuntu.com/ubuntu/\tpriority:1\n{others}")
                self.assertEqual(configure_apt(root), 1)
                self.assertEqual(
                    mirrors.read_text(),
                    f"https://archive.ubuntu.com/ubuntu/\tpriority:1\n{others}" + FALLBACK_LINES,
                )
                self.assertEqual(configure_apt(root), 0)

    def test_lookalike_archive_hosts_are_not_rewritten(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mirrors = root / "apt-mirrors.txt"
            original = (
                "https://us-west-2.ec2.archive.ubuntu.com.example/ubuntu/\tpriority:1\n"
                "https://mirror.ec2.archive.ubuntu.com/ubuntu-ports/\tpriority:2\n"
            )
            mirrors.write_text(original)
            self.assertEqual(configure_apt(root), 0)
            self.assertEqual(mirrors.read_text(), original)

    def test_retry_prefers_an_independent_mirror_over_every_canonical_host(self):
        # security.ubuntu.com is served by the same machines as archive.ubuntu.com.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mirrors = root / "apt-mirrors.txt"
            mirrors.write_text(
                "https://archive.ubuntu.com/ubuntu/\tpriority:1\n"
                "https://archive.ubuntu.com/ubuntu/\tpriority:2\n"
                "https://security.ubuntu.com/ubuntu/\tpriority:3\n" + FALLBACK_LINES
            )
            self.assertEqual(prefer_independent_mirror(root), "https://mirrors.edge.kernel.org/ubuntu/")
            self.assertEqual(
                mirrors.read_text(),
                "https://archive.ubuntu.com/ubuntu/\tpriority:22\n"
                "https://archive.ubuntu.com/ubuntu/\tpriority:22\n"
                "https://security.ubuntu.com/ubuntu/\tpriority:22\n" + FALLBACK_LINES,
            )
            # The independent mirrors already lead, so a second call changes nothing.
            self.assertIsNone(prefer_independent_mirror(root))

    def test_retry_needs_a_configured_independent_mirror(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertIsNone(prefer_independent_mirror(root))
            mirrors = root / "apt-mirrors.txt"
            original = "https://archive.ubuntu.com/ubuntu/\tpriority:1\n"
            mirrors.write_text(original)
            self.assertIsNone(prefer_independent_mirror(root))
            self.assertEqual(mirrors.read_text(), original)

    def test_fetch_retries_a_stalled_download_once_on_the_next_mirror(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mirrors = root / "apt-mirrors.txt"
            mirrors.write_text("https://archive.ubuntu.com/ubuntu/\tpriority:1\n" + FALLBACK_LINES)
            stalled, finished = MagicMock(pid=101), MagicMock(pid=102)
            stalled.wait.side_effect = [subprocess.TimeoutExpired("apt-get", 5), -15]
            finished.wait.return_value = 0
            with patch("configure_flutter_apt.subprocess.Popen", side_effect=[stalled, finished]) as popen, \
                    patch("configure_flutter_apt.os.killpg") as killpg:
                self.assertEqual(fetch(["install", "-y", "--download-only", "cmake"], root, seconds=5), 0)
            self.assertEqual(popen.call_count, 2)
            for call in popen.call_args_list:
                self.assertEqual(call.args[0], ["apt-get", "install", "-y", "--download-only", "cmake"])
                self.assertTrue(call.kwargs["start_new_session"])
            self.assertEqual(stalled.wait.call_args_list[0].kwargs, {"timeout": 5})
            # The retry keeps the rest of the step's own timeout.
            self.assertEqual(finished.wait.call_args.kwargs, {"timeout": None})
            killpg.assert_called_once_with(101, signal.SIGTERM)
            self.assertTrue(mirrors.read_text().startswith("https://archive.ubuntu.com/ubuntu/\tpriority:22\n"))

    def test_fetch_fails_after_the_second_mirror_instead_of_retrying_forever(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "apt-mirrors.txt").write_text("https://archive.ubuntu.com/ubuntu/\tpriority:1\n" + FALLBACK_LINES)
            failing = [MagicMock(pid=pid) for pid in (201, 202)]
            for process in failing:
                process.wait.return_value = 100
            with patch("configure_flutter_apt.subprocess.Popen", side_effect=failing) as popen:
                self.assertEqual(fetch(["update"], root, seconds=5), 1)
            self.assertEqual(popen.call_count, 2)

    def test_fetch_without_an_independent_mirror_keeps_the_step_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            failing = MagicMock(pid=301)
            failing.wait.return_value = 100
            with patch("configure_flutter_apt.subprocess.Popen", return_value=failing) as popen:
                self.assertEqual(fetch(["update"], Path(directory), seconds=5), 1)
            popen.assert_called_once()
            # Nothing to retry on, so no earlier deadline than the workflow step's.
            self.assertEqual(failing.wait.call_args.kwargs, {"timeout": None})

    def test_existing_mirror_and_its_priority_are_preserved_without_duplication(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mirrors = root / "apt-mirrors.txt"
            original = ("https://archive.ubuntu.com/ubuntu/\tpriority:1\n"
                        "https://ftp.osuosl.org/pub/ubuntu\tpriority:7")
            mirrors.write_text(original)
            self.assertEqual(configure_apt(root), 1)
            self.assertEqual(mirrors.read_text(), original + "\n" + FALLBACK_LINES.splitlines(keepends=True)[0])
            self.assertEqual(configure_apt(root), 0)

    def test_third_party_only_mirror_file_is_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mirrors = root / "apt-mirrors.txt"
            original = "https://packages.example.invalid/ubuntu/\tpriority:1\n"
            mirrors.write_text(original)
            self.assertEqual(configure_apt(root), 0)
            self.assertEqual(mirrors.read_text(), original)

    def test_legacy_and_deb822_sources_preserve_security_and_vendor_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parts = root / "sources.list.d"
            parts.mkdir()
            sources = {
                root / "sources.list": (
                    "deb http://azure.archive.ubuntu.com/ubuntu noble main universe\n"
                    "deb http://security.ubuntu.com/ubuntu noble-security main\n"
                ),
                parts / "ubuntu.sources": (
                    "Types: deb\nURIs: https://azure.archive.ubuntu.com/ubuntu/\n"
                    "Suites: noble noble-updates noble-backports\n"
                    "Components: main universe restricted multiverse\n"
                    "Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg\n"
                ),
                parts / "vendor.list": (
                    "deb https://storage.googleapis.com/download.dartlang.org/linux/debian stable main\n"
                ),
                parts / "custom.sources": (
                    "URIs: https://azure.archive.ubuntu.com.example/ubuntu\n"
                ),
                parts / "disabled.sources.bak": (
                    "URIs: http://azure.archive.ubuntu.com/ubuntu\n"
                ),
            }
            for path, contents in sources.items():
                path.write_text(contents)

            self.assertEqual(configure_apt(root), 2)
            for path, contents in sources.items():
                expected = contents
                if path.name in ("sources.list", "ubuntu.sources"):
                    expected = contents.replace(
                        "http://azure.archive.ubuntu.com/", "https://archive.ubuntu.com/"
                    ).replace(
                        "https://azure.archive.ubuntu.com/", "https://archive.ubuntu.com/"
                    )
                self.assertEqual(path.read_text(), expected)
            self.assertEqual(configure_apt(root), 0)

    def test_network_only_uses_the_primary_archive_with_the_runners_package_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mirrors = root / "apt-mirrors.txt"
            mirrors.write_text("http://azure.archive.ubuntu.com/ubuntu\n")
            self.assertEqual(configure_apt(root, keep_archives=False), 1)
            self.assertEqual(mirrors.read_text(), "https://archive.ubuntu.com/ubuntu\n" + FALLBACK_LINES)
            config = (root / "apt.conf.d/99zz-appflowy-network").read_text()
            self.assertIn('Acquire::Retries "1"', config)
            self.assertIn('Acquire::https::Timeout "20"', config)
            self.assertNotIn("Dir::Cache::archives", config)
            self.assertNotIn("Keep-Downloaded-Packages", config)

    def test_network_limits_are_applied_even_when_primary_archive_is_already_selected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "apt.conf.d"
            config.mkdir()
            existing = config / "20existing"
            existing.write_text('Acquire::Languages "none";\n')
            self.assertEqual(configure_apt(root), 0)
            limits = (config / "99zz-appflowy-network").read_text()
            for option in (
                'Acquire::Retries "1";',
                'Acquire::http::Timeout "20";',
                'Acquire::https::Timeout "20";',
                f'Dir::Cache::archives "{ARCHIVES}";',
                'APT::Keep-Downloaded-Packages "true";',
            ):
                self.assertIn(option, limits)
            self.assertEqual(existing.read_text(), 'Acquire::Languages "none";\n')

    def test_restore_uses_current_index_hash_and_name_for_each_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            seed, target = root / "seed", root / "apt"
            seed.mkdir()
            target.mkdir()
            contents = b"published package"
            checksum = hashlib.sha256(contents).hexdigest()
            current = "media_2%3a1.0+dfsg_amd64.deb"
            stale = "dependency_1_all.deb"
            corrupt = "audio_1_amd64.deb"
            link = "alias_1_all.deb"
            (seed / current).write_bytes(contents)
            (seed / stale).write_bytes(contents)
            (seed / corrupt).write_bytes(b"X" * len(contents))
            (seed / link).symlink_to(seed / current)
            (seed / "-option_1_all.deb").write_bytes(contents)
            records = [f"'https://archive.example/pkg' {name} {len(contents)} SHA256:{checksum}"
                       for name in (current, "dependency_2_all.deb", corrupt, link, "../outside.deb")]
            with patch("configure_flutter_apt.subprocess.run") as apt:
                apt.return_value = subprocess.CompletedProcess([], 0, "\n".join(records))
                self.assertEqual(restore_archives(seed, target), 1)
                cmd = apt.call_args.args[0]
                self.assertEqual(cmd[-3:], ["audio:amd64", "dependency:all", "media:amd64"])
                self.assertIn("--print-uris", cmd)
                self.assertIn("Acquire::ForceHash=SHA256", cmd)
            self.assertEqual(list(target.iterdir()), [target / current])
            self.assertEqual((target / current).read_bytes(), contents)
            self.assertFalse((root / "outside.deb").exists())

    def test_restore_requests_the_dpkg_architecture_of_variant_archives(self):
        # Ubuntu 26.04 runners select amd64v3 builds and APT stores them as
        # <name>_<version>_amd64v3.deb, but `apt-get download` only knows amd64.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            seed, target = root / "seed", root / "apt"
            seed.mkdir()
            target.mkdir()
            table = root / "varianttable"
            table.write_text("# <variant> <arch> <flags>\namd64v3     amd64  lm,cmov,avx2\n")
            contents = {
                "bsdutils_1%3a2.41.3-3ubuntu2.4_amd64v3.deb": b"variant build",
                "cmake-data_4.2.3-2ubuntu2_all.deb": b"architecture independent",
                "libsndio7.0_1.10.0-0.2_amd64.deb": b"baseline build",
            }
            records = []
            for name, data in contents.items():
                (seed / name).write_bytes(data)
                records.append(f"'https://archive.example/{name}' {name} {len(data)} "
                               f"SHA256:{hashlib.sha256(data).hexdigest()}")
            with patch("configure_flutter_apt.subprocess.run") as apt:
                apt.return_value = subprocess.CompletedProcess([], 0, "\n".join(records), "")
                self.assertEqual(restore_archives(seed, target, variant_table=table), 3)
                self.assertEqual(apt.call_args.args[0][-3:],
                                 ["bsdutils:amd64", "cmake-data:all", "libsndio7.0:amd64"])
            self.assertEqual(sorted(path.name for path in target.iterdir()), sorted(contents))

    def test_restore_skips_only_packages_missing_from_the_index(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            seed, target = root / "seed", root / "apt"
            seed.mkdir()
            target.mkdir()
            data = b"still published"
            (seed / "kept_1_amd64.deb").write_bytes(data)
            (seed / "removed_1_amd64.deb").write_bytes(b"gone")
            record = f"'https://archive.example/k' kept_1_amd64.deb {len(data)} SHA256:{hashlib.sha256(data).hexdigest()}"
            (seed / "virtual_1_amd64.deb").write_bytes(b"no candidate")
            with patch("configure_flutter_apt.subprocess.run") as apt:
                apt.side_effect = [
                    subprocess.CompletedProcess([], 100, "", (
                        "E: Unable to locate package removed:amd64\n"
                        "E: Can't select candidate version from package virtual as it has no candidate\n"
                    )),
                    subprocess.CompletedProcess([], 0, record, ""),
                ]
                self.assertEqual(restore_archives(seed, target, variant_table=root / "none"), 1)
                self.assertEqual(apt.call_args.args[0][-1:], ["kept:amd64"])
            self.assertEqual([path.name for path in target.iterdir()], ["kept_1_amd64.deb"])

    def test_empty_seed_and_changed_distribution_fall_back_to_normal_apt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch("configure_flutter_apt.subprocess.run") as apt:
                self.assertEqual(restore_archives(root / "missing", root), 0)
                apt.assert_not_called()
                (root / "removed_1_amd64.deb").write_bytes(b"old")
                apt.return_value = subprocess.CompletedProcess([], 100, "")
                self.assertEqual(restore_archives(root, root), 0)

    def test_command_refuses_to_change_a_local_development_environment(self):
        script = Path(__file__).with_name("configure_flutter_apt.py")
        for github_actions, runner_os in (("false", "Linux"), ("true", "macOS")):
            with self.subTest(github_actions=github_actions, runner_os=runner_os):
                result = subprocess.run(
                    ["python3", "-B", str(script)],
                    env={**os.environ, "GITHUB_ACTIONS": github_actions, "RUNNER_OS": runner_os},
                    capture_output=True, text=True, timeout=5,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("only for GitHub Linux runners", result.stderr)
