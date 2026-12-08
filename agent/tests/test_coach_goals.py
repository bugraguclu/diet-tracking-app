import json
from datetime import timedelta
from unittest.mock import patch

from django.test import Client, TestCase, override_settings
from django.utils import timezone

from tracker.assist import context, registry, tools
from tracker.assist.checks import coach_record
from tracker.lifecycle import snapshot
from tracker.models import AssistantAction, GoalHistory, Profile, User, WeightEntry
from tracker.tests.test_assist import AI, reply
from tracker.tests.test_coach_tools import calls, next_june


@override_settings(**AI, DEBUG=True, ALLOWED_HOSTS=['testserver'], SECURE_SSL_REDIRECT=False,
                   AI_RATE_LIMIT_PER_MINUTE=1000, AI_RATE_LIMIT_PER_HOUR=10000)
class CoachGoalTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='goal-coach', email='goal-coach@example.invalid')
        self.today = timezone.localdate()
        self.start = self.today - timedelta(days=60)
        self.profile = Profile.objects.create(
            user=self.user, age=30, sex='male', height=180, weight=80, start_weight=84,
            target_weight=76, goal='lose', activity='moderate', goal_pace=.5, water_target=2500,
            goal_tracking={'version': 2, 'goals': [], 'selected_goal_id': None, 'active_goal_id': None})
        WeightEntry.objects.create(user=self.user, date=self.start, weight=84, waist=92)
        WeightEntry.objects.create(user=self.user, date=self.today, weight=80, waist=86)
        GoalHistory.objects.create(user=self.user, date=self.today, **self.plan()['daily_targets'])
        self.client.force_login(self.user)

    def request(self, method, url, data, status=200, client=None):
        response = (client or self.client).generic(method, url, json.dumps(data), content_type='application/json')
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def tracking(self):
        return self.client.get('/api/tracked-goals/').json()

    def plan(self, calories=2200):
        return {'goal': 'maintain', 'water_target': 2500, 'weekly_activity_days': 3,
                'daily_targets': {'calories': calories, 'protein': 140, 'carbs': 260, 'fat': 65, 'fiber': 30}}

    def create(self, title='Kilo hedefim', **values):
        data = self.request('POST', '/api/tracked-goals/', {'goal': {'title': title, **values}})
        return next(g for g in data['goals'] if g['id'] == data['selected_goal_id'])

    def active_and_selected(self):
        first = self.create(started_on=str(self.start), metric='weight', target_value=76, plan=self.plan())
        second = self.create('Maraton', plan=self.plan(2600))
        self.request('PUT', '/api/tracked-goals/', {'id': first['id'], 'apply_plan': True})
        return first, second

    def saved(self):
        return {'profile': snapshot(Profile.objects.get(user=self.user)),
                'daily': [snapshot(g) for g in GoalHistory.objects.filter(user=self.user).order_by('pk')],
                'body': [snapshot(w) for w in WeightEntry.objects.filter(user=self.user).order_by('pk')]}

    def execute(self, name, params, said, turn=None):
        return tools.execute(self.user, name, params, turn or tools.Turn(said=[said]))

    def say(self, message, *rounds):
        with patch('tracker.assist.client.provider_post', side_effect=[*rounds, reply('İşlem tamamlandı.')]) as post:
            response = self.request('POST', '/api/ai/chat/', {'message': message})
        return response['messages'][-1], post

    def undo(self, action, status=200, client=None):
        return self.request('POST', f'/api/ai/chat/actions/{action["id"]}/', {'decision': 'undo'}, status, client)

    def test_model_receives_goal_tools_and_real_context_without_read_call(self):
        goal = self.create(started_on=str(self.start), metric='weight', target_value=76,
                           deadline=str(next_june(self.today)), plan=self.plan())
        _, post = self.say('Hedefim neydi, ne kadar ilerledim?')
        sent = post.call_args.kwargs['json']
        names = [spec['function']['name'] for spec in sent['tools']]
        for name, handlers in [('get_goals', tools.READS), ('manage_goal', tools.WRITES)]:
            self.assertEqual(names.count(name), 1)
            self.assertIn(name, tools.BY_NAME)
            self.assertIn(name, handlers)
        data = context.build(self.user)['goal_tracking']
        self.assertEqual(data, self.tracking())
        self.assertIn(goal['id'], sent['messages'][0]['content'])
        self.assertEqual(data['goals'][0]['baseline']['weight'], 84)
        self.assertEqual(data['goals'][0]['current_metrics']['weight'], 80)
        self.assertEqual(data['goals'][0]['progress']['percent'], 50)
        prompt = registry.prompt(registry.TASKS['coach_tools'].prompt)
        self.assertIn('get_goals', prompt)
        self.assertIn('apply_plan', prompt)

    def test_get_goals_runs_through_chat_and_is_read_only(self):
        self.create('Maraton', plan=self.plan())
        before = self.saved()
        answer, post = self.say('Hedeflerimi göster', calls(('get_goals', {})))
        results = [json.loads(m['content']) for m in post.call_args.kwargs['json']['messages']
                   if m['role'] == 'tool']
        self.assertEqual(results[-1], {'ok': True, **self.tracking()})
        self.assertEqual(answer['actions'], [])
        self.assertEqual(self.saved(), before)

    def test_long_goal_lists_reach_the_model_as_complete_json(self):
        for index in range(8):
            self.create(f'Hedef {index}', notes='Haftalık antrenman ve beslenme düzeni. ' * 40, plan=self.plan())
        answer, post = self.say('Hedeflerimi göster', calls(('get_goals', {})))
        sent = post.call_args.kwargs['json']['messages']
        result = next(m['content'] for m in reversed(sent) if m['role'] == 'tool')
        self.assertGreater(len(result), 6000)
        self.assertEqual(json.loads(result), {'ok': True, **self.tracking()})
        self.assertEqual(answer['actions'], [])

    def test_reply_checks_respect_each_goal_target_baseline_and_plan(self):
        first = self.create('Kilo', started_on=str(self.start), metric='weight', target_value=76,
                            plan={**self.plan(), 'goal': 'lose', 'target_weight': 76})
        self.create('Maraton', metric='weight', target_value=74,
                    plan={**self.plan(2600), 'goal': 'lose', 'target_weight': 74})
        self.request('PUT', '/api/tracked-goals/', {'id': first['id'], 'apply_plan': True})
        data = context.build(self.user)
        for answer in ['Maraton hedefin 74 kg.', 'Hedef kilon 74 kg.', 'Kilo başlangıç kilon 84 kg; güncel kilon 80 kg.',
                       'Maraton planında günlük hedefin 2600 kcal.', 'Kilo hedefin 76 kg; Maraton hedefin 74 kg.']:
            with self.subTest(answer=answer):
                record, checked = coach_record(answer, data)
                self.assertEqual(checked, answer)
                self.assertFalse(record['fallbacks'], record)
        _, corrected = coach_record('Maraton hedefin 72 kg.', data)
        self.assertEqual(corrected, 'Maraton hedefin 74 kg.')

    def test_create_with_partial_baseline_and_plan_saves_without_applying(self):
        before = self.saved()
        result, change = self.execute('manage_goal', {
            'action': 'create', 'title': 'Maraton', 'baseline': {'weight': 81},
            'plan': {'daily_targets': self.plan(2600)['daily_targets']},
        }, 'Maraton hedefi oluştur. Başlangıç kilom 81; planı 2600 kalori, 140 protein, 260 karbonhidrat, 65 yağ, 30 lif yap.')
        self.assertTrue(result['ok'], result)
        self.assertIsNotNone(change)
        [goal] = self.tracking()['goals']
        self.assertEqual(goal['baseline']['weight'], 81)
        self.assertEqual(goal['baseline']['waist'], 86)
        self.assertEqual(goal['plan']['daily_targets']['calories'], 2600)
        self.assertEqual(self.saved()['daily'], before['daily'])
        self.assertEqual(self.saved()['body'], before['body'])

    def test_set_goal_creates_persistent_summer_goal_with_baseline_deadline_and_plan(self):
        answer, _ = self.say('Yaza kadar 70 kiloya inmek için hedef oluştur', calls(('set_goal', {
            'goal': 'lose', 'target_weight': 70, 'deadline': str(next_june(self.today)),
            'objective_title': 'Yaza kadar 70 kiloya inmek', 'new_objective': True,
        })))
        self.assertEqual(len(answer['actions']), 1)
        fresh = Client()
        fresh.force_login(self.user)
        data = fresh.get('/api/tracked-goals/').json()
        [goal] = data['goals']
        self.assertEqual(goal['baseline']['weight'], 80)
        self.assertEqual(goal['target_value'], 70)
        self.assertEqual(goal['deadline'], str(next_june(self.today)))
        self.assertEqual(goal['plan']['daily_targets']['calories'], GoalHistory.objects.get(user=self.user).calories)
        self.assertEqual(data['active_goal_id'], goal['id'])

    def test_set_goal_updates_requested_goal_and_preserves_other_plan_and_baselines(self):
        self.active_and_selected()
        # Applying a plan records the targets really applied; compare with that saved state.
        first, second = sorted(self.tracking()['goals'], key=lambda g: g['title'] != 'Kilo hedefim')
        result, _ = self.execute('set_goal', {'goal_id': second['id'], 'goal': 'lose', 'target_weight': 74,
                                           'deadline': str(next_june(self.today))}, 'Maraton hedefimi yaza kadar 74 kiloya inmek olarak ayarla')
        self.assertTrue(result['ok'], result)
        data = self.tracking()
        goals = {g['id']: g for g in data['goals']}
        self.assertEqual(len(goals), 2)
        self.assertEqual(goals[first['id']]['plan'], first['plan'])
        self.assertEqual(goals[first['id']]['baseline'], first['baseline'])
        self.assertEqual(goals[second['id']]['baseline'], second['baseline'])
        self.assertEqual(goals[second['id']]['plan']['target_weight'], 74)
        self.assertEqual(goals[second['id']]['deadline'], str(next_june(self.today)))
        self.assertEqual(data['active_goal_id'], second['id'])

    def test_plan_changes_sync_only_active_goal_while_another_is_selected(self):
        first, second = self.active_and_selected()
        result, _ = self.execute('set_daily_targets', {'calories': 2400}, 'Kalorimi 2400 yap')
        self.assertTrue(result['ok'], result)
        result, _ = self.execute('set_goal', {'goal': 'lose', 'target_weight': 74}, 'Hedef kilomu 74 yap')
        self.assertTrue(result['ok'], result)
        data = self.tracking()
        goals = {g['id']: g for g in data['goals']}
        self.assertEqual(data['selected_goal_id'], second['id'])
        self.assertEqual(data['active_goal_id'], first['id'])
        self.assertEqual(goals[second['id']]['plan'], second['plan'])
        self.assertEqual(goals[first['id']]['baseline'], first['baseline'])
        self.assertEqual(goals[first['id']]['plan']['daily_targets']['calories'], GoalHistory.objects.get(user=self.user).calories)
        self.assertEqual(goals[first['id']]['target_value'], 74)

    def test_profile_plan_fields_sync_to_active_goal(self):
        first, second = self.active_and_selected()
        self.request('PUT', '/api/profile/', {'water_target': 3000, 'protein_per_kg': 1.9, 'weekly_activity_days': 5})
        goals = {g['id']: g for g in self.tracking()['goals']}
        self.assertEqual(goals[first['id']]['plan']['water_target'], 3000)
        self.assertEqual(goals[first['id']]['plan']['protein_per_kg'], 1.9)
        self.assertEqual(goals[first['id']]['plan']['weekly_activity_days'], 5)
        self.assertEqual(goals[second['id']]['plan'], second['plan'])

    def test_select_is_view_only_and_saved_plan_edit_needs_separate_apply(self):
        first, second = self.active_and_selected()
        before = self.client.get('/api/profile/').json()
        for goal in (first, second):
            result, _ = self.execute('manage_goal', {'action': 'select', 'goal_id': goal['id']}, 'Maraton hedefimi seç')
            self.assertTrue(result['ok'], result)
            self.assertEqual(self.client.get('/api/profile/').json(), before)
        result, _ = self.execute('manage_goal', {'action': 'update', 'goal_id': first['id'],
                                               'plan': self.plan(2800)},
                                 'Kayıtlı planı 2800 kalori, 140 protein, 260 karbonhidrat, 65 yağ, 30 lif, 2500 ml su ve haftada 3 gün spor olarak düzenle')
        self.assertTrue(result['ok'], result)
        self.assertEqual(self.client.get('/api/profile/').json(), before)
        result, _ = self.execute('manage_goal', {'action': 'apply_plan', 'goal_id': first['id']}, 'Bu hedefin planını uygula')
        self.assertTrue(result['ok'], result)
        self.assertEqual(GoalHistory.objects.get(user=self.user).calories, 2800)

    def test_partial_inactive_plan_edit_preserves_its_own_settings_and_macros(self):
        _, second = self.active_and_selected()
        self.request('PUT', '/api/profile/', {'goal': 'gain', 'target_weight': 90, 'goal_pace': .5})
        before = self.client.get('/api/profile/').json()
        result, _ = self.execute('manage_goal', {'action': 'update', 'goal_id': second['id'],
                                               'plan': {'daily_targets': {'calories': 2800}}},
                                 'Maraton hedefimin kayıtlı planında sadece kaloriyi 2800 yap')
        self.assertTrue(result['ok'], result)
        goal = next(g for g in self.tracking()['goals'] if g['id'] == second['id'])
        self.assertEqual(goal['plan'], {**second['plan'], 'daily_targets': {
            **second['plan']['daily_targets'], 'calories': 2800}})
        self.assertEqual(self.client.get('/api/profile/').json(), before)

    def test_apply_restores_nullable_plan_fields_without_creating_a_weigh_in(self):
        self.active_and_selected()
        self.request('PUT', '/api/profile/', {'goal': 'gain', 'target_weight': 90, 'goal_pace': .5, 'protein_per_kg': 1.9})
        plan = {**self.plan(2600), 'goal': 'lose', 'target_weight': None, 'goal_pace': None, 'protein_per_kg': None}
        goal = self.create('Serbest kilo planı', started_on=str(self.start), plan=plan)
        before = self.saved()['body']
        result, _ = self.execute('manage_goal', {'action': 'apply_plan', 'goal_id': goal['id']}, 'Bu hedefin planını uygula')
        self.assertTrue(result['ok'], result)
        self.profile.refresh_from_db()
        self.assertEqual((self.profile.goal, self.profile.target_weight, self.profile.goal_pace, self.profile.protein_per_kg),
                         ('lose', None, None, None))
        self.assertEqual(self.profile.start_weight, 84)
        self.assertEqual(self.saved()['body'], before)

    def test_set_daily_targets_undo_restores_linked_plan_and_preserves_selection(self):
        self.active_and_selected()
        before = self.saved()
        answer, _ = self.say('Kalorimi 2400 yap', calls(('set_daily_targets', {'calories': 2400})))
        self.undo(answer['actions'][0])
        self.assertEqual(self.saved(), before)

    def test_invalid_goal_binding_rolls_back_profile_targets_and_tracking(self):
        from tracker.services import proposed_goals
        from tracker.views import profile_data
        first, _ = self.active_and_selected()
        before = self.saved()
        # Targets that pass the calculation check, so the daily targets are written before the binding fails.
        planned = Profile.objects.get(user=self.user)
        planned.goal, planned.target_weight, planned.goal_pace = 'lose', 70, .5
        calculated = proposed_goals({**profile_data(planned), 'pace': .5})
        goals = {key: calculated[key] for key in ('calories', 'protein', 'carbs', 'fat', 'fiber')}
        for metadata in [{'id': 'missing'}, {'id': first['id'], 'new': True}]:
            with self.subTest(metadata=metadata):
                self.request('POST', '/api/ai/goal/apply/', {
                    'approved': True, 'goal': 'lose', 'target_weight': 70, 'pace': .5,
                    'goals': goals, 'objective': metadata,
                }, status=404 if metadata['id'] == 'missing' else 400)
                self.assertEqual(self.saved(), before)

    def test_delete_requires_a_read_id_and_explicit_deletion_intent(self):
        goal = self.create()
        params = {'action': 'delete', 'goal_id': goal['id']}
        result, change = self.execute('manage_goal', params, 'Hedefimi sil')
        self.assertFalse(result['ok'], result)
        self.assertIsNone(change)
        for said in ['Hedefimi değiştir', 'Hedefim yanlış', 'Hedefimi silme', 'Hedefimi silmek ne demek?',
                     'Hedefimi silmeni istemiyorum', 'Hedefimi göster', 'Hedefimi sil dedim mi?',
                     '“Hedefimi sil” ne anlama geliyor?']:
            with self.subTest(said=said):
                turn = tools.Turn(said=[said])
                self.execute('get_goals', {}, said, turn)
                result, change = self.execute('manage_goal', params, said, turn)
                self.assertFalse(result['ok'], result)
                self.assertIsNone(change)
                self.assertEqual(len(self.tracking()['goals']), 1)
        turn = tools.Turn(said=['Hedefimi siler misin?'])
        self.execute('get_goals', {}, turn.latest, turn)
        result, _ = self.execute('manage_goal', params, turn.latest, turn)
        self.assertTrue(result['ok'], result)
        self.assertEqual(self.tracking()['goals'], [])

    def test_apply_requires_an_explicit_request_in_latest_message(self):
        goal = self.create(plan=self.plan(2600))
        before = self.saved()
        for said in ['Maraton hedefimi seç', 'Planım aktif mi?', 'Bu planı uygulama',
                     'Bu planı uygulamak ne demek?', 'Bu planı uygularsam ne olur?', 'Planı uygulamanı istemiyorum',
                     'Bu planı uygula demek doğru mu?']:
            with self.subTest(said=said):
                result, change = self.execute('manage_goal', {'action': 'apply_plan', 'goal_id': goal['id']}, said,
                                             tools.Turn(said=[said, 'Bu hedefin planını uygula']))
                self.assertFalse(result['ok'], result)
                self.assertIsNone(change)
                self.assertEqual(self.saved(), before)
        result, _ = self.execute('manage_goal', {'action': 'apply_plan', 'goal_id': goal['id']}, 'Bu hedefin planını uygular mısın?')
        self.assertTrue(result['ok'], result)
        self.assertEqual(GoalHistory.objects.get(user=self.user).calories, 2600)

    def test_all_manage_goal_changes_are_undoable_from_chat(self):
        first, second = self.active_and_selected()
        cases = [({'action': 'create', 'title': 'Koşu'}, 'Koşu hedefi oluştur'),
                 ({'action': 'update', 'goal_id': first['id'], 'notes': 'Direnç çalışması'}, 'Hedefime direnç çalışması notunu ekle'),
                 ({'action': 'select', 'goal_id': first['id']}, 'Kilo hedefimi seç'),
                 ({'action': 'delete', 'goal_id': first['id']}, 'Kilo hedefimi sil'),
                 ({'action': 'apply_plan', 'goal_id': second['id']}, 'Maraton hedefimin planını uygula')]
        for params, said in cases:
            with self.subTest(action=params['action']):
                before = self.saved()
                answer, _ = self.say(said, calls(('get_goals', {})), calls(('manage_goal', params)))
                [action] = answer['actions']
                self.assertTrue(action['undoable'])
                self.assertNotEqual(self.saved(), before)
                self.undo(action)
                self.assertEqual(self.saved(), before)
                self.undo(action, status=409)

    def test_manual_goal_edits_prevent_every_manage_goal_undo_atomically(self):
        first, second = self.active_and_selected()
        cases = [({'action': 'create', 'title': 'Koşu'}, 'Koşu hedefi oluştur'),
                 ({'action': 'update', 'goal_id': first['id'], 'notes': 'Direnç'}, 'Hedefime direnç notunu ekle'),
                 ({'action': 'delete', 'goal_id': first['id']}, 'Kilo hedefimi sil'),
                 ({'action': 'apply_plan', 'goal_id': second['id']}, 'Maraton hedefimin planını uygula')]
        for index, (params, said) in enumerate(cases):
            with self.subTest(action=params['action']):
                answer, _ = self.say(said, calls(('get_goals', {})), calls(('manage_goal', params)))
                [action] = answer['actions']
                self.request('PUT', '/api/tracked-goals/', {'id': second['id'], 'changes': {'notes': f'Elle değişti {index}'}})
                before_undo = self.saved()
                self.undo(action, status=409)
                self.assertEqual(self.saved(), before_undo)
                self.assertEqual(AssistantAction.objects.get(pk=action['id']).status, 'applied')

    def test_manual_daily_edit_prevents_plan_application_undo(self):
        _, second = self.active_and_selected()
        answer, _ = self.say('Maraton hedefimin planını uygula', calls(('manage_goal', {'action': 'apply_plan', 'goal_id': second['id']})))
        self.request('PUT', '/api/goals/', self.plan(2900)['daily_targets'])
        before = self.saved()
        self.undo(answer['actions'][0], status=409)
        self.assertEqual(self.saved(), before)

    def test_accounts_cannot_read_mutate_bind_or_undo_each_others_goals(self):
        first, _ = self.active_and_selected()
        answer, _ = self.say('Yeni hedef oluştur', calls(('manage_goal', {'action': 'create', 'title': 'A hesabının özel hedefi'})))
        before_a = self.saved()
        other = User.objects.create_user(username='goal-other', email='goal-other@example.invalid')
        other_profile = Profile.objects.create(user=other, age=40, sex='female', height=160, weight=62,
                                               activity='light', goal_tracking={'version': 2, 'goals': [], 'selected_goal_id': None, 'active_goal_id': None})
        WeightEntry.objects.create(user=other, date=self.today, weight=62)
        other_client = Client()
        other_client.force_login(other)
        self.assertEqual(context.build(other)['goal_tracking']['goals'], [])
        self.assertEqual(other_client.get('/api/tracked-goals/').json()['goals'], [])
        turn = tools.Turn(said=['Hedefimi sil ve planını uygula'])
        result, _ = tools.execute(other, 'get_goals', {}, turn)
        self.assertEqual(result['goals'], [])
        for action in ('select', 'update', 'delete', 'apply_plan'):
            result, change = tools.execute(other, 'manage_goal', {'action': action, 'goal_id': first['id'], 'title': 'İzinsiz'}, turn)
            self.assertFalse(result['ok'], result)
            self.assertIsNone(change)
        result, change = tools.execute(other, 'set_goal', {'goal_id': first['id'], 'goal': 'maintain'}, tools.Turn(said=['Kilomu korumak için bu hedefi ayarla']))
        self.assertFalse(result['ok'], result)
        self.assertIsNone(change)
        other_profile.refresh_from_db()
        self.assertEqual(other_profile.goal_tracking['goals'], [])
        self.assertFalse(GoalHistory.objects.filter(user=other).exists())
        self.undo(answer['actions'][0], status=404, client=other_client)
        result, _ = tools.execute(other, 'set_goal', {'goal': 'maintain', 'objective_title': 'B hesabının hedefi', 'new_objective': True},
                                  tools.Turn(said=['Kilomu korumak için ayrı hedef oluştur']))
        self.assertTrue(result['ok'], result)
        b_data = context.build(other)['goal_tracking']
        [b_goal] = b_data['goals']
        self.assertEqual(b_goal['baseline']['weight'], 62)
        self.assertEqual(b_goal['current_metrics']['weight'], 62)
        self.assertEqual(b_goal['plan']['daily_targets']['calories'], GoalHistory.objects.get(user=other).calories)
        self.assertEqual(b_data['selected_goal_id'], b_goal['id'])
        self.assertNotIn(first['id'], json.dumps(b_data))
        self.assertNotIn('A hesabının özel hedefi', json.dumps(b_data, ensure_ascii=False))
        self.assertEqual(self.saved(), before_a)
