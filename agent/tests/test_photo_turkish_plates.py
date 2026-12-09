"""Real Turkish plates (Wikimedia Commons, 2026-12-03 bench in qa/20261203-turk-tabak) through the photo path.

On live meal_photo.v8 a sliced pide came back as one row per slice until the list was full, twice, and the photo
failed as unreadable; rows named by their cut ("Domates dilimi", "Kaşar peyniri dilimi", "Sucuk dilimi") matched
no record and stayed unverified AI guesses; and carrot slices on a breakfast plate ("Havuç dilimi", the name of a
baklava) became 200 kcal of baklava from the database.
"""
from django.test import SimpleTestCase
from tracker.assist import registry
from tracker.assist.tasks import without_unsure_rice
from tracker.assist.verify import verify_foods
from tracker.tests.test_assist import food


def decided(*foods):
    items, check = verify_foods(list(foods), photo=True)
    return [(item['name'], round(item['calories']), row['decision'], (row.get('candidate') or {}).get('name'))
            for item, row in zip(items, check['items'])]


class CutNamesTests(SimpleTestCase):
    def test_a_food_named_by_its_cut_is_that_food(self):
        rows = decided(food('Domates dilimi', 60, 11, .5, 2.3, .1, cooking_state='raw'),
                       food('Kaşar peyniri dilimi', 20, 72, 5, 0, 5.6),
                       food('Sucuk dilimleri', 30, 135, 6, 0, 12))
        self.assertEqual([(row[2], row[3]) for row in rows],
                         [('ai_checked', 'Domates'), ('ai_checked', 'Kaşar peyniri'), ('ai_checked', 'Sucuk')])

    def test_carrot_slices_are_carrots_and_the_baklava_stays_a_baklava(self):
        self.assertEqual(decided(food('Havuç dilimi', 50, 20, .5, 4.5, .1, cooking_state='raw'))[0][2:],
                         ('ai_checked', 'Havuç'))
        self.assertEqual(decided(food('Havuç dilimi', 70, 300, 4, 33, 17))[0][3], 'Baklava (fıstıklı / cevizli)')

    def test_names_seen_on_real_plates_reach_their_records(self):
        rows = decided(food('Lavaş ekmek', 70, 195, 6, 39, 1.4), food('Döner kebap', 150, 360, 28, 4, 25))
        self.assertEqual([row[3] for row in rows], ['Lavaş', 'Et döner (porsiyon eti)'])


class PhotoPromptTests(SimpleTestCase):
    def test_the_photo_prompt_keeps_a_dish_whole_and_its_pieces_in_one_row(self):
        text = registry.prompt(registry.TASKS['meal_photo'].prompt)
        self.assertIn('Aynı yiyeceğin bütün parçaları TEK satırdır', text)
        self.assertIn('Tabakta dilimlenmiş olarak duran bir pide "1 adet" pidedir', text)
        self.assertIn('ayrı yağ, sos veya hamur satırı yazma', text)
        self.assertIn('gözlemedir; pide değildir', text)


class WhiteDrinkTests(SimpleTestCase):
    def names(self, *foods):
        from tracker.assist.tasks import white_drink_is_ayran
        return [food['name'] for food in white_drink_is_ayran({'status': 'ok', 'foods': list(foods)})['foods']]

    def test_a_white_drink_beside_a_savory_main_is_ayran(self):
        milk = food('Süt', 200, 122, 6.4, 9.4, 6.6)
        self.assertEqual(self.names(food('Menemen', 250, 254, 12, 8, 18), milk), ['Menemen', 'Ayran'])
        # The butter on an İskender is no breakfast.
        self.assertEqual(self.names(food('İskender kebap', 300, 612, 30, 46, 34), food('Tereyağı', 5, 36, 0, 0, 4),
                                    {**milk, 'name': 'Tam yağlı süt'}), ['İskender kebap', 'Tereyağı', 'Ayran'])

    def test_milk_stays_milk_at_breakfast_with_a_dessert_and_on_its_own(self):
        milk = food('Süt', 200, 122, 6.4, 9.4, 6.6)
        self.assertEqual(self.names(food('Omlet', 100, 187, 12, 1, 14), food('Beyaz peynir', 30, 80, 5, 0, 6), milk)[-1], 'Süt')
        self.assertEqual(self.names(food('Künefe', 150, 518, 10, 60, 26), milk)[-1], 'Süt')
        self.assertEqual(self.names(milk), ['Süt'])
        self.assertEqual(self.names(food('Mercimek çorbası', 250, 140, 7, 20, 4), food('Sütlü kahve', 200, 60, 3, 5, 3))[-1],
                         'Sütlü kahve')


