"""The six AI features. Each returns a suggestion, except the coach: it changes the user's
data with its tools (assist/tools.py), and every change can be undone from the chat. Apart
from that, only the entry trace that records where a meal draft came from is saved here."""
import copy
import json
import re
import uuid
from datetime import timedelta
from django.conf import settings
from django.utils import timezone
from ..models import AssistantAction, Audit, ChatMessage, ChatSummary, CoachNote, EntryTrace, Profile
from ..services import APIError, limit, meal_values, number
from ..body_limits import HEIGHT_MAX, HEIGHT_MIN, WEIGHT_MAX, WEIGHT_MIN
from ..food_catalog import normalized as normalized_name
from ..quick_entry import SIZE_PATTERN
from . import checks, client, confidence, context as user_context, log as ai_log, registry, learning
from .log import recorded
from .meal_choices import merge_reference_choices, reference_choices
from .meal_review import has_english, identity_problems, language_problems, reviewed_title
from .verify import database_option, distinct, own_foods, looping, meal_title, summary as verification_summary, verify_foods

PROFILE_FIELDS = ['height', 'weight', 'age', 'sex', 'activity', 'goal', 'target_weight', 'goal_pace', 'protein_per_kg', 'weekly_activity_days', 'health_profile']
HABIT_KINDS = ('custom', 'logging', 'protein', 'energy', 'fiber')


def audit(user, action):
    if user is not None:
        Audit.objects.create(actor=user, action=action)


def versions_for(task_name):
    from ..lifecycle import versions
    task = registry.TASKS[task_name]
    answer = client.answered_by(task_name) or {}  # Vercel's model when it answered (assist/gateway.py)
    return {**versions(), 'model': answer.get('model') or client.model_for(task.kind) or 'unknown', 'prompt': task.version}


# ---------- 1–2. Meals from a photo or text ----------

@recorded('coach')
def read_chat_image(user, image):
    content = [{'type': 'text', 'text': 'Bu görseli beslenme asistanı için oku.'}, client.image_part(image)]
    result, _ = client.run('coach_image', content)
    return result[:6000]


RETRY_PROMPT = ('Yanıtında şu sorunlar bulundu:\n{problems}\n'
                'Bu bileşenleri gözden geçir ve öğünün tamamını aynı şemayla yeniden döndür. '
                'Başlık ve içerikler aynı besinleri belirtmeli; tüm görünen metinler Türkçe olmalı. '
                'Besin türünü veritabanına uydurmak için değiştirme. '
                'Değerinin doğru olduğundan eminsen koruyabilirsin.')


def retry_with(task_name, content, previous, context=None):
    """A second answer to the same request, after showing the model what did not check out.
    It reads the same user context as the first, so it keeps what it took from there."""
    history = [{'role': 'user', 'content': content}, {'role': 'assistant', 'content': json.dumps(previous, ensure_ascii=False)[:6000]}]
    return lambda problems: client.run(task_name, RETRY_PROMPT.format(problems='\n'.join(f'- {p}' for p in problems[:10])),
                                       context=context, history=history)[0]


# A sliced pide or a plate of skewers came back as one row per slice until the list was full (2026-12-03 bench,
# real photos): asked the same question again, the model wrote the same loop. Told what went wrong, it writes the
# pieces as one row with their count.
LOOP_PROBLEM = ('Aynı yiyeceği satır satır tekrar yazdın. Her yiyeceği yalnız bir kez yaz: aynı yiyeceğin dilimleri '
                've parçaları tek satırdır, parça sayısı amount_text\'te, toplam gram grams\'tadır.')


def photo_answer(content):
    """The vision model's reading of meal photos. It sometimes repeats one name until the list is full
    (sixteen "Kavrulmuş haşlanmış …", nineteen "Koyu mavi", a row per pide slice); such an answer is asked for
    once more with the loop pointed out (its rows shown once each), and a second loop means the photo could not
    be read."""
    parsed, meta = client.run('meal_photo', content)
    if looping(parsed.get('foods') or []):
        parsed = retry_with('meal_photo', content, {**parsed, 'foods': distinct(parsed['foods'])})([LOOP_PROBLEM])
        if looping(parsed.get('foods') or []):
            raise APIError('Bu fotoğraftan öğün okunamadı. Yeniden dene ya da elle ekle.', 422, 'image_unclear')
    return parsed, meta


# Rows the model writes to fill the list: "null", "Boş", or a food with no amount ("Şerbet" 0 g, 0 kcal).
PLACEHOLDER_NAMES = frozenset({'', 'null', 'none', 'bos', 'yok', '-'})


