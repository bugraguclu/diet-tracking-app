from django.test import SimpleTestCase
from django.test import override_settings
from unittest.mock import patch

from tracker.assist import client, registry, style
from tracker.tests.test_assist import AI
from tracker.tests.test_coach_stream import provider, written


class StyleOutputTests(SimpleTestCase):
    neutral = {'allowed_address': None, 'emoji_allowed': False, 'formality': 'neutral', 'register': 'sen'}

    def test_uninvited_prefix_and_emoji_are_removed_without_rewriting_content(self):
        for text in ('Knk, iyi bir başlangıç. 🙂', '**Knk**, iyi bir başlangıç. 👨‍👩‍👧',
                     'Kanka: iyi bir başlangıç. 👍🏽'):
            with self.subTest(text=text):
                self.assertEqual(style.clean_reply(text, self.neutral), 'İyi bir başlangıç.')

    def test_removing_inline_emoji_preserves_single_spaces(self):
        self.assertEqual(style.clean_reply('Selam! 😊 Harika 👍🏽', self.neutral), 'Selam! Harika')
        self.assertEqual(style.clean_reply('Bir 😊 👍🏽 adım.', self.neutral), 'Bir adım.')

    def test_allowed_address_is_preserved_and_no_address_is_added(self):
        allowed = {**self.neutral, 'allowed_address': 'knk'}
        self.assertEqual(style.clean_reply('Knk, suyunu ekledim.', allowed), 'Knk, suyunu ekledim.')
        self.assertEqual(style.clean_reply('Suyunu ekledim.', allowed), 'Suyunu ekledim.')
        self.assertEqual(style.clean_reply('Kanka, suyunu ekledim.', allowed), 'Suyunu ekledim.')

    def test_ordinary_words_and_quoted_content_are_unchanged(self):
        for text in ('Canım çekti demek aç olmakla aynı şey olmayabilir.', 'Örneğin “knk” bir hitaptır.',
                     'Bugün 250 ml su içtin.', '**Öneri:** Bir adım seç.'):
            self.assertEqual(style.clean_reply(text, self.neutral), text)

    def test_emoji_is_preserved_when_the_user_allows_it(self):
        allowed = {**self.neutral, 'emoji_allowed': True}
        self.assertEqual(style.clean_reply('Bir adım seç. 🙂', allowed), 'Bir adım seç. 🙂')

    def test_stream_uses_cumulative_snapshots_and_never_exposes_a_forbidden_prefix(self):
        for text in ('Knk, iyi bir başlangıç. 🙂', '**Knk**, iyi bir başlangıç. 👨‍👩‍👧', 'Nötr bir yanıt.'):
            seen = []
            stream = style.stream_filter(seen.append, self.neutral)
            for end in range(1, len(text) + 1):
                stream.feed(text[:end])
            stream.finish()
            self.assertEqual(seen[-1], style.clean_reply(text, self.neutral))
            self.assertTrue(all('knk' not in item.casefold() for item in seen))
            self.assertTrue(all(not style.EMOJI.search(item) for item in seen))

    def test_empty_and_short_streams_finish_without_duplicate_callbacks(self):
        seen = []
        stream = style.stream_filter(seen.append, self.neutral)
        stream.finish()
        self.assertEqual(seen, [])
        stream.feed('Su')
        stream.finish()
        stream.finish()
        self.assertEqual(seen, ['Su'])

    def test_allowed_prefix_and_emoji_survive_streaming(self):
        allowed = {**self.neutral, 'allowed_address': 'knk', 'emoji_allowed': True}
        seen = []
        stream = style.stream_filter(seen.append, allowed)
        for snapshot in ('K', 'Knk', 'Knk,', 'Knk, merhaba', 'Knk, merhaba 🙂'):
            stream.feed(snapshot)
        stream.finish()
        self.assertEqual(seen[-1], 'Knk, merhaba 🙂')


@override_settings(**AI)
class StyleClientOutputTests(SimpleTestCase):
    def test_both_provider_paths_keep_raw_logs_and_filter_final_text(self):
        from tracker.tests.test_assist import reply
        for name in ('coach_tools', 'coach_chat'):
            task = registry.TASKS[name]
            messages = [client.system_message(task, {}, message='Bana knk deme. Tek fikir ver.'),
                        {'role': 'user', 'content': 'Bana knk deme. Tek fikir ver.'}]
            with self.subTest(task=name), patch('tracker.assist.client.ai_provider_allowance'), \
                 patch('tracker.assist.client.ai_log.note') as note, \
                 patch('tracker.assist.client.provider_post', return_value=reply('Knk, iyi bir başlangıç. 🙂')):
                text = client.tool_round(task, messages, [])['content'] if name == 'coach_tools' else client.complete(task, messages)
            self.assertEqual(text, 'İyi bir başlangıç.')
            self.assertIn('Knk', note.call_args.args[1]['raw'])
            self.assertIn('🙂', note.call_args.args[1]['raw'])

    def test_ready_delta_stream_is_filtered_before_any_forbidden_prefix_is_emitted(self):
        task = registry.TASKS['coach_tools']
        messages = [client.system_message(task), {'role': 'user', 'content': 'Bana knk deme. Tek fikir ver.'}]
        with patch('tracker.assist.client.ai_provider_allowance'), \
             patch('tracker.assist.client.ai_log.note') as note, \
             patch('tracker.assist.client.provider_stream', return_value=provider(*written('Knk, iyi bir başlangıç. 🙂', size=1))):
            stream = client.stream_round(task, messages, [])
            pieces = []
            while True:
                try:
                    pieces.append(next(stream))
                except StopIteration as stopped:
                    answer = stopped.value
                    break
        self.assertEqual(''.join(pieces), 'İyi bir başlangıç.')
        self.assertEqual(answer['content'], ''.join(pieces))
        self.assertTrue(all('knk' not in ''.join(pieces[:end]).casefold() for end in range(len(pieces) + 1)))
        self.assertIn('Knk', note.call_args.args[1]['raw'])
