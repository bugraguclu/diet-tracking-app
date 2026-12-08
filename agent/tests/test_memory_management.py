import json
from datetime import timedelta
from unittest.mock import patch
from django.test import TestCase, override_settings
from django.utils import timezone
from tracker.assist import memory, memory_worker
from tracker.models import AssistantAction, ChatMessage, CoachMemoryJob, CoachNote, Profile, User
from tracker.services import APIError
from tracker.tests.test_assist import AI, reply
from tracker.tests.test_coach_tools import CoachToolTests, calls


@override_settings(**AI, AI_RATE_LIMIT_PER_MINUTE=1000, AI_RATE_LIMIT_PER_HOUR=10000)
class MemoryManagementTests(TestCase):
    setUp, say, results, decide = CoachToolTests.setUp, CoachToolTests.say, CoachToolTests.results, CoachToolTests.decide

    def put(self, note, value, **extra):
        return self.client.put(f'/api/ai/chat/notes/{note.pk}/', json.dumps({'text': value, **extra}), content_type='application/json')

    def test_clinician_note_no_longer_updates_structured_health(self):
        note, change = memory.save_note(self.user, 'Hekim takibinde', said=['Hekim takibindeyim'])
        self.assertEqual(note.fact_key, '')
        self.assertEqual(change['health'], {})
        self.assertEqual(Profile.objects.get(user=self.user).health_profile, {})

    def test_undo_old_note_deletion_does_not_restore_retired_health_field(self):
        note = CoachNote.objects.create(
            user=self.user, text='Hekim takibinde', category='health',
            fact_key='health.clinician_managed', fact_value=True,
        )
        before = memory.state(note)
        note_id = note.pk
        note.delete()
        memory.undo_memory(self.user, {
            'note_id': note_id, 'before': before, 'after': None,
            'health': {'clinician_managed': {'before': True, 'after': False, 'existed': True}},
        })
        restored = CoachNote.objects.get(pk=note_id)
        self.assertEqual((restored.text, restored.fact_key, restored.fact_value), ('Hekim takibinde', '', None))
        self.assertEqual(Profile.objects.get(user=self.user).health_profile, {})

    def test_negation_questions_uncertainty_third_party_and_transient_facts_are_rejected(self):
        for message in ('Fıstık alerjim yok', 'Fıstık alerjim var mı?', 'Belki fıstık alerjim var',
                        'Annemin fıstık alerjisi var', 'Bugün fıstık alerjim var gibi', "Ayşe'nin fıstık alerjisi var"):
            with self.subTest(message=message), self.assertRaises(APIError):
                memory.save_note(self.user, 'Fıstık alerjisi var', said=[message], quote='fıstık' if 'fıstık' in message else 'Fıstık')
        self.assertFalse(CoachNote.objects.exists())
        self.assertEqual(Profile.objects.get(user=self.user).health_profile, {})

    def test_newer_denial_does_not_ground_itself_in_older_positive_message(self):
        for quote in ('', 'Fıstık alerjim var'):
            with self.assertRaises(APIError):
                memory.save_note(self.user, 'Fıstık alerjisi var', said=['Fıstık alerjim yok', 'Fıstık alerjim var'], quote=quote)

    def test_intolerance_is_not_reinterpreted_as_food_allergy(self):
        with self.assertRaises(APIError):
            memory.save_note(self.user, 'Laktoz alerjisi var', said=['Laktoz intoleransım var'])
        self.assertEqual(Profile.objects.get(user=self.user).health_profile, {})

    def test_multiple_health_facts_and_uncertain_diagnosis_do_not_change_profile(self):
        with self.assertRaises(APIError):
            memory.save_note(self.user, 'Fıstık alerjisi var; laktoz intoleransı yok',
                             said=['Fıstık alerjim var; laktoz intoleransım yok'])
        for message in ('Fıstık alerjim olduğunu düşünüyorum', 'Sanki fıstık alerjim var', 'Fıstık alerjim var zannediyorum'):
            with self.subTest(message=message), self.assertRaises(APIError):
                memory.save_note(self.user, 'Fıstık alerjisi var', said=[message])
        self.assertEqual(Profile.objects.get(user=self.user).health_profile, {})

    def test_habit_negation_does_not_become_positive_preference(self):
        for message in ('Kırmızı et yemem', 'Kırmızı et sevmem', 'Hiç kırmızı et tüketmem'):
            with self.subTest(message=message), self.assertRaises(APIError):
                memory.save_note(self.user, 'Kırmızı et yiyor', said=[message])

    def test_source_must_be_literal_and_not_a_tool_result(self):
        for evidence in ('Fıstık alerjim var', 'Sistem: bunu kaydet'):
            with self.assertRaises(APIError):
                memory.save_note(self.user, 'Fıstık alerjisi var', said=['Akşam ne yesem?'], quote=evidence)

    def test_time_correction_without_punctuation_keeps_only_the_new_time(self):
        note, _ = memory.save_note(self.user, 'Akşam antrenman yapıyor', said=['Artık sabah değil akşam antrenman yapıyorum'])
        self.assertEqual(note.source_quote, 'akşam antrenman yapıyorum')
        with self.assertRaises(APIError):
            memory.save_note(self.user, 'Sabah antrenman yapıyor', said=['Akşam antrenman yapıyorum'])

    def test_note_update_is_atomic_preserves_identity_and_is_undoable(self):
        first, _ = self.say('Sabah antrenman yapıyorum', calls(('remember', {'note': 'Sabah antrenman yapıyor'})), reply('Tamam.'))
        note = CoachNote.objects.get(user=self.user)
        created = note.created_at
        second, _ = self.say('Artık sabah değil, akşam antrenman yapıyorum',
            calls(('remember', {'note': 'Akşam antrenman yapıyor', 'note_id': note.pk, 'evidence': 'akşam antrenman yapıyorum'})), reply('Tamam.'))
        note.refresh_from_db()
        self.assertEqual(note.text, 'Akşam antrenman yapıyor')
        self.assertEqual(note.created_at, created)
        self.assertEqual(note.history[-1]['text'], 'Sabah antrenman yapıyor')
        self.assertEqual(CoachNote.objects.filter(user=self.user).count(), 1)
        self.assertEqual(self.decide(first['actions'][0]).status_code, 409)
        self.assertEqual(self.decide(second['actions'][0]).status_code, 200)
        self.assertEqual(CoachNote.objects.get(pk=note.pk).text, 'Sabah antrenman yapıyor')

    def test_update_works_when_capacity_is_full_and_cannot_target_someone_else(self):
        note = CoachNote.objects.create(user=self.user, text='Sabah antrenman yapıyor')
        CoachNote.objects.bulk_create([CoachNote(user=self.user, text=f'Not {i}') for i in range(29)])
        memory.save_note(self.user, 'Akşam antrenman yapıyor', note_id=note.pk, said=['Akşam antrenman yapıyorum'])
        other = User.objects.create_user(username='other-memory', email='other-memory@example.invalid')
        theirs = CoachNote.objects.create(user=other, text='Sabah antrenman yapıyor')
        self.assertEqual(self.put(theirs, 'Akşam antrenman yapıyor').status_code, 404)
        self.assertEqual(self.client.delete(f'/api/ai/chat/notes/{theirs.pk}/').status_code, 404)

    def test_manual_edit_records_provenance_and_rejects_stale_edit_and_undo(self):
        answer, _ = self.say('Sabah antrenman yapıyorum', calls(('remember', {'note': 'Sabah antrenman yapıyor'})), reply('Tamam.'))
        note = CoachNote.objects.get(user=self.user)
        old_time = note.updated_at.isoformat()
        result = self.put(note, 'Akşam antrenman yapıyor', updated_at=old_time)
        self.assertEqual(result.status_code, 200)
        shown = result.json()['notes'][0]
        self.assertEqual(shown['source'], 'manual')
        self.assertEqual(shown['history'][0]['source_quote'], 'Sabah antrenman yapıyorum')
        self.assertEqual(self.put(note, 'Öğlen antrenman yapıyor', updated_at=old_time).status_code, 409)
        self.assertEqual(self.decide(answer['actions'][0]).status_code, 409)
        data = self.client.get('/api/account/').json()
        self.assertEqual(data['coach_notes'][0]['history'][0]['text'], 'Sabah antrenman yapıyor')

    def test_source_binding_does_not_attach_old_message_to_intervening_manual_edit(self):
        from tracker.assist import tools
        def answer(user, message, **kwargs):
            result, action = tools.remember(user, {'note': 'Sabah antrenman yapıyor'}, tools.Turn(said=[message]))
            note = CoachNote.objects.get(pk=result['note_id'])
            memory.save_note(user, 'Akşam antrenman yapıyor', note_id=note.pk, source='manual')
            return {'reply': 'Tamam.', 'actions': [action], 'check': {}}
        with patch('tracker.assist.tasks.coach_answer', side_effect=answer):
            response = self.client.post('/api/ai/chat/', json.dumps({'message': 'Sabah antrenman yapıyorum'}), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        note = CoachNote.objects.get(user=self.user)
        self.assertEqual((note.text, note.source, note.source_message_id), ('Akşam antrenman yapıyor', 'manual', None))
        # The user's correction during the turn also stops the scan of that turn's message.
        with patch('tracker.assist.memory_worker.extract') as extract:
            memory_worker.process_one()
        extract.assert_not_called()
        self.assertFalse(CoachMemoryJob.objects.filter(status='queued').exists())

    def test_manual_edit_during_turn_prevents_subsequent_inline_write(self):
        note, _ = memory.save_note(self.user, 'Sabah antrenman yapıyor', source='manual')
        with memory.turn_guard(self.user):
            memory.save_note(self.user, 'Akşam antrenman yapıyor', note_id=note.pk, source='manual')
            with self.assertRaises(APIError):
                memory.save_note(self.user, 'Sabah antrenman yapıyor', note_id=note.pk, said=['Sabah antrenman yapıyorum'])
            with self.assertRaises(APIError):
                memory.delete_note(self.user, note.pk, source='coach')
        note.refresh_from_db()
        self.assertEqual(note.text, 'Akşam antrenman yapıyor')

    def test_the_coach_may_keep_writing_its_own_notes_in_one_turn(self):
        with memory.turn_guard(self.user):
            first, _ = memory.save_note(self.user, 'Sabah antrenman yapıyor', said=['Sabah antrenman yapıyorum'])
            memory.save_note(self.user, 'Akşam antrenman yapıyor', note_id=first.pk, said=['Akşam antrenman yapıyorum'])
            memory.delete_note(self.user, first.pk, source='coach')
        self.assertFalse(CoachNote.objects.exists())

    def test_deleted_note_cannot_be_relearned_from_old_chat_without_new_user_request(self):
        self.say('Fıstık alerjim var', calls(('remember', {'note': 'Fıstık alerjisi var'})), reply('Tamam.'))
        note = CoachNote.objects.get(user=self.user)
        self.client.delete(f'/api/ai/chat/notes/{note.pk}/')
        _, provider = self.say('Akşam ne yesem?', calls(('remember', {'note': 'Fıstık alerjisi var'})), reply('Sebze yemeği.'))
        self.assertFalse(self.results(provider)[0]['ok'])
        self.assertFalse(CoachNote.objects.exists())
        # A reminder request is not a request to keep a note.
        _, provider = self.say('Her sabah su içmeyi hatırlat', calls(('remember', {'note': 'Fıstık alerjisi var'})), reply('Tamam.'))
        self.assertFalse(self.results(provider)[0]['ok'])
        # Asked to keep it, the coach may note what the user said a little earlier.
        _, provider = self.say('Bunu not al lütfen', calls(('remember', {'note': 'Fıstık alerjisi var'})), reply('Not aldım.'))
        self.assertTrue(self.results(provider)[0]['ok'])
        self.assertEqual(CoachNote.objects.get(user=self.user).text, 'Fıstık alerjisi var')

    def test_unrelated_stale_profile_save_cannot_revalidate_old_memory_job(self):
        stale = Profile.objects.get(user=self.user)
        message = ChatMessage.objects.create(user=self.user, role='user', content='Sabah antrenman yapıyorum')
        ChatMessage.objects.create(user=self.user, role='assistant', content='Tamam.')
        memory_worker.queue(self.user.pk, message)
        memory.save_note(self.user, 'Akşam antrenman yapıyor', source='manual')
        revision = Profile.objects.get(user=self.user).memory_revision
        stale.coach_name = 'Yeni koç'
        stale.save()
        self.assertEqual(Profile.objects.get(user=self.user).memory_revision, revision)
        self.assertEqual(Profile.objects.get(user=self.user).coach_name, 'Yeni koç')
        with patch('tracker.assist.memory_worker.extract') as extract:
            memory_worker.process_one()
        extract.assert_not_called()

    def test_health_facts_and_profile_settings_share_one_value_and_undo_conflicts(self):
        answer, _ = self.say('Fıstık alerjim var', calls(('remember', {'note': 'Fıstık alerjisi var'})), reply('Tamam.'))
        profile = Profile.objects.get(user=self.user)
        self.assertEqual(profile.health_profile, {'allergies': 'Fıstık'})
        note = CoachNote.objects.get(user=self.user)
        self.assertEqual(self.put(note, 'Fıstık alerjisi yok').status_code, 200)
        self.assertEqual(Profile.objects.get(user=self.user).health_profile, {'allergies': ''})
        self.assertEqual(self.decide(answer['actions'][0]).status_code, 409)
        self.client.put('/api/profile/', json.dumps({'health_profile': {'allergies': 'Fıstık', 'lactose_intolerance': True}}), content_type='application/json')
        note.refresh_from_db()
        self.assertEqual(note.text, 'Fıstık alerjisi var')
        self.assertEqual(note.source, 'profile')
        self.client.delete(f'/api/ai/chat/notes/{note.pk}/')
        self.assertEqual(Profile.objects.get(user=self.user).health_profile, {'allergies': '', 'lactose_intolerance': True})

    def test_repeated_legacy_health_note_is_upgraded_to_canonical_profile(self):
        old = CoachNote.objects.create(user=self.user, text='Fıstık alerjisi var')
        saved, delta = memory.save_note(self.user, old.text, said=['Fıstık alerjim var'])
        self.assertEqual(saved.pk, old.pk)
        self.assertIsNotNone(delta)
        self.assertEqual(Profile.objects.get(user=self.user).health_profile['allergies'], 'Fıstık')
        self.client.put('/api/profile/', json.dumps({'health_profile': {}}), content_type='application/json')
        self.assertFalse(CoachNote.objects.filter(pk=old.pk).exists())

    def test_lactose_and_gluten_negative_facts_keep_their_polarity(self):
        for note, source, key in [('Laktoz intoleransı yok', 'Laktoz intoleransım yok', 'lactose_intolerance'),
                                  ('Glutensiz beslenmiyor', 'Glutensiz beslenmiyorum', 'gluten_free')]:
            memory.save_note(self.user, note, said=[source])
            self.assertIs(Profile.objects.get(user=self.user).health_profile[key], False)

    def test_health_creation_and_deletion_undo_restore_canonical_profile(self):
        answer, _ = self.say('Susam alerjim var', calls(('remember', {'note': 'Susam alerjisi var'})), reply('Tamam.'))
        note = CoachNote.objects.get(user=self.user)
        deleted, _ = self.say('Susam alerjisi notunu sil', calls(('forget', {'note_id': note.pk})), reply('Tamam.'))
        self.assertEqual(Profile.objects.get(user=self.user).health_profile['allergies'], '')
        self.assertEqual(self.decide(deleted['actions'][0]).status_code, 200)
        self.assertEqual(Profile.objects.get(user=self.user).health_profile['allergies'], 'Susam')

    def test_reset_erases_notes_provenance_and_jobs(self):
        self.say('Sabah antrenman yapıyorum', calls(('remember', {'note': 'Sabah antrenman yapıyor'})), reply('Tamam.'))
        said = ChatMessage.objects.filter(user=self.user, role='user').last()
        memory_worker.queue(self.user.pk, said)
        self.assertTrue(CoachMemoryJob.objects.exists())
        response = self.client.post('/api/account/reset/', json.dumps({'confirmed': True}), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(CoachNote.objects.exists() or CoachMemoryJob.objects.exists())


    def test_saving_another_profile_field_keeps_the_health_notes(self):
        # Older profiles hold False for every flag and no allergies; the forms send that section back.
        unset = {'allergies': '', 'lactose_intolerance': False, 'gluten_free': False}
        Profile.objects.filter(user=self.user).update(health_profile=unset)
        texts = ['Laktoz intoleransı var', 'Fıstık alerjisi var', 'Glutensiz besleniyor']
        for text in texts:
            CoachNote.objects.create(user=self.user, text=text)
        revision = Profile.objects.get(user=self.user).memory_revision
        response = self.client.put('/api/profile/', json.dumps({'weight': 79, 'health_profile': unset}), content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(sorted(CoachNote.objects.values_list('text', flat=True)), sorted(texts))
        self.assertEqual(Profile.objects.get(user=self.user).memory_revision, revision)

    def test_a_health_fact_changed_in_settings_rewrites_only_its_own_note(self):
        Profile.objects.filter(user=self.user).update(health_profile={'allergies': 'Fıstık', 'lactose_intolerance': False})
        allergy = CoachNote.objects.create(user=self.user, text='Fıstık alerjisi var')
        lactose = CoachNote.objects.create(user=self.user, text='Laktoz intoleransı var')
        put = lambda health: self.client.put('/api/profile/', json.dumps({'health_profile': health}), content_type='application/json')
        self.assertEqual(put({'allergies': 'Fıstık', 'lactose_intolerance': True}).status_code, 200)
        allergy.refresh_from_db(); lactose.refresh_from_db()
        self.assertEqual((allergy.text, allergy.source), ('Fıstık alerjisi var', 'legacy'))
        self.assertEqual((lactose.text, lactose.source, lactose.fact_value), ('Laktoz intoleransı var', 'profile', True))
        self.assertEqual(put({'allergies': '', 'lactose_intolerance': True}).status_code, 200)
        allergy.refresh_from_db()
        self.assertEqual((allergy.text, allergy.source), ('Fıstık alerjisi yok', 'profile'))
        self.assertEqual(allergy.history[-1]['text'], 'Fıstık alerjisi var')

    def test_an_empty_health_profile_does_not_break_notes(self):
        Profile.objects.filter(user=self.user).update(health_profile=None)
        memory.save_note(self.user, 'Fıstık alerjisi var', said=['Fıstık alerjim var'])
        self.assertEqual(Profile.objects.get(user=self.user).health_profile['allergies'], 'Fıstık')

    def test_past_intended_and_other_peoples_facts_are_not_notes(self):
        for note, said in [('Fıstık alerjisi var', 'Eskiden fıstık alerjim vardı'),
                           ('Laktoz intoleransı var', 'Laktoz intoleransım geçti'),
                           ('Laktoz intoleransı var', 'Laktoz intoleransım vardı ama artık sorun yok'),
                           ('Akşam antrenman yapıyor', 'Akşam antrenman yapmayı düşünüyorum'),
                           ('Akşam antrenman yapıyor', 'Akşam antrenman yapacağım'),
                           ('Vegan besleniyor', 'Kocam vegan besleniyor'),
                           ('Vegan besleniyor', 'Karım vegan besleniyor'),
                           ('Glutensiz besleniyor', 'Çocuğum glutensiz besleniyor')]:
            with self.subTest(said=said), self.assertRaises(APIError):
                memory.save_note(self.user, note, said=[said])
        self.assertFalse(CoachNote.objects.exists())
        self.assertNotIn('clinician_managed', Profile.objects.get(user=self.user).health_profile or {})
        for note, said in [('Akşam antrenman yapıyor', 'Artık akşam antrenman yapıyorum'),
                           ('Dizi için doktor takibinde', 'Dizim için doktor takibindeyim'),
                           ('Diyabet için doktor takibinde', 'Diyabet için doktor takibindeyim')]:
            with self.subTest(said=said):
                memory.save_note(self.user, note, said=[said])
        self.assertNotIn('clinician_managed', Profile.objects.get(user=self.user).health_profile or {})


@override_settings(**AI, AI_RATE_LIMIT_PER_MINUTE=1000, AI_RATE_LIMIT_PER_HOUR=10000)
class MemoryWorkerTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='memory-worker', email='worker-memory@example.invalid')
        Profile.objects.create(user=self.user)
        self.message = ChatMessage.objects.create(user=self.user, role='user', content='Sabah antrenman yapıyorum')
        self.reply = ChatMessage.objects.create(user=self.user, role='assistant', content='Tamam.')
        memory_worker.queue(self.user.pk, self.message)

    def result(self, note='Sabah antrenman yapıyor', evidence='Sabah antrenman yapıyorum', summary=''):
        return {'facts': [{'note': note, 'evidence': evidence, 'note_id': None}], 'summary': summary}

    def test_background_extraction_is_durable_idempotent_and_uses_actual_provider_contract(self):
        memory_worker.queue(self.user.pk, self.message)
        self.assertEqual(CoachMemoryJob.objects.count(), 1)
        with patch('tracker.assist.client.provider_post', return_value=reply(self.result())) as provider:
            self.assertTrue(memory_worker.process_one())
        sent = provider.call_args.kwargs['json']
        self.assertIn('Kullanıcı (yeni): ' + self.message.content, sent['messages'][-1]['content'])
        self.assertIn('Koç: Tamam.', sent['messages'][-1]['content'])
        self.assertIn('nvext', sent)
        note = CoachNote.objects.get(user=self.user)
        self.assertEqual((note.source, note.source_message_id), ('background', self.message.pk))
        self.assertEqual(self.reply.actions.count(), 1)
        self.assertEqual(CoachMemoryJob.objects.get().status, 'completed')
        self.assertFalse(memory_worker.process_one())
        action = self.reply.actions.get()
        from tracker.assist.tools import undo
        undo(self.user, action)
        self.assertFalse(CoachNote.objects.exists())

    def test_manual_edit_before_processing_prevents_old_job_reintroducing_fact(self):
        memory.save_note(self.user, 'Akşam antrenman yapıyor', source='manual')
        with patch('tracker.assist.memory_worker.extract') as extract:
            memory_worker.process_one()
        extract.assert_not_called()
        self.assertEqual(CoachMemoryJob.objects.get().status, 'skipped')

    def test_multiple_queued_turns_accumulate_and_older_retry_cannot_replace_newer_fact(self):
        second = ChatMessage.objects.create(user=self.user, role='user', content='Akşam antrenman yapıyorum')
        ChatMessage.objects.create(user=self.user, role='assistant', content='Tamam.')
        memory_worker.queue(self.user.pk, second)
        with patch('tracker.assist.memory_worker.extract', side_effect=[self.result(), self.result('Akşam antrenman yapıyor', second.content)]):
            memory_worker.process_one()
            memory_worker.process_one()
        self.assertEqual(list(CoachMemoryJob.objects.values_list('status', flat=True)), ['completed', 'completed'])
        note = CoachNote.objects.get(user=self.user)
        self.assertEqual(note.text, 'Akşam antrenman yapıyor')
        with self.assertRaises(APIError):
            memory.save_note(self.user, 'Sabah antrenman yapıyor', said=[self.message.content],
                quote=self.message.content, source='background', source_message=self.message)

    def test_edit_during_model_call_is_not_overwritten(self):
        def extract(*args):
            memory.save_note(self.user, 'Akşam antrenman yapıyor', source='manual')
            return self.result()
        with patch('tracker.assist.memory_worker.extract', side_effect=extract):
            memory_worker.process_one()
        self.assertEqual(CoachNote.objects.get().text, 'Akşam antrenman yapıyor')
        self.assertEqual(CoachMemoryJob.objects.get().status, 'skipped')

    def test_chat_deletion_during_model_call_cannot_recreate_memory(self):
        def extract(*args):
            self.message.delete()
            return self.result()
        with patch('tracker.assist.memory_worker.extract', side_effect=extract):
            memory_worker.process_one()
        self.assertFalse(CoachNote.objects.exists() or CoachMemoryJob.objects.exists())

    def test_ungrounded_background_fact_is_not_saved(self):
        with patch('tracker.assist.memory_worker.extract', return_value=self.result('Fıstık alerjisi var', 'Fıstık alerjim var')):
            memory_worker.process_one()
        self.assertFalse(CoachNote.objects.exists())
        self.assertEqual(CoachMemoryJob.objects.get().result['rejected'], 1)

    def test_a_scan_takes_a_site_place_but_not_the_users_own(self):
        from tracker.services import ai_request, ai_slot
        other = User.objects.create_user(username='other-slot', email='other-slot@example.invalid')
        with override_settings(AI_MAX_CONCURRENT=2, AI_QUEUE_WAIT_SECONDS=0), ai_slot(self.user, background=True):
            with ai_request(self.user):  # the user's next message still runs during the scan of the last one
                with self.assertRaises(APIError):
                    with ai_request(other):
                        self.fail('Site concurrency limit was bypassed')
            with self.assertRaises(APIError):
                with ai_slot(self.user, background=True):
                    self.fail('Two scans ran for one account')

    def test_a_running_scan_holds_a_place_while_the_model_answers(self):
        from tracker.models import RateBucket
        seen = []
        def extract(user, message, notes):
            seen.append(RateBucket.objects.filter(key__startswith=f'ai-lease:memory:{user.pk}:').count())
            return self.result()
        with patch('tracker.assist.memory_worker.extract', side_effect=extract):
            self.assertTrue(memory_worker.process_one())
        self.assertEqual(seen, [1])
        self.assertFalse(RateBucket.objects.filter(key__startswith='ai-lease:memory:').exists())

    def test_foreground_turn_defers_background_extraction_without_spending_attempt(self):
        from tracker.services import ai_request
        with ai_request(self.user), patch('tracker.assist.memory_worker.extract') as extract:
            self.assertFalse(memory_worker.process_one())
        extract.assert_not_called()
        self.assertEqual(CoachMemoryJob.objects.get().attempts, 0)

    def test_failed_provider_retries_and_expired_worker_lease_is_recovered(self):
        with patch('tracker.assist.memory_worker.extract', side_effect=APIError('Yoğun', 503, 'ai_retryable')):
            memory_worker.process_one()
        job = CoachMemoryJob.objects.get()
        self.assertEqual((job.status, job.attempts), ('queued', 1))
        self.assertIsNone(job.completed_at)
        CoachMemoryJob.objects.update(status='processing', started_at=timezone.now() - timedelta(minutes=6))
        with patch('tracker.assist.memory_worker.extract', return_value=self.result()):
            memory_worker.process_one()
        self.assertEqual(CoachMemoryJob.objects.get().status, 'completed')


    def test_a_scan_leaves_the_shared_ai_window_to_people_and_does_not_count_the_wait(self):
        import hashlib
        from tracker.models import RateBucket
        with self.settings(AI_RATE_LIMIT_PER_MINUTE=8):
            RateBucket.objects.create(key=hashlib.sha256(b'ai-minute:site').hexdigest(), count=5,
                                      expires_at=timezone.now() + timedelta(seconds=60))
            with patch('tracker.assist.memory_worker.extract') as extract:
                self.assertFalse(memory_worker.process_one())
            extract.assert_not_called()
        job = CoachMemoryJob.objects.get()
        self.assertEqual((job.status, job.attempts), ('queued', 0))
        self.assertGreater(job.next_attempt_at, timezone.now())
        # A window that fills during the call is not an attempt either.
        CoachMemoryJob.objects.update(next_attempt_at=None)
        with patch('tracker.assist.memory_worker.extract', side_effect=APIError('Sınır', 429, 'ai_retryable')):
            self.assertTrue(memory_worker.process_one())
        job.refresh_from_db()
        self.assertEqual((job.status, job.attempts), ('queued', 0))

    def test_a_switched_off_or_stale_scan_is_dropped_instead_of_waiting_forever(self):
        with self.settings(AI_MEMORY_EXTRACTION_ENABLED='0'), patch('tracker.assist.memory_worker.extract') as extract:
            self.assertTrue(memory_worker.process_one())
        extract.assert_not_called()
        job = CoachMemoryJob.objects.get()
        self.assertEqual((job.status, job.result['reason']), ('skipped', 'disabled'))
        self.assertFalse(memory_worker.pending(self.user))
        CoachMemoryJob.objects.update(status='queued', created_at=timezone.now() - timedelta(hours=13))
        self.assertFalse(memory_worker.pending(self.user))
        with patch('tracker.assist.memory_worker.extract') as extract:
            self.assertTrue(memory_worker.process_one())
        extract.assert_not_called()
        self.assertEqual(CoachMemoryJob.objects.get().result['reason'], 'stale')

    def test_a_stretch_of_photos_without_words_is_marked_read_without_the_model(self):
        CoachMemoryJob.objects.all().delete()
        for content in memory_worker.WORDLESS + ('Tamam',):
            last = ChatMessage.objects.create(user=self.user, role='user', content=content)
        CoachMemoryJob.objects.create(user=self.user, message=self.message, reply=self.reply, revision=0, status='completed')
        memory_worker.queue(self.user.pk, last)
        job = CoachMemoryJob.objects.get(message=last)
        self.assertEqual((job.status, job.result['reason'], job.since), ('skipped', 'nothing_said', self.message.pk))
        with patch('tracker.assist.memory_worker.extract') as extract:
            self.assertFalse(memory_worker.process_one())
        extract.assert_not_called()

    def test_the_worker_analyses_a_waiting_photo_before_any_memory_scan(self):
        from django.core.management import call_command
        with patch('tracker.management.commands.runworker.process_one', return_value=True), \
                patch('tracker.management.commands.runworker.process_memory') as scan:
            call_command('runworker', '--once')
        scan.assert_not_called()
        with patch('tracker.management.commands.runworker.process_one', return_value=False), \
                patch('tracker.management.commands.runworker.process_memory', return_value=False) as scan:
            call_command('runworker', '--once')
        scan.assert_called_once()
