#!/usr/bin/env python3
"""Fail when a staged code file exceeds 500 lines or a commit changes 1,000+ lines.

Two independent guards run against the staged index:

* File cap: code files matching ``CODE_PATTERNS`` may not exceed
  ``MAX_FILE_LINES`` lines. Generated or vendored paths listed in
  ``FILE_SIZE_EXCLUDES`` are exempt.
* Commit guard: a staged diff may not change more than ``MAX_DIFF_LINES``
  lines (additions + deletions), neither in a single file nor in the whole
  commit. Lockfiles and generated paths in ``DIFF_SIZE_EXCLUDES`` are exempt.

Run it locally with

    python scripts/check_code_sizes.py --staged

and in CI against the checkout with

    python scripts/check_code_sizes.py --all

An intentional bulk change (a large migration, generated data, a vendored
import) can bypass *only* the commit guard:

    ALLOW_LARGE_COMMIT=1 git commit ...

The file cap has no environment bypass: split the file into a package
instead. ``SKIP=code-size-guard`` (pre-commit) and ``git commit --no-verify``
remain the escape hatches for reviewed exceptions. See
``docs/code-size-rules.md`` for the full policy.
"""

from __future__ import annotations

import argparse
import fnmatch
import os
import subprocess
import sys
from pathlib import Path, PurePosixPath

REPO_ROOT = Path(__file__).resolve().parent.parent

MAX_FILE_LINES = 500
MAX_DIFF_LINES = 1000
BYPASS_ENV = "ALLOW_LARGE_COMMIT"

# Hand-written code this policy governs. Add an extension here when the
# project starts tracking a new code language.
CODE_PATTERNS = ("*.py",)

# Generated or vendored files: no file cap, no commit guard.
FILE_SIZE_EXCLUDES = (
    # Django generates migrations; some are large and not hand-written.
    "*/migrations/*",
    "migrations/*",
)

# Paths whose staged diff does not count towards the 1,000-line commit guard.
DIFF_SIZE_EXCLUDES = (
    "*migrations*",
    "*.lock",
    "*lock.json",
)


def _normalize(path: str) -> str:
    path = path.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path


def matches(path: str, patterns: tuple[str, ...] | list[str]) -> bool:
    """True when *path* matches any glob, using git's repo-relative paths."""
    path = _normalize(path)
    return any(PurePosixPath(path).match(pattern) for pattern in patterns)


def is_code_file(path: str) -> bool:
    """True when *path* is a tracked code file governed by the line cap."""
    return matches(path, CODE_PATTERNS)


def is_file_size_exempt(path: str) -> bool:
    """True when *path* is generated/vendored and exempt from the line cap."""
    return matches(path, FILE_SIZE_EXCLUDES)


def is_diff_exempt(path: str) -> bool:
    """True when *path* does not count towards the commit guard."""
    path = _normalize(path)
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in DIFF_SIZE_EXCLUDES)


def count_lines(data: bytes) -> int:
    """Logical line count of *data* (a trailing line without newline counts)."""
    return len(data.splitlines())


def _git_bytes(*args: str) -> bytes:
    result = subprocess.run(
        ["git", *args],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
    )
    if result.returncode:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.decode(errors='replace').strip()}")
    return result.stdout


def _git(*args: str) -> list[str]:
    return _git_bytes(*args).decode().splitlines()


def _git_text(*args: str) -> str:
    return _git_bytes(*args).decode(errors="replace")


def staged_files() -> list[str]:
    """Files added, copied, modified or renamed in the index."""
    return _git("diff", "--cached", "--name-only", "--diff-filter=ACMR")


def tracked_files() -> list[str]:
    """Every file tracked in the current checkout."""
    return _git("ls-files")


def staged_content(path: str) -> bytes | None:
    """The index blob for *path*, or None when it is binary or missing."""
    try:
        data = _git_bytes("show", f":{path}")
    except RuntimeError:
        return None
    if b"\0" in data[:8000]:
        return None
    return data


