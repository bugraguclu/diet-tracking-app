"""Real errors as permanent regression cases (export_agent_cases, evaluate_agent).

A meal saved from a text draft is the label for what the text says, as far as the two agree:
- a catalog food the meal has and the text names (one of its catalog names) must be in the draft;
- with the amount the text gives it, when the meal has that amount too ("2 dilim ekmek" saved as 2 dilim).
  An amount the text leaves out, or one the meal no longer has, is the user's portion, not a reading;
- a food the draft suggested, the meal does not have and the text does not name must not be in the draft;
- a food the draft had more than once, which the text names once and the meal has once, must be in it once.
A food the user added that the text does not name, their own foods and a kind chosen from the draft's
choices say nothing about the reading. Only a draft that broke one of these labels becomes a case: the
user corrected an error, not a preference. The meal is read as it is now, so a later edit of a meal the
coach saved counts as well.

Anonymous by construction: a case holds the text, the model's answers stripped to food rows, catalog keys
and amounts; no user, date, id, note or report text. A text, or a food name in an answer, with a word that
is not a catalog name, unit, number or in case_words.txt stays out, so a name, place, phone number or
address cannot reach the set. Photos, demo visitors and drafts a reviewer dismissed stay out.
"""
import hashlib
import json
import re
import uuid
from collections import Counter
from contextlib import nullcontext
from functools import lru_cache
from pathlib import Path
from unittest import mock
from ..food_catalog import alias_index, catalog, normalized
from ..quick_entry import BRANDS, LEADING, NUMBER_WORDS, TRAILING, UNIT_WORDS, amount, split_parts
from ..services import APIError
from . import learning
from .context import named_in, word_forms

WORDS = Path(__file__).parent / 'evals' / 'case_words.txt'
SOURCES = ('ai', 'parser')  # "Koçun ile ekle" and the coach's log_meal (tasks.meal_from_text); "Metinle hesapla"
LONG_NUMBER = re.compile(r'\d{5,}')  # a phone, card or order number; grams and kcal have at most four digits
METRIC = {'g': 1, 'kg': 1000, 'ml': 1, 'l': 1000, 'cl': 10}
ANSWER_FOOD = ('name', 'match_name', 'grams', 'amount_text', 'calories', 'protein', 'carbs', 'fat', 'fiber',
               'cooking_state', 'cooking_method', 'protein_origin', 'quality', 'confidence')
ANSWER_OPTION = ('name', 'match_name', 'grams', 'amount_text')
WORDED = ('name', 'match_name', 'amount_text', 'cooking_method')
REASONS = {'no_correction': 'düzeltme yok', 'words': 'tanınmayan kelime', 'photo': 'fotoğraf', 'no_text': 'metin yok',
           'dismissed': 'bildirim reddedildi', 'conflict': 'çelişen etiket', 'demo': 'demo hesabı'}


@lru_cache(maxsize=1)
def vocabulary():
    words = set()
    for food in catalog().values():
        for term in (*food['search_terms'], normalized(food['name'])):
            words.update(re.findall(r'[a-z]+', term))
    for phrase in (*UNIT_WORDS, *NUMBER_WORDS, *BRANDS):
        words.update(phrase.split())
    for line in WORDS.read_text(encoding='utf-8').splitlines():
        if not line.startswith('#'):
            words.update(re.findall(r'[a-z]+', normalized(line)))
    return frozenset(words)


# Endings that make a word of another ("buğdaylı", "şekersiz", "büyüklük"): the word is known when its root is.
DERIVED = ('li', 'lu', 'siz', 'suz', 'lik', 'luk')


def forms(word):
    found = word_forms(word)
    return found | {form for found_form in found for ending in DERIVED
                    if found_form.endswith(ending) and len(found_form) - len(ending) >= 3
                    for form in word_forms(found_form[:-len(ending)])}