class PhotoCountTests(SimpleTestCase):
    """The larger 2026-12-04 bench: one whole lahmacun came back as "1 adet", 400 g (1200 kcal), and the model's
    filler rows ("null", "Boş", "Şerbet" 0 g) reached the draft."""

    def test_grams_far_from_the_models_own_count_follow_the_count(self):
        items, check = verify_foods([food('Lahmacun', 400, 1200, 48, 140, 44, amount_text='1 adet')], photo=True)
        self.assertEqual((items[0]['grams'], check['items'][0]['decision']), (140, 'database'))
        self.assertIn('Adet sayısı kullanıldı', check['items'][0]['warning'])

    def test_a_large_piece_within_twice_the_record_stays_the_models(self):
        items, _ = verify_foods([food('Kıymalı pide', 450, 1116, 50, 130, 42, amount_text='1 adet')], photo=True)
        self.assertEqual(items[0]['grams'], 450)

    def test_filler_rows_are_dropped(self):
        from tracker.assist.tasks import without_placeholders
        rows = [food('Künefe', 120, 430, 8, 40, 26), food('null', 0, 0, 0, 0, 0), food('Boş', 0, 0, 0, 0, 0),
                food('Şerbet', 0, 0, 0, 0, 0), food('Su', 200, 0, 0, 0, 0, amount_text='1 bardak')]
        self.assertEqual([row['name'] for row in without_placeholders({'status': 'ok', 'foods': rows})['foods']],
                         ['Künefe', 'Su'])

    def test_the_photo_prompt_adds_no_habitual_side(self):
        text = registry.prompt(registry.TASKS['meal_photo'].prompt)
        self.assertIn('tek bir kase veya tabak görünüyorsa sonuç tek satırdır', text)
        self.assertIn('musakka ve menemen kendi kabında tek satırdır; sonuç yalnız o yemektir', text)
        self.assertIn("bir adedi 120–150 g'dır", text)

    def test_rice_the_model_is_unsure_of_is_dropped(self):
        # meal_photo.v15 on a lone türlü: "Türlü ve pilav", the rice at the model's lowest confidence.
        answer = {'status': 'ok', 'title': 'Türlü ve pilav', 'foods': [
            {'name': 'Türlü', 'grams': 250, 'calories': 180, 'confidence': .5},
            {'name': 'Pirinç pilavı', 'grams': 250, 'calories': 120, 'confidence': .5}]}
        self.assertEqual([f['name'] for f in without_unsure_rice(answer)['foods']], ['Türlü'])

    def test_rice_seen_on_the_plate_and_rice_dishes_stay(self):
        seen = {'status': 'ok', 'foods': [{'name': 'Adana kebabı', 'grams': 160, 'confidence': .7},
                                          {'name': 'Pirinç pilavı (tereyağlı)', 'grams': 200, 'confidence': .7}]}
        self.assertEqual(len(without_unsure_rice(seen)['foods']), 2)
        dishes = {'status': 'ok', 'foods': [{'name': 'Nohutlu pilav', 'grams': 250, 'confidence': .5},
                                            {'name': 'Kuzu et', 'grams': 100, 'confidence': .5}]}
        self.assertEqual(len(without_unsure_rice(dishes)['foods']), 2)
        alone = {'status': 'ok', 'foods': [{'name': 'Pilav', 'grams': 200, 'confidence': .4}]}
        self.assertEqual(len(without_unsure_rice(alone)['foods']), 1)

    def test_dish_cues_do_not_name_the_wrong_dish(self):
        # The model copies dish names it reads: "X is not karnıyarık" made it write karnıyarık.
        text = registry.prompt(registry.TASKS['meal_photo'].prompt)
        for wrong in ('İskender değildir', 'karnıyarık değildir', 'Adana kebap değildir', 'mercimek değildir',
                      'Patlıcan değildir', 'kuru fasulye görünüyorsa'):
            self.assertNotIn(wrong, text)
