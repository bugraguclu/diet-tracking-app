import io
import json
import re
from datetime import timedelta
from unittest.mock import patch
import httpx
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from PIL import Image
from tracker.assist import client, registry
from tracker.assist.schema import SchemaError, conform
from tracker.assist.verify import check
from tracker.management.commands.runworker import process_one
from tracker.models import (AnalysisJob, ChatMessage, EntryTrace, GoalHistory, HabitCheck, Meal, PersonalGoal, Photo,
                            Profile, User, WeightEntry)
from tracker.services import APIError
from tracker.tests.feature_flags import habits_enabled

# The structured output mode is pinned: the client falls back to the environment, and the server's
# .env (read by the release test run) sets json_schema.
AI = {'NVIDIA_API_KEY': 'test-only', 'NVIDIA_CHAT_MODEL': 'test-chat', 'NVIDIA_VISION_MODEL': 'test-vision',
      'AI_STRUCTURED_OUTPUT': 'nvext'}
URL = 'https://integrate.api.nvidia.com/v1/chat/completions'


def reply(content, status=200):
    body = {'choices': [{'message': {'content': content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)}}]}
    return httpx.Response(status, json=body if status == 200 else {'error': 'x'}, request=httpx.Request('POST', URL))


def food(name, grams, calories, protein, carbs, fat, **extra):
    return {'name': name, 'match_name': extra.pop('match_name', name), 'grams': grams, 'calories': calories, 'protein': protein,
            'carbs': carbs, 'fat': fat, 'fiber': extra.pop('fiber', None), 'protein_origin': 'unknown', 'quality': 'unknown',
            'cooking_state': 'cooked', 'confidence': extra.pop('confidence', .8), **extra}


def meal(*foods, **extra):
    return {'status': 'ok', 'message': None, 'title': extra.get('title', 'Öğün'), 'portion': '1 tabak', 'meal_type_hint': 'lunch',
            'foods': list(foods), 'notes': None, 'questions': extra.get('questions', [])}


def photo_bytes():
    image = io.BytesIO()
    Image.new('RGB', (40, 30), 'white').save(image, format='JPEG')
    return image.getvalue()


class SchemaTests(SimpleTestCase):
    def test_short_starters_accept_precomputed_dashboard_data_without_queries(self):
        from tracker.assist.tasks import starters
        summary = {'profile': {'age': 30, 'sex': 'female', 'height': 165, 'weight': 68,
                               'activity': 'light', 'goal': 'maintain'},
                   'today_remaining': {'calories': 1450, 'protein': 102},
                   'logged_days': 3, 'habits': False}
        self.assertEqual(starters(None, summary),
                         ['Akşam ne yiyeyim?', 'Proteinimi nasıl tamamlarım?', 'Son iki haftam nasıl geçti?'])

    def test_prompts_and_schemas_load_for_every_task(self):
        for task in registry.TASKS.values():
            self.assertTrue(registry.prompt(task.prompt))
            if task.schema:
                self.assertEqual(registry.schema(task.schema)['type'], 'object')
            self.assertTrue(registry.prompt(task.system))
            self.assertIn(task.system, task.version)

    def test_the_photo_prompt_gives_no_amount_to_copy(self):
        # The vision model wrote the old example amount on every food: "1 su bardağı" chickpeas, cucumber and
        # bulgur, "1 dilim" grilled chicken. A food's amount follows its kind, never a quoted example.
        from tracker.food_catalog import normalized
        from tracker.quick_entry import LEADING
        prompt = registry.prompt(registry.TASKS['meal_photo'].prompt)
        foods = prompt[prompt.index('Her bileşen için:'):prompt.index('Öğün düzeyinde:')]
        for quoted in re.findall(r'"([^"]+)"', foods):
            found = LEADING.fullmatch(normalized(quoted))
            self.assertFalse(found and found['unit'], quoted)

    def test_the_photo_prompt_asks_only_for_measures_the_app_reads(self):
        from tracker.food_catalog import UNIT_LABELS, normalized
        from tracker.quick_entry import UNIT_PATTERN, UNIT_WORDS
        prompt = registry.prompt(registry.TASKS['meal_photo'].prompt)
        rule = normalized(next(line for line in prompt.splitlines() if line.startswith('- amount_text:')).split(';', 1)[1])
        units = {UNIT_WORDS[word] for word in re.findall(rf'(?<!\w)(?:{UNIT_PATTERN})(?!\w)', rule)}
        # "bardak" is read as a glass of the drink (su bardağı); every other measure is one the catalog has.
        self.assertLessEqual(units - {'bardak'}, set(UNIT_LABELS))
        self.assertLessEqual({'adet', 'dilim', 'porsiyon', 'kase', 'fincan', 'yemek_kasigi'}, units)
        self.assertNotIn('su_bardagi', units)  # named, it was written on solid food again

    def test_model_drift_is_repaired_or_reported(self):
        schema = registry.schema('meal.v1')
        value = conform(meal({**food('Ayran', '200', '72,0', 3.4, 5, 3.6), 'extra': 'x'}), schema)
        self.assertEqual(value['foods'][0]['calories'], 72.0)
        self.assertNotIn('extra', value['foods'][0])
        with self.assertRaises(SchemaError) as ctx:
            conform({'status': 'ok', 'title': 'x', 'foods': [{'name': 'a'}]}, schema)
        self.assertTrue(any('grams' in error for error in ctx.exception.errors))
        with self.assertRaises(SchemaError):
            conform({**meal(), 'status': 'maybe'}, schema)


