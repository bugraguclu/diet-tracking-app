import json
from contextlib import contextmanager, nullcontext
from pathlib import Path
from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from tracker.assist import evaluation


@contextmanager
def scratch_database():
    """A throwaway, migrated database for the replays that write (user_cases.replay), so the configured one is
    neither needed nor touched. Inside the test runner the test database already is one."""
    original = connection.settings_dict['NAME']
    if original == connection.creation._get_test_db_name():
        yield
        return
    connection.creation.create_test_db(verbosity=0, autoclobber=True, serialize=False)
    try:
        yield
    finally:
        connection.creation.destroy_test_db(original, verbosity=0)


class Command(BaseCommand):
    help = ('Etiketli agent senaryolarını ve kullanıcı düzeltmelerinden gelen gerçek vakaları çevrimdışı '
            'veya --live ile gerçek modelde değerlendirir.')
    def add_arguments(self, parser):
        parser.add_argument('--dataset', action='append',
                            help='Tekrarlanabilir; verilmezse sentetik set ve gerçek vaka seti birlikte çalışır.')
        parser.add_argument('--live', action='store_true', help='Sağlayıcıya test istekleri gönderir.')
        parser.add_argument('--runs', type=int, default=1)
        parser.add_argument('--baseline', help='Önceki JSON sonucuna karşı vaka bazında gerilemeyi engeller.')
        parser.add_argument('--close-fixed', action='store_true',
                            help='Geçen açık vakaların open işaretini kaldırır; o vakalar bundan sonra gerilemeyi engeller.')
        parser.add_argument('--out')
    def handle(self, *args, **options):
        if not 1 <= options['runs'] <= 10:
            raise CommandError('--runs 1–10 olmalı.')
        if options['live']:
            from tracker.assist.client import ready
            if not ready('chat'):
                raise CommandError('--live için AI sağlayıcısı yapılandırılmalı.')
        paths = options['dataset'] or [str(evaluation.DATASET), str(evaluation.CORRECTIONS)]
        try:
            sets = {path: evaluation.load(path) for path in paths}
            cases = [case for rows in sets.values() for case in rows]
            if not cases:
                raise ValueError('Değerlendirme seti boş.')
            if len({case['id'] for case in cases}) != len(cases):
                raise ValueError('Setler arasında kimlikler tekrarlanıyor.')
            writes = any(case['task'] == 'meal' and case['source'] == 'ai' for case in cases)
            with scratch_database() if writes else nullcontext():
                result = evaluation.run(cases, live=options['live'], runs=options['runs'])
        except (ValueError, OSError, KeyError, TypeError) as error:
            raise CommandError(str(error)) from error
        result['regressions'] = []
        if options['baseline']:
            try:
                previous = json.loads(Path(options['baseline']).read_text(encoding='utf-8'))
                passed = {row['id'] for row in previous['results'] if row['final_pass']}
            except (ValueError, OSError, KeyError, TypeError) as error:
                raise CommandError(f'Baseline okunamadı: {error}') from error
            current = {row['id'] for row in result['results']}
            result['regressions'] = sorted((passed-current) | {row['id'] for row in result['results'] if row['id'] in passed and not row['final_pass']})
        # An open case is fixed only when every run of it passed.
        runs = {}
        for row in result['results']:
            runs.setdefault(row['id'], []).append(row)
        result['fixed'] = sorted(key for key, rows in runs.items() if rows[0]['open'] and all(row['final_pass'] for row in rows))
        if options['close_fixed'] and result['fixed']:
            for path in sets:
                data = json.loads(Path(path).read_text(encoding='utf-8'))
                closed = [case.pop('open') for case in data['cases'] if case['id'] in result['fixed'] and 'open' in case]
                if closed:
                    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        output = json.dumps(result, ensure_ascii=False, indent=2)
        if options['out']:
            Path(options['out']).write_text(output + '\n', encoding='utf-8')
        self.stdout.write(json.dumps(result['metrics'], ensure_ascii=False))
        if result['fixed']:
            self.stdout.write(('Kapatıldı' if options['close_fixed'] else 'Düzelen açık vakalar (--close-fixed ile kapat)')
                              + ': ' + ', '.join(result['fixed']))
        still_open = sorted({row['id'] for row in result['results'] if row['open'] and not row['final_pass']})
        if still_open:
            self.stdout.write(f'Açık vaka: {len(still_open)}')
        failed = [row['id'] for row in result['results'] if not row['final_pass'] and not row['open']]
        if failed or result['regressions']:
            raise CommandError('Başarısız/gerileyen senaryolar: ' + ', '.join(sorted(set(failed + result['regressions']))))
