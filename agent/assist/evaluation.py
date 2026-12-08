"""Independently labelled regression cases: synthetic ones (agent.v1.json) and anonymous ones made of users'
corrected meal drafts (user_cases, corrections.v1.json). No auto-training.

A case marked `open` is an error not fixed yet: its failure is reported but fails nothing. evaluate_agent
--close-fixed removes the mark once it passes, and from then on it guards the fix like any other case."""
import json
import re
from pathlib import Path
from types import SimpleNamespace
from . import checks, client, registry
from ..services import APIError

DATASET = Path(__file__).parent / 'evals' / 'agent.v1.json'
CORRECTIONS = Path(__file__).parent / 'evals' / 'corrections.v1.json'


def validate(case):
    if not isinstance(case, dict) or case.get('task') not in ('profile', 'goal', 'coach', 'meal'):
        raise ValueError('task profile/goal/coach/meal olmalı.')
    if set(case) - {'id', 'task', 'input', 'raw', 'expected', 'absent', 'contains', 'forbidden', 'profile', 'context', 'actions',
                    'source', 'foods', 'without', 'once', 'open'}:
        raise ValueError('Vaka tanımında desteklenmeyen alan var; özel log verilerini kopyalama.')
    if not isinstance(case.get('open', False), bool):
        raise ValueError('open true/false olmalı.')
    if not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', str(case.get('id') or '')):
        raise ValueError('Vaka kimliği 1–80 harf/rakam/tire olmalı.')
    if not isinstance(case.get('input'), str) or not 1 <= len(case['input']) <= 2000:
        raise ValueError('Kullanıcı metni gerekli (en fazla 2000 karakter).')
    if case['task'] == 'meal':
        return validate_meal(case)
    if not isinstance(case.get('raw'), str if case['task'] == 'coach' else dict):
        raise ValueError('raw alanının türü görevle uyuşmuyor.')
    if not isinstance(case.get('expected', {}), dict):
        raise ValueError('expected nesne olmalı.')
    for key in ('absent', 'contains', 'forbidden'):
        if not isinstance(case.get(key, []), list) or any(not isinstance(v, str) for v in case.get(key, [])):
            raise ValueError(f'{key} metin listesi olmalı.')
    for key in ('context', 'profile'):
        if not isinstance(case.get(key, {}), dict):
            raise ValueError(f'{key} nesne olmalı.')
    if 'actions' in case and (not isinstance(case['actions'], list) or any(not isinstance(a, dict) for a in case['actions'])):
        raise ValueError('actions nesne listesi olmalı.')
    if not any(case.get(key) for key in ('expected', 'absent', 'contains', 'forbidden')):
        raise ValueError('En az bir beklenen alan veya metin kontrolü gerekli.')


def validate_meal(case):
    from .user_cases import SOURCES
    if case.get('source') not in SOURCES:
        raise ValueError('source ai/parser olmalı.')
    if not isinstance(case.get('raw'), list) or any(not isinstance(answer, str) for answer in case['raw']):
        raise ValueError('raw modelin yanıtlarının metin listesi olmalı.')
    foods = case.get('foods', [])
    if not isinstance(foods, list) or any(not isinstance(food, dict) or not isinstance(food.get('food_key'), str) for food in foods):
        raise ValueError('foods food_key içeren nesne listesi olmalı.')
    for food in foods:
        if set(food) - {'food_key', 'name', 'grams', 'quantity', 'unit'} or ('unit' in food) != ('quantity' in food) \
                or any(not isinstance(food.get(key, 0), (int, float)) for key in ('grams', 'quantity')):
            raise ValueError('foods satırı food_key, name ve miktar (grams; quantity ile unit) içerebilir.')
    for key in ('without', 'once'):
        if not isinstance(case.get(key, []), list) or any(not isinstance(value, str) for value in case.get(key, [])):
            raise ValueError(f'{key} metin listesi olmalı.')
    if not any(case.get(key) for key in ('foods', 'without', 'once')):
        raise ValueError('En az bir besin etiketi gerekli.')


