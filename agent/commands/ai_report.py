"""Excel report of logged AI requests, each answer judged against our food database,
the user's own words and the app's own calculations.

    python backend/manage.py ai_report                       # last 30 days
    python backend/manage.py ai_report --days 7 --feature meal_text --out rapor.xlsx
    python backend/manage.py ai_report --user 12 --emails

Users appear as #id unless --emails is given. The file holds users' own words: keep it
off shared drives and delete it when the review is done.
"""
from datetime import timedelta
from pathlib import Path
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone
from tracker.assist.learning import MEAL_TEXT_DRAFTS, REVIEWED_DRAFTS
from tracker.assist.report import FEATURE_LABELS, workbook
from tracker.models import AiLog, EntryTrace


class Command(BaseCommand):
    help = 'AI isteklerini ve yanıtlarını veritabanı ve hesaplarla karşılaştıran Excel raporu üretir.'

    def add_arguments(self, parser):
        parser.add_argument('--days', type=int, default=30, help='Son kaç günün kayıtları (varsayılan 30).')
        parser.add_argument('--feature', choices=sorted(FEATURE_LABELS), help='Yalnız bu özellik.')
        parser.add_argument('--user', type=int, help='Yalnız bu kullanıcı kimliği.')
        parser.add_argument('--emails', action='store_true', help='Kullanıcıyı #kimlik yerine e-postasıyla göster.')
        parser.add_argument('--out', help='Dosya yolu (varsayılan ai-raporu-YYYYMMDD.xlsx).')

    def handle(self, *args, **options):
        if options['days'] < 1:
            raise CommandError('--days en az 1 olmalı.')
        logs = AiLog.objects.select_related('user').prefetch_related('feedback').filter(created_at__gte=timezone.now() - timedelta(days=options['days']))
        if options['feature']:
            logs = logs.filter(feature=options['feature'])
        if options['user']:
            logs = logs.filter(user_id=options['user'])
        logs = list(logs.order_by('created_at'))
        # Confirmed AI drafts of the same period: how often users corrected them before saving.
        # "Koçun ile ekle" counts the parser's drafts next to the model's (learning.REVIEWED_DRAFTS).
        drafts = {'meal_text': MEAL_TEXT_DRAFTS, 'meal_photo': Q(method='photo')}.get(
            options['feature'], Q(pk__in=[]) if options['feature'] else REVIEWED_DRAFTS)
        traces = EntryTrace.objects.filter(drafts, meal__isnull=False,
                                           created_at__gte=timezone.now() - timedelta(days=options['days']))
        if options['user']:
            traces = traces.filter(user_id=options['user'])
        out = Path(options['out'] or f'ai-raporu-{timezone.localdate():%Y%m%d}.xlsx')
        workbook(logs, show_email=options['emails'], traces=traces.only('method', 'initial', 'final', 'corrections', 'versions').iterator()).save(out)
        self.stdout.write(f'{len(logs)} istek → {out.resolve()}')
