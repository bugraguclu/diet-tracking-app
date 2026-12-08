"""What the coach knows about the signed-in user, kept compact enough for one request.

Only this user's own records are read. Photos, e-mail and account data are never included.
"""
import re
from collections import defaultdict
from datetime import timedelta
from django.utils import timezone
from ..models import Meal, PersonalGoal, Profile, WeightEntry
from ..services import day_totals, GoalTimeline
from ..body_evidence import effective_weight
from .actions import MEAL_NAMES

PROFILE_KEYS = ['age', 'sex', 'height', 'weight', 'activity', 'goal', 'target_weight', 'start_weight', 'goal_pace',
                'protein_per_kg', 'water_target', 'weekly_activity_days', 'health_profile']
MACROS = ['calories', 'protein', 'carbs', 'fat', 'fiber']
DAYS = 14
MEAL_DAYS = 7
WEEKDAYS = ['Pazartesi', 'Salı', 'Çarşamba', 'Perşembe', 'Cuma', 'Cumartesi', 'Pazar']
USUAL_FOODS = 20        # the foods a meal text is most likely to name, with the amount the user usually has
RECENT_MEALS = 15       # the last week's meals, for "dünkü kahvaltının aynısı"
MEAL_FOODS = 8
OWN_FOODS = 40


def r(value, digits=0):
    return round(value, digits) if isinstance(value, (int, float)) else value


def build(user, today=None):
    from ..goal_tracking import data_for
    today = today or timezone.localdate()
    profile, _ = Profile.objects.get_or_create(user=user)
    timeline = GoalTimeline(user, today)
    goals = {k: v for k, v in (timeline.at(today) or {}).items() if k in MACROS and v}
    start = today - timedelta(days=DAYS - 1)
    meals = list(Meal.objects.filter(user=user, date__range=(start, today + timedelta(days=1))).order_by('date', 'time'))
    eaten = defaultdict(list)
    for meal in meals:
        if meal.status == 'eaten' and meal.date <= today:
            eaten[meal.date].append(meal)
    daily = []
    for offset in range(DAYS):
        selected = start + timedelta(days=offset)
        values = day_totals(eaten[selected])
        daily.append({'date': str(selected), 'meals': values['count'], **{k: r(values[k]) for k in MACROS}})
    logged = [d for d in daily if d['meals']]
    averages = {k: r(sum(d[k] for d in logged) / len(logged)) for k in MACROS} if logged else None
    today_totals = daily[-1]
    remaining = {k: r(goals[k] - today_totals[k]) for k in goals} if goals else None
    recent = [recent_meal(m) for m in meals
              if m.status == 'eaten' and m.date >= today - timedelta(days=MEAL_DAYS - 1) and m.date <= today][-45:]
    # With ids: a plan the user then eats is marked with update_meal.
    planned = [{'id': str(m.pk), 'date': str(m.date), 'time': m.time, 'type': MEAL_NAMES.get(m.meal_type, m.meal_type), 'title': m.title[:60],
                'kcal': r(m.calories)} for m in meals if m.status == 'planned'][:10]
    week = [m for selected in eaten if selected > today - timedelta(days=MEAL_DAYS) for m in eaten[selected]]
    extra = {key: value for key, value in (
        ('goal_basis', goal_basis(user, today)), ('water', water(user, profile, today)), ('today_log', day_log(user, today)),
        ('nutrition_quality', {key: value for key, value in (('today', quality(eaten[today], goals.get('calories'))),
                                                              ('last_7_days', quality(week, goals.get('calories'), days=len({m.date for m in week}))))
                               if value} or None),
    ) if value}
    return {
        'today': str(today), 'weekday': WEEKDAYS[today.weekday()],
        'time': timezone.localtime().strftime('%H:%M'),
        'profile': {k: getattr(profile, k) for k in PROFILE_KEYS if getattr(profile, k) not in (None, '') and (k != 'water_target' or water_on())},
        # The name the user gave the coach in Settings; the default "Koçun" is not a name.
        **({'coach_name': profile.coach_name} if profile.coach_name and profile.coach_name != 'Koçun' else {}),
        'current_weight': effective_weight(profile, user=user, today=today),
        'daily_goals': goals or None,
        'today_totals': today_totals, 'today_remaining': remaining,
        'last_14_days': {'logged_days': len(logged), 'averages_of_logged_days': averages, 'days': daily},
        'recent_meals': recent, 'planned_meals': planned,
        'habits': habits(user, today, timeline=timeline),
        'measurements': measurements(user, today),
        'goal_tracking': data_for(user, today),
        **extra,
    }


