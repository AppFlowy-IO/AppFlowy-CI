"""Exercise the private runner's Compose changes without running Docker."""

from pathlib import Path
import tempfile
import unittest

import yaml

from desktop_rust_fixture import isolate


class DesktopRustFixtureTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "docker-compose-ci.yml"
        self.spec = {
            "services": {
                "nginx": {
                    "ports": ["${NGINX_PORT:-80}:80", "${NGINX_TLS_PORT:-443}:443"],
                    "volumes": ["./nginx.conf:/etc/nginx/nginx.conf"],
                },
                "minio": {"volumes": ["${MINIO_DATA_DIR:-./minio-data}:/data"]},
                "postgres": {
                    "ports": ["5432:5432"],
                    "volumes": ["${SERVER_BACKUP_DIR:-./backup}:/backup:ro", "snapshot:/snapshots"],
                },
                "openldap": {
                    "profiles": ["ldap"],
                    "container_name": "openldap",
                    "ports": ["127.0.0.1:${LDAP_PORT:-1389}:1389"],
                },
            },
            "networks": {
                "shared_network": {"name": "appflowy_network", "driver": "bridge"},
                "cloud_proxy": {"internal": True, "ipam": {"config": [{"subnet": "192.0.2.0/29"}]}},
            },
            "volumes": {"snapshot": None},
        }

    def test_loopback_only_and_project_scoped_resources_including_disabled_profiles(self):
        self.path.write_text(yaml.safe_dump(self.spec))
        isolate(self.root)
        result = yaml.safe_load(self.path.read_text())
        services = result["services"]
        self.assertEqual(services["nginx"]["ports"], ["127.0.0.1:80:80", "127.0.0.1::443"])
        self.assertEqual(services["postgres"]["ports"], ["127.0.0.1:5432:5432"])
        self.assertEqual(services["openldap"]["ports"], ["127.0.0.1:1389:1389"])
        self.assertNotIn("container_name", services["openldap"])
        self.assertEqual(result["networks"]["shared_network"], {"driver": "bridge"})
        self.assertEqual(result["networks"]["cloud_proxy"], self.spec["networks"]["cloud_proxy"])
        self.assertEqual(result["volumes"], {"desktop_minio": {}, "snapshot": None})
        self.assertEqual(services["minio"]["volumes"], ["desktop_minio:/data"])
        self.assertEqual(services["postgres"]["volumes"][1], "snapshot:/snapshots")
        for service, source in (("nginx", "./nginx.conf"), ("postgres", "./backup")):
            mount = services[service]["volumes"][0]
            self.assertEqual(mount["source"], source)
            self.assertTrue(mount["read_only"])
            self.assertFalse(mount["bind"]["create_host_path"])

    def test_unsafe_fixture_changes_fail_before_rewriting_compose(self):
        (self.root / "escape").symlink_to(self.root.parent)
        for section, value in (
            ("services", {"volumes": ["/etc:/data:ro"]}),
            ("services", {"volumes": ["./../other:/data"]}),
            ("services", {"volumes": ["./escape/file:/data"]}),
            ("services", {"volumes": ["${HOST:-/home}:/data"]}),
            ("services", {"volumes": [{"type": "bind", "source": "/tmp", "target": "/data"}]}),
            ("services", {"ports": ["0.0.0.0:80:80"]}),
            ("services", {"network_mode": "host"}),
            ("networks", {"external": True}),
            ("volumes", {"external": True}),
            ("volumes", {"name": "persistent"}),
            ("volumes", {"driver_opts": {"device": "/tmp"}}),
        ):
            with self.subTest(section=section, value=value):
                spec = {**self.spec, section: {**self.spec[section], "other": value}}
                original = yaml.safe_dump(spec)
                self.path.write_text(original)
                with self.assertRaises(ValueError):
                    isolate(self.root)
                self.assertEqual(self.path.read_text(), original)


if __name__ == "__main__":
    unittest.main()
