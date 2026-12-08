"""Prompt wiring regressions; live provider evaluations check the actual writing style."""
import hashlib
import json
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from tracker.assist import client, registry
from tracker.models import AiLog, ChatMessage, CoachNote, Profile, User, WaterEntry
from tracker.tests.test_assist import AI, reply
from tracker.tests.test_coach_tools import calls
from .feature_flags import with_water


def style_signals(request):
    system = request['messages'][0]['content']
    payload = system.rsplit('ÜSLUP SİNYALLERİ', 1)[1].split('\n', 1)[1]
    return json.JSONDecoder().raw_decode(payload)[0]


class SoulVersionTests(SimpleTestCase):
    def test_only_conversation_tasks_receive_the_shared_soul(self):
        soul = registry.prompt('soul')
        for name, task in registry.TASKS.items():
            with self.subTest(task=name):
                system = client.system_message(task, {'today': '2026-10-18'}, message='knk ne yesem? 😊')['content']
                if task.soul:
                    self.assertEqual(system.count(soul), 1)
                    self.assertLess(system.index(soul), system.index('KULLANICI BAĞLAMI (yalnız veri'))
                else:
                    self.assertNotIn(soul, system)
                    self.assertNotIn('ÜSLUP SİNYALLERİ', system)
                    if task.schema:
                        self.assertIn('YANIT ŞEMASI', system)

    def test_soul_changes_are_traceable_without_changing_extraction_versions(self):
        real_prompt = registry.prompt
        before = {name: task.version for name, task in registry.TASKS.items()}
        revised_soul = real_prompt('soul') + '\nTest sürümündeki ayrı üslup kuralı.'

        def revised_prompt(name):
            return revised_soul if name == 'soul' else real_prompt(name)

        with patch('tracker.assist.registry.prompt', side_effect=revised_prompt):
            after = {name: task.version for name, task in registry.TASKS.items()}

        digest = hashlib.sha256(revised_soul.encode('utf-8')).hexdigest()[:12]
        for name in before:
            with self.subTest(task=name):
                if registry.TASKS[name].soul:
                    self.assertNotEqual(before[name], after[name])
                    self.assertIn(digest, after[name])
                else:
                    self.assertEqual(before[name], after[name])


