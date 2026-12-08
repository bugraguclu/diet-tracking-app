"""End-to-end regression for source roles, traceable feedback and independent labels."""
import io
import json
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from tracker.assist import checks, evaluation, quality, report, tools
from tracker.body_evidence import body_facts, effective_weight
from tracker.models import AiFeedback, AiLog, AssistantAction, ChatMessage, GoalHistory, Profile, User, WeightEntry
from tracker.tests.test_assist import AI, reply
from tracker.tests.test_coach_tools import calls


class EvidenceTests(SimpleTestCase):
    def test_numbers_have_roles_and_sources(self):
        for message, expected in [
            ('76 kiloyum, 70 kilo olmak istiyorum', 76),
            ('Önceden 80 kiloydum, şimdi 76 kiloyum', 76),
            ('Eşim 90 kilo, ben 76 kiloyum', 76),
            ('76 değil 67 kiloyum', 67), ('Kilom: 76', 76),
        ]:
            with self.subTest(message=message):
                fact = body_facts(message)['weight']
                self.assertEqual(fact['value'], expected)
                self.assertEqual(fact['source'], 'text')
                self.assertTrue(fact['evidence'])
        for message in ('Eskiden 80 kiloydum', 'Eşim 76 kilo', '76 kg değilim', '76 kiloyum, 74 kiloyum'):
            with self.subTest(message=message):
                self.assertNotIn('weight', body_facts(message))

    def test_weight_precedence_and_future_measurements(self):
        today = timezone.localdate()
        rows = [{'weight': 90, 'date': str(today+timedelta(days=1))}, {'weight': 78, 'date': str(today)}]
        self.assertEqual(effective_weight({'weight': 80}, explicit=76, draft=77, measurements=rows)['value'], 76)
        self.assertEqual(effective_weight({'weight': 80}, draft=77, measurements=rows)['source'], 'draft')
        self.assertEqual(effective_weight({'weight': 80}, measurements=rows)['value'], 78)
        self.assertEqual(effective_weight({'weight': 80}, measurements=rows[:1])['value'], 80)

    def test_source_repair_cannot_bypass_entry_bounds_or_historical_dates(self):
        for message, field in [('13 yaşındayım', 'age'), ('999 kiloyum', 'weight'), ('Boyum 999 cm', 'height')]:
            record, used = checks.profile_record(message, {})
            self.assertNotIn(field, used)
            self.assertTrue(record['needs_review'])
        for message in ('Dün 76 kilo geldim', 'Yarın 70 kilo olmak istiyorum'):
            self.assertNotIn('weight', body_facts(message))
        _, text = checks.coach_record('Dün son tartın 80 kg.', {'profile': {'weight': 76}})
        self.assertIn('80 kg', text)

    def test_unsupported_claim_is_explicitly_unverified(self):
        record, text = checks.coach_record('Güncel kilon 86 kg.', {})
        self.assertIsNone(record['score'])
        self.assertFalse(record['verified'])
        self.assertTrue(record['needs_review'])
        self.assertEqual(record['coverage']['unverified'], 1)

    def test_curated_cases_pass_without_database_or_network(self):
        result = evaluation.run(evaluation.load())
        self.assertGreaterEqual(result['dataset_size'], 50)
        self.assertEqual(result['metrics']['delivered_pass_rate'], 1)
        self.assertEqual(result['metrics']['detection_rate'], 1)
        self.assertEqual(result['metrics']['false_alarm_rate'], 0)
        with patch('tracker.assist.client.run', return_value=({'profile': {'weight': 76}}, {})) as provider:
            live = evaluation.run([evaluation.load()[0], evaluation.load()[-1]], live=True)
        self.assertEqual(provider.call_count, 1)
        self.assertEqual(live['metrics']['cases'], 1)
        self.assertEqual(len(live['skipped_phrase_cases']), 1)

    def test_evaluation_command_fails_on_regression_and_missing_baseline_cases(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)/'result.json'
            # The synthetic set only: real meal cases replay against a database (test_user_cases).
            synthetic = [str(evaluation.DATASET)]
            call_command('evaluate_agent', dataset=synthetic, out=str(out), stdout=io.StringIO())
            previous = json.loads(out.read_text())
            previous['results'].append({'id': 'removed-case', 'final_pass': True})
            out.write_text(json.dumps(previous))
            with self.assertRaises(CommandError):
                call_command('evaluate_agent', dataset=synthetic, baseline=str(out), stdout=io.StringIO())
            with self.assertRaises(CommandError):
                call_command('evaluate_agent', dataset=synthetic, runs=0, stdout=io.StringIO())


