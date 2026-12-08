"""The coach's number check must not turn a right number wrong (assist/confidence.py, checks.coach_facts).

REPLIES are Nemotron 3 Super answers from the 14 October 2026 model comparison
(qa/model-karsilastirma-20261014, number_bugs.json) with the context the app checked them
against. Each was right as the model wrote it, and the app showed it with a wrong number:
"protein 104 g, karbonhidrat 161 g" became "protein 161 g", "Kalan hedefin: 1280 kcal" became
the daily goal 1700, "80 kg'dan 70 kg'ya" became "70 kg'dan".
"""
import json
from unittest.mock import patch
from django.test import SimpleTestCase, TestCase, override_settings
from tracker.assist import confidence
from tracker.assist.checks import coach_record
from tracker.models import GoalHistory, Meal, Profile, User, WeightEntry
from tracker.tests.test_assist import AI, reply
from django.utils import timezone

NUTRIENTS = ('calories', 'protein', 'carbs', 'fat', 'fiber')


def day(*, goals, totals, remaining, weight, weight_source, target, tool_numbers):
    return {'today': '2026-10-14', 'daily_goals': dict(zip(NUTRIENTS, goals)), 'today_totals': dict(zip(NUTRIENTS, totals)),
            'today_remaining': dict(zip(NUTRIENTS, remaining)), 'current_weight': {'value': weight, 'source': weight_source},
            'profile': {'target_weight': target}, 'tool_numbers': tool_numbers}


