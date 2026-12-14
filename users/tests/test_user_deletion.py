"""Deleting an account must never delete financial history."""
import json

import pytest
from django.contrib.admin.models import DELETION, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.db.models.deletion import ProtectedError
from django.urls import reverse

from adminapp.models import AuditLog
from orders.models import Order, Refund
from payment.models import PaymentAuditLog, Transaction
from tests.factories import OrderFactory, OrderItemFactory, ProductFactory, TransactionFactory
from users.models import CustomUser, Student
from users.services import (
    ProtectedUserError,
    anonymize_user,
    deactivate_user,
    delete_user,
    financial_history,
    has_financial_history,
)

pytestmark = pytest.mark.django_db


def make_user(email='member@example.com', username='member'):
    return CustomUser.objects.create_user(
        email=email, username=username, password='StrongPass1!', user_type='student'
    )


def make_seller_with_sold_product():
    """A seller whose product is referenced by an order item (PROTECT)."""
    seller = make_user(email='seller@example.com', username='seller')
    student = Student.objects.get(user=seller)
    product = ProductFactory(student=student)
    OrderItemFactory(order=OrderFactory(), product=product)
    return seller


@pytest.fixture
def superuser_client(client):
    admin_user = CustomUser.objects.create_superuser(
        email='admin@example.com', username='admin', password='adminpass'
    )
    client.force_login(admin_user)
    return client


class TestDeleteUserService:
    def test_user_with_order_is_protected(self):
        user = make_user()
        order = OrderFactory(user=user)

        with pytest.raises(ProtectedUserError):
            delete_user(user)

        assert CustomUser.objects.filter(pk=user.pk).exists()
        assert Order.objects.filter(pk=order.pk).exists()

    def test_user_with_transaction_is_protected(self):
        user = make_user()
        transaction = TransactionFactory(user=user)

        with pytest.raises(ProtectedUserError):
            delete_user(user)

        assert CustomUser.objects.filter(pk=user.pk).exists()
        assert Transaction.objects.filter(pk=transaction.pk).exists()

    def test_user_without_history_is_deleted(self):
        user = make_user()

        delete_user(user)

        assert not CustomUser.objects.filter(pk=user.pk).exists()

    def test_seller_with_sold_products_is_protected(self):
        seller = make_seller_with_sold_product()

        with pytest.raises(ProtectedUserError):
            delete_user(seller)

        assert CustomUser.objects.filter(pk=seller.pk).exists()

    def test_financial_history_counts_records(self):
        user = make_user()
        OrderFactory(user=user)
        transaction = TransactionFactory(user=user)
        PaymentAuditLog.objects.create(actor=user, action='refund', details={})

        history = financial_history(user)

        assert history['orders'] == 1
        assert history['transactions'] == 1
        assert history['payment audit logs'] == 1
        assert has_financial_history(user) is True
        assert transaction.pk is not None

    def test_order_survives_a_direct_user_delete(self):
        # Defense in depth: even bypassing the service, the FK is SET_NULL.
        user = make_user()
        order = OrderFactory(user=user)

        user.delete()

        order.refresh_from_db()
        assert order.user_id is None

    def test_refund_protects_its_order(self):
        user = make_user()
        order = OrderFactory(user=user)
        Refund.objects.create(order=order, reason='not delivered')

        with pytest.raises(ProtectedError):
            order.delete()

    def test_admin_audit_log_survives_user_deletion(self):
        user = make_user()
        log = AuditLog.objects.create(user=user, action='login', model_name='CustomUser')

        delete_user(user)

        log.refresh_from_db()
        assert log.user_id is None

    def test_audit_log_serializer_handles_a_deleted_user(self):
        from adminapp.serializers import AuditLogSerializer

        user = make_user()
        log = AuditLog.objects.create(user=user, action='login', model_name='CustomUser')
        user.delete()

        log.refresh_from_db()
        assert AuditLogSerializer(log).data['user_name'] is None

    def test_payment_receipt_serializer_handles_a_deleted_user(self):
        from payment.serializers import PaymentReceiptSerializer

        transaction = TransactionFactory(user=None)

        assert PaymentReceiptSerializer(transaction).data['customer_name'] == 'Deleted customer'


class TestRetireInsteadOfDelete:
    def test_deactivate_signs_out_and_keeps_records(self):
        user = make_user()
        order = OrderFactory(user=user)
        version = user.token_version

        deactivate_user(user)

        user.refresh_from_db()
        assert user.is_active is False
        assert user.token_version == version + 1
        assert Order.objects.filter(pk=order.pk, user=user).exists()

    def test_anonymize_scrubs_pii_but_keeps_financial_records(self):
        user = make_user()
        order = OrderFactory(user=user)

        anonymize_user(user)

        user.refresh_from_db()
        assert user.email == f'deleted-{user.pk}@invalid.local'
        assert user.username == f'deleted-{user.pk}'
        assert user.first_name == ''
        assert user.last_name == ''
        assert user.is_active is False
        assert user.has_usable_password() is False
        order.refresh_from_db()
        assert order.user_id == user.pk