@override_settings(**AI, AI_RATE_LIMIT_PER_MINUTE=1000, AI_RATE_LIMIT_PER_HOUR=10000, WRITE_RATE_LIMIT=10000)
class AgentQualityTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='quality', email='quality@example.invalid')
        self.profile = Profile.objects.create(user=self.user, age=30, sex='male', height=180, weight=76, activity='light')
        self.client.force_login(self.user)
        self.other = User.objects.create_user(username='quality-other', email='quality-other@example.invalid')

    def post(self, path, data, client=None):
        return (client or self.client).post('/api/'+path, json.dumps(data), content_type='application/json')

    def profile_answer(self, **extra):
        return {'profile': {'weight': 70}, 'goal': {'goal': 'lose', 'current_weight': 70, 'target_weight': 70},
                'special_condition': False, 'summary': '', 'questions': [], **extra}

    def ask_profile(self, content=None, message='76 kiloyum, 70 kilo olmak istiyorum'):
        with patch('tracker.assist.client.provider_post', return_value=reply(content or self.profile_answer())):
            response = self.post('ai/profile/', {'message': message})
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_profile_plan_and_report_use_76_after_wrong_model_weight(self):
        data = self.ask_profile()
        self.assertEqual(data['profile']['weight'], 76)
        self.assertEqual(data['plan']['weight'], 76)
        self.assertEqual(data['plan']['target_weight'], 70)
        self.assertTrue(data['check']['needs_review'])
        self.assertTrue(data['plan']['goals'])
        self.assertFalse(GoalHistory.objects.exists())
        self.assertFalse(WeightEntry.objects.exists())
        log = AiLog.objects.get(pk=data['ai_log_id'])
        self.assertEqual(log.result['profile']['weight'], 76)
        self.assertEqual(log.input_context['mevcut_profil']['weight'], 76)
        self.assertEqual(report.judge(log)[0], report.WRONG)
        result = quality.describe(log)
        self.assertTrue(result['caught_error'])
        self.assertTrue(result['corrected_error'])
        self.assertFalse(result['delivered_error'])
        # Later profile changes must not change historical judgment.
        Profile.objects.filter(user=self.user).update(weight=110)
        self.assertEqual(quality.describe(log), result)

    def test_wrong_summary_role_is_removed_even_if_both_numbers_are_present(self):
        data = self.ask_profile(self.profile_answer(summary='Güncel kilon 70 kg, hedefin 76 kg.'))
        self.assertEqual(data['summary'], '')
        self.assertIn('summary', [f['field'] for f in data['check']['fallbacks']])

    def test_profile_only_weight_and_explicit_unsaved_statement_are_checked(self):
        for message, expected in [('Kayıtlı kilom kaç?', 76), ('Şimdi 74 kiloyum, kilomu tekrar eder misin?', 74)]:
            with patch('tracker.assist.client.provider_post', return_value=reply('Güncel kilon 86 kg.')):
                data = self.post('ai/chat/', {'message': message}).json()
            last = data['messages'][-1]
            self.assertIn(f'{expected} kg', last['content'])
            log = AiLog.objects.get(pk=last['ai_log_id'])
            self.assertEqual(log.result['reply'], last['content'])
            self.assertEqual(ChatMessage.objects.get(pk=last['id']).ai_log, log)
            self.assertFalse(quality.describe(log)['delivered_error'])
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.weight, 76)
        self.assertFalse(WeightEntry.objects.exists())

    def test_tool_cannot_use_target_or_previous_weight_as_current(self):
        for message, wrong in [('76 kiloyum, 70 kilo olmak istiyorum', 70),
                               ('Önceden 80 kiloydum, şimdi 76 kiloyum', 80)]:
            turn = tools.Turn(said=[message])
            response, action = tools.execute(self.user, 'update_profile', {'weight': wrong}, turn)
            self.assertFalse(response['ok'])
            self.assertIsNone(action)
            self.assertEqual(turn.events[0]['error_code'], 'tool_refused')
        self.assertFalse(AssistantAction.objects.exists())

    def test_a_weight_said_now_wins_over_an_old_measurement_in_the_goal(self):
        WeightEntry.objects.create(user=self.user, date=timezone.localdate()-timedelta(days=2), weight=84)
        turn = tools.Turn(said=['76 kiloyum, 70 kilo olmak istiyorum'])
        _, profile = tools.execute(self.user, 'update_profile', {'weight': 76}, turn)
        response, goal = tools.execute(self.user, 'set_goal', {'goal': 'lose', 'target_weight': 70}, turn)
        self.assertTrue(response['ok'])
        self.assertIn('76 → 70 kg', ' '.join(goal['card']['lines']))
        self.assertEqual(Profile.objects.get(user=self.user).weight, 76)
        self.assertTrue(GoalHistory.objects.exists())

    def test_proposal_numbers_are_separate_from_persisted_targets(self):
        context = {'profile': {'target_weight': 72}, 'daily_goals': {'calories': 2200},
            'goal_proposal': {'target_weight': 70, 'goals': {'calories': 1800}}}
        record, text = checks.coach_record('Önerilen hedef kilon 70 kg. Önerilen günlük hedefin 1800 kcal.', context)
        self.assertNotIn('72 kg', text); self.assertNotIn('2200 kcal', text)
        self.assertFalse(record['needs_review'])
        record, text = checks.coach_record('Önerilen hedef kilon 65 kg. Önerilen günlük hedefin 1600 kcal.', context)
        self.assertIn('70 kg', text); self.assertIn('1800 kcal', text)
        self.assertTrue(record['needs_review'])

    def test_saving_a_meal_does_not_authorize_claiming_profile_was_saved(self):
        record, text = checks.coach_record('Profilini kaydettim.', {}, actions=[{'kind': 'log_meal', 'status': 'applied'}])
        self.assertNotIn('kaydettim', text)
        self.assertTrue(record['needs_review'])

    def test_failed_or_unattempted_save_is_not_claimed_after_retry(self):
        with patch('tracker.assist.client.provider_post', side_effect=[reply('Profilini kaydettim.'), reply('Profilini kaydettim.')]):
            data = self.post('ai/chat/', {'message': 'Profilimi kaydet'}).json()
        self.assertNotIn('kaydettim', data['messages'][-1]['content'])
        self.assertTrue(data['check']['needs_review'])
        self.assertFalse(AssistantAction.objects.exists())

    def test_feedback_is_owned_validated_and_idempotent(self):
        data = self.ask_profile()
        path = f'ai/feedback/{data["ai_log_id"]}/'
        payload = {'category': 'input_misread', 'expected_value': 'Güncel 76, hedef 70', 'note': 'Hedefle karıştı'}
        first = self.post(path, payload)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(self.post(path, payload).json()['feedback']['id'], first.json()['feedback']['id'])
        self.assertEqual(AiFeedback.objects.count(), 1)
        self.assertEqual(self.post(path, {**payload, 'status': 'confirmed'}).status_code, 400)
        self.assertEqual(self.post(path, {'category': 'other', 'note': ''}).status_code, 400)
        self.assertEqual(self.post(path, {**payload, 'note': 'x'*1001}).status_code, 400)
        self.assertEqual(self.post(path, {**payload, 'category': []}).status_code, 400)
        self.assertEqual(self.post(path, {**payload, 'action_id': ['bad']}).status_code, 400)
        self.assertEqual(self.post(path, payload, Client()).status_code, 401)
        csrf = Client(enforce_csrf_checks=True); csrf.force_login(self.user)
        self.assertEqual(self.post(path, payload, csrf).status_code, 403)
        other = Client(); other.force_login(self.other)
        self.assertEqual(self.post(path, payload, other).status_code, 404)
        self.assertEqual(other.get('/api/'+path).status_code, 404)
        self.assertEqual(self.client.get('/api/'+path).json()['feedback'][0]['category'], 'input_misread')
        exported = self.client.get('/api/account/').json()['ai_feedback']
        self.assertEqual(exported[0]['expected_value'], payload['expected_value'])
        AiLog.objects.get(pk=data['ai_log_id']).delete()
        self.assertFalse(AiFeedback.objects.exists())
        self.assertEqual(self.post(path, payload).status_code, 404)

    def test_feedback_action_must_belong_to_that_answer(self):
        a, b = self.ask_profile(), self.ask_profile()
        message = ChatMessage.objects.create(user=self.user, role='assistant', content='Öneri', ai_log_id=a['ai_log_id'])
        action = AssistantAction.objects.create(user=self.user, message=message, kind='set_goal')
        payload = {'category': 'wrong_calculation', 'action_id': str(action.pk)}
        self.assertEqual(self.post(f'ai/feedback/{b["ai_log_id"]}/', payload).status_code, 404)
        self.assertEqual(self.post(f'ai/feedback/{a["ai_log_id"]}/', payload).status_code, 200)

    def test_human_review_is_separate_and_edit_reopens_report(self):
        data = self.ask_profile(); path = f'ai/feedback/{data["ai_log_id"]}/'
        payload = {'category': 'input_misread', 'note': 'İncele'}
        self.post(path, payload)
        row = AiFeedback.objects.get()
        row.status = 'confirmed'; row.review_note = 'Kaynakla karşılaştırıldı.'; row.save()
        log = row.log
        self.assertTrue(quality.describe(log)['confirmed'])
        self.post(path, {**payload, 'note': 'Ek ayrıntı'})
        row.refresh_from_db()
        self.assertEqual(row.status, 'new')
        self.assertEqual(row.review_note, '')
        out = io.StringIO(); call_command('ai_quality', stdout=out)
        result = json.loads(out.getvalue())
        self.assertEqual(result['groups'][0]['reported'], 1)
        self.assertNotIn('Ek ayrıntı', out.getvalue())
        self.assertNotIn(self.user.email, out.getvalue())

    def test_only_confirmed_manually_anonymized_cases_are_promoted(self):
        data = self.ask_profile()
        self.post(f'ai/feedback/{data["ai_log_id"]}/', {'category': 'input_misread', 'note': 'Kişisel ayrıntı'})
        row = AiFeedback.objects.get()
        row.regression_case = evaluation.load()[0]
        row.save()
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)/'cases.json'
            call_command('export_agent_cases', out=str(out), stdout=io.StringIO())
            self.assertEqual(json.loads(out.read_text())['cases'], [])
            row.status = 'confirmed'; row.review_note = 'Anonim vaka hazır.'; row.save()
            call_command('export_agent_cases', out=str(out), stdout=io.StringIO())
            self.assertEqual(evaluation.load(out)[0]['id'], row.regression_case['id'])
            self.assertNotIn(self.user.email, out.read_text())
            self.assertNotIn('Kişisel ayrıntı', out.read_text())
            self.assertEqual(evaluation.run(evaluation.load(out))['metrics']['delivered_pass_rate'], 1)

    def test_unverifiable_answer_is_excluded_from_accuracy_denominator(self):
        log = AiLog.objects.create(user=self.user, feature='coach', status='ok', context={'tool_events': [
                {'ok': False, 'error_code': 'tool_refused'}, {'ok': False, 'error_code': 'tool_failed'}]},
            result={'reply': 'Merhaba.'}, calls=[{'raw': 'Merhaba.', 'task': 'coach_tools'}])
        row = quality.aggregate([log])[0]
        self.assertEqual(row['unverified'], 1)
        self.assertEqual(row['coverage'], 0)
        self.assertIsNone(row['delivered_error_rate'])
        self.assertEqual(row['tool_rejections'], 1)
        self.assertEqual(row['tool_failures'], 2)

    @override_settings(STORAGES={'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
        'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'}})
    def test_staff_cannot_read_or_review_feedback(self):
        data = self.ask_profile(); self.post(f'ai/feedback/{data["ai_log_id"]}/', {'category': 'input_misread'})
        staff = User.objects.create_user(username='review-staff', email='review-staff@example.invalid', is_staff=True)
        self.client.force_login(staff)
        self.assertEqual(self.client.get('/admin/tracker/aifeedback/').status_code, 403)
        admin = User.objects.create_superuser(username='review-root', email='root@example.invalid', password='x')
        self.client.force_login(admin)
        self.assertEqual(self.client.get('/admin/tracker/aifeedback/').status_code, 200)
        row = AiFeedback.objects.get()
        path = f'/admin/tracker/aifeedback/{row.pk}/change/'
        response = self.client.post(path, {'status': 'confirmed', 'review_note': '', '_save': 'Kaydet'})
        self.assertEqual(response.status_code, 200)
        row.refresh_from_db(); self.assertEqual(row.status, 'new')
        self.assertEqual(self.client.post(path, {'status': 'confirmed', 'review_note': 'Kaynak doğrulandı.', '_save': 'Kaydet'}).status_code, 302)
        row.refresh_from_db(); self.assertEqual(row.reviewed_by, admin); self.assertIsNotNone(row.reviewed_at)

    def test_chat_clear_account_reset_and_retention_remove_linked_feedback(self):
        for operation in ('chat', 'reset', 'cleanup'):
            with self.subTest(operation=operation):
                data = self.ask_profile()
                log = AiLog.objects.get(pk=data['ai_log_id'])
                if operation == 'chat': log.feature = 'coach'; log.save(update_fields=['feature'])
                self.post(f'ai/feedback/{log.pk}/', {'category': 'input_misread'})
                if operation == 'chat': self.client.delete('/api/ai/chat/')
                elif operation == 'reset': self.post('account/reset/', {'confirmed': True})
                else:
                    AiLog.objects.filter(pk=log.pk).update(created_at=timezone.now()-timedelta(days=91))
                    call_command('cleanup', stdout=io.StringIO())
                self.assertFalse(AiFeedback.objects.filter(log_id=log.pk).exists())

    @override_settings(AI_LOG_DAYS=0)
    def test_disabled_logging_does_not_break_chat_or_offer_untraceable_feedback(self):
        with patch('tracker.assist.client.provider_post', return_value=reply('Merhaba.')):
            response = self.post('ai/chat/', {'message': 'Merhaba'})
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()['messages'][-1]['ai_log_id'])
        self.assertFalse(AiLog.objects.exists())