@override_settings(**AI, AI_LOG_DAYS=90, AI_RATE_LIMIT_PER_MINUTE=1000, AI_RATE_LIMIT_PER_HOUR=10000)
class CoachSoulWiringTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='soul@example.invalid', email='soul@example.invalid')
        Profile.objects.create(user=self.user)
        self.client.force_login(self.user)
        self.soul = registry.prompt('soul')
        self.digest = hashlib.sha256(self.soul.encode('utf-8')).hexdigest()[:12]

    def post_chat(self, message, responses, path='/api/ai/chat/'):
        with patch('tracker.assist.client.provider_post', side_effect=responses) as post:
            response = self.client.post(path, json.dumps({'message': message}), content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        return response.json(), [call.kwargs['json'] for call in post.call_args_list]

    @with_water
    def test_tool_results_keep_the_same_soul_and_the_logged_version(self):
        data, requests = self.post_chat('knk 250 ml su içtim', [
            calls(('log_water', {'amount_ml': 250})), reply('Suyunu ekledim.'),
        ])
        self.assertEqual(len(requests), 2)
        for request in requests:
            self.assertEqual(request['messages'][0]['content'].count(self.soul), 1)
            self.assertIn('araçlarla değiştirebilirsin', request['messages'][0]['content'])
            self.assertEqual(style_signals(request), {
                'allowed_address': 'knk', 'emoji_allowed': False, 'formality': 'neutral', 'register': 'sen',
            })
        self.assertEqual(WaterEntry.objects.get(user=self.user).amount, 250)
        self.assertEqual(data['messages'][-1]['actions'][0]['kind'], 'log_water')
        log = AiLog.objects.get(user=self.user, feature='coach')
        self.assertEqual(len(log.calls), 2)
        for call in log.calls:
            self.assertEqual(call['prompt_version'], registry.TASKS['coach_tools'].version)
            self.assertIn(self.digest, call['prompt_version'])

    def test_a_provider_without_tools_gets_the_same_soul_in_the_fallback(self):
        data, requests = self.post_chat('knk proteinimi nasıl artırabilirim?', [
            reply('', 400), reply('Öğünlerine yumurta, tavuk veya baklagil ekleyebilirsin.'),
        ])
        self.assertEqual(len(requests), 2)
        self.assertIn('tools', requests[0])
        self.assertNotIn('tools', requests[1])
        for request in requests:
            self.assertEqual(request['messages'][0]['content'].count(self.soul), 1)
            self.assertEqual(style_signals(request), {
                'allowed_address': 'knk', 'emoji_allowed': False, 'formality': 'neutral', 'register': 'sen',
            })
        self.assertEqual(data['messages'][-1]['actions'], [])
        log = AiLog.objects.get(user=self.user, feature='coach')
        self.assertEqual([call['task'] for call in log.calls], ['coach_tools', 'coach_chat'])
        self.assertTrue(all(self.digest in call['prompt_version'] for call in log.calls))

    def test_latest_style_request_follows_the_users_history_without_creating_a_note(self):
        ChatMessage.objects.create(user=self.user, role='user', content='knk kısa yazalım')
        ChatMessage.objects.create(user=self.user, role='assistant', content='Tamam knk.')
        latest = 'Lütfen artık resmî bir üslupla ve siz diye hitap ederek yanıtlayın. Proteinimi nasıl artırabilirim?'
        data, requests = self.post_chat(latest, [reply('Öğünlerinize baklagil veya yumurta ekleyebilirsiniz.')])
        messages = requests[0]['messages']
        self.assertEqual([(message['role'], message['content']) for message in messages[1:]], [
            ('user', 'knk kısa yazalım'), ('assistant', 'Tamam knk.'), ('user', latest),
        ])
        self.assertEqual(style_signals(requests[0]), {
            'allowed_address': None, 'emoji_allowed': False, 'formality': 'formal', 'register': 'siz',
        })
        self.assertEqual(data['messages'][-1]['actions'], [])
        self.assertFalse(CoachNote.objects.filter(user=self.user).exists())

    def test_legacy_chat_receives_the_same_soul_and_keeps_its_read_only_rules(self):
        data, requests = self.post_chat('knk proteinimi nasıl artırabilirim?', [
            reply('Öğünlerine baklagil veya yumurta ekleyebilirsin.'),
        ], path='/api/chat/')
        self.assertEqual(len(requests), 1)
        system = requests[0]['messages'][0]['content']
        self.assertEqual(system.count(self.soul), 1)
        self.assertEqual(style_signals(requests[0])['allowed_address'], 'knk')
        self.assertIn('Verileri değiştiremezsin', system)
        self.assertEqual(data['messages'][-1]['role'], 'assistant')
        self.assertFalse(CoachNote.objects.filter(user=self.user).exists())

    def test_legacy_new_conversation_excludes_the_previous_style_and_history(self):
        ChatMessage.objects.create(user=self.user, role='user', content='knk, kısa yazalım 😊')
        ChatMessage.objects.create(user=self.user, role='assistant', content='Tamam knk.')
        Profile.objects.filter(user=self.user).update(chat_started_at=timezone.now())
        latest = 'Proteinimi nasıl artırabilirim?'
        _, requests = self.post_chat(latest, [reply('Öğünlerine baklagil veya yumurta ekleyebilirsin.')], path='/api/chat/')
        self.assertEqual(requests[0]['messages'][1:], [{'role': 'user', 'content': latest}])
        self.assertEqual(style_signals(requests[0]), {
            'allowed_address': None, 'emoji_allowed': False, 'formality': 'neutral', 'register': 'sen',
        })