def amount(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0


def placeholder(food):
    name = normalized_name(str(food.get('name') or '')).strip()
    empty = (food.get('grams') is not None and amount(food['grams']) <= 0 and amount(food.get('calories')) <= 0
             and not str(food.get('amount_text') or '').strip())
    return name in PLACEHOLDER_NAMES or empty


def without_placeholders(parsed):
    foods = parsed.get('foods') or []
    kept = [food for food in foods if not placeholder(food)]
    return parsed if len(kept) == len(foods) else {**parsed, 'foods': kept}


# A rice side the photo model adds out of habit (türlü, karnıyarık, menemen "ve pilav") comes with the model's lowest
# confidence; rice it actually sees on the plate comes with more (real Turkish plates: 77 % of invented rice rows at
# ≤ 0.5, 4 % of seen ones).
HABIT_RICE = re.compile(r'^(sade |tereyagli |bulgur )?(pilav|pirinc)\b')
UNSURE = .5


def without_unsure_rice(parsed):
    foods = parsed.get('foods') or []
    kept = [food for food in foods if not (HABIT_RICE.match(normalized_name(str(food.get('name') or '')))
                                           and amount(food.get('confidence') if food.get('confidence') is not None else 1) <= UNSURE)]
    return parsed if len(kept) == len(foods) or not kept else {**parsed, 'foods': kept}


def meal_draft(parsed, user, description='', task_name='meal_text', retry=None, used=None, add_missing=True, usual=None):
    """Validated meal values with each ingredient checked against the food database.

    With `retry` (problems -> a new answer), values that disagree with the database go back to the
    model once; only what still disagrees after that is replaced by the database. `used`, when
    given, receives the answer the draft was built from, the second one after a retry. `usual` is
    the amount the user usually has of a food (verify.text_references).
    """
    photo = task_name == 'meal_photo'
    clean = (lambda answer: without_unsure_rice(without_placeholders(answer))) if photo else without_placeholders
    parsed = clean(parsed)
    if parsed.get('status') != 'ok' or not parsed.get('foods'):
        return None
    items, check = verify_foods(parsed['foods'], user, description, photo=photo, final=retry is None, add_missing=add_missing,
                                usual=usual)
    identities = identity_problems(parsed, check_title=False) + identity_problems({**parsed, 'foods': items})
    # Check food identity before feeding back another food's database nutrients.
    problems = identities + language_problems(parsed) + ([] if identities else check['retry'])
    if retry is not None and problems:
        again = clean(retry(problems))
        if again.get('status') != 'ok' or not again.get('foods'):
            raise APIError('Besin türünü doğrulayamadım. Daha net bir fotoğraf ekle veya yemeğin içindekileri yaz.',
                           422, 'image_unclear' if photo else 'ai_invalid')
        parsed = again
        items, check = verify_foods(parsed['foods'], user, description, photo=photo, add_missing=add_missing, asked=True, usual=usual)
        check['retried'] = problems
    title = reviewed_title(parsed, items, photo=photo)
    # An English title was already replaced by the first food names (turkish_title); the rows name the meal instead.
    title = meal_title('' if has_english(parsed.get('title')) else title, items, check['items'], own_foods(user))
    if used is not None:
        used['parsed'] = parsed
    try:
        values = meal_values({'title': title, 'portion': (parsed.get('portion') or '')[:80], 'notes': parsed.get('notes') or '',
                              'description': description, 'foods': items})
    except APIError:
        raise APIError('AI sonucu doğrulanamadı. Yeniden dene veya elle gir.', 502, 'ai_invalid')
    for key in ('date', 'time', 'meal_type', 'status'):
        values.pop(key, None)
    values['estimate'] = True
    # Fiber the model left out is unknown, not zero: the total is a lower bound (as in quick_entry).
    values['fiber_complete'] = all(food.get('fiber') is not None for food in values['foods'])
    values['data_quality']['verification'] = 'unverified'
    meta_versions = versions_for(task_name)
    for food, record in zip(values['foods'], check['items']):
        food['data_quality']['verification'] = 'unverified'
        food['ai_check'] = record
        food['versions'] = meta_versions
    values['verification'] = {k: v for k, v in check.items() if k != 'items'}
    values['questions'] = parsed.get('questions') or []
    values['meal_type_hint'] = parsed.get('meal_type_hint')
    values['prompt_version'] = registry.TASKS[task_name].version
    return values


# A glass of white drink beside a kebab, a stew, a soup or a pide is ayran on a Turkish table; the vision model
# calls every white drink milk (2026-10-20 and 2026-12-03 benches, real photos: menemen, İskender, künefe). Milk
# stays milk at breakfast (cheese, olives, jam, tea or coffee on the table) and on its own.
SAVORY = frozenset({'dish', 'fastfood', 'soup', 'meat', 'poultry', 'fish'})
BREAKFAST = frozenset({'cheese', 'egg'})
BREAKFAST_WORDS = re.compile(r'\b(?:zeytin|recel|bal|kahvalti|cay|kahve|gevrek|musli|yulaf)')
PLAIN_MILK = re.compile(r'^(?:(?:tam|az|yarim) yagli |inek )?sut(?:u)?$')
# Savory names the database does not hold as written ("Kıyma sote", "Kızarmış dana et parçaları").
SAVORY_WORDS = re.compile(r'\b(?:sote|kebap|kebab|kofte|doner|kavurma|pilav|kizar\w*|izgara|tava|eti)\b')


def white_drink_is_ayran(parsed):
    """The photo answer with a glass of "Süt" read as ayran beside a savory Turkish main (SAVORY)."""
    from ..quick_entry import named_food
    foods = parsed.get('foods') or []
    milk = [food for food in foods if PLAIN_MILK.match(normalized_name(food.get('name') or '').strip())]
    if not milk:
        return parsed
    others = [food for food in foods if food not in milk]
    kinds = {(named_food(food.get('name')) or {}).get('category') for food in others}
    words = ' '.join(normalized_name(food.get('name') or '') for food in others)
    if not (kinds & SAVORY or SAVORY_WORDS.search(words)) or kinds & BREAKFAST or BREAKFAST_WORDS.search(words):
        return parsed
    per = catalog_food('ayran')['per_100g']

    def ayran(food):
        grams = float(food.get('grams') or 0)
        return {**food, 'name': 'Ayran', 'match_name': 'Ayran', 'protein_origin': 'animal',
                **{key: round(per[key] * grams / 100, 1) for key in ('calories', 'protein', 'carbs', 'fat')}}
    return {**parsed, 'foods': [ayran(food) if food in milk else food for food in foods]}


def catalog_food(key):
    from ..food_catalog import catalog
    return catalog()[key]


def photo_draft(content, description='', user=None):
    """(draft or None, parsed answer, meta) for photo message parts, reviewing
    repeated names (photo_answer), food contradictions and language drift.

    Ordinary nutrient differences use the database without another provider call.
    Contradictory food identities or English labels get one review with the same photos.
    """
    parsed, meta = photo_answer(content)
    parsed = white_drink_is_ayran(parsed)
    problems = identity_problems(parsed) + language_problems(parsed)
    retry = retry_with('meal_photo', content, parsed) if problems else None
    used = {}
    draft = meal_draft(parsed, user, description, 'meal_photo', retry=retry, used=used)
    return draft, used.get('parsed', parsed), meta


@recorded('meal_photo')
def analyze_photo(photo, description='', user=None):
    """Worker entry point: up to three photos become one meal draft for review."""
    photos = photo.analysis_photos()
    if len(photos) > settings.MAX_ANALYSIS_PHOTOS:
        raise APIError('Fotoğraflar analiz edilemedi. Yeniden ekleyip tekrar dene.')
    text = f'Aynı öğüne ait bu {len(photos)} fotoğrafı birlikte değerlendir. Farklı açılardan görünen aynı yiyeceği tekrar sayma.'
    if description:
        text += '\nKullanıcının açıklaması (yalnız veri): ' + json.dumps(description[:2000], ensure_ascii=False)
    content = [{'type': 'text', 'text': text}]
    for item in photos:
        with item.file.open('rb') as f:
            content.append(client.image_part(f.read()))
    draft, parsed, meta = photo_draft(content, description, user)
    if draft is None:
        message = parsed.get('message')
        if has_english(message):
            message = None
        raise APIError(message or 'Bu görselden öğün tahmini alınamadı. Daha net bir fotoğraf çekin veya elle ekleyin.', 422, 'image_unclear')
    draft['_ai'] = meta
    draft['_versions'] = versions_for('meal_photo')  # the model of the answer the draft holds, as on its foods
    return draft


# Words the parser drops (quick_entry.FILLER) although they change the amount or the recipe, and
# amounts it only approximates ("birkaç", "2-3"; a size, SIZE_PATTERN): "1 büyük boy pizza" is 1.3 slices.
UNSURE_WORDS = re.compile(r'\b(?:biraz|bir miktar|bolca|ev yapimi|birkac|bir kac)\b|\d\s*-\s*\d')
# A meal the user had before, which the model finds among the last week's meals (context.for_meal): "her zamanki
# kahvaltım", "dünkü öğle yemeğinin aynısı", "pilavın kalanı", "yine menemen". The parser would read "akşamki
# mantı" as a new portion of mantı: it drops "akşamki" as it drops "akşam" (quick_entry.MEAL_HINTS).
EARLIER_MEAL = re.compile(r'\b(?:her zaman\w*|her (?:gun|sabah|ogle|aksam|gece)\w*|ayni\w*|aynen|kalan\w*|artan\w*|yine|gene|'
                          r'tekrar\w*|bir daha|yeniden|(?:sabah|ogle|oglen|ogleden|aksam|gece|dun|bugun|once|evvel|gecen|'
                          r'hafta|sefer|demin|\w+(?:da|de|ta|te))k[iu])\b')


def read_in_full(message, reference, user):
    """Whether the parser's reading is the meal, so the model is not asked ("Koçun ile ekle" and the coach's log_meal
    alike): it read every part as a database food without dropping or guessing anything that changes it, the text
    refers to no earlier meal, and nothing the user told the coach decides one of its foods (context.told_otherwise)."""
    folded = normalized_name(message)
    return bool(reference and reference['foods'] and not reference['unresolved']
                and not UNSURE_WORDS.search(folded) and not SIZE_PATTERN.search(folded) and not EARLIER_MEAL.search(folded)
                and not user_context.told_otherwise(user, reference))


# The parser's sentence for an amount it assumed (quick_entry.parse_part).
ASSUMED_AMOUNT = re.compile(r'Miktar belirtmediğin için .*?varsaydım; değiştirebilirsin\.')


def with_usual_amounts(reference, usual, user):
    """The parser's reading with the amount the user usually has of a food written without one ("yulaf" is their
    usual 60 g, not the database's 40 g), as the model is told (context.for_meal)."""
    from ..food_catalog import catalog, food_item, user_food_entry
    from ..models import UserFood
    for row in reference['items']:
        habit = usual.get((row.get('food') or {}).get('food_key'))
        if row.get('status') != 'matched' or not row.get('amount_assumed') or not habit or row.get('alternatives'):
            continue
        key = row['food']['food_key']
        own = UserFood.objects.filter(user=user, pk=key[5:]).first() if key.startswith('user:') else None
        candidate = user_food_entry(own) if own else catalog().get(key)
        if candidate is None:
            continue
        household = habit['unit'] not in ('g', 'ml')
        item = food_item(candidate, habit['grams'], habit['quantity'] if household else None, habit['unit'] if household else None)
        row['food'] = {**{k: v for k, v in row['food'].items() if k not in ('quantity', 'unit', 'unit_grams')}, **item}
        label = user_context.amount_label(habit['unit'], habit['quantity'], habit['grams'])
        row['assumption'] = f'Her zamanki miktarın: {label}'
        row['warning'] = ASSUMED_AMOUNT.sub(f'Miktar belirtmediğin için her zamanki miktarını ({label}) aldım; değiştirebilirsin.',
                                            row.get('warning') or '')
    return reference


# The model's days_ago is used only when the text names a day: a reference to an earlier meal
# ("dünkü pilavın kalanı") also mentions one, so the model decides; without one it is today.
DAY_WORDS = re.compile(r'\b(?:dun|evvelsi|onceki gun|gun once|yarin|pazartesi|sali|carsamba|persembe|cuma|pazar)')
# The only day the parser reads, by dropping it (quick_entry.CONTEXT): "dün akşam mantı yedim" is yesterday's dinner.
# A text that names today too stays on the editor's day.
YESTERDAY, TODAY = re.compile(r'\bdun\b'), re.compile(r'\bbugun\b')


def day_hints(parsed, message, today=None):
    """{'date_hint', 'time_hint'} for a meal the user put on another day ("dün akşam mantı yedim"):
    the meal editor moves a new meal there, and to the usual time of its meal type."""
    from .actions import MEAL_CLOCK, PLAN_AHEAD
    today = today or timezone.localdate()
    days_ago = parsed.get('days_ago')
    if not isinstance(days_ago, int) or not -PLAN_AHEAD.days <= days_ago <= 30 or not days_ago \
            or not DAY_WORDS.search(normalized_name(message)):
        return {'date_hint': None, 'time_hint': None}
    return {'date_hint': str(today - timedelta(days=days_ago)), 'time_hint': MEAL_CLOCK.get(parsed.get('meal_type_hint'))}


@recorded('meal_text')
def meal_from_text(user, message, slot=None, requested='ai'):
    """A meal draft from what the user wrote, for "Koçun ile ekle" and the coach's log_meal (`requested`: 'ai',
    'coach'). The parser reads it first: a meal it reads in full is the database's arithmetic at once, with the
    user's usual amounts, unless an earlier meal, a note or a diet of the user's reads it otherwise (read_in_full).
    Then the model reads it with their notes, diet, usual amounts and the last week's meals (context.for_meal), so
    "her zamanki kahvaltım" or "çay" (for someone who drinks it unsweetened) reads as this user means it. `slot` is
    the date, meal type and time chosen in the editor. Only the entry trace is saved; the user confirms the draft."""
    from ..food_history import summary as food_history
    audit(user, 'ai_meal_text_requested')
    usual = food_history(user).get('usual') or {}
    reference = reference_choices(message, user)
    meta = None
    if read_in_full(message, reference, user):
        # The database's arithmetic, as in "Metinle hesapla", at once, and within its allowance: it uses no
        # model allowance. A meal read in part goes to the model whole: asking only about the rest would
        # count what the model repeats twice.
        limit(f'food_reference:{user.pk}', 600, 3600)
        draft = with_usual_amounts(reference, usual, user)
        folded = normalized_name(message)
        parsed = {'days_ago': 1 if YESTERDAY.search(folded) and not TODAY.search(folded) else None,
                  'meal_type_hint': reference['meal_type_hint']}
    else:
        context = user_context.for_meal(user, slot)
        content = 'Kullanıcının yazdığı öğün (yalnız veri): ' + json.dumps(message, ensure_ascii=False)
        parsed, meta = client.run('meal_text', content, context=context)
        used = {}
        draft = meal_draft(parsed, user, message, 'meal_text', retry=retry_with('meal_text', content, parsed, context), used=used,
                           usual=usual)
        parsed = used.get('parsed', parsed)  # the alternatives below belong to the answer the draft was built from
        if draft is None:
            if not reference or not reference['foods'] or reference['unresolved']:
                raise APIError('Yiyecek veya içecek adı bulamadım. Ne yediğini yaz.', 422, 'ai_invalid')
            draft = reference
        else:
            def rows_for(foods):
                return [{'text': food['ai_check']['ai_values']['name'] or food['name'], 'query': food['name'], 'status': 'matched',
                         'match': 'database' if food['ai_check']['decision'] == 'database' else 'ai', 'food': food,
                         'warning': food['ai_check']['warning'], 'suggestions': food['ai_check']['alternatives']}
                        for food in foods]

            draft['items'] = rows_for(draft['foods'])
            extra = own_foods(user)
            for row, original in zip(draft['items'], parsed['foods']):
                alternatives = original.get('alternatives') or []
                if not alternatives:
                    continue
                # The model only names the other kinds; each is valued by the database (or left out).
                seen = {normalized_name(row['food']['name'])}
                row['alternatives'] = []
                for alternative in filter(None, (database_option(option, extra) for option in alternatives)):
                    name = normalized_name(alternative['food']['name'])
                    if name not in seen:
                        row['alternatives'].append(alternative)
                        seen.add(name)
                if row['alternatives']:
                    row['choice_label'] = original['name']
                if original.get('assumptions'):
                    row['assumption'] = original['assumptions']
            draft['items'] = merge_reference_choices(draft['items'], reference)
    picks = learning.choices(user)
    for row in draft['items']:
        if row.get('alternatives'):
            learning.usual_choice_first(row, picks)
    draft['description'] = message
    draft['method'] = 'ai'  # the AI screen shows only its own drafts
    draft['questions'] = []
    draft.update(day_hints(parsed, message))
    if meta is not None:
        draft['prompt_version'] = registry.TASKS['meal_text'].version
    draft['foods'] = [row['food'] for row in draft['items']]
    values = meal_values({**draft, 'title': draft['title'] or draft['foods'][0]['name']})
    for key in ('calories', 'protein', 'carbs', 'fat', 'fiber', 'saturated_fat', 'unsaturated_fat', 'trans_fat', 'data_quality'):
        draft[key] = values[key]
    draft['data_quality']['verification'] = 'unverified'
    checked = [food for food in draft['foods'] if food.get('ai_check')]
    if checked:
        retried = (draft.get('verification') or {}).get('retried')
        summary = verification_summary([food['ai_check'] for food in checked], checked)
        draft['verification'] = {key: value for key, value in summary.items() if key != 'items'}
        if retried:
            draft['verification']['retried'] = retried  # what the model was asked about again
    else:
        draft.pop('verification', None)
    from ..lifecycle import json_safe, versions
    meta_versions = versions('reference') if meta is None else versions_for('meal_text')
    for row in draft['items']:
        for option in [row, *row.get('alternatives', [])]:
            option['food']['versions'] = {**option['food'].get('versions', {}), **meta_versions}
    draft['unresolved'] = 0
    if meta is None:
        # Recorded as what it is: the parser's reading, as "Metinle hesapla" records it, of a meal
        # the user gave the AI. No model was asked, so there is no AI log either (assist/log.save).
        for food in draft['foods']:
            food.setdefault('entry_id', str(uuid.uuid4()))
        trace = EntryTrace.objects.create(user=user, method='reference', initial=json_safe({**draft, 'method': 'reference', 'requested': requested}),
                                          versions=versions('reference'))
    else:
        trace = EntryTrace.objects.create(user=user, method='ai_text', initial=json.loads(json.dumps({**draft, '_ai': meta}, default=str)),
                                          versions=versions_for('meal_text'))
    return {**draft, 'trace_id': str(trace.pk)}


# ---------- 3. Goals from free text ----------

def current_profile(profile):
    return {k: getattr(profile, k) for k in PROFILE_FIELDS if getattr(profile, k) not in (None, '')}


def clean_habits(user, habits):
    from ..views import personal_goal_values, running_goals
    running = set(running_goals(user).values_list('kind', flat=True)) if user else set()
    result = []
    for habit in habits or []:
        if not habit or habit.get('kind') not in HABIT_KINDS:
            continue
        data = {'kind': habit['kind'], 'target_days': habit.get('target_days')}
        if habit['kind'] == 'custom':
            data['title'] = (habit.get('title') or '').strip()
        try:
            values = personal_goal_values(data)
        except APIError:
            continue
        result.append({**values, 'reason': habit.get('reason') or '', 'exists': values['kind'] != 'custom' and values['kind'] in running})
    return result


def goal_intent_from(parsed, weight=None):
    from ..goal_plan import goal_intent
    try:
        return goal_intent({'goal': parsed.get('goal'), 'target_weight': parsed.get('target_weight'),
                            'weight': weight if weight is not None else parsed.get('current_weight'),
                            'change': parsed.get('change_kg'), 'weeks': parsed.get('weeks'),
                            'pace': parsed.get('weekly_pace_kg'), 'special_condition': parsed.get('special_condition')})
    except APIError:
        raise APIError('AI sonucu doğrulanamadı. Yeniden dene veya elle gir.', 502, 'ai_invalid')


def plan_for(user, profile, intent, protein_per_kg=None, *, draft_weight=None):
    """The deterministic plan for this intent; the AI never sets calories itself."""
    from ..goal_plan import build_plan
    planned = copy.copy(profile)
    if protein_per_kg:
        planned.protein_per_kg = protein_per_kg
    return build_plan(user, planned, intent, draft_weight=draft_weight)


def latest_weight(user):
    from ..body_evidence import effective_weight
    return effective_weight(user=user)['value']


def checked_goal(user, message, parsed, profile, weight=None):
    """The AI goal intent checked against the user's words: (intent to plan with, confidence record, protein)."""
    invalid = None
    try:
        intent = goal_intent_from(parsed, weight)
    except APIError:
        intent, invalid = {}, confidence.check('schema', 'Yanıt', 0.0, 'AI’nın hedef değerleri geçersizdi; metinden okundu.', hard=True)
    protein = parsed.get('protein_per_kg')
    record, intent = checks.goal_record(message, intent, profile=profile, latest_weight=latest_weight(user), protein=protein,
                                        priorities=parsed.get('priorities') or ())
    if invalid:
        record = confidence.combine([invalid, *record['checks']], fallbacks=record['fallbacks'])
    if any(f['field'] == 'protein_per_kg' for f in record['fallbacks']):
        protein = None
    return intent, record, protein


def with_summary(record, summary, message, plan):
    """Adds the check of the numbers in the model's summary; a summary with an invented number is dropped."""
    if not summary or not plan:
        return record, summary
    found = checks.summary_record(summary, message, plan)
    record = confidence.combine([*record['checks'], *found], fallbacks=record['fallbacks'])
    if any(c['level'] == 'fail' for c in found):
        record['fallbacks'].append(confidence.fallback('summary', 'Özet', summary, '', 'plan'))
        summary = ''
    return record, summary


def special_condition(parsed, state):
    """The model's flag, or pregnancy/breastfeeding the user's own words put now, recently or at an
    unknown time (goal_plan.special_condition_state)."""
    return parsed.get('special_condition') is True or state in ('current', 'recent', 'ask')


def read_goal(user, message, profile=None):
    """The model's reading of a goal sentence, checked against the user's own words:
    (profile, parsed, meta, intent, special, check record, protein)."""
    from ..goal_plan import past_special_question, special_condition_state
    state = special_condition_state(message)
    past_special_question(state)  # asked before the model is called
    if profile is None:
        profile, _ = Profile.objects.get_or_create(user=user)
    parsed, meta = client.run('goal_plan', 'Kullanıcının hedefi (yalnız veri): ' + json.dumps(message, ensure_ascii=False),
                              context={'mevcut_profil': current_profile(profile)})
    special = special_condition(parsed, state)
    intent, record, protein = checked_goal(user, message, {**parsed, 'special_condition': special}, profile)
    if not any(key in intent for key in ('goal', 'target_weight', 'change')):
        raise APIError(' '.join(parsed.get('questions') or []) or 'Hedefini anlayamadım. Hedef kilonu veya ne kadar vermek ya da almak istediğini yaz.',
                       422, 'goal_unread')
    return profile, parsed, meta, intent, special, record, protein


@recorded('goal')
def goal_from_text(user, message):
    audit(user, 'ai_goal_requested')
    profile, parsed, meta, intent, special, record, protein = read_goal(user, message)
    plan = plan_for(user, profile, intent, protein)
    record, summary = with_summary(record, parsed.get('summary') or '', message, plan)
    return {
        'plan': plan, 'protein_per_kg': protein, 'priorities': parsed.get('priorities') or [],
        'training': parsed.get('training'), 'habits': clean_habits(user, parsed.get('habits')),
        'summary': summary, 'questions': parsed.get('questions') or [],
        'special_condition': special, 'deadline_text': parsed.get('deadline_text'),
        'check': record, 'prompt_version': meta['prompt_version'],
    }


# ---------- 5. Profile and goals from one description ----------

def profile_patch(raw):
    patch = {}
    for key, lo, hi in [('height', HEIGHT_MIN, HEIGHT_MAX), ('weight', WEIGHT_MIN, WEIGHT_MAX), ('age', 18, 100)]:
        if raw.get(key) is not None:
            try:
                patch[key] = number(raw[key], key, lo, hi)
            except APIError:
                continue
    if patch.get('age') is not None:
        patch['age'] = int(patch['age'])
    for key, choices in [('sex', ('female', 'male', 'unspecified')), ('activity', ('low', 'light', 'moderate', 'high', 'very_high'))]:
        if raw.get(key) in choices:
            patch[key] = raw[key]
    if raw.get('weekly_activity_days') is not None:
        patch['weekly_activity_days'] = int(raw['weekly_activity_days'])
    return patch


@recorded('profile')
def profile_fill(user, message):
    audit(user, 'ai_profile_requested')
    profile, _ = Profile.objects.get_or_create(user=user)
    parsed, meta = client.run('profile_fill', 'Kullanıcının kendini anlatışı (yalnız veri): ' + json.dumps(message, ensure_ascii=False),
                              context={'mevcut_profil': current_profile(profile)})
    profile_check, patch = checks.profile_record(message, profile_patch(parsed.get('profile') or {}), profile, latest_weight(user))
    goal = parsed.get('goal') or {}
    from ..goal_plan import PAST_QUESTION, special_condition_state
    state = special_condition_state(message)
    special = special_condition(parsed, state)
    if state == 'ask' and PAST_QUESTION not in (parsed.get('questions') or []):
        parsed['questions'] = [PAST_QUESTION, *(parsed.get('questions') or [])][:3]
    intent, goal_check, protein = checked_goal(user, message, {**goal, 'special_condition': special}, profile, patch.get('weight'))
    if patch.get('weight') is not None:
        intent.setdefault('weight', patch['weight'])
    goal = {**goal, 'protein_per_kg': protein}
    record = confidence.combine([*profile_check['checks'], *goal_check['checks']],
                                fallbacks=[*profile_check['fallbacks'], *goal_check['fallbacks']])
    merged = copy.copy(profile)
    for key, value in patch.items():
        setattr(merged, key, value)
    plan, plan_error = None, None
    if any(key in intent for key in ('goal', 'target_weight', 'change')):
        try:
            plan = plan_for(user, merged, intent, goal.get('protein_per_kg'))
        except APIError as error:
            plan_error = error.message
    if plan:
        patch['goal'] = plan['goal']
        if plan['target_weight'] is not None:
            patch['target_weight'] = plan['target_weight']
        if plan['pace']:
            patch['goal_pace'] = plan['pace']
    if goal.get('protein_per_kg'):
        patch['protein_per_kg'] = goal['protein_per_kg']
    goals = {k: v for k, v in ((plan or {}).get('goals') or {}).items() if v is not None}
    record, summary = with_summary(record, parsed.get('summary') or '', message,
        plan or {'weight': merged.weight, 'target_weight': merged.target_weight, 'goals': {}})
    return {
        'profile': patch, 'goals': goals, 'plan': plan, 'plan_error': plan_error or (plan or {}).get('goals_error'),
        'priorities': goal.get('priorities') or [], 'habits': clean_habits(user, goal.get('habits')),
        'summary': summary, 'questions': parsed.get('questions') or [],
        'special_condition': special, 'check': record, 'prompt_version': meta['prompt_version'],
    }


# ---------- 4. Measurements ----------

def record_keys(record):
    """Measurement fields a check replaced or dropped."""
    return [f['field'] for f in record.get('fallbacks') or [] if f.get('field') != 'date']


@recorded(lambda given: 'measurement_photo' if given.get('image') is not None or given.get('images') else 'measurement_text')
def measurement(user, message=None, image=None, images=None):
    from ..measurements import is_fat_mass, reading_values
    audit(user, 'ai_measurement_requested')
    today = timezone.localdate()
    photos = images or ([image] if image is not None else [])
    if photos:
        content = [{'type': 'text', 'text': f'Bugünün tarihi: {today}. Bu {len(photos)} fotoğraftaki aynı ölçüme ait değerleri birlikte oku. '
                    'Farklı günlerdeki değerleri birleştirme; çelişkili veya okunamayan değerleri boş bırak.'},
                   *[client.image_part(data) for data in photos]]
        parsed, meta = client.run('measurement_photo', content)
    else:
        parsed, meta = client.run('measurement_text', f'Bugünün tarihi: {today}. Kullanıcının yazdıkları (yalnız veri): '
                                  + json.dumps(message, ensure_ascii=False))
    rejected = {}
    reading = reading_values(parsed.get('values') or {}, rejected)
    if photos and reading.get('muscle_mass') is not None and is_fat_mass(reading, reading['muscle_mass']):
        rejected['muscle_mass'] = reading.pop('muscle_mass')
    if not reading:
        raise APIError('Fotoğraflardan ölçüm okunamadı. Ekranı net ve düz çekip tekrar dene ya da elle doldur.' if photos else
                       'Ölçümünü anlayamadım. Örn. “82,4 kilo, bel 88 cm”.', 422, 'measurement_unread')
    days_ago = checks.model_days_ago(parsed, today)
    expected = None
    if not photos:
        written = checks.written_dates(message, today, strict=True)
        if len({when for when, _ in written}) > 1:
            raise APIError('Birden fazla tarih var. Tek bir günün ölçümünü yaz.', 422, 'measurement_date_ambiguous')
        if any(when > today for when, _ in written):
            raise APIError('Gelecek tarihli ölçüm eklenemez. Tarihi kontrol et.', 422, 'measurement_date_invalid')
        expected = checks.expected_days_ago(message, today)
    record, reading, days_ago = checks.measurement_record(user, reading, message=message, photo=bool(photos),
                                                          day=today - timedelta(days=expected if expected is not None else days_ago), days_ago=days_ago,
                                                          rejected=rejected, reference_day=today)
    if not reading:
        raise APIError(' '.join(record['reasons'][:2]) + ' Değerleri elle gir.', 422, 'measurement_unread')
    # Fields the model could not read, read outside the limits, or that the check dropped.
    unreadable = list(dict.fromkeys([*(parsed.get('unreadable') or []), *rejected, *(key for key in record_keys(record) if key not in reading)]))
    return {'reading': reading, 'date': str(today - timedelta(days=days_ago)), 'unreadable': unreadable,
            'source': parsed.get('source') or ('other' if photos else 'text'), 'notes': parsed.get('notes'),
            'day_note': checks.day_note(parsed.get('day_note'), message) if not photos else None,
            'check': record, 'prompt_version': meta['prompt_version']}


# ---------- 6. Home screen coach ----------

UNDONE = 'Kullanıcı bunu sonra geri aldı: bu değişiklik artık kayıtlarda yok, yapılmış gibi anma.'
CONTINUE = timedelta(minutes=45)    # an exchange running past midnight carries on this long
SESSION_MESSAGES = 12               # the most of the current conversation the model reads
# Nutrient words a model copies from field names ("15 g fat"), as the app writes them.
ENGLISH_UNITS = [(re.compile(rf'(\d\s*(?:g|gr|gram))\s+{word}\b', re.I), rf'\1 {turkish}')
                 for word, turkish in (('fat', 'yağ'), ('carbs?', 'karbonhidrat'), ('fiber', 'lif'))]
# Markdown and emoji the prompt forbids but a model still writes now and then; the chat shows plain text.
MARKDOWN = [(re.compile(r'\*\*(.+?)\*\*', re.S), r'\1'), (re.compile(r'__(.+?)__', re.S), r'\1'),
            (re.compile(r'^#{1,6}\s+', re.M), ''),
            (re.compile(r' ?[\U0001F000-\U0001FAFF\u2600-\u27BF][\uFE0F\u200D\U0001F3FB-\U0001F3FF]*'), ''),
            (re.compile(r' {2,}$', re.M), '')]


def plain(reply):
    for pattern, replacement in ENGLISH_UNITS + MARKDOWN:
        reply = pattern.sub(replacement, reply)
    return without_tool_names(reply)


def without_tool_names(reply):
    """The reply without sentences that name a tool ("`log_meal` ile kaydedebilirsin"): the user
    never calls one, the coach does."""
    from .tools import BY_NAME
    names = re.compile(r'`?\b(' + '|'.join(map(re.escape, BY_NAME)) + r')\b`?')
    if not names.search(reply):
        return reply
    lines = []
    for line in reply.split('\n'):
        kept = ' '.join(s for s in re.split(r'(?<=[.!?])\s+', line) if not names.search(s))
        if kept.strip() or not line.strip():
            lines.append(kept)
    cleaned = re.sub(r'\n{3,}', '\n\n', '\n'.join(lines)).strip()
    return cleaned or reply


def session_start(profile, now=None):
    """Where the conversation the coach reads begins: midnight, or the user's last "Yeni
    sohbet" when that is later. Earlier messages stay on screen but are not sent: the records
    go with every message, fresh, what lasts is in the coach's notes (CoachNote) and what a day's
    conversation was about in its summary (ChatSummary, without numbers); the coach reads an earlier
    day with get_chat when the user refers to it. Old replies would otherwise bring back numbers
    that have changed since and questions that were already answered."""
    now = now or timezone.now()
    midnight = timezone.localtime(now).replace(hour=0, minute=0, second=0, microsecond=0)
    start = min(midnight, now - CONTINUE)
    started = profile.chat_started_at if profile else None
    return max(start, started) if started else start


def before_new_conversation(user, start):
    """How many of today's messages came before the user's "Yeni sohbet": the coach reads
    them with get_chat when the user refers to them."""
    midnight = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
    if start <= midnight:
        return 0
    return ChatMessage.objects.filter(user=user, created_at__gte=midnight, created_at__lt=start).count()


def session_messages(user, start):
    """The current conversation, oldest first, at most SESSION_MESSAGES."""
    rows = ChatMessage.objects.filter(user=user, created_at__gte=start)
    return list(rows.prefetch_related('actions', 'attachments__photo__primary_photo').order_by('-id')[:SESSION_MESSAGES])[::-1]


def undone_changes(user, since):
    """The coach's changes in this conversation that the user undid: the model must not count them."""
    rows = AssistantAction.objects.filter(user=user, status='undone', created_at__gte=since)
    return [' · '.join([row.card.get('title', row.kind), *(row.card.get('lines') or [])[:2]]) for row in rows.order_by('created_at')[:8]]


def coach_notes(user):
    """What the user told the coach to keep, sent with every coach request."""
    return [{'id': note.pk, 'note': note.text, 'date': str(timezone.localtime(note.created_at).date())}
            for note in CoachNote.objects.filter(user=user)]


SUMMARY_DAYS = 7


def summary_rows(user, today=None):
    """The summaries of the last SUMMARY_DAYS days, oldest first (memory_worker writes one when a day is over)."""
    today = today or timezone.localdate()
    return ChatSummary.objects.filter(user=user, deleted=False, date__gt=today - timedelta(days=SUMMARY_DAYS),
                                      date__lte=today).exclude(text='')


def conversation_summaries(user):
    """What the last week's conversations were about, sent with every coach request."""
    return [{'date': str(row.date), 'summary': row.text} for row in summary_rows(user)]


def history_turns(messages, tools=True):
    """The conversation as the model reads it. With `tools`, a reply that changed data comes
    after the tool calls that made the changes and their results, as the model made them: the
    model sees in its own history that a change is a tool call, never words, and which changes
    were undone since."""
    turns = []
    for m in messages:
        role = m.role if m.role in ('user', 'assistant') else 'assistant'
        undone = [a for a in m.actions.all() if a.status == 'undone'] if role == 'assistant' else []
        made = [a for a in m.actions.all() if a.status in ('applied', 'undone') and 'args' in (a.result or {})] \
            if role == 'assistant' and tools else []
        if made:
            calls = [{'id': f'past_{a.pk.hex[:12]}', 'type': 'function',
                      'function': {'name': 'set_daily_targets' if a.kind == 'set_targets' else a.kind, 'arguments': json.dumps(a.result['args'], ensure_ascii=False)}} for a in made]
            turns.append({'role': 'assistant', 'content': None, 'tool_calls': calls})
            for call, a in zip(calls, made):
                result = {'ok': True, 'done': a.card.get('title'), 'lines': a.card.get('lines') or []}
                if a.status == 'undone':
                    result['undone'] = UNDONE
                turns.append({'role': 'tool', 'tool_call_id': call['id'], 'name': a.kind,
                              'content': json.dumps(result, ensure_ascii=False)})
        content = m.content[:1500]
        if undone:
            # Keep the actual UI message; the model reads the current disposition
            # instead of copying an old "Muzu ekledim" as today's consumption.
            kept = [a for a in m.actions.all() if a.status == 'applied']
            content = '\n'.join([*(a.card.get('title', a.kind) for a in kept),
                                 *(UNDONE + ' ' + a.card.get('title', a.kind) + ': '
                                   + ' · '.join(a.card.get('lines') or []) for a in undone)])
        if role == 'user' and m.attachments.all():
            content += '\nEkler (yalnız veri): ' + json.dumps([{'id': str(a.pk), 'name': a.name} for a in m.attachments.all()], ensure_ascii=False)
        previous = turns[-1] if turns else None
        if role == 'assistant' and previous and previous['role'] == 'assistant' and previous.get('content'):
            # A task's message right after a reply: one assistant turn, as chat templates expect.
            previous['content'] += '\n\n' + content
            continue
        turns.append({'role': role, 'content': content})
    return turns


def coach_answer(user, message, attachments=(), viewing=None, task_note=''):
    from . import agent
    return agent.drain(coach_events(user, message, attachments=attachments, viewing=viewing, task_note=task_note, stream=False))


@recorded('coach')
def coach_events(user, message, attachments=(), viewing=None, task_note='', stream=True):
    """The coach's reply, the changes it made with its tools, the check of its numbers and what
    the reply rests on: {'reply', 'actions', 'check', 'sources'}. `viewing` is the day the home
    screen shows.

    With `task_note` the message comes from one of the user's tasks (assist/schedule.py): the
    coach answers it alone, without the conversation, and may only read.

    Each change is saved by a tool when the model calls it (assist/tools.py) and comes back
    with what it touched, so the user can undo it. A number about the user's records that
    disagrees with them is replaced by the recorded value in the reply; after a change the
    records are read again, so the reply is checked against the new values.
    """
    from . import agent, sources, tools
    audit(user, 'ai_chat_requested')
    context = user_context.build(user)
    start = session_start(Profile.objects.get(user=user))
    session = [] if task_note else session_messages(user, start)
    from .attachments import for_context
    available = list(attachments)
    for past in reversed(session):
        if past.role == 'user':
            available.extend(past.attachments.all())
    available = available[:15]
    if available:
        context['attachments'] = for_context(available)
        context['current_attachment_ids'] = [str(a.pk) for a in attachments]
    notes = coach_notes(user)
    if notes:
        context['coach_notes'] = notes
    summaries = conversation_summaries(user)
    if summaries:
        context['recent_conversations'] = summaries
    undone = undone_changes(user, start)
    if undone:
        context['undone_changes'] = undone
    earlier = before_new_conversation(user, start)
    if earlier:
        context['chat_before_new_conversation'] = {'date': context['today'], 'messages': earlier}
    if viewing and str(viewing) != context['today']:
        context['viewing_date'] = str(viewing)
    # Only this conversation's words count as the user's: a weight said yesterday is not
    # today's weighing, and a value proposed before "Yeni sohbet" cannot be accepted after it.
    said = [m.content for m in reversed(session) if m.role == 'user'][:5]
    last = next((m for m in reversed(session) if m.role == 'assistant'), None)
    previous = last.content if last else ''
    # A reply that only asked back makes the user's answer part of the request before it.
    asked = bool(last and '?' in previous and not any(a.status in ('applied', 'proposed') for a in last.actions.all()))
    from ..body_evidence import body_facts, effective_weight
    declared = next((body_facts(value)['weight'] for value in [message, *said] if body_facts(value).get('weight', {}).get('explicit')), None)
    if declared:
        context['current_weight'] = {**effective_weight(explicit=declared['value']), 'evidence': declared['evidence']}
    try:
        reply, turn = yield from agent.events(user, message, context=context, history=history_turns(session), said=said, reply=previous,
                                attachments=available, asked=asked, stream=stream,
                                **({'specs': tools.READ_SPECS, 'note': task_note} if task_note else {}))
    except APIError as error:
        if error.code != 'ai_no_tools':
            raise
        if attachments:
            raise APIError('Bu model ekleri işleyen araçları kullanamıyor. Mesaj gönderilemedi; başka bir modelle tekrar dene.',
                           503, 'ai_no_tools')
        # A model without tool calling still answers, as the coach that only talks.
        reply, _ = client.run('coach_chat', message, context=context, history=history_turns(session, tools=False))
        context['turn_actions'] = []
        ai_log.note_context(context)
        record, reply = checks.coach_record(plain(reply), context, actions=[])
        return {'reply': reply, 'actions': [], 'check': record, 'sources': sources.from_record(record, context)}
    if turn.actions:
        # The reply is checked, and later judged by the AI report, against the records as changed.
        context = user_context.build(user)
        if declared:
            context['current_weight'] = {**effective_weight(explicit=declared['value']), 'evidence': declared['evidence']}
        notes = coach_notes(user)
        if notes:
            context['coach_notes'] = notes
        summaries = conversation_summaries(user)
        if summaries:
            context['recent_conversations'] = summaries
        ai_log.note_context(context)
    context['turn_actions'] = [{'kind': a['kind'], 'status': a.get('status', 'applied'), 'card': {'title': a.get('card', {}).get('title')}} for a in turn.actions]
    latest = normalized_name(message)
    context['completion_scope'] = ('history' if not turn.actions and tools.QUESTION.search(latest)
        and not (tools.LASTING_WORDS.search(latest) or tools.EATEN_WORDS.search(latest) or tools.spoken_numbers(message)) else 'turn')
    context['tool_events'] = turn.events
    context['tool_numbers'] = tools.result_numbers(turn)
    proposed = next((a for a in reversed(turn.actions) if a.get('status') == 'proposed' and a.get('kind') == 'set_goal'), None)
    if proposed:
        payload = proposed.get('payload') or {}
        context['goal_proposal'] = {'target_weight': payload.get('target_weight'), 'goals': payload.get('goals') or {}}
    ai_log.note_context(context)
    record, reply = checks.coach_record(plain(reply), context, actions=turn.actions)
    if turn.reply_corrected:
        record = confidence.combine([*record['checks'], confidence.check('action:completion', 'İşlem sonucu', 0,
            'Yanıttaki işlem iddiası araç sonuçlarıyla uyuşmadığı için yeniden yazıldı.', hard=True)],
            fallbacks=record['fallbacks'])
    return {'reply': reply, 'actions': turn.actions, 'check': record,
            'sources': sources.merged(turn.sources, sources.from_record(record, context))}


# The meal as the user would name it in "Planladığım … yedim".
PLANNED_NAMES = {'breakfast': 'kahvaltıyı', 'lunch': 'öğle yemeğini', 'dinner': 'akşam yemeğini', 'snack': 'ara öğünü'}


def open_items(now, *, plans, eaten, complete, last_weighed, target_weight, habits=()):
    """What the user left open today, worded as the request the coach then carries out with its
    tools: a plan whose time has passed, a habit not marked by the evening, a weigh-in a week
    overdue, a finished day not yet completed. Read from the records, without the model.
    `plans` are today's planned meals as (time, meal type)."""
    clock, today = now.strftime('%H:%M'), now.date()
    result = [f'Planladığım {PLANNED_NAMES.get(kind, "öğünü")} yedim' for time, kind in sorted(plans) if time <= clock]
    if clock >= '18:00':
        result += [f'“{habit["title"]}” bugün yapıldı, işaretle' for habit in habits
                   if habit['kind'] == 'custom' and habit.get('target_days') and habit.get('state') not in ('met', 'ended')
                   and str(today) not in habit.get('marked_days', [])]
    if target_weight and not (last_weighed and last_weighed > today - timedelta(days=7)):
        result.append('Bugün tartıldım, kaydedelim')
    if clock >= '20:00' and eaten and not plans and not complete:
        result.append('Bugünü değerlendir ve tamamla')
    return result


def open_records(user, today):
    """The records open_items reads, for a screen that has not loaded them (the chat screen)."""
    from ..models import DayLog, Meal, WeightEntry
    meals = list(Meal.objects.filter(user=user, date=today).values_list('time', 'meal_type', 'status'))
    return {'plans': [(time, kind) for time, kind, status in meals if status == 'planned'],
            'eaten': any(status == 'eaten' for *_, status in meals),
            'complete': DayLog.objects.filter(user=user, date=today, complete=True).exists(),
            'last_weighed': WeightEntry.objects.filter(user=user, date__lte=today, weight__isnull=False)
                            .order_by('-date').values_list('date', flat=True).first(),
            'habits': user_context.habits(user, today)}


def starters(user, summary=None, now=None):
    """Suggestions from today's numbers and records, without calling the model: what is left open
    today first (summary['open'], given by a screen showing today)."""
    now = now or timezone.localtime()
    if summary is None:
        from ..models import Meal, PersonalGoal
        from ..services import goal_for
        from django.db.models import Count, Q, Sum
        today = timezone.localdate()
        profile = Profile.objects.get(user=user)
        goals = goal_for(user, today) or {}
        rollup = Meal.objects.filter(user=user, status='eaten', date__range=(today-timedelta(days=13), today)).aggregate(
            logged_days=Count('date', distinct=True),
            **{key: Sum(key, filter=Q(date=today)) for key in ('calories', 'protein', 'carbs', 'fat', 'fiber')})
        values = {key: rollup[key] or 0 for key in ('calories', 'protein', 'carbs', 'fat', 'fiber')}
        summary = {'profile': current_profile(profile),
                   'today_remaining': {key: value - values[key] for key, value in goals.items()
                                       if key in ('calories', 'protein', 'carbs', 'fat', 'fiber') and value},
                   'logged_days': rollup['logged_days'],
                   'habits': PersonalGoal.objects.filter(user=user, completed=False).exclude(deadline__lt=today).exists(),
                   'open': open_records(user, today)}
    data = summary
    result = []
    if any(not data['profile'].get(key) for key in ('age', 'sex', 'height', 'weight', 'activity')):
        result.append('Profilimi ve hedefimi oluşturalım.')
    elif not data['profile'].get('goal'):
        result.append('Hedefimi belirleyelim.')
    if data.get('open'):
        result += open_items(now, target_weight=data['profile'].get('target_weight'), **data['open'])
    remaining = data.get('today_remaining') or {}
    if remaining.get('calories', 0) > 250:
        result.append('Akşam ne yiyeyim?')
    if remaining.get('protein', 0) > 20:
        result.append('Proteinimi nasıl tamamlarım?')
    if data['logged_days'] >= 3:
        result.append('Son iki haftam nasıl geçti?')
    if data['habits']:
        result.append('Bu hafta nasıl gidiyorum?')
    if data['profile'].get('target_weight'):
        result.append('Hedefim için bugün ne yapayım?')
    defaults = ['Akşam ne yiyeyim?', 'Bu hafta nasıl spor yapayım?', 'Proteinimi nasıl tamamlarım?']
    return (result + [d for d in defaults if d not in result])[:3]