@override_settings(**AI)
class ClientTests(TestCase):
    def test_structured_output_is_requested_and_checked(self):
        with patch('tracker.assist.client.provider_post', return_value=reply(meal(food('Ayran', 200, 72, 3.4, 5, 3.6)))) as post:
            result, meta = client.run('meal_text', '1 bardak ayran')
        body = post.call_args.kwargs['json']
        self.assertEqual(body['model'], 'test-chat')
        self.assertEqual(body['nvext']['guided_json']['properties']['status']['enum'], ['ok', 'not_food', 'unclear'])
        self.assertIn('YANIT ŞEMASI', body['messages'][0]['content'])
        self.assertEqual(result['foods'][0]['name'], 'Ayran')
        self.assertEqual(meta['prompt_version'], 'meal_text.v6+meal_text.v3+system.v1')

    def test_models_without_guided_output_are_retried_plainly(self):
        client._NO_GUIDED.clear()
        responses = [reply('', 400), reply(meal())]
        with patch('tracker.assist.client.provider_post', side_effect=responses) as post:
            client.run('meal_text', 'x')
        self.assertIn('nvext', post.call_args_list[0].kwargs['json'])
        self.assertNotIn('nvext', post.call_args_list[1].kwargs['json'])
        client._NO_GUIDED.clear()

    @override_settings(AI_STRUCTURED_OUTPUT='json_schema')
    def test_json_schema_mode_uses_response_format_and_is_retried_plainly(self):
        client._NO_GUIDED.clear()
        with patch('tracker.assist.client.provider_post', side_effect=[reply('', 400), reply(meal())]) as post:
            client.run('meal_text', 'x')
        first, second = (call.kwargs['json'] for call in post.call_args_list)
        self.assertNotIn('nvext', first)
        self.assertEqual(first['response_format']['type'], 'json_schema')
        self.assertEqual(first['response_format']['json_schema']['name'], 'meal_text_v3')
        self.assertTrue(first['response_format']['json_schema']['strict'])
        self.assertEqual(first['response_format']['json_schema']['schema']['properties']['status']['enum'], ['ok', 'not_food', 'unclear'])
        self.assertNotIn('response_format', second)
        client._NO_GUIDED.clear()

    def test_invalid_output_gets_one_repair_round(self):
        good = meal(food('Ayran', 200, 72, 3.4, 5, 3.6))
        with patch('tracker.assist.client.provider_post', side_effect=[reply('<think>...</think>Sonuç: {"foods": 3}'), reply('```json\n' + json.dumps(good) + '\n```')]) as post:
            result, meta = client.run('meal_text', 'x')
        self.assertTrue(meta['repaired'])
        self.assertIn('şemaya uymadı', post.call_args_list[1].kwargs['json']['messages'][-1]['content'])
        with patch('tracker.assist.client.provider_post', side_effect=[reply('yok'), reply('yine yok')]), self.assertRaises(APIError) as ctx:
            client.run('meal_text', 'x')
        self.assertEqual(ctx.exception.code, 'ai_invalid')

    @override_settings(AI_RATE_LIMIT_PER_MINUTE=1000)  # every busy answer is tried four times
    def test_provider_errors(self):
        for response, code in [(reply('', 429), 'ai_retryable'), (reply('', 503), 'ai_retryable'), (reply('', 401), 'ai_provider')]:
            with patch('tracker.assist.client.provider_post', return_value=response), patch('tracker.assist.client.time.sleep'), \
                    self.assertRaises(APIError) as ctx:
                client.run('coach_chat', 'merhaba')
            self.assertEqual(ctx.exception.code, code)
        with patch('tracker.assist.client.provider_post', side_effect=httpx.ReadTimeout('t')), self.assertRaises(APIError) as ctx:
            client.run('coach_chat', 'merhaba')
        self.assertEqual(ctx.exception.code, 'ai_retryable')
        with override_settings(NVIDIA_API_KEY=''), self.assertRaises(APIError) as ctx:
            client.run('coach_chat', 'merhaba')
        self.assertEqual(ctx.exception.code, 'ai_unavailable')


