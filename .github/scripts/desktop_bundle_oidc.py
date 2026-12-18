"""Authenticate one AppFlowy-CI workflow attempt and return its signed job ID."""

import json
import re
import threading
import time
import urllib.request

import jwt


ISSUER = "https://token.actions.githubusercontent.com"
JWKS = ISSUER + "/.well-known/jwks"
REPOSITORY = "AppFlowy-IO/AppFlowy-CI"
WORKFLOW = REPOSITORY + "/.github/workflows/desktop_flutter_public.yml"
MAX_JWKS = 64 * 1024
MAX_AGE = 300


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _signing_keys():
    # Never resolve a URL from the JWT header or the unverified claims.
    with urllib.request.build_opener(_NoRedirect).open(JWKS, timeout=5) as response:
        body = response.read(MAX_JWKS + 1)
    if len(body) > MAX_JWKS:
        raise ValueError("Oversized key set")
    keys = {}
    for key in json.loads(body)["keys"]:
        if (key.get("kty"), key.get("use"), key.get("alg")) != ("RSA", "sig", "RS256"):
            continue
        kid = key["kid"]
        if kid in keys:
            raise ValueError("Ambiguous signing key")
        keys[kid] = jwt.PyJWK.from_dict(key, algorithm="RS256").key
    return keys


def _id(value):
    if type(value) not in (str, int) or not re.fullmatch(r"[1-9][0-9]{0,19}", str(value)):
        raise ValueError("Invalid Actions identifier")
    return str(value)


class GitHubIdentity:
    def __init__(self, *, audience: str, ref: str, sha: str, run_id: str, attempt: str):
        if not isinstance(audience, str) or not audience or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise ValueError("Expected a pinned workflow and audience")
        self.audience = audience
        self.claims = {
            "repository": REPOSITORY,
            "repository_visibility": "public",
            "event_name": "push",
            "runner_environment": "github-hosted",
            "ref": ref,
            "workflow_ref": f"{WORKFLOW}@{ref}",
            "sha": sha,
            "workflow_sha": sha,
        }
        self.ids = {
            "repository_id": "992973801", "repository_owner_id": "86002201",
            "run_id": _id(run_id), "run_attempt": _id(attempt),
        }
        self._keys = {}
        self._refresh = 0
        self._lock = threading.Lock()

    def _key(self, kid):
        # Prevent concurrent jobs and forged key IDs from forcing repeated fetches.
        with self._lock:
            if time.monotonic() >= self._refresh:
                self._refresh = time.monotonic() + 60
                self._keys = {}
                self._keys = _signing_keys()
            return self._keys[kid]

    def __call__(self, token: str) -> str:
        try:
            if not isinstance(token, str) or len(token) > 16384:
                raise ValueError
            header = jwt.get_unverified_header(token)
            if header["alg"] != "RS256" or {"jku", "jwk", "x5u", "crit", "b64"}.intersection(header):
                raise ValueError
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", header["kid"]):
                raise ValueError
            claims = jwt.decode(token, self._key(header["kid"]), algorithms=["RS256"],
                                issuer=ISSUER, audience=self.audience,
                                options={"strict_aud": True, "require": ["iat", "exp", "nbf", "jti", "sub"]})
            if any(type(claims[name]) is not int for name in ("iat", "exp", "nbf")):
                raise ValueError
            if time.time() >= claims["iat"] + MAX_AGE or not claims["jti"] or not claims["sub"]:
                raise ValueError
            if any(claims[name] != expected for name, expected in self.claims.items()):
                raise ValueError
            if any(_id(claims[name]) != expected for name, expected in self.ids.items()):
                raise ValueError
            # A job can mint many tokens. A refreshed token must retain the same slot.
            return _id(claims["check_run_id"])
        except Exception:
            # Parsing, key fetch and signature errors must never expose request details.
            raise ValueError("Invalid GitHub Actions identity") from None
