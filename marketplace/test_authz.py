import pytest
from rest_framework_simplejwt.tokens import AccessToken

from products.models import Product
from tests.factories import (
    CustomUserFactory,
    ProductFactory,
)

pytestmark = pytest.mark.django_db


def _auth(user):
    return {'HTTP_AUTHORIZATION': f'Bearer {AccessToken.for_user(user)}'}


def _seller():
    user = CustomUserFactory(user_type='student')
    return user, user.student_profile


class TestTextbookViewSetAuthorization:
    def _textbook(self, seller, isbn='9780000000001', **kwargs):
        return ProductFactory(student=seller, isbn=isbn, **kwargs)

    def test_detail_resolves_by_isbn(self, client):
        user, seller = _seller()
        textbook = self._textbook(seller)
        resp = client.get(
            f'/api/marketplace/textbooks/{textbook.isbn}/', **_auth(user)
        )
        assert resp.status_code == 200
        assert resp.json()['id'] == textbook.id

    def test_owner_can_update_by_isbn(self, client):
        user, seller = _seller()
        textbook = self._textbook(seller)
        resp = client.patch(
            f'/api/marketplace/textbooks/{textbook.isbn}/',
            {'title': 'Updated title'},
            content_type='application/json',
            **_auth(user),
        )
        assert resp.status_code == 200
        textbook.refresh_from_db()
        assert textbook.title == 'Updated title'

    def test_other_seller_cannot_update(self, client):
        _, owner = _seller()
        other_user, _ = _seller()
        textbook = self._textbook(owner)
        resp = client.patch(
            f'/api/marketplace/textbooks/{textbook.isbn}/',
            {'title': 'Hijacked'},
            content_type='application/json',
            **_auth(other_user),
        )
        assert resp.status_code == 403
        textbook.refresh_from_db()
        assert textbook.title != 'Hijacked'

    def test_other_seller_cannot_delete(self, client):
        _, owner = _seller()
        other_user, _ = _seller()
        textbook = self._textbook(owner)
        resp = client.delete(
            f'/api/marketplace/textbooks/{textbook.isbn}/', **_auth(other_user)
        )
        assert resp.status_code == 403
        assert Product.objects.filter(pk=textbook.pk).exists()

    def test_owner_can_delete(self, client):
        user, seller = _seller()
        textbook = self._textbook(seller)
        resp = client.delete(
            f'/api/marketplace/textbooks/{textbook.isbn}/', **_auth(user)
        )
        assert resp.status_code == 204
        assert not Product.objects.filter(pk=textbook.pk).exists()

    def test_student_field_is_not_writable(self, client):
        user, seller = _seller()
        _, other_seller = _seller()
        textbook = self._textbook(seller)
        resp = client.patch(
            f'/api/marketplace/textbooks/{textbook.isbn}/',
            {'student': other_seller.id},
            content_type='application/json',
            **_auth(user),
        )
        assert resp.status_code == 200
        textbook.refresh_from_db()
        assert textbook.student_id == seller.id

    def test_anonymous_cannot_write(self, client):
        _, seller = _seller()
        textbook = self._textbook(seller)
        resp = client.patch(
            f'/api/marketplace/textbooks/{textbook.isbn}/',
            {'title': 'Anon'},
            content_type='application/json',
        )
        assert resp.status_code == 401
