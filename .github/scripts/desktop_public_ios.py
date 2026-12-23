"""Run the four public iOS jobs without a source checkout or published test logs."""

import base64
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mobile_row_cloud
import start_mobile_cloud


def run(*command, cwd, timeout):
    # A hung simulator test must not leave a Flutter process driving the device
    # while the next suite runs. Composite actions have no per-step timeout.
    with subprocess.Popen(command, cwd=cwd, start_new_session=True) as proc:
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            raise
        if code:
            raise SystemExit(code)


def configure_docker(temp):
    root = temp / "appflowy-macos-docker"
    os.environ.pop("DOCKER_CONTEXT", None)
    os.environ.update(
        DOCKER_HOST=f"unix://{root}/colima/default/docker.sock",
        DOCKER_CONFIG=str(root / "docker"),
        COMPOSE_PROJECT_NAME="ios-row-" + os.environ["GITHUB_RUN_ID"],
        COMPOSE_PARALLEL_LIMIT="2",
        MINIO_DATA_DIR=str(temp / "mobile-row-cloud-minio"),
        NGINX_PORT="127.0.0.1:80", NGINX_TLS_PORT="127.0.0.1:443",
        APPFLOWY_CLOUD_VERSION="latest-amd64", APPFLOWY_WORKER_VERSION="latest-amd64",
        APPFLOWY_HISTORY_VERSION="latest-amd64", APPFLOWY_ADMIN_FRONTEND_VERSION="latest-amd64",
    )


def prepare_images(temp, desktop, username, password):
    cloud = temp / "cloud"
    mobile_row_cloud.prepare(cloud, desktop, temp)
    Path(os.environ["MINIO_DATA_DIR"]).mkdir()
    # Never let Docker store registry credentials in the macOS Keychain.
    # Only the pinned Compose plugin and this pull see the isolated config.
    config = Path(os.environ["DOCKER_CONFIG"])
    with tempfile.TemporaryDirectory(dir=temp) as directory:
        os.environ["DOCKER_CONFIG"] = directory
        (Path(directory) / "cli-plugins").symlink_to(config / "cli-plugins", target_is_directory=True)
        if username or password:
            if not (username and password):
                raise ValueError("Incomplete registry credentials")
            auth = base64.b64encode(f"{username}:{password}".encode()).decode()
            (Path(directory) / "config.json").write_text(json.dumps({
                "auths": {"https://index.docker.io/v1/": {"auth": auth}},
            }))
        code = start_mobile_cloud.start(cloud, temp / "mobile-pull", pull_only=True)
        if code:
            raise SystemExit(code)
    (temp / "mobile-pull/complete").touch()


def services(temp):
    if not (temp / "mobile-pull/complete").is_file():
        raise ValueError("Missing verified images")
    (temp / "mobile-pull/compose").touch()
    run(*start_mobile_cloud.COMPOSE, "up", "-d", "--no-build", "--pull", "never",
        cwd=temp / "cloud", timeout=900)
    for attempt in range(60):
        if all(subprocess.call(["curl", "--disable", "--noproxy", "*", "-fsS", "--max-time", "2", url]) == 0
               for url in ("http://localhost/api/health", "http://localhost:9000/minio/health/ready")):
            (temp / "mobile-pull/ready").touch()
            return
        time.sleep(5)
    raise RuntimeError("Cloud readiness failed")


def cleanup(temp):
    try:
        if (temp / "mobile-pull/compose").is_file():
            run(*start_mobile_cloud.COMPOSE, "down", "--volumes", "--remove-orphans",
                cwd=temp / "cloud", timeout=240)
    finally:
        (temp / "mobile-row-cloud-defines.json").unlink(missing_ok=True)
        for name in ("mobile-pull", "cloud", "mobile-row-cloud-minio"):
            if (temp / name).exists():
                shutil.rmtree(temp / name)


