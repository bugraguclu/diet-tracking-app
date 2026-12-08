"""Amounts as people say them: "2 adet", "1 çay bardağı", "yarım". Grams are the catalog's arithmetic
(an egg is 50 g to the app, not to the user): they show only when the user gave grams or the food has
no household measure. Seen live on 2026-10-15: "2 yumurta" came back as "Haşlanmış yumurta · 100 g"."""
import json
import re
from datetime import timedelta
from unittest.mock import patch
from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from tracker.assist import tasks, tools
from tracker.assist.actions import amount_label, food_name
from tracker.assist.verify import said_measure, with_said_measure
from tracker.models import AiLog, Meal, SavedMeal, WaterEntry
from tracker.quick_entry import parse_reference_description
from tracker.tests.test_assist import food, meal, reply
from tracker.tests.test_coach_abilities import CoachCase
from tracker.tests.test_coach_tools import calls
from .feature_flags import with_water

AMOUNT_IN_GRAMS = re.compile(r'·\s*[\d.,]+ (g|ml)\b')


class AmountWordsTests(SimpleTestCase):
    def test_a_household_measure_is_said_as_people_say_it(self):
        self.assertEqual(amount_label({'quantity': 2, 'unit': 'adet', 'grams': 100}), '2 adet')
        self.assertEqual(amount_label({'quantity': 1, 'unit': 'cay_bardagi', 'grams': 100}), '1 çay bardağı')
        self.assertEqual(amount_label({'quantity': .5, 'unit': 'adet', 'grams': 125}), 'yarım adet')
        self.assertEqual(amount_label({'quantity': .25, 'unit': 'su_bardagi', 'grams': 50}), 'çeyrek su bardağı')
        self.assertEqual(amount_label({'quantity': 1.5, 'unit': 'dilim', 'grams': 37.5}), '1,5 dilim')

    def test_grams_only_without_a_household_measure_and_without_decimal_noise(self):
        self.assertEqual(amount_label({'grams': 200}), '200 g')
        self.assertEqual(amount_label({'grams': 13.5}), '14 g')
        self.assertEqual(amount_label({'grams': 2.5}), '2,5 g')
        self.assertEqual(amount_label({'grams': 250, 'basis_unit': 'ml', 'quantity': 250, 'unit': 'ml', 'unit_grams': 1}), '250 ml')
        self.assertEqual(amount_label({'grams': 1500, 'basis_unit': 'ml', 'quantity': 1500, 'unit': 'ml', 'unit_grams': 1}), '1,5 litre')
        self.assertEqual(amount_label({'grams': 1000}), '1 kg')

    def test_a_catalog_food_is_named_without_the_qualifier_that_tells_entries_apart(self):
        self.assertEqual(food_name({'name': 'Çay (şekersiz)', 'food_key': 'tea'}), 'Çay')
        self.assertEqual(food_name({'name': 'Tavuk göğsü (ızgara/haşlama, derisiz)', 'food_key': 'chicken'}), 'Tavuk göğsü')
        # The user's own foods and AI estimates keep the name they were given.
        self.assertEqual(food_name({'name': 'Protein bar (kakaolu)', 'food_key': 'user:12'}), 'Protein bar (kakaolu)')
        self.assertEqual(food_name({'name': 'Mantar sote (tereyağlı)'}), 'Mantar sote (tereyağlı)')
        # An entry for several names is called what the user called it; with none of them said, it keeps them all.
        cola = {'name': 'Kola / gazlı içecek (şekerli)', 'food_key': 'cola'}
        self.assertEqual(food_name(cola, '1 kutu kola içtim'), 'Kola')
        self.assertEqual(food_name(cola, '1 kutu gazoz'), 'Gazoz')
        self.assertEqual(food_name(cola, '1 kutu soğuk içecek'), 'Kola / gazlı içecek')

    def test_an_estimate_keeps_the_household_measure_the_model_gave(self):
        self.assertEqual(said_measure('1 kase'), (1, 'kase'))
        self.assertEqual(said_measure('yaklaşık 6 tane'), (6, 'adet'))
        self.assertEqual(said_measure('1 orta boy'), (1, 'adet'))
        self.assertEqual(said_measure('1 bardak'), (1, 'su_bardagi'))
        self.assertIsNone(said_measure('150 g'))
        self.assertIsNone(said_measure('biraz'))
        self.assertIsNone(said_measure('150'))
        item = with_said_measure({'name': 'Mantar sote', 'grams': 300}, '1 porsiyon')
        self.assertEqual((item['quantity'], item['unit'], item['unit_grams']), (1, 'porsiyon', 300))
        self.assertEqual(amount_label(item), '1 porsiyon')


