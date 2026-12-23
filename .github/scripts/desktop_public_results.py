"""Print the name and result of each Flutter test while a step runs them.

Start it in the background of the step's shell, with the path of Flutter's JSON
report and the shell's process ID. Whatever else Flutter prints, such as an
error message, can contain private code and stays on the VM.
"""

from collections import Counter
import json
import os
from pathlib import Path
import sys
import time


SIGNS = {"passed": "✅", "failed": "❌", "unfinished": "⏳", "not run": "⏹️", "skipped": "⏭️"}


def records(report, shell):
    """Yield Flutter's records as it writes them, until the tests or the step's shell end."""
    stream, line = None, b""
    while True:
        # Look before reading, so that nothing written before the end is missed.
        ended = os.getppid() != shell
        if not stream and report.is_file():
            stream = report.open("rb")
        while stream and (part := stream.readline()):
            line += part
            if line.endswith(b"\n"):
                record = json.loads(line)
                if record["type"] == "done":
                    return
                yield record
                line = b""
        if ended:
            return
        time.sleep(0.5)


def title(test, paths):
    """Return the test's name on one line, after its file unless that is a runner for many files."""
    name, path = " ".join(test["name"].split()), paths[test["suiteID"]]
    if path.endswith("_test.dart") and not name.startswith("loading "):
        name = f"{path}: {name}"
    # GitHub obeys this old form of a command anywhere in a line.
    return name.replace(f"{Path.cwd()}/", "").replace("##[", "[")


def main(report, shell):
    paths, names, retries, states, errors, app_ended = {}, {}, Counter(), {}, set(), False

    def show(key, state, note=""):
        states[key] = state
        print(f"{SIGNS[state]} {names[key]}{note}")

    for record in records(report, shell):
        kind, key = record["type"], record.get("testID")
        if kind == "suite":
            paths[record["suite"]["id"]] = record["suite"]["path"]
        elif kind == "testStart":
            names[record["test"]["id"]] = title(record["test"], paths)
        elif kind == "print" and record["message"].startswith("Retry: "):
            retries[key] += 1
        elif kind == "error":
            errors.add(key)
            if states.get(key) == "passed":
                show(key, "failed", " (failed after its end)")
        elif kind == "testDone":
            if record.get("hidden"):
                # Flutter loaded a file or ran a group's setup without a problem.
                del names[key]
            elif record.get("skipped"):
                show(key, "skipped", " (skipped)")
            elif record["result"] == "success":
                show(key, "passed", f" (passed on try {retries[key] + 1})" if retries[key] else "")
            elif record["result"] != "error" or key in errors:
                show(key, "failed", " (failed)")
            # If the app ends, Flutter gives neither the current test nor the ones after it an error message.
            elif app_ended:
                states[key] = "not run"
            else:
                app_ended = True
                show(key, "failed", " (failed, the app ended)")
    for key in names:
        if key not in states:
            show(key, "unfinished", " (did not finish)")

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
        main(Path(sys.argv[1]), int(sys.argv[2]))
    except Exception:
        # A traceback could quote Flutter's output.
        print("Test results unavailable")
