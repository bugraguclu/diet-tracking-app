"""Real errors into the regression set: users' corrected meal drafts (assist/user_cases, anonymous by
construction) and reports a reviewer confirmed with a hand-anonymized case. Never copies raw user logs.

A case, once in the set, stays as it is; a new one comes in `open` until evaluate_agent --close-fixed
finds it passing. On the server: --out /tmp/vakalar.json; in the repository: --from that file."""
import json
from pathlib import Path
from django.core.management.base import BaseCommand, CommandError
from tracker.assist import evaluation, user_cases


class Command(BaseCommand):
    help = 'Kullanıcı düzeltmelerini ve doğrulanan bildirimleri anonim regresyon vakası olarak değerlendirme setine ekler.'
    def add_arguments(self, parser):
        parser.add_argument('--out', default=str(evaluation.CORRECTIONS),
                            help='Eklenecek set; varsa vakaları korunur, yalnız yeni kimlikler eklenir.')
        parser.add_argument('--from', dest='sources', action='append',
                            help='Veritabanı yerine başka bir dışa aktarımdan oku (tekrarlanabilir).')
        parser.add_argument('--words', action='store_true', help='Metni dışarıda bırakan kelimeleri sayılarıyla yazar.')
    def handle(self, *args, **options):
        out = Path(options['out'])
        try:
            data = json.loads(out.read_text(encoding='utf-8')) if out.exists() else {'version': 1, 'cases': []}
            for case in data['cases']:
                evaluation.validate(case)
        except (ValueError, KeyError, TypeError) as error:
            raise CommandError(f'{out} okunamadı: {error}') from error
        if options['sources']:
            found, withheld, unknown, pending = [], {}, {}, []
            for path in options['sources']:
                try:
                    found += [('dosya', case) for case in evaluation.load(path)]
                except (ValueError, OSError, KeyError, TypeError) as error:
                    raise CommandError(f'{path} okunamadı: {error}') from error
        else:
            found, withheld, unknown, pending = self.from_database()
        have = {case['id'] for case in data['cases']}
        added = {}
        for origin, case in found:
            try:
                evaluation.validate(case)
            except (ValueError, KeyError, TypeError) as error:
                raise CommandError(f'{case.get("id")}: {error}') from error
            if case['id'] not in have:
                have.add(case['id'])
                data['cases'].append({**case, 'open': case.get('open', True)})
                added[origin] = added.get(origin, 0) + 1
        out.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        total = sum(added.values())
        detail = ', '.join(f'{origin} {count}' for origin, count in added.items())
        self.stdout.write(f'{total} yeni vaka eklendi' + (f' ({detail})' if detail else '') + f'; sette {len(data["cases"])} vaka var.')
        if withheld:
            self.stdout.write('Dışarıda kalan taslaklar: ' + ', '.join(
                f'{user_cases.REASONS[reason]} {count}' for reason, count in sorted(withheld.items(), key=lambda row: -row[1])))
        if pending:
            self.stdout.write(f'Vaka bekleyen doğrulanmış bildirim: {len(pending)} — '
                              + ', '.join(f'/admin/tracker/aifeedback/{pk}/' for pk in pending))
        if options['words'] and unknown:
            self.stdout.write('Tanınmayan kelimeler: ' + ', '.join(
                f'{word} ({count})' for word, count in sorted(unknown.items(), key=lambda row: (-row[1], row[0]))))

    def from_database(self):
        from tracker.models import AiFeedback
        cases, withheld, unknown, covered = user_cases.collect()
        found = [('öğün düzeltmesi', case) for case in cases]
        pending = []
        for feedback in AiFeedback.objects.filter(status='confirmed').select_related('log').order_by('created_at'):
            if feedback.regression_case:
                found.append(('doğrulanmış bildirim', feedback.regression_case))
            elif (feedback.log.result or {}).get('trace_id') not in covered:
                pending.append(str(feedback.pk))  # needs a case written by hand in admin
        return found, withheld, unknown, pending
