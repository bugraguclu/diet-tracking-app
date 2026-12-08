"""The coach's reply streamed while it is written (POST /api/ai/chat/ with Accept: text/event-stream)."""
import json
from unittest.mock import patch
from django.test import TransactionTestCase, override_settings
from tracker.models import CoachNote, AiLog, AssistantAction, ChatMessage, Profile, User, WaterEntry
from tracker.tests.test_assist import AI
from .feature_flags import with_water


class Response:
    def __init__(self, status):
        self.status_code, self.headers = status, {}


def provider(*chunks, status=200):
    """What client.provider_stream yields: the response, then the body's lines."""
    yield Response(status)
    if status == 200:
        for chunk in chunks:
            yield 'data: ' + json.dumps({'choices': [chunk]}, ensure_ascii=False)
        yield 'data: [DONE]'


def written(text, size=5):
    return [*({'delta': {'content': text[i:i + size]}} for i in range(0, len(text), size)), {'delta': {}, 'finish_reason': 'stop'}]


def calling(name, arguments, said=''):
    text = json.dumps(arguments)
    return [*([{'delta': {'content': said}}] if said else []),
            {'delta': {'tool_calls': [{'index': 0, 'id': 'call_0', 'type': 'function', 'function': {'name': name, 'arguments': text[:6]}}]}},
            {'delta': {'tool_calls': [{'index': 0, 'function': {'arguments': text[6:]}}]}, 'finish_reason': 'tool_calls'}]


