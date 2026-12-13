"""Settings module used by the test suite.

``students/settings.py`` fails closed when ``DEBUG=False`` (production mode),
so tests opt into development settings by default, mirroring CI
(see .github/workflows/django.yml). Tests that need production behavior set
the environment explicitly (e.g. students/tests/test_settings.py).
"""
import os

os.environ.setdefault('DEBUG', 'True')

from students.settings import *  # noqa: E402,F401,F403
