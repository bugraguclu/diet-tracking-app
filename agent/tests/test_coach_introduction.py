import json
import uuid
from datetime import timedelta
from unittest.mock import patch

import httpx
from django.core.cache import cache
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from tracker.assist import context, introduction, name_meanings
from tracker.models import ChatMessage, Profile, User
from tracker.tests.test_assist import AI, reply
from tracker.tests.test_coach_tools import calls

START = '/api/ai/chat/introduction/'
NAME = START + 'name/'
CHAT = '/api/ai/chat/'


@override_settings(DEBUG=True, SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=['testserver'], **AI)
class IntroductionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='intro@example.invalid', email='intro@example.invalid')
        self.profile = Profile.objects.create(user=self.user)
        self.client.force_login(self.user)

    def post(self, path=START, data=None, **headers):
        return self.client.post(path, json.dumps(data or {}), content_type='application/json', **headers)

    def name(self, value='Duru', **extra):
        with patch('tracker.assist.name_meanings.lookup', return_value=None):
            return self.post(NAME, {'name': value, **extra})

    def test_start_writes_three_separate_messages_once_without_a_model(self):
        self.assertEqual(self.client.get(START).json()['introduction']['stage'], 'pending')
        self.assertFalse(ChatMessage.objects.exists())
        with patch('tracker.assist.client.provider_post') as provider:
            result = self.post().json()
            repeated = self.post().json()
        provider.assert_not_called()
        self.assertEqual(result['messages'], repeated['messages'])
        self.assertEqual([(m['role'], m['content']) for m in result['messages']], [
            ('user', introduction.GREETING), ('assistant', introduction.WELCOME), ('assistant', introduction.NAME_QUESTION)])
        self.assertEqual(result['introduction']['stage'], 'awaiting_name')

    def test_name_meaning_and_profile_invite_are_separate_and_identity_persists(self):
        self.post()
        found = {'meaning': 'Berrak, temiz', 'label': 'TDK', 'source': 'https://sozluk.gov.tr/?ara=Duru'}
        with patch('tracker.assist.name_meanings.lookup', return_value=found):
            response = self.post(CHAT, {'message': 'Duru.', 'request_id': str(uuid.uuid4())}, HTTP_ACCEPT='text/event-stream')
        result = response.json()  # SSE clients accept the durable JSON result too.
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(result['coach_name'], 'Duru')
        self.assertEqual([m['role'] for m in result['messages']], ['user', 'assistant', 'assistant', 'user', 'assistant', 'assistant'])
        self.assertIn('Duru… Berrak, temiz anlamına geliyor. Bayıldım! O zaman bundan sonra ben Duru.', result['messages'][-2]['content'])
        self.assertEqual(result['messages'][-1]['content'], introduction.PROFILE_INVITE)
        self.assertFalse(result['messages'][-1]['content'].startswith('O zaman'))
        self.assertEqual(self.client.get('/api/session/').json()['coach_name'], 'Duru')
        self.assertEqual(self.client.get('/api/profile/').json()['profile']['coach_name'], 'Duru')
        self.assertEqual(context.build(self.user)['coach_name'], 'Duru')
        self.profile.refresh_from_db()
        self.assertIsNotNone(self.profile.coach_intro_completed_at)
        self.assertEqual((self.profile.age, self.profile.sex, self.profile.weight), (None, '', None))

    def test_no_meaning_uses_exact_short_fallback_and_retry_replays_same_turn(self):
        self.post()
        request_id = str(uuid.uuid4())
        result = self.name('Mavi', request_id=request_id).json()
        self.assertEqual(result['messages'][-2]['content'], 'Mavi… Bayıldım! Bundan sonra ben Mavi.')
        with patch('tracker.assist.name_meanings.lookup') as lookup:
            retry = self.post(CHAT, {'message': 'Mavi', 'request_id': request_id}).json()
        lookup.assert_not_called()
        self.assertEqual(retry['messages'], result['messages'])
        self.assertEqual(retry['reply_id'], result['reply_id'])
        self.assertEqual(ChatMessage.objects.count(), 6)
        self.assertEqual(self.name('Duru').json()['coach_name'], 'Mavi')
        self.assertEqual(ChatMessage.objects.count(), 6)

    def test_names_are_account_scoped_and_request_ids_cannot_be_reused(self):
        self.post()
        request_id = str(uuid.uuid4())
        self.name('Duru', request_id=request_id)
        self.assertEqual(self.name('Ahmet', request_id=request_id).status_code, 409)
        other = User.objects.create_user(username='other-intro', email='other-intro@example.invalid')
        Profile.objects.create(user=other)
        self.client.force_login(other)
        self.post()
        self.assertEqual(self.name('Duru', request_id=request_id).status_code, 409)
        self.assertEqual(self.client.get('/api/session/').json()['coach_name'], 'Koçun')
        self.assertEqual(ChatMessage.objects.filter(user=other).count(), 3)

    def test_day_new_chat_clear_and_account_reset_never_repeat_the_introduction(self):
        self.post()
        self.name()
        Profile.objects.filter(user=self.user).update(coach_intro_started_at=timezone.now()-timedelta(days=2))
        self.post('/api/ai/chat/new/')
        self.client.delete(CHAT)
        self.assertFalse(self.post().json()['messages'])
        self.post('/api/account/reset/', {'confirmed': True})
        result = self.post().json()
        self.assertEqual(result['introduction']['stage'], 'complete')
        self.assertEqual(result['messages'], [])

    def test_incomplete_introduction_resumes_after_clear_without_replaying_opening(self):
        self.post()
        self.client.delete(CHAT)
        result = self.post().json()
        self.assertEqual(result['introduction']['stage'], 'awaiting_name')
        self.assertEqual(result['messages'], [])
        self.assertEqual(len(self.name().json()['messages']), 3)

    def test_existing_or_manually_selected_names_are_preserved(self):
        self.client.put('/api/profile/', json.dumps({'coach_name': 'İpek'}), content_type='application/json')
        self.assertEqual(self.post().json()['introduction']['stage'], 'complete')
        self.assertFalse(ChatMessage.objects.exists())
        self.client.put('/api/profile/', json.dumps({'coach_name': 'Koçun'}), content_type='application/json')
        self.assertEqual(self.post().json()['introduction']['stage'], 'complete')
        self.assertFalse(ChatMessage.objects.exists())

    def test_a_competing_name_cannot_overwrite_the_first_saved_name(self):
        self.post()
        def second_tab(_):
            with patch('tracker.assist.name_meanings.lookup', return_value=None):
                introduction.choose(self.user, 'İpek', 'İpek', uuid.uuid4())
            return None
        with patch('tracker.assist.name_meanings.lookup', side_effect=second_tab):
            result = self.post(NAME, {'name': 'Duru'}).json()
        self.assertEqual(result['coach_name'], 'İpek')
        self.assertEqual(ChatMessage.objects.count(), 6)

    def test_clear_during_lookup_does_not_restore_erased_messages_or_change_name(self):
        self.post()
        def clear(_):
            self.client.delete(CHAT)
            return None
        with patch('tracker.assist.name_meanings.lookup', side_effect=clear):
            result = self.post(NAME, {'name': 'Duru'})
        self.assertEqual(result.status_code, 409)
        self.assertFalse(ChatMessage.objects.exists())
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.coach_name, 'Koçun')

    def test_invalid_names_and_message_mismatch_do_not_save(self):
        self.post()
        for value in ['', None, 42, [], {}, 'x'*41, 'https://example.com', '<script>', 'Tamam']:
            with self.subTest(value=value):
                self.assertEqual(self.name(value).status_code, 400)
        self.assertEqual(self.name('Duru', message='Ahmet').status_code, 400)
        self.assertEqual(self.name(request_id='invalid').status_code, 400)
        self.assertEqual(ChatMessage.objects.count(), 3)

    def test_authentication_and_csrf(self):
        self.assertEqual(Client().post(START).status_code, 401)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        self.assertEqual(csrf_client.post(START).status_code, 403)

    def test_demo_notebook_skips_the_introduction(self):
        from tracker.demo import create_demo
        demo = create_demo()
        self.client.force_login(demo)
        self.assertEqual(self.post().json()['introduction']['stage'], 'complete')
        self.assertFalse(ChatMessage.objects.filter(user=demo).exists())

    def test_profile_information_after_naming_uses_existing_coach_tools(self):
        self.post()
        self.name()
        with patch('tracker.assist.client.provider_post', side_effect=[
            calls(('update_profile', {'age': 30, 'height': 170, 'weight': 65})),
            reply('Profil bilgilerini kaydettim.')]):
            result = self.post(CHAT, {'message': '30 yaşındayım, boyum 170 cm ve 65 kiloyum.'})
        self.assertEqual(result.status_code, 200, result.content)
        self.profile.refresh_from_db()
        self.assertEqual((self.profile.age, self.profile.height, self.profile.weight), (30, 170, 65))
        self.assertEqual(self.profile.sex, '')
        self.assertEqual(self.profile.coach_name, 'Duru')


