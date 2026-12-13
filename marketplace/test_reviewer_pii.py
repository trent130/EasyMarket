import pytest
from rest_framework.test import APIClient

from marketplace.models import WishList
from tests.factories import CustomUserFactory, ProductFactory, ReviewFactory

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _settings(settings):
    settings.SECURE_SSL_REDIRECT = False


@pytest.fixture
def api_client():
    client = APIClient()
    client.user = CustomUserFactory()
    client.force_authenticate(user=client.user)
    return client


def test_review_payload_has_minimal_reviewer(api_client):
    review = ReviewFactory(reviewer=api_client.user)

    response = api_client.get("/api/marketplace/reviews/")

    assert response.status_code == 200
    reviewer = response.data["results"][0]["reviewer"]
    assert set(reviewer) == {"id", "username", "avatar"}
    assert reviewer["username"] == api_client.user.username
    assert "email" not in reviewer
    assert "phone_number" not in reviewer
    assert "date_of_birth" not in reviewer
    assert "student_id" not in reviewer


def test_wishlist_seller_has_no_email(api_client):
    product = ProductFactory()
    wishlist = WishList.objects.get(user=api_client.user)
    wishlist.products.add(product)

    response = api_client.get(f"/api/marketplace/wishlist/{wishlist.pk}/")

    assert response.status_code == 200
    seller = response.data["products"][0]["seller"]
    assert "email" not in seller
    assert seller["username"] == product.student.user.username
