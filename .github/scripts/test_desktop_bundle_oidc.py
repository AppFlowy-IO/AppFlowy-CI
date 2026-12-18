"""Verify signed GitHub job identities using temporary RSA keys and offline JWKS."""

import io
import json
import time
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric import rsa
import jwt

import desktop_bundle_oidc as oidc


class DesktopBundleIdentityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.jwk = dict(json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(cls.key.public_key())),
                       kid="signing-key", alg="RS256", use="sig")

    def setUp(self):
        self.settings = dict(audience="https://runner.example.invalid/v1/example",
                             ref="refs/tags/desktop_flutter_test_" + "b" * 64,
                             sha="a" * 40, run_id="12345", attempt="2")
        self.identity = oidc.GitHubIdentity(**self.settings)
        now = int(time.time())
        self.claims = {
            "iss": oidc.ISSUER, "aud": self.settings["audience"],
            "sub": f'repo:{oidc.REPOSITORY}:ref:{self.settings["ref"]}',
            "iat": now, "nbf": now - 10, "exp": now + 600, "jti": "original",
            "repository": "AppFlowy-IO/AppFlowy-CI", "repository_id": "992973801",
            "repository_owner_id": "86002201", "repository_visibility": "public",
            "ref": self.settings["ref"], "sha": self.settings["sha"],
            "workflow_ref": f'{oidc.WORKFLOW}@{self.settings["ref"]}',
            "workflow_sha": self.settings["sha"], "event_name": "push",
            "run_id": 12345, "run_attempt": "2", "runner_environment": "github-hosted",
            "check_run_id": "98765",
        }
        self.opener = self.enterContext(patch.object(oidc.urllib.request, "build_opener"))
        self.open = self.opener.return_value.open
        self.open.side_effect = lambda *a, **kw: self.keyset(self.jwk)

    @staticmethod
    def keyset(*keys):
        return io.BytesIO(json.dumps({"keys": keys}).encode())

    def token(self, *, key=None, kid="signing-key", **changes):
        return jwt.encode(self.claims | changes, key or self.key, algorithm="RS256", headers={"kid": kid})

    def reject(self, token):
        with self.assertRaisesRegex(ValueError, "^Invalid GitHub Actions identity$") as error:
            self.identity(token)
        self.assertNotIn(token, str(error.exception))

    def test_job_identity_survives_refresh_and_keys_are_cached(self):
        self.assertEqual(self.identity(self.token()), "98765")
        self.assertEqual(self.identity(self.token(jti="refreshed", check_run_id=98765)), "98765")
        self.assertEqual(self.identity(self.token(jti="another", check_run_id="98766")), "98766")
        self.reject(self.token(kid="other-key"))
        self.open.assert_called_once_with("https://token.actions.githubusercontent.com/.well-known/jwks", timeout=5)
        handler, = self.opener.call_args.args
        self.assertIsNone(handler().redirect_request(None, None, 302, "", {}, "https://other.invalid/"))

    def test_all_required_claims_are_signed_and_bound(self):
        for name in tuple(self.claims):
            with self.subTest(missing=name), patch.dict(self.claims):
                self.claims.pop(name)
                self.reject(self.token())
        for name, value in {
            "iss": oidc.ISSUER + ".invalid", "aud": "another-service", "repository": "fork/test",
            "repository_id": 1, "repository_owner_id": 1, "repository_visibility": "private",
            "ref": "refs/heads/main", "sha": "b" * 40, "workflow_ref": "other-workflow",
            "workflow_sha": "b" * 40, "event_name": "pull_request", "runner_environment": "self-hosted",
            "run_id": "12346", "run_attempt": 1, "sub": "", "jti": "",
        }.items():
            with self.subTest(wrong=name):
                self.reject(self.token(**{name: value}))
        self.reject(self.token(aud=[self.settings["audience"], "second-service"]))

    def test_only_positive_canonical_job_ids(self):
        for value in (None, 0, "0", False, 1.0, -1, "01", "1 ", "1/2", "1" * 21):
            with self.subTest(value=value):
                self.reject(self.token(check_run_id=value))

    def test_time_bounds_include_maximum_token_age(self):
        now = self.claims["iat"]
        for changes in ({"iat": now - 300}, {"exp": now - 1}, {"iat": now + 30},
                        {"nbf": now + 30}, {"iat": str(now)}, {"nbf": True}):
            with self.subTest(changes=changes):
                self.reject(self.token(**changes))

    def test_untrusted_key_sources_algorithms_and_signatures_fail(self):
        self.reject("invalid")
        self.reject("x" * 16385)
        self.reject(jwt.encode(self.claims, b"x" * 32, algorithm="HS256", headers={"kid": "signing-key"}))
        self.reject(jwt.encode(self.claims, self.key, algorithm="RS256",
                               headers={"kid": "signing-key", "jku": "https://other.invalid/"}))
        self.opener.assert_not_called()
        other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.reject(self.token(key=other))

    def test_expired_cache_never_falls_back_to_stale_or_ambiguous_keys(self):
        self.assertEqual(self.identity(self.token()), "98765")
        for response in (self.keyset(self.jwk, self.jwk), self.keyset(self.jwk | {"use": "enc"}),
                         io.BytesIO(b"x" * (oidc.MAX_JWKS + 1)), TimeoutError("sensitive details")):
            with self.subTest(response=type(response)):
                self.identity._refresh = 0
                self.open.side_effect = [response]
                self.reject(self.token())
                self.reject(self.token())


if __name__ == "__main__":
    unittest.main()