class VerifyTests(SimpleTestCase):
    def test_close_values_are_kept_and_marked_checked(self):
        # Catalog: grilled chicken breast 165 kcal / 31 g protein per 100 g.
        record = check(food('Tavuk göğsü, ızgara', 150, 250, 46, 0, 5.5, match_name='tavuk göğsü'))
        self.assertEqual(record['decision'], 'ai_checked')
        self.assertGreaterEqual(record['confidence'], record['threshold'])
        self.assertEqual(record['candidate']['key'], 'chicken')
        self.assertFalse(record['needs_review'])

    def test_values_far_from_the_database_fall_back_to_it(self):
        record = check(food('Tavuk göğsü', 150, 640, 10, 60, 35, match_name='tavuk göğsü', confidence=.9))
        self.assertEqual(record['decision'], 'database')
        self.assertLess(record['confidence'], record['threshold'])
        self.assertEqual(record['candidate']['values']['calories'], 247.5)
        self.assertTrue(record['needs_review'])
        self.assertTrue(record['reasons'])

    def test_unknown_food_stays_ai_but_unverified(self):
        record = check(food('Qwxyz özel karışım', 100, 200, 10, 20, 8))
        self.assertEqual(record['decision'], 'ai_unverified')
        self.assertLessEqual(record['confidence'], .4)
        self.assertIsNone(record['candidate'])

    def test_generic_search_name_cannot_replace_a_different_dish(self):
        for name in ['Yoğurtlu makarna', 'Yoğurtlu kıymalı makarna', 'Makarna (yoğurtlu)']:
            with self.subTest(name=name):
                record = check(food(name, 250, 800, 22, 90, 40, match_name='makarna'))
                self.assertNotEqual((record['candidate'] or {}).get('key'), 'pasta')
        record = check(food('Yoğurtlu kıymalı makarna', 250, 800, 22, 90, 40, match_name='makarna'))
        self.assertEqual(record['decision'], 'ai_unverified')

    def test_dishes_missing_in_live_requests_now_verify(self):
        # 13 Oct 2026 ai_report: these were the components without a catalog match.
        cases = [(food('Yoğurtlu Makarna', 300, 420, 15, 60, 12, match_name='makarna'), 'makarna_yogurtlu'),
                 (food('Kıymalı yumurta', 230, 410, 27, 7, 30, match_name='kıyma'), 'kiymali_yumurta'),
                 (food('Ev yapımı keşkek', 300, 330, 18, 40, 11, match_name='keşkek'), 'keskek')]
        for item, key in cases:
            with self.subTest(name=item['name']):
                record = check(item)
                self.assertEqual(record['decision'], 'ai_checked')
                self.assertEqual(record['candidate']['key'], key)

    def test_amount_and_preparation_notes_in_the_shown_name_keep_the_match(self):
        cases = [(food('Menemen (2 yumurtalı)', 250, 260, 14, 10, 18, match_name='menemen'), 'Menemen'),
                 (food('Zeytinyağı (pişirme)', 5, 44, 0, 0, 5, match_name='zeytinyağı'), 'Zeytinyağı'),
                 (food('Haşlanmış sade makarna (1 tabak)', 200, 316, 11.6, 61.8, 1.9, match_name='makarna'), 'Haşlanmış sade makarna')]
        for item, expected in cases:
            with self.subTest(name=item['name']):
                record = check(item)
                self.assertEqual(record['decision'], 'ai_checked')
                self.assertEqual(record['candidate']['name'], expected)


