#!/usr/bin/env python3

import os
import re


def safe_diagnostic(value):
    """Keep only a bounded, single-line diagnostic; never print response headers wholesale."""
    text = str(value)
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "ADMIN_GITHUB_TOKEN"):
        token = os.environ.get(name)
        if token:
            text = text.replace(token, "[redacted]")
    return " ".join(text.split())[:240]


class GitHubAPIError(RuntimeError):
    """A failed observation retains the evidence needed to distinguish pressure from bad access."""

    def __init__(self, method, path, *, status=None, headers=None, message="", transport=False):
        allowed = {"retry-after", "x-ratelimit-remaining", "x-ratelimit-reset", "x-github-request-id"}
        self.headers = {k.lower(): safe_diagnostic(v) for k, v in (headers or {}).items()
                        if k.lower() in allowed}
        message = str(message)
        self.status = status
        self.transport = transport
        self.rate_limited = status == 429 or (status == 403 and (
            self.headers.get("x-ratelimit-remaining") == "0"
            or "retry-after" in self.headers
            or "api rate limit exceeded" in message.lower()
            or "secondary rate limit" in message.lower()
        ))
        self.retryable = self.rate_limited or transport or (
            status is not None and 500 <= status < 600
        )
        self.method = method
        self.path = path
        detail = safe_diagnostic(message)
        evidence = ", ".join(f"{k}={v}" for k, v in sorted(self.headers.items()))
        super().__init__(f"GitHub API {method} {path} failed "
                         f"(HTTP {status if status is not None else 'unavailable'}; {evidence}): {detail}")

    def retry_delay(self, attempt, wall_time):
        if not self.rate_limited:
            return 2 * (2 ** attempt)
        # GitHub requires at least a minute for a secondary limit without an explicit hint.
        delays = []
        retry_after = self.headers.get("retry-after", "")
        if re.fullmatch(r"[0-9]+", retry_after):
            delays.append(int(retry_after))
        reset = self.headers.get("x-ratelimit-reset", "")
        if self.headers.get("x-ratelimit-remaining") == "0" and re.fullmatch(r"[0-9]+", reset):
            delays.append(max(0, int(reset) - wall_time + 1))
        return max([1, *delays]) if delays else 60 * (2 ** attempt)
