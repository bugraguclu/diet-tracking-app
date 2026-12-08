"""Weekly AI performance from the logged requests (AiLog.metrics), for the owner only.

    python backend/manage.py ai_performance                  # last 4 weeks, every feature
    python backend/manage.py ai_performance --weeks 8 --feature coach
    python backend/manage.py ai_performance --json

Aggregates only: no user, message or reply appears. The same rows are the "Performans" sheet of ai_report.
"""
import json
from datetime import timedelta
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from tracker.assist.metrics import weekly
from tracker.assist.report import FEATURE_LABELS
from tracker.models import AiLog

COLUMNS = [('week', 'Hafta'), ('feature', 'Özellik'), ('requests', 'İstek'), ('success_rate', 'Başarı'),
           ('p50_ms', 'Medyan ms'), ('p90_ms', '%90 ms'), ('calls_per_request', 'Çağrı/istek'), ('busy_rounds', 'Meşgul'),
           ('tool_calls', 'Araç'), ('tool_refused', 'Ret'), ('prompt_tokens_per_request', 'Token/istek'), ('cached_share', 'Önbellek'),
           ('formal_address', 'Siz'), ('copied_tool_error', 'Not kopyası'), ('shortcuts', 'Kısayol')]


class Command(BaseCommand):
    help = 'AI isteklerinin haftalık başarı, süre, çağrı, token ve araç özetini yazar (yalnız toplamlar).'

    def add_arguments(self, parser):
        parser.add_argument('--weeks', type=int, default=4)
        parser.add_argument('--feature', choices=sorted({*FEATURE_LABELS, 'coach_memory'}))
        parser.add_argument('--json', action='store_true')

    def handle(self, *args, **options):
        if options['weeks'] < 1:
            raise CommandError('--weeks en az 1 olmalı.')
        logs = AiLog.objects.filter(created_at__gte=timezone.now() - timedelta(weeks=options['weeks'])).only(
            'feature', 'status', 'error_code', 'duration_ms', 'metrics', 'created_at')
        if options['feature']:
            logs = logs.filter(feature=options['feature'])
        rows = weekly(logs.iterator())
        if options['json']:
            self.stdout.write(json.dumps(rows, ensure_ascii=False, indent=2))
            return
        table = [[label for _, label in COLUMNS]]
        for row in rows:
            values = {**row, 'feature': FEATURE_LABELS.get(row['feature'], row['feature']),
                      'success_rate': f'%{round(row["success_rate"] * 100)}',
                      'cached_share': f'%{round(row["cached_share"] * 100)}' if row['cached_share'] is not None else '—',
                      'formal_address': f'{row["formal_address"]}/{row["formal_checked"]}' if row['formal_checked'] else '—'}
            table.append(['—' if values[key] is None else str(values[key]) for key, _ in COLUMNS])
        widths = [max(len(line[i]) for line in table) for i in range(len(COLUMNS))]
        for line in table:
            self.stdout.write('  '.join(cell.ljust(width) for cell, width in zip(line, widths)).rstrip())
        errors = [(row['week'], FEATURE_LABELS.get(row['feature'], row['feature']), row['errors']) for row in rows if row['errors']]
        if errors:
            self.stdout.write('\nHatalar:')
            for week, feature, counts in errors:
                self.stdout.write(f'  {week} {feature}: ' + ', '.join(f'{code} {count}' for code, count in counts.items()))
