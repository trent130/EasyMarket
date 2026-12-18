"""Seed the development database with test data.

Django only discovers management commands that are modules (it skips
packages), so this stays a thin module: the implementation lives in the
``_create_test_data`` package next to it, split by seeding step, and
``Command`` is re-exported here for ``manage.py create_test_data`` and
``call_command('create_test_data')``.
"""

from users.management.commands._create_test_data import Command

__all__ = ['Command']
