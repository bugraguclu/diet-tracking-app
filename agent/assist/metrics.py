"""What one AI request cost and how it went, kept with its log row (AiLog.metrics) for the owner's review.

Never shown to users: the Django admin (superusers) and the `ai_performance` command read it.
Computed once when the row is saved, from the provider rounds, the tools the coach ran and
flags the agent raised during the turn (a shortcut taken, a reply rewritten).
"""
import re
from collections import defaultdict
from datetime import timedelta
from .style import normalized

BUSY = (408, 425, 429, 500, 502, 503, 504)
# "siz" forms: the pronoun, and the 2nd person plural endings of verbs and possessives
# (yaptınız, misiniz, öğününüz, bilgilerinizi). A heuristic: "yalnız", "deniz" and the like are left out.
FORMAL_WORD = re.compile(r'\b(?:siz|sizin|size|sizi|sizde|sizden|sizce|sizinle)\b|\b\w+n[iu]z(?:[iuae]|da|de|dan|den|la|le|[iu]n)?\b')
NOT_FORMAL = {'yalniz', 'deniz', 'denize', 'denizi', 'denizde', 'denizden', 'boynuz', 'sonuz', 'beniz', 'oniz'}


def formal_address(text):
    """Whether a reply speaks to the user as "siz"."""
    clean = normalized(text or '')
    return any(match.group(0) not in NOT_FORMAL for match in FORMAL_WORD.finditer(clean))


def shingles(text):
    words = re.findall(r'\w+', normalized(text or ''))
    return {tuple(words[i:i + 3]) for i in range(len(words) - 2)}


def copied_error(reply, errors):
    """The tool error note a reply repeats nearly word for word, or '': half of the note's three-word runs,
    or four of them (a six-word stretch), are in the reply."""
    said = shingles(reply)
    for error in errors:
        runs = shingles(error)
        shared = len(runs & said)
        if len(runs) >= 3 and (shared * 2 >= len(runs) or shared >= 4):
            return error
    return ''


def summary(feature, state, result=None, error=None):
    rounds = state.get('rounds') or []
    tools = state.get('tools') or []

    def total(key):
        values = [r['usage'][key] for r in rounds if isinstance(r.get('usage'), dict) and isinstance(r['usage'].get(key), int)]
        return sum(values) if values else None
    first = next((r['first_ms'] for r in rounds if isinstance(r.get('first_ms'), int)), None)
    row = {
        'rounds': len(rounds),
        'retries': sum(r.get('retries') or 0 for r in rounds),
        'busy_rounds': sum(r.get('http_status') in BUSY for r in rounds),
        'allowance_wait_s': sum(r.get('allowance_wait') or 0 for r in rounds),
        'model_ms': sum(r.get('ms') or 0 for r in rounds),
        'first_text_ms': first,
        'prompt_tokens': total('prompt'), 'completion_tokens': total('completion'), 'cached_tokens': total('cached'),
        'usage_rounds': sum(isinstance(r.get('usage'), dict) for r in rounds),
        'tools': [{key: event.get(key) for key in ('tool', 'ok', 'error_code', 'error', 'ms') if event.get(key) not in (None, '')}
                  for event in tools],
        'tool_ms': sum(event.get('ms') or 0 for event in tools),
        'tool_refused': sum(not event.get('ok') for event in tools),
        **(state.get('flags') or {}),
    }
    reply = result.get('reply') if isinstance(result, dict) else None
    if feature == 'coach' and isinstance(reply, str):
        row['formal_address'] = formal_address(reply)
    if error is not None:
        row['error_code'] = getattr(error, 'code', '') or 'exception'
    return {key: value for key, value in row.items() if value not in (None, [], {})}


# ---------- Weekly review (ai_performance command, report sheet) ----------

def percentile(values, share):
    values = sorted(values)
    if not values:
        return None
    return values[min(len(values) - 1, int(round(share * (len(values) - 1))))]


def weekly(logs):
    """One row per (week, feature): how many requests answered, how fast, what they cost and what went wrong."""
    groups = defaultdict(list)
    for log in logs:
        day = log.created_at.date()
        groups[(day - timedelta(days=day.weekday()), log.feature)].append(log)
    rows = []
    for (week, feature), items in sorted(groups.items()):
        ok = [log for log in items if log.status == 'ok']
        metrics = [log.metrics or {} for log in items]
        measured = [m for m in metrics if m]
        coach = [m for log, m in zip(items, metrics) if log.status == 'ok' and 'formal_address' in m]
        tools = [event for m in measured for event in m.get('tools', [])]
        errors = defaultdict(int)
        for log in items:
            if log.status != 'ok':
                errors[log.error_code or 'exception'] += 1
        prompt = [m['prompt_tokens'] for m in measured if m.get('prompt_tokens') and m.get('usage_rounds') == m.get('rounds')]
        rows.append({
            'week': str(week), 'feature': feature, 'requests': len(items), 'ok': len(ok),
            'success_rate': round(len(ok) / len(items), 3),
            'errors': dict(sorted(errors.items(), key=lambda item: -item[1])),
            'p50_ms': percentile([log.duration_ms for log in ok], .5), 'p90_ms': percentile([log.duration_ms for log in ok], .9),
            'calls_per_request': round(sum(m.get('rounds', 0) for m in measured) / len(measured), 2) if measured else None,
            'busy_rounds': sum(m.get('busy_rounds', 0) for m in measured),
            'tool_calls': len(tools), 'tool_refused': sum(not event.get('ok') for event in tools),
            'tool_ms_p50': percentile([m['tool_ms'] for m in measured if m.get('tool_ms')], .5),
            'prompt_tokens_per_request': round(sum(prompt) / len(prompt)) if prompt else None,
            'cached_share': (round(sum(m.get('cached_tokens') or 0 for m in measured) / sum(m['prompt_tokens'] for m in measured if m.get('prompt_tokens')), 3)
                             if any(m.get('prompt_tokens') for m in measured) else None),
            'formal_address': sum(m['formal_address'] for m in coach), 'formal_checked': len(coach),
            'copied_tool_error': sum(bool(m.get('tool_error_copied')) for m in measured),
            'rewritten': sum(bool(m.get('rewritten')) for m in measured),
            'shortcuts': sum(bool(m.get('shortcut')) for m in measured),
        })
    return rows
