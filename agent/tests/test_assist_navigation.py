from datetime import timedelta
from urllib.parse import parse_qs, urlsplit
from django.test import SimpleTestCase
from django.utils import timezone
from tracker.assist import registry, tools


class AssistantNavigationTests(SimpleTestCase):
    def link(self, **params):
        turn = tools.Turn(said=['Kilo değişimimi göster.'])
        result, change = tools.execute(None, 'get_app_link', params, turn)
        self.assertIsNone(change)
        self.assertEqual(turn.writes, 0)
        self.assertEqual(turn.actions, [])
        return result

    def test_measurement_link_uses_the_requested_metric_and_dates_without_changing_records(self):
        result = self.link(page='progress', section='measurements', metric='weight',
                           start='2025-10-01', end='2025-10-14')
        self.assertTrue(result['ok'])
        self.assertEqual(result['label'], 'Kilo grafiğini aç')
        route = urlsplit(result['url']).fragment
        self.assertEqual(parse_qs(route.split('?')[1]), {
            'section': ['measurements'], 'view': ['weight'], 'metric': ['weight'],
            'start': ['2025-10-01'], 'end': ['2025-10-14'],
        })

    def test_nutrition_section_selects_the_nutrition_tab_and_defaults_end_to_today(self):
        result = self.link(page='progress', section='nutrition-chart', metric='protein', start='2025-10-01')
        self.assertTrue(result['ok'])
        self.assertIn('view=nutrition', result['url'])
        self.assertIn(f'end={timezone.localdate()}', result['url'])
        self.assertEqual(result['label'], 'Protein grafiğini aç')

    def test_invalid_sections_metrics_and_dates_are_refused(self):
        for params in [
            {'page': 'progress', 'section': 'profile'},
            {'page': 'progress', 'section': 'measurements', 'metric': 'protein'},
            {'page': 'progress', 'section': 'nutrition-chart', 'metric': 'weight'},
            {'page': 'progress', 'start': '2025-02-29'},
            {'page': 'progress', 'start': '2025-10-14', 'end': '2025-10-01'},
            {'page': 'progress', 'start': '2025-10-01', 'end': str(timezone.localdate() + timedelta(days=1))},
            {'page': 'settings', 'start': '2025-10-01'},
            {'page': 'progress', 'end': '2025-10-01'},
            {'page': 'progress', 'date': '2025-10-01'},
            {'page': 'https://other.example/'},
        ]:
            with self.subTest(params=params):
                self.assertFalse(self.link(**params)['ok'])

    def test_day_and_settings_links_and_the_active_prompt(self):
        self.assertEqual(self.link(page='today', date='2025-10-01')['url'], '#/today?date=2025-10-01')
        self.assertEqual(self.link(page='settings', section='daily-goals')['url'], '#/settings?section=daily-goals')
        self.assertIn('get_app_link', registry.prompt(registry.TASKS['coach_tools'].prompt))

    def test_legacy_goal_page_opens_the_settings_goal_card(self):
        self.assertEqual(self.link(page='boost')['url'], '#/settings?section=goal')
