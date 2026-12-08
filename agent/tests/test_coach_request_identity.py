import json
import uuid
from unittest.mock import patch
from django.test import TransactionTestCase, override_settings
from tracker.models import ChatMessage, Profile, User, WaterEntry
from tracker.tests.test_assist import AI
from tracker.tests.test_coach_stream import provider, calling, written
from .feature_flags import with_water

@override_settings(**AI, AI_RATE_LIMIT_PER_MINUTE=1000, AI_RATE_LIMIT_PER_HOUR=10000)
class CoachRequestIdentityTests(TransactionTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='retry@example.invalid', email='retry@example.invalid')
        Profile.objects.create(user=self.user)
        self.client.force_login(self.user)
        self.identity = str(uuid.uuid4())
        self.payload = {'message': '300 ml su içtim', 'request_id': self.identity}

    def post(self, data=None, stream=False):
        return self.client.post('/api/ai/chat/', json.dumps(data or self.payload), content_type='application/json',
                                **({'HTTP_ACCEPT': 'text/event-stream'} if stream else {}))

    def consume(self, response):
        return [json.loads(block[6:]) for block in b''.join(response.streaming_content).decode().split('\n\n') if block]

    def complete(self):
        with patch('tracker.assist.client.provider_stream', side_effect=[
            provider(*calling('log_water', {'amount_ml': 300}, said='Ekliyorum.')),
            provider(*written('Üç yüz mililitre suyu ekledim.')),
        ]):
            return self.consume(self.post(stream=True))[-1]

    @with_water
    def test_completed_stream_replays_without_repeating_tool_changes(self):
        done = self.complete()
        with patch('tracker.assist.client.provider_stream') as stream:
            replay = self.consume(self.post(stream=True))[-1]
            ordinary = self.post()
        self.assertEqual(replay['type'], 'done')
        self.assertEqual((replay['reply_id'], ordinary.json()['reply_id']), (done['reply_id'], done['reply_id']))
        self.assertEqual(WaterEntry.objects.filter(user=self.user).count(), 1)
        self.assertEqual(ChatMessage.objects.filter(user=self.user).count(), 2)
        stream.assert_not_called()

    @with_water
    def test_disconnected_stream_saves_then_replays_with_the_same_identity(self):
        with patch('tracker.assist.client.provider_stream', side_effect=[
            provider(*calling('log_water', {'amount_ml': 300}, said='Ekliyorum.')),
            provider(*written('Üç yüz mililitre suyu ekledim.')),
        ]):
            response = self.post(stream=True)
            next(iter(response.streaming_content))
            response.close()
        with patch('tracker.assist.client.provider_stream') as stream:
            replay = self.consume(self.post(stream=True))[-1]
        self.assertEqual(replay['type'], 'done')
        self.assertEqual(WaterEntry.objects.filter(user=self.user).count(), 1)
        self.assertEqual(ChatMessage.objects.get(request_id=self.identity).role, 'assistant')
        stream.assert_not_called()

    @with_water
    def test_identity_is_bound_to_account_message_and_viewing_date(self):
        self.complete()
        for change in [{'message': '400 ml su içtim'}, {'date': '2026-10-01'}]:
            response = self.post({**self.payload, **change})
            self.assertEqual(response.status_code, 409, response.content)
        other = User.objects.create_user(username='other-retry@example.invalid', email='other-retry@example.invalid')
        Profile.objects.create(user=other)
        self.client.force_login(other)
        response = self.post()
        self.assertEqual(response.status_code, 409, response.content)
        self.assertFalse(WaterEntry.objects.filter(user=other).exists())

    def test_invalid_identity_is_refused_before_model_work(self):
        response = self.post({**self.payload, 'request_id': 'invalid'})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(ChatMessage.objects.exists())