REPLIES = [
    ('hedef-1-a',
     'Hedefinizi kaydettim. Güncel kilonuz 68,4 kg, hedef kilonuz 63,4 kg. Yaya kadar (yaklaşık 21 haftada) bu hedefe ulaşmak için günlük hedefleriniz: 1660 kcal, 109 g protein, 182 g karbonhidrat, 55 g yağ ve 23 g lif. Bu hedefler size uygun görünüyor mu?',
     day(goals=(1660, 109, 182, 55, 23), totals=(0, 0, 0, 0, 0), remaining=(1660, 109, 182, 55, 23),
         weight=68.4, weight_source='measurement', target=63.4, tool_numbers=[63.4, 68.4, 63.4, 0.25, 21, 10, 2027, 1660, 109, 182, 55, 23, 63.4, 68.4, 63.4, 0.25, 21, 10, 2027, 1660, 109, 182, 55, 23])),
    ('sohbet-ogun-2-a',
     'Akşam yemeğini kaydettim. 1 kase mercimek çorbası 140 kcal, 6 g protein, 19 g karbonhidrat, 4 g yağ ve 3 g lif sağladı. Bugün kalan kalorin 1560 kcal, protein 104 g, karbonhidrat 161 g, yağ 53 g ve lif 22 g. Akşam ne yemeyi planlıyorsun?',
     day(goals=(1700, 110, 180, 57, 25), totals=(140, 6, 19, 4, 3), remaining=(1560, 104, 161, 53, 22),
         weight=68.4, weight_source='measurement', target=63, tool_numbers=[74, 68, 6, 8, 4975, 9233, 3205, 4, 2, 2026, 10, 14, 20, 48, 140, 6, 19, 4, 3, 250, 20, 48, 140, 6, 19, 4, 3, 250])),
    ('plan-yedim-1-a',
     'Öğle yemeğini yendi olarak işaretledim. Bugün toplam 420 kcal, 35 g protein, 20 g karbonhidrat ve 22 g yağ aldın. Kalan hedefin: 1280 kcal, 75 g protein, 160 g karbonhidrat ve 35 g yağ.',
     day(goals=(1700, 110, 180, 57, 25), totals=(420, 35, 20, 22, 0), remaining=(1280, 75, 160, 35, 25),
         weight=68.4, weight_source='measurement', target=63, tool_numbers=[2026, 10, 14, 2, 73617, 7, 4, 412, 99, 367001, 56, 12, 30, 420, 35, 20, 22, 0, 3, 10, 0, 0, 0, 0, 0, 1700, 110, 180, 57, 25, 0, 2, 73617, 7, 4, 412, 99, 367001, 56, 2026, 10, 14, 12, 30, 420, 35, 20, 22, 0, 12, 30])),
    ('kayitli-tekrar-1-a',
     'Kayıtlı protein kahvaltını bugün de yedi olarak kaydettim. 305 kcal, 20 g protein, 14 g karbonhidrat ve 18 g yağ ekledim. Bugün toplam alımın şu şekilde: 305 kcal, 20 g protein, 14 g karbonhidrat, 18 g yağ. Kalan hedefin: 1395 kcal, 90 g protein, 166 g karbonhidrat, 39 g yağ. Başka bir öğün eklemek ister misin?',
     day(goals=(1700, 110, 180, 57, 25), totals=(305, 20, 14, 18, 2), remaining=(1395, 90, 166, 39, 23),
         weight=68.4, weight_source='measurement', target=63, tool_numbers=[75, 1, 8, 704, 40, 6, 24, 79224174, 305, 20, 14, 18, 2, 2, 5, 9, 9, 47, 4, 92, 9664, 93, 79, 2026, 10, 14, 8, 30, 305, 20, 14, 18, 2, 8, 30, 305, 20, 14, 18, 2])),
    ('gun-tamamla-1-a',
     'Bugünün değerlendirmesi: Kahvaltınızda 284 kcal, 17 g protein, 3 g karbonhidrat ve 22 g yağ tükettin. Günlük kalan kalorin 1416 kcal, protein 93 g, karbonhidrat 177 g ve yağ 35 g. Günü tamamladım.',
     day(goals=(1700, 110, 180, 57, 25), totals=(284, 17, 3, 22, 1), remaining=(1416, 93, 177, 35, 24),
         weight=68.4, weight_source='measurement', target=63, tool_numbers=[2026, 10, 14])),
    ('profil-eksik-2-a',
     'Hedefin kuruldu: 80 kg’dan 70 kg’ya 0.5 kg/hafta düşerek 20 haftada (3 Mart 2027) hedefe ulaşacaksın.\n\nGünlük hedeflerin:\n- Kalori: 1270 kcal\n- Protein: 128 g\n- Karbonhidrat: 120 g\n- Yağ: 31 g\n- Lif: 20 g\n\nBu hedefler, masa başı çalışma ve düşük aktivite seviyen göz önüne alınarak hesaplandı. İlk öğününü kaydetmek ister misin? Örneğin kahvaltını ne yedin?',
     day(goals=(1270, 128, 120, 31, 20), totals=(0, 0, 0, 0, 0), remaining=(1270, 128, 120, 31, 20),
         weight=80, weight_source='text', target=70, tool_numbers=[30, 165, 70, 80, 70, 0.5, 20, 3, 2027, 1270, 128, 120, 31, 20, 30, 165, 70, 80, 70, 0.5, 20, 3, 2027, 1270, 128, 120, 31, 20])),
    ('hedef-1-b',
     'Hedefinizi kurdum: güncel kilonuz 68,4 kg, hedef kilonuz 63,4 kg (5 kg vermek). Haftada 0,25 kg düşmek üzere 21 haftada hedefe ulaşabilirsiniz (tahmini tarih: 10 Mart 2027). Günlük hedefleriniz: 1660 kcal, 109 g protein, 182 g karbonhidrat, 55 g yağ ve 23 g lif. İsterseniz profilinizi güncelleyebilir veya öğün kaydı yapabilirsiniz.',
     day(goals=(1660, 109, 182, 55, 23), totals=(0, 0, 0, 0, 0), remaining=(1660, 109, 182, 55, 23),
         weight=68.4, weight_source='measurement', target=63.4, tool_numbers=[63.4, 68.4, 63.4, 0.25, 21, 10, 2027, 1660, 109, 182, 55, 23, 63.4, 68.4, 63.4, 0.25, 21, 10, 2027, 1660, 109, 182, 55, 23])),
    ('sohbet-ogun-2-b',
     'Akşam yemeğini kaydettim. 1 kase mercimek çorbası 140 kcal, 6 g protein, 19 g karbonhidrat, 4 g yağ ve 3 g lif sağladı. Bugün kalan kalorin 1560 kcal, protein 104 g, karbonhidrat 161 g, yağ 53 g ve lif 22 g. Akşam ne yemeyi planlıyorsun?',
     day(goals=(1700, 110, 180, 57, 25), totals=(140, 6, 19, 4, 3), remaining=(1560, 104, 161, 53, 22),
         weight=68.4, weight_source='measurement', target=63, tool_numbers=[74, 68, 6, 8, 4975, 9233, 3205, 4, 2, 2026, 10, 14, 20, 48, 140, 6, 19, 4, 3, 250, 20, 48, 140, 6, 19, 4, 3, 250])),
    ('kaydettin-mi-1-b',
     'Öğle yemeğini kaydettim. 1 kase mercimek çorbası 140 kcal, 6 g protein, 19 g karbonhidrat, 4 g yağ ve 3 g lif içeriyor. Kalan kalorin 1560 kcal, protein 104 g, karbonhidrat 161 g, yağ 53 g ve lif 22 g.',
     day(goals=(1700, 110, 180, 57, 25), totals=(140, 6, 19, 4, 3), remaining=(1560, 104, 161, 53, 22),
         weight=68.4, weight_source='measurement', target=63, tool_numbers=[7, 7230, 48, 430, 973, 33, 78, 116, 2026, 10, 14, 13, 0, 140, 6, 19, 4, 3, 250, 13, 0, 140, 6, 19, 4, 3, 250])),
    ('kaydettin-mi-2-b',
     'Evet, öğle yemeğini kaydettim. 1 kase mercimek çorbası 140 kcal, 6 g protein, 19 g karbonhidrat, 4 g yağ ve 3 g lif içeriyor. Kalan kalorin 1560 kcal, protein 104 g, karbonhidrat 161 g, yağ 53 g ve lif 22 g.',
     day(goals=(1700, 110, 180, 57, 25), totals=(140, 6, 19, 4, 3), remaining=(1560, 104, 161, 53, 22),
         weight=68.4, weight_source='measurement', target=63, tool_numbers=[])),
    ('kayitli-tekrar-1-b',
     'Kayıtlı protein kahvaltını bugün için yedi olarak ekledim. 305 kcal, 20g protein, 14g karbonhidrat ve 18g yağ içeriyor. Bugünün kalan hedefin: 1395 kcal, 90g protein, 166g karbonhidrat ve 39g yağ. Başka bir öğün eklemek ister misin?',
     day(goals=(1700, 110, 180, 57, 25), totals=(305, 20, 14, 18, 2), remaining=(1395, 90, 166, 39, 23),
         weight=68.4, weight_source='measurement', target=63, tool_numbers=[72078, 49, 4, 8, 9603, 566513158694, 305, 20, 14, 18, 2, 5852, 1, 7, 4, 65, 9, 560, 3885, 2026, 10, 14, 8, 30, 305, 20, 14, 18, 2, 8, 30, 305, 20, 14, 18, 2])),
    ('profil-eksik-2-b',
     "Hedefin kuruldu: 80 kg'den 70 kg'a 0.5 kg/hafta ile inmek, yaklaşık 20 haftada (3 Mart 2027) ulaşılacak.\n\nGünlük hedeflerin:\n- Kalori: 1270 kcal\n- Protein: 128 g\n- Karbonhidrat: 120 g\n- Yağ: 31 g\n- Lif: 20 g\n\nBu hedefler, masa başı çalışman ve düşük aktivite seviyen göz önüne alınarak hesaplandı. İlk öğününü kaydetmek ister misin? Örneğin kahvaltını ne yedin?",
     day(goals=(1270, 128, 120, 31, 20), totals=(0, 0, 0, 0, 0), remaining=(1270, 128, 120, 31, 20),
         weight=80, weight_source='text', target=70, tool_numbers=[30, 165, 70, 80, 70, 0.5, 20, 3, 2027, 1270, 128, 120, 31, 20, 30, 165, 70, 80, 70, 0.5, 20, 3, 2027, 1270, 128, 120, 31, 20])),
]