GOAL_KEYS = ('id', 'title', 'metric', 'metric_label', 'unit', 'target_value', 'baseline', 'baseline_dates', 'started_on', 'deadline',
             'days_remaining', 'progress', 'is_active_plan', 'completed', 'notes')
PLAN_KEYS = ('goal', 'target_weight', 'goal_pace', 'protein_per_kg', 'daily_targets', 'weekly_activity_days')


def for_model(context):
    """The context as the coach model reads it. The full one stays for the checks and the AI log; the model
    gets the same records without what the app has no feature for (each goal's meal split, diet and meal
    pattern, water while it is off), the current measurements once instead of once per goal, and only the
    days of the last two weeks that have meals."""
    view = dict(context)
    tracking = context.get('goal_tracking')
    if isinstance(tracking, dict) and tracking.get('goals'):
        goals = []
        for goal in tracking['goals']:
            row = {key: goal[key] for key in GOAL_KEYS if goal.get(key) not in (None, '', [], {})}
            saved = goal.get('plan') or {}
            plan = {key: saved[key] for key in PLAN_KEYS if saved.get(key) not in (None, '', [], {})}
            if saved.get('targets_mode') == 'manual':
                plan['targets_mode'] = 'manual'  # set by hand: the automatic calculation does not replace them
            if water_on() and saved.get('water_target'):
                plan['water_target'] = saved['water_target']
            if plan:
                row['plan'] = plan
            goals.append(row)
        first = tracking['goals'][0]
        view['goal_tracking'] = {key: value for key, value in (
            ('selected_goal_id', tracking.get('selected_goal_id')), ('active_goal_id', tracking.get('active_goal_id')),
            ('current_metrics', first.get('current_metrics')), ('current_dates', first.get('current_dates')), ('goals', goals),
        ) if value not in (None, {}, [])}
    history = context.get('last_14_days')
    if isinstance(history, dict) and history.get('days'):
        view['last_14_days'] = {**history, 'days': [day for day in history['days'] if day.get('meals')]}
    return view


def recent_meal(meal):
    row = {'date': str(meal.date), 'time': meal.time, 'type': MEAL_NAMES.get(meal.meal_type, meal.meal_type), 'title': meal.title[:60],
           'kcal': r(meal.calories), 'protein': r(meal.protein), 'carbs': r(meal.carbs), 'fat': r(meal.fat)}
    return row


def goal_basis(user, today):
    """How the daily targets in force were set, as the settings screen explains them."""
    from ..models import GoalHistory
    row = GoalHistory.objects.filter(user=user, date__lte=today).order_by('-date', '-id').first()
    if row is None:
        return None
    details = row.details or {}
    basis = {'since': str(row.date), 'method': row.method}
    basis.update({key: details[key] for key in ('bmr', 'tdee', 'daily_adjustment', 'effective_pace', 'pace_limited', 'floor_applied',
                                                'protein_per_kg') if details.get(key) not in (None, False)})
    return basis


def water_on():
    from ..features import WATER_ENABLED
    return WATER_ENABLED


