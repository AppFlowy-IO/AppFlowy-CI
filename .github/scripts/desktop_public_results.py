"""Print the name and result of each Flutter test while a step runs them.

Start it in the background of the step's shell, with the paths of Flutter's JSON
reports and the shell's process ID. Whatever else Flutter prints, such as an
error message, can contain private code and stays on the VM.
"""

from collections import Counter
import json
import os
from pathlib import Path
import sys
import time


SIGNS = {"passed": "✅", "failed": "❌", "unfinished": "⏳", "not run": "⏹️", "skipped": "⏭️"}


def records(report):
    """Yield the records that Flutter has written since the last call. Yield None when there are no more for now."""
    while not report.is_file():
        yield None
    line = b""
    with report.open("rb") as stream:
        while True:
            line += stream.readline()
            if not line.endswith(b"\n"):
                yield None
                continue
            record = json.loads(line)
            if record["type"] == "done":
                return
            yield record
            line = b""


def follow(reports, shell):
    """Yield the number of a report and its next record, until all tests or the step's shell end."""
    active = {number: records(report) for number, report in enumerate(reports)}
    while active:
        # Look before reading, so that nothing written before the end is missed.
        ended = os.getppid() != shell
        for number, report in list(active.items()):
            for record in report:
                if record is None:
                    break
                yield number, record
            else:
                del active[number]
        if ended:
            return
        time.sleep(0.5)


def title(test, path):
    """Return the test's name on one line, after its file unless that is a runner for many files."""
    name = " ".join(test["name"].split())
    if path.endswith("_test.dart") and not name.startswith("loading "):
        name = f"{path}: {name}"
    # GitHub obeys this old form of a command anywhere in a line.
    return name.replace(f"{Path.cwd()}/", "").replace("##[", "[")


def main(reports, shell):
    paths, names, started, retries, states, errors, ended_apps = {}, {}, {}, Counter(), {}, set(), set()

    def show(key, state, *notes):
        states[key] = state
        note = f" ({', '.join(notes)})" if notes else ""
        print(f"{SIGNS[state]} {names[key]}{note}")

    for report, record in follow(reports, shell):
        # Each report counts its files and tests from zero.
        kind, key = record["type"], (report, record.get("testID"))
        if kind == "suite":
            paths[report, record["suite"]["id"]] = record["suite"]["path"]
        elif kind == "testStart":
            test = record["test"]
            names[report, test["id"]] = title(test, paths[report, test["suiteID"]])
            started[report, test["id"]] = record["time"]
        elif kind == "print" and record["message"].startswith("Retry: "):
            retries[key] += 1
        elif kind == "error":
            errors.add(key)
            if states.get(key) == "passed":
                show(key, "failed", "failed after its end")
        elif kind == "testDone":
            if record.get("hidden"):
                # Flutter loaded a file or ran a group's setup without a problem.
                del names[key]
            elif record.get("skipped"):
                show(key, "skipped", "skipped")
            elif record["result"] == "success":
                seconds = round((record["time"] - started[key]) / 1000)
                notes = [f"{seconds} s"] if seconds else []
                if retries[key]:
                    notes.append(f"passed on try {retries[key] + 1}")
                show(key, "passed", *notes)
            elif record["result"] != "error" or key in errors:
                show(key, "failed", "failed")
            # If the app ends, Flutter gives neither the current test nor the ones after it an error message.
            elif report in ended_apps:
                states[key] = "not run"
            else:
                ended_apps.add(report)
                show(key, "failed", "failed, the app ended")
    for key in names:
        if key not in states:
            show(key, "unfinished", "did not finish")

    counts = Counter(states.values())
    failed = [key for key in states if states[key] in ("failed", "unfinished")]
    total = ", ".join(f"{counts[state]} {state}" for state in SIGNS if counts[state])
    print(f"\n{'🎉' if counts['passed'] and not failed else '❌'} Tests: {total or 'none ran'}")
    for key in failed:
        print(f"{SIGNS[states[key]]} {names[key]}")


if __name__ == "__main__":
    # A broken character in a name must not end the list.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    try:
        main([Path(report) for report in sys.argv[1:-1]], int(sys.argv[-1]))
    except Exception:
        # A traceback could quote Flutter's output.
        print("Test results unavailable")
