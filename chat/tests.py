import pytest

from chat.models import Conversation, Message
from tests.factories import CustomUserFactory, ProductFactory

pytestmark = pytest.mark.django_db

CONVERSATIONS_URL = '/api/chat/conversations/'


def _detail_url(conversation):
    return f'{CONVERSATIONS_URL}{conversation.pk}/'


def _conversation(*users, product=None):
    conversation = Conversation.objects.create(product=product)
    conversation.participants.add(*users)
    return conversation


class TestConversationAuth:
    def test_list_requires_auth(self, api_client):
        assert api_client.get(CONVERSATIONS_URL).status_code == 401

    def test_only_participants_see_a_conversation(self, jwt_client_factory):
        owner, stranger = CustomUserFactory(), CustomUserFactory()
        conversation = _conversation(owner)
        client = jwt_client_factory(stranger)

        assert client.get(CONVERSATIONS_URL).json()['results'] == []
        assert client.get(_detail_url(conversation)).status_code == 404


class TestConversationCreate:
    def test_requires_user_id(self, jwt_client_factory):
        client = jwt_client_factory(CustomUserFactory())

        resp = client.post(CONVERSATIONS_URL, {}, format='json')

        assert resp.status_code == 400
        assert resp.json() == {'error': 'user_id is required'}

    def test_unknown_user_is_404(self, jwt_client_factory):
        client = jwt_client_factory(CustomUserFactory())

        resp = client.post(
            CONVERSATIONS_URL,
            {'user_id': '00000000-0000-0000-0000-000000000000'},
            format='json',
        )

        assert resp.status_code == 404
        assert resp.json() == {'error': 'User not found'}

    def test_malformed_user_id_is_400(self, jwt_client_factory):
        client = jwt_client_factory(CustomUserFactory())

        resp = client.post(CONVERSATIONS_URL, {'user_id': 'not-a-uuid'}, format='json')

        assert resp.status_code == 400
        assert Conversation.objects.count() == 0

    def test_cannot_start_a_conversation_with_self(self, jwt_client_factory):
        user = CustomUserFactory()
        client = jwt_client_factory(user)

        resp = client.post(CONVERSATIONS_URL, {'user_id': str(user.id)}, format='json')

        assert resp.status_code == 400
        assert resp.json() == {'error': 'Cannot start a conversation with yourself'}

    def test_creates_conversation_with_both_participants(self, jwt_client_factory):
        me, other = CustomUserFactory(), CustomUserFactory()
        client = jwt_client_factory(me)

        resp = client.post(CONVERSATIONS_URL, {'user_id': str(other.id)}, format='json')

        assert resp.status_code == 201
        conversation = Conversation.objects.get(id=resp.json()['id'])
        assert set(conversation.participants.all()) == {me, other}
        assert conversation.product is None
        assert resp.json()['other_user']['id'] == str(other.id)

    def test_returns_the_existing_conversation_instead_of_a_duplicate(self, jwt_client_factory):
        me, other = CustomUserFactory(), CustomUserFactory()
        existing = _conversation(me, other)
        client = jwt_client_factory(me)

        resp = client.post(CONVERSATIONS_URL, {'user_id': str(other.id)}, format='json')

        assert resp.status_code == 200
        assert resp.json()['id'] == existing.id
        assert Conversation.objects.count() == 1

    def test_product_scopes_the_existing_conversation_lookup(self, jwt_client_factory):
        me, other = CustomUserFactory(), CustomUserFactory()
        product = ProductFactory()
        _conversation(me, other)  # no product
        client = jwt_client_factory(me)

        resp = client.post(
            CONVERSATIONS_URL,
            {'user_id': str(other.id), 'product_id': product.id},
            format='json',
        )

        assert resp.status_code == 201
        assert Conversation.objects.count() == 2
        assert resp.json()['product']['id'] == product.id

    def test_unknown_product_is_400_or_404(self, jwt_client_factory):
        me, other = CustomUserFactory(), CustomUserFactory()
        client = jwt_client_factory(me)

        resp = client.post(
            CONVERSATIONS_URL,
            {'user_id': str(other.id), 'product_id': 999999},
            format='json',
        )

        assert resp.status_code in (400, 404)
        assert Conversation.objects.count() == 0

    def test_malformed_product_id_is_400(self, jwt_client_factory):
        me, other = CustomUserFactory(), CustomUserFactory()
        client = jwt_client_factory(me)

        resp = client.post(
            CONVERSATIONS_URL,
            {'user_id': str(other.id), 'product_id': 'not-an-int'},
            format='json',
        )

        assert resp.status_code == 400
        assert Conversation.objects.count() == 0