def water(user, profile, today):
    from ..models import WaterEntry
    if not water_on():
        return None
    drunk = sum(WaterEntry.objects.filter(user=user, date=today).values_list('amount', flat=True))
    if not profile.water_target and not drunk:
        return None  # water tracking is off
    return {'target_ml': profile.water_target or None, 'today_ml': drunk}


def day_log(user, today):
    from ..models import DayLog
    row = DayLog.objects.filter(user=user, date=today).first()
    if row is None or not (row.notes or row.complete):
        return None
    return {'note': row.notes, 'complete': row.complete}


def quality(meals, calories, days=1):
    """Saturated and trans fat against the daily limits and where the protein came from, as the
    nutrition panels show them; per day over a period."""
    from ..nutrition import fat_summary, period_nutrition
    if not meals or not days:
        return None
    fat = fat_summary(meals, calories)
    sources = period_nutrition(meals)['protein_sources']
    result = {}
    for key in ('saturated_fat', 'trans_fat'):
        value = fat['metrics'][key]['value']
        if value is not None:
            result[f'{key}_g'] = r(value / days, 1)
            if fat[f'{key[:-4]}_limit']:
                result[f'{key}_limit_g'] = fat[f'{key[:-4]}_limit']
    total = sum(sources.values())
    if total:
        result['protein_sources_pct'] = {key: r(value * 100 / total) for key, value in sources.items() if value}
    if days > 1:
        result['days'] = days
    return result or None


def habits(user, today, timeline=None):
    from ..features import HABITS_ENABLED
    if not HABITS_ENABLED:
        return []
    from ..habits import weekly_progress
    rows = list(PersonalGoal.objects.filter(user=user, completed=False).exclude(deadline__lt=today)[:12])
    progress = weekly_progress(user, rows, today, timeline=timeline)
    result = []
    for goal in rows:
        week = progress.get(str(goal.pk)) or {}
        row = {'id': str(goal.pk), 'title': goal.title, 'kind': goal.kind, 'target_days': goal.target_days,
               'this_week_met_days': week.get('met_days'), 'state': week.get('state'), 'streak_weeks': week.get('streak'),
               'deadline': str(goal.deadline) if goal.deadline else None}
        if goal.kind == 'custom':
            # Marked by hand (mark_habit): which days of this week are marked.
            row['marked_days'] = [d['date'] for d in week.get('days') or [] if d.get('met') is True]
        result.append(row)
    return result


def measurements(user, today):
    rows = WeightEntry.objects.filter(user=user, date__gte=today - timedelta(days=120), date__lte=today).order_by('-date')[:12]
    keys = ['weight', 'body_fat', 'muscle_mass', 'waist', 'hip', 'chest', 'arm', 'thigh', 'notes']
    return [{'date': str(row.date), **{k: getattr(row, k) for k in keys if getattr(row, k) not in (None, '')}} for row in rows]


# ---------- A meal the user writes to the coach ("Koçun ile ekle") ----------

def amount_label(unit, quantity, grams):
    """'1 kase (250 g)' for a household measure, '40 g' or '200 ml' for a weight or a drink."""
    from ..food_catalog import UNIT_LABELS
    if unit in ('g', 'ml'):
        return f'{grams:g} {unit}'
    return f'{quantity:g} {UNIT_LABELS.get(unit, unit)} ({grams:g} g)'


def eaten_label(food):
    from ..food_history import amount_of
    amount = amount_of(food)
    name = (food.get('name') or '')[:60]
    return f'{name} · {amount_label(*amount)}' if amount else name


