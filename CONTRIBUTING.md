# Contributing to EasyMarket

Thanks for helping improve EasyMarket, the student marketplace backend. This
guide covers the local workflow. The project follows its
[Code of Conduct](CODE_OF_CONDUCT.md).

## Getting started

1. Read the [README](README.md) installation steps: Python 3.14, `uv` (or pip),
   a local `.env` copied from `.env.example`, and `python manage.py migrate`.
2. Fork the repository and create a branch from `main`:
   `git checkout -b fix/my-fix`.
3. Install the pre-commit hooks once per clone:
   `pip install pre-commit && pre-commit install`.
   They run the secret scan and the code-size guard on every commit.

## Before you open a pull request

Run the same checks CI runs:

```bash
# Tests (SQLite, no external services)
SECRET_KEY=test DEBUG=True python -m pytest

# Coverage threshold used by CI
SECRET_KEY=test DEBUG=True python -m pytest --cov --cov-fail-under=87

# Lint
ruff check .

# Missing migrations for the project's own apps
python manage.py makemigrations products users orders payment marketplace staticpages adminapp chat events --check --dry-run
```

See [docs/testing.md](docs/testing.md) for details on the test layout.

## Code size rules

Keep each code file at 500 lines or fewer and each commit under 1,000 changed
lines where practical. Split large changes into smaller, logical commits. The
pre-commit hook enforces both limits; intentional bulk work can bypass the
commit guard with `ALLOW_LARGE_COMMIT=1 git commit ...`.

When a file grows past 500 lines, split it into a package named after the
module (`payment/views.py` -> `payment/views/`) with cohesive sub-modules and
re-exports in `__init__.py`. Do not clamp a file by moving arbitrary chunks
around. Full policy: [docs/code-size-rules.md](docs/code-size-rules.md).

## Commit and pull request conventions

- Use a short, scoped subject such as `fix(payment): reject expired M-Pesa callbacks`
  or `docs: document the accessibility reporting path`.
- Keep one concern per commit; do not mix a refactor with a behaviour change.
- In the pull request, describe what changed, why, and how you tested it.
  Link the issue it closes (`Closes #123`).
- CI must pass. A maintainer reviews every pull request before merge.
- Do not force-push a branch under review unless asked to.

## Reporting issues

Use the GitHub issue templates: bug reports, feature requests. Include the
Python/Django version, the database you used, and a traceback when relevant.

**Security vulnerabilities:** do not open a public issue. Follow
[SECURITY.md](SECURITY.md).

**Accessibility barriers:** see [ACCESSIBILITY.md](ACCESSIBILITY.md) for
supported environments and how to report them.

## Questions

Open a GitHub issue with the `question` label, or contact the maintainer listed
in the README.