class TestAdminDeletion:
    def test_delete_page_is_blocked_by_financial_history(self, superuser_client):
        user = make_user()
        OrderFactory(user=user)

        resp = superuser_client.post(
            reverse('admin:users_customuser_delete', args=[user.pk]),
            {'post': 'yes'},
        )

        assert resp.status_code == 302
        assert CustomUser.objects.filter(pk=user.pk).exists()

    def test_delete_page_works_without_financial_history(self, superuser_client):
        user = make_user()

        superuser_client.post(
            reverse('admin:users_customuser_delete', args=[user.pk]),
            {'post': 'yes'},
        )

        assert not CustomUser.objects.filter(pk=user.pk).exists()

    def test_deactivate_action(self, superuser_client):
        user = make_user()

        superuser_client.post(
            reverse('admin:users_customuser_changelist'),
            {'action': 'deactivate_users', '_selected_action': [str(user.pk)]},
        )

        user.refresh_from_db()
        assert user.is_active is False

    def test_anonymize_action(self, superuser_client):
        user = make_user()

        superuser_client.post(
            reverse('admin:users_customuser_changelist'),
            {'action': 'anonymize_users', '_selected_action': [str(user.pk)]},
        )

        user.refresh_from_db()
        assert user.email.startswith('deleted-')

    def test_delete_action_keeps_protected_users(self, superuser_client):
        protected = make_user(email='protected@example.com', username='protected')
        OrderFactory(user=protected)
        plain = make_user(email='plain@example.com', username='plain')

        superuser_client.post(
            reverse('admin:users_customuser_changelist'),
            {
                'action': 'delete_users',
                '_selected_action': [str(protected.pk), str(plain.pk)],
            },
        )

        assert CustomUser.objects.filter(pk=protected.pk).exists()
        assert not CustomUser.objects.filter(pk=plain.pk).exists()

    def test_delete_page_warns_without_success_message(self, superuser_client):
        user = make_user()
        OrderFactory(user=user)

        resp = superuser_client.post(
            reverse('admin:users_customuser_delete', args=[user.pk]),
            {'post': 'yes'},
            follow=True,
        )

        assert CustomUser.objects.filter(pk=user.pk).exists()
        content = resp.content.decode()
        assert 'cannot be deleted' in content
        assert 'deleted successfully' not in content

    def _deletion_logs(self, user):
        return LogEntry.objects.filter(
            action_flag=DELETION,
            content_type=ContentType.objects.get_for_model(CustomUser),
            object_id=str(user.pk),
        )

    def test_blocked_delete_writes_no_deletion_log(self, superuser_client):
        user = make_user()
        OrderFactory(user=user)

        superuser_client.post(
            reverse('admin:users_customuser_delete', args=[user.pk]),
            {'post': 'yes'},
        )

        assert CustomUser.objects.filter(pk=user.pk).exists()
        assert not self._deletion_logs(user).exists()

    def test_completed_delete_writes_a_deletion_log(self, superuser_client):
        user = make_user()

        superuser_client.post(
            reverse('admin:users_customuser_delete', args=[user.pk]),
            {'post': 'yes'},
        )

        assert not CustomUser.objects.filter(pk=user.pk).exists()
        assert self._deletion_logs(user).exists()

    def test_popup_delete_of_a_blocked_user_does_not_report_deletion(
        self, superuser_client
    ):
        user = make_user()
        OrderFactory(user=user)

        resp = superuser_client.post(
            reverse('admin:users_customuser_delete', args=[user.pk]),
            {'post': 'yes', '_popup': '1'},
        )

        assert resp.status_code == 200
        assert CustomUser.objects.filter(pk=user.pk).exists()
        assert not self._deletion_logs(user).exists()
        popup_data = json.loads(resp.context['popup_response_data'])
        assert popup_data['action'] != 'delete'
        assert popup_data['value'] == str(user.pk)

    def test_delete_page_blocks_a_seller_with_protected_products(self, superuser_client):
        seller = make_seller_with_sold_product()

        resp = superuser_client.post(
            reverse('admin:users_customuser_delete', args=[seller.pk]),
            {'post': 'yes'},
        )

        assert resp.status_code == 200
        assert 'Cannot delete' in resp.content.decode()
        assert CustomUser.objects.filter(pk=seller.pk).exists()

    def test_delete_action_reports_protected_seller(self, superuser_client):
        seller = make_seller_with_sold_product()

        resp = superuser_client.post(
            reverse('admin:users_customuser_changelist'),
            {'action': 'delete_users', '_selected_action': [str(seller.pk)]},
            follow=True,
        )

        assert CustomUser.objects.filter(pk=seller.pk).exists()
        assert 'kept' in resp.content.decode()