class ModelMeasureTests(SimpleTestCase):
    """Replayed photo answers, 2026-10-15: 8–10 % of the card's lines said a measure its grams did not fit."""
    def setUp(self):
        from tracker.food_catalog import catalog
        self.foods = catalog()

    def measured(self, name, grams, amount_text, key, **kwargs):
        from tracker.assist.verify import catalog_measure
        food = self.foods[key]
        return amount_label(catalog_measure(with_said_measure({'name': name, 'grams': grams}, amount_text, food, **kwargs), food))

    def test_a_measure_its_grams_fit_stays(self):
        self.assertEqual(self.measured('Nohut', 200, '1 tabak', 'chickpeas', photo=True), '1 tabak')
        self.assertEqual(self.measured('Domates', 30, '1 dilim', 'tomato', photo=True), '1 dilim')

    def test_a_measure_its_grams_do_not_fit_falls_back_to_the_foods_own_measure_or_grams(self):
        self.assertEqual(self.measured('Nohut', 80, '1 tabak', 'chickpeas', photo=True), '4 yemek kaşığı')
        self.assertEqual(self.measured('Türk kahvesi', 240, '1 fincan', 'turkish_coffee', photo=True), '240 g')
        self.assertEqual(self.measured('Domates', 60, '1 dilim', 'tomato', photo=True), 'yarım adet')

    def test_the_measure_the_user_wrote_stays_whatever_its_grams(self):
        self.assertEqual(self.measured('Nohut', 80, '1 tabak', 'chickpeas', user_unit='tabak'), '1 tabak')

    def test_a_glass_of_tea_is_a_tea_glass(self):
        self.assertEqual(self.measured('Çay', 100, '1 bardak', 'tea', photo=True), '1 çay bardağı')
        self.assertEqual(self.measured('Ayran', 200, '1 bardak', 'ayran', photo=True), '1 su bardağı')
        self.assertEqual(with_said_measure({'name': 'Demli çay', 'grams': 200}, '2 bardak')['unit'], 'cay_bardagi')
        self.assertEqual(with_said_measure({'name': 'Limonata', 'grams': 200}, '1 bardak')['unit'], 'su_bardagi')
        self.assertEqual(parse_reference_description('1 bardak çay')['foods'][0]['unit'], 'cay_bardagi')


class CatalogMeasureTests(SimpleTestCase):
    def test_a_round_estimate_is_counted_in_the_foods_own_measure(self):
        from tracker.assist.verify import catalog_measure
        from tracker.food_catalog import catalog
        chicken, egg = catalog()['chicken'], catalog()['egg']
        self.assertEqual(amount_label(catalog_measure({'grams': 150}, chicken)), '1 porsiyon')
        self.assertEqual(amount_label(catalog_measure({'grams': 300}, chicken)), '2 porsiyon')
        self.assertEqual(amount_label(catalog_measure({'grams': 100}, egg)), '2 adet')
        # Not round, or no food to measure by: the grams stay.
        self.assertEqual(amount_label(catalog_measure({'grams': 120}, chicken)), '120 g')
        self.assertEqual(amount_label(catalog_measure({'grams': 80}, None)), '80 g')