@override_settings(**AI, AI_RATE_LIMIT_PER_MINUTE=1000, AI_RATE_LIMIT_PER_HOUR=10000)
class CoachStreamTests(TransactionTestCase):
    # response.close() emits request_finished and closes the PostgreSQL connection.
    # Exercise disconnects with real commits, outside TestCase's wrapping transaction.
    def setUp(self):
        self.user = User.objects.create_user(username='akis@example.invalid', email='akis@example.invalid')
        Profile.objects.create(user=self.user)
        self.client.force_login(self.user)

    def post(self, message):
        return self.client.post('/api/ai/chat/', json.dumps({'message': message}), content_type='application/json', HTTP_ACCEPT='text/event-stream')

    def events(self, response):
        self.assertEqual(response['Content-Type'], 'text/event-stream; charset=utf-8')
        body = b''.join(response.streaming_content).decode()
        return [json.loads(block[len('data: '):]) for block in body.split('\n\n') if block]

    def test_the_reply_comes_in_pieces_and_ends_with_the_saved_turn(self):
        reply = 'Akşam bir kase mercimek çorbası ve yoğurt iyi gider.'
        with patch('tracker.assist.client.provider_stream', side_effect=[provider(*written(reply))]) as stream:
            events = self.events(self.post('Akşam ne yiyeyim?'))
        self.assertTrue(stream.call_args.kwargs['json']['stream'])
        pieces = [event['text'] for event in events if event['type'] == 'text']
        self.assertGreater(len(pieces), 3)
        self.assertEqual(''.join(pieces), reply)
        done = events[-1]
        self.assertEqual(done['type'], 'done')
        self.assertEqual([(m['role'], m['content']) for m in done['messages']], [('user', 'Akşam ne yiyeyim?'), ('assistant', reply)])
        self.assertIn('check', done)
        self.assertEqual(ChatMessage.objects.count(), 2)
        log = AiLog.objects.get(feature='coach')
        self.assertEqual((log.status, log.input_text), ('ok', 'Akşam ne yiyeyim?'))
        self.assertTrue(log.calls[0]['stream'])

    @with_water
    def test_words_before_a_tool_call_are_reset_and_the_change_is_saved(self):
        with patch('tracker.assist.client.provider_stream', side_effect=[
                provider(*calling('log_water', {'amount_ml': 200}, said='Hemen ekliyorum.')),
                provider(*written('Bir bardak suyu ekledim.'))]):
            events = self.events(self.post('Bir bardak su içtim, 200 ml'))
        kinds = [event['type'] for event in events]
        self.assertEqual(kinds[:2], ['text', 'reset'])
        after = ''.join(event['text'] for event in events[kinds.index('reset'):] if event['type'] == 'text')
        self.assertEqual(after, 'Bir bardak suyu ekledim.')
        done = events[-1]
        self.assertEqual(done['messages'][-1]['actions'][0]['kind'], 'log_water')
        self.assertEqual(WaterEntry.objects.get(user=self.user).amount, 200)

    @with_water
    def test_the_sentence_said_with_a_plain_write_ends_the_turn_without_another_round(self):
        with patch('tracker.assist.client.provider_stream', side_effect=[
                provider(*calling('log_water', {'amount_ml': 200, 'say': 'Suyunu ekledim.'}))]) as stream:
            events = self.events(self.post('Bir bardak su içtim, 200 ml'))
        self.assertEqual([event['type'] for event in events], ['text', 'done'])
        self.assertEqual(stream.call_count, 1)
        self.assertEqual(events[-1]['messages'][-1]['content'], 'Suyunu ekledim.')
        self.assertEqual(WaterEntry.objects.get(user=self.user).amount, 200)
        self.assertEqual(AiLog.objects.get(feature='coach').metrics['settled'], ['log_water'])

    @with_water
    def test_a_sentence_with_a_number_the_user_did_not_write_is_not_the_reply(self):
        with patch('tracker.assist.client.provider_stream', side_effect=[
                provider(*calling('log_water', {'amount_ml': 200, 'say': 'Suyunu ekledim, bugün 1800 ml oldu.'})),
                provider(*written('Suyunu ekledim.'))]) as stream:
            events = self.events(self.post('Bir bardak su içtim, 200 ml'))
        self.assertEqual(stream.call_count, 2)
        self.assertEqual(events[-1]['messages'][-1]['content'], 'Suyunu ekledim.')

    @with_water
    def test_a_say_that_only_announces_the_change_is_not_the_reply(self):
        with patch('tracker.assist.client.provider_stream', side_effect=[
                provider(*calling('log_water', {'amount_ml': 200, 'say': 'Hemen ekliyorum.'})),
                provider(*written('Suyunu ekledim.'))]) as stream:
            events = self.events(self.post('Bir bardak su içtim, 200 ml'))
        self.assertEqual((stream.call_count, events[-1]['messages'][-1]['content']), (2, 'Suyunu ekledim.'))

    def test_not_aldim_after_a_day_note_is_true_and_asks_for_no_lasting_note(self):
        with patch('tracker.assist.client.provider_stream', side_effect=[
                provider(*calling('update_day', {'note': 'gece kötü uyudum', 'say': 'Not aldım.'}))]) as stream:
            events = self.events(self.post('Bugünün notuna yaz: gece kötü uyudum'))
        self.assertEqual((stream.call_count, events[-1]['messages'][-1]['content']), (1, 'Not aldım.'))
        self.assertFalse(CoachNote.objects.exists())

    def test_a_say_written_with_a_failed_write_is_not_shown(self):
        with patch('tracker.assist.client.provider_stream', side_effect=[
                provider(*calling('forget', {'note_id': 999999, 'say': 'Notu sildim.'})),
                provider(*written('Böyle bir not bulamadım.'))]) as stream:
            events = self.events(self.post('Fıstık notunu unut'))
        self.assertEqual((stream.call_count, events[-1]['messages'][-1]['content']), (2, 'Böyle bir not bulamadım.'))

    @with_water
    def test_tool_call_text_some_models_write_is_never_shown(self):
        text = 'Tamam. <tool_call>{"name": "log_water", "arguments": {"amount_ml": 200}}</tool_call>'
        with patch('tracker.assist.client.provider_stream', side_effect=[provider(*written(text)),
                                                                        provider(*written('Suyu ekledim.'))]):
            events = self.events(self.post('200 ml su içtim'))
        self.assertNotIn('tool_call', ''.join(event.get('text', '') for event in events))
        self.assertEqual(WaterEntry.objects.get(user=self.user).amount, 200)

    def test_refusals_before_the_model_are_json_and_provider_failures_are_events(self):
        with patch('tracker.assist.client.provider_stream') as stream:
            response = self.post('')
        self.assertEqual((response.status_code, response['Content-Type']), (400, 'application/json'))
        stream.assert_not_called()
        with patch('tracker.assist.client.provider_stream', side_effect=[provider(status=401)]):
            events = self.events(self.post('Merhaba'))
        self.assertEqual(events, [{'type': 'error', 'error': {'message': 'AI sağlayıcısı API anahtarını kabul etmedi. Bağlantı ayarları kontrol edilmeli.', 'code': 'ai_provider', 'status': 502}}])
        with patch('tracker.assist.client.provider_stream', side_effect=[provider(status=404)]):
            events = self.events(self.post('Merhaba'))
        self.assertEqual(events[0]['error']['message'], 'AI sağlayıcısında bu model için erişim bulunmuyor. Model ve hesap erişimi kontrol edilmeli.')
        self.assertFalse(ChatMessage.objects.exists())

    @with_water
    def test_a_page_that_goes_away_mid_turn_still_gets_its_change_saved(self):
        with patch('tracker.assist.client.provider_stream', side_effect=[
                provider(*calling('log_water', {'amount_ml': 300}, said='Ekliyorum.')),
                provider(*written('Üç yüz mililitre suyu ekledim.'))]):
            response = self.post('300 ml su içtim')
            first = next(iter(response.streaming_content))
            self.assertEqual(json.loads(first.decode()[len('data: '):]), {'type': 'text', 'text': 'Ekliyorum.'})
            response.close()
        self.assertEqual(WaterEntry.objects.get(user=self.user).amount, 300)
        reply = ChatMessage.objects.get(role='assistant')
        self.assertEqual(reply.content, 'Üç yüz mililitre suyu ekledim.')
        self.assertEqual(AssistantAction.objects.get(message=reply).kind, 'log_water')