@override_settings(**AI)
class EndpointTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='ai@example.invalid', email='ai@example.invalid')
        self.profile = Profile.objects.create(user=self.user, age=30, sex='female', height=165, weight=68, activity='light')
        self.client.force_login(self.user)

    def post(self, path, data):
        return self.client.post(f'/api/ai/{path}', json.dumps(data), content_type='application/json')

    def provider(self, *contents):
        return patch('tracker.assist.client.provider_post', side_effect=[reply(c) for c in contents])

    def test_status_lists_features_and_versions(self):
        data = self.client.get('/api/ai/status/').json()
        self.assertTrue(data['features']['meal_text'])
        self.assertEqual(data['versions']['goal_plan'], 'goal_plan.v3+goal.v2+system.v1')
        with override_settings(NVIDIA_API_KEY=''):
            self.assertFalse(self.client.get('/api/ai/status/').json()['features']['coach'])
            self.assertEqual(self.post('meal-text/', {'message': 'ayran'}).json()['error']['code'], 'ai_unavailable')

    def test_meal_text_draft_is_checked_against_the_database_and_not_saved(self):
        content = meal(food('Tavuk göğsü, ızgara', 150, 250, 46, 0, 5.5, match_name='tavuk göğsü'),
                       food('Pirinç pilavı', 150, 900, 2, 10, 90, match_name='pirinç pilavı'),
                       food('Ev yapımı özel sos', 30, 60, 1, 4, 4.5, confidence=.3), title='Tavuk pilav')
        # The model repeats its answer when asked again, so the database replaces the pilav values.
        with self.provider(content, content) as provider:
            response = self.post('meal-text/', {'message': '150 g tavuk, 150 g pirinç pilavı ve biraz sos'})
        self.assertEqual(provider.call_count, 2)
        self.assertEqual(response.status_code, 200, response.content)
        draft = response.json()['draft']
        decisions = [f['ai_check']['decision'] for f in draft['foods']]
        self.assertEqual(decisions, ['ai_checked', 'database', 'ai_unverified'])
        self.assertEqual(draft['foods'][0]['source'], 'AI tahmini')
        self.assertEqual(draft['foods'][1]['source'], 'Referans tahmini')
        self.assertEqual(draft['foods'][1]['food_key'], 'pirinc_pilavi')
        self.assertEqual(draft['foods'][1]['grams'], 150)
        self.assertLess(draft['foods'][1]['calories'], 300)
        self.assertEqual(draft['foods'][1]['ai_check']['ai_values']['calories'], 900)
        self.assertEqual(draft['verification']['needs_review'], 2)
        self.assertEqual([i['match'] for i in draft['items']], ['ai', 'database', 'ai'])
        self.assertAlmostEqual(draft['calories'], sum(f['calories'] for f in draft['foods']), 2)
        self.assertEqual(Meal.objects.count(), 0)
        trace = EntryTrace.objects.get(pk=draft['trace_id'])
        self.assertEqual(trace.versions['prompt'], 'meal_text.v6+meal_text.v3+system.v1')
        # The draft is saved through the ordinary meal endpoint once the user confirms.
        saved = self.client.post('/api/meals/', json.dumps({**draft, 'date': str(timezone.localdate()), 'time': '13:00', 'meal_type': 'lunch',
                                                            'trace_ids': [draft['trace_id']], 'input_method': 'ai_text'}), content_type='application/json')
        self.assertEqual(saved.status_code, 200, saved.content)

    def test_meal_text_that_is_not_food(self):
        with self.provider({**meal(), 'status': 'unclear', 'message': 'Ne yediğini yaz.'}):
            response = self.post('meal-text/', {'message': 'merhaba'})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()['error']['message'], 'Yiyecek veya içecek adı bulamadım. Ne yediğini yaz.')

    def test_corrected_dish_is_suggested_without_losing_its_ingredients(self):
        message = 'bir tabak yogurtlı makarnayı yedm'
        content = meal(food('Yoğurtlu makarna', 250, 800, 22, 90, 40,
                            match_name='makarna', amount_text='1 tabak'), title='Yoğurtlu makarna')
        # The model is asked once more about the energy and gives the same answer.
        with self.provider(content, content) as post:
            response = self.post('meal-text/', {'message': message})
        self.assertEqual(response.status_code, 200, response.content)
        draft = response.json()['draft']
        # The dish is checked against its own catalog recipe, never against plain pasta; the
        # model's 800 kcal is far from it, so the recipe's values are used for the same grams.
        self.assertEqual(draft['foods'][0]['name'], 'Yoğurtlu makarna')
        self.assertEqual(draft['foods'][0]['food_key'], 'makarna_yogurtlu')
        self.assertEqual(draft['foods'][0]['grams'], 250)
        self.assertAlmostEqual(draft['foods'][0]['calories'], 337.2, delta=1)
        self.assertEqual(draft['description'], message)
        self.assertEqual(draft['items'][0]['status'], 'matched')
        self.assertFalse(Meal.objects.exists())
        prompt = post.call_args.kwargs['json']['messages'][0]['content']
        self.assertIn('Yazım hatalarını', prompt)
        self.assertIn('yoğurtlu makarna', prompt)

    def test_generic_pasta_rejection_becomes_portioned_recipe_choices(self):
        content = {**meal(), 'status': 'unclear', 'message': 'Kullanıcıdan daha spesifik yazmasını isterim.'}
        with self.provider(content) as post:
            # "biraz" sends the meal to the model; a plain "makarna" gets the same choices without it.
            response = self.post('meal-text/', {'message': 'biraz makarna'})
        self.assertEqual(response.status_code, 200, response.content)
        draft = response.json()['draft']
        self.assertEqual(len(draft['items']), 1)
        row = draft['items'][0]
        choices = [row, *row['alternatives']]
        self.assertEqual([option['food']['food_key'] for option in choices],
                         ['pasta', 'makarna_domatesli', 'makarna_kiymali', 'fettuccine_alfredo'])
        self.assertTrue(all(option['food']['quantity'] == 1 and option['food']['unit'] == 'tabak'
                            for option in choices))
        self.assertIn('1 tabak varsayıldı', row['assumption'])
        self.assertEqual(len(draft['foods']), 1)
        self.assertEqual(draft['calories'], row['food']['calories'])
        self.assertEqual(draft['questions'], [])
        self.assertFalse(Meal.objects.exists())
        self.assertEqual(EntryTrace.objects.get(pk=draft['trace_id']).initial['items'][0]['alternatives'], row['alternatives'])
        self.assertEqual(post.call_count, 1)

    def test_generic_pasta_choices_override_an_unrequested_specific_recipe(self):
        content = meal(food('Kıymalı makarna', 250, 410, 20, 55, 12, amount_text='1 tabak'))
        with self.provider(content):
            response = self.post('meal-text/', {'message': 'makarna yedim'})
        self.assertEqual(response.status_code, 200, response.content)
        row = response.json()['draft']['items'][0]
        self.assertEqual(row['food']['food_key'], 'pasta')
        self.assertEqual(len(row['alternatives']), 3)
        self.assertEqual(row['choice_label'], 'makarna yedim')

    def test_generic_recipe_choices_preserve_written_grams_and_serving_counts(self):
        for message, amount, unit in [('500 gram makarna', 500, 'g'), ('2 tabak makarna', 2, 'tabak')]:
            with self.subTest(message=message), self.provider({**meal(), 'status': 'unclear'}):
                response = self.post('meal-text/', {'message': message})
                self.assertEqual(response.status_code, 200, response.content)
                row = response.json()['draft']['items'][0]
                self.assertNotIn('assumption', row)
                for option in [row, *row['alternatives']]:
                    if unit == 'g':
                        self.assertEqual(option['food']['grams'], amount)
                    else:
                        self.assertEqual(option['food']['quantity'], amount)
                        self.assertEqual(option['food']['unit'], unit)

    def test_written_amount_wins_over_a_wrong_model_amount_for_a_generic_dish(self):
        answer = meal(food('Haşlanmış sade makarna', 100, 158, 5.8, 30.86, .93, amount_text='1 tabak'))
        with self.provider(answer, answer):
            response = self.post('meal-text/', {'message': '500 gram makarna'})
        self.assertEqual(response.status_code, 200, response.content)
        row = response.json()['draft']['items'][0]
        self.assertTrue(all(option['food']['grams'] == 500 for option in [row, *row['alternatives']]))

    def test_generic_choices_keep_the_other_foods_in_the_meal(self):
        with self.provider({**meal(), 'status': 'unclear'}):
            response = self.post('meal-text/', {'message': 'makarna ve 1 bardak ayran'})
        self.assertEqual(response.status_code, 200, response.content)
        draft = response.json()['draft']
        self.assertEqual(len(draft['items']), 2)
        self.assertEqual(draft['items'][0]['food']['food_key'], 'pasta')
        self.assertEqual(draft['items'][1]['food']['food_key'], 'ayran')
        self.assertNotIn('alternatives', draft['items'][1])
        self.assertEqual(draft['calories'], sum(item['calories'] for item in draft['foods']))

    def test_model_recipe_alternatives_are_valued_by_the_database_without_counting_them_as_eaten(self):
        # The model only names the other kinds; values it might still send are ignored.
        omelets = [food('Peynirli omlet', 150, 990, 18, 4, 22, amount_text='1 porsiyon'),
                   {'name': 'Mantarlı omlet', 'match_name': 'mantarlı omlet', 'grams': 150, 'amount_text': '1 porsiyon'}]
        content = meal(food('Sade omlet', 150, 240, 16, 3, 18,
                            amount_text='1 porsiyon', assumptions='1 porsiyon varsayıldı.', alternatives=omelets))
        # Asked again about values the database disagrees with, the model gives the same answer.
        with self.provider(content, content) as post:
            response = self.post('meal-text/', {'message': 'biraz omlet'})
        self.assertEqual(response.status_code, 200, response.content)
        alternative = post.call_args_list[0].kwargs['json']['nvext']['guided_json']['properties']['foods']['items']['properties']['alternatives']
        self.assertEqual(set(alternative['items']['properties']), {'name', 'match_name', 'grams', 'amount_text'})
        draft = response.json()['draft']
        self.assertEqual(len(draft['foods']), 1)
        # The cheese omelet is the database's own portion (145 g); the mushroom one is not in the database.
        [cheese] = draft['items'][0]['alternatives']
        self.assertEqual((cheese['match'], cheese['food']['food_key'], cheese['food']['grams']), ('database', 'omelette_cheese', 145))
        self.assertEqual((cheese['food']['quantity'], cheese['food']['unit']), (1, 'porsiyon'))
        self.assertLess(cheese['food']['calories'], 500)
        self.assertNotIn('ai_check', cheese['food'])
        self.assertEqual(draft['items'][0]['assumption'], '1 porsiyon varsayıldı.')
        self.assertEqual(draft['calories'], draft['foods'][0]['calories'])

    def test_specific_recipe_does_not_get_generic_choices(self):
        with self.provider(meal(food('Domates soslu makarna', 250, 360, 10, 50, 13, amount_text='1 tabak'))):
            response = self.post('meal-text/', {'message': '1 tabak domates soslu makarna'})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotIn('alternatives', response.json()['draft']['items'][0])

    def test_other_generic_dishes_get_relevant_choices_even_when_the_model_refuses(self):
        for message, unit in [('çorba', 'kase'), ('salata', 'porsiyon'), ('pilav', 'porsiyon'), ('sarma', 'adet')]:
            with self.subTest(message=message), self.provider({**meal(), 'status': 'unclear'}):
                response = self.post('meal-text/', {'message': message})
                self.assertEqual(response.status_code, 200, response.content)
                row = response.json()['draft']['items'][0]
                self.assertGreater(len(row['alternatives']), 0)
                self.assertEqual(row['food']['unit'], unit)
                self.assertEqual(row['food']['quantity'], 1)

    def test_unrecordable_recipe_portions_are_not_offered(self):
        with self.provider({**meal(), 'status': 'unclear'}):
            response = self.post('meal-text/', {'message': '20 tabak makarna'})
        self.assertEqual(response.status_code, 200, response.content)
        row = response.json()['draft']['items'][0]
        self.assertTrue(all(option['food']['grams'] <= 5000 for option in [row, *row['alternatives']]))
        self.assertNotIn('fettuccine_alfredo', [option['food']['food_key'] for option in row['alternatives']])

    def test_photo_worker_uses_the_versioned_prompt_and_checks(self):
        photo = Photo.objects.create(user=self.user, file=ContentFile(photo_bytes(), name='m.jpg'))
        job = AnalysisJob.objects.create(user=self.user, photo=photo, result={'date': str(timezone.localdate()), 'time': '12:00', 'meal_type': 'lunch', 'description': ''})
        with self.provider(meal(food('Ayran', 200, 72, 3.4, 5, 3.6))) as post:
            process_one()
        job.refresh_from_db()
        self.assertEqual(job.status, 'needs_review', job.error)
        sent = post.call_args.kwargs['json']
        self.assertEqual(sent['model'], 'test-vision')
        self.assertIn(registry.prompt('meal_photo.v16'), sent['messages'][0]['content'])
        self.assertTrue(sent['messages'][1]['content'][1]['image_url']['url'].startswith('data:image/jpeg;base64,'))
        self.assertEqual(job.result['foods'][0]['ai_check']['decision'], 'ai_checked')
        self.assertEqual(job.result['_versions']['prompt'], 'meal_photo.v16+meal_photo.v2+system.v1')
        confirmed = self.client.post(f'/api/analysis/{job.id}/confirm/', json.dumps(job.result), content_type='application/json')
        self.assertEqual(confirmed.status_code, 200, confirmed.content)

    def test_a_photo_answer_in_a_loop_is_asked_again_and_never_shown(self):
        # Seen with the live vision model: one name repeated until the list was full.
        loop = meal(*[food('Koyu mavi', 10, 15, 1, 2, 0)] * 20)
        photo = Photo.objects.create(user=self.user, file=ContentFile(photo_bytes(), name='m.jpg'))
        job = AnalysisJob.objects.create(user=self.user, photo=photo)
        with self.provider(loop, meal(food('Ayran', 200, 72, 3.4, 5, 3.6))) as post:
            process_one()
        job.refresh_from_db()
        self.assertEqual(job.status, 'needs_review', job.error)
        self.assertEqual(post.call_count, 2)
        self.assertEqual([f['name'] for f in job.result['foods']], ['Ayran'])
        # The second request says what went wrong and shows the looped answer with each row once.
        second = post.call_args_list[1].kwargs['json']['messages']
        self.assertIn('Aynı yiyeceği satır satır tekrar yazdın', json.dumps(second[-1]['content'], ensure_ascii=False))
        self.assertEqual(len(json.loads(second[-2]['content'])['foods']), 1)
        again = AnalysisJob.objects.create(user=self.user, photo=Photo.objects.create(user=self.user, file=ContentFile(photo_bytes(), name='n.jpg')))
        with self.provider(loop, loop) as post:
            process_one()
        again.refresh_from_db()
        self.assertEqual((again.status, again.error), ('failed', 'Bu fotoğraftan öğün okunamadı. Yeniden dene ya da elle ekle.'))
        self.assertEqual(post.call_count, 2)

    def test_photo_worker_sends_three_images_in_one_request(self):
        photo = Photo.objects.create(user=self.user, file=ContentFile(photo_bytes(), name='main.jpg'))
        extra = [Photo.objects.create(user=self.user, primary_photo=photo, file=ContentFile(photo_bytes(), name=f'extra-{i}.jpg')) for i in range(2)]
        job = AnalysisJob.objects.create(user=self.user, photo=photo)
        with self.provider(meal(food('Ayran', 200, 72, 3.4, 5, 3.6))) as post:
            process_one()
        job.refresh_from_db()
        self.assertEqual(job.status, 'needs_review', job.error)
        self.assertEqual(post.call_count, 1)
        content = post.call_args.kwargs['json']['messages'][1]['content']
        self.assertEqual(len([part for part in content if part['type'] == 'image_url']), 3)
        self.assertIn('aynı yiyeceği tekrar sayma', content[0]['text'])
        from tracker.models import AiLog
        self.assertEqual(AiLog.objects.get().image['photos'], [str(item.pk) for item in [photo, *extra]])
        confirmed = self.client.post(f'/api/analysis/{job.id}/confirm/', json.dumps({**job.result, 'date': str(timezone.localdate()), 'time': '12:00', 'meal_type': 'lunch'}), content_type='application/json')
        self.assertEqual(confirmed.status_code, 200, confirmed.content)
        self.assertEqual(Meal.objects.count(), 1)
        # All images follow the meal's deletion and undo retention window.
        from tracker.lifecycle import purge_deleted_meals
        saved = Meal.objects.get()
        saved.deleted_at = timezone.now() - timedelta(minutes=11)
        saved.save()
        purge_deleted_meals()
        self.assertFalse(Photo.objects.filter(primary_photo=photo).exists())
        photo.refresh_from_db()
        self.assertFalse(photo.file)

    def test_photo_values_off_the_database_use_it_without_a_second_call(self):
        # The model cannot see the plate better a second time; the database values at its grams are used at once.
        photo = Photo.objects.create(user=self.user, file=ContentFile(photo_bytes(), name='m.jpg'))
        job = AnalysisJob.objects.create(user=self.user, photo=photo)
        with self.provider(meal(food('Pirinç pilavı', 200, 900, 2, 10, 90, match_name='pirinç pilavı'))) as post:
            process_one()
        job.refresh_from_db()
        self.assertEqual(job.status, 'needs_review', job.error)
        self.assertEqual(post.call_count, 1)
        row = job.result['foods'][0]
        self.assertEqual(row['ai_check']['decision'], 'database')
        self.assertLess(row['calories'], 500)
        self.assertNotIn('yeniden denemede', row['ai_check']['warning'])
        self.assertNotIn('retried', job.result['verification'])

    def test_an_idle_worker_wakes_for_a_queued_photo(self):
        from tracker.management.commands import runworker
        photo = Photo.objects.create(user=self.user, file=ContentFile(photo_bytes(), name='m.jpg'))
        AnalysisJob.objects.create(user=self.user, photo=photo, status='queued', next_attempt_at=timezone.now() + timedelta(minutes=1))
        self.assertFalse(runworker.runnable())  # a job waiting for its retry time does not wake the worker
        AnalysisJob.objects.create(user=self.user, photo=photo)
        with patch.object(runworker.time, 'sleep') as sleep:
            runworker.idle(15)
        self.assertEqual(sleep.call_count, 1)
        self.assertLessEqual(sleep.call_args.args[0], runworker.POLL_SECONDS)

    def test_photo_worker_never_sends_more_than_three_images(self):
        photo = Photo.objects.create(user=self.user, file=ContentFile(photo_bytes(), name='main.jpg'))
        for i in range(3):
            Photo.objects.create(user=self.user, primary_photo=photo, file=ContentFile(photo_bytes(), name=f'extra-{i}.jpg'))
        job = AnalysisJob.objects.create(user=self.user, photo=photo)
        with self.provider(meal()) as post:
            process_one()
        self.assertFalse(post.called)
        job.refresh_from_db()
        self.assertEqual(job.status, 'failed')
        self.assertIn('Fotoğraflar analiz edilemedi', job.error)

    def goal_reply(self, **extra):
        return {'goal': 'lose', 'current_weight': None, 'target_weight': 60, 'change_kg': None, 'weeks': None, 'weekly_pace_kg': None,
                'deadline_text': None, 'priorities': ['preserve_muscle'], 'protein_per_kg': 2.0,
                'training': {'resistance_days_per_week': None, 'cardio_days_per_week': None},
                'habits': [{'kind': 'custom', 'title': 'Direnç antrenmanı', 'target_days': 3, 'reason': 'Kası korur.'},
                           {'kind': 'protein', 'title': None, 'target_days': 5, 'reason': 'Protein hedefi.'},
                           {'kind': 'custom', 'title': '', 'target_days': 3, 'reason': 'Başlıksız'}],
                'special_condition': False, 'summary': '60 kg’a inmek ve kası korumak istiyorsun.', 'questions': [], **extra}

    def test_goal_text_becomes_a_plan_with_higher_protein(self):
        with self.provider(self.goal_reply()) as post:
            response = self.post('goal/', {'message': "60 kg'a düşmek istiyorum ama kas kaybetmek istemiyorum"})
        self.assertEqual(response.status_code, 200, response.content)
        s = response.json()['suggestion']
        self.assertEqual(s['plan']['target_weight'], 60)
        self.assertEqual(s['plan']['goal'], 'lose')
        self.assertEqual(s['protein_per_kg'], 2.0)
        self.assertEqual(s['plan']['goals']['protein'], 136)  # 68 kg × 2,0 g
        self.assertEqual([h['kind'] for h in s['habits']], ['custom', 'protein'])
        self.assertIn('"weight":68', post.call_args.kwargs['json']['messages'][0]['content'])
        self.profile.refresh_from_db()
        self.assertIsNone(self.profile.target_weight)
        self.assertFalse(GoalHistory.objects.exists())

    def test_unreadable_goal_asks_back(self):
        with self.provider(self.goal_reply(goal=None, target_weight=None, questions=['Hedef kilon kaç?'])):
            response = self.post('goal/', {'message': 'daha iyi olmak'})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()['error']['message'], 'Hedef kilon kaç?')

    def test_confirmed_plan_is_applied_with_its_habits(self):
        with self.provider(self.goal_reply()):
            s = self.post('goal/', {'message': '60 kg'}).json()['suggestion']
        payload = {'goal': 'lose', 'target_weight': 60, 'pace': s['plan']['pace'], 'protein_per_kg': 2.0, 'goals': s['plan']['goals'],
                   'habits': s['habits']}
        self.assertEqual(self.post('goal/apply/', payload).status_code, 400)
        response = self.post('goal/apply/', {**payload, 'approved': True})
        self.assertEqual(response.status_code, 200, response.content)
        self.profile.refresh_from_db()
        self.assertEqual((self.profile.goal, self.profile.target_weight, self.profile.protein_per_kg), ('lose', 60, 2.0))
        history = GoalHistory.objects.get(user=self.user)
        self.assertEqual(history.protein, 136)
        self.assertEqual(history.method, 'Mifflin–St Jeor · tahmini başlangıç')
        self.assertEqual(PersonalGoal.objects.filter(user=self.user).count(), 2)
        # The same habits again: the measured protein habit is not duplicated.
        self.post('goal/apply/', {**payload, 'approved': True})
        self.assertEqual(PersonalGoal.objects.filter(user=self.user, kind='protein').count(), 1)

    def test_profile_description_fills_profile_and_goals(self):
        Profile.objects.filter(user=self.user).update(age=None, sex='', height=None, weight=None, activity='')
        content = {'profile': {'age': 28, 'sex': 'female', 'height': 165, 'weight': 72, 'activity': 'light', 'weekly_activity_days': 2},
                   'goal': {'goal': 'lose', 'target_weight': None, 'change_kg': -5, 'weeks': None, 'weekly_pace_kg': None, 'deadline_text': 'yaz',
                            'priorities': ['lose_fat', 'appearance'], 'protein_per_kg': None,
                            'habits': [{'kind': 'logging', 'title': None, 'target_days': 6, 'reason': 'Farkındalık'}]},
                   'special_condition': False, 'summary': 'Yaza kadar 5 kilo vermek istiyorsun.', 'questions': []}
        with self.provider(content):
            response = self.post('profile/', {'message': '28 yaşında kadınım, 1,65 boyunda 72 kiloyum, yaza kadar 5 kilo vermek istiyorum. Haftada 2 gün yürüyorum.'})
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(data['profile']['weight'], 72)
        self.assertEqual(data['profile']['goal'], 'lose')
        self.assertEqual(data['profile']['target_weight'], 67)
        self.assertGreater(data['goals']['calories'], 1200)
        self.assertEqual(data['habits'][0]['kind'], 'logging')
        self.profile.refresh_from_db()
        self.assertIsNone(self.profile.weight)

    def test_profile_with_missing_fields_returns_questions_without_a_plan(self):
        Profile.objects.filter(user=self.user).update(age=None, sex='', height=None, weight=None, activity='')
        content = {'profile': {'age': None, 'sex': None, 'height': None, 'weight': 80, 'activity': None, 'weekly_activity_days': None},
                   'goal': {'goal': 'lose', 'target_weight': 70}, 'special_condition': False, 'summary': '70 kg hedefi.',
                   'questions': ['Kaç yaşındasın?', 'Boyun kaç?']}
        with self.provider(content):
            data = self.post('profile/', {'message': '80 kiloyum 70 olmak istiyorum'}).json()
        self.assertEqual(data['profile'], {'weight': 80, 'goal': 'lose', 'target_weight': 70, 'goal_pace': .5})
        self.assertEqual(data['goals'], {})
        self.assertIn('eksik', data['plan_error'])
        self.assertEqual(len(data['questions']), 2)

    def test_measurement_from_text_and_photo(self):
        values = {k: None for k in ['weight', 'body_fat', 'muscle_mass', 'waist', 'hip', 'chest', 'arm', 'thigh', 'height']}
        with self.provider({'values': {**values, 'weight': '82,4', 'waist': 88, 'muscle_mass': 90}, 'unreadable': ['hip'], 'days_ago': 1,
                            'source': 'text', 'notes': None}):
            data = self.post('measurement/', {'message': 'dün 82,4 kilo, bel 88'}).json()
        self.assertEqual(data['reading'], {'weight': 82.4, 'waist': 88})
        self.assertEqual(data['date'], str(timezone.localdate() - timedelta(days=1)))
        with self.provider({'values': {**values, 'weight': 81}, 'source': 'scale_display'}) as post:
            data = self.client.post('/api/ai/measurement/', {'photo': SimpleUploadedFile('t.jpg', photo_bytes(), content_type='image/jpeg')}).json()
        self.assertEqual(data['reading'], {'weight': 81})
        self.assertEqual(post.call_args.kwargs['json']['model'], 'test-vision')
        self.assertFalse(WeightEntry.objects.exists())

    @habits_enabled()
    def test_coach_knows_meals_habits_goals_and_measurements(self):
        today = timezone.localdate()
        GoalHistory.objects.create(user=self.user, date=today, calories=1800, protein=120, carbs=180, fat=60, method='x', details={})
        Meal.objects.create(user=self.user, date=today, time='08:00', meal_type='breakfast', title='Menemen', calories=350, protein=18, carbs=10, fat=25)
        habit = PersonalGoal.objects.create(user=self.user, kind='custom', title='Yürüyüş', target_days=4)
        HabitCheck.objects.create(goal=habit, date=today)
        WeightEntry.objects.create(user=self.user, date=today, weight=68, body_fat=27)
        starters = self.client.get('/api/ai/chat/').json()['starters']
        self.assertIn('Akşam ne yiyeyim?', starters)
        with patch('tracker.assist.client.provider_post', return_value=reply('Akşam için mercimek çorbası ve tavuk salata öneririm.')) as post:
            response = self.post('chat/', {'message': 'Akşam ne yiyeyim?'})
        self.assertEqual(response.status_code, 200, response.content)
        system = post.call_args.kwargs['json']['messages'][0]['content']
        for expected in ['"title":"Menemen"', '"title":"Yürüyüş"', '"this_week_met_days":1', '"calories":1450', '"body_fat":27.0']:
            self.assertIn(expected, system)
        self.assertNotIn('ai@example.invalid', system)
        self.assertEqual(ChatMessage.objects.filter(user=self.user).count(), 2)
        with patch('tracker.assist.client.provider_post', return_value=reply('Tamam.')) as post:
            self.post('chat/', {'message': 'Teşekkürler'})
        sent = post.call_args.kwargs['json']['messages']
        self.assertEqual([m['role'] for m in sent], ['system', 'user', 'assistant', 'user'])
        self.assertEqual(self.client.delete('/api/ai/chat/').json(), {'deleted': True})
        self.assertFalse(ChatMessage.objects.exists())

    def test_provider_minute_limit_applies_to_every_feature(self):
        with override_settings(AI_RATE_LIMIT_PER_MINUTE=1), patch('tracker.assist.client.provider_post', return_value=reply('Tamam.')):
            self.assertEqual(self.post('chat/', {'message': 'a'}).status_code, 200)
            self.assertEqual(self.post('meal-text/', {'message': 'annemin tarif dışı sosu'}).status_code, 429)
