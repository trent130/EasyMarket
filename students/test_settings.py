"""Settings module used by the test suite.

``students/settings.py`` fails closed when ``DEBUG=False`` (production mode),
so tests opt into development settings by default, mirroring CI
(see .github/workflows/django.yml). Tests that need production behavior set
the environment explicitly (e.g. students/tests/test_settings.py).
"""
import os

os.environ.setdefault('DEBUG', 'True')

from students.settings import *  # noqa: E402,F401,F403

# Real password hashing dominates suite runtime (each user factory call pays
# the full default hasher cost). MD5 is fast and this module is only ever used
# by the test suite. Tests that exercise hashing behavior override this
# per-test (see users/tests/test_auth_hardening.py).
PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']
