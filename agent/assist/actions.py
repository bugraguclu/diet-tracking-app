"""Shared by the coach's tools (assist/tools.py): labels, number formatting, reading the
user's words, and sending a change through the endpoint the app's own form uses.

`apply` is for the cards the coach proposed before it had tools: such a card is applied
once, when the user taps it, with the request stored when it was proposed; it expires
after a day.
"""
import json
import re
from datetime import timedelta
from django.test import RequestFactory
from django.utils import timezone
from ..body_limits import HEIGHT_MAX, HEIGHT_MIN, WEIGHT_MAX, WEIGHT_MIN
from ..services import APIError

EXPIRES = timedelta(hours=24)
PLAN_AHEAD = timedelta(days=60)
MONTHS = ['Ocak', 'Şubat', 'Mart', 'Nisan', 'Mayıs', 'Haziran', 'Temmuz', 'Ağustos', 'Eylül', 'Ekim', 'Kasım', 'Aralık']
SEX = {'female': 'Kadın', 'male': 'Erkek', 'unspecified': 'Belirtilmedi'}
ACTIVITY = {'low': 'Hareketsiz', 'light': 'Az hareketli', 'moderate': 'Orta hareketli', 'high': 'Çok hareketli',
            'very_high': 'Sporcu / ağır iş'}  # as the profile form (frontend/src/format.js)
MEAL_TYPES = {'breakfast': 'Kahvaltı', 'lunch': 'Öğle', 'dinner': 'Akşam', 'snack': 'Ara öğün'}
# What the model reads a meal type as; it repeats what it reads ("10 zeytini snack olarak kaydettim").
MEAL_NAMES = {'breakfast': 'kahvaltı', 'lunch': 'öğle yemeği', 'dinner': 'akşam yemeği', 'snack': 'ara öğün'}
MEAL_CLOCK = {'breakfast': '08:30', 'lunch': '13:00', 'dinner': '19:30', 'snack': '16:00'}
PROFILE = {  # key: (label, unit, minimum, maximum, integer)
    'height': ('Boy', 'cm', HEIGHT_MIN, HEIGHT_MAX, False), 'weight': ('Kilo', 'kg', WEIGHT_MIN, WEIGHT_MAX, False),
    'age': ('Yaş', '', 18, 100, True), 'weekly_activity_days': ('Haftalık spor', 'gün', 1, 7, True),
    'water_target': ('Su hedefi', 'ml', 0, 10000, True), 'protein_per_kg': ('Kilo başına protein', 'g', .8, 2.4, False),
}
MEASURES = {'weight': ('Kilo', 'kg'), 'body_fat': ('Yağ oranı', '%'), 'muscle_mass': ('Kas kütlesi', 'kg'),
            'waist': ('Bel', 'cm'), 'hip': ('Kalça', 'cm'), 'chest': ('Göğüs', 'cm'), 'arm': ('Kol', 'cm'), 'thigh': ('Bacak', 'cm')}
MACROS = [('calories', 'Kalori', 'kcal'), ('protein', 'Protein', 'g'), ('carbs', 'Karbonhidrat', 'g'), ('fat', 'Yağ', 'g'), ('fiber', 'Lif', 'g')]


NUMBER = re.compile(r'(?<![\d.,])\d+(?:[.,]\d+)?')


def n(value, digits=0):
    if value is None:
        return '—'
    value = round(float(value), digits)
    whole, _, fraction = f'{abs(value):,.{digits}f}'.partition('.')
    result = whole.replace(',', '.') + (',' + fraction.rstrip('0') if fraction.rstrip('0') else '')
    return ('-' if value < 0 else '') + result


def long_date(value):
    return f'{value.day} {MONTHS[value.month - 1]}' + (f' {value.year}' if value.year != timezone.localdate().year else '')


def macro_line(values):
    parts = [f'{n(values["calories"])} kcal'] if values.get('calories') else []
    parts += [f'{label[0]} {n(values[key])} g' for key, label, _ in MACROS[1:4] if values.get(key) is not None]
    if values.get('fiber'):
        parts.append(f'Lif {n(values["fiber"])} g')
    return ' · '.join(parts)


# ---------- An ingredient as a person names it ----------
# Grams are the catalog's arithmetic: nobody knows an egg is 50 g. Amounts are said in the
# measure the user said ("2 adet", "1 çay bardağı"), as the meal screens show them
# (frontend format.js amountLabel); grams only when the user gave grams or the food has no
# household measure.
PARTS = ((.5, 'yarım'), (.25, 'çeyrek'))
QUALIFIER = re.compile(r'\s*\([^)]*\)')


def how_many(quantity):
    """'2', '1,5', 'yarım': a count of a household measure as it is said."""
    quantity = float(quantity)
    return next((word for value, word in PARTS if abs(quantity - value) < .001), n(quantity, 2))


