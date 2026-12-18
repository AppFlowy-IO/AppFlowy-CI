"""Pull pinned dependencies and approved public fixtures on the runner with temporary Docker Hub credentials."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


def references(lock, selected):
    services = lock["services"]
    refs = []
    for name in selected or services:
        record = services[name]
        image = record["image"]
        if (set(record) != {"image", "pull_policy"} or record["pull_policy"] != "never" or
                not re.fullmatch(r"(?:docker\.io/)?(?:appflowyinc/[a-z0-9_.-]+|clickhouse/clickhouse-server)"
                                 r"(?::[\w.-]+)?@sha256:[0-9a-f]{64}", image)):
            raise ValueError("Unexpected private dependency manifest entry")
        refs.append(image)
    return refs


# Compose files are source inputs. Only these public Hub repositories may be
# preloaded without a digest. They can never replace a locked service or build.
FIXTURE_IMAGE = re.compile(
    r"(?:docker\.io/)?(?:(?:library/)?(?:alpine|nginx|postgres|python|redis)|"
    r"pgvector/pgvector|axllent/mailpit|bitnamilegacy/openldap)"
    r"(?::[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127})?(?:@sha256:[0-9a-f]{64})?"
)


def compose_fixtures(services, locked):
    return {name: {"image": spec["image"], "pull_policy": "never"}
            for name, spec in services.items()
            if name not in locked and "build" not in spec
            and re.fullmatch(r"[a-zA-Z0-9._-]+", name)
            and FIXTURE_IMAGE.fullmatch(spec.get("image", ""))}


def pull_images(images, username, token):
    # Docker writes its login to this directory. Only trusted pulls run while it exists.
    # Child processes receive no registry secret variables. Never log Docker diagnostics
    # containing registry references, bearer URLs or authentication material.
    env = {key: os.environ[key] for key in ("HOME", "PATH", "RUNNER_TEMP", "DOCKER_DEFAULT_PLATFORM") if key in os.environ}
    if not username or not token:
        raise ValueError("Missing Docker Hub credentials")
    with tempfile.TemporaryDirectory(prefix="cloud-registry-", dir=env["RUNNER_TEMP"]) as config:
        docker = ["docker", "--config", config]
        def invoke(command, stdin=None):
            result = subprocess.run(docker + command, input=stdin, text=True, env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300)
            if result.returncode:
                raise RuntimeError("Authenticated dependency preparation failed")
        Path(config, "config.json").write_text('{"auths":{"https://index.docker.io/v1/":{}}}')
        try:
            invoke(["login", "--username", username, "--password-stdin"], token + "\n")
            with ThreadPoolExecutor(max_workers=3) as pool:
                list(pool.map(lambda image: invoke(["pull", "--quiet", image]), images))
        finally:
            subprocess.run(docker + ["logout"], env=env, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=30, check=False)


def compose_tags(services, pinned, configured):
    # Older outage wrappers read only the source Compose file. Give that fixture's local
    # daemon the aliases Compose expects, without replacing a different repository's image.
    tags = []
    for service, image in zip(services, pinned, strict=True):
        expected = image.removeprefix("docker.io/").split("@")[0].split(":")[0]
        tag = configured[service]["image"].removeprefix("docker.io/")
        if not re.fullmatch(re.escape(expected) + r":[\w.-]+", tag):
            raise ValueError("Dependency tag and pinned image belong to different repositories")
        tags.append((image, tag))
    return tags


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lock", type=Path)
    parser.add_argument("--fixture", choices=("redis:7-alpine", "redis:7.2.15"))
    parser.add_argument("--compose-fixtures", action="store_true")
    parser.add_argument("--compose-tags", action="store_true",
                        help="Also load the source Compose aliases for a historical outage fixture")
    parser.add_argument("services", nargs="*")
    args = parser.parse_args()
    username = os.environ.pop("REGISTRY_USER")
    token = os.environ.pop("REGISTRY_TOKEN")
    refs = []
    if args.fixture:
        refs.append(args.fixture)
    if not args.lock:
        if not args.fixture or args.services or args.compose_tags or args.compose_fixtures:
            raise ValueError("Missing dependency manifest")
        pull_images(refs, username, token)
        return
    lock = json.loads(args.lock.read_text())
    refs.extend(references(lock, args.services))
    if os.environ.get("AI_IMAGE_FROM_SOURCE") == "false" and not args.services:
        # Historical sources use a fixed standalone release when the private builder has no AI archive.
        env = dict(os.environ, APPFLOWY_AI_VERSION="0.13.2-amd64")
        data = subprocess.check_output(["docker", "compose", "--env-file", "deploy.env", "-f",
                                       "docker-compose-ci.yml", "config", "--no-env-resolution",
                                       "--format", "json"], env=env, stderr=subprocess.DEVNULL)
        ai = json.loads(data)["services"].get("ai")
        if ai:
            image = ai["image"]
            if not re.fullmatch(r"(?:docker\.io/)?appflowyinc/[a-z0-9_.-]+:0\.13\.2-amd64", image):
                raise ValueError("Unexpected historical AI release")
            refs.append(image)
    aliases = []
    if args.compose_tags and args.fixture:
        raise ValueError("Cannot tag a standalone fixture")
    if args.compose_tags:
        if not args.services:
            raise ValueError("Compose aliases require an explicit service list")
        data = subprocess.check_output(["docker", "compose", "--env-file", "deploy.env", "-f",
                                        "docker-compose-ci.yml", "config", "--no-env-resolution",
                                        "--format", "json"], stderr=subprocess.DEVNULL)
        aliases = compose_tags(args.services, refs, json.loads(data)["services"])
    if args.compose_fixtures:
        # Render the same profiles as the subsequent startup, before logging in.
        data = subprocess.check_output(["docker", "compose", "-f", "docker-compose-ci.yml",
                                        "config", "--no-env-resolution", "--format", "json"],
                                       stderr=subprocess.DEVNULL, timeout=60)
        fixtures = compose_fixtures(json.loads(data)["services"], lock["services"])
        refs.extend(dict.fromkeys(service["image"] for service in fixtures.values()))
    pull_images(refs, username, token)
    if args.compose_fixtures:
        # Keep the verified dependency lock intact. Compose otherwise pulls
        # untagged and latest fixtures again after the temporary login is gone.
        override = Path(os.environ["RUNNER_TEMP"], "hub-fixtures.json")
        override.write_text(json.dumps({"services": fixtures}))
    for image, tag in aliases:
        subprocess.run(["docker", "tag", image, tag], check=True, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)
    print(f"Prepared {len(refs)} published dependencies on the ephemeral runner.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, KeyError, ValueError, RuntimeError, subprocess.SubprocessError):
        raise SystemExit("::error::Could not prepare the private dependency images")
