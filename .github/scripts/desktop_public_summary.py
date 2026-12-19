"""Emit only counters and fixed labels. Flutter's raw output stays on the VM."""

import json
import os
from pathlib import Path


def summarize(root):
    cases = {}
    failed = set()
    last_active = 0
    outcome = "missing"
    events = root / "desktop-events.jsonl"
    if events.is_file():
        with events.open("rb") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except (ValueError, RecursionError):
                    # A process exit can leave a partial final record.
                    continue
                if not isinstance(event, dict):
                    continue
                kind = event.get("type")
                if kind == "testStart":
                    test = event.get("test", {})
                    if (isinstance(test, dict) and type(test.get("id")) is int
                            and not str(test.get("name")).startswith(("loading ", "(tearDownAll)", "(setUpAll)"))):
                        cases[test["id"]] = len(cases) + 1
                elif kind == "done":
                    success = event.get("success")
                    outcome = "passed" if success is True else "failed" if success is False else "interrupted"
                elif type(event.get("testID")) is int and event["testID"] in cases:
                    ordinal = cases[event["testID"]]
                    # Test names can be enumerated even after the app stops.
                    # Phase output proves a case actually started in the app.
                    if kind == "print" and "[integration_test:phase]" in str(event.get("message")):
                        last_active = ordinal
                    if kind == "testDone" and event.get("result") in ("failure", "error"):
                        failed.add(ordinal)

    markers = {
        b"Desktop window manager unavailable": "window manager",
        b"Timed out waiting for OpenGL frame": "frame timeout",
        b"Lost connection to device": "device disconnected",
        b"PathNotFoundException: Deletion failed": "deletion error",
        b"EXCEPTION CAUGHT BY FLUTTER TEST FRAMEWORK": "test exception",
        b"TimeoutException": "timeout",
        b"Build process failed": "build",
    }
    labels = set()
    log = root / "desktop.log"
    if log.is_file():
        with log.open("rb") as stream:
            for line in stream:
                labels.update(label for marker, label in markers.items() if marker in line)
    return (f"Desktop cases enumerated={len(cases)}, last case with app phase={last_active}, "
            f"first failed case={min(failed, default=0)}, failed={len(failed)}, "
            f"report={outcome}, categories={', '.join(sorted(labels)) or 'unknown'}")


if __name__ == "__main__":
    try:
        print(summarize(Path(os.environ["RUNNER_TEMP"])))
    except Exception:
        # Exceptions can include paths and excerpts of the input file.
        print("Desktop diagnostics unavailable")
