import json

from django.test import Client, TestCase, override_settings

from tracker.models import GoalHistory, Profile, User, WeightEntry


@override_settings(DEBUG=True, SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=['testserver'])
class CoachNameTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='coach-name@example.invalid', email='coach-name@example.invalid')
        self.profile = Profile.objects.create(user=self.user)
        self.client.force_login(self.user)

    def save(self, name):
        return self.client.put('/api/profile/', json.dumps({'coach_name': name}), content_type='application/json')

    def test_default_and_signed_out_session(self):
        self.assertEqual(self.client.get('/api/profile/').json()['profile']['coach_name'], 'Koçun')
        self.assertEqual(self.client.get('/api/session/').json()['coach_name'], 'Koçun')
        self.assertEqual(Client().get('/api/session/').json()['coach_name'], 'Koçun')

    def test_name_persists_in_new_session_and_unrelated_profile_updates(self):
        response = self.save('  İpek  ')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['profile']['coach_name'], 'İpek')
        client = Client()
        client.force_login(self.user)
        self.assertEqual(client.get('/api/session/').json()['coach_name'], 'İpek')
        response = client.put('/api/profile/', json.dumps({'age': 30}), content_type='application/json')
        self.assertEqual(response.json()['profile']['coach_name'], 'İpek')
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.coach_name, 'İpek')
        self.assertFalse(WeightEntry.objects.filter(user=self.user).exists())
        self.assertFalse(GoalHistory.objects.filter(user=self.user).exists())

    def test_name_is_scoped_to_account_and_can_return_to_default(self):
        self.assertEqual(self.save('Mavi').status_code, 200)
        other = User.objects.create_user(username='other-coach@example.invalid', email='other-coach@example.invalid')
        Profile.objects.create(user=other)
        client = Client()
        client.force_login(other)
        self.assertEqual(client.get('/api/session/').json()['coach_name'], 'Koçun')
        self.assertEqual(client.get('/api/profile/').json()['profile']['coach_name'], 'Koçun')
        self.assertEqual(self.save('Koçun').json()['profile']['coach_name'], 'Koçun')

    def test_invalid_names_do_not_replace_saved_name(self):
        self.save('Mavi')
        for value in ['', '   ', 'x' * 41, None, 42, [], {}]:
            with self.subTest(value=value):
                response = self.save(value)
                self.assertEqual(response.status_code, 400, response.content)
                self.profile.refresh_from_db()
                self.assertEqual(self.profile.coach_name, 'Mavi')
        self.assertEqual(self.save('x' * 40).status_code, 200)

    def test_coach_knows_the_name_the_user_gave_it(self):
        from tracker.assist import client, context, registry
        self.assertNotIn('coach_name', context.build(self.user))
        self.save('İpek')
        built = context.build(self.user)
        self.assertEqual(built['coach_name'], 'İpek')
        task = registry.TASKS['coach_tools']
        system = client.system_message(task, built, message='Adın ne?')['content']
        # The name travels as data inside the user context, next to the rule that explains it.
        self.assertIn('"coach_name":"İpek"', system.split('KULLANICI BAĞLAMI', 1)[1])
        self.assertIn('`coach_name`', system)
        self.save('Koçun')
        self.assertNotIn('coach_name', context.build(self.user))