def unknown_words(text):
    """The words of a text that may not leave the database, with their endings ("Ahmet'le" → "ahmet")."""
    folded = re.sub(r"['’]\w+", '', normalized(text))  # the ending after a name's apostrophe is the name's
    words = vocabulary()
    unknown = set(LONG_NUMBER.findall(folded))
    for word in re.findall(r'[^\W\d_]+', folded):
        if not re.fullmatch(r'[a-z]+', word) or not forms(word) & words:
            unknown.add(word)
    return sorted(unknown)


def note(text):
    words = re.findall(r'[a-z]+', normalized(text))
    return words, [word_forms(word) for word in words]


def catalog_key(food):
    """The catalog food a draft or saved food is: its own key, the record the AI check matched it to (a model's
    row keeps the model's values and no key), or the record its name is; None for the user's own foods and the rest."""
    check = food.get('ai_check') or {}
    key = food.get('food_key') or ((check.get('candidate') or {}).get('key') if check.get('decision') in ('ai_checked', 'database') else None)
    key = key or alias_index().get(normalized(food.get('name') or ''))
    return key if key in catalog() else None


def identity(food):
    return catalog_key(food) or normalized(food.get('name') or '')


def names(food):
    record = catalog().get(catalog_key(food))
    return record['search_terms'] if record else [normalized(food.get('name') or '')]


def named(notes, terms):
    """The index of the first text part that names one of these food names, or None."""
    return next((index for index, part in enumerate(notes) if any(term and named_in(part, term) for term in terms)), None)


def stated(part):
    """(quantity, unit key) the text gives a food, unit None for a count ("2 yumurta"); None without an amount."""
    folded = normalized(part)
    match = LEADING.match(folded)
    if not match['quantity']:
        match = TRAILING.match(folded)
    if not match or not match['quantity']:
        return None
    try:
        quantity = amount(match['quantity'])
    except (ValueError, KeyError, ZeroDivisionError):
        return None
    return quantity, UNIT_WORDS.get(re.sub(r'\s+', ' ', match['unit'])) if match['unit'] else None


def amount_label(food, said):
    """The saved food's amount when it is the amount the text gives it, else None."""
    quantity, unit = said
    if unit in METRIC:
        grams = quantity * METRIC[unit]
        return {'grams': round(grams, 1)} if learning.close(food.get('grams'), grams) else None
    if unit not in (None, food.get('unit')) or not learning.close(food.get('quantity'), quantity):
        return None
    label = {'quantity': food['quantity'], 'unit': food['unit']}
    return {**label, 'grams': food['grams']} if isinstance(food.get('grams'), (int, float)) else label


def draft_foods(initial):
    rows = initial.get('items') or [{'food': food} for food in initial.get('foods') or []]
    return [row for row in rows if row.get('status', 'matched') == 'matched' and row.get('food')]


def marks(food):
    """What a food is known by on both sides: a saved model row has lost the AI check, so its catalog food
    is known by name only, and a draft row and the meal saved from it meet on either."""
    return {identity(food), normalized(food.get('name') or '')}


def labels(trace):
    """{'foods', 'without', 'once'}: what the saved meal and the text agree the draft had to read (module docstring)."""
    text = (trace.initial or {}).get('description') or ''
    parts = split_parts(text)
    notes = [note(part) for part in parts]
    saved = (trace.final or {}).get('foods') or []
    drafted = [row['food'] for row in draft_foods(trace.initial or {})]
    checked = {normalized(food.get('name') or ''): catalog_key(food) for food in drafted if catalog_key(food)}
    foods, seen = [], set()
    for food in saved:
        key = catalog_key(food) or checked.get(normalized(food.get('name') or ''))
        record = catalog().get(key)
        index = named(notes, record['search_terms']) if record and key not in seen else None
        if index is None:
            continue  # the user's own food, one they typed by hand, or one the text does not name
        seen.add(key)
        said = stated(parts[index])
        foods.append({'food_key': key, 'name': record['name'], **((amount_label(food, said) or {}) if said else {})})
    kept = set().union(*(marks(food) for food in saved))
    without, once = set(), set()
    for row in draft_foods(trace.initial or {}):
        options = [row['food'], *(option['food'] for option in row.get('alternatives') or [])]
        if not any(marks(option) & kept for option in options) and named(notes, names(row['food'])) is None:
            without.add(identity(row['food']))
    for key, times in Counter(identity(food) for food in drafted).items():
        known = set().union(*(marks(food) for food in drafted if identity(food) == key))
        first = next(food for food in drafted if identity(food) == key)
        if times > 1 and sum(bool(marks(food) & known) for food in saved) == 1 \
                and sum(any(named_in(part, term) for term in names(first) if term) for part in notes) == 1:
            once.add(key)
    def said(keys):  # a model's name for a food the catalog does not have, only in plain words
        return sorted(key for key in keys if key in catalog() or not unknown_words(key))
    return {'foods': foods, 'without': said(without), 'once': said(once)}