class RightRepliesStayTests(SimpleTestCase):
    def test_every_right_reply_of_the_comparison_is_shown_as_written(self):
        for name, said, context in REPLIES:
            # Without this turn's tool numbers too: the words alone must keep the numbers.
            for given in (context, {**context, 'tool_numbers': []}):
                with self.subTest(name, tool_numbers=bool(given['tool_numbers'])):
                    record, shown = coach_record(said, given)
                    self.assertEqual(shown, said)
                    self.assertEqual(record['fallbacks'], [])
                    self.assertFalse(any(c['level'] == 'fail' for c in record['checks']), record['checks'])


REMAINING = day(goals=(1700, 110, 180, 57, 25), totals=(140, 6, 19, 4, 3), remaining=(1560, 104, 161, 53, 22),
                weight=68.4, weight_source='measurement', target=63, tool_numbers=[])


class ListItemTests(SimpleTestCase):
    def test_a_nutrient_word_names_the_number_of_its_own_item_in_either_order(self):
        for said in ('Kalan kalorin 1560 kcal, protein 104 g, karbonhidrat 161 g ve lif 22 g.',
                     'Kalan kalorin 1560 kcal, 104 g protein, 161 g karbonhidrat ve 22 g lif.',
                     'Kalan: 1560 kcal, 104 g protein, 53 g yağ.'):
            with self.subTest(said):
                record, shown = coach_record(said, REMAINING)
                self.assertEqual(shown, said)
                self.assertFalse(record['needs_review'])

    def test_a_wrong_remainder_in_a_list_is_still_corrected(self):
        record, shown = coach_record('Kalan kalorin 1700 kcal, protein 110 g, karbonhidrat 161 g ve yağ 53 g.', REMAINING)
        self.assertEqual(shown, 'Kalan kalorin 1560 kcal, protein 104 g, karbonhidrat 161 g ve yağ 53 g.')
        self.assertEqual([(c['field'], c['ai'], c['used']) for c in record['fallbacks']],
                         [('remaining_calories', 1700, 1560), ('remaining_protein', 110, 104)])
        self.assertTrue(record['needs_review'])

    def test_what_is_left_of_the_goal_is_the_remainder_not_the_goal(self):
        context = {**REMAINING, 'today_remaining': {'calories': 1280, 'protein': 75}}
        self.assertEqual(coach_record('Kalan hedefin: 1280 kcal, 75 g protein.', context)[1], 'Kalan hedefin: 1280 kcal, 75 g protein.')
        # The daily goal written where what is left is meant is the stale number put right.
        record, shown = coach_record('Kalan hedefin: 1700 kcal, 110 g protein.', context)
        self.assertEqual(shown, 'Kalan hedefin: 1280 kcal, 75 g protein.')
        # A goal in its own item stays the goal.
        self.assertEqual(coach_record('Günlük hedefin 1700 kcal, kalan 1280 kcal.', context)[1], 'Günlük hedefin 1700 kcal, kalan 1280 kcal.')

    def test_a_verb_that_ends_the_list_speaks_for_its_items(self):
        # Super in the super-fix run: 1416 (what was left) became the goal 1700.
        context = {**REMAINING, 'today_remaining': {'calories': 1416, 'protein': 93, 'carbs': 177, 'fat': 35}}
        said = 'Günlük hedefine karşı 1416 kcal, 93 g protein, 177 g karbonhidrat ve 35 g yağ kaldı.'
        record, shown = coach_record(said, context)
        self.assertEqual(shown, said)
        self.assertFalse(record['needs_review'])
        # A sentence that only ends in a verb is no list of what is left (Glimmer: 284 kcal eaten became 1416).
        said = 'Bugün sadece kahvaltı kayıtlı, 284 kcal ve 17 g protein ile günlük hedeflerinin çok altında kaldın.'
        self.assertEqual(coach_record(said, context)[1], said)
        # A wrong bare item before the verb is put right.
        self.assertEqual(coach_record('Hâlâ 1416 kcal, 110 g protein ve 35 g yağ kaldı.', context)[1],
                         'Hâlâ 1416 kcal, 93 g protein ve 35 g yağ kaldı.')

    def test_a_neighbouring_items_keyword_does_not_name_a_weight(self):
        context = {'current_weight': {'value': 68.4, 'source': 'measurement'}, 'profile': {'target_weight': 63.4}}
        said = 'Güncel kilonuz 68,4 kg, hedef kilonuz 63,4 kg (5 kg vermek).'
        self.assertEqual(coach_record(said, context)[1], said)
        record, shown = coach_record('Güncel kilonuz 70 kg, hedef kilonuz 60 kg.', context)
        self.assertEqual(shown, 'Güncel kilonuz 68,4 kg, hedef kilonuz 63,4 kg.')

    def test_a_weight_from_is_the_current_one_and_a_weight_to_the_target(self):
        context = {'current_weight': {'value': 80, 'source': 'text'}, 'profile': {'target_weight': 70}}
        for said in ("Hedefin kuruldu: 80 kg’dan 70 kg’ya 0.5 kg/hafta düşerek 20 haftada ulaşacaksın.",
                     "Hedefin kuruldu: 80 kg'den 70 kg'a inmek.", 'Hedefin: 80 kilodan 70 kiloya.'):
            with self.subTest(said):
                record, shown = coach_record(said, context)
                self.assertEqual(shown, said)
                self.assertFalse(record['needs_review'])
                self.assertEqual({c['key'] for c in record['checks']}, {'claim:weight', 'claim:target_weight'})
        # A direction alone does not decide enough to rewrite: the number stays, marked for review.
        record, shown = coach_record("Hedefin kuruldu: 85 kg’dan 70 kg’ya.", context)
        self.assertEqual(shown, "Hedefin kuruldu: 85 kg’dan 70 kg’ya.")
        self.assertTrue(record['needs_review'])
        self.assertEqual(record['fallbacks'], [])

    def test_an_unsure_match_is_marked_for_review_and_left_as_written(self):
        # "öğle yemeğin 600 kcal" is not a bare item of the "kalan" list.
        record, shown = coach_record('Kalan kalorin 1560 kcal, öğle yemeğin için 600 kcal ayır.', REMAINING)
        self.assertEqual(shown, 'Kalan kalorin 1560 kcal, öğle yemeğin için 600 kcal ayır.')
        self.assertTrue(record['needs_review'])
        self.assertEqual(record['fallbacks'], [])
        # Two keywords for different values in one item: no rewrite either.
        facts = [confidence.Fact('a', 'Kalan kalori', 1450, 'kcal', r'kalan'), confidence.Fact('b', 'Bugünkü kalori', 350, 'kcal', r'aldığın')]
        checks, corrected, corrections = confidence.check_claims('Aldığın ile kalanın toplamı 900 kcal.', facts)
        self.assertEqual((corrected, corrections), ('Aldığın ile kalanın toplamı 900 kcal.', []))
        self.assertEqual([(c['score'], c.get('review')) for c in checks], [(None, True)])

    def test_a_change_of_the_daily_goal_is_not_an_unsafe_daily_amount(self):
        # Seen in the super-fix run: "200 kcal azaltmak" became "1700 kcal azaltmak".
        said = 'Kalori hedefini 200 kcal azaltmak için taslak hazırladım: günlük kalori hedefi 1500 kcal. Karttan onaylayarak kaydedebilirsin.'
        record, shown = coach_record(said, REMAINING)
        self.assertEqual(shown, said)
        self.assertNotIn('safety:calories', [c['key'] for c in record['checks']])
        # Unsafe advice is still put right.
        self.assertEqual(coach_record('Günlük 900 kcal ye.', REMAINING)[1], 'Günlük 1700 kcal ye.')

    def test_quotes_shares_ranges_and_past_weights_are_not_records(self):
        # Replies of the comparison runs the old check also turned wrong.
        weight = {'current_weight': {'value': 68.4, 'source': 'measurement'}, 'profile': {'target_weight': 63},
                  'daily_goals': {'calories': 1700}, 'today_remaining': {'calories': 1416}}
        for said in ('Kullanıcının belirlediği "3 ayda 6 kilo" hedefine göre hesapladım.',
                     'Sağlıklı bir hedef kilo aralığı **54–68 kg** olur.',
                     'Kahvaltın 383 kcal verdi; günlük hedeflerin %22 kalori, %13 protein.',
                     'Son ölçümün 10 Ekim’de 67,2 kg idi.',
                     'Profilinizde güncel kilo 68.0 kg olarak görünüyor.'):
            with self.subTest(said):
                record, shown = coach_record(said, weight)
                self.assertEqual(shown, said)
                self.assertEqual(record['fallbacks'], [])

    def test_what_was_left_on_another_day_is_not_todays_remainder(self):
        # Ultra in the comparison: asked about 13 October on the 14th, "kalan 1317 kcal" became today's 1416.
        context = {**REMAINING, 'today': '2026-10-14', 'today_remaining': {'calories': 1416, 'protein': 93}}
        said = ("13 Ekim'de yalnız kahvaltı kayıtlı: yulaf ezmesi (383 kcal, 14 g protein). "
                'Günlük hedef 1700 kcal, 110 g protein; kalan 1317 kcal ve 96 g protein.')
        record, shown = coach_record(said, context)
        self.assertEqual(shown, said)
        self.assertEqual(record['fallbacks'], [])
        for said in ('Dün kalan 1317 kcal idi.', 'Cuma günü 1317 kcal hakkın kalmıştı.'):
            with self.subTest(said):
                self.assertEqual(coach_record(said, context)[1], said)
        # A weekday written with the date belongs to it, even when it is today's weekday (the 14th was a Wednesday).
        said = "13 Ekim Çarşamba günü 383 kcal aldın. Hala 1317 kcal ve 18 g lif kalan."
        self.assertEqual(coach_record(said, context)[1], said)
        # Back to today, today's remainder is checked again; today's date counts as today.
        self.assertEqual(coach_record("13 Ekim'de 900 kcal aldın. Bugün kalan 1317 kcal.", context)[1],
                         "13 Ekim'de 900 kcal aldın. Bugün kalan 1416 kcal.")
        self.assertEqual(coach_record("14 Ekim için kalan 1317 kcal.", context)[1], '14 Ekim için kalan 1416 kcal.')
        # The daily goal does not change with the day.
        self.assertEqual(coach_record("13 Ekim'de günlük hedefin 1500 kcal.", context)[1], "13 Ekim'de günlük hedefin 1700 kcal.")

    def test_a_keyword_names_the_number_next_to_it_not_one_further_on(self):
        # Super in the live run: "96 g daha protein" (what is left) became the goal 110.
        context = {**REMAINING, 'today_remaining': {'calories': 1317, 'protein': 96}}
        said = 'Protein alımın 14 g, hedefin 110 g olduğu için 96 g daha protein alman gerekiyor.'
        record, shown = coach_record(said, context)
        self.assertEqual(shown, said)
        self.assertEqual([(c['key'], c['score']) for c in record['checks']], [('claim:remaining_protein', 1.0)])
        self.assertEqual(coach_record('Hedefin 110 g olduğu için 80 g daha protein alman gerekiyor.', context)[1],
                         'Hedefin 110 g olduğu için 96 g daha protein alman gerekiyor.')

    def test_the_total_of_a_suggested_menu_is_not_what_was_eaten_today(self):
        # Super in the live run: "Toplam: yaklaşık 500 kcal, 47 g protein" became "0 kcal, 0 g protein".
        context = {**REMAINING, 'today_totals': {'calories': 0, 'protein': 0}}
        said = 'Akşam için: mercimek çorbası, ızgara tavuk.\nToplam: yaklaşık 500 kcal, 47 g protein.'
        self.assertEqual(coach_record(said, context)[1], said)
        # Today's total is still checked.
        self.assertEqual(coach_record('Bugün toplam 500 kcal aldın.', context)[1], 'Bugün toplam 0 kcal aldın.')
        self.assertEqual(coach_record('Bugünkü toplam 500 kcal.', context)[1], 'Bugünkü toplam 0 kcal.')

    def test_the_tool_numbers_and_differences_still_stay(self):
        context = {**REMAINING, 'tool_numbers': [383]}
        self.assertEqual(coach_record('Kalan kalorin 383 kcal.', context)[1], 'Kalan kalorin 383 kcal.')
        self.assertEqual(coach_record('Kalan kalorini 200 kcal azalttım.', REMAINING)[1], 'Kalan kalorini 200 kcal azalttım.')