def amount_label(food):
    """'2 adet', 'yarım dilim', '200 g', '1,5 litre'."""
    from ..food_catalog import UNIT_LABELS
    unit, quantity = food.get('unit'), food.get('quantity')
    if unit and unit not in ('g', 'ml') and quantity is not None:
        return f'{how_many(quantity)} {UNIT_LABELS.get(unit, unit)}'
    grams = float(food.get('grams') or 0)
    liquid = food.get('basis_unit') == 'ml' or unit == 'ml'
    if grams >= 1000:
        return f'{n(grams / 1000, 2)} {"litre" if liquid else "kg"}'
    return f'{n(grams, 0 if grams >= 10 else 1)} {"ml" if liquid else "g"}'


def food_name(food, said=''):
    """A catalog food without the qualifier that tells catalog entries apart: "Çay", not "Çay
    (şekersiz)" next to the sugar the user took with it, as the meal title names it (quick_entry.auto_title).
    An entry for several names ("Kola / gazlı içecek") is called what the user called it in `said`
    ("kola", "gazoz"). The user's own foods and AI estimates keep the name they were given."""
    from ..food_catalog import catalog, normalized
    from ..quick_entry import UNIT_WORDS
    name = food.get('name') or ''
    key = str(food.get('food_key') or '')
    if not key or key.startswith('user:'):
        return name
    short = QUALIFIER.sub('', name).strip() or name
    if ' / ' in short and said:
        words = f' {normalized(said)} '
        # "Kutu kola" names the can, not the drink.
        aliases = [alias for alias in (catalog().get(key) or {}).get('aliases', []) if f' {normalized(alias)} ' in words
                   and not set(normalized(alias).split()) & set(UNIT_WORDS)]
        if aliases:
            alias = max(aliases, key=len)
            return {'i': 'İ', 'ı': 'I'}.get(alias[0], alias[0].upper()) + alias[1:]
    return short


def numbers_in(text_):
    return [float(x.replace(',', '.')) for x in NUMBER.findall(text_ or '')]


WORD = re.compile(r'[^\W\d_]{3,}')
UNITS = {'bir', 'iki', 'yarım', 'tane', 'adet', 'dilim', 'kase', 'tabak', 'bardak', 'kaşık', 'porsiyon', 'avuç', 'gram', 'ile', 'yedim', 'içtim'}


def words_of(text_):
    return {w for w in WORD.findall((text_ or '').lower()) if w not in UNITS}


def foods_from_user(description, turn):
    """Whether a food in the description is one the user wrote (a 4-letter stem, for Turkish
    suffixes). A meal only the model came up with, e.g. from a meal name in the records, is not made."""
    heard = {w[:4] for text_ in turn.get('said', ()) for w in words_of(text_)}
    return any(w[:4] in heard for w in words_of(description))


# ---------- Changing data the way the app's form does ----------

def call(user, view, method, data, **kwargs):
    """The view's answer to this request as if the user's form had sent it."""
    request = RequestFactory().generic(method, '/', json.dumps(data), content_type='application/json')
    request.user = user
    response = view(request, **kwargs)
    body = json.loads(response.content or b'{}')
    if response.status_code >= 400:
        error = body.get('error') or {}
        raise APIError(error.get('message') or 'Değişiklik uygulanamadı.', response.status_code, error.get('code') or 'invalid')
    return body


# ---------- Applying a card ----------

def applied_result(user, action, mark):
    from .tools import changed_since
    return {'refresh': True, 'undo': {'changes': changed_since(user, mark)},
            'args': (action.result or {}).get('args', {})}


def apply(user, action):
    from .. import views
    from . import views as ai_views
    payload, kind = action.payload, action.kind
    modern = '_base' in payload
    if modern:
        from . import proposals
        proposals.validate(user, payload)
        from .tools import last_change
        mark = last_change(user)
    if kind == 'set_goal':
        if payload.get('profile'):
            call(user, views.profile, 'PUT', payload['profile'])
        call(user, ai_views.goal_apply, 'POST', payload['goal'])
        return applied_result(user, action, mark) if modern else {'refresh': True}
    if kind == 'set_targets':
        call(user, views.goals, 'PUT', payload['goals'])
        return applied_result(user, action, mark) if modern else {'refresh': True}
    if kind == 'update_profile':
        call(user, views.profile, 'PUT', payload['profile'])
        return applied_result(user, action, mark) if modern else {'refresh': True}
    if kind == 'add_measurement':
        call(user, views.measurements, 'POST', payload)
        return applied_result(user, action, mark) if modern else {'refresh': True}
    if kind == 'add_habit':
        body = call(user, views.personal_goals, 'POST', payload)
        return {'refresh': True, 'habit': body.get('goal', {}).get('id')}
    if kind == 'log_meal':
        body = call(user, views.meals, 'POST', payload)
        return {'refresh': True, 'meal': body['meal']['id'], 'date': payload['date']}
    raise APIError('Bu öneri uygulanamıyor.', 400, 'action_unknown')
