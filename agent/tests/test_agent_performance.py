"""The coach's per-request metrics for the owner's review (AiLog.metrics), the rename guard that reads
earlier messages, and a reply that hands the user a tool's note word for word."""
import json
from datetime import timedelta
from unittest.mock import patch
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from tracker.assist import metrics
from tracker.models import AiLog, Profile, User
from tracker.tests.test_assist import AI, reply
from tracker.tests.test_coach_stream import Response
from tracker.tests.test_coach_tools import calls


@override_settings(**AI, AI_RATE_LIMIT_PER_MINUTE=1000, AI_RATE_LIMIT_PER_HOUR=10000)
class CoachMetricsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='olcum@example.invalid', email='olcum@example.invalid')
        Profile.objects.create(user=self.user, coach_intro_completed_at=timezone.now())
        self.client.force_login(self.user)

    def say(self, message, *answers):
        with patch('tracker.assist.client.provider_post', side_effect=list(answers)) as post, patch('tracker.assist.client.time.sleep'):
            response = self.client.post('/api/ai/chat/', json.dumps({'message': message}), content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        return response.json(), post

    def log(self):
        return AiLog.objects.filter(feature='coach').order_by('-created_at').first()

    def coach_name(self):
        return Profile.objects.get(user=self.user).coach_name

    def test_a_turn_keeps_its_rounds_and_each_tools_time_and_result(self):
        self.say('Bundan sonra senin adın Ali', calls(('rename_coach', {'name': 'Ali'})), reply('Artık adım Ali.'))
        log = self.log()
        self.assertEqual(log.metrics['rounds'], 2)
        [tool] = log.metrics['tools']
        self.assertEqual((tool['tool'], tool['ok']), ('rename_coach', True))
        self.assertIsInstance(tool['ms'], int)
        self.assertEqual(log.metrics['tool_refused'], 0)
        self.assertFalse(log.metrics['formal_address'])

    def test_a_refused_tool_keeps_its_note_and_a_siz_reply_is_marked(self):
        self.say('Bundan sonra senin adın Ali', calls(('rename_coach', {'name': 'Veli'})),
                 reply('Hangi adı istediğinizi yazar mısınız?'))
        log = self.log()
        [tool] = log.metrics['tools']
        self.assertFalse(tool['ok'])
        self.assertIn('mesajlarında geçmiyor', tool['error'])
        self.assertEqual(log.metrics['tool_refused'], 1)
        self.assertTrue(log.metrics['formal_address'])
        self.assertEqual(self.coach_name(), 'Koçun')

    def test_a_name_given_earlier_in_the_conversation_can_be_saved_when_pointed_back_to(self):
        # Seen live: "senin ismin artık asena" was undone, then "senin adın artık demiştim" was refused three times.
        self.say('senin ismin artık asena', calls(('rename_coach', {'name': 'asena'})), reply('Artık adım Asena.'))
        Profile.objects.filter(user=self.user).update(coach_name='Koçun')  # the user undid it
        self.say('senin adın artık demiştim', calls(('rename_coach', {'name': 'Asena'})), reply('Artık adım Asena.'))
        self.assertEqual(self.coach_name(), 'Asena')

    def test_a_name_never_given_stays_refused(self):
        self.say('naber', reply('İyiyim.'))
        self.say('bi önceki mesaj', calls(('rename_coach', {'name': 'Msmdmdmd'})), reply('Bana hangi adı vermek istersin?'))
        self.assertEqual(self.coach_name(), 'Koçun')

    def test_the_rename_result_tells_the_model_the_name_is_its_own(self):
        _, post = self.say('Bundan sonra senin adın Ali', calls(('rename_coach', {'name': 'Ali'})), reply('Artık adım Ali.'))
        tool = next(m for m in post.call_args_list[1].kwargs['json']['messages'] if m['role'] == 'tool')
        self.assertIn('kullanıcının adı değil', json.loads(tool['content'])['note'])

    def test_a_reply_copying_a_tool_note_is_written_again(self):
        copied = ('Bu ad kullanıcının bu konuşmadaki mesajlarında geçmiyor. Kullanıcıya, kendisine değil sana (koça) '
                  'hangi adı vermek istediğini sor.')
        result, post = self.say('Bundan sonra senin adın Ali', calls(('rename_coach', {'name': 'Veli'})), reply(copied),
                                reply('Bana hangi adı vermek istersin?'))
        self.assertEqual(result['messages'][-1]['content'], 'Bana hangi adı vermek istersin?')
        self.assertEqual(post.call_count, 3)
        self.assertIn('aynen aktarıyor', post.call_args_list[2].kwargs['json']['messages'][0]['content'])
        self.assertEqual(post.call_args_list[2].kwargs['json']['tool_choice'], 'none')
        log = self.log()
        self.assertEqual((log.metrics['tool_error_copied'], log.metrics['rewritten']), ('rename_coach', 'copied_error'))

    def test_a_rewrite_that_still_copies_loses_the_copied_sentences(self):
        copied = 'Bu ad kullanıcının bu konuşmadaki mesajlarında geçmiyor. Şu anda adım Koçun.'
        result, _ = self.say('Bundan sonra senin adın Ali', calls(('rename_coach', {'name': 'Veli'})), reply(copied), reply(copied))
        self.assertEqual(result['messages'][-1]['content'], 'Şu anda adım Koçun.')


@override_settings(**AI, AI_RATE_LIMIT_PER_MINUTE=1000, AI_RATE_LIMIT_PER_HOUR=10000)
class StreamedUsageTests(TransactionTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='token@example.invalid', email='token@example.invalid')
        Profile.objects.create(user=self.user)
        self.client.force_login(self.user)

    def stream(self, status=200):
        yield Response(status)
        if status == 200:
            yield 'data: ' + json.dumps({'choices': [{'delta': {'content': 'Bir kase mercimek çorbası iyi olur.'}}]}, ensure_ascii=False)
            yield 'data: ' + json.dumps({'choices': [{'delta': {}, 'finish_reason': 'stop'}]})
            yield 'data: ' + json.dumps({'choices': [], 'usage': {'prompt_tokens': 15000, 'completion_tokens': 12,
                                                                   'prompt_tokens_details': {'cached_tokens': 9152}}})
            yield 'data: [DONE]'

    def post(self, *streams):
        sent = []
        def respond(*args, **kwargs):
            sent.append(json.loads(json.dumps(kwargs['json'])))
            return streams[len(sent) - 1]
        with patch('tracker.assist.client.provider_stream', side_effect=respond):
            response = self.client.post('/api/ai/chat/', json.dumps({'message': 'Akşam ne yiyeyim?'}),
                                        content_type='application/json', HTTP_ACCEPT='text/event-stream')
            b''.join(response.streaming_content)
        return sent

    def test_a_streamed_round_asks_for_and_keeps_its_token_counts(self):
        [body] = self.post(self.stream())
        self.assertEqual(body['stream_options'], {'include_usage': True})
        log = AiLog.objects.get(feature='coach')
        self.assertEqual(log.calls[0]['usage'], {'prompt': 15000, 'completion': 12, 'cached': 9152})
        self.assertIsInstance(log.calls[0]['first_ms'], int)
        self.assertEqual((log.metrics['prompt_tokens'], log.metrics['cached_tokens'], log.metrics['usage_rounds']), (15000, 9152, 1))

    def test_a_provider_that_refuses_the_counts_is_asked_without_them(self):
        from tracker.assist import client
        self.addCleanup(client._NO_STREAM_USAGE.clear)
        first, second = self.post(self.stream(400), self.stream())
        self.assertIn('stream_options', first)
        self.assertNotIn('stream_options', second)
        self.assertEqual(second['tool_choice'], first['tool_choice'])
        log = AiLog.objects.get(feature='coach')
        self.assertTrue(log.calls[0]['usage_rejected'])
        self.assertEqual(log.status, 'ok')


class MetricHelperTests(TestCase):
    def test_siz_forms_are_found_and_common_lookalikes_are_not(self):
        for text in ['Sabah öğününüz kaydedildi.', 'Ne yemek istersiniz?', 'Bilgilerinizi özetliyorum.', 'Size bir öneri:']:
            with self.subTest(text=text):
                self.assertTrue(metrics.formal_address(text))
        for text in ['2 yumurtanı ekledim.', 'Yalnız bir kase yeter.', 'Deniz ürünü de olur.', 'Akşam ne yiyeceksin?']:
            with self.subTest(text=text):
                self.assertFalse(metrics.formal_address(text))

    def test_the_weekly_review_counts_answers_speed_tools_and_problems(self):
        user = User.objects.create_user(username='hafta@example.invalid', email='hafta@example.invalid')
        rows = [
            ('ok', 3000, {'rounds': 2, 'tools': [{'tool': 'log_meal', 'ok': True, 'ms': 900}], 'tool_ms': 900,
                          'prompt_tokens': 30000, 'cached_tokens': 9000, 'usage_rounds': 2, 'formal_address': False}),
            ('ok', 9000, {'rounds': 1, 'prompt_tokens': 15000, 'usage_rounds': 1, 'formal_address': True,
                          'tool_error_copied': 'rename_coach', 'rewritten': 'copied_error'}),
            ('error', 50, {'rounds': 0}),
        ]
        for status, ms, values in rows:
            AiLog.objects.create(user=user, feature='coach', status=status, error_code='ai_retryable' if status == 'error' else '',
                                 duration_ms=ms, metrics=values)
        [row] = metrics.weekly(AiLog.objects.all())
        self.assertEqual((row['requests'], row['ok'], row['success_rate']), (3, 2, .667))
        self.assertEqual(row['errors'], {'ai_retryable': 1})
        self.assertEqual((row['p50_ms'], row['p90_ms']), (3000, 9000))
        self.assertEqual(row['calls_per_request'], 1.0)
        self.assertEqual((row['tool_calls'], row['tool_refused']), (1, 0))
        self.assertEqual(row['prompt_tokens_per_request'], 22500)
        self.assertEqual(row['cached_share'], .2)
        self.assertEqual((row['formal_address'], row['formal_checked']), (1, 2))
        self.assertEqual((row['copied_tool_error'], row['rewritten']), (1, 1))
        old = AiLog.objects.create(user=user, feature='coach', status='ok', duration_ms=1, metrics={})
        AiLog.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=8))
        self.assertEqual(len(metrics.weekly(AiLog.objects.all())), 2)

    def test_the_owner_reads_the_weekly_rows_from_the_command_and_the_report(self):
        import io
        from django.core.management import call_command
        from tracker.assist.report import workbook
        user = User.objects.create_user(username='rapor@example.invalid', email='rapor@example.invalid')
        AiLog.objects.create(user=user, feature='coach', status='ok', duration_ms=4200, input_text='naber',
                             result={'reply': 'İyiyim.'}, metrics={'rounds': 1, 'formal_address': False})
        out = io.StringIO()
        call_command('ai_performance', stdout=out)
        self.assertIn('Koç sohbeti', out.getvalue())
        self.assertNotIn('naber', out.getvalue())
        rows = list(workbook(list(AiLog.objects.all()))['Performans'].values)
        self.assertEqual(rows[1][1:5], ('Koç sohbeti', 1, 1, 1.0))