def simulator(stage, index, app, temp):
    intel = index == "4"
    local = f"integration_test/mobile_runner_{index}.dart"
    override = temp / "mobile-intel-simulator.xcconfig"
    if stage == "prepare":
        for library in ("packages/appflowy_backend/ios/libdart_ffi.a",
                        "packages/super_native_extensions/ios/libsuper_native_extensions.a"):
            # Xcode 27 can parse a second architecture as another input file.
            for arch in ("arm64", "x86_64"):
                run("xcrun", "lipo", library, "-verify_arch", arch, cwd=app, timeout=30)
        if intel:
            with override.open("x") as out:
                out.write("ARCHS[sdk=iphonesimulator*] = x86_64\n"
                          "EXCLUDED_ARCHS[sdk=iphonesimulator*] = i386 arm64\n")
        run("bash", Path(__file__).with_name("desktop_public_pub.sh"), cwd=app, timeout=13 * 60)
        return

    device = os.environ["DEVICE_UDID"]
    if not device:
        raise ValueError("Missing simulator")
    if intel:
        os.environ["XCODE_XCCONFIG_FILE"] = str(override)
    report = f"--file-reporter=json:{temp}/ios-{stage}-events.jsonl"
    if stage == "build":
        # The Intel prebuild must match the integration target and simulator.
        target = ["--target", local, "-d", device] if intel else []
        run("flutter", "build", "ios", "--simulator", "--debug", "--no-pub", *target,
            cwd=app, timeout=90 * 60)
    elif stage == "local":
        run("flutter", "test", local, "-d", device, "--no-pub", report, cwd=app, timeout=60 * 60)
    elif stage == "cloud" and intel and (temp / "mobile-pull/ready").is_file():
        run("flutter", "test", mobile_row_cloud.ROW_PAGE_TEST, "-d", device, "--no-pub", report,
            f"--dart-define-from-file={temp}/mobile-row-cloud-defines.json", cwd=app, timeout=20 * 60)
    else:
        raise ValueError("Invalid iOS test stage")


def main(stage):
    os.umask(0o077)
    env = os.environ
    index = env["TEST_INDEX"]
    temp = Path(env["RUNNER_TEMP"])
    desktop = Path(env["GITHUB_WORKSPACE"]) / "desktop"
    if (env["GITHUB_ACTIONS"] != "true" or env["RUNNER_ENVIRONMENT"] != "github-hosted"
            or env["RUNNER_OS"] != "macOS" or env["GITHUB_REPOSITORY"] != "AppFlowy-IO/AppFlowy-CI"
            or not re.fullmatch(r"desktop_flutter_test_[a-f0-9]{64}", env["GITHUB_REF_NAME"])
            or not re.fullmatch(r"[0-9]+", env["GITHUB_RUN_ID"]) or not re.fullmatch("[1-4]", index)
            or not temp.is_absolute() or temp.resolve() == Path("/")
            or platform.machine() != ("x86_64" if index == "4" else "arm64")):
        raise ValueError("Unexpected iOS worker")
    username = env.pop("DOCKER_HUB_USERNAME", "")
    password = env.pop("DOCKER_HUB_ACCESS_TOKEN", "")
    for key in ("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_URL", "GITHUB_ENV",
                "GITHUB_OUTPUT", "GITHUB_PATH", "GITHUB_STEP_SUMMARY", "AI_OPENAI_API_KEY", "CI_OPENAI_API_KEY"):
        env.pop(key, None)
    if index == "4" and stage in ("cloud-start", "services", "cleanup"):
        configure_docker(temp)
        if stage == "cloud-start":
            prepare_images(temp, desktop, username, password)
        elif stage == "services":
            services(temp)
        else:
            cleanup(temp)
    else:
        simulator(stage, index, desktop / "frontend/appflowy_flutter", temp)


if __name__ == "__main__":
    # GitHub only gets the stage name and exit status, even on setup failure.
    with open(os.devnull, "wb") as sink:
        os.dup2(sink.fileno(), 1)
        os.dup2(sink.fileno(), 2)
    main(sys.argv[1])
