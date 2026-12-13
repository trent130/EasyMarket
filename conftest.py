# users/management/commands/test_fixtures.py is a management command that
# clears the database before recreating demo data. It must never be collected
# as a test module, or a test run could wipe the test database mid-suite.
collect_ignore = ["users/management/commands/test_fixtures.py"]
