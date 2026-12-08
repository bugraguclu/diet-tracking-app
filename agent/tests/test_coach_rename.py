import json
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from tracker.assist import tools
from tracker.assist.introduction import requested_name
from tracker.models import Profile, User
from tracker.tests.test_assist import AI, reply
from tracker.tests.test_coach_tools import calls


class RequestedNameTests(TestCase):
    def test_a_new_name_is_read_from_the_users_words(self):
        for message, name in [('bundan sonra senin adın ali', 'Ali'), ('Adın Ali olsun.', 'Ali'),
                              ('Senin adın artık Deniz Su', 'Deniz Su'), ('adını Ali yap', 'Ali'),
                              ('İsmini Ali olarak değiştir', 'Ali'), ('Sana artık Ali diyeceğim', 'Ali'),
                              ('Bundan sonra adın Ali, bugün 2 yumurta yedim', 'Ali'), ('adın ipek olsun', 'İpek')]:
            with self.subTest(message=message):
                self.assertEqual(requested_name(message), name)

    def test_other_names_and_questions_are_not_renames(self):
        for message in ['Benim adım Ali', 'Adın ne?', 'Adın Ali mi?', 'Adın ne olsun', 'Annemin adı Ali',
                        'Ali ile yürüyüşe çıktım', 'adın Ali olsun mu?', 'Sana ne diyeyim']:
            with self.subTest(message=message):
                self.assertIsNone(requested_name(message))


@override_settings(**AI, AI_RATE_LIMIT_PER_MINUTE=1000, AI_RATE_LIMIT_PER_HOUR=10000)
class CoachRenameTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='rename@example.invalid', email='rename@example.invalid')
        Profile.objects.create(user=self.user, coach_intro_completed_at=timezone.now())
        self.client.force_login(self.user)

    def say(self, message, *answers):
        with patch('tracker.assist.client.provider_post', side_effect=list(answers)) as post, patch('tracker.assist.client.time.sleep'):
            response = self.client.post('/api/ai/chat/', json.dumps({'message': message}), content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        return response.json(), post

    def name(self):
        return Profile.objects.get(user=self.user).coach_name

    def test_the_name_given_in_chat_is_saved_everywhere_and_can_be_undone(self):
        result, _ = self.say('Bundan sonra senin adın ali', calls(('rename_coach', {'name': 'ali'})), reply('Tamam, artık Ali.'))
        self.assertEqual(self.name(), 'Ali')
        self.assertEqual(result['coach_name'], 'Ali')
        self.assertEqual(self.client.get('/api/session/').json()['coach_name'], 'Ali')
        [done] = result['messages'][-1]['actions']
        self.assertEqual((done['title'], done['lines'], done['undoable']), ('Adım değişti', ['Koçun → Ali'], True))
        undone = self.client.post(f'/api/ai/chat/actions/{done["id"]}/', json.dumps({'decision': 'undo'}),
                                  content_type='application/json')
        self.assertEqual(undone.status_code, 200, undone.content)
        self.assertEqual(undone.json()['result']['coach_name'], 'Koçun')
        self.assertEqual(self.name(), 'Koçun')

    def test_a_reply_that_skips_the_tool_is_sent_back_to_rename(self):
        _, post = self.say('Bundan sonra senin adın Ali', reply('Tamam, bundan sonra ben Ali.'),
                           calls(('rename_coach', {'name': 'Ali'})), reply('Tamam, artık Ali.'))
        self.assertEqual(self.name(), 'Ali')
        forced = post.call_args_list[1].kwargs['json']['tool_choice']
        self.assertEqual(forced, {'type': 'function', 'function': {'name': 'rename_coach'}})

    def test_a_name_the_user_did_not_give_is_refused(self):
        self.say('Benim adım Ali', calls(('rename_coach', {'name': 'Ali'})), reply('Memnun oldum Ali.'))
        self.assertEqual(self.name(), 'Koçun')
        self.say('Adın Ali olsun', calls(('rename_coach', {'name': 'Veli'})), reply('Tamam.'))
        self.assertEqual(self.name(), 'Koçun')

    def test_the_tool_is_offered_to_the_coach(self):
        self.assertIn('rename_coach', tools.BY_NAME)
        self.assertIn('rename_coach', tools.WRITES)
