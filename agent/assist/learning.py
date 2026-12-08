"""What the user's confirmations teach. An AI meal draft is kept as an EntryTrace and linked to the
meal the user saved from it; comparing the two says, for each suggested food, whether the user kept
it, corrected its amount or values, chose another kind from its choices, or left it out.

The AI report counts those outcomes per prompt version (how often users had to correct the model).
The kinds of a generic dish the user chooses again and again go to the coach (context.for_meal) and
come first among the choices. Amounts the user corrected need nothing here: they are in the saved
meals, which food_history.summary reads for the amount the user usually has.
"""
from collections import Counter, defaultdict
from datetime import timedelta
from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone
from ..food_catalog import normalized
from ..models import EntryTrace, FoodHistoryState

CLOSE = .05             # grams and kcal within 5 % of the suggestion count as kept
CHOICE_DAYS = 120
CHOICE_TRACES = 300     # the latest confirmed drafts read for the user's choices
CHOSEN_AGAIN = 2        # a kind chosen this often is the user's usual choice
OPTION_KEYS = ('query', 'match', 'food', 'catalog', 'warning', 'suggestions')
OUTCOMES = ('kept', 'corrected', 'chosen', 'removed')


def identity(food):
    return food.get('food_key') or normalized(food.get('name') or '')


def confirmed(trace):
    """The meal as the user saved it from this draft, before any later edit of the meal."""
    first = (trace.corrections or [None])[0]
    if first:
        return (first.get('after') if first.get('operation') == 'confirmation' else first.get('before')) or {}
    return trace.final or {}


def close(value, suggested):
    try:
        return abs(float(value) - float(suggested)) <= CLOSE * max(abs(float(suggested)), 1)
    except (TypeError, ValueError):
        return False


def outcomes(trace):
    """[(outcome, chosen food or None)] for each food the draft suggested; the chosen food is given
    only where the user had kinds to choose from (a generic dish)."""
    saved = {}
    for food in confirmed(trace).get('foods') or []:
        saved.setdefault(identity(food), food)
    initial = trace.initial or {}
    rows = initial.get('items') or [{'food': food} for food in initial.get('foods') or []]
    result = []
    for row in rows:
        main = row.get('food')
        if row.get('status', 'matched') != 'matched' or not main:
            continue
        found = saved.get(identity(main))
        if found is not None:
            kept = close(found.get('grams'), main.get('grams')) and close(found.get('calories'), main.get('calories'))
            result.append(('kept' if kept else 'corrected', main if row.get('alternatives') else None))
            continue
        chosen = next((option['food'] for option in row.get('alternatives') or [] if identity(option['food']) in saved), None)
        result.append(('chosen', chosen) if chosen else ('removed', None))
    return result


# The confirmed drafts a user reviewed: the model's ("Koçun ile ekle" text, photo) and the parser's that
# "Koçun ile ekle" showed. The coach's log_meal drafts are left out: the coach saves them itself, the user
# picks no kind and corrects nothing before saving, so every row would read as kept.
REVIEWED_DRAFTS = Q(method__in=['ai_text', 'photo']) | Q(method='reference', initial__requested='ai')
MEAL_TEXT_DRAFTS = Q(method='ai_text') | Q(method='reference', initial__requested='ai')


def draft_source(trace):
    """'ai_text', 'photo' or 'parser' ("Koçun ile ekle" read by the parser); None for other traces."""
    if trace.method in ('ai_text', 'photo'):
        return trace.method
    if trace.method == 'reference' and (trace.initial or {}).get('requested') == 'ai':
        return 'parser'
    return None


def correction_rates(traces):
    """{(prompt or parser version, source): {'drafts', 'rows', 'kept', 'corrected', 'chosen', 'removed', 'rate'}}
    for confirmed drafts (draft_source). `rate` is the share of suggested foods the user corrected or left out;
    choosing another kind of a generic dish is what choices are for, not a correction."""
    table = defaultdict(lambda: {'drafts': 0, 'rows': 0, **{outcome: 0 for outcome in OUTCOMES}})
    for trace in traces:
        source = draft_source(trace)
        found = outcomes(trace) if source else None
        if not found:
            continue
        versions = trace.versions or {}
        row = table[((versions.get('parser') if source == 'parser' else versions.get('prompt')) or 'bilinmiyor', source)]
        row['drafts'] += 1
        for outcome, _ in found:
            row['rows'] += 1
            row[outcome] += 1
    for row in table.values():
        row['rate'] = round((row['corrected'] + row['removed']) / row['rows'], 3) if row['rows'] else None
    return dict(table)


def choices(user):
    """{food identity: {'name', 'times'}}: the kinds of generic dishes the user chose from the coach's
    choices in the last 120 days, in the model's drafts and in the parser's that "Koçun ile ekle" showed
    (tasks.meal_from_text). Keyed by the food history revision, so a saved meal refreshes it."""
    state, _ = FoodHistoryState.objects.get_or_create(user=user)
    key = f'food-choices:{user.pk}:{state.revision}:{timezone.localdate()}'
    data = cache.get(key)
    if data is not None:
        return data
    since = timezone.now() - timedelta(days=CHOICE_DAYS)
    traces = (EntryTrace.objects.filter(MEAL_TEXT_DRAFTS, user=user, meal__isnull=False, created_at__gte=since)
              .only('initial', 'final', 'corrections').order_by('-created_at')[:CHOICE_TRACES])
    picks, names = Counter(), {}
    for trace in traces:
        for outcome, food in outcomes(trace):
            if food is not None and outcome != 'removed':
                picks[identity(food)] += 1
                names.setdefault(identity(food), food.get('name'))
    data = {food: {'name': names[food], 'times': times} for food, times in picks.items()}
    cache.set(key, data, 300)
    return data


def usual_choices(picks):
    """The kinds chosen at least twice, most chosen first, for the coach's context."""
    return [{'name': row['name'], 'times': row['times']}
            for row in sorted(picks.values(), key=lambda row: -row['times']) if row['times'] >= CHOSEN_AGAIN][:10]


def usual_choice_first(row, picks):
    """Moves the kind the user chooses most often (twice or more) to the front of a dish's choices;
    the rest keep their order."""
    options = [row, *row['alternatives']]
    times = [picks.get(identity(option['food']), {}).get('times', 0) for option in options]
    best = max(range(len(options)), key=lambda index: (times[index], -index))
    if best == 0 or times[best] < CHOSEN_AGAIN:
        return
    chosen = options[best]
    previous = {key: row[key] for key in ('status', 'text', *OPTION_KEYS) if key in row}
    for key in OPTION_KEYS:
        if key in chosen:
            row[key] = chosen[key]
        else:
            row.pop(key, None)
    row['alternatives'] = [previous, *(option for index, option in enumerate(options[1:], 1) if index != best)]
