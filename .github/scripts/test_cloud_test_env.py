import unittest

from cloud_test_env import configure


class CloudTestEnvTests(unittest.TestCase):
    def test_credentials_are_data_and_duplicate_defaults_are_removed(self):
        env = {"CI_ENV_TOKEN": "a'|&$(exit 1)", "CI_ENV_OTHER": "", "GH_TOKEN": "excluded"}
        self.assertEqual(configure("# TOKEN=dummy\nTOKEN=old\nSOME_TOKEN=ok", env),
                         "SOME_TOKEN=ok\nTOKEN=a'|&$(exit 1)\nOTHER=\n")

    def test_invalid_secret_is_never_printed(self):
        with self.assertRaises(ValueError) as caught:
            configure("", {"CI_ENV_TOKEN": "private\nINJECTED=value"})
        self.assertNotIn("private", str(caught.exception))