class NameParsingTests(SimpleTestCase):
    def test_explicit_and_plain_names(self):
        for message, expected in [('Duru.', 'Duru'), ('ahmet', 'Ahmet'), ('ipek', 'İpek'),
                                  ('Adın Duru olsun', 'Duru'), ('Sana Zeynep diyeyim', 'Zeynep'), ('Ali Can', 'Ali Can')]:
            self.assertEqual(introduction.extracted_name(message), expected)
        for message in ['Merhaba', 'Tamam', 'Ben Zeynep', 'Bugün ne yiyeyim', 'Kaç kalori?', '30 yaşındayım', 'Profilimi doldur', 'Kadın', 'Sağlıklı beslenmek', 'sağlıklı beslenmek']:
            self.assertIsNone(introduction.extracted_name(message))

    def test_dictionary_parser_only_accepts_turkish_name_definitions_without_examples(self):
        parser = name_meanings.NameDefinition()
        parser.feed('<h2>English</h2><h3>Özel ad</h3><ol><li>Wrong</li></ol>'
                    '<h2>Türkçe</h2><h3>Özel ad</h3><ol><li>Bir kız adı. Berrak, saf.<ul><li>Örnek</li></ul></li></ol>')
        self.assertEqual(name_meanings.clean(parser.definition), 'Berrak, saf')
        self.assertEqual(name_meanings.clean('Bir erkek ismi.'), '')


