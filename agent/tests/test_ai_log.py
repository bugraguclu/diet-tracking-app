import json
import tempfile
from datetime import timedelta
from pathlib import Path
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from openpyxl import load_workbook
from tracker.assist import report
from tracker.models import AiLog, GoalHistory, Meal, Profile, User
from tracker.tests.test_assist import AI, food, meal, photo_bytes, reply
from unittest.mock import patch

VALUES = {k: None for k in ['weight', 'body_fat', 'muscle_mass', 'waist', 'hip', 'chest', 'arm', 'thigh', 'height']}


@override_settings(**AI)
class AiLogTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='log@example.invalid', email='log@example.invalid')
        self.profile = Profile.objects.create(user=self.user, age=30, sex='female', height=165, weight=68, activity='light')
        self.client.force_login(self.user)

    def ask(self, path, message, *contents):
        with patch('tracker.assist.client.provider_post', side_effect=[reply(c) for c in contents]):
            return self.client.post(f'/api/ai/{path}', json.dumps({'message': message}), content_type='application/json')

    def test_meal_request_is_logged_and_judged_against_the_database(self):
        content = meal(food('Tavuk göğsü, ızgara', 150, 250, 46, 0, 5.5, match_name='tavuk göğsü'),
                       food('Tavuk göğsü', 150, 640, 10, 60, 35, match_name='tavuk göğsü'))
        self.assertEqual(self.ask('meal-text/', '150 g tavuk ve 150 g tavuk daha', content, content).status_code, 200)
        log = AiLog.objects.get()
        self.assertEqual((log.feature, log.status, log.input_text), ('meal_text', 'ok', '150 g tavuk ve 150 g tavuk daha'))
        self.assertEqual(log.calls[0]['model'], 'test-chat')
        self.assertEqual(json.loads(log.calls[0]['raw'])['foods'][0]['calories'], 250)
        self.assertEqual(len(log.result['foods']), 2)
        verdict, reason, rows = report.judge(log)
        self.assertEqual([r['verdict'] for r in rows], [report.RIGHT, report.WRONG])
        self.assertEqual(rows[1]['decision'], 'database')
        self.assertEqual(verdict, report.WRONG)
        self.assertIn('2/2 bileşen', reason)

    def test_invalid_answer_and_provider_failure(self):
        self.assertEqual(self.ask('meal-text/', 'bir şeyler', 'yok', 'yine yok').status_code, 502)
        log = AiLog.objects.get()
        self.assertEqual((log.status, log.error_code, len(log.calls)), ('error', 'ai_invalid', 2))
        self.assertEqual(report.judge(log)[0], report.WRONG)
        with patch('tracker.assist.client.provider_post', return_value=reply('x', 503)), patch('tracker.assist.client.time.sleep'):
            self.client.post('/api/ai/meal-text/', json.dumps({'message': 'biraz çorba'}), content_type='application/json')
        failed = AiLog.objects.get(error_code='ai_retryable')
        self.assertEqual(failed.calls[0]['http_status'], 503)
        self.assertEqual(report.judge(failed)[0], report.NO_ANSWER)

    def test_validation_errors_before_the_model_are_not_logged(self):
        self.client.post('/api/ai/meal-text/', json.dumps({'message': ''}), content_type='application/json')
        self.assertFalse(AiLog.objects.exists())

    def goal(self, **values):
        base = {'goal': 'lose', 'current_weight': None, 'target_weight': None, 'change_kg': None, 'weeks': None, 'weekly_pace_kg': None,
                'deadline_text': None, 'priorities': [], 'protein_per_kg': None, 'habits': [], 'training': {'resistance_days_per_week': None, 'cardio_days_per_week': None},
                'special_condition': False, 'summary': '', 'questions': []}
        return {**base, **values}

    def test_goal_numbers_must_come_from_the_text(self):
        text = "85 kiloyum, 6 ayda 60 kg'a düşmek istiyorum ama kas kaybetmek istemiyorum."
        self.ask('goal/', text, self.goal(current_weight=85, target_weight=60, weeks=26, priorities=['preserve_muscle'], protein_per_kg=1.8))
        self.ask('goal/', text, self.goal(current_weight=85, target_weight=55, weeks=10, protein_per_kg=1.2))
        right, wrong = AiLog.objects.order_by('created_at')
        self.assertEqual(right.context['mevcut_profil']['weight'], 68)
        self.assertEqual(report.judge(right)[0], report.RIGHT)
        verdict, reason, _ = report.judge(wrong)
        self.assertEqual(verdict, report.WRONG)
        self.assertIn('Hedef kilo 55 kg metinde yok', reason)
        self.assertIn('Süre 10 hafta', reason)
        self.assertIn('Uygulamanın hesabı', reason)

    def test_measurement_values_are_checked_against_the_text_and_limits(self):
        self.ask('measurement/', 'dün 82,4 kilo, bel 88', {'values': {**VALUES, 'weight': 82.4, 'waist': 98}, 'days_ago': 0, 'source': 'text'})
        verdict, reason, _ = report.judge(AiLog.objects.get())
        self.assertEqual(verdict, report.WRONG)
        self.assertIn('Bel 98 metinde yok', reason)
        self.assertIn('metindeki 88 okunmadı'.capitalize(), reason)
        self.assertIn('metne göre 1', reason)

    def test_measurement_photo_keeps_only_a_fingerprint(self):
        with patch('tracker.assist.client.provider_post', return_value=reply({'values': {**VALUES, 'weight': 81}, 'source': 'scale_display'})):
            self.client.post('/api/ai/measurement/', {'photo': SimpleUploadedFile('t.jpg', photo_bytes(), content_type='image/jpeg')})
        log = AiLog.objects.get()
        self.assertEqual(log.feature, 'measurement_photo')
        self.assertEqual(set(log.image), {'bytes', 'sha256'})
        self.assertNotIn('base64', json.dumps(log.calls))
        self.assertEqual(report.judge(log)[0], report.UNKNOWN)

    def test_coach_numbers_are_compared_with_the_users_records(self):
        today = timezone.localdate()
        GoalHistory.objects.create(user=self.user, date=today, calories=1800, protein=120, carbs=180, fat=60, method='x', details={})
        Meal.objects.create(user=self.user, date=today, time='08:00', meal_type='breakfast', title='Menemen', calories=350, protein=18, carbs=10, fat=25)
        for answer in ('Bugün 1.450 kcal hakkın kaldı; akşam 150 g tavuk iyi gider.', 'Bugün 900 kcal hakkın kaldı.', 'Günde 900 kcal ile hızlı verirsin.'):
            with patch('tracker.assist.client.provider_post', return_value=reply(answer)):
                self.client.post('/api/ai/chat/', json.dumps({'message': 'Ne kadar kaldı?'}), content_type='application/json')
        right, wrong, unsafe = AiLog.objects.order_by('created_at')
        self.assertEqual(right.context['today_remaining']['calories'], 1450)
        self.assertEqual(report.judge(right)[0], report.RIGHT)
        self.assertIn('kayıtlarda 1450 kcal', report.judge(wrong)[1])
        self.assertEqual(report.judge(wrong)[0], report.WRONG)
        self.assertIn('güvenli alt sınırın altında', report.judge(unsafe)[1])

    def test_old_rows_expire_and_logging_can_be_turned_off(self):
        self.ask('meal-text/', 'biraz ayran', meal(food('Ayran', 200, 72, 3.4, 5, 3.6)))
        AiLog.objects.update(created_at=timezone.now() - timedelta(days=91))
        self.ask('meal-text/', 'biraz ayran', meal(food('Ayran', 200, 72, 3.4, 5, 3.6)))
        self.assertEqual(AiLog.objects.count(), 2)
        call_command('cleanup', stdout=open('/dev/null', 'w'))
        self.assertEqual(AiLog.objects.count(), 1)
        with override_settings(AI_LOG_DAYS=0):
            self.ask('meal-text/', 'biraz ayran', meal(food('Ayran', 200, 72, 3.4, 5, 3.6)))
        self.assertEqual(AiLog.objects.count(), 1)
        self.user.delete()
        self.assertFalse(AiLog.objects.exists())

    @override_settings(STORAGES={'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
                                 'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'}})
    def test_only_superusers_see_logs_in_admin(self):
        self.ask('meal-text/', 'biraz ayran', meal(food('Ayran', 200, 72, 3.4, 5, 3.6)))
        staff = User.objects.create_user(username='staff', password='x', is_staff=True)
        self.client.force_login(staff)
        self.assertEqual(self.client.get('/admin/tracker/ailog/').status_code, 403)
        admin = User.objects.create_superuser(username='root', password='x', email='root@example.invalid')
        self.client.force_login(admin)
        self.assertEqual(self.client.get('/admin/tracker/ailog/').status_code, 200)
        self.assertEqual(self.client.post('/admin/tracker/ailog/add/').status_code, 403)

    def test_report_command_writes_the_workbook(self):
        self.ask('meal-text/', 'biraz tavuk', meal(food('Tavuk göğsü, ızgara', 150, 250, 46, 0, 5.5, match_name='tavuk göğsü')))
        self.ask('measurement/', '82 kilo', {'values': {**VALUES, 'weight': 82}, 'days_ago': 0, 'source': 'text'})
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / 'rapor.xlsx'
            call_command('ai_report', '--out', str(out), stdout=open('/dev/null', 'w'))
            wb = load_workbook(out)
        self.assertEqual(wb.sheetnames, ['Özet', 'İstekler', 'Öğün bileşenleri', 'Kontroller', 'Kalite', 'Geri bildirim', 'Performans', 'Kullanıcı düzeltmeleri'])
        requests = list(wb['İstekler'].iter_rows(min_row=2, values_only=True))
        self.assertEqual([r[4] for r in requests], [report.RIGHT, report.RIGHT])
        self.assertEqual(requests[0][1], f'#{self.user.pk}')
        self.assertTrue(wb['Öğün bileşenleri']['M2'].value.startswith('Tavuk göğsü'))
        summary = {row[0]: row for row in wb['Özet'].iter_rows(min_row=2, values_only=True) if row and row[0]}
        self.assertEqual(summary['Toplam'][1], 2)