def errors(foods, case):
    """What a draft's foods get wrong against a case's labels."""
    found = {}
    for food in foods:
        found.setdefault(identity(food), food)
        found.setdefault(normalized(food.get('name') or ''), food)
    problems = []
    for label in case.get('foods', []):
        food = found.get(label['food_key'])
        if food is None:
            problems.append('food:' + label['food_key'])
        elif 'grams' in label or 'unit' in label:
            measured = 'unit' in label and food.get('unit') == label['unit'] and learning.close(food.get('quantity'), label['quantity'])
            if not measured and not learning.close(food.get('grams'), label.get('grams')):
                problems.append('amount:' + label['food_key'])
    problems += ['without:' + key for key in case.get('without', []) if key in found]
    problems += ['once:' + key for key in case.get('once', [])
                 if sum(key in (identity(food), normalized(food.get('name') or '')) for food in foods) > 1]
    return problems


def source(trace):
    """'ai' for a draft of tasks.meal_from_text, 'parser' for "Metinle hesapla", None for the rest."""
    initial = trace.initial or {}
    if trace.method == 'ai_text':
        return 'ai' if '_ai' in initial else None  # without '_ai': the retired AI estimate (views.describe_meal)
    if trace.method == 'reference':
        return 'parser' if 'requested' not in initial else 'ai'
    return None


def stripped(answer):
    """A model answer with its food rows only: no title, notes, questions, assumptions or day."""
    foods = []
    for food in answer.get('foods') or []:
        if not isinstance(food, dict):
            continue
        row = {key: food[key] for key in ANSWER_FOOD if key in food}
        options = [{key: option[key] for key in ANSWER_OPTION if key in option}
                   for option in food.get('alternatives') or [] if isinstance(option, dict)]
        foods.append({**row, 'alternatives': options} if options else row)
    return {'status': answer.get('status'), 'title': '', 'foods': foods}


def recorded_answers(trace):
    """The model's answers to this draft's request, stripped; [] when its AI log is gone (the case then runs
    with --live only), None when a food name in them has a word that may not leave the database."""
    from ..models import AiLog
    from .client import parse_json
    log = AiLog.objects.filter(user_id=trace.user_id, feature='meal_text', result__trace_id=str(trace.pk)).only('calls').first()
    answers = []
    for call in (log.calls if log else None) or []:
        if call.get('task') != 'meal_text' or not call.get('raw'):
            continue
        try:
            answer = stripped(parse_json(call['raw']))
        except ValueError:
            continue  # an answer the schema repair replaced; the next one is the repaired answer
        texts = [str(row.get(key) or '') for food in answer['foods'] for row in (food, *food.get('alternatives', ())) for key in WORDED]
        if any(unknown_words(text) for text in texts):
            return None
        answers.append(json.dumps(answer, ensure_ascii=False))
    return answers


def case_id(kind, text):
    return f'meal-{kind}-' + hashlib.sha256(f'{kind}:{normalized(text)}'.encode()).hexdigest()[:12]


