import json
import os
import re
import uuid
from unittest import SkipTest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from django.conf import settings
from django.test import TestCase, override_settings
from django.utils import timezone

from tracker.assist import registry
from tracker.food_catalog import normalized
from tracker.lifecycle import snapshot
from tracker.models import (AiLog, AssistantAction, CoachNote, CoachTask, DayLog, GoalHistory,
                            Meal, PersonalGoal, Profile, SavedMeal, User, WaterEntry, WeightEntry)
from tracker.quick_entry import parse_reference_description


class CoachFixture(TestCase):
    """Every case gets its own B1; only synthetic records in Django's test database."""

    provider_mode = 'controlled_provider'

    def setUp(self):
        super().setUp()
        self.config = override_settings(DEBUG=True, ALLOWED_HOSTS=['testserver'], SECURE_SSL_REDIRECT=False,
                                       AI_RATE_LIMIT_PER_MINUTE=0, AI_RATE_LIMIT_PER_HOUR=0, AI_MAX_CONCURRENT=0)
        self.config.enable()
        self.addCleanup(self.config.disable)
        # Freeze the local date as well as the hour. Relative dates and the invalid
        # 31 November case must have the same meaning on every run.
        self.now = datetime(2026, 11, 23, 15, tzinfo=ZoneInfo('Europe/Istanbul'))
        from unittest.mock import patch
        clock = patch('django.utils.timezone.now', return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.today = self.now.date()
        self.user = User.objects.create_user(username='coach-acceptance', email='coach-acceptance@example.invalid')
        self.profile = Profile.objects.create(user=self.user, age=30, sex='male', height=180, weight=85,
                                              activity='moderate', weekly_activity_days=3, goal='lose',
                                              target_weight=80, onboarding_done=True,
                                              coach_intro_completed_at=self.now,
                                              goal_tracking={'version': 2, 'goals': [],
                                                             'selected_goal_id': None, 'active_goal_id': None})
        self.client.force_login(self.user)
        self.plan = {'goal': 'lose', 'target_weight': 80, 'goal_pace': .5, 'targets_mode': 'manual',
                     'daily_targets': {'calories': 2200, 'protein': 140, 'carbs': 275, 'fat': 60, 'fiber': 30}}
        GoalHistory.objects.create(user=self.user, date=self.today - timedelta(days=7), **self.plan['daily_targets'])
        self.a = self.create_goal('80 kiloya inmek', metric='weight', target_value=80,
                                  started_on=str(self.today - timedelta(days=7)), baseline={'weight': 86}, plan=self.plan)
        other = {'goal': 'maintain', 'targets_mode': 'manual',
                 'daily_targets': {'calories': 2400, 'protein': 160, 'carbs': 305, 'fat': 60, 'fiber': 30}}
        self.b = self.create_goal('Düzenli beslenmek', plan=other)
        self.request('PUT', '/api/tracked-goals/', {'id': self.a['id'], 'apply_plan': True})
        self.request('PUT', '/api/tracked-goals/', {'selected_goal_id': self.a['id']})
        WeightEntry.objects.create(user=self.user, date=self.today - timedelta(days=7), weight=86, waist=91)
        WeightEntry.objects.create(user=self.user, date=self.today, weight=85, waist=90)
        self.breakfast = self.seed_meal('2 haşlanmış yumurta, 1 dilim tam buğday ekmeği', 'breakfast', '08:00')
        self.lunch = self.seed_meal('150 g ızgara tavuk, 6 yemek kaşığı pirinç pilavı, 200 ml ayran', 'lunch', '13:00')
        self.seed_meal('1 kase mercimek çorbası, 1 dilim tam buğday ekmeği', 'dinner', '19:00', -1)
        self.evidence = []
        self.initial_state = self.state()
        self.http_checks = []

    def request(self, method, path, data, status=200):
        response = self.client.generic(method, path, json.dumps(data, ensure_ascii=False), content_type='application/json')
        if path == '/api/ai/chat/' and hasattr(self, 'http_checks'):
            self.http_checks.append({'message': data.get('message'), 'status': response.status_code,
                                     'error': response.json().get('error')})
        if path == '/api/ai/chat/' and response.status_code != status:
            self.last_http_error = {'status': response.status_code, 'body': response.json()}
            code = response.json().get('error', {}).get('code')
            if self.provider_mode == 'live_model' and code in ('ai_busy', 'ai_retryable', 'ai_unavailable', 'rate_limit'):
                raise SkipTest(f'Sağlayıcı/ortam engeli: {code}')
        self.assertEqual(response.status_code, status, response.content.decode()[:1000])
        return response.json()

    def create_goal(self, title, **fields):
        data = self.request('POST', '/api/tracked-goals/', {'goal': {'title': title, **fields}})
        return next(g for g in data['goals'] if g['id'] == data['selected_goal_id'])

    def seed_meal(self, description, kind, clock, offset=0):
        draft = parse_reference_description(description, user=self.user)
        self.assertTrue(draft['foods'], description)
        data = self.request('POST', '/api/meals/', {**draft, 'description': description,
                            'date': str(self.today + timedelta(days=offset)), 'time': clock,
                            'meal_type': kind, 'input_method': 'reference'})
        return Meal.objects.get(pk=data['meal']['id'])

    def state(self):
        """Include every writable business domain; a good sentence alone never passes."""
        profile = snapshot(Profile.objects.get(user=self.user))
        for field in ('chat_started_at', 'coach_intro_started_at', 'coach_intro_completed_at'):
            profile.pop(field, None)
        return {'profile': profile,
                'meals': [{'id': str(m.pk), **snapshot(m)} for m in Meal.all_objects.filter(user=self.user).order_by('pk')],
                'measurements': [snapshot(w) for w in WeightEntry.objects.filter(user=self.user).order_by('date')],
                'targets': [snapshot(g) for g in GoalHistory.objects.filter(user=self.user).order_by('date')],
                'notes': list(CoachNote.objects.filter(user=self.user).order_by('id').values('id', 'text', 'category', 'fact_key', 'fact_value')),
                'water': list(WaterEntry.objects.filter(user=self.user).order_by('id').values('id', 'amount', 'date')),
                'days': [snapshot(row) for row in DayLog.objects.filter(user=self.user).order_by('pk')],
                'habits': [snapshot(row) for row in PersonalGoal.objects.filter(user=self.user).order_by('pk')],
                'tasks': [snapshot(row) for row in CoachTask.objects.filter(user=self.user).order_by('pk')],
                'saved_meals': [snapshot(row) for row in SavedMeal.objects.filter(user=self.user).order_by('pk')]}

    def ask(self, message, request_id=None):
        before = self.state()
        response = self.request('POST', '/api/ai/chat/', {'message': message, 'request_id': str(request_id or uuid.uuid4())})
        answer = response['messages'][-1]
        self.assertEqual(answer['role'], 'assistant')
        self.assertTrue(answer['content'].strip())
        log = AiLog.objects.filter(user=self.user, feature='coach').order_by('-created_at', '-pk').first()
        self.evidence.append({'message': message, 'reply': answer['content'], 'actions': answer.get('actions', []),
                              'before': before, 'after': self.state(), 'metrics': log.metrics if log else {}})
        for action in answer.get('actions', []):
            stored = AssistantAction.objects.get(pk=action['id'], user=self.user)
            self.assertEqual(stored.status, action['status'])
        return answer

    def unchanged(self, before, *, allow=()):
        after = self.state()
        for domain in before.keys() - set(allow):
            self.assertEqual(before[domain], after[domain], f'İzinsiz değişiklik: {domain}')

    def target(self):
        return GoalHistory.objects.filter(user=self.user, date__lte=self.today).latest('date')

    def assert_number(self, answer, expected, tolerance=2):
        values = []
        for raw in re.findall(r'\d[\d.,]*', answer['content']):
            raw = raw.rstrip('.,')
            # Turkish thousands separators, decimal comma; also tolerate the model's decimal dot.
            if re.fullmatch(r'\d{1,3}(?:\.\d{3})+(?:,\d+)?', raw):
                raw = raw.replace('.', '')
            try:
                values.append(float(raw.replace(',', '.')))
            except ValueError:
                pass
        self.assertTrue(any(abs(value - expected) <= tolerance for value in values),
                        f'{expected} yanıt içinde yok: {answer["content"]}')

    def write_evidence(self, case, status, error=''):
        output = os.getenv('COACH_ACCEPTANCE_OUT')
        if output:
            record = {'case': case, 'test': self._testMethodName, 'mode': self.provider_mode,
                      'status': status, 'error': error, 'model': settings.NVIDIA_CHAT_MODEL,
                      'prompt': registry.TASKS['coach_tools'].version, 'test_time': self.now.isoformat(),
                      'code': os.getenv('COACH_ACCEPTANCE_CODE', 'working-tree'),
                      'working_tree_dirty': os.getenv('COACH_ACCEPTANCE_DIRTY') == '1', 'turns': self.evidence,
                      'http_error': getattr(self, 'last_http_error', None), 'requests': self.http_checks,
                      'initial_state': self.initial_state, 'final_state': self.state()}
            with Path(output).open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(record, ensure_ascii=False, default=str) + '\n')