def evaluate(case, *, live=False):
    task = case['task']
    if task == 'meal':
        from . import user_cases
        problems = user_cases.errors(user_cases.replay(case, live=live), case)
        return {'id': case['id'], 'task': task, 'raw_pass': not problems, 'final_pass': not problems,
                'raw_errors': problems, 'final_errors': problems, 'needs_review': False, 'caught': False,
                'false_alarm': False, 'verified': True}
    profile = SimpleNamespace(**case.get('profile', {}))
    context = case.get('context', {})
    raw = case['raw']
    if live:
        name = {'profile': 'profile_fill', 'goal': 'goal_plan', 'coach': 'coach_chat'}[task]
        raw, _ = client.run(name, case['input'], context=context if task == 'coach' else {'mevcut_profil': case.get('profile', {})})
    if task == 'profile':
        before = raw.get('profile', raw)
        record, final = checks.profile_record(case['input'], before, profile)
    elif task == 'goal':
        before = ({'goal': raw.get('goal'), 'weight': raw.get('current_weight'), 'target_weight': raw.get('target_weight'),
                   'change': raw.get('change_kg'), 'weeks': raw.get('weeks'), 'pace': raw.get('weekly_pace_kg')}
                  if live else raw)
        before = {key: value for key, value in before.items() if value is not None}
        record, final = checks.goal_record(case['input'], before, profile=profile)
    else:
        before = raw
        record, final = checks.coach_record(raw, context, actions=case.get('actions'))
    def errors(output):
        errors = []
        for key, expected in case.get('expected', {}).items():
            actual = output.get(key) if isinstance(output, dict) else None
            if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
                equal = abs(expected - actual) <= .05
            else:
                equal = actual == expected
            if not equal:
                errors.append(key)
        for key in case.get('absent', []):
            if isinstance(output, dict) and output.get(key) is not None:
                errors.append(key)
        for text in case.get('contains', []):
            if not isinstance(output, str) or text not in output:
                errors.append('contains:' + text)
        for text in case.get('forbidden', []):
            if isinstance(output, str) and text in output:
                errors.append('forbidden:' + text)
        return errors
    raw_errors, final_errors = errors(before), errors(final)
    needs_review = bool(record.get('needs_review'))
    return {'id': case['id'], 'task': task, 'raw_pass': not raw_errors, 'final_pass': not final_errors,
            'raw_errors': raw_errors, 'final_errors': final_errors, 'needs_review': needs_review,
            'caught': bool(raw_errors) and needs_review, 'false_alarm': not raw_errors and needs_review,
            'verified': bool(record.get('verified'))}


def run(cases, *, live=False, runs=1):
    # Exact phrase assertions are useful for deterministic guard replay, but would
    # misgrade a valid paraphrase from a live coach. Live scores only labelled fields.
    skipped = [case['id'] for case in cases if live and case['task'] == 'coach']
    eligible = [case for case in cases if case['id'] not in skipped]
    results, unrecorded = [], []
    for iteration in range(runs):
        for case in eligible:
            try:
                result = evaluate(case, live=live)
            except APIError as error:
                if error.code == 'no_recording':
                    # A real case whose model answers left with its AI log: only --live can run it.
                    unrecorded += [case['id']] if not iteration else []
                    continue
                result = {'id': case['id'], 'task': case['task'], 'raw_pass': None, 'final_pass': None,
                          'provider_error': error.code, 'caught': False, 'false_alarm': False, 'verified': False}
            results.append({**result, 'open': bool(case.get('open')), 'run': iteration + 1})
    answered = [row for row in results if not row.get('provider_error')]
    count = len(answered)
    # A meal replay has no guard to catch the model's error: it counts for pass rates, not detection.
    guarded = [row for row in answered if row['task'] != 'meal']
    errors = sum(not row['raw_pass'] for row in guarded)
    correct = len(guarded)-errors
    return {'version': 1, 'mode': 'live_model' if live else 'offline_guard_replay', 'dataset_size': len(cases), 'runs': runs,
            'skipped_phrase_cases': skipped, 'skipped_unrecorded_cases': unrecorded,
            'prompt_versions': {name: task.version for name, task in registry.TASKS.items()},
            'metrics': {'cases': len(results), 'answered': count, 'provider_errors': len(results)-count,
                        'raw_pass_rate': sum(row['raw_pass'] for row in answered)/count if count else None,
                        'delivered_pass_rate': sum(row['final_pass'] for row in answered)/count if count else None,
                        'detection_rate': sum(row['caught'] for row in guarded)/errors if errors else None,
                        'false_alarm_rate': sum(row['false_alarm'] for row in guarded)/correct if correct else None,
                        'coverage': sum(row['verified'] for row in answered)/count if count else None,
                        'open_cases': len({row['id'] for row in results if row['open']})},
            'results': results}


def load(path=DATASET):
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    cases = data['cases']
    if len({row['id'] for row in cases}) != len(cases):
        raise ValueError('Değerlendirme setinde kimlikler tekrarlanıyor.')
    for case in cases:
        validate(case)
    return cases