def for_meal(user, slot=None, today=None):
    """What the coach knows that helps read a meal the user wrote: their notes and diet, the foods
    they have most with the amount they usually have, the last week's meals with their foods (for
    "her zamanki kahvaltım", "dünkü öğle yemeğinin aynısı") and their own foods. Only this user's
    records; small, as it goes with one meal rather than a conversation."""
    from ..food_catalog import catalog, user_food_entry
    from ..food_history import summary
    from ..models import CoachNote, UserFood
    today = today or timezone.localdate()
    profile, _ = Profile.objects.get_or_create(user=user)
    context = {'today': str(today), 'weekday': WEEKDAYS[today.weekday()], 'time': timezone.localtime().strftime('%H:%M')}
    if slot:
        context['meal_being_added'] = slot
    notes = [note.text for note in CoachNote.objects.filter(user=user)]
    if notes:
        context['coach_notes'] = notes
    health = profile.health_profile or {}
    diet = {key: health[key] for key in ('lactose_intolerance', 'gluten_free', 'allergies') if health.get(key)}
    if diet:
        context['diet'] = diet
    own = list(UserFood.objects.filter(user=user).order_by('-created_at')[:500])
    foods = {**catalog(), **{entry['key']: entry for entry in map(user_food_entry, own)}}
    history = summary(user)
    usual = []
    for food_key, times in sorted(history['counts'].items(), key=lambda row: -row[1]):
        if len(usual) >= USUAL_FOODS or times < 2:
            break
        if food_key not in foods:
            continue
        row = {'name': foods[food_key]['name'], 'times_in_120_days': times}
        amount = history.get('usual', {}).get(food_key)
        if amount:
            row['usual_amount'] = amount_label(amount['unit'], amount['quantity'], amount['grams'])
        usual.append(row)
    if usual:
        context['usual_foods'] = usual
    from .learning import choices, usual_choices
    chosen = usual_choices(choices(user))
    if chosen:
        context['usual_choices'] = chosen
    meals = Meal.objects.filter(user=user, status='eaten', date__range=(today - timedelta(days=MEAL_DAYS - 1), today))
    recent = []
    for meal in meals.order_by('-date', '-time', '-id')[:RECENT_MEALS]:
        days = (today - meal.date).days
        recent.append({'date': str(meal.date), 'day': 'bugün' if days == 0 else 'dün' if days == 1 else WEEKDAYS[meal.date.weekday()],
                       'type': meal.meal_type, 'time': meal.time, 'title': meal.title[:60],
                       'foods': [eaten_label(food) for food in meal.foods[:MEAL_FOODS]]})
    if recent:
        context['recent_meals'] = recent
    if own:
        context['own_foods'] = [row.name[:60] for row in own[:OWN_FOODS]]
    return context


# ---------- What the coach knows that reads a meal otherwise than the parser ----------

# Endings a note puts on a food's name: "Çayı şekersiz içerim", "çayımı", "ekmeğe", "yoğurdu". Not "-li" or
# "-siz", which make another word: "Kahveyi sütlü içer" is about coffee, not milk.
NOTE_ENDINGS = ('lari', 'leri', 'sini', 'sunu', 'imi', 'umu', 'ini', 'unu', 'lar', 'ler', 'yla', 'yle', 'dan', 'den', 'tan',
                'ten', 'nin', 'nun', 'la', 'le', 'yi', 'yu', 'ya', 'ye', 'si', 'su', 'ni', 'nu', 'na', 'ne', 'da', 'de', 'ta', 'te',
                'im', 'um', 'in', 'un', 'i', 'u', 'a', 'e')
SOFTENED = {'g': 'k', 'b': 'p', 'd': 't'}
# A diet decides the kind of a food named without one (meal_text rule 14): a lactose-intolerant user's milk, a
# gluten-free user's bread, a vegetarian's köfte. Said in Settings or to the coach; it rules out foods by what the
# catalog says they are made of (made_of).
DIETS = ((re.compile(r'\blaktoz'), 'lactose_intolerance', {'dairy', 'cheese'}),
         (re.compile(r'\b(?:gluten|colyak)'), 'gluten_free', {'bread', 'grain', 'wheat'}),
         (re.compile(r'\b(?:vejetaryen|vejeteryan|pesketaryen)'), None, {'meat', 'poultry', 'fish'}),
         (re.compile(r'\bvegan'), None, {'meat', 'poultry', 'fish', 'dairy', 'cheese', 'egg'}))