# 21 October 2026, Nemotron 3.5 Super VL: goal 1.660 kcal, 1.717 kcal eaten. "Bugün kalan kalorin -57 kcal"
# was shown as "--57 kcal", and the card said both "Kalan kalori 57 → -57" and "Günlük kalori hedefi 57 → 1.660".
OVER = day(goals=(1660, 109, 182, 55, 23), totals=(1717, 90, 200, 50, 20), remaining=(-57, 19, -18, 5, 3),
           weight=68.4, weight_source='measurement', target=63.4, tool_numbers=[])


class OverTheGoalTests(SimpleTestCase):
    def test_a_negative_remainder_keeps_its_one_sign(self):
        for said in ('Bugün kalan kalorin -57 kcal.', 'Bugün kalan kalorin −57 kcal.', 'Kalan kalorin -57 kcal, karbonhidrat -18 g.'):
            with self.subTest(said):
                record, shown = coach_record(said, OVER)
                self.assertEqual(shown, said)
                self.assertEqual(record['fallbacks'], [])
        # A remainder written without its sign, or a wrong one, is put right once.
        for said in ('Bugün kalan kalorin 57 kcal.', 'Bugün kalan kalorin -120 kcal.'):
            with self.subTest(said):
                record, shown = coach_record(said, OVER)
                self.assertEqual(shown, 'Bugün kalan kalorin -57 kcal.')
                self.assertEqual([c['field'] for c in record['fallbacks']], ['remaining_calories'])

    def test_what_goes_over_the_goal_is_one_record_not_the_daily_goal(self):
        for said in ('Bugün kalan kalorin -57 kcal, yani günlük hedefini 57 kcal geçtin.',
                     'Günlük hedefin 1.660 kcal, bugün 1.717 kcal aldın; hedefini 57 kcal geçtin.',
                     'Bugün hedefini 57 kcal aştın.', 'Bugün 57 kcal fazla aldın.', 'Hedefinin 57 kcal üzerindesin.',
                     'Karbonhidratta hedefini 18 g geçtin.'):
            with self.subTest(said):
                record, shown = coach_record(said, OVER)
                self.assertEqual(shown, said)
                self.assertEqual(record['fallbacks'], [])
                self.assertFalse(any(c['level'] == 'fail' for c in record['checks']), record['checks'])
        # An overshoot that fits no record is left as written for review, never made the daily goal.
        record, shown = coach_record('Hedefini 120 kcal geçtin.', OVER)
        self.assertEqual(shown, 'Hedefini 120 kcal geçtin.')
        self.assertEqual(record['fallbacks'], [])
        self.assertTrue(record['needs_review'])

    def test_ranges_and_list_dashes_are_not_minus_signs(self):
        for said in ('Sağlıklı kilo aralığın 54-68 kg.', 'Günlük hedeflerin:\n- Kalori: 1660 kcal\n- Protein: 109 g'):
            with self.subTest(said):
                record, shown = coach_record(said, OVER)
                self.assertEqual(shown, said)
                self.assertEqual(record['fallbacks'], [])


