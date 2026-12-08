"""Sends one small sample request per AI task to NVIDIA and prints what came back.

Run on the server after setting NVIDIA_API_KEY, NVIDIA_CHAT_MODEL and NVIDIA_VISION_MODEL:
    python backend/manage.py check_ai            # text tasks
    python backend/manage.py check_ai --photo meal.jpg
Nothing is saved. Tasks in AI_ROUTES go through Vercel first, as in the app; check_gateway asks Vercel alone.
"""
import json
import time
from django.core.management.base import BaseCommand, CommandError
from tracker.assist import client
from tracker.assist.verify import verify_foods
from tracker.services import APIError

SAMPLES = {
    'meal_text': 'Öğlen 1 kase mercimek çorbası, 2 dilim ekmek ve 1 bardak ayran.',
    'goal_plan': "85 kiloyum, 60 kg'a düşmek istiyorum ama kas kaybetmek istemiyorum.",
    'profile_fill': '28 yaşında kadınım, 1,65 boyunda 72 kiloyum, masa başı çalışıyorum. Yaza kadar fit olmak istiyorum.',
    'measurement_text': 'Bu sabah 82,4 kilo, bel 88 cm, yağ %24,5.',
    'coach_chat': 'Akşam ne yiyebilirim?',
}


class Command(BaseCommand):
    help = 'NVIDIA AI bağlantısını ve her görevin şemasını örnek isteklerle dener.'

    def add_arguments(self, parser):
        parser.add_argument('--photo', help='Öğün fotoğrafı (JPEG) ile fotoğraf analizini de dene.')

    def handle(self, *args, **options):
        if not client.ready('chat'):
            raise CommandError('NVIDIA_API_KEY veya NVIDIA_CHAT_MODEL tanımlı değil.')
        failed = 0
        for task, text in SAMPLES.items():
            failed += not self.attempt(task, text)
        if options['photo']:
            if not client.ready('vision'):
                raise CommandError('NVIDIA_VISION_MODEL tanımlı değil.')
            with open(options['photo'], 'rb') as f:
                image = f.read()
            failed += not self.attempt('meal_photo', [{'type': 'text', 'text': 'Bu fotoğraftaki öğünü değerlendir.'}, client.image_part(image)])
        if failed:
            raise CommandError(f'{failed} görev başarısız.')

    def attempt(self, task, content):
        started = time.monotonic()
        try:
            result, meta = client.run(task, content, context={'not': 'örnek bağlam'} if task == 'coach_chat' else None)
        except APIError as error:
            self.stdout.write(self.style.ERROR(f'✗ {task}: {error.message} ({error.code})'))
            return False
        seconds = time.monotonic() - started
        via = ' (Vercel)' if meta.get('provider') == 'vercel' else ''  # AI_ROUTES sends this task to Vercel first
        self.stdout.write(self.style.SUCCESS(f'✓ {task} · {meta["model"]}{via} · {meta["prompt_version"]} · {seconds:.1f} sn'
                                             + (' · şema onarıldı' if meta['repaired'] else '')))
        if task in ('meal_text', 'meal_photo') and isinstance(result, dict) and result.get('foods'):
            _, check = verify_foods(result['foods'])
            for record in check['items']:
                self.stdout.write(f'    {record["ai_values"]["name"]}: {record["decision"]} %{round(record["confidence"] * 100)}')
        else:
            self.stdout.write('    ' + (result if isinstance(result, str) else json.dumps(result, ensure_ascii=False))[:400])
        return True