def staged_line_counts(paths: list[str]) -> dict[str, int]:
    """Line count of each staged file, skipping binary blobs."""
    counts = {}
    for path in paths:
        data = staged_content(path)
        if data is not None:
            counts[path] = count_lines(data)
    return counts


def working_tree_line_counts(paths: list[str]) -> dict[str, int]:
    """Line count of each path in the checkout, skipping binaries and missing files."""
    counts = {}
    for path in paths:
        file = REPO_ROOT / path
        if not file.is_file():
            continue
        data = file.read_bytes()
        if b"\0" in data[:8000]:
            continue
        counts[path] = count_lines(data)
    return counts


def staged_diff_stats() -> list[tuple[str, int, int]]:
    """(path, added, deleted) for every staged change; binary entries are dropped."""
    stats = []
    output = _git_text("diff", "--cached", "--numstat", "-M")
    for line in output.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        added, deleted, path = parts
        if added == "-" or deleted == "-":
            continue
        stats.append((path, int(added), int(deleted)))
    return stats


def check_file_sizes(counts: dict[str, int], limit: int = MAX_FILE_LINES) -> list[str]:
    """Return human-readable complaints for code files above *limit*."""
    problems = []
    for path, lines in sorted(counts.items(), key=lambda item: (-item[1], item[0])):
        if not is_code_file(path) or is_file_size_exempt(path) or lines <= limit:
            continue
        problems.append(
            f"{path} has {lines} lines (cap {limit}). Split it into cohesive sub-modules inside a "
            f"dedicated directory named after the module (see docs/code-size-rules.md)."
        )
    return problems


def check_diff_size(stats: list[tuple[str, int, int]], limit: int = MAX_DIFF_LINES) -> list[str]:
    """Return complaints for files or a commit changing more than *limit* lines."""
    problems = []
    total = 0
    for path, added, deleted in stats:
        if is_diff_exempt(path):
            continue
        changed = added + deleted
        total += changed
        if changed > limit:
            problems.append(f"{path} changes {changed} lines ({added} added, {deleted} deleted; limit {limit}).")
    if total > limit:
        problems.append(f"The commit changes {total} lines in total (limit {limit}).")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Guard the 500-line file cap and the 1,000-line commit limit.")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--staged", action="store_true", help="check the index (used by the pre-commit hook)")
    source.add_argument("--all", action="store_true", help="check every tracked file in the checkout (used by CI)")
    args = parser.parse_args(argv)

    try:
        if args.staged:
            paths = staged_files()
            counts = staged_line_counts(paths)
            stats = staged_diff_stats()
        else:
            paths = tracked_files()
            counts = working_tree_line_counts(paths)
            stats = []
    except RuntimeError as exc:
        print(f"code-size: error: {exc}", file=sys.stderr)
        return 2

    problems = check_file_sizes(counts)

    if args.staged:
        diff_problems = check_diff_size(stats)
        if diff_problems and os.environ.get(BYPASS_ENV) not in (None, "", "0", "false", "False"):
            print(f"code-size: warning: {BYPASS_ENV} is set, allowing a large commit:", file=sys.stderr)
            for problem in diff_problems:
                print(f"  - {problem}", file=sys.stderr)
        else:
            problems.extend(diff_problems)

    if problems:
        print("code-size guard failed:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        if args.staged:
            print(
                "Break the change into smaller, logical commits. For an intentional bulk change "
                f"(migration, generated data, vendored import) run: {BYPASS_ENV}=1 git commit ...",
                file=sys.stderr,
            )
        return 1

    checked = len(counts)
    if args.staged:
        total = sum(added + deleted for path, added, deleted in stats if not is_diff_exempt(path))
        print(f"code-size: {checked} staged code file(s) checked, {total} changed line(s); all within limits.")
    else:
        print(f"code-size: {checked} tracked code file(s) checked; all within the {MAX_FILE_LINES}-line cap.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
