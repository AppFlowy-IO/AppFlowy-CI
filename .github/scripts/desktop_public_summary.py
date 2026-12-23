"""Emit only counters and fixed labels. Flutter's raw output stays on the VM."""

from collections import Counter
import json
import os
from pathlib import Path
import re
import subprocess


def crashes():
    """Name the signals that ended programs on this worker, from the kernel's log.

    It has the names of threads and libraries, but no data of the program.
    """
    try:
        kernel = subprocess.run(["sudo", "-n", "dmesg"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                encoding="utf-8", errors="replace", timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    line, found = r"^\[[ .\d]+\] ", set()
    # Since Linux 6.10, the brackets start with the place in the library: [place,start+size].
    for thread, address, library, place, start in re.findall(
            line + r"(.+)\[\d+\]: segfault at \w+ ip (\w+) sp \w+ error \w+"
                   r"(?: in (\S+)\[(?:(\w+),)?(\w+)\+)?", kernel, re.M):
        code = f"{library}+{place or format(int(address, 16) - int(start, 16), 'x')}" if library else "unknown code"
        found.add(f"segfault in {code} of {thread}")
    for thread, number in re.findall(line + r".+: (.+): potentially unexpected fatal signal (\d+)\.", kernel, re.M):
        if number != "11":
            found.add(f"signal {number} in {thread}")
    for program in re.findall(line + r"Out of memory: Killed process \d+ \((.+?)\)", kernel, re.M):
        found.add(f"out of memory in {program}")
    return {re.sub(r"[^\w.+ -]", "-", label)[:80] for label in sorted(found)[:5]}


def unit_files(root):
    manifest = root / "unit-files.json"
    files = {}
    if manifest.is_file():
        project = Path(os.environ["GITHUB_WORKSPACE"]) / "desktop/frontend/appflowy_flutter"
        for number, relative in enumerate(json.loads(manifest.read_bytes()), 1):
            absolute = project / relative
            files[relative] = files[str(absolute)] = files[absolute.as_uri()] = number
    return files


def summarize(root, suite):
    label = {"desktop": "Desktop", "unit": "Unit", "cloud": "Cloud"}[suite]
    if suite == "cloud":
        results = root / "desktop-cloud/results"
        events, log = results / "test-events.jsonl", results / "test.log"
    else:
        events, log = root / f"{suite}-events.jsonl", root / f"{suite}.log"

    files = unit_files(root) if suite == "unit" else {}
    suites = {}
    positions = {}
    counts = Counter()
    cases = {}
    failed_tests = set()
    last_active = 0
    outcome = "missing"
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
                if kind == "suite" and files:
                    entry = event.get("suite", {})
                    if isinstance(entry, dict) and type(entry.get("id")) is int:
                        suites[entry["id"]] = files.get(entry.get("path"))
                elif kind == "testStart":
                    test = event.get("test", {})
                    if not isinstance(test, dict) or type(test.get("id")) is not int:
                        continue
                    key = test["id"]
                    name = str(test.get("name"))
                    file = suites.get(test.get("suiteID"))
                    # Report a failed suite load or hook as case zero. Neither
                    # should shift the ordinal of an actual test in that file.
                    loading = name.startswith("loading ") and not test.get("groupIDs")
                    hidden = loading or name.endswith(("(tearDownAll)", "(setUpAll)"))
                    if not hidden and key not in cases:
                        cases[key] = len(cases) + 1
                        counts[file] += 1
                    if file:
                        positions[key] = (file, 0 if hidden else counts[file])
                elif kind == "done":
                    success = event.get("success")
                    outcome = "passed" if success is True else "failed" if success is False else "interrupted"
                elif type(event.get("testID")) is int:
                    key = event["testID"]
                    # Test names can be enumerated even after the app stops.
                    # Phase output proves a case actually started in the app.
                    if kind == "print" and key in cases and "[integration_test:phase]" in str(event.get("message")):
                        last_active = cases[key]
                    # Crashes can truncate a report between error and testDone.
                    if kind == "error" or (kind == "testDone" and event.get("result") in ("failure", "error")):
                        failed_tests.add(key)
                    elif kind == "testDone" and event.get("result") == "success":
                        # The earlier errors belong to tries that Flutter repeated.
                        failed_tests.discard(key)

    markers = {
        b"Desktop window manager unavailable": "window manager",
        b"Timed out waiting for OpenGL frame": "frame timeout",
        b"Lost connection to device": "device disconnected",
        b"PathNotFoundException: Deletion failed": "deletion error",
        b"EXCEPTION CAUGHT BY FLUTTER TEST FRAMEWORK": "test exception",
        b"TimeoutException": "timeout",
        b"Build process failed": "build",
        b"Failed to load": "load",
        b"Expected:": "assertion",
        b"A RenderFlex overflowed": "layout overflow",
    }
    labels = set()
    if log.is_file():
        with log.open("rb") as stream:
            for line in stream:
                labels.update(label for marker, label in markers.items() if marker in line)
    if suite != "unit":
        labels |= crashes()
    failed = {cases[key] for key in failed_tests if key in cases}
    failed_positions = {positions[key] for key in failed_tests if key in positions}
    # Only emit indices we computed, never IDs, titles, file paths or messages from the report.
    if suite == "unit":
        pairs = ",".join(f"{f}:{c}" for f, c in sorted(failed_positions)[:12])
        detail = f"failed file:case={pairs or 'unknown'}"
    else:
        numbers = ",".join(map(str, sorted(failed)[:12]))
        detail = f"last case with app phase={last_active}, failed ordinals={numbers or 'unknown'}"
    return (f"{label} cases enumerated={len(cases)}, {detail}, "
            f"first failed case={min(failed, default=0)}, failed={len(failed)}, "
            f"report={outcome}, categories={', '.join(sorted(labels)) or 'unknown'}")


if __name__ == "__main__":
    try:
        print(summarize(Path(os.environ["RUNNER_TEMP"]), os.environ["TEST_SUITE"]))
    except Exception:
        # Exceptions can include paths and excerpts of the input file.
        print("Test diagnostics unavailable")