def meal_case(trace, unknown=None):
    """(case, None), or (None, reason) for a draft that stays out. `unknown` (a Counter) receives the words
    that kept a text out."""
    kind = source(trace)
    if kind is None:
        return None, 'photo' if trace.method == 'photo' else 'no_text'
    text = ((trace.initial or {}).get('description') or '').strip()
    if not text or len(text) > 2000:
        return None, 'no_text'
    words = unknown_words(text)
    if words:
        if unknown is not None:
            unknown.update(words)
        return None, 'words'
    label = labels(trace)
    if not errors([row['food'] for row in draft_foods(trace.initial or {})], label):
        return None, 'no_correction'
    answers = recorded_answers(trace) if kind == 'ai' else []
    if answers is None:
        return None, 'words'
    case = {'id': case_id(kind, text), 'task': 'meal', 'source': kind, 'input': text, 'raw': answers}
    return {**case, **{key: value for key, value in label.items() if value}}, None


def collect():
    """(cases, withheld, unknown, traces): one case per text from every saved draft the user corrected, why the
    others stayed out and the words that kept texts out (Counters), and the ids of the traces the cases stand for."""
    from ..models import AiFeedback, EntryTrace
    reviews = {}
    for status, result in AiFeedback.objects.filter(log__feature='meal_text').values_list('status', 'log__result'):
        trace = (result or {}).get('trace_id')
        if trace and reviews.get(trace) != 'confirmed':
            reviews[trace] = status
    withheld, unknown, found, traces = Counter(), Counter(), {}, {}
    rows = EntryTrace.objects.filter(meal__isnull=False).select_related('user').only(
        'id', 'user_id', 'user__username', 'method', 'initial', 'final').order_by('created_at', 'id')
    for trace in rows.iterator(chunk_size=200):
        if trace.user.username.startswith('demo-'):
            withheld['demo'] += 1
            continue
        if reviews.get(str(trace.pk)) == 'dismissed':
            withheld['dismissed'] += 1
            continue
        case, reason = meal_case(trace, unknown)
        if case is None:
            withheld[reason] += 1
            continue
        same = found.get(case['id'])
        traces.setdefault(case['id'], []).append(str(trace.pk))
        if same is None:
            found[case['id']] = case
        elif same == 'conflict':
            withheld['conflict'] += 1
        elif {**same, 'raw': []} != {**case, 'raw': []}:
            withheld['conflict'] += len(traces[case['id']])  # saved meals read the same text differently: none is the label
            found[case['id']] = 'conflict'
    cases = [case for case in found.values() if case != 'conflict']
    return cases, withheld, unknown, {trace for case in cases for trace in traces[case['id']]}


class _Replayed(Exception):
    pass


def replay(case, live=False):
    """The foods of the draft today's code makes of the case's text: "Metinle hesapla" reads it with the
    parser; "Koçun ile ekle" for a new user whose model gives the recorded answers in turn (the last one
    again if the code asks more often), or with --live the configured model. Nothing it writes is kept."""
    from ..quick_entry import parse_reference_description
    if case['source'] == 'parser':
        try:
            return parse_reference_description(case['input'])['foods']
        except APIError:
            return []
    from django.db import transaction
    from ..models import Profile, User
    from . import client
    from .tasks import meal_from_text
    answers = list(case.get('raw') or [])

    def recorded(task, messages, skip=''):
        if not answers:
            raise APIError('Bu vakada modelin kayıtlı yanıtı yok; --live ile çalıştır.', 503, 'no_recording')
        return answers.pop(0) if len(answers) > 1 else answers[0]

    try:
        with transaction.atomic():
            name = f'vaka-{uuid.uuid4()}'
            user = User.objects.create_user(username=name, email=f'{name}@example.invalid')
            Profile.objects.create(user=user)
            with nullcontext() if live else mock.patch.object(client, '_complete_raw', recorded):
                try:
                    foods = meal_from_text(user, case['input'])['foods']
                except APIError as error:
                    if error.status >= 500:
                        raise
                    foods = []  # no draft at all: every label fails
            raise _Replayed(foods)
    except _Replayed as done:
        return done.args[0]
