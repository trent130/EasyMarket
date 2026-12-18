# Code size rules

Two limits keep the codebase reviewable:

| Rule | Limit | Enforced by |
| --- | --- | --- |
| Maximum file size | 500 lines per code file | `scripts/check_code_sizes.py` (pre-commit + CI) |
| Maximum commit / diff size | 1,000 changed lines (additions + deletions), per file or per commit | `scripts/check_code_sizes.py` (pre-commit, with an explicit bypass) |

The limits are a nudge, not a law of nature: they exist so a reviewer can read a
change in one sitting and so a module keeps a single, nameable responsibility.
Split a change rather than raising the limit.

## Scope and exclusions

The file cap applies to tracked Python files (`*.py`). It is checked against the
**staged content** in the index, so a partially staged file is judged by what
would actually be committed.

Excluded from the file cap:

* `*/migrations/*` - Django generates migrations, and some are large by nature.

Excluded from the commit guard:

* `*migrations*`, `*.lock`, `*lock.json` - generated or lockfile churn.

Non-code files (Markdown, templates, fixtures, binaries) are not capped. Add a
new extension to `CODE_PATTERNS` in `scripts/check_code_sizes.py` if the project
starts tracking another code language.

## Installing the hook

The repository uses [pre-commit](https://pre-commit.com/). Once per clone:

```bash
pip install pre-commit          # or: pipx install pre-commit
pre-commit install              # installs the git hook
```

The hook config lives in `.pre-commit-config.yaml` and runs both `gitleaks` and
`code-size-guard` on every commit.

## Running the checks locally

```bash
# Staged changes, exactly what the hook sees:
python scripts/check_code_sizes.py --staged

# Every tracked file, what CI runs:
python scripts/check_code_sizes.py --all

# Through pre-commit:
pre-commit run code-size-guard
```

The guard's own tests:

```bash
python scripts/test_check_code_sizes.py    # or: python -m pytest scripts/test_check_code_sizes.py
```

## When a commit is legitimately large

Intentional bulk work - a large generated migration, imported fixture data, a
vendored dependency - may exceed 1,000 changed lines. Bypass **only the commit
guard** for that commit:

```bash
ALLOW_LARGE_COMMIT=1 git commit -m "chore: import legacy payment fixtures"
```

The guard prints a warning and records what was allowed. Prefer to split first:
several small commits are easier to review, revert, and bisect than one large
one.

The file cap has no environment bypass. If an oversized file is unavoidable,
get a reviewer's agreement and use `SKIP=code-size-guard git commit` (pre-commit)
or `git commit --no-verify`. `--no-verify` also skips the secret scan, so avoid
it when possible.

## Splitting an oversized file

Do not clamp a file by moving arbitrary chunks around. Turn it into a package
named after the original module, with one sub-module per cohesive
responsibility:

```text
payment/views.py            ->  payment/views/
                                   __init__.py      # re-exports the public API
                                   checkout.py
                                   callbacks.py
                                   refunds.py
```

Guidelines:

* Keep `__init__.py` as the public surface: re-export the names that URLs,
  serializers, and tests import so callers do not change.
* Give each sub-module a single reason to exist (one workflow, one resource,
  one concern), not an arbitrary line budget.
* Tests follow the same rule: `payment/tests.py` becomes `payment/tests/`
  with files grouped by behaviour.
* Update every import and run the module's tests after each split, not only at
  the end.

## CI

`.github/workflows/code-size-guard.yml` runs the guard's tests and
`python scripts/check_code_sizes.py --all` on pushes and pull requests to
`main`.
