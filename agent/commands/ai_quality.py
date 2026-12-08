"""Private aggregate only: no prompts, replies, email or body data in JSON output."""
import json
from datetime import timedelta
from pathlib import Path
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from tracker.assist.quality import aggregate
from tracker.models import AiLog


class Command(BaseCommand):
    help = 'Ham AI hatası, düzeltilen hata, kullanıcıya ulaşan hata ve insan incelemesi metrikleri.'
    def add_arguments(self, parser):
        parser.add_argument('--days', type=int, default=30)
        parser.add_argument('--out')
    def handle(self, *args, **options):
        if options['days'] < 1:
            raise CommandError('--days en az 1 olmalı.')
        rows = AiLog.objects.select_related('user').prefetch_related('feedback').filter(created_at__gte=timezone.now()-timedelta(days=options['days']))
        output = json.dumps({'version': 1, 'kind': 'rule_consistency', 'human_review_is_separate': True,
                             'groups': aggregate(rows)}, ensure_ascii=False, indent=2)
        if options['out']:
            Path(options['out']).write_text(output + '\n', encoding='utf-8')
        self.stdout.write(output)