class ModelContextTests(TestCase):
    def test_the_model_reads_goals_without_features_the_app_lacks_and_measurements_once(self):
        from tracker.assist.context import for_model
        goal = {'id': 'g1', 'title': '76 kg’a çıkmak', 'metric': 'weight', 'target_value': 76, 'baseline': {'weight': 74},
                'started_on': '2026-10-16', 'progress': {'percent': 50}, 'is_active_plan': True, 'elapsed_days': 3,
                'current_metrics': {'weight': 75}, 'current_dates': {'weight': '2026-10-19'},
                'meals': [{'meal_type': 'breakfast', 'share': .25, 'calories': 700}],
                'plan': {'goal': 'gain', 'target_weight': 76, 'diet_pattern': 'balanced', 'meal_pattern': 'three_snack',
                         'targets_mode': 'auto', 'water_target': 2000, 'daily_targets': {'calories': 2810, 'protein': 74}}}
        context = {'goal_tracking': {'goals': [goal, {**goal, 'id': 'g2', 'is_active_plan': False}], 'selected_goal_id': 'g1',
                                     'active_goal_id': 'g1', 'date': '2026-10-19', 'initialized': True},
                   'last_14_days': {'logged_days': 1, 'days': [{'date': '2026-10-18', 'meals': 0}, {'date': '2026-10-19', 'meals': 2}]}}
        view = for_model(context)
        tracking = view['goal_tracking']
        self.assertEqual(tracking['current_metrics'], {'weight': 75})
        self.assertEqual([g['id'] for g in tracking['goals']], ['g1', 'g2'])
        first = tracking['goals'][0]
        self.assertEqual(first['plan'], {'goal': 'gain', 'target_weight': 76, 'daily_targets': {'calories': 2810, 'protein': 74}})
        for key in ('meals', 'current_metrics', 'elapsed_days'):
            self.assertNotIn(key, first)
        self.assertEqual(view['last_14_days']['days'], [{'date': '2026-10-19', 'meals': 2}])
        # The checks and the AI log keep the full context.
        self.assertIn('meals', context['goal_tracking']['goals'][0])
        self.assertLess(len(json.dumps(view, ensure_ascii=False)), len(json.dumps(context, ensure_ascii=False)) * .7)


