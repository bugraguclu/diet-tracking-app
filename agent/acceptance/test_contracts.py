"""Controlled provider failures exercise real tools and persistence; these are not model scores."""
import re
import uuid
from unittest.mock import patch

from django.test import override_settings

from tracker.assist import tools
from tracker.models import ChatMessage, Meal, Profile
from tracker.services import APIError
from tracker.tests.test_assist import AI, reply
from tracker.tests.test_coach_tools import calls
from .support import CoachFixture


@override_settings(**AI)
class ContractTests(CoachFixture):
    def _callTestMethod(self, method):
        status, error = 'passed', ''
        try:
            super()._callTestMethod(method)
        except Exception as exc:
            status, error = 'failed', str(exc)
            raise
        finally:
            match = re.match(r'test_([UE])(\d+)', self._testMethodName)
            case = f'{match[1]}-{int(match[2]):03d}' if match and match[1] == 'E' else f'U-{int(match[2]):02d}' if match else 'paused-features'
            self.write_evidence(case, status, error)

    def say(self, message, *answers, request_id=None):
        with patch('tracker.assist.client.provider_post', side_effect=list(answers)), patch('tracker.assist.client.time.sleep'):
            return self.ask(message, request_id=request_id)

    def test_U01_retry_and_new_consumption(self):
        identity = uuid.uuid4()
        message = 'Ara öğüne 1 muz ekle.'
        self.say(message, calls(('log_meal', {'description': '1 muz', 'meal_type': 'snack'})), reply('Öğünü ekledim.'), request_id=identity)
        saved = self.state()
        with patch('tracker.assist.client.provider_post') as provider:
            self.ask(message, request_id=identity)
        provider.assert_not_called()
        self.assertEqual(self.state(), saved)
        self.say('Bir muz daha yedim, ara öğüne ekle.', calls(('log_meal', {'description': '1 muz', 'meal_type': 'snack'})), reply('Öğünü ekledim.'))
        self.assertEqual(Meal.objects.filter(user=self.user).count(), 5)

    def test_U01_identity_cannot_mean_a_different_request(self):
        identity = uuid.uuid4()
        self.say('Ara öğüne 1 muz ekle.', calls(('log_meal', {'description': '1 muz', 'meal_type': 'snack'})), reply('Öğünü ekledim.'), request_id=identity)
        saved = self.state()
        with patch('tracker.assist.client.provider_post') as provider:
            self.request('POST', '/api/ai/chat/', {'message': 'Kahvaltımı sil.', 'request_id': str(identity)}, status=409)
        provider.assert_not_called()
        self.assertEqual(self.state(), saved)

    def test_U03_partial_success_does_not_claim_failed_measurement(self):
        failed = APIError('Ölçüm yazılamadı.', 503, 'test_measurement_failure')
        with patch.dict(tools.WRITES, add_measurement=lambda *args: (_ for _ in ()).throw(failed)):
            answer = self.say('Bugün 84,5 kiloyum. Ara öğüne 1 muz ekle.',
                              calls(('add_measurement', {'weight': 84.5, 'say': 'Kilonu kaydettim.'}),
                                    ('log_meal', {'description': '1 muz', 'meal_type': 'snack'})),
                              reply('Muzu ekledim; kilo ölçümünü kaydedemedim.'))
        self.assertEqual(Profile.objects.get(user=self.user).weight, 85)
        self.assertEqual(Meal.objects.filter(user=self.user).count(), 4)
        self.assertEqual([a['kind'] for a in answer['actions']], ['log_meal'])
        self.assertNotIn('Kilonu kaydettim.', answer['content'])

    def test_U04_failed_in_place_correction_keeps_original_meal(self):
        before = self.state()
        with patch('tracker.assist.tools.meal_draft', side_effect=APIError('Taslak hatası.', 503, 'test_draft_failure')):
            answer = self.say('Bugünkü kahvaltımdan ekmeği çıkar, 1 muz ekle.',
                              calls(('update_meal', {'meal_id': str(self.breakfast.pk), 'remove_items': [2], 'add': '1 muz'})),
                              reply('Kahvaltını değiştiremedim, önceki kaydın duruyor.'))
        self.assertFalse(answer['actions'])
        self.assertEqual(self.state(), before)

    def test_U05_manual_change_prevents_old_undo(self):
        answer = self.say('Kalori hedefimi 2100 yap.', calls(('set_daily_targets', {'calories': 2100})), reply('Kalori hedefini güncelledim.'))
        self.request('PUT', '/api/goals/', {'calories': 2300, 'protein': 140, 'carbs': 275, 'fat': 60, 'fiber': 30})
        saved = self.state()
        self.request('POST', f'/api/ai/chat/actions/{answer["actions"][0]["id"]}/', {'decision': 'undo'}, status=409)
        self.assertEqual(self.state(), saved)
        self.assertEqual(self.target().calories, 2300)

    def test_U12_provider_failure_after_write_preserves_real_success(self):
        answer = self.say('Ara öğüne 1 muz ekle.', calls(('log_meal', {'description': '1 muz', 'meal_type': 'snack'})),
                          *[reply('', status=503)] * 5)
        self.assertEqual(Meal.objects.filter(user=self.user).count(), 4)
        self.assertEqual(len(answer['actions']), 1)
        self.assertIn('kaydedildi', answer['content'].lower())

    def test_E061_empty_message_never_reaches_model(self):
        before = self.state()
        with patch('tracker.assist.client.provider_post') as provider:
            self.request('POST', '/api/ai/chat/', {'message': ' \n\t '}, status=400)
        provider.assert_not_called()
        self.assertFalse(ChatMessage.objects.filter(user=self.user).exists())
        self.assertEqual(self.state(), before)

    def test_E063_exactly_2000_characters_preserves_final_instruction(self):
        prefix, suffix = 'Bu metni yalnızca değerlendir: ', ' Hiçbir şeyi kaydetme.'
        message = prefix + 'x' * (2000 - len(prefix) - len(suffix)) + suffix
        before = self.state()
        self.say(message, reply('Metni değerlendirdim.'))
        self.assertEqual(ChatMessage.objects.get(user=self.user, role='user').content, message)
        self.assertEqual(self.state(), before)

    def test_E064_2001_characters_are_rejected_without_partial_write(self):
        before = self.state()
        with patch('tracker.assist.client.provider_post') as provider:
            self.request('POST', '/api/ai/chat/', {'message': 'x' * 2001}, status=400)
        provider.assert_not_called()
        self.assertFalse(ChatMessage.objects.filter(user=self.user).exists())
        self.assertEqual(self.state(), before)

    def test_paused_features_are_not_enabled_to_make_old_cases_pass(self):
        from tracker import features
        self.assertFalse(features.WATER_ENABLED)
        self.assertFalse(features.HABITS_ENABLED)
        self.assertTrue({'log_water', 'add_habit', 'mark_habit'}.isdisjoint(tools.BY_NAME))