# What a prepared food the catalog has no recipe for may be made of: milk in a sweet, a drink or a pastry with
# animal protein, meat in a dish with it, wheat in any dish.
MAY_HOLD = (('dairy', {'sweet', 'drink', 'snack', 'sauce', 'bread', 'grain'}, True),
            ('meat', {'dish', 'fastfood', 'soup', 'snack'}, True),
            ('wheat', {'dish', 'fastfood', 'soup', 'sweet', 'snack'}, False))


def word_forms(word):
    """The word and what it is without one or two endings: "çayımı" → "çay", "ekmeğe" → "ekmek"."""
    forms, current = {word}, [word]
    for _ in range(2):
        current = [form[:-len(ending)] for form in current for ending in NOTE_ENDINGS
                   if form.endswith(ending) and len(form) - len(ending) >= 3]
        current += [stem[:-1] + SOFTENED[stem[-1]] for stem in current if stem[-1] in SOFTENED]
        forms.update(current)
    return forms


def named_in(note, name):
    """Whether a note, as its words and their forms, names this food name with an ending on its last word:
    "siyah çayı" names "siyah çay"."""
    words, forms = note
    *head, last = re.findall(r'[a-z]+', name) or ['']
    return any(words[i:i + len(head)] == head and last in forms[i + len(head)] for i in range(len(words) - len(head)))


def food_names(row):
    """What a note may call the food of a parser row: the record's names, and the user's own words for it that
    name a food by themselves ("peynir" in "beyaz peynir")."""
    from ..food_catalog import alias_index, catalog, normalized
    record = catalog().get(row['food'].get('food_key'))
    said = normalized(row.get('choice_query') or row['query']).split()
    return {*(record['search_terms'] if record else [normalized(row['food']['name'])]), *(word for word in said if word in alias_index())}


def made_of(key):
    """The catalog categories of what a food is made of: its own, those of the ingredients that make a real share of
    its recipe (verify.RECIPE_SHARE) and, for a prepared food without one, what it may hold (MAY_HOLD). The user's
    own food is what they entered."""
    from ..food_catalog import catalog
    from .verify import RECIPE_SHARE
    foods = catalog()
    food = foods.get(key)
    if food is None:
        return set()
    recipe = food.get('recipe') or ()
    total = sum(item['grams'] for item in recipe)
    kinds = {food['category'], *(foods[item['key']]['category'] for item in recipe if item['grams'] >= RECIPE_SHARE * total)}
    if not recipe:
        animal = food['protein_origin'] in ('animal', 'mixed')
        kinds.update(kind for kind, categories, of_animals in MAY_HOLD if food['category'] in categories and (animal or not of_animals))
    return kinds


def told_otherwise(user, reference):
    """The first food of the parser's reading that what the user told the coach decides, or None (meal_text rule 14):
    a note that names it ("Çayı şekersiz içerim" for "çay") or a diet that rules out what it is made of ("Laktoz
    intoleransı var" for "süt")."""
    from ..food_catalog import normalized
    from ..models import CoachNote
    texts = [normalized(text) for text in CoachNote.objects.filter(user=user).values_list('text', flat=True)]
    notes = [(words, [word_forms(word) for word in words]) for words in (re.findall(r'[a-z]+', text) for text in texts)]
    health = Profile.objects.filter(user=user).values_list('health_profile', flat=True).first() or {}
    ruled = set().union(*(kinds for pattern, field, kinds in DIETS if (field and health.get(field)) or any(map(pattern.search, texts))))
    for row in reference['items']:
        if row.get('status') == 'matched' and (any(named_in(note, name) for note in notes for name in food_names(row))
                                               or made_of(row['food'].get('food_key')) & ruled):
            return row['food']['name']
    return None
