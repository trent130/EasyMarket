import pytest
from django.core.cache import cache
from rest_framework.settings import api_settings

from staticpages.models import StaticPage
from tests.factories import CustomUserFactory
from users.models import CustomUser

pytestmark = pytest.mark.django_db


def _set_throttle_rate(monkeypatch, scope, rate):
    """Lower one DRF throttle rate for this test.

    SimpleRateThrottle binds THROTTLE_RATES at import time, so the shared
    rates dict is patched in place (monkeypatch restores it afterwards)
    instead of replacing settings.REST_FRAMEWORK.
    """
    monkeypatch.setitem(api_settings.DEFAULT_THROTTLE_RATES, scope, rate)


class TestFooterAPI:
    def test_get_footer_data(self, client):
        resp = client.get("/api/footer/")
        assert resp.status_code == 200
        # No ContactInfo row exists, so the footer must serialise a null
        # contact block instead of crashing on a missing dict key.
        assert resp.json()["contactInfo"] is None


class TestStaticPageAPI:
    def test_unpublished_home_page_is_not_public(self, client):
        StaticPage.objects.create(
            title="Home",
            content="Draft home",
            slug="home",
            is_published=False,
        )

        resp = client.get("/api/pages/home/")

        assert resp.status_code == 404

    def test_authenticated_non_admin_cannot_mutate_static_pages(self, jwt_client_factory):
        user = CustomUser.objects.create_user(
            email="static-page-user@example.com",
            username="static-page-user",
            first_name="Regular",
            password="StrongPass1!",
        )
        client = jwt_client_factory(user)

        resp = client.post(
            "/api/pages/",
            {"title": "Injected", "content": "Injected", "slug": "injected"},
        )

        assert resp.status_code == 403
        assert not StaticPage.objects.filter(slug="injected").exists()

    def test_role_admin_without_staff_can_mutate_static_pages(self, jwt_client_factory):
        admin = CustomUserFactory(user_type='admin', is_staff=False)
        client = jwt_client_factory(admin)

        resp = client.post(
            "/api/pages/",
            {"title": "Admin page", "content": "Written by an app admin"},
        )

        assert resp.status_code == 201
        assert StaticPage.objects.filter(title="Admin page").exists()

    def test_role_admin_without_staff_sees_unpublished_pages(self, jwt_client_factory):
        admin = CustomUserFactory(user_type='admin', is_staff=False)
        draft = StaticPage.objects.create(
            title="Draft", content="WIP", slug="draft", is_published=False
        )

        resp = jwt_client_factory(admin).get("/api/pages/")

        assert resp.status_code == 200
        assert str(draft.id) in [str(page["id"]) for page in resp.json()["results"]]


class TestSiteSettingsAPI:
    def test_settings_endpoint_returns_configured_values(self, client, settings):
        settings.SITE_NAME = 'Probe Market'
        settings.CONTACT_EMAIL = 'support@example.com'
        cache.delete('site_settings')

        resp = client.get('/api/settings/')

        assert resp.status_code == 200
        body = resp.json()
        assert body['site_name'] == 'Probe Market'
        assert body['contact_email'] == 'support@example.com'
        assert body['maintenance_mode'] is False


class TestContactMessageAPI:
    def test_contact_message_sends_notification(
        self, client, mailoutbox, settings
    ):
        settings.CONTACT_EMAIL = 'inbox@example.com'

        resp = client.post(
            '/api/contact/',
            {
                'name': 'Ada',
                'email': 'ada@example.com',
                'message': 'Is this still available?',
            },
        )

        assert resp.status_code == 201
        assert len(mailoutbox) == 1
        assert mailoutbox[0].to == ['inbox@example.com']
        assert 'Ada' in mailoutbox[0].subject


class TestStaticPagePublicReads:
    def test_list_shows_only_published_pages(self, client):
        published = StaticPage.objects.create(
            title="About", content="About us", slug="about", is_published=True
        )
        StaticPage.objects.create(
            title="Draft", content="WIP", slug="draft", is_published=False
        )

        resp = client.get("/api/pages/")

        assert resp.status_code == 200
        slugs = [page["slug"] for page in resp.json()["results"]]
        assert slugs == [published.slug]

    def test_published_page_and_meta_are_public(self, client):
        page = StaticPage.objects.create(
            title="Privacy", content="Privacy policy", slug="privacy", is_published=True
        )

        detail = client.get(f"/api/pages/{page.slug}/")
        meta = client.get(f"/api/pages/{page.slug}/meta/")

        assert detail.status_code == 200
        assert detail.json()["content"] == "Privacy policy"
        assert meta.status_code == 200
        assert meta.json()["title"] == "Privacy"

    def test_home_returns_the_published_home_page_or_404(self, client):
        missing = client.get("/api/pages/home/")
        page = StaticPage.objects.create(
            title="Home", content="Welcome", slug="home", is_published=True
        )
        found = client.get("/api/pages/home/")

        assert missing.status_code == 404
        assert found.status_code == 200
        assert found.json()["id"] == page.id


class TestFAQPublicReads:
    def test_search_requires_a_query_and_matches_questions(self, client):
        from staticpages.models import Faq

        Faq.objects.create(question="How do I pay?", answer="M-Pesa", is_published=True)
        Faq.objects.create(question="Hidden?", answer="No", is_published=False)

        empty = client.get("/api/faqs/search/")
        match = client.get("/api/faqs/search/", {"q": "pay"})
        hidden = client.get("/api/faqs/search/", {"q": "Hidden"})

        assert empty.status_code == 200
        assert empty.json() == []
        assert [faq["question"] for faq in match.json()] == ["How do I pay?"]
        assert hidden.json() == []


class TestContactMessageValidation:
    def test_missing_fields_are_rejected(self, client):
        resp = client.post("/api/contact/", {"name": "Ada"})
        assert resp.status_code == 400

    def test_invalid_email_is_rejected(self, client):
        resp = client.post(
            "/api/contact/",
            {"name": "Ada", "email": "not-an-email", "message": "Hello"},
        )
        assert resp.status_code == 400


class TestPublicWriteThrottles:
    def test_contact_posts_are_throttled(self, client, monkeypatch):
        _set_throttle_rate(monkeypatch, 'public_contact', '1/min')
        payload = {
            'name': 'Ada',
            'email': 'ada@example.com',
            'message': 'Is this still available?',
        }

        first = client.post('/api/contact/', payload)
        second = client.post('/api/contact/', payload)

        assert first.status_code == 201
        assert second.status_code == 429

    def test_newsletter_subscriptions_are_throttled(self, client, monkeypatch):
        _set_throttle_rate(monkeypatch, 'public_newsletter', '1/min')
        payload = {'email': 'ada@example.com'}

        first = client.post('/api/newsletter/subscribe/', payload)
        second = client.post('/api/newsletter/subscribe/', payload)

        assert first.status_code == 200
        assert second.status_code == 429


class TestNewsletterAndFeedback:
    def test_newsletter_accepts_a_valid_email(self, client):
        resp = client.post("/api/newsletter/subscribe/", {"email": "ada@example.com"})
        assert resp.status_code == 200
        assert resp.json() == {"status": "subscribed"}

    def test_feedback_requires_auth(self, client):
        assert client.post("/api/feedback/", {"message": "Great"}).status_code == 401
