"""Tests for scripts/check_code_sizes.py.

Run with ``python scripts/test_check_code_sizes.py`` or with pytest. They
exercise the matching and reporting logic only, so they never need a real git
index or a commit.
"""

from __future__ import annotations

import unittest

import check_code_sizes as guard


class MatchingTests(unittest.TestCase):
    def test_python_files_are_code(self):
        for path in ["manage.py", "payment/views.py", "users/tests/test_users.py"]:
            with self.subTest(path=path):
                self.assertTrue(guard.is_code_file(path))

    def test_non_code_files_are_ignored(self):
        for path in ["README.md", "docs/API_DOCUMENTATION.md", ".pre-commit-config.yaml", "main"]:
            with self.subTest(path=path):
                self.assertFalse(guard.is_code_file(path))

    def test_migrations_are_file_size_exempt(self):
        self.assertTrue(guard.is_file_size_exempt("payment/migrations/0001_initial.py"))
        self.assertFalse(guard.is_file_size_exempt("payment/views.py"))

    def test_diff_exemptions(self):
        self.assertTrue(guard.is_diff_exempt("payment/migrations/0001_initial.py"))
        self.assertTrue(guard.is_diff_exempt("package-lock.json"))
        self.assertFalse(guard.is_diff_exempt("payment/views.py"))


class CountLinesTests(unittest.TestCase):
    def test_trailing_newline_is_optional(self):
        self.assertEqual(guard.count_lines(b"a\nb\n"), 2)
        self.assertEqual(guard.count_lines(b"a\nb"), 2)

    def test_empty_file(self):
        self.assertEqual(guard.count_lines(b""), 0)


class FileSizeTests(unittest.TestCase):
    def test_file_at_the_cap_passes(self):
        self.assertEqual(guard.check_file_sizes({"payment/views.py": 500}), [])

    def test_file_over_the_cap_fails(self):
        problems = guard.check_file_sizes({"payment/views.py": 501})
        self.assertEqual(len(problems), 1)
        self.assertIn("payment/views.py", problems[0])
        self.assertIn("501", problems[0])

    def test_migration_over_the_cap_is_ignored(self):
        self.assertEqual(guard.check_file_sizes({"payment/migrations/0001_initial.py": 900}), [])

    def test_non_code_file_over_the_cap_is_ignored(self):
        self.assertEqual(guard.check_file_sizes({"LICENSE": 900}), [])


class DiffSizeTests(unittest.TestCase):
    def test_small_diff_passes(self):
        self.assertEqual(guard.check_diff_size([("payment/views.py", 300, 100)]), [])

    def test_commit_over_the_limit_fails(self):
        stats = [("users/views.py", 400, 200), ("payment/views.py", 500, 100)]
        problems = guard.check_diff_size(stats)
        self.assertEqual(len(problems), 1)
        self.assertIn("1200", problems[0])

    def test_single_file_over_the_limit_fails(self):
        problems = guard.check_diff_size([("payment/views.py", 700, 400)])
        self.assertTrue(any("payment/views.py" in problem for problem in problems))

    def test_exempt_paths_do_not_count(self):
        stats = [("payment/migrations/0001_initial.py", 900, 100)]
        self.assertEqual(guard.check_diff_size(stats), [])


if __name__ == "__main__":
    unittest.main()
