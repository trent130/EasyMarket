#!/usr/bin/env python3
"""Fail when a database file or dump is staged or committed.

``db.sqlite3`` sat in this repository's history for months (see SECURITY.md),
so this guard stops new ones from slipping in. Run it locally with

    python scripts/check_no_db_files.py --staged

and in CI against a commit range with

    python scripts/check_no_db_files.py --range origin/main...HEAD

Patterns live in ``FORBIDDEN_PATTERNS``. Intentional exceptions (for example a
test fixture) go in ``scripts/db_file_allowlist.txt``: one glob per line, blank
lines and lines starting with ``#`` are ignored.
"""

from __future__ import annotations

import argparse
import fnmatch
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ALLOWLIST = REPO_ROOT / "scripts" / "db_file_allowlist.txt"

FORBIDDEN_PATTERNS = (
    # SQLite databases (this covers db.sqlite3).
    "*.sqlite3",
    "*.sqlite",
    "*.db",
    "*.db3",
    # Dumps and backups.
    "*.dump",
    "*.sql.gz",
    "*.psql",
    "*.pgdump",
    "dump.sql",
    "database.sql",
    "backup.sql",
)

ZERO_SHA = "0" * 40


def load_allowlist(path: Path = DEFAULT_ALLOWLIST) -> list[str]:
    """Return the glob patterns in *path*, ignoring comments and blank lines."""
    if not path.exists():
        return []
    patterns = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            patterns.append(line)
    return patterns


def is_forbidden(path: str, allowlist: list[str] | tuple[str, ...] = ()) -> bool:
    """True when *path* looks like a database file or dump and is not exempt."""
    path = path.replace("\\", "/")
    if path.startswith("./"):
        path = path[2:]
    name = path.rsplit("/", 1)[-1]

    def matches(patterns: list[str] | tuple[str, ...]) -> bool:
        return any(fnmatch.fnmatch(path, pattern) or fnmatch.fnmatch(name, pattern) for pattern in patterns)

    return not matches(allowlist) and matches(FORBIDDEN_PATTERNS)


def find_forbidden(paths: list[str], allowlist: list[str] | tuple[str, ...] = ()) -> list[str]:
    """Return the offending paths, preserving their order."""
    return [path for path in paths if is_forbidden(path, allowlist)]


def _git(*args: str) -> list[str]:
    result = subprocess.run(
        ["git", *args],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.splitlines()


def staged_files() -> list[str]:
    """Files added or modified in the index."""
    return _git("diff", "--cached", "--name-only", "--diff-filter=ACMR")


def tracked_files() -> list[str]:
    """Every file tracked in the current checkout."""
    return _git("ls-files")


def range_files(range_spec: str) -> list[str]:
    """Files added or modified in ``A..B`` (push) or ``A...B`` (pull request)."""
    if "..." in range_spec:
        start, end = range_spec.split("...", 1)
        diff_range = f"{start}...{end}"
    else:
        start, end = range_spec.split("..", 1)
        diff_range = f"{start}..{end}"
    if not end:
        raise ValueError(f"missing end revision in range: {range_spec!r}")
    if not start or start == ZERO_SHA:
        # First push: "before" does not exist, so check the whole tree at the
        # end revision instead of silently skipping the guard.
        return _git("ls-tree", "-r", "--name-only", end)
    return _git("diff", "--name-only", "--diff-filter=ACMR", diff_range)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fail when database files or dumps are staged or committed.")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--staged", action="store_true", help="check files staged in the index")
    source.add_argument(
        "--range",
        metavar="A..B",
        help="check files added/modified in a commit range (use A...B for a pull request)",
    )
    source.add_argument("--tracked", action="store_true", help="check every tracked file in the checkout")
    source.add_argument("--paths", nargs="+", metavar="PATH", help="check explicit paths (used by the tests)")
    parser.add_argument("--allowlist", type=Path, default=DEFAULT_ALLOWLIST, help="exception list to read")
    args = parser.parse_args(argv)

    if args.range and ".." not in args.range:
        parser.error("--range expects A..B or A...B")

    try:
        if args.paths is not None:
            paths = args.paths
        elif args.staged:
            paths = staged_files()
        elif args.range:
            paths = range_files(args.range)
        else:
            paths = tracked_files()
    except (RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    offenders = find_forbidden(paths, load_allowlist(args.allowlist))
    if offenders:
        print("Database files or dumps must not be committed:", file=sys.stderr)
        for path in offenders:
            print(f"  {path}", file=sys.stderr)
        print(f"If one is an intentional test fixture, add a glob for it to {args.allowlist}.", file=sys.stderr)
        return 1
    print(f"No database files or dumps found in {len(paths)} path(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