class MeaningLookupTests(TestCase):
    def setUp(self):
        cache.clear()

    def response(self, body):
        return httpx.Response(200, json=body, request=httpx.Request('GET', 'https://tr.wiktionary.org/w/api.php'))

    def test_verified_result_is_cached_and_has_a_real_source(self):
        body = {'parse': {'title': 'Duru', 'text': '<h2>Türkçe</h2><h3>Özel ad</h3><ol><li>Bir kız adı. Berrak, temiz.</li></ol>'}}
        with patch('httpx.Client.get', return_value=self.response(body)) as get:
            result = name_meanings.lookup('Duru')
            self.assertEqual(name_meanings.lookup('Duru'), result)
        self.assertEqual(result['meaning'], 'Berrak, temiz')
        self.assertEqual(result['source'], 'https://tr.wiktionary.org/wiki/Duru')
        get.assert_called_once()

    def test_missing_name_or_outage_uses_no_invented_meaning(self):
        for response in [self.response({'error': 'not_found'}), self.response(['bad shape'])]:
            cache.clear()
            with patch('httpx.Client.get', return_value=response):
                self.assertIsNone(name_meanings.lookup('Xyz'))
        cache.clear()
        with patch('httpx.Client.get', side_effect=httpx.ConnectError('offline')):
            self.assertIsNone(name_meanings.lookup('Ahmet'))

    def test_generic_name_entry_falls_back_to_exact_tdk_definition(self):
        wiki = self.response({'parse': {'title': 'Duru', 'text': '<h2>Türkçe</h2><h3>Özel ad</h3><ol><li>Bir kız adı.</li></ol>'}})
        tdk = self.response([{'madde': 'duru', 'anlamlarListe': [{'anlam': 'Berrak, temiz'}]}])
        with patch('httpx.Client.get', side_effect=[wiki, tdk]):
            self.assertEqual(name_meanings.lookup('Duru')['meaning'], 'Berrak, temiz')