def silent(*chunks, at_start=False):
    """A stream that goes quiet: before the response, or after `chunks`."""
    import httpx
    if at_start:
        raise httpx.ReadTimeout('silent')
    yield Response(200)
    for chunk in chunks:
        yield 'data: ' + json.dumps({'choices': [chunk]}, ensure_ascii=False)
    raise httpx.ReadTimeout('silent')


@override_settings(**AI, AI_RATE_LIMIT_PER_MINUTE=0, AI_RATE_LIMIT_PER_HOUR=0)
class StalledStreamTests(TransactionTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='sessiz@example.invalid', email='sessiz@example.invalid')
        Profile.objects.create(user=self.user)
        self.client.force_login(self.user)

    def turn(self, *streams):
        with patch('tracker.assist.client.provider_stream', side_effect=list(streams)) as stream:
            response = self.client.post('/api/ai/chat/', json.dumps({'message': 'Bugün nasıl gidiyorum?'}),
                                        content_type='application/json', HTTP_ACCEPT='text/event-stream')
            body = b''.join(response.streaming_content).decode()
        return [json.loads(block[len('data: '):]) for block in body.split('\n\n') if block], stream

    def test_a_silent_stream_is_asked_once_more(self):
        for first in (silent(), silent(at_start=True)):
            ChatMessage.objects.all().delete()
            events, stream = self.turn(first, provider(*written('İyi gidiyorsun.')))
            self.assertEqual(events[-1]['type'], 'done')
            self.assertEqual(stream.call_count, 2)
            self.assertEqual(AiLog.objects.latest('created_at').calls[0]['stalled'], 1)

    def test_a_kept_connection_the_provider_closed_is_sent_again_once(self):
        import httpx

        def dropped():
            raise httpx.RemoteProtocolError('Server disconnected')
            yield
        events, stream = self.turn(dropped(), provider(*written('İyi gidiyorsun.')))
        self.assertEqual((events[-1]['type'], stream.call_count), ('done', 2))
        ChatMessage.objects.all().delete()
        events, stream = self.turn(dropped(), dropped())
        self.assertEqual((events[-1]['error']['code'], stream.call_count), ('ai_retryable', 2))

    def test_a_second_silence_ends_the_turn(self):
        events, stream = self.turn(silent(), silent())
        self.assertEqual(events[-1]['error']['code'], 'ai_retryable')
        self.assertEqual(stream.call_count, 2)

    def test_an_answer_cut_after_its_first_words_is_not_asked_again(self):
        events, stream = self.turn(silent({'delta': {'content': 'İyi gi'}}))
        self.assertEqual(events[-1]['error']['code'], 'ai_retryable')
        self.assertEqual(stream.call_count, 1)
