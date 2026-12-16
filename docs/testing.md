# Testing

The backend test suite runs on pytest + pytest-django.

```bash
# Full suite (SQLite, no external services; students/test_settings.py supplies
# a test-only JWT_SIGNING_KEY)
SECRET_KEY=test DEBUG=True python -m pytest

# With coverage (threshold enforced in CI)
SECRET_KEY=test DEBUG=True python -m pytest --cov --cov-fail-under=87

# Lint (ruff, configured in ruff.toml)
ruff check .
```

## Layout

- `conftest.py` holds the shared fixtures: `api_client` and
  `jwt_client_factory(user)` (a factory returning a JWT-authenticated DRF
  client), plus `collect_ignore` for
  `users/management/commands/test_fixtures.py` (a database-wiping management
  command that must never be collected as a test).
- `tests/factories.py` contains the factory-boy model factories.
- App tests live next to their app (`<app>/tests.py`, `<app>/tests/`).
- `pytest.ini` sets `DJANGO_SETTINGS_MODULE` and `--nomigrations`; the test
  database is built from models, so migrations are checked separately in CI
  (`manage.py makemigrations --check --dry-run` for the project apps).

## Type checking

mypy is intentionally not part of the toolchain yet. The codebase is
unannotated Django code: even with `django-stubs` and its plugin, a modest
config reports dozens of errors in a handful of apps (missing model
attributes inferred from dynamic managers, implicit `Optional`, untyped view
return values), and a useful config would require annotating the whole
codebase first. That cleanup is a separate refactor; linting (ruff) is the
quality gate for now.
