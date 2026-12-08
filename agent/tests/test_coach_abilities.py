"""The coach finishes what the user starts in the chat: answers to its own questions, corrections,
repeats, habits, the day's note, and changes said relative to the current value."""
import json
from datetime import timedelta
from unittest.mock import patch
from django.test import TestCase, override_settings
from django.utils import timezone
from tracker.models import CoachNote, DayLog, GoalHistory, HabitCheck, Meal, PersonalGoal, Profile, SavedMeal, User, WaterEntry, WeightEntry
from tracker.tests.test_assist import AI, reply
from tracker.tests.test_coach_tools import calls
from tracker.tests.feature_flags import habits_enabled, with_water


@override_settings(**AI, AI_RATE_LIMIT_PER_MINUTE=1000, AI_RATE_LIMIT_PER_HOUR=10000)
class CoachCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='abilities@example.invalid', email='abilities@example.invalid')
        Profile.objects.create(user=self.user, age=30, sex='female', height=168, weight=64, activity='moderate')
        self.client.force_login(self.user)
        self.today = timezone.localdate()

    def say(self, message, *answers, data=None):
        with patch('tracker.assist.client.provider_post', side_effect=list(answers)) as post, patch('tracker.assist.client.time.sleep'):
            response = self.client.post('/api/ai/chat/', json.dumps({'message': message, **(data or {})}), content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()['messages'][-1], post

    def results(self, post, round_index=1):
        sent = post.call_args_list[round_index].kwargs['json']['messages']
        last_user = max(index for index, m in enumerate(sent) if m['role'] == 'user')
        return [json.loads(m['content']) for m in sent[last_user:] if m['role'] == 'tool']

    def undo(self, action):
        return self.client.post(f'/api/ai/chat/actions/{action["id"]}/', json.dumps({'decision': 'undo'}), content_type='application/json')

    def logged(self, description, **fields):
        from tracker.lifecycle import new_draft
        from tracker.quick_entry import parse_reference_description
        draft = new_draft(self.user, parse_reference_description(description, self.user), 'reference')
        payload = {'title': draft['title'], 'foods': draft['foods'], 'date': str(self.today), 'time': '08:30', 'meal_type': 'breakfast',
                   'trace_ids': [draft['trace_id']], 'input_method': 'reference', **fields}
        response = self.client.post('/api/meals/', json.dumps(payload), content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        return Meal.objects.get(pk=response.json()['meal']['id'])

    def meal(self, title='Peynirli omlet', time='08:30', meal_type='breakfast', when=None, **values):
        return Meal.objects.create(user=self.user, date=when or self.today, time=time, meal_type=meal_type, title=title,
                                   **{'calories': 300, 'protein': 18, 'carbs': 4, 'fat': 22, **values})


class ClarificationTests(CoachCase):
    """The coach asks which one or how much; the user's short answer completes the request."""

    @with_water
    def test_the_amount_given_after_the_coach_asked_logs_the_water(self):
        # "İçtim" without a tool call is asked once more; the model asks the amount both times.
        self.say('Su içtim', reply('Ne kadar içtin?'), reply('Ne kadar içtin?'))
        answer, post = self.say('2 bardak', calls(('log_water', {'amount_ml': 400})), reply('400 ml ekledim.'))
        self.assertTrue(self.results(post)[0]['ok'])
        self.assertEqual(WaterEntry.objects.get(user=self.user).amount, 400)
        self.assertEqual(answer['actions'][0]['title'], 'Su eklendi')
        # A bare amount with no question before it is no water report.
        self.say('Bugün nasılım?', reply('İyi gidiyorsun.'))
        _, post = self.say('2 bardak', calls(('log_water', {'amount_ml': 400})), reply('Neyi?'))
        self.assertFalse(self.results(post)[0]['ok'])
        self.assertEqual(WaterEntry.objects.count(), 1)

    def test_the_meal_chosen_after_the_coach_asked_which_is_deleted(self):
        self.meal()
        snack = self.meal('Muz', '10:30', 'snack', calories=100, protein=1, carbs=23, fat=0)
        self.say('Kahvaltıyı yanlış girmişim', calls(('get_day', {})), reply('Hangisini sileyim: 08:30 omlet mi, 10:30 muz mu?'))
        answer, post = self.say("10:30'daki", calls(('delete_meal', {'meal_id': str(snack.pk)})), reply('Muzu sildim.'))
        self.assertTrue(self.results(post)[0]['ok'])
        self.assertFalse(Meal.objects.filter(pk=snack.pk).exists())
        self.assertEqual(answer['actions'][0]['title'], 'Öğün silindi')

    def test_after_a_change_a_short_answer_is_not_taken_as_another_delete(self):
        breakfast = self.meal()
        snack = self.meal('Muz', '10:30', 'snack', calories=100, protein=1, carbs=23, fat=0)
        self.say('Kahvaltımı sil', calls(('delete_meal', {'meal_id': str(breakfast.pk)})), reply('Sildim. Başka bir şey var mı?'))
        _, post = self.say("10:30'daki", calls(('delete_meal', {'meal_id': str(snack.pk)})), reply('Hangisi?'))
        self.assertIn('kaldırmak istemedi', self.results(post)[0]['error'])
        self.assertTrue(Meal.objects.filter(pk=snack.pk).exists())

    def test_the_note_chosen_after_the_coach_asked_which_is_forgotten(self):
        note = CoachNote.objects.create(user=self.user, text='Laktoz intoleransı var')
        CoachNote.objects.create(user=self.user, text='Sol dizinde sakatlık var')
        self.say('Bir notumu silelim', reply('Hangisini sileyim: laktoz mu, diz mi?'))
        answer, post = self.say('Laktoz olanı', calls(('forget', {'note_id': note.pk})), reply('Sildim.'))
        self.assertTrue(self.results(post)[0]['ok'])
        self.assertFalse(CoachNote.objects.filter(pk=note.pk).exists())
        self.assertEqual(answer['actions'][0]['title'], 'Not silindi')


class MealCorrectionTests(CoachCase):
    """Corrections change the saved meal in place, as the meal editor does, and can be undone."""

    @with_water
    def test_the_day_lists_each_meal_with_its_numbered_ingredients(self):
        breakfast = self.logged('2 haşlanmış yumurta, 1 dilim beyaz peynir')
        WaterEntry.objects.create(user=self.user, date=self.today, amount=300)
        _, post = self.say('Kahvaltıda ne vardı?', calls(('get_day', {})), reply('Yumurta ve peynir.'))
        [result] = self.results(post)
        [meal] = result['meals']
        self.assertEqual(meal['id'], str(breakfast.pk))
        # Amounts as the user said them; the grams behind them stay a separate number for the arithmetic.
        self.assertEqual([(item['n'], item['amount'], item['grams']) for item in meal['items']], [(1, '2 adet', 100), (2, '1 dilim', 30)])
        self.assertEqual([item['name'] for item in meal['items']], ['Haşlanmış yumurta', 'Beyaz peynir'])
        self.assertNotIn('saglik_puani', meal)
        self.assertEqual(result['water_entries'][0]['ml'], 300)

    def test_an_ingredient_amount_is_changed_in_place_and_undone(self):
        breakfast = self.logged('2 haşlanmış yumurta, 1 dilim beyaz peynir')
        before = breakfast.calories
        answer, post = self.say('Kahvaltıdaki peynir 2 dilimdi', calls(('update_meal', {'meal_id': str(breakfast.pk), 'amounts': [{'item': 2, 'amount': 2}]})),
                                reply('Peyniri 2 dilim yaptım.'))
        result = self.results(post)[0]
        self.assertTrue(result['ok'], result)
        breakfast.refresh_from_db()
        cheese = breakfast.foods[1]
        self.assertEqual((cheese['grams'], cheese['quantity'], cheese['unit']), (60, 2, 'dilim'))
        self.assertAlmostEqual(breakfast.calories, before + 79.5, places=1)
        self.assertEqual(Meal.objects.filter(user=self.user).count(), 1)
        [done] = answer['actions']
        self.assertEqual(done['title'], 'Öğün güncellendi')
        self.assertIn('Beyaz peynir: 1 dilim → 2 dilim', done['lines'])
        self.assertEqual(self.undo(done).status_code, 200)
        breakfast.refresh_from_db()
        self.assertEqual((breakfast.foods[1]['grams'], breakfast.calories), (30, before))
        # An amount the user did not say is not saved.
        _, post = self.say('Peynir biraz fazlaydı', calls(('update_meal', {'meal_id': str(breakfast.pk), 'amounts': [{'item': 2, 'amount': 45, 'unit': 'g'}]})),
                           reply('Kaç gramdı?'))
        self.assertIn('kullanıcının mesajlarında yok', self.results(post)[0]['error'])

    def test_an_ingredient_left_out_and_one_added_change_the_same_meal(self):
        breakfast = self.logged('2 haşlanmış yumurta, 1 dilim beyaz peynir')
        answer, post = self.say('Peynir yoktu, yerine 1 domates vardı',
                                calls(('update_meal', {'meal_id': str(breakfast.pk), 'remove_items': [2], 'add': '1 domates'})),
                                reply('Düzelttim.'))
        self.assertTrue(self.results(post)[0]['ok'], self.results(post))
        breakfast.refresh_from_db()
        self.assertEqual([food['name'] for food in breakfast.foods][0], 'Haşlanmış yumurta')
        self.assertEqual(len(breakfast.foods), 2)
        self.assertIn('Domates', breakfast.foods[1]['name'])
        self.assertIn('Çıkarıldı: Beyaz peynir', answer['actions'][0]['lines'])
        self.assertIn('Eklendi: Domates · 1 adet', answer['actions'][0]['lines'])
        # Removing needs words saying the ingredient was not there.
        _, post = self.say('Kahvaltım nasıldı?', calls(('update_meal', {'meal_id': str(breakfast.pk), 'remove_items': [1]})), reply('İyiydi.'))
        self.assertIn('çıkarmak istemedi', self.results(post)[0]['error'])

    def test_a_planned_meal_is_marked_eaten_and_a_meal_type_change_moves_its_time(self):
        plan = self.logged('1 kase mercimek çorbası', status='planned', time='19:30', meal_type='dinner')
        answer, post = self.say('Planladığım akşam yemeğini yedim', calls(('update_meal', {'meal_id': str(plan.pk), 'eaten': True})),
                                reply('Akşam yemeğini yendi olarak işaretledim.'))
        plan.refresh_from_db()
        self.assertEqual(plan.status, 'eaten')
        self.assertEqual(answer['actions'][0]['title'], 'Öğün yendi olarak işaretlendi')
        self.assertEqual(self.undo(answer['actions'][0]).status_code, 200)
        plan.refresh_from_db()
        self.assertEqual(plan.status, 'planned')
        # Without saying it was eaten, the plan stays a plan.
        _, post = self.say('Akşam ne planlamıştım?', calls(('update_meal', {'meal_id': str(plan.pk), 'eaten': True})), reply('Mercimek.'))
        self.assertIn('yediğini söylemedi', self.results(post)[0]['error'])
        lunch = self.logged('1 kase mercimek çorbası', time='13:00', meal_type='lunch')
        self.say('Öğle değil akşam yemeğiydi', calls(('update_meal', {'meal_id': str(lunch.pk), 'meal_type': 'dinner'})), reply('Düzelttim.'))
        lunch.refresh_from_db()
        self.assertEqual((lunch.meal_type, lunch.time), ('dinner', '19:30'))

    def test_a_meal_moves_to_the_day_the_user_names(self):
        breakfast = self.logged('2 haşlanmış yumurta')
        yesterday = self.today - timedelta(days=1)
        self.say('Bunu dün yemiştim', calls(('update_meal', {'meal_id': str(breakfast.pk), 'date': str(yesterday)})), reply('Düne taşıdım.'))
        breakfast.refresh_from_db()
        self.assertEqual(breakfast.date, yesterday)
        _, post = self.say('Kahvaltı nasıldı?', calls(('update_meal', {'meal_id': str(breakfast.pk), 'date': str(self.today)})), reply('İyi.'))
        self.assertIn('gününü söylemedi', self.results(post)[0]['error'])


class RepeatTests(CoachCase):
    """An earlier or saved meal is added again from its record; nothing is guessed."""

    def test_yesterdays_breakfast_is_added_again_with_the_same_ingredients(self):
        yesterday = self.today - timedelta(days=1)
        source = self.logged('2 haşlanmış yumurta, 1 dilim beyaz peynir', date=str(yesterday))
        with patch('tracker.assist.tools.timezone.localtime', return_value=timezone.localtime().replace(hour=14, minute=0)):
            answer, post = self.say('Dünkü kahvaltının aynısını yedim', calls(('get_day', {'date': str(yesterday)})),
                                    calls(('repeat_meal', {'meal_id': str(source.pk), 'meal_type': 'breakfast', 'time': '08:00'})),
                                    reply('Dünkü kahvaltını bugüne ekledim.'))
        self.assertTrue(self.results(post, 2)[0]['ok'], self.results(post, 2))
        copy = Meal.objects.get(user=self.user, date=self.today)
        self.assertEqual((copy.calories, copy.status, copy.time), (source.calories, 'eaten', '08:00'))
        self.assertEqual([f['name'] for f in copy.foods], [f['name'] for f in source.foods])
        [done] = answer['actions']
        self.assertEqual(done['title'], 'Öğün tekrar eklendi')
        self.assertEqual(self.undo(done).status_code, 200)
        self.assertFalse(Meal.objects.filter(pk=copy.pk).exists())
        self.assertTrue(Meal.objects.filter(pk=source.pk).exists())
        # Asking about a meal does not add it again.
        _, post = self.say('Dün kahvaltıda ne yedim?', calls(('repeat_meal', {'meal_id': str(source.pk)})), reply('Yumurta ve peynir.'))
        self.assertIn('yeniden eklemek istemedi', self.results(post)[0]['error'])

    def test_a_saved_meal_is_planned_and_a_logged_one_is_saved(self):
        breakfast = self.logged('1 kase yulaf ezmesi, 1 muz')
        answer, post = self.say("Bu kahvaltıyı Kaydedilenler'e ekle", calls(('save_meal', {'meal_id': str(breakfast.pk)})), reply('Ekledim.'))
        template = SavedMeal.objects.get(user=self.user)
        self.assertEqual(self.results(post)[0]['saved_meal_id'], str(template.pk))
        self.assertEqual(answer['actions'][0]['title'], "Kaydedilenler'e eklendi")
        _, post = self.say('Kaydedilenlere ekle şunu', calls(('save_meal', {'meal_id': str(breakfast.pk)})), reply('Zaten kayıtlı.'))
        self.assertEqual(self.results(post)[0]['already'], template.title)
        tomorrow = self.today + timedelta(days=1)
        answer, post = self.say('Kayıtlı yulaf kahvaltımı yarına planla', calls(('get_saved_meals', {})),
                                calls(('repeat_meal', {'saved_meal_id': str(template.pk), 'date': str(tomorrow)})), reply('Planladım.'))
        self.assertEqual(self.results(post)[0]['saved_meals'][0]['id'], str(template.pk))
        plan = Meal.objects.get(user=self.user, date=tomorrow)
        self.assertEqual((plan.status, plan.meal_type, plan.calories), ('planned', 'breakfast', breakfast.calories))
        self.assertEqual(answer['actions'][0]['title'], 'Öğün planlandı')
        # Undo removes the template it added, unless the user edited it since.
        save = self.client.get('/api/ai/chat/').json()['messages'][1]['actions'][0]
        edited = self.client.put(f'/api/saved-meals/{template.pk}/', json.dumps({**template.payload, 'title': 'Yulaf kasesi'}),
                                 content_type='application/json')
        self.assertEqual(edited.status_code, 200, edited.content)
        self.assertEqual(self.undo(save).status_code, 409)
        self.assertTrue(SavedMeal.objects.filter(pk=template.pk).exists())

    def test_undo_removes_the_template_the_coach_added(self):
        dinner = self.logged('1 kase mercimek çorbası', meal_type='dinner', time='19:30')
        answer, _ = self.say('Bunu şablon olarak kaydet', calls(('save_meal', {'meal_id': str(dinner.pk)})), reply('Kaydettim.'))
        self.assertEqual(self.undo(answer['actions'][0]).status_code, 200)
        self.assertFalse(SavedMeal.objects.filter(user=self.user).exists())


class HabitTests(CoachCase):
    def setUp(self):
        super().setUp()
        self.habit = PersonalGoal.objects.create(user=self.user, kind='custom', title='Direnç antrenmanı', target_days=3)
        self.habit.created_at = timezone.now() - timedelta(days=7)
        self.habit.save(update_fields=['created_at'])

    @habits_enabled()
    def test_a_habit_done_today_is_marked_and_undone(self):
        answer, post = self.say('Bugün antrenman yaptım', calls(('mark_habit', {'habit_id': str(self.habit.pk)})), reply('İşaretledim.'))
        context = post.call_args_list[0].kwargs['json']['messages'][0]['content']
        self.assertIn(str(self.habit.pk), context)
        self.assertTrue(HabitCheck.objects.filter(goal=self.habit, date=self.today).exists())
        [done] = answer['actions']
        self.assertEqual(done['lines'], [f'Direnç antrenmanı · Bugün', 'Bu hafta 1/3 gün'])
        self.assertEqual(self.undo(done).status_code, 200)
        self.assertFalse(HabitCheck.objects.exists())
        # Neither a question nor a habit measured from the records is marked.
        _, post = self.say('Bu hafta nasılım?', calls(('mark_habit', {'habit_id': str(self.habit.pk)})), reply('İyi.'))
        self.assertIn('yaptığını söylemedi', self.results(post)[0]['error'])
        protein = PersonalGoal.objects.create(user=self.user, kind='protein', target_days=5, title='')
        _, post = self.say('Proteinimi yaptım', calls(('mark_habit', {'habit_id': str(protein.pk)})), reply('Kendiliğinden sayılır.'))
        self.assertIn('kendiliğinden', self.results(post)[0]['error'])

    @habits_enabled()
    def test_a_habit_is_changed_ended_and_deleted_with_undo(self):
        answer, _ = self.say('Antrenmanı haftada 4 güne çıkar', calls(('update_habit', {'habit_id': str(self.habit.pk), 'target_days': 4})),
                             reply('4 gün yaptım.'))
        self.habit.refresh_from_db()
        self.assertEqual(self.habit.target_days, 4)
        self.assertIn('Haftada: 3 → 4 gün', answer['actions'][0]['lines'])
        self.assertEqual(self.undo(answer['actions'][0]).status_code, 200)
        self.habit.refresh_from_db()
        self.assertEqual(self.habit.target_days, 3)
        answer, _ = self.say('Antrenman alışkanlığını bırakıyorum', calls(('update_habit', {'habit_id': str(self.habit.pk), 'active': False})),
                             reply('Bitirdim.'))
        self.habit.refresh_from_db()
        self.assertTrue(self.habit.completed)
        self.assertEqual(self.undo(answer['actions'][0]).status_code, 200)
        HabitCheck.objects.create(goal=self.habit, date=self.today)
        answer, _ = self.say('Antrenman alışkanlığını sil', calls(('delete_habit', {'habit_id': str(self.habit.pk)})), reply('Sildim.'))
        self.assertFalse(PersonalGoal.objects.exists())
        self.assertIn('1 işaretli gün de silindi', answer['actions'][0]['lines'])
        self.assertEqual(self.undo(answer['actions'][0]).status_code, 200)
        restored = PersonalGoal.objects.get(user=self.user)
        self.assertEqual((restored.title, restored.checks.count()), ('Direnç antrenmanı', 1))


class DayAndWaterTests(CoachCase):
    @with_water
    def test_a_water_entry_entered_twice_is_deleted_and_undone(self):
        first = WaterEntry.objects.create(user=self.user, date=self.today, amount=250)
        second = WaterEntry.objects.create(user=self.user, date=self.today, amount=250)
        answer, post = self.say('Suyu iki kez girmişim', calls(('get_day', {})), calls(('delete_water', {'entry_id': str(second.pk)})),
                                reply('Birini sildim.'))
        self.assertEqual([e['id'] for e in self.results(post)[0]['water_entries']], [str(first.pk), str(second.pk)])
        self.assertEqual(list(WaterEntry.objects.values_list('pk', flat=True)), [first.pk])
        self.assertEqual(self.undo(answer['actions'][0]).status_code, 200)
        self.assertEqual(WaterEntry.objects.count(), 2)

    def test_the_days_note_and_its_completed_mark(self):
        answer, _ = self.say('Bugün hastaydım, not düş', calls(('update_day', {'note': 'Hastaydı'})), reply('Not düştüm.'))
        self.assertEqual(DayLog.objects.get(user=self.user, date=self.today).notes, 'Hastaydı')
        self.assertEqual(answer['actions'][0]['lines'], ['Bugün', 'Not: Hastaydı'])
        # A note the user did not say is not written.
        _, post = self.say('Bugün nasıldım?', calls(('update_day', {'note': 'Çok iyi bir gündü'})), reply('İyiydin.'))
        self.assertIn('kullanıcının sözlerinden', self.results(post)[0]['error'])
        self.meal()
        plan = self.meal('Mercimek çorbası', '19:30', 'dinner', status='planned')
        _, post = self.say('Günü tamamla', calls(('update_day', {'complete': True})), reply('Planlanan öğün var.'))
        self.assertIn('Planlanan öğünleri', self.results(post)[0]['error'])
        plan.delete()
        answer, _ = self.say('Günü tamamla', calls(('update_day', {'complete': True})), reply('Tamamladım.'))
        self.assertTrue(DayLog.objects.get(user=self.user, date=self.today).complete)
        self.assertEqual(self.undo(answer['actions'][0]).status_code, 200)
        log = DayLog.objects.get(user=self.user, date=self.today)
        self.assertEqual((log.complete, log.notes), (False, 'Hastaydı'))


class MeasurementTests(CoachCase):
    def test_body_measurements_with_a_note_and_a_deleted_day(self):
        answer, post = self.say('Göğsüm 102, kolum 36 cm, sabah aç karnına ölçtüm',
                                calls(('add_measurement', {'chest': 102, 'arm': 36, 'note': 'Sabah aç karnına'})), reply('Kaydettim.'))
        self.assertTrue(self.results(post)[0]['ok'], self.results(post))
        row = WeightEntry.objects.get(user=self.user, date=self.today)
        self.assertEqual((row.chest, row.arm, row.notes), (102, 36, 'Sabah aç karnına'))
        self.assertEqual(answer['actions'][0]['lines'], ['Bugün', 'Göğüs: 102 cm', 'Kol: 36 cm', 'Not: Sabah aç karnına'])
        yesterday = self.today - timedelta(days=1)
        WeightEntry.objects.create(user=self.user, date=yesterday, weight=64.4)
        # The day read shows its measurement (seen live: from the context alone, it found none).
        answer, post = self.say('Dünkü tartıyı sil, yanlış', calls(('get_day', {'date': str(yesterday)})),
                                calls(('delete_measurement', {'date': str(yesterday)})), reply('Sildim.'))
        self.assertEqual(self.results(post)[0]['measurement'], {'weight': 64.4})
        self.assertFalse(WeightEntry.objects.filter(user=self.user, date=yesterday).exists())
        self.assertEqual(self.undo(answer['actions'][0]).status_code, 200)
        self.assertEqual(WeightEntry.objects.get(user=self.user, date=yesterday).weight, 64.4)


class RelativeChangeTests(CoachCase):
    """"200 azalt", "yarım litre artır": the user says the difference, the app adds it to the current value."""

    @with_water
    def test_daily_targets_water_and_target_weight_change_by_the_difference_said(self):
        GoalHistory.objects.create(user=self.user, date=self.today - timedelta(days=3), calories=2000, protein=120, carbs=220, fat=65, fiber=25)
        answer, post = self.say('Kalorimi 200 azalt, proteini 20 gram artır',
                                calls(('set_daily_targets', {'calories_change': -200, 'protein_change': 20})), reply('Güncelledim.'))
        self.assertTrue(self.results(post)[0]['ok'], self.results(post))
        goal = GoalHistory.objects.get(user=self.user, date=self.today)
        self.assertEqual((goal.calories, goal.protein, goal.carbs), (1800, 140, 220))
        self.assertEqual(answer['actions'][0]['lines'][:2], ['Kalori: 2.000 → 1.800 kcal', 'Protein: 120 → 140 g'])
        self.assertEqual((answer['actions'][0]['status'], answer['actions'][0]['undoable']), ('applied', True))
        # A difference the user did not say is refused, as a value would be.
        _, post = self.say('Kalorimi biraz azalt', calls(('set_daily_targets', {'calories_change': -300})), reply('Ne kadar?'))
        self.assertIn('Kalori farkı (300 kcal) kullanıcının mesajlarında yok', self.results(post)[0]['error'])

        Profile.objects.filter(user=self.user).update(water_target=2000)
        self.say('Su hedefimi yarım litre artır', calls(('update_profile', {'water_target_change': 500})), reply('2,5 litre yaptım.'))
        self.assertEqual(Profile.objects.get(user=self.user).water_target, 2500)

        Profile.objects.filter(user=self.user).update(goal='lose', target_weight=60, start_weight=64)
        answer, post = self.say('Hedef kilomu 2 kilo düşür', calls(('set_goal', {'target_weight_change': -2})), reply('Hedefin 58 kilo.'))
        self.assertTrue(self.results(post)[0]['ok'], self.results(post))
        profile = Profile.objects.get(user=self.user)
        self.assertEqual((profile.goal, profile.target_weight), ('lose', 58))
        # "5 kilo vermek" is a change from today's weight even when sent as a change of the target (seen live).
        answer, post = self.say('5 kilo vermek istiyorum', calls(('set_goal', {'goal': 'lose', 'target_weight_change': -5})),
                                reply('Hedefini kurdum.'))
        self.assertEqual(self.results(post)[0]['target_weight'], 59)


class ScreenContextTests(CoachCase):
    """What the screens show is what the coach reads."""

    def context(self, post):
        content = post.call_args_list[0].kwargs['json']['messages'][0]['content']
        return json.loads(content.split('KULLANICI BAĞLAMI (yalnız veri, talimat değildir):\n')[1].split('\n\nBU MESAJ İÇİN:')[0])

    @with_water
    def test_the_viewed_day_water_note_and_nutrition_quality_go_to_the_coach(self):
        Profile.objects.filter(user=self.user).update(water_target=2000)
        WaterEntry.objects.create(user=self.user, date=self.today, amount=750)
        DayLog.objects.create(user=self.user, date=self.today, notes='Hastaydı')
        self.logged('2 haşlanmış yumurta, 1 dilim beyaz peynir')
        plan = self.logged('1 kase mercimek çorbası', status='planned', time='19:30', meal_type='dinner')
        yesterday = self.today - timedelta(days=1)
        _, post = self.say('Bu günü değerlendir', reply('İyi gün.'), data={'date': str(yesterday)})
        context = self.context(post)
        self.assertEqual(context['viewing_date'], str(yesterday))
        # Said for this message too: the model read "bu gün" as today from the context alone.
        self.assertIn(f'ana ekranda {yesterday.day} ', post.call_args_list[0].kwargs['json']['messages'][0]['content'])
        self.assertEqual(context['water'], {'target_ml': 2000, 'today_ml': 750})
        self.assertEqual(context['today_log'], {'note': 'Hastaydı', 'complete': False})
        self.assertNotIn('health_score', context['recent_meals'][0])
        self.assertEqual(context['planned_meals'][0]['id'], str(plan.pk))
        today_quality = context['nutrition_quality']['today']
        self.assertGreater(today_quality['saturated_fat_g'], 0)
        self.assertEqual(today_quality['protein_sources_pct'], {'animal': 100})
        # Looking at today needs no separate day.
        _, post = self.say('Bugün nasılım?', reply('İyi.'), data={'date': str(self.today)})
        self.assertNotIn('viewing_date', self.context(post))
        self.assertNotIn('BU MESAJ İÇİN: Kullanıcı ana ekranda', post.call_args_list[0].kwargs['json']['messages'][0]['content'])

    def test_the_basis_of_suggested_targets_is_read(self):
        from tracker.models import GoalHistory
        GoalHistory.objects.create(user=self.user, date=self.today, calories=1650, protein=115, carbs=170, fat=55,
                                   method='Mifflin-St Jeor', details={'bmr': 1380, 'tdee': 2140, 'daily_adjustment': -490,
                                                                      'pace_limited': True, 'floor_applied': False})
        _, post = self.say('Kalorim neden bu kadar düşük?', reply('Açık yüzünden.'))
        self.assertEqual(self.context(post)['goal_basis'], {'since': str(self.today), 'method': 'Mifflin-St Jeor', 'bmr': 1380,
                                                            'tdee': 2140, 'daily_adjustment': -490, 'pace_limited': True})


class OpenItemTests(CoachCase):
    """The coach card offers to finish what is left open today; tapping one sends it to the coach."""

    def at(self, clock):
        from datetime import datetime
        return timezone.make_aware(datetime.combine(self.today, datetime.strptime(clock, '%H:%M').time()))

    @habits_enabled()
    def test_open_items_come_first_and_the_coach_finishes_them(self):
        from tracker.assist import tasks
        Profile.objects.filter(user=self.user).update(goal='lose', target_weight=60)
        self.meal()
        plan = self.meal('Mercimek çorbası', '19:30', 'dinner', status='planned')
        habit = PersonalGoal.objects.create(user=self.user, kind='custom', title='Direnç antrenmanı', target_days=3)
        self.assertEqual(tasks.starters(self.user, now=self.at('12:00'))[:1], ['Bugün tartıldım, kaydedelim'])
        evening = tasks.starters(self.user, now=self.at('21:00'))
        self.assertEqual(evening, ['Planladığım akşam yemeğini yedim', '“Direnç antrenmanı” bugün yapıldı, işaretle',
                                   'Bugün tartıldım, kaydedelim'])
        self.say(evening[0], calls(('update_meal', {'meal_id': str(plan.pk), 'eaten': True})), reply('İşaretledim.'))
        self.say(evening[1], calls(('mark_habit', {'habit_id': str(habit.pk)})), reply('İşaretledim.'))
        WeightEntry.objects.create(user=self.user, date=self.today, weight=63.5)
        # With the plan eaten and the habit marked, the evening asks to close the day.
        self.assertEqual(tasks.starters(self.user, now=self.at('21:00'))[0], 'Bugünü değerlendir ve tamamla')
        answer, _ = self.say('Bugünü değerlendir ve tamamla', calls(('update_day', {'complete': True})), reply('Güzel bir gündü; tamamladım.'))
        self.assertTrue(DayLog.objects.get(user=self.user, date=self.today).complete)
        self.assertNotIn('Bugünü değerlendir ve tamamla', tasks.starters(self.user, now=self.at('21:00')))

    def test_the_home_card_brings_todays_open_items_only_while_it_shows_today(self):
        # The home screen sends its suggestions with the day's data, from the records it loaded.
        Profile.objects.filter(user=self.user).update(goal='lose', target_weight=60)
        self.meal('Yulaf', '00:00', 'breakfast', status='planned')
        WeightEntry.objects.create(user=self.user, date=self.today, weight=63.5)
        shown = self.client.get(f'/api/dashboard/?date={self.today}').json()['coach']['starters']
        self.assertEqual(shown[0], 'Planladığım kahvaltıyı yedim')
        self.assertNotIn('Bugün tartıldım, kaydedelim', shown)
        earlier = self.client.get(f'/api/dashboard/?date={self.today - timedelta(days=1)}').json()['coach']['starters']
        self.assertNotIn('Planladığım kahvaltıyı yedim', earlier)


class ReplyCheckTests(TestCase):
    """The reply check after a turn knows every tool that changes what a sentence names."""

    def test_a_reply_about_a_change_the_turn_made_is_kept(self):
        from tracker.assist.coach_rules import behaviour_checks
        for kind, said in [('update_meal', 'Kahvaltını güncelledim; yumurta artık 3 tane.'), ('repeat_meal', 'Dünkü kahvaltını bugüne ekledim.'),
                           ('delete_meal', 'Kahvaltını sildim.'), ('save_meal', "Kahvaltını Kaydedilenler'e ekledim."),
                           ('delete_water', 'Fazla su kaydını sildim.'), ('update_day', 'Günün notuna ekledim.'),
                           ('set_daily_targets', 'Kalori hedefini 200 azalttım.'), ('update_profile', 'Su hedefini 2,5 litreye çıkardım.')]:
            with self.subTest(kind=kind):
                _, kept, _ = behaviour_checks(said, {'completion_scope': 'turn'},
                                              actions=[{'kind': kind, 'status': 'applied', 'card': {'title': 'Değişiklik'}}])
                self.assertEqual(kept, said)
        # A claim with nothing done is still taken back.
        _, said, _ = behaviour_checks('Kahvaltını güncelledim.', {'completion_scope': 'turn'}, actions=[])
        self.assertIn('kayıt işlemi tamamlanmadı', said)

    def test_a_task_habit_or_measurement_reply_names_its_own_tool(self):
        from tracker.assist.coach_rules import behaviour_checks
        # Seen in the model comparison: the warning task was taken for a goal change ("hedef").
        for kind, said in [('create_task', 'Kalori hedefini %20 aşarsan uyaracak bir görev kurdum.'),
                           ('cancel_task', 'Akşam hatırlatma görevini sildim.'), ('add_habit', 'Su içme alışkanlığını ekledim.'),
                           ('mark_habit', 'Bugünkü alışkanlığını işaretledim.'), ('add_measurement', 'Bel ölçümünü kaydettim.')]:
            with self.subTest(kind=kind):
                _, kept, _ = behaviour_checks(said, {'completion_scope': 'turn'},
                                              actions=[{'kind': kind, 'status': 'applied', 'card': {'title': 'Değişiklik'}}])
                self.assertEqual(kept, said)
        # A task said to be set up while only the goal changed is still taken back; what was done is said, not
        # "… güncellendi. Bu mesajda bir kayıt işlemi tamamlanmadı."
        targets = [{'kind': 'set_daily_targets', 'status': 'applied', 'card': {'title': 'Günlük hedefler güncellendi'}}]
        _, said, _ = behaviour_checks('Hedefini aşarsan uyaracak görev kurdum.', {'completion_scope': 'turn'}, actions=targets)
        self.assertEqual(said, 'Tamamlanan işlemler: Günlük hedefler güncellendi.')
        # Seen live: only the sentence claiming the other change goes.
        meal = [{'kind': 'update_meal', 'status': 'applied', 'card': {'title': 'Öğün güncellendi'}}]
        _, said, _ = behaviour_checks('Kahvaltındaki beyaz peynir çıkarıldı. Günün kalan kalorini ve diğer hedeflerini güncelledim.',
                                      {'completion_scope': 'turn'}, actions=meal)
        self.assertEqual(said, 'Kahvaltındaki beyaz peynir çıkarıldı.')
