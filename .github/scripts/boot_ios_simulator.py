"""Boot the job's simulator before the Intel worker allocates memory to Docker."""

import json
import os
import subprocess
from uuid import UUID


def boot(model):
    devices = json.loads(subprocess.check_output(
        ["xcrun", "simctl", "list", "--json", "devices", "available"], timeout=120,
    ))["devices"]
    # Match the previous action's first available device for each model.
    device = next((d for group in devices.values() for d in group if d["name"] == model), None)
    if not device:
        raise RuntimeError(f"No available {model} simulator")
    udid = str(UUID(device["udid"])).upper()
    print(f"Booting {model} ({udid})", flush=True)
    for attempt in range(2):
        try:
            # Wait for startup and data migration, including partially booted devices.
            subprocess.run(["xcrun", "simctl", "bootstatus", udid, "-b"], check=True, timeout=330)
            return udid
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            if attempt:
                raise
            # A launchd_sim timeout can leave the selected device starting or already down.
            print("::warning::Simulator boot failed. Retrying once.", flush=True)
            subprocess.run(["xcrun", "simctl", "shutdown", udid], check=False, timeout=45)


if __name__ == "__main__":
    if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted" or os.environ.get("RUNNER_OS") != "macOS":
        raise SystemExit("Only hosted macOS workers can start the CI simulator")
    device = boot("iPhone 16 Pro" if os.environ["TEST_INDEX"] == "4" else "iPhone 17 Pro")
    with open(os.environ["GITHUB_ENV"], "a") as output:
        print(f"DEVICE_UDID={device}", file=output)