class TestConversationMessages:
    def test_get_lists_messages(self, jwt_client_factory):
        me, other = CustomUserFactory(), CustomUserFactory()
        conversation = _conversation(me, other)
        Message.objects.create(conversation=conversation, sender=other, content='hello')
        client = jwt_client_factory(me)

        resp = client.get(f'{_detail_url(conversation)}messages/')

        assert resp.status_code == 200
        assert [m['content'] for m in resp.json()] == ['hello']

    def test_post_requires_content(self, jwt_client_factory):
        me, other = CustomUserFactory(), CustomUserFactory()
        conversation = _conversation(me, other)
        client = jwt_client_factory(me)

        resp = client.post(
            f'{_detail_url(conversation)}messages/', {'content': '   '}, format='json'
        )

        assert resp.status_code == 400
        assert resp.json() == {'error': 'Content is required'}

    def test_post_creates_message_and_bumps_conversation(self, jwt_client_factory):
        me, other = CustomUserFactory(), CustomUserFactory()
        conversation = _conversation(me, other)
        before = conversation.updated_at
        client = jwt_client_factory(me)

        resp = client.post(
            f'{_detail_url(conversation)}messages/', {'content': 'hi there'}, format='json'
        )

        assert resp.status_code == 201
        message = Message.objects.get(id=resp.json()['id'])
        assert message.sender == me
        assert message.content == 'hi there'
        conversation.refresh_from_db()
        assert conversation.updated_at >= before
        assert conversation.updated_at == message.created_at

    def test_non_participant_cannot_read_messages(self, jwt_client_factory):
        owner = CustomUserFactory()
        conversation = _conversation(owner)
        client = jwt_client_factory(CustomUserFactory())

        assert client.get(f'{_detail_url(conversation)}messages/').status_code == 404


class TestConversationProductVisibility:
    """Only publicly listed products can be attached to a conversation."""

    def test_draft_product_is_not_attachable(self, jwt_client_factory):
        me, other = CustomUserFactory(), CustomUserFactory()
        draft = ProductFactory(is_draft=True)

        resp = jwt_client_factory(me).post(
            CONVERSATIONS_URL,
            {'user_id': str(other.id), 'product_id': draft.id},
            format='json',
        )

        assert resp.status_code == 404
        assert Conversation.objects.count() == 0

    def test_visible_product_is_attachable(self, jwt_client_factory):
        me, other = CustomUserFactory(), CustomUserFactory()
        product = ProductFactory()

        resp = jwt_client_factory(me).post(
            CONVERSATIONS_URL,
            {'user_id': str(other.id), 'product_id': product.id},
            format='json',
        )

        assert resp.status_code == 201
        assert resp.json()['product']['id'] == product.id


class TestConversationRead:
    def test_marks_only_the_other_side_messages_as_read(self, jwt_client_factory):
        me, other = CustomUserFactory(), CustomUserFactory()
        conversation = _conversation(me, other)
        incoming = Message.objects.create(conversation=conversation, sender=other, content='in')
        outgoing = Message.objects.create(conversation=conversation, sender=me, content='out')
        client = jwt_client_factory(me)

        resp = client.patch(f'{_detail_url(conversation)}read/')

        assert resp.status_code == 200
        assert resp.json() == {'status': 'marked as read'}
        incoming.refresh_from_db()
        outgoing.refresh_from_db()
        assert incoming.read is True
        assert outgoing.read is False


class TestConversationDestroy:
    def test_leaving_keeps_the_conversation_for_the_other_participant(self, jwt_client_factory):
        me, other = CustomUserFactory(), CustomUserFactory()
        conversation = _conversation(me, other)
        client = jwt_client_factory(me)

        resp = client.delete(_detail_url(conversation))

        assert resp.status_code == 204
        conversation.refresh_from_db()
        assert list(conversation.participants.all()) == [other]

    def test_last_participant_deletes_the_conversation(self, jwt_client_factory):
        me = CustomUserFactory()
        conversation = _conversation(me)
        client = jwt_client_factory(me)

        resp = client.delete(_detail_url(conversation))

        assert resp.status_code == 204
        assert not Conversation.objects.filter(id=conversation.id).exists()
