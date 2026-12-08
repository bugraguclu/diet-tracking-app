"""Bugs found by the independent real-model acceptance run of 23 November."""
from django.test import TestCase
from django.utils import timezone
from tracker.assist import memory, tasks, tools
from tracker.models import AssistantAction, ChatMessage, CoachNote, Meal, Profile, User
from tracker.services import APIError


class AcceptanceRegressionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='acceptance-regression', email='acceptance-regression@example.invalid')
        Profile.objects.create(user=self.user)

    def test_ambiguous_breakfast_deletion_requires_a_real_user_choice(self):
        meals = [Meal.objects.create(user=self.user, date=timezone.localdate(), time=clock, meal_type='breakfast',
                                     title=title, calories=100)
                 for clock, title in [('08:00', 'Yumurta'), ('09:00', 'Muz')]]
        result, change = tools.execute(self.user, 'delete_meal', {'meal_id': str(meals[0].pk)},
                                       tools.Turn(said=['Bugünkü kahvaltımı sil.']))
        self.assertFalse(result['ok'])
        self.assertIsNone(change)
        self.assertEqual(Meal.objects.filter(user=self.user).count(), 2)
        # After the question, the user's specific time is permission for this one.
        result, change = tools.execute(self.user, 'delete_meal', {'meal_id': str(meals[1].pk)},
                                       tools.Turn(said=["09:00'daki", 'Bugünkü kahvaltımı sil.'], asked=True))
        self.assertTrue(result['ok'], result)
        self.assertTrue(Meal.objects.filter(pk=meals[0].pk).exists())
        self.assertFalse(Meal.objects.filter(pk=meals[1].pk).exists())

    def test_whole_message_quote_does_not_make_recurring_fact_temporary(self):
        said = 'Bugün 84,5 kiloyum. Öğlen çorba içtim. Her salı akşam antrenman yapıyorum, hatırla.'
        note, _ = memory.save_note(self.user, 'Her salı akşam antrenman yapıyor', said=[said], quote=said)
        self.assertIn('salı', note.text)
        self.assertNotIn('Bugün', note.source_quote)
        self.assertEqual(CoachNote.objects.filter(user=self.user).count(), 1)

    def test_multiclause_quote_still_preserves_health_negation_and_ownership(self):
        for said in ['Bugün yorgunum. Fıstık alerjim yok.', 'Bugün yorgunum. Annemin fıstık alerjisi var.']:
            with self.subTest(said=said), self.assertRaises(APIError):
                memory.save_note(self.user, 'Fıstık alerjisi var', said=[said], quote=said)
        self.assertFalse(CoachNote.objects.filter(user=self.user).exists())

    def test_model_history_does_not_repeat_an_undone_success_as_current(self):
        message = ChatMessage.objects.create(user=self.user, role='assistant', content='Muzu ekledim ve not aldım.')
        for status, kind, title in [('undone', 'log_meal', 'Muz eklendi'), ('applied', 'remember', 'Not alındı')]:
            AssistantAction.objects.create(user=self.user, message=message, kind=kind, status=status,
                                           card={'title': title, 'lines': ['1 muz'] if kind == 'log_meal' else []},
                                           result={'args': {}}, payload={})
        history = tasks.history_turns([message])
        self.assertNotIn('Muzu ekledim', history[-1]['content'])
        self.assertIn(tasks.UNDONE, history[-1]['content'])
        self.assertIn('Not alındı', history[-1]['content'])
        fallback = tasks.history_turns([message], tools=False)
        self.assertNotIn('Muzu ekledim', fallback[-1]['content'])
        self.assertIn(tasks.UNDONE, fallback[-1]['content'])
        message.refresh_from_db()
        self.assertEqual(message.content, 'Muzu ekledim ve not aldım.')
