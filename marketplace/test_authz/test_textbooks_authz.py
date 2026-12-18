from datetime import timedelta

import pytest
from django.utils import timezone

from products.models import Product
from tests.factories import (
    CustomUserFactory,
    ProductFactory,
)

from .helpers import (
    _auth,
    _seller,
)

pytestmark = pytest.mark.django_db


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
        assert resp.status_code == 404
        textbook.refresh_from_db()
        assert textbook.title != 'Hijacked'

    def test_other_seller_cannot_delete(self, client):
        _, owner = _seller()
        other_user, _ = _seller()
        textbook = self._textbook(owner)
        resp = client.delete(
            f'/api/marketplace/textbooks/{textbook.isbn}/', **_auth(other_user)
        )
        assert resp.status_code == 404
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


class TestTextbookAdminAccess:
    ISBN = '9780000000100'

    def _admin(self):
        # Admins do not get a Student profile from the post_save signal.
        return CustomUserFactory(user_type='admin')

    def test_admin_without_seller_profile_can_patch(self, client):
        admin = self._admin()
        _, seller = _seller()
        textbook = ProductFactory(student=seller, isbn=self.ISBN, title='Before')

        resp = client.patch(
            f'/api/marketplace/textbooks/{self.ISBN}/',
            {'title': 'Admin edited'},
            content_type='application/json',
            **_auth(admin),
        )
        assert resp.status_code == 200
        textbook.refresh_from_db()
        assert textbook.title == 'Admin edited'

    def test_admin_without_seller_profile_can_delete(self, client):
        admin = self._admin()
        _, seller = _seller()
        textbook = ProductFactory(student=seller, isbn=self.ISBN)

        resp = client.delete(
            f'/api/marketplace/textbooks/{self.ISBN}/', **_auth(admin)
        )
        assert resp.status_code == 204
        assert not Product.objects.filter(pk=textbook.pk).exists()

    def test_admin_can_create_for_a_named_seller(self, client):
        admin = self._admin()
        _, seller = _seller()

        resp = client.post(
            '/api/marketplace/textbooks/',
            {'title': 'Admin created', 'price': '12.50', 'student': seller.id},
            content_type='application/json',
            **_auth(admin),
        )
        assert resp.status_code == 201
        created = Product.objects.get(pk=resp.json()['id'])
        assert created.student_id == seller.id

    def test_admin_create_without_seller_returns_400(self, client):
        admin = self._admin()

        resp = client.post(
            '/api/marketplace/textbooks/',
            {'title': 'No seller', 'price': '12.50'},
            content_type='application/json',
            **_auth(admin),
        )
        assert resp.status_code == 400

    def test_admin_patch_ambiguous_isbn_returns_409(self, client):
        admin = self._admin()
        _, seller_a = _seller()
        _, seller_b = _seller()
        ProductFactory(student=seller_a, isbn=self.ISBN)
        ProductFactory(student=seller_b, isbn=self.ISBN)

        resp = client.patch(
            f'/api/marketplace/textbooks/{self.ISBN}/',
            {'title': 'Ambiguous'},
            content_type='application/json',
            **_auth(admin),
        )
        assert resp.status_code == 409


class TestTextbookCreate:
    """Textbook metadata must persist and the listing must be searchable."""

    def test_create_persists_textbook_fields_and_appears_in_search(self, jwt_client_factory):
        user = CustomUserFactory(user_type='student')
        client = jwt_client_factory(user)
        payload = {
            'title': 'Organic Chemistry',
            'description': 'Second edition, good condition',
            'price': '42.50',
            'condition': 'good',
            'isbn': '9780000000123',
            'author': 'Clayden',
            'edition': '2nd',
            'course_code': 'CHEM201',
            'subject': 'Chemistry',
            'exchange_option': 'both',
        }

        resp = client.post(
            '/api/marketplace/textbooks/',
            payload,
            content_type='application/json',
        )

        assert resp.status_code == 201
        created = resp.json()
        for field, value in payload.items():
            assert created[field] == value, field
        assert created['isbn'] == '9780000000123'

        search = client.get(
            '/api/marketplace/textbooks/search/', {'search': 'Organic Chemistry'}
        )
        assert [row['id'] for row in search.json()['results']] == [created['id']]