@override_settings(**AI, AI_RATE_LIMIT_PER_MINUTE=1000, AI_RATE_LIMIT_PER_HOUR=10000)
class QuotedEvidenceTests(TestCase):
    def test_a_note_whose_quote_comes_in_quotation_marks_is_saved(self):
        # Seen live with Nemotron 3.5 Super VL: evidence '"laktoz intoleransım var"' was refused, five rounds for one note.
        from tracker.models import CoachNote
        user = User.objects.create_user(username='alinti@example.invalid', email='alinti@example.invalid')
        Profile.objects.create(user=user, coach_intro_completed_at=timezone.now())
        self.client.force_login(user)
        with patch('tracker.assist.client.provider_post', side_effect=[
                calls(('remember', {'note': 'Laktoz intoleransı var', 'evidence': '"Laktoz intoleransım var"'})),
                reply('Not ettim.')]):
            response = self.client.post('/api/ai/chat/', json.dumps({'message': 'laktoz intoleransım var'}), content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(list(CoachNote.objects.filter(user=user).values_list('text', flat=True)), ['Laktoz intoleransı var'])


class WroteClaimTests(TestCase):
    def test_a_day_note_said_written_without_a_tool_is_a_claim(self):
        from tracker.assist import tools
        turn = tools.Turn(said=['bugün hastaydım, günün notuna yaz'])
        for reply in ['Bugünün notuna "hastaydım" yazdım.', 'Boyunu ve kilonu notladım.']:
            with self.subTest(reply=reply):
                self.assertEqual(tools.claims(turn, reply), 'change')
        self.assertIsNone(tools.claims(tools.Turn(said=['bana bir antrenman planı yaz']), 'Sana üç günlük bir plan yazdım.'))
