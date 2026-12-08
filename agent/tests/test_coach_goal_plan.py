from datetime import date
from django.test import TestCase, override_settings
from tracker.goal_plan import pace_for
from tracker.goal_tracking import data_for
from tracker.models import GoalHistory, Profile
from tracker.tests.test_assist import AI, reply
from tracker.tests import test_coach_tools
from tracker.tests.test_coach_tools import calls


def new_year(today):
    return date(today.year + 1, 1, 1)


@override_settings(**AI, AI_RATE_LIMIT_PER_MINUTE=1000, AI_RATE_LIMIT_PER_HOUR=10000)
class CoachGoalPlanTests(TestCase):
    """The coach's side of goals: the recommendation, a date that sets the pace, and daily targets in settings."""
    harness = test_coach_tools.CoachToolTests
    setUp, say, results, complete_profile = harness.setUp, harness.say, harness.results, harness.complete_profile

    def test_the_coach_reads_the_recommended_goal_without_saving_it(self):
        self.complete_profile(weight=92)
        _, post = self.say('Bana uygun hedef ne?', calls(('recommend_goal', {})), reply('Önerim 85 kilo.'))
        [result] = self.results(post)
        self.assertTrue(result['ok'] and result['available'], result)
        self.assertEqual(result['goal'], 'lose')
        self.assertNotIn('diet_pattern', result)
        self.assertNotIn('meal_pattern', result)
        self.assertTrue(result['reasons'][0].startswith('VKİ'))
        self.assertIsNotNone(result['daily_targets'])
        self.assertFalse(GoalHistory.objects.filter(user=self.user).exists())
        Profile.objects.filter(user=self.user).update(height=None)
        _, post = self.say('Bana uygun hedef ne?', calls(('recommend_goal', {})), reply('Boyunu yazar mısın?'))
        [missing] = self.results(post)
        self.assertFalse(missing['available'])
        self.assertIn('boy', missing['reason'])

    def test_a_date_sets_the_weekly_pace_and_becomes_the_goals_date(self):
        self.complete_profile()
        deadline = new_year(self.today)
        answer, post = self.say('Yılbaşına kadar 80 kiloya inmek istiyorum',
                                calls(('set_goal', {'goal': 'lose', 'target_weight': 80, 'deadline': str(deadline)})), reply('Kurdum.'))
        [result] = self.results(post)
        self.assertTrue(result['ok'], result)
        weeks = (deadline - self.today).days / 7
        self.assertEqual(result['weekly_pace_kg'] if result['deadline_met'] else result['pace_needed_for_deadline'],
                         pace_for(4, weeks, 'lose') if result['deadline_met'] else round(4 / weeks, 2))
        active = next(g for g in data_for(self.user)['goals'] if g['is_active_plan'])
        self.assertEqual((active['deadline'], active['plan']['pace_mode']), (str(deadline), 'deadline'))
        self.assertEqual(answer['actions'][0]['status'], 'applied')
        self.assertNotIn('meals', result)

    def test_eating_patterns_are_not_exposed_as_coach_tools_or_goal_parameters(self):
        from tracker.assist.tools import SPECS, WRITES
        by_name = {spec['function']['name']: spec['function'] for spec in SPECS}
        self.assertNotIn('set_eating_pattern', by_name)
        self.assertNotIn('set_eating_pattern', WRITES)
        for field in ('diet_pattern', 'meal_pattern'):
            self.assertNotIn(field, by_name['set_goal']['parameters']['properties'])
            self.assertNotIn(field, by_name['manage_goal']['parameters']['properties']['plan']['properties'])