class TestTextbookDuplicateIsbnResolution:
    ISBN = '9780000000099'

    def _listing(self, seller, **kwargs):
        return ProductFactory(student=seller, isbn=self.ISBN, **kwargs)

    def test_lookup_action_resolves_without_500(self, client):
        user, seller = _seller()
        self._listing(seller, title='First')
        self._listing(seller, title='Second')

        resp = client.get(
            f'/api/marketplace/textbooks/{self.ISBN}/lookup/', **_auth(user)
        )
        assert resp.status_code == 200

    def test_lookup_action_unknown_isbn_returns_404(self, client):
        user, _ = _seller()
        resp = client.get(
            '/api/marketplace/textbooks/9780000000000/lookup/', **_auth(user)
        )
        assert resp.status_code == 404

    def test_detail_read_with_duplicate_isbn_returns_a_visible_listing(self, client):
        user, seller = _seller()
        first = self._listing(seller, title='Visible one')
        second = self._listing(seller, title='Visible two')
        self._listing(seller, title='Draft one', is_draft=True)

        resp = client.get(f'/api/marketplace/textbooks/{self.ISBN}/', **_auth(user))
        assert resp.status_code == 200
        assert resp.json()['id'] in {first.id, second.id}

    def test_detail_read_returns_newest_visible_listing(self, client):
        user, seller = _seller()
        self._listing(
            seller,
            title='Older',
            created_at=timezone.now() - timedelta(days=1),
        )
        newest = self._listing(seller, title='Newest', created_at=timezone.now())

        resp = client.get(f'/api/marketplace/textbooks/{self.ISBN}/', **_auth(user))
        assert resp.status_code == 200
        assert resp.json()['id'] == newest.id

    def test_owner_patch_targets_own_listing(self, client):
        owner_user, owner = _seller()
        _, other = _seller()
        own = self._listing(owner, title='Mine')
        other_listing = self._listing(other, title='Theirs')

        resp = client.patch(
            f'/api/marketplace/textbooks/{self.ISBN}/',
            {'title': 'Mine updated'},
            content_type='application/json',
            **_auth(owner_user),
        )
        assert resp.status_code == 200
        own.refresh_from_db()
        other_listing.refresh_from_db()
        assert own.title == 'Mine updated'
        assert other_listing.title == 'Theirs'

    def test_owner_delete_targets_own_listing(self, client):
        owner_user, owner = _seller()
        _, other = _seller()
        own = self._listing(owner)
        other_listing = self._listing(other)

        resp = client.delete(
            f'/api/marketplace/textbooks/{self.ISBN}/', **_auth(owner_user)
        )
        assert resp.status_code == 204
        assert not Product.objects.filter(pk=own.pk).exists()
        assert Product.objects.filter(pk=other_listing.pk).exists()

    def test_seller_without_listing_gets_404(self, client):
        _, seller = _seller()
        outsider_user, _ = _seller()
        listing = self._listing(seller, title='Not theirs')

        resp = client.patch(
            f'/api/marketplace/textbooks/{self.ISBN}/',
            {'title': 'Hijacked'},
            content_type='application/json',
            **_auth(outsider_user),
        )
        assert resp.status_code == 404
        listing.refresh_from_db()
        assert listing.title == 'Not theirs'

    def test_owner_with_two_listings_same_isbn_gets_409(self, client):
        owner_user, owner = _seller()
        self._listing(owner, title='One')
        self._listing(owner, title='Two')

        resp = client.patch(
            f'/api/marketplace/textbooks/{self.ISBN}/',
            {'title': 'Ambiguous'},
            content_type='application/json',
            **_auth(owner_user),
        )
        assert resp.status_code == 409
