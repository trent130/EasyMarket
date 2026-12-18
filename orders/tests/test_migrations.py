import importlib

import pytest
from django.apps import apps as django_apps
from django.db import connection, migrations, models

from orders.models import Refund
from tests.factories import (
    OrderFactory,
)

pytestmark = pytest.mark.django_db


class TestRefundDedupeMigration:
    """0009 must reconcile duplicates without deleting Refund rows."""

    MIGRATION = 'orders.migrations.0009_refund_unique_open_per_order'

    @classmethod
    def _run(cls):
        module = importlib.import_module(cls.MIGRATION)
        module._reconcile_duplicate_open_refunds(django_apps)

    def test_keeps_every_row_and_leaves_one_open_refund_per_order(self):
        order = OrderFactory()
        Refund.objects.create(order=order, reason='First')
        untouched = Refund.objects.create(
            order=OrderFactory(), reason='Only one', status='approved'
        )

        # The test schema already has the new constraint (--nomigrations
        # builds it from the models), so drop its index to recreate the
        # pre-migration data. The surrounding test transaction rolls the
        # DDL back afterwards (SQLite and PostgreSQL support this).
        with connection.cursor() as cursor:
            cursor.execute('DROP INDEX unique_open_refund_per_order')
        Refund.objects.create(order=order, reason='Second')
        approved = Refund.objects.create(
            order=order, reason='Third', status='approved'
        )

        self._run()

        assert Refund.objects.filter(order=order).count() == 3
        assert Refund.objects.filter(
            order=order, status__in=('pending', 'approved')
        ).count() == 1
        keeper = Refund.objects.get(
            order=order, status__in=('pending', 'approved')
        )
        assert keeper.pk == approved.pk
        for rejected in Refund.objects.filter(order=order, status='rejected'):
            assert '[deduplicated' in rejected.reason
        untouched.refresh_from_db()
        assert untouched.status == 'approved'

    def test_migration_declares_the_partial_unique_constraint(self):
        """The data fix alone is not enough: 0009 must add the constraint.

        The suite runs with --nomigrations, so the test schema gets the index
        from the model; without this check a no-op 0009 would still pass.
        """
        module = importlib.import_module(self.MIGRATION)

        constraints = [
            operation.constraint
            for operation in module.Migration.operations
            if isinstance(operation, migrations.AddConstraint)
        ]

        assert len(constraints) == 1
        constraint = constraints[0]
        assert constraint.name == 'unique_open_refund_per_order'
        assert tuple(constraint.fields) == ('order',)
        assert constraint.condition == models.Q(
            status__in=module.OPEN_REFUND_STATUSES
        )
