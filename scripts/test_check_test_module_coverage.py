#!/usr/bin/env python3
"""Keep SQLx-only integration modules visible to the CI coverage gate."""

import pathlib
import subprocess
import sys
import tempfile
import unittest

import check_test_module_coverage as coverage


class TestModuleCoverage(unittest.TestCase):
  def setUp(self):
    temporary = tempfile.TemporaryDirectory()
    self.addCleanup(temporary.cleanup)
    self.root = pathlib.Path(temporary.name)
    self.tests = self.root / "tests"
    self.module = self.tests / "sql_test"
    self.module.mkdir(parents=True)
    (self.tests / "main.rs").write_text("mod sql_test;\n")
    (self.module / "mod.rs").write_text("mod sample;\nmod util;\n")
    (self.module / "util.rs").write_text("fn setup_db() {}\n")
    self.sample = self.module / "sample.rs"
    self.sample.write_text("#[sqlx::test(migrations = false)]\nasync fn sample() {}\n")
    self.workflow = self.root / "workflow.yaml"

  def run_checker(self, modules, targets="", owned_targets=""):
    self.workflow.write_text(
      "jobs:\n  tests:\n    strategy:\n      matrix:\n        include:\n"
      f"          - test_modules: '{modules}'\n"
      f"            test_targets: '{targets}'\n"
      f"    env:\n      OWNED_TEST_TARGETS: '{owned_targets}'\n"
    )
    return self.check_workflow()

  def check_workflow(self):
    return subprocess.run(
      [sys.executable, str(pathlib.Path(coverage.__file__).resolve()),
       "--tests", str(self.tests), "--workflow", str(self.workflow)],
      capture_output=True, text=True, check=False,
    )

  def test_recognizes_standard_tokio_and_sqlx_test_attributes(self):
    for attribute in ("#[test]", "#[tokio::test]", "#[sqlx::test]",
                      "#[sqlx::test(migrations = false)]", "#[actix_web::test]",
                      "#[actix_rt::test]"):
      with self.subTest(attribute=attribute):
        signature = "fn" if attribute == "#[test]" else "async fn"
        self.sample.write_text(f"{attribute}\n{signature} sample() {{}}\n")
        self.assertTrue(coverage.has_tests([self.sample]))

  def test_helpers_do_not_count_as_tests(self):
    self.assertFalse(coverage.has_tests([self.module / "util.rs"]))

  def test_unlisted_sqlx_only_module_fails(self):
    result = self.run_checker("sql_test::other")
    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
    self.assertIn("sql_test::sample", result.stdout)
    self.assertNotIn("sql_test::util", result.stdout)

  def test_explicit_sqlx_module_is_covered(self):
    result = self.run_checker("sql_test::sample")
    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

  def test_parent_tree_runs_sqlx_modules(self):
    result = self.run_checker("sql_test")
    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

  def test_ignore_attribute_does_not_silently_exempt_a_module(self):
    self.sample.write_text("#[ignore]\n#[sqlx::test]\nasync fn sample() {}\n")
    result = self.run_checker("")
    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
    self.assertIn("sql_test::sample", result.stdout)

  def test_keys_after_an_empty_module_list_are_not_modules(self):
    # A package-only lane lists no modules. Its other keys were read as the continuation of a
    # folded list, so `cache_group: sql_test` counted the whole `sql_test` tree as covered.
    self.workflow.write_text(
      "jobs:\n  tests:\n    strategy:\n      matrix:\n        include:\n"
      '          - test_service: "package_only"\n'
      '            test_modules: ""\n'
      "            cache_group: sql_test\n"
      "            cache_writer: true\n"
    )
    self.assertEqual(coverage.parse_covered_tokens([self.workflow]), set())
    result = self.check_workflow()
    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
    self.assertIn("sql_test::sample", result.stdout)

  def test_a_folded_module_list_ends_at_the_next_key(self):
    # The list's lines are indented deeper than its key; a sibling key is not one of them.
    self.workflow.write_text(
      "jobs:\n  tests:\n    strategy:\n      matrix:\n        include:\n"
      "          - test_modules: >-\n"
      "              sql_test::other\n"
      "              user gotrue\n"
      "            cache_group: sql_test\n"
      "          - test_service: second\n"
      "            test_modules: >-\n"
      "              oidc\n"
      "            cache_writer: true\n"
    )
    self.assertEqual(coverage.parse_covered_tokens([self.workflow]),
                     {"sql_test::other", "user", "gotrue", "oidc"})
    result = self.check_workflow()
    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
    self.assertIn("sql_test::sample", result.stdout)

  def test_path_module_in_standalone_target_requires_target_selection(self):
    (self.tests / "hosted_plan_limits.rs").write_text(
      '#[path = "sql_test/sample.rs"]\nmod hosted_workspace_plan_test;\n'
    )
    result = self.run_checker("sql_test workspace::hosted_workspace_plan_test")
    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
    self.assertIn("--test hosted_plan_limits", result.stdout)
    for targets in ("hosted_plan_limits", "*"):
      result = self.run_checker("sql_test", targets)
      self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

  def test_new_standalone_target_is_not_covered_by_another_target(self):
    (self.tests / "new_regression.rs").write_text("#[test]\nfn regression() {}\n")
    result = self.run_checker("sql_test", "hosted_plan_limits")
    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
    self.assertIn("--test new_regression", result.stdout)

  def test_standalone_helper_without_tests_needs_no_selection(self):
    (self.tests / "helper.rs").write_text("fn setup() {}\n")
    result = self.run_checker("sql_test")
    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

  def test_ignored_presentation_target_requires_its_own_runner_even_with_wildcard(self):
    (self.tests / "presentation_acceptance.rs").write_text(
      '#[actix_web::test]\n#[ignore = "requires owned services"]\nasync fn sources() {}\n'
    )
    for targets in ("*", "presentation_acceptance"):
      result = self.run_checker("sql_test", targets)
      self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
      self.assertIn("OWNED_TEST_TARGETS", result.stdout)
    result = self.run_checker("sql_test", "*", "presentation_acceptance")
    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
  unittest.main()
