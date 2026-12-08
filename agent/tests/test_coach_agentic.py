"""The coach's sources, the conversation search and the tasks it runs on its own."""
import json
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo
from django.test import TestCase, override_settings
from django.utils import timezone
from tracker.assist import schedule, tasks as ai_tasks
from tracker.models import ChatMessage, CoachTask, GoalHistory, Meal, Profile, User, WaterEntry
from tracker.tests.test_assist import AI, reply
from tracker.tests.test_coach_tools import busy, calls

ISTANBUL = ZoneInfo('Europe/Istanbul')


def at(day, clock):
    return datetime.combine(day, datetime.strptime(clock, '%H:%M').time(), ISTANBUL)


@override_settings(**AI, AI_RATE_LIMIT_PER_MINUTE=1000, AI_RATE_LIMIT_PER_HOUR=10000)
class CoachAgenticTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='agent@example.invalid', email='agent@example.invalid')
        Profile.objects.create(user=self.user, age=30, sex='female', height=165, weight=68, activity='light')
        self.client.force_login(self.user)
        self.today = timezone.localdate()
        GoalHistory.objects.create(user=self.user, date=self.today - timedelta(days=30), calories=2000, protein=120, carbs=220, fat=65)

    def say(self, message, *answers, status=200):
        with patch('tracker.assist.client.provider_post', side_effect=list(answers)) as post, patch('tracker.assist.client.time.sleep'):
            response = self.client.post('/api/ai/chat/', json.dumps({'message': message}), content_type='application/json')
        self.assertEqual(response.status_code, status, response.content)
        return response.json(), post

    def eat(self, calories, day=None, protein=20):
        return Meal.objects.create(user=self.user, date=day or self.today, time='12:00', meal_type='lunch', title='Öğün',
                                   calories=calories, protein=protein, carbs=10, fat=10)

    # ---------- Sources ----------

    def test_a_reply_keeps_the_records_it_read_and_the_numbers_it_quoted(self):
        self.eat(1450)
        yesterday = self.today - timedelta(days=1)
        body, _ = self.say('Dün ne yemiştim, yumurta kaç kalori?',
                           calls(('get_day', {'date': str(yesterday)}), ('find_food', {'query': 'haşlanmış yumurta'})),
                           reply('Dün kayıt yok. Bugün şu ana kadar 1450 kcal aldın; bir haşlanmış yumurta yaklaşık 78 kcal.'))
        sources = body['messages'][-1]['sources']
        kinds = [source['kind'] for source in sources]
        self.assertEqual(sources[0], {'kind': 'day', 'date': str(yesterday)})
        self.assertIn('food', kinds)
        food = next(source for source in sources if source['kind'] == 'food')
        self.assertEqual(food['query'], 'haşlanmış yumurta')
        self.assertTrue(food['foods'] and 'kcal' in food['foods'][0])
        # "bugün … 1450 kcal aldın" is today's record from the context.
        self.assertIn({'kind': 'day', 'date': str(self.today)}, sources)
        stored = ChatMessage.objects.get(pk=body['messages'][-1]['id'])
        self.assertEqual(stored.sources, sources)

    def test_a_change_links_to_where_it_can_be_seen(self):
        body, _ = self.say('Öğlen 2 haşlanmış yumurta yedim',
                           calls(('log_meal', {'description': '2 haşlanmış yumurta', 'meal_type': 'lunch'})),
                           reply('Öğle yemeğini kaydettim.'))
        self.assertEqual(body['messages'][-1]['sources'], [{'kind': 'day', 'date': str(self.today)}])

    # ---------- Search ----------

    def test_the_whole_conversation_is_searched_with_turkish_letters_folded(self):
        old = ChatMessage.objects.create(user=self.user, role='user', content='Akşamları YOĞURT yiyebilir miyim?')
        ChatMessage.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=40))
        ChatMessage.objects.create(user=self.user, role='assistant', content='Bir kase yoğurt iyi bir seçenek.')
        ChatMessage.objects.create(user=self.user, role='user', content='Yarın ne yiyeyim?')
        results = self.client.get('/api/ai/chat/search/', {'q': 'yogurt'}).json()['results']
        self.assertEqual([row['role'] for row in results], ['assistant', 'user'])
        self.assertIn('YOĞURT', results[1]['snippet'])
        self.assertEqual(results[1]['date'], str(timezone.localdate(timezone.now() - timedelta(days=40))))
        self.assertEqual(self.client.get('/api/ai/chat/search/', {'q': 'yoğurt akşam'}).json()['results'][0]['id'], old.pk)
        self.assertEqual(self.client.get('/api/ai/chat/search/', {'q': 'y'}).json()['results'], [])

    def test_a_word_is_found_where_an_ending_softened_its_last_consonant(self):
        first = ChatMessage.objects.create(user=self.user, role='user', content='Dün akşam yoğurdu bitirdim, ekmeği sevmem.')
        ChatMessage.objects.create(user=self.user, role='user', content='Kebabı az yağlı istedim.')
        ChatMessage.objects.create(user=self.user, role='user', content='Yoğun bir gündü.')
        search = lambda query: self.client.get('/api/ai/chat/search/', {'q': query}).json()['results']
        self.assertEqual([row['id'] for row in search('yoğurt')], [first.pk])
        self.assertEqual([row['id'] for row in search('ekmek yogurt')], [first.pk])
        self.assertEqual(len(search('kebap')), 1)
        self.assertIn('yoğurdu', search('yoğurt')[0]['snippet'])
        self.assertEqual(search('yoğunt'), [])

    def test_a_search_result_beyond_the_loaded_chat_is_opened_with_its_neighbours(self):
        rows = [ChatMessage.objects.create(user=self.user, role='user' if i % 2 == 0 else 'assistant', content=f'mesaj {i}')
                for i in range(150)]
        latest = self.client.get('/api/ai/chat/').json()['messages']
        self.assertEqual(len(latest), 100)
        self.assertNotIn(rows[10].pk, [m['id'] for m in latest])
        around = self.client.get('/api/ai/chat/', {'around': rows[10].pk}).json()
        ids = [m['id'] for m in around['messages']]
        self.assertEqual(around['around'], rows[10].pk)
        self.assertEqual(ids[0], rows[0].pk)
        self.assertEqual(ids[-1], rows[40].pk)
        other = User.objects.create_user(username='x@example.invalid', email='x@example.invalid')
        foreign = ChatMessage.objects.create(user=other, role='user', content='başkası')
        self.assertEqual(self.client.get('/api/ai/chat/', {'around': foreign.pk}).status_code, 404)
        # A day's conversation (a source read with get_chat) opens from its first message.
        self.assertEqual(self.client.get('/api/ai/chat/', {'day': str(self.today)}).json()['around'], rows[0].pk)
        self.assertEqual(self.client.get('/api/ai/chat/', {'day': str(self.today - timedelta(days=3))}).status_code, 404)

    def test_the_coach_searches_earlier_conversations_itself(self):
        old = ChatMessage.objects.create(user=self.user, role='assistant', content='Antrenmandan sonra protein tozu içebilirsin.')
        ChatMessage.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=20))
        body, post = self.say('Protein tozundan konuşmuştuk, ne demiştin?',
                              calls(('search_chat', {'query': 'protein tozu'})),
                              reply('Antrenmandan sonra protein tozu içebileceğini söylemiştim.'))
        sent = post.call_args_list[1].kwargs['json']['messages']
        [result] = [json.loads(m['content']) for m in sent if m['role'] == 'tool']
        self.assertEqual(result['matches'][0]['from'], 'koç')
        self.assertIn('protein tozu', result['matches'][0]['text'])
        self.assertIn({'kind': 'search', 'query': 'protein tozu'}, body['messages'][-1]['sources'])

    # ---------- Tasks set up in the chat ----------

    def test_the_coach_sets_up_a_weekly_task_and_it_can_be_undone(self):
        body, post = self.say("Her pazartesi 9'da bana haftalık özetimi gönder",
                              calls(('create_task', {'kind': 'schedule', 'title': 'Haftalık özet', 'frequency': 'weekly',
                                                     'weekday': 0, 'time': '09:00',
                                                     'prompt': 'Geçen 7 günün kalori ve protein ortalamasını özetle'})),
                              reply('Her pazartesi 09:00\'da haftalık özetini göndereceğim.'))
        task = CoachTask.objects.get(user=self.user)
        self.assertEqual((task.kind, task.frequency, task.weekday, task.time), ('schedule', 'weekly', 0, '09:00'))
        due = timezone.localtime(task.next_run_at)
        self.assertEqual((due.weekday(), due.strftime('%H:%M')), (0, '09:00'))
        self.assertGreater(task.next_run_at, timezone.now())
        [card] = body['messages'][-1]['actions']
        self.assertEqual(card['title'], 'Görev kuruldu')
        self.assertIn('Her pazartesi 09:00', card['lines'])
        self.assertIn({'kind': 'tasks'}, body['messages'][-1]['sources'])
        undo = self.client.post(f'/api/ai/chat/actions/{card["id"]}/', json.dumps({'decision': 'undo'}), content_type='application/json')
        self.assertEqual(undo.status_code, 200, undo.content)
        self.assertFalse(CoachTask.objects.exists())

    def test_a_task_needs_the_users_request_and_a_condition_needs_their_threshold(self):
        _, post = self.say('Bugün nasıl gidiyorum?',
                           calls(('create_task', {'kind': 'schedule', 'prompt': 'Günümü özetle'})),
                           reply('İyi gidiyorsun.'))
        self.assertIn('istemedi', [json.loads(m['content']) for m in post.call_args_list[1].kwargs['json']['messages']
                                    if m['role'] == 'tool'][0]['error'])
        _, post = self.say('Kaloride hedefi aşarsam uyar',
                           calls(('create_task', {'kind': 'condition', 'metric': 'calories', 'comparison': 'above', 'percent': 20})),
                           reply('Yüzde kaç aşınca uyarayım?'))
        self.assertIn('Eşik yüzdesi', [json.loads(m['content']) for m in post.call_args_list[1].kwargs['json']['messages']
                                        if m['role'] == 'tool'][0]['error'])
        self.assertFalse(CoachTask.objects.exists())
        self.say('Kalori hedefimi %20 aşarsam uyar',
                 calls(('create_task', {'kind': 'condition', 'metric': 'calories', 'comparison': 'above', 'percent': 20})),
                 reply('Kalori hedefin %20 aşılınca seni uyaracağım.'))
        task = CoachTask.objects.get()
        self.assertEqual((task.title, task.next_run_at), ('Kalori hedefi %20 aşılırsa', None))

    def test_the_coach_stops_a_task_and_the_undo_resumes_it(self):
        task = schedule.save(self.user, {'kind': 'schedule', 'prompt': 'Günümü özetle', 'time': '21:00'})
        body, _ = self.say('Akşam özetini artık durdur',
                           calls(('list_tasks', {})), calls(('cancel_task', {'task_id': task.pk})), reply('Akşam özetini durdurdum.'))
        task.refresh_from_db()
        self.assertEqual((task.active, task.next_run_at), (False, None))
        [card] = body['messages'][-1]['actions']
        self.client.post(f'/api/ai/chat/actions/{card["id"]}/', json.dumps({'decision': 'undo'}), content_type='application/json')
        task.refresh_from_db()
        self.assertTrue(task.active)
        self.assertIsNotNone(task.next_run_at)

    # ---------- Tasks screen ----------

    def test_tasks_are_listed_added_changed_and_deleted(self):
        response = self.client.post('/api/ai/tasks/', json.dumps({'kind': 'schedule', 'prompt': 'Ayın kilo değişimini raporla',
                                                                   'frequency': 'monthly', 'month_day': 1, 'time': '08:30'}),
                                    content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        task = response.json()['task']
        self.assertEqual((task['title'], task['when']), ('Ayın kilo değişimini raporla', 'Her ayın 1. günü 08:30'))
        self.assertEqual(timezone.localtime(datetime.fromisoformat(task['next_run_at'])).day, 1)
        changed = self.client.patch(f'/api/ai/tasks/{task["id"]}/', json.dumps({'frequency': 'daily', 'title': 'Günlük kilo'}),
                                    content_type='application/json').json()['task']
        self.assertEqual((changed['when'], changed['title']), ('Her gün 08:30', 'Günlük kilo'))
        paused = self.client.patch(f'/api/ai/tasks/{task["id"]}/', json.dumps({'active': False}), content_type='application/json').json()
        self.assertIsNone(paused['task']['next_run_at'])
        bad = [{'kind': 'schedule', 'prompt': ''}, {'kind': 'schedule', 'prompt': 'x', 'time': '25:00'},
               {'kind': 'schedule', 'prompt': 'x', 'frequency': 'weekly'},
               {'kind': 'condition', 'metric': 'calories', 'comparison': 'below', 'percent': 100}, {'kind': 'other'}]
        for data in bad:
            self.assertEqual(self.client.post('/api/ai/tasks/', json.dumps(data), content_type='application/json').status_code, 400, data)
        listed = self.client.get('/api/ai/tasks/').json()
        self.assertEqual(len(listed['tasks']), 1)
        self.assertEqual(listed['metrics']['calories'], 'Kalori')
        self.assertEqual(self.client.delete(f'/api/ai/tasks/{task["id"]}/').json()['tasks'], [])
        other = User.objects.create_user(username='y@example.invalid', email='y@example.invalid')
        foreign = schedule.save(other, {'kind': 'schedule', 'prompt': 'x'})
        self.assertEqual(self.client.delete(f'/api/ai/tasks/{foreign.pk}/').status_code, 404)

    # ---------- Running ----------

    def test_a_due_task_runs_with_reading_tools_only_and_waits_unseen_in_the_chat(self):
        # Keep this same-day scenario stable when the suite runs after 21:00.
        with patch('tracker.assist.schedule.timezone.now', return_value=at(self.today, '20:00')):
            task = schedule.save(self.user, {'kind': 'schedule', 'title': 'Akşam özeti', 'prompt': 'Bugünkü kalorimi özetle', 'time': '21:00'})
        self.eat(1450)
        now = task.next_run_at + timedelta(seconds=5)
        with patch('tracker.assist.client.provider_post', side_effect=[calls(('get_day', {})), reply('Bugün 1450 kcal aldın.')]) as post, \
                patch('tracker.assist.client.time.sleep'):
            schedule.run_due(now, conditions=False)
        offered = {tool['function']['name'] for tool in post.call_args_list[0].kwargs['json']['tools']}
        self.assertIn('get_day', offered)
        self.assertFalse(offered & {'log_meal', 'create_task', 'remember', 'update_profile'})
        system = post.call_args_list[0].kwargs['json']['messages'][0]['content']
        self.assertIn('"Akşam özeti" zamanlanmış görevinden', system)
        message = ChatMessage.objects.get(task=task)
        self.assertEqual((message.role, message.content, message.seen), ('assistant', 'Bugün 1450 kcal aldın.', False))
        self.assertEqual(message.sources[0], {'kind': 'day', 'date': str(timezone.localdate(now))})
        task.refresh_from_db()
        self.assertEqual(task.next_run_at, schedule.next_run(task, now))
        self.assertEqual(task.last_run_at, now)
        inbox = self.client.get('/api/ai/chat/inbox/').json()
        self.assertEqual((inbox['unread'], inbox['messages'][0]['task']['title']), (1, 'Akşam özeti'))
        chat = self.client.get('/api/ai/chat/').json()
        self.assertEqual(chat['unread'], 1)
        self.assertEqual(chat['messages'][-1]['task'], {'id': task.pk, 'title': 'Akşam özeti', 'kind': 'schedule'})
        self.assertEqual(self.client.post('/api/ai/chat/seen/').json()['unread'], 0)
        # Ran once: the same moment finds nothing due.
        with patch('tracker.assist.client.provider_post') as again:
            schedule.run_due(now, conditions=False)
        again.assert_not_called()

    def test_a_due_task_waits_while_people_fill_the_ai_places(self):
        task = schedule.save(self.user, {'kind': 'schedule', 'title': 'Özet', 'prompt': 'Günümü özetle', 'time': '09:00'})
        now, due = task.next_run_at + timedelta(seconds=1), task.next_run_at
        with patch('tracker.assist.schedule.ai_headroom', return_value=False), patch('tracker.assist.client.provider_post') as post:
            schedule.run_due(now, conditions=False)
            self.assertFalse(schedule.waiting(now))
        post.assert_not_called()
        task.refresh_from_db()
        self.assertEqual(task.next_run_at, due)   # still due: it runs once there is room
        self.assertTrue(schedule.waiting(now))

    def test_the_worker_analyses_a_photo_before_a_due_task_and_runs_one_task_a_round(self):
        from tracker.management.commands import runworker
        order = []
        with patch.object(runworker, 'process_one', side_effect=lambda: order.append('photo') or True), \
                patch('tracker.assist.schedule.run_due', side_effect=lambda *a, **k: order.append(('tasks', k.get('limit')))), \
                patch.object(runworker, 'process_memory', return_value=False), patch.object(runworker, 'memory_sweep'), \
                patch.object(runworker, 'purge_deleted_meals'):
            runworker.Command().handle(once=True)
        self.assertEqual(order, ['photo', ('tasks', 1)])

    def test_a_failed_run_is_tried_again_and_then_reported(self):
        task = schedule.save(self.user, {'kind': 'schedule', 'title': 'Özet', 'prompt': 'Günümü özetle', 'time': '09:00'})
        now = task.next_run_at + timedelta(seconds=1)
        for attempt in range(schedule.MAX_FAILURES):
            with patch('tracker.assist.client.provider_post', side_effect=[busy()] * 8), patch('tracker.assist.client.time.sleep'), \
                    patch('tracker.assist.client.time.monotonic', side_effect=[0, 0, 0, 100, 100, 100, 100, 100] * 10):
                schedule.run_due(now, conditions=False)
            task.refresh_from_db()
            if attempt < schedule.MAX_FAILURES - 1:
                self.assertEqual(task.next_run_at, now + schedule.RETRY)
                now = task.next_run_at
        [message] = ChatMessage.objects.filter(task=task)
        self.assertIn('"Özet" görevi bu kez çalışamadı', message.content)
        self.assertEqual(task.failures, 0)
        self.assertGreater(task.next_run_at, now)

    def test_a_condition_speaks_once_a_day_when_crossed(self):
        task = schedule.save(self.user, {'kind': 'condition', 'metric': 'calories', 'comparison': 'above', 'percent': 20})
        noon = at(self.today, '12:00')
        self.eat(2300)
        with patch('tracker.assist.client.provider_post') as post:
            schedule.run_due(noon)
        post.assert_not_called()   # 2300 is 15% over 2000
        self.eat(300)
        with patch('tracker.assist.client.provider_post', side_effect=[reply('Bugün kalori hedefini %30 aştın; akşamı hafif tut.')]) as post, \
                patch('tracker.assist.client.time.sleep'):
            schedule.run_due(noon)
            schedule.run_due(noon + timedelta(minutes=5))
        self.assertEqual(post.call_count, 1)
        self.assertIn('Kalori: 2.600 kcal / 2.000 kcal, hedefin %30 üstünde.', post.call_args.kwargs['json']['messages'][0]['content'])
        [message] = ChatMessage.objects.filter(task=task)
        self.assertFalse(message.seen)
        self.assertEqual(message.sources, [{'kind': 'day', 'date': str(self.today)}])
        task.refresh_from_db()
        self.assertEqual(task.last_fired_on, self.today)

    def test_a_below_condition_waits_for_its_time_and_speaks_without_the_coach_if_needed(self):
        Profile.objects.filter(user=self.user).update(water_target=2000)
        task = schedule.save(self.user, {'kind': 'condition', 'metric': 'water', 'comparison': 'below', 'percent': 50, 'time': '20:00'})
        WaterEntry.objects.create(user=self.user, date=self.today, amount=500)
        with patch('tracker.assist.client.provider_post') as post:
            schedule.run_due(at(self.today, '19:59'))
        post.assert_not_called()
        with patch('tracker.assist.client.provider_post', side_effect=[busy()] * 8), patch('tracker.assist.client.time.sleep'), \
                patch('tracker.assist.client.time.monotonic', side_effect=[0, 0, 0, 100, 100, 100, 100, 100] * 10):
            schedule.run_due(at(self.today, '20:01'))
        [message] = ChatMessage.objects.filter(task=task)
        self.assertEqual(message.content, 'Su: 500 ml / 2.000 ml, hedefin %75 altında.')

    def test_a_task_can_be_run_now_from_the_tasks_screen(self):
        task = schedule.save(self.user, {'kind': 'schedule', 'prompt': 'Bugünkü proteinimi söyle'})
        with patch('tracker.assist.client.provider_post', side_effect=[reply('Bugün 0 g protein aldın.')]), patch('tracker.assist.client.time.sleep'):
            body = self.client.post(f'/api/ai/tasks/{task.pk}/run/').json()
        self.assertEqual(body['messages'][-1]['id'], body['message_id'])
        self.assertEqual(body['messages'][-1]['task']['id'], task.pk)
        self.assertEqual(body['unread'], 0)
        # A condition kept from before its target was removed says why it cannot be checked.
        no_target = CoachTask.objects.create(user=self.user, kind='condition', title='Lif', metric='fiber', comparison='below', percent=10)
        self.assertEqual(self.client.post(f'/api/ai/tasks/{no_target.pk}/run/').json()['error']['code'], 'no_target')

    def test_a_tasks_reply_can_be_reported_like_any_other(self):
        task = schedule.save(self.user, {'kind': 'schedule', 'prompt': 'Bugünkü proteinimi söyle'})
        with patch('tracker.assist.client.provider_post', side_effect=[reply('Bugün 0 g protein aldın.')]), \
                patch('tracker.assist.client.time.sleep'), override_settings(AI_LOG_DAYS=30):
            body = self.client.post(f'/api/ai/tasks/{task.pk}/run/').json()
        message = ChatMessage.objects.get(pk=body['message_id'])
        self.assertIsNotNone(message.ai_log_id)
        self.assertEqual(message.ai_log.feature, 'coach')
        self.assertEqual(body['messages'][-1]['ai_log_id'], str(message.ai_log_id))

    def test_a_condition_needs_a_target_and_a_clear_threshold(self):
        def create(**data):
            return self.client.post('/api/ai/tasks/', json.dumps({'kind': 'condition', 'comparison': 'above', 'percent': 20, **data}),
                                    content_type='application/json')
        refused = create(metric='water')
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(refused.json()['error']['message'], 'Su için günlük hedefin yok; önce hedefini belirle.')
        self.assertEqual(create(metric='calories', comparison='below', percent=150).json()['error']['message'],
                         'Hedeften sapma %1 ile %99 arasında tam sayı olmalı.')
        self.assertEqual(create(metric='calories').status_code, 200)
        # Pausing needs no target; turning back on does.
        Profile.objects.filter(user=self.user).update(water_target=2000)
        water = schedule.save(self.user, {'kind': 'condition', 'metric': 'water', 'comparison': 'below', 'percent': 30})
        Profile.objects.filter(user=self.user).update(water_target=0)
        schedule.save(self.user, {'active': False}, water)
        with self.assertRaisesMessage(Exception, 'Su için günlük hedefin yok'):
            schedule.save(self.user, {'active': True}, water)

    def test_the_same_task_is_not_set_up_twice(self):
        weekly = {'kind': 'schedule', 'title': 'Haftalık özet', 'prompt': 'Geçen haftanın ortalamasını özetle', 'frequency': 'weekly',
                  'weekday': 0, 'time': '09:00'}
        first = schedule.save(self.user, weekly)
        for again in (weekly, {**weekly, 'prompt': 'geçen  haftanın ORTALAMASINI özetle'}, {**weekly, 'prompt': 'Başka bir iş'}):
            with self.assertRaisesMessage(Exception, 'Bu görev zaten kurulu: "Haftalık özet".'):
                schedule.save(self.user, again)
        # Another day, or another job at the same time under another name, is a task of its own.
        schedule.save(self.user, {**weekly, 'weekday': 4})
        schedule.save(self.user, {**weekly, 'title': 'Kilo', 'prompt': 'Kilo değişimimi özetle'})
        schedule.save(self.user, {'active': False}, first)
        with self.assertRaisesMessage(Exception, 'Durdurulmuş; açman yeterli.'):
            schedule.save(self.user, weekly)
        above = {'kind': 'condition', 'metric': 'calories', 'comparison': 'above', 'percent': 20}
        schedule.save(self.user, above)
        with self.assertRaisesMessage(Exception, 'Bu görev zaten kurulu'):
            schedule.save(self.user, {**above, 'title': 'Başka ad', 'prompt': 'Uyar'})
        # Twins kept from before the check can still be paused, renamed or muted.
        twin = CoachTask.objects.create(user=self.user, kind='condition', title='Eski', metric='calories', comparison='above', percent=20)
        schedule.save(self.user, {'notify': False}, twin)
        schedule.save(self.user, {'active': False}, twin)
        # The coach hears why and tells the user.
        with patch('tracker.assist.client.provider_post', side_effect=[
                calls(('create_task', {'kind': 'condition', 'metric': 'calories', 'comparison': 'above', 'percent': 20})),
                reply('Bu uyarı zaten kurulu.')]) as post, patch('tracker.assist.client.time.sleep'):
            response = self.client.post('/api/ai/chat/', json.dumps({'message': 'Kalorimi %20 aşarsam uyar'}), content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        result = json.loads(post.call_args_list[1].kwargs['json']['messages'][-1]['content'])
        self.assertEqual((result['ok'], result['error_code']), (False, 'duplicate_task'))
        self.assertEqual(CoachTask.objects.filter(user=self.user, kind='condition').count(), 2)

    def test_changing_a_condition_lets_it_speak_again_today(self):
        task = schedule.save(self.user, {'kind': 'condition', 'metric': 'calories', 'comparison': 'above', 'percent': 20})
        CoachTask.objects.filter(pk=task.pk).update(last_fired_on=self.today)
        task.refresh_from_db()
        schedule.save(self.user, {'title': 'Kalori uyarısı'}, task)
        self.assertEqual(task.last_fired_on, self.today)
        schedule.save(self.user, {'percent': 10}, task)
        task.refresh_from_db()
        self.assertIsNone(task.last_fired_on)

    def test_a_time_missed_by_far_is_skipped_to_the_next(self):
        task = schedule.save(self.user, {'kind': 'schedule', 'title': 'Sabah planı', 'prompt': 'Bugün için öğün planı öner', 'time': '08:00'})
        due = task.next_run_at
        with patch('tracker.assist.client.provider_post') as post:
            schedule.run_due(due + timedelta(hours=7), conditions=False)
        post.assert_not_called()
        task.refresh_from_db()
        self.assertEqual(task.next_run_at, schedule.next_run(task, due + timedelta(hours=7)))
        self.assertFalse(ChatMessage.objects.filter(task=task).exists())
        # Within the window it still runs, late.
        with patch('tracker.assist.client.provider_post', side_effect=[reply('Kahvaltıda yulaf, öğlen tavuk.')]), \
                patch('tracker.assist.client.time.sleep'):
            schedule.run_due(task.next_run_at + timedelta(hours=2), conditions=False)
        self.assertTrue(ChatMessage.objects.filter(task=task).exists())

    def test_tasks_of_closed_and_demo_accounts_wait(self):
        closed = User.objects.create_user(username='closed@example.invalid', email='closed@example.invalid', is_active=False)
        demo = User.objects.create_user(username='demo-abc', email='demo-abc@example.invalid')
        for user in (closed, demo):
            Profile.objects.create(user=user)
            CoachTask.objects.create(user=user, kind='schedule', title='x', prompt='x', time='09:00', next_run_at=timezone.now() - timedelta(minutes=1))
        with patch('tracker.assist.client.provider_post') as post:
            self.assertEqual(schedule.run_due(conditions=False), 0)
        post.assert_not_called()
        self.assertTrue(CoachTask.objects.filter(user=demo, next_run_at__lte=timezone.now()).exists())

    def test_a_title_made_from_the_prompt_ends_at_a_word(self):
        task = schedule.save(self.user, {'kind': 'schedule', 'prompt': 'Geçen haftanın kalori, protein ve karbonhidrat ortalamasını '
                                                                         'hedeflerimle karşılaştır ve kısa bir öneri ver'})
        self.assertEqual(task.title, 'Geçen haftanın kalori, protein ve karbonhidrat…')
        self.assertLessEqual(len(task.title), 60)

    def test_a_weekly_reports_numbers_are_not_taken_for_todays(self):
        from tracker.assist import checks, context as user_context
        self.eat(500, protein=30)
        for days in range(1, 8):
            self.eat(1800, day=self.today - timedelta(days=days), protein=90)
        context = user_context.build(self.user)
        for sentence in ('Geçen 7 günde günde ortalama 1.820 kcal ve 96 g protein aldın.',
                         'Bu hafta günde ortalama 96 g protein aldın.', 'Aylık özet: ortalama 1.900 kcal aldın.',
                         'Son 7 günün ortalaması 96 g protein.'):
            self.assertEqual(checks.coach_record(sentence, context)[1], sentence)
        # Today's total and the 14-day average are still checked.
        self.assertEqual(checks.coach_record('Bugün şu ana kadar 1.450 kcal aldın.', context)[1], 'Bugün şu ana kadar 500 kcal aldın.')
        average = context['last_14_days']['averages_of_logged_days']['protein']
        self.assertNotEqual(checks.coach_record('Son 14 günde ortalama 40 g protein aldın.', context)[1],
                            'Son 14 günde ortalama 40 g protein aldın.')
        self.assertGreater(average, 40)

    def test_schedules_follow_the_users_timezone_and_calendar(self):
        task = CoachTask(user=self.user, kind='schedule', frequency='monthly', month_day=28, time='07:00')
        after = at(self.today.replace(day=28), '07:00')
        nxt = schedule.next_run(task, after)
        self.assertEqual((nxt.day, nxt.strftime('%H:%M')), (28, '07:00'))
        self.assertGreater(nxt, after)
        Profile.objects.filter(user=self.user).update(timezone='America/New_York')
        task = CoachTask(user=self.user, kind='schedule', frequency='daily', time='09:00')
        nxt = schedule.next_run(task, timezone.now())
        self.assertEqual(nxt.astimezone(ZoneInfo('America/New_York')).strftime('%H:%M'), '09:00')

    def test_a_tasks_message_joins_the_reply_before_it_in_the_coachs_history(self):
        ChatMessage.objects.create(user=self.user, role='user', content='Merhaba')
        ChatMessage.objects.create(user=self.user, role='assistant', content='Merhaba, bugün neye odaklanalım?')
        ChatMessage.objects.create(user=self.user, role='assistant', content='Akşam özeti: 1450 kcal.', seen=False)
        session = ai_tasks.session_messages(self.user, timezone.now() - timedelta(hours=1))
        turns = ai_tasks.history_turns(session)
        self.assertEqual([turn['role'] for turn in turns], ['user', 'assistant'])
        self.assertIn('Akşam özeti', turns[-1]['content'])
