"""Inject test credentials as data without putting their values in shell commands."""

import os
from pathlib import Path
import re


def configure(text, env):
    values = {k.removeprefix("CI_ENV_"): v for k, v in env.items() if k.startswith("CI_ENV_")}
    if any("\n" in v or "\r" in v for v in values.values()):
        raise ValueError("Expected single-line CI test credentials")
    lines = []
    for line in text.splitlines():
        match = re.match(r"^#* *([A-Z0-9_]+)=", line)
        if not match or match[1] not in values:
            lines.append(line)
    # Both Compose and the host read this file. Keep exactly one value per key.
    lines.extend(f"{key}={value}" for key, value in values.items())
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    path = Path(".env")
    path.write_text(configure(path.read_text(), os.environ))