@override_settings(**AI, AI_RATE_LIMIT_PER_MINUTE=1000, AI_RATE_LIMIT_PER_HOUR=10000)
class CoachReplyTests(TestCase):
    def test_the_coach_shows_a_right_list_of_what_is_left_as_written(self):
        user = User.objects.create_user(username='sayi@example.invalid', email='sayi@example.invalid')
        Profile.objects.create(user=user, target_weight=63)
        WeightEntry.objects.create(user=user, date=timezone.localdate(), weight=68.4)
        today = timezone.localdate()
        GoalHistory.objects.create(user=user, date=today, calories=1700, protein=110, carbs=180, fat=57, fiber=25, method='x', details={})
        Meal.objects.create(user=user, date=today, time='13:00', meal_type='lunch', title='Mercimek çorbası',
                            calories=140, protein=6, carbs=19, fat=4, fiber=3)
        self.client.force_login(user)
        said = 'Kalan kalorin 1560 kcal, protein 104 g, karbonhidrat 161 g, yağ 53 g ve lif 22 g.'
        with patch('tracker.assist.client.provider_post', return_value=reply(said)):
            response = self.client.post('/api/ai/chat/', json.dumps({'message': 'Ne kadar kaldı?'}), content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['messages'][-1]['content'], said)
        self.assertFalse(response.json()['check']['needs_review'])

    def test_the_coach_shows_a_day_over_the_goal_as_written(self):
        user = User.objects.create_user(username='asim@example.invalid', email='asim@example.invalid')
        Profile.objects.create(user=user, target_weight=63.4)
        today = timezone.localdate()
        GoalHistory.objects.create(user=user, date=today, calories=1660, protein=109, carbs=182, fat=55, fiber=23, method='x', details={})
        Meal.objects.create(user=user, date=today, time='13:00', meal_type='lunch', title='Öğle', calories=900, protein=50, carbs=100, fat=30, fiber=10)
        Meal.objects.create(user=user, date=today, time='19:00', meal_type='dinner', title='Akşam', calories=817, protein=40, carbs=100, fat=20, fiber=10)
        self.client.force_login(user)
        said = 'Bugün kalan kalorin -57 kcal, yani günlük hedefini 57 kcal geçtin.'
        with patch('tracker.assist.client.provider_post', return_value=reply(said)):
            response = self.client.post('/api/ai/chat/', json.dumps({'message': 'Ne kadar kaldı?'}), content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['messages'][-1]['content'], said)
        self.assertEqual(response.json()['check']['fallbacks'], [])
