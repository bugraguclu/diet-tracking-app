"""Unlimited application usage and actionable, private provider failures."""
import hashlib
import time
from datetime import timedelta
from unittest.mock import patch

import httpx
from django.test import TestCase, override_settings
from django.utils import timezone

from tracker import ai
from tracker.assist import client, registry
from tracker.models import RateBucket, User
from tracker.services import APIError, ai_provider_allowance, ai_slot


@override_settings(AI_RATE_LIMIT_PER_MINUTE=0, AI_RATE_LIMIT_PER_HOUR=0, AI_MAX_CONCURRENT=0,
                   NVIDIA_API_KEY='test-only', NVIDIA_CHAT_MODEL='test-chat')
class AiAvailabilityTests(TestCase):
    def test_disabled_windows_ignore_existing_full_buckets(self):
        for key in ('ai-minute:site', 'ai-hour:site'):
            RateBucket.objects.create(key=hashlib.sha256(key.encode()).hexdigest(), count=10000,
                                      expires_at=timezone.now() + timedelta(hours=1))
        for _ in range(20):
            ai_provider_allowance()
        self.assertEqual(list(RateBucket.objects.values_list('count', flat=True)), [10000, 10000])
        from tracker.services import ai_headroom
        self.assertTrue(ai_headroom())

    @override_settings(AI_RATE_LIMIT_PER_HOUR=1)
    def test_one_window_can_remain_enabled(self):
        ai_provider_allowance()
        with self.assertRaises(APIError) as caught:
            ai_provider_allowance()
        self.assertIn('saatlik', caught.exception.message)
        self.assertFalse(RateBucket.objects.filter(key=hashlib.sha256(b'ai-minute:site').hexdigest()).exists())

    def test_unlimited_site_capacity_keeps_account_serialisation_and_cleanup(self):
        first = User.objects.create_user(username='availability-first', email='first@example.invalid')
        second = User.objects.create_user(username='availability-second', email='second@example.invalid')
        with ai_slot(first), ai_slot(second):
            with self.assertRaises(APIError) as caught:
                with ai_slot(first):
                    self.fail('Overlapping changes in the same account must remain serialised')
            self.assertEqual(caught.exception.code, 'ai_busy')
            self.assertEqual(RateBucket.objects.filter(key__startswith='ai-lease:').count(), 2)
        self.assertFalse(RateBucket.objects.filter(key__startswith='ai-lease:').exists())

    def test_provider_failures_are_private_and_explain_the_cause(self):
        from tracker.assist.provider_errors import check_response
        for status, fragment, code in [(401, 'anahtar', 'ai_provider'), (402, 'kullanım hakkı', 'ai_provider'),
                                       (403, 'erişim', 'ai_provider'), (404, 'erişim', 'ai_provider'),
                                       (410, 'erişim', 'ai_provider'), (429, 'yoğun', 'ai_retryable'),
                                       (503, 'yoğun', 'ai_retryable')]:
            response = httpx.Response(status, json={'detail': "Not found for account 'private-account-id'"})
            for invoke in (check_response, client.content_of):
                with self.subTest(status=status, path=invoke.__name__), self.assertRaises(APIError) as caught:
                    invoke(response)
                self.assertEqual(caught.exception.code, code)
                self.assertIn(fragment, caught.exception.message)
                self.assertNotIn('private-account-id', caught.exception.message)
