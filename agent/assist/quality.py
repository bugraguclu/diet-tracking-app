"""Replay retained evidence, separating raw model errors from delivered errors.

Rule verdicts measure observable consistency, not the truth of every sentence.
Human-confirmed reports stay separate; uncheckable answers never count as correct.
"""
from collections import Counter, defaultdict
from types import SimpleNamespace
from . import checks, report


def verdict(record):
    known = [c for c in record.get('checks', []) if c.get('score') is not None]
    if any(c['level'] == 'fail' for c in known):
        return report.WRONG
    if any(c['level'] == 'warn' for c in known):
        return report.PARTLY
    return report.RIGHT if known else report.UNKNOWN


def delivered_verdict(log):
    """Only the retained snapshot is read; never today's mutable user/profile records."""
    result = log.result if isinstance(log.result, dict) else {}
    if log.status != 'ok' or not result:
        return report.NO_ANSWER if log.status == 'error' else report.UNKNOWN
    context = log.context or {}
    initial = log.input_context or context
    if log.feature == 'coach':
        return verdict(checks.coach_record(result.get('reply', ''), context, actions=context.get('turn_actions'))[0])
    profile_data = initial.get('mevcut_profil') or {}
    profile = SimpleNamespace(**profile_data)
    if log.feature == 'profile':
        record, _ = checks.profile_record(log.input_text, result.get('profile') or {}, profile)
        blocked = {f['field'] for f in record['fallbacks'] if f['source'] == 'limit' and f['used'] is None
                   and (result.get('profile') or {}).get(f['field']) is None}
        record['checks'] = [c for c in record['checks'] if c['key'] not in blocked]
        plan = result.get('plan') or {}
        if plan:
            actual = {**(plan.get('intent') or {}), **{key: plan[key] for key in ('weight', 'target_weight', 'goal') if plan.get(key) is not None}}
            evidence = plan.get('weight_evidence') or {}
            record['checks'].extend(checks.goal_record(log.input_text, actual, profile=profile,
                latest_weight=evidence.get('value') if evidence.get('source') == 'measurement' else None)[0]['checks'])
        record['checks'].extend(checks.summary_record(result.get('summary') or '', log.input_text,
            plan or {'weight': (result.get('profile') or {}).get('weight'), 'target_weight': (result.get('profile') or {}).get('target_weight'), 'goals': {}}))
        return verdict(record)
    if log.feature == 'goal':
        plan = result.get('plan') or {}
        intent = {**(result.get('intent') or plan.get('intent') or {}), **{key: plan[key] for key in ('weight', 'target_weight', 'goal') if plan.get(key) is not None}}
        evidence = plan.get('weight_evidence') or {}
        record, _ = checks.goal_record(log.input_text, intent, profile=profile, protein=result.get('protein_per_kg'),
            latest_weight=evidence.get('value') if evidence.get('source') == 'measurement' else None)
        record['checks'].extend(checks.summary_record(result.get('summary') or '', log.input_text, plan) if plan else [])
        return verdict(record)
    if log.feature in ('meal_text', 'meal_photo'):
        compared, unknown = [], False
        for food in result.get('foods') or []:
            reference = food.get('ai_check') or {}
            candidate = (reference.get('candidate') or {}).get('values')
            if not candidate or not reference.get('ai_values', {}).get('grams'):
                unknown = True
                continue
            factor = food['grams'] / reference['ai_values']['grams']
            expected = candidate['calories'] * factor
            compared.append(abs(food['calories'] - expected) / max(expected, 40))
        if not compared:
            return report.UNKNOWN
        if any(error > .25 for error in compared):
            return report.WRONG
        if unknown or any(error > .10 for error in compared):
            return report.PARTLY
        return report.RIGHT
    # A measurement photo cannot be independently checked after recognition.
    return report.UNKNOWN


def describe(log):
    raw = report.judge(log)[0]
    final = delivered_verdict(log)
    record = report.confidence_of(log) or {}
    feedback = list(log.feedback.all())
    events = (log.context or {}).get('tool_events') or []
    return {'raw_verdict': raw, 'delivered_verdict': final,
            'tool_rejections': sum(e.get('error_code') in ('tool_unknown', 'tool_schema', 'tool_refused', 'tool_validation') or bool(e.get('rejected_fields')) for e in events),
            'tool_failures': sum(not e.get('ok') for e in events),
            'caught_error': raw == report.WRONG and bool(record.get('needs_review') or record.get('fallbacks')),
            'corrected_error': raw == report.WRONG and final == report.RIGHT,
            'delivered_error': final == report.WRONG,
            'unverified': final == report.UNKNOWN,
            'false_alarm': raw == report.RIGHT and bool(record.get('needs_review')),
            'reported': bool(feedback), 'confirmed': any(f.status == 'confirmed' for f in feedback),
            'pending_reports': sum(f.status == 'new' for f in feedback)}


def aggregate(logs):
    groups = defaultdict(Counter)
    for log in logs:
        rounds = log.calls or [{}]
        key = (log.feature, rounds[-1].get('model', ''), rounds[-1].get('prompt_version', ''))
        row = describe(log)
        counts = groups[key]
        counts['requests'] += 1
        counts['raw_errors'] += row['raw_verdict'] == report.WRONG
        counts['delivered_checked'] += row['delivered_verdict'] in (report.RIGHT, report.PARTLY, report.WRONG)
        counts['no_answer'] += row['delivered_verdict'] == report.NO_ANSWER
        counts['tool_rejections'] += row['tool_rejections']
        counts['tool_failures'] += row['tool_failures']
        for field in ('caught_error', 'corrected_error', 'delivered_error', 'unverified', 'false_alarm', 'reported', 'confirmed', 'pending_reports'):
            counts[field] += row[field]
    output = []
    for (feature, model, prompt), counts in sorted(groups.items()):
        output.append({'feature': feature, 'model': model, 'prompt_version': prompt, **dict(counts),
                       'delivered_error_rate': round(counts['delivered_error'] / counts['delivered_checked'], 4) if counts['delivered_checked'] else None,
                       'detection_rate': round(counts['caught_error'] / counts['raw_errors'], 4) if counts['raw_errors'] else None,
                       'coverage': round(counts['delivered_checked'] / counts['requests'], 4)})
    return output
