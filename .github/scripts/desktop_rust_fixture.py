"""Scope the reviewed Desktop fixture to one rootless Docker Compose project."""

from pathlib import Path
import re
import sys

import yaml


def fixture_defaults(value):
    # The reviewed port numbers and bind sources must not be overridable
    # through the host's environment or the fixture's generated .env.
    if not isinstance(value, str):
        raise ValueError("Expected short Compose syntax")
    return re.sub(r"\$\{[A-Z0-9_]+:-([^{}:]+)\}", r"\1", value)


def loopback_port(port):
    match = re.fullmatch(r"(?:127\.0\.0\.1:)?([0-9]+):([0-9]+)", fixture_defaults(port))
    if not match:
        raise ValueError("Unexpected fixture port")
    host, target = match.groups()
    # The Rust tests use HTTP. Never claim host :443 for nginx.
    if target == "443":
        host = ""
    return f"127.0.0.1:{host}:{target}"


def project_mount(root, volumes, mount):
    mount = fixture_defaults(mount)
    match = re.fullmatch(r"([^:]+):(/[^:]+)(?::ro)?", mount)
    if not match:
        raise ValueError("Unexpected fixture mount")
    source, target = match.groups()
    if source in volumes:
        return mount
    if (not re.fullmatch(r"\./[A-Za-z0-9_./-]+", source)
            or ".." in Path(source).parts or not (root / source).resolve().is_relative_to(root)):
        raise ValueError("Expected a fixture-relative bind source or project volume")
    # Some disabled profiles reference files omitted from the fixture. Never
    # let Compose create missing host paths, even if a profile is enabled.
    return {"type": "bind", "source": source, "target": target, "read_only": True,
            "bind": {"create_host_path": False}}


def isolate(root):
    root = root.resolve()
    path = root / "docker-compose-ci.yml"
    spec = yaml.safe_load(path.read_text())
    spec.pop("name", None)
    if set(spec) != {"services", "volumes", "networks"}:
        raise ValueError("Unexpected fixture sections")
    for network in spec["networks"].values():
        network.pop("name", None)
        if network.get("driver", "bridge") != "bridge" or set(network) - {"driver", "internal", "ipam"}:
            raise ValueError("Expected a project bridge network")

    volumes = spec["volumes"]
    for name, options in volumes.items():
        if not re.fullmatch(r"[A-Za-z0-9_]+", name) or options not in (None, {}):
            raise ValueError("Expected an unnamed, project-managed volume")

    # MinIO is the only writable host mount in the published data set.
    services = spec["services"]
    if services["minio"]["volumes"] != ["${MINIO_DATA_DIR:-./minio-data}:/data"]:
        raise ValueError("Unexpected MinIO storage layout")
    volumes["desktop_minio"] = {}
    services["minio"]["volumes"] = ["desktop_minio:/data"]
    for service in services.values():
        if (service.get("network_mode") not in (None, "none")
                or {"volumes_from", "extends", "privileged", "devices"} & service.keys()):
            raise ValueError("Unsupported fixture service configuration")
        service.pop("container_name", None)
        service.pop("build", None)  # This runner uses published images only.
        if "ports" in service:
            service["ports"] = [loopback_port(port) for port in service["ports"]]
        if "volumes" in service:
            service["volumes"] = [project_mount(root, volumes, mount) for mount in service["volumes"]]
    path.write_text(yaml.safe_dump(spec, sort_keys=False))


if __name__ == "__main__":
    isolate(Path(sys.argv[1]))
