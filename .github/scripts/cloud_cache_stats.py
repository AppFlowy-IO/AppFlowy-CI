"""Report cache counters without printing compiler input, paths or credentials."""

import json
import os
import subprocess


def compiler_report(stats):
    if not stats["compile_requests"]:
        return "No compiler requests recorded. No hit rate is available."
    by_language = stats["cache_hits"]["counts"]
    missed = stats["cache_misses"]["counts"]
    hits = sum(by_language.values())
    misses = sum(missed.values())
    rate = f"{hits / (hits + misses):.1%}" if hits + misses else "unavailable"
    seconds = stats["compiler_write_duration"]
    duration = seconds["secs"] + seconds["nanos"] / 1e9
    return (
        "\n| Hits | Misses | Hit rate | Rust hits | Rust misses | Uncacheable calls | Read errors | Write errors | Timeouts |\n"
        "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |\n"
        f"| {hits} | {misses} | {rate} | {by_language.get('Rust', 0)} | {missed.get('Rust', 0)} | "
        f"{stats['requests_not_cacheable']} | {stats['cache_read_errors']} | {stats['cache_write_errors']} | "
        f"{stats['cache_timeouts']} |\n\nCumulative compiler time was {duration:.1f}s."
    )


def main():
    backend = os.environ.get("CACHE_BACKEND") or "disabled"
    lines = ["### Rust build cache", "",
             f"- Cargo group `{os.environ['CACHE_GROUP']}`",
             f"- Exact Cargo snapshot hit `{os.environ['CARGO_CACHE_HIT']}` (fallback restores may also occur)",
             f"- Cargo snapshot writer `{os.environ['CACHE_WRITER']}`",
             f"- Compiler cache `{backend}`"]
    if backend in ("disk", "github"):
        try:
            result = subprocess.run([os.environ["RUSTC_WRAPPER"], "--show-stats", "--stats-format", "json"],
                                    capture_output=True, check=True, timeout=10)
            lines.append(compiler_report(json.loads(result.stdout)["stats"]))
        except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError, AttributeError):
            lines.append("Compiler cache statistics unavailable.")
    report = "\n".join(lines)
    print(report)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
        print(report, file=summary)


if __name__ == "__main__":
    main()
