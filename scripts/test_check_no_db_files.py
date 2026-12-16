"""Tests for scripts/check_no_db_files.py.

Run with ``python scripts/test_check_no_db_files.py`` (what the db-file-guard
workflow does) or with pytest. They exercise the matching logic and the
explicit-path CLI only, so they never need a real database, a git commit or
the historical blobs.
"""

from __future__ import annotations

import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

import check_no_db_files as guard


class IsForbiddenTests(unittest.TestCase):
    def test_database_files_are_forbidden(self):
        for path in ["db.sqlite3", "data/app.sqlite3", "old.sqlite", "cache.db", "x.db3"]:
            with self.subTest(path=path):
                self.assertTrue(guard.is_forbidden(path))

    def test_dumps_are_forbidden(self):
        for path in [
            "dump.sql",
            "backups/prod.dump",
            "prod.sql.gz",
            "db.psql",
            "db.pgdump",
            "database.sql",
            "backup.sql",
        ]:
            with self.subTest(path=path):
                self.assertTrue(guard.is_forbidden(path))

    def test_normal_source_files_are_allowed(self):
        for path in [
            "manage.py",
            "users/models.py",
            "docs/security.md",
            "requirements.txt",
            ".github/workflows/django.yml",
        ]:
            with self.subTest(path=path):
                self.assertFalse(guard.is_forbidden(path))

    def test_allowlist_exempts_matching_fixture(self):
        self.assertTrue(guard.is_forbidden("fixtures/example.sqlite3"))
        self.assertFalse(guard.is_forbidden("fixtures/example.sqlite3", ["fixtures/*"]))
        # The allowlist is narrow: anything outside it is still caught.
        self.assertTrue(guard.is_forbidden("db.sqlite3", ["fixtures/*"]))

    def test_allowlist_can_match_a_file_name(self):
        self.assertFalse(guard.is_forbidden("tests/data/sample.sqlite3", ["sample.sqlite3"]))


class FindForbiddenTests(unittest.TestCase):
    def test_returns_only_offenders_in_order(self):
        paths = ["manage.py", "db.sqlite3", "dump.sql", "users/models.py"]
        self.assertEqual(guard.find_forbidden(paths), ["db.sqlite3", "dump.sql"])


class LoadAllowlistTests(unittest.TestCase):
    def test_comments_and_blank_lines_are_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "allowlist.txt"
            path.write_text("# comment\n\nfixtures/*\n  sample.sqlite3  \n")
            self.assertEqual(guard.load_allowlist(path), ["fixtures/*", "sample.sqlite3"])

    def test_missing_file_means_no_exceptions(self):
        self.assertEqual(guard.load_allowlist(Path("/nonexistent/allowlist.txt")), [])


class MainTests(unittest.TestCase):
    def _run(self, argv):
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            return guard.main(argv)

    def _allowlist(self, tmp, content=""):
        path = Path(tmp) / "allowlist.txt"
        path.write_text(content)
        return str(path)

    def test_nonzero_for_forbidden_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            argv = ["--paths", "manage.py", "db.sqlite3", "--allowlist", self._allowlist(tmp)]
            self.assertEqual(self._run(argv), 1)

    def test_zero_for_clean_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            argv = ["--paths", "manage.py", "users/models.py", "--allowlist", self._allowlist(tmp)]
            self.assertEqual(self._run(argv), 0)

    def test_allowlisted_path_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            argv = ["--paths", "fixtures/example.sqlite3", "--allowlist", self._allowlist(tmp, "fixtures/*\n")]
            self.assertEqual(self._run(argv), 0)


if __name__ == "__main__":
    unittest.main()