class SandwichTests(TestCase):
    def test_half_a_loaf_names_the_sandwich_and_does_not_halve_it(self):
        for text, quantity in (('yarım ekmek arası köfte', 1), ('yarım ekmek döner', 1), ('2 yarım ekmek köfte', 2),
                               ('çeyrek ekmek arası köfte', .5)):
            [row] = parse_reference_description(text)['items']
            self.assertEqual(row['status'], 'matched', text)
            self.assertEqual((row['food']['quantity'], row['food']['unit']), (quantity, 'adet'), text)
            self.assertFalse(row['amount_assumed'], text)
        # Half a loaf of bread is still half a loaf.
        [bread] = parse_reference_description('yarım ekmek')['items']
        self.assertEqual((bread['food']['quantity'], amount_label(bread['food'])), (.5, 'yarım adet'))


class CoachAmountTests(CoachCase):
    def card(self, answer):
        [action] = answer['actions']
        return action['lines']

    def test_two_eggs_are_two_on_the_card_in_the_tool_result_and_in_the_numbers_the_reply_may_state(self):
        answer, post = self.say('Kahvaltıda 2 yumurta yedim', calls(('log_meal', {'description': '2 yumurta', 'meal_type': 'breakfast'})),
                                reply('Kahvaltına 2 yumurtayı ekledim, 155 kcal.'))
        [result] = self.results(post)
        self.assertEqual(result['items'], [{'name': 'Haşlanmış yumurta', 'amount': '2 adet', 'grams': 100}])
        self.assertEqual(result['meal_type'], 'kahvaltı')
        lines = self.card(answer)
        # The time is now when it is near breakfast time, so only the meal is checked.
        self.assertEqual(lines[0], 'Haşlanmış yumurta · 2 adet')
        self.assertTrue(lines[1].startswith('Bugün ') and lines[1].endswith(' · Kahvaltı'), lines[1])
        self.assertFalse([line for line in lines if AMOUNT_IN_GRAMS.search(line) or '(' in line])
        self.assertEqual(answer['content'], 'Kahvaltına 2 yumurtayı ekledim, 155 kcal.')
        self.assertIn(2, AiLog.objects.filter(user=self.user, feature='coach').latest('created_at').context['tool_numbers'])
        [egg] = Meal.objects.get(user=self.user).foods
        self.assertEqual((egg['quantity'], egg['unit'], egg['grams']), (2, 'adet', 100))

    def test_a_can_of_cola_is_a_can_of_cola(self):
        answer, post = self.say('1 kutu kola içtim', calls(('log_meal', {'description': '1 kutu kola'})), reply('Kolanı ekledim.'))
        self.assertEqual(self.results(post)[0]['items'], [{'name': 'Kola', 'amount': '1 kutu', 'grams': 330}])
        lines = self.card(answer)
        self.assertEqual(lines[0], 'Kola · 1 kutu')
        self.assertFalse([line for line in lines if re.search(r'\b330\b', line)])

    def test_grams_the_user_said_stay_grams(self):
        answer, post = self.say('200 gr tavuk yedim', calls(('log_meal', {'description': '200 gr tavuk'})), reply('Tavuğu ekledim.'))
        self.assertEqual(self.results(post)[0]['items'], [{'name': 'Tavuk göğsü', 'amount': '200 g', 'grams': 200}])
        self.assertEqual(self.card(answer)[0], 'Tavuk göğsü · 200 g')

    def test_tea_with_two_sugars_is_neither_unsweetened_nor_in_grams(self):
        answer, _ = self.say('Bir bardak çay içtim iki şekerli', calls(('log_meal', {'description': '1 bardak çay iki şekerli'})),
                             reply('Çayını ekledim.'))
        lines = self.card(answer)
        self.assertIn('Çay · 1 çay bardağı', lines)
        self.assertIn('Şeker · 2 küp', lines)
        self.assertNotIn('şekersiz', ' '.join(lines))

    @with_water
    def test_tea_sent_to_the_water_log_is_logged_as_a_drink(self):
        answer, post = self.say('2 çay içtim', calls(('log_water', {'amount_ml': 200})), calls(('log_meal', {'description': '2 çay'})),
                                reply('2 çayını ekledim.'))
        refused = self.results(post)[0]
        self.assertFalse(refused['ok'])
        self.assertIn('log_meal', refused['error'])
        self.assertFalse(WaterEntry.objects.filter(user=self.user).exists())
        self.assertEqual(self.card(answer)[0], 'Çay · 2 çay bardağı')

    @with_water
    def test_a_water_glass_of_milk_is_milk_and_juice_is_not_water(self):
        _, post = self.say('1 su bardağı süt içtim', calls(('log_water', {'amount_ml': 200})),
                           calls(('log_meal', {'description': '1 su bardağı süt'})), reply('Sütünü ekledim.'))
        self.assertFalse(self.results(post)[0]['ok'])
        # A refused call is no logged drink: the model asking "su olarak ekleyeyim mi?" gets one more round.
        answer, post = self.say('1 kutu meyve suyu içtim', calls(('log_water', {'amount_ml': 200})), reply('Su olarak ekleyeyim mi?'),
                                calls(('log_meal', {'description': '1 kutu meyve suyu'})), reply('Meyve suyunu ekledim.'))
        self.assertIn('öğünü log_meal', post.call_args_list[2].kwargs['json']['messages'][0]['content'])
        self.assertEqual(answer['actions'][0]['kind'], 'log_meal')
        self.assertFalse(WaterEntry.objects.filter(user=self.user).exists())
        # The reply about it is not taken for a water log that never happened.
        answer, _ = self.say('1 su bardağı ayran içtim', calls(('log_meal', {'description': '1 su bardağı ayran'})),
                             reply('1 su bardağı ayranı ekledim.'))
        self.assertEqual(answer['content'], '1 su bardağı ayranı ekledim.')
        # Water in water glasses is still water.
        _, post = self.say('2 su bardağı su içtim', calls(('log_water', {'amount_ml': 400})), reply('Suyunu ekledim.'))
        self.assertTrue(self.results(post)[0]['ok'])
        self.assertEqual(WaterEntry.objects.get(user=self.user).amount, 400)

    def test_a_morning_meal_written_at_noon_without_a_meal_type_is_breakfast(self):
        noon = timezone.localtime().replace(hour=13, minute=0, second=0, microsecond=0)
        with patch('django.utils.timezone.now', return_value=noon):
            answer, _ = self.say('Sabah 2 yumurta yedim', calls(('log_meal', {'description': '2 yumurta'})), reply('Ekledim.'))
        stored = Meal.objects.get(user=self.user)
        self.assertEqual((stored.meal_type, stored.time), ('breakfast', '08:30'))
        self.assertEqual(self.card(answer)[1], 'Bugün 08:30 · Kahvaltı')

    def test_meal_types_reach_the_model_in_turkish_and_come_back(self):
        _, post = self.say('10 zeytin yedim', calls(('log_meal', {'description': '10 zeytin', 'meal_type': 'ara öğün'})), reply('Ekledim.'))
        self.assertEqual(self.results(post)[0]['meal_type'], 'ara öğün')
        self.assertEqual(Meal.objects.get(user=self.user).meal_type, 'snack')

    def test_one_more_egg_counts_with_the_eggs_already_there(self):
        breakfast = self.logged('2 yumurta, 1 dilim beyaz peynir')
        answer, post = self.say('Kahvaltıma 1 yumurta daha ekle', calls(('update_meal', {'meal_id': str(breakfast.pk), 'add': '1 yumurta'})),
                                reply('Kahvaltındaki yumurta 3 oldu.'))
        [result] = self.results(post)
        self.assertEqual([(item['name'], item['amount']) for item in result['items']], [('Haşlanmış yumurta', '3 adet'), ('Beyaz peynir', '1 dilim')])
        breakfast.refresh_from_db()
        self.assertEqual([(f['quantity'], f['grams']) for f in breakfast.foods], [(3, 150), (1, 30)])
        self.assertIn('Haşlanmış yumurta: 2 adet → 3 adet', self.card(answer))
        self.assertEqual(self.undo(answer['actions'][0]).status_code, 200)
        breakfast.refresh_from_db()
        self.assertEqual(breakfast.foods[0]['quantity'], 2)

    def test_one_more_egg_sent_as_the_new_total_is_the_users_difference(self):
        breakfast = self.logged('2 yumurta, 1 dilim beyaz peynir')
        # Seen live: "1 yumurta daha" sent as 3 was refused and the coach asked "onaylıyor musun?".
        answer, post = self.say('Kahvaltıma 1 yumurta daha ekle',
                                calls(('update_meal', {'meal_id': str(breakfast.pk), 'amounts': [{'item': 1, 'amount': 3}]})), reply('3 oldu.'))
        self.assertTrue(self.results(post)[0]['ok'], self.results(post))
        self.assertIn('Haşlanmış yumurta: 2 adet → 3 adet', self.card(answer))
        _, post = self.say('Peynir 1 dilim eksikti', calls(('update_meal', {'meal_id': str(breakfast.pk), 'amounts': [{'item': 2, 'amount': 0.5}]})),
                           reply('Tamam.'))
        self.assertIn('kullanıcının mesajlarında yok', self.results(post)[0]['error'])
        # Without words saying more or less, an amount the user did not say is still refused.
        _, post = self.say('Kahvaltımı düzelt', calls(('update_meal', {'meal_id': str(breakfast.pk), 'amounts': [{'item': 1, 'amount': 5}]})),
                           reply('Kaç tane?'))
        self.assertIn('kullanıcının mesajlarında yok', self.results(post)[0]['error'])

    def test_an_automatic_title_follows_its_ingredients(self):
        breakfast = self.logged('2 yumurta, 1 dilim beyaz peynir, 5 zeytin')
        self.assertEqual(breakfast.title, 'Haşlanmış yumurta, beyaz peynir, siyah zeytin')
        answer, _ = self.say('Kahvaltıda peynir yoktu', calls(('update_meal', {'meal_id': str(breakfast.pk), 'remove_items': [2]})),
                             reply('Peyniri çıkardım.'))
        breakfast.refresh_from_db()
        self.assertEqual(breakfast.title, 'Haşlanmış yumurta, siyah zeytin')
        self.assertEqual(self.card(answer)[:2], ['Haşlanmış yumurta, siyah zeytin · Bugün 08:30', 'Çıkarıldı: Beyaz peynir'])
        self.assertEqual(self.undo(answer['actions'][0]).status_code, 200)
        breakfast.refresh_from_db()
        self.assertEqual(breakfast.title, 'Haşlanmış yumurta, beyaz peynir, siyah zeytin')
        # A title of its own stays.
        Meal.objects.filter(pk=breakfast.pk).update(title='Pazar kahvaltısı')
        self.say('Zeytin 10 taneydi', calls(('update_meal', {'meal_id': str(breakfast.pk), 'amounts': [{'item': 3, 'amount': 10}]})),
                 reply('Zeytini 10 yaptım.'))
        breakfast.refresh_from_db()
        self.assertEqual((breakfast.title, breakfast.foods[2]['quantity']), ('Pazar kahvaltısı', 10))

    def test_a_plain_request_is_done_rather_than_asked_back(self):
        breakfast = self.logged('2 yumurta, 1 dilim beyaz peynir')
        # Seen live: "kahvaltıda peynir yoktu, onu çıkar" was answered with "kaydedeyim mi?".
        answer, post = self.say('Kahvaltıda peynir yoktu, onu çıkar', reply('Peyniri çıkarayım mı?'),
                                calls(('update_meal', {'meal_id': str(breakfast.pk), 'remove_items': [2]})), reply('Peyniri çıkardım.'))
        self.assertIn('onay sormadan', post.call_args_list[1].kwargs['json']['messages'][0]['content'])
        self.assertEqual(post.call_args_list[1].kwargs['json']['tool_choice'], 'required')
        self.assertEqual(answer['content'], 'Peyniri çıkardım.')
        breakfast.refresh_from_db()
        self.assertEqual(len(breakfast.foods), 1)
        # Asking which one is a real question, and a question gets an answer.
        _, post = self.say('Kahvaltıyı sil', reply('Hangisini sileyim: 08:30 mu 10:30 mu?'))
        self.assertEqual(post.call_count, 1)
        _, post = self.say('Peyniri çıkarayım mı sence?', reply('Çıkarayım mı diye sorarsan, gerek yok.'))
        self.assertEqual(post.call_count, 1)
        # A target the coach thought of is agreed on first: "yaza kadar" is no "yaz" (write).
        _, post = self.say('Yaza kadar sörfçü vücudu istiyorum', reply('Yaklaşık 77 kg mantıklı bir hedef. Bu hedefi kurayım mı?'))
        self.assertEqual(post.call_count, 1)

    def test_a_repeated_meal_lists_its_foods_in_their_measures(self):
        earlier = self.logged('1 kase yulaf, 1 su bardağı süt, 1 muz', date=str(self.today - timedelta(days=1)))
        answer, post = self.say('Dünkü kahvaltının aynısını bugün de yedim', calls(('repeat_meal', {'meal_id': str(earlier.pk)})),
                                reply('Ekledim.'))
        lines = self.card(answer)
        self.assertIn('Muz · 1 adet', lines)
        self.assertFalse([line for line in lines if AMOUNT_IN_GRAMS.search(line)])
        self.assertIn({'name': 'Muz', 'amount': '1 adet', 'grams': 118}, self.results(post)[0]['items'])

    def test_saved_meals_and_food_search_speak_in_measures(self):
        breakfast = self.logged('2 yumurta, 1 dilim beyaz peynir')
        saved, _ = tools.run_tool(self.user, 'save_meal', {'meal_id': str(breakfast.pk)}, tools.Turn(said=["Kaydedilenler'e ekle"]))
        self.assertTrue(saved['ok'], saved)
        found, _ = tools.run_tool(self.user, 'get_saved_meals', {}, tools.Turn(said=['Kayıtlı öğünlerimde ne var?']))
        self.assertEqual(found['saved_meals'][0]['items'], [{'name': 'Haşlanmış yumurta', 'amount': '2 adet'},
                                                            {'name': 'Beyaz peynir', 'amount': '1 dilim'}])
        self.assertEqual(SavedMeal.objects.filter(user=self.user).count(), 1)
        search, _ = tools.run_tool(self.user, 'find_food', {'query': 'yumurta'}, tools.Turn(said=['2 yumurta kaç kalori?']))
        egg = next(f for f in search['foods'] if f['name'] == 'Haşlanmış yumurta')
        self.assertEqual(egg['units'][0], {'unit': 'adet', 'grams': 50, 'kcal': 78})

    def test_a_dish_the_database_lacks_keeps_the_measure_it_was_eaten_in(self):
        content = meal(food('Tavuklu mantar sote', 300, 390, 36, 12, 21, amount_text='1 porsiyon'), title='Tavuklu mantar sote')
        with patch('tracker.assist.client.provider_post', side_effect=[reply(content), reply(content)]):
            draft = tasks.meal_from_text(self.user, '1 porsiyon ev yapımı tavuklu mantar sote')
        [dish] = draft['foods']
        self.assertEqual((dish['quantity'], dish['unit'], dish['grams']), (1, 'porsiyon', 300))
        response = self.client.post('/api/meals/', json.dumps({**draft, 'date': str(self.today), 'time': '19:30', 'meal_type': 'dinner',
                                                               'trace_ids': [draft['trace_id']], 'input_method': 'ai_text'}),
                                    content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        [stored] = Meal.objects.get(user=self.user).foods
        self.assertEqual(amount_label(stored), '1 porsiyon')
