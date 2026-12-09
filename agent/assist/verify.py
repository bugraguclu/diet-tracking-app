"""Check each AI food against our own food database and score how far to trust it.

For every ingredient the model names, the closest catalog (and user) foods are looked
up by name. For a meal written as text, the same words are also read by the deterministic
parser of "Metinle hesapla" (quick_entry); the food and grams it finds are the reference
for that ingredient, so both entry modes give the same result for the same words.
The confidence (see confidence.py) combines five checks:

    name match with the database food            25 %
    nutrient agreement for the same grams         35 %
    amount: grams against the database measure    25 %  (when the amount can be checked)
    energy consistency of the AI values (4/4/9)    5 %
    the model's own confidence                    10 %

The AI values are kept and marked as checked at or above the threshold, unless the nutrient check alone fails
(values for 100 g written for 150 g). Values below it, and
grams that disagree with the database measure for the amount written, first go back to the
model once (final=False lists them in `retry`); values that still disagree are replaced by the
database food at the model's grams (or the grams the user wrote). A household measure's grams are
never replaced, only marked. An amount the user did not write (the standard portion, or the amount
they usually have) is not asked about again while the model's grams are within half to twice of it
(ASSUMED_RANGE): the row is only marked. Without a name match the AI values stay, marked as unverified. Foods the parser found in the user's text but
the model left out are added from the database; a food the model wrote in other words is not (left_out). The user confirms every row before saving.
"""
import re
from . import confidence as trust
from .meal_review import compatible_foods
from ..food_catalog import (_term_score, catalog, food_item, normalized, public_food, search, served_in_pieces,
                            unit_grams, user_food_entry)

WEIGHTS = {'name': .25, 'nutrients': .35, 'amount': .25, 'energy': .05, 'model': .10}
NAME_MATCH = .6          # name score needed before a database food is considered the same food
NUTRIENTS_MATCH = .5     # nutrient agreement below which the values disagree with that food
UNMATCHED_CAP = .4       # confidence ceiling when nothing in the database matches
PAIR_MATCH = .8          # name score needed to pair an AI ingredient with a food the parser read in the text
AMOUNT_TOLERANCE = .15   # grams within ±15 % of the database measure agree
# An amount the user did not write is the database's standard portion or the amount they usually
# have: a guess as much as the model's. A model amount from half to twice of it is only marked for
# the user; asking the model again costs a provider call and it keeps its amount anyway.
ASSUMED_RANGE = (.5, 2)
BLOWUP = 2               # a fallback above 2× the AI energy and 2× one database portion is not applied
RAW_PENALTY = .3         # rank penalty for a raw catalog food when the model says the food is cooked
# A serving ("1 porsiyon", "1 tabak") is the database's assumed amount, not something the photo shows: the
# model's serving stays only when its grams are near one, any other measure from half to twice its grams.
SERVING_UNITS = ('porsiyon', 'tabak')
SERVING_FIT = (.8, 1.25)
MEASURE_FIT = (.5, 2)
# A skewer is a piece: the model's "3 şiş" is "3 adet" ("şişe", a bottle, is another word).
SKEWER = re.compile(r'\bsis\b')

# A note the model adds to a display name, e.g. “Zeytinyağı (pişirme)” or “Menemen (2 yumurtalı)”.
# A bracket that only names an ingredient stays, so “Makarna (yoğurtlu)” is still not plain pasta.
# “bardağı”, “kaşığı” and “yarısı” are amounts too (“Süt (su bardağı)”); “(yarım yağlı)” is a kind of milk.
NAME_NOTE = re.compile(r'\((?=[^)]*(?:\d|pisir|tarif|tahmin|varsay|gorun|porsiyon|adet|dilim|kase|tabak|barda[kg]|kasi[kg]|yarisi))[^)]*\)')


# “Ev yapımı keşkek” is the catalog's keşkek; the prefix only says who cooked it.
HOMEMADE = re.compile(r'^(?:ev yapimi|ev usulu|evde yapilmis)\s+')


def display_name(food):
    """The shown name without amount or preparation notes in brackets, a “homemade” prefix or an amount
    written into it (“Yarım porsiyon İskender”, “Mercimek çorbası 1 kase”)."""
    from ..quick_entry import LEADING, TRAILING
    name = NAME_NOTE.sub(' ', normalized(food.get('name') or '')).strip()
    lead = LEADING.match(name)
    if lead['quantity'] and lead['unit'] and lead['food']:
        name = lead['food']
    trail = TRAILING.match(name)
    if trail and trail['unit']:
        name = trail['food']
    return HOMEMADE.sub('', name)


def own_reading(food, extra=()):
    """The model's words read the way the parser reads the user's: (shown, named, reads_as).

    `shown` is the display name without an amount said in it ("Yarım ekmek" → "ekmek"), `named` the food it
    reads as exactly, `reads_as` every food the name or match_name reads as exactly, by key.
    """
    from ..quick_entry import named_reading
    shown = display_name(food)
    named, words = named_reading(shown, extra)
    head, comma, tail = shown.partition(',')
    if not named and comma:
        # The photo prompt asks for "Ad, nitelik" ("Kavun, dilimlenmiş"): the part before the comma is the food when
        # the rest only says how it was cut or cooked plainly, or names an ingredient of it ("Kısır, bulgur").
        found, head_words = named_reading(head, extra)
        if found and describes(tail, found):
            named, words = found, head_words
    # "Domates dilimi", "Kaşar peyniri dilimleri", "Sucuk parçası": a photo names the cut it sees, and the food is the
    # name before the cut word. A name that is a food as a whole ("Havuç dilimi", the baklava) stays that food unless
    # the model's values are those of the food before the cut word (carrot slices on a breakfast plate).
    head, _, last = shown.rpartition(' ')
    if head and last in PIECE_WORDS:
        cut, cut_words = named_reading(head, extra)
        if cut and (not named or cut['key'] != named['key'] and values_fit(food, cut) > values_fit(food, named)):
            named, words = cut, cut_words
    reads_as = {found['key']: found for found in (named, named_reading(food.get('match_name'), extra)[0]) if found}
    return (words if named else shown), named, reads_as


# Words after a comma that keep the food the same record: a cut, a plain cooking, a dressing. Frying or roasting
# ("kızarmış", "kavrulmuş") changes the record and is not here.
PLAIN_FORM = frozenset('dilim dilimi dilimlenmis dograma dogranmis kup kesilmis rendelenmis parca parcalar sade taze cig '
                       'pismis haslanmis haslama izgara firinda firin buharda sos sosu servis'.split())


# A cut or piece named after a food: "domates dilimi", "sucuk dilimleri", "peynir küpü", "ekmek parçası".
PIECE_WORDS = frozenset('dilim dilimi dilimleri parca parcasi parcalari kup kupu kupleri tane tanesi taneleri'.split())


def describes(tail, food):
    """Whether every word of `tail` is a plain form (PLAIN_FORM) or an ingredient of the food's recipe."""
    words = re.findall(r'[a-z]+', normalized(tail))
    parts = [food_words(item['name']) for item in food.get('recipe') or ()]
    return bool(words) and all(word in PLAIN_FORM or any(shared([word], part) for part in parts) for word in words)


def with_another_food(candidate, words, reads_as, extra=()):
    """Whether every name of the candidate that holds the model's words also names a food the model did not say:
    "yarım ekmek kokoreç" and "ekmek arası köfte" for "ekmek", "zeytinli poğaça" for "zeytin"; not "kepekli
    ekmek". A word made "with" a food ("şehriyeli pirinç pilavı", "kıymalı yumurta") is a kind of the model's
    dish, not another food."""
    from ..quick_entry import named_food
    own = food_words(words)

    def said(word, o):
        return same_word(word, o) or word in (o + 'li', o + 'lu')
    holding = [term for term in map(food_words, candidate['search_terms'])
               if own and all(any(said(word, o) for word in term) for o in own)]

    def another(word):
        if any(said(word, o) for o in own) or word.endswith(('li', 'lu')) and named_food(word[:-2], extra):
            return False
        found = named_food(word, extra)
        return bool(found) and found['key'] not in reads_as
    return bool(holding) and all(any(map(another, term)) for term in holding)


def distinct(foods):
    """A photo's foods with each food once. The vision model sometimes names a food twice or loops on a
    word ("Kavrulmuş haşlanmış haşlanmış haşlanmış …" sixteen times); a plate shows each food once."""
    seen, kept = set(), []
    for food in foods:
        name = display_name(food)
        words = re.findall(r'[a-z]+', name)
        if name in seen or any(words.count(word) >= 3 for word in words):
            continue
        if name:
            seen.add(name)
        kept.append(food)
    return kept


def as_written(foods, message):
    """A text meal's foods with a row the model wrote again word for word (same name and amount) kept only as
    often as the text names it, at least once: “peynirli krep yedim” is one crêpe, “çay, simit, çay” two teas.
    Without a text nothing says how often, and every row stays."""
    from ..quick_entry import split_parts
    parts = [normalized(part) for part in split_parts(message)] if message.strip() else []
    if not parts:
        return foods
    seen, kept = {}, []
    for food in foods:
        name = display_name(food)
        key = (name, food.get('grams'), food.get('calories'))
        said = sum(bool(name and re.search(rf'(?<!\w){re.escape(name)}', part)) for part in parts)
        if seen.get(key, 0) >= max(1, said):
            continue
        seen[key] = seen.get(key, 0) + 1
        kept.append(food)
    return kept


def looping(foods):
    """Whether a photo answer went round in a loop: three or more of its foods repeat, or three longer names
    start with the same two words ("Kavrulmuş haşlanmış mısır / patates / kabak"). One food written twice is
    a slip that distinct() corrects, not a loop."""
    starts = [words[:2] for words in (re.findall(r'[a-z]+', display_name(food)) for food in foods) if len(words) > 2]
    return len(foods) - len(distinct(foods)) >= 3 or any(starts.count(start) >= 3 for start in starts)


def threshold():
    return trust.threshold()


def name_score(queries, food):
    best = 0
    for query in queries:
        q = re.sub(r'\s+', ' ', re.sub(r'[^\w\s]', ' ', normalized(query))).strip()
        if not q:
            continue
        words = q.split()
        terms = (re.sub(r'\s+', ' ', re.sub(r'[^\w\s]', ' ', term)).strip() for term in food['search_terms'])
        best = max(best, max((_term_score(q, words, term) for term in terms), default=0))
    return min(1.0, best / 100)


def values_fit(food, candidate):
    """How well the model's values for its grams agree with the candidate's (nutrient_agreement), 0 without values."""
    try:
        grams = float(food['grams'])
        ai = {key: float(food[key]) for key in ('calories', 'protein', 'carbs', 'fat')}
    except (KeyError, TypeError, ValueError):
        return 0
    return nutrient_agreement(ai, database_values(candidate, grams))


def database_values(food, grams):
    per = food['per_100g']
    return {key: (per.get(key) or 0) * grams / 100 for key in ('calories', 'protein', 'carbs', 'fat')}


def nutrient_agreement(ai, db):
    """1 when the AI and database values for the same grams agree, falling to 0 as they diverge."""
    base = max(db['calories'], 40)
    energy_error = abs(ai['calories'] - db['calories']) / base
    macro_error = (4 * abs(ai['protein'] - db['protein']) + 4 * abs(ai['carbs'] - db['carbs'])
                   + 9 * abs(ai['fat'] - db['fat'])) / base
    return max(0.0, 1 - (.5 * min(1, energy_error / .45) + .5 * min(1, macro_error / .9)))


def energy_consistency(ai):
    expected = 4 * ai['protein'] + 4 * ai['carbs'] + 9 * ai['fat']
    if ai['calories'] < 15 and expected < 15:
        return 1.0
    return max(0.0, 1 - abs(ai['calories'] - expected) / max(ai['calories'], expected, 1) / .35)


def is_raw(candidate):
    return (candidate.get('cooking_state') == 'raw' or candidate['key'].endswith('_raw')
            or bool(re.search(r'\bcig\b', normalized(candidate['name']))))


def says_raw(food):
    """Whether the model says the food is uncooked: raw state, or “çiğ”, “kuru” or “pişmemiş” in its name."""
    return food.get('cooking_state') == 'raw' or bool(re.search(r'\b(?:cig|kuru|pismemis)\b', normalized(food.get('name') or '')))


def dish_score(food, candidate):
    """Name score against the dish the model named, not the plainer match_name it searched with."""
    return name_score([food['name']], candidate) if food.get('name') else 0


def candidates_for(food, extra):
    queries = [q for q in dict.fromkeys([food.get('match_name') or '', food.get('name') or '']) if q.strip()]
    found = {}
    for query in queries:
        for candidate in search(query, extra=extra, limit=5):
            found.setdefault(candidate['key'], candidate)
    return queries, list(found.values())


# Words that make another food of the same name: light milk is not whole milk, yogurt pasta is not plain pasta.
QUALIFIERS = ('light', 'yagsiz', 'az yagli', 'yarim yagli', 'tam yagli', 'sekersiz', 'yogurtlu', 'kiymali', 'domatesli',
              'soslu', 'vegan', 'glutensiz')
# Words that do not tell foods apart.
FILLER = {'ve', 'ile', 'bir', 'porsiyon', 'gram', 'g', 'ml', 'taze', 'pismis', 'orta', 'buyuk', 'kucuk'}


def qualifiers(text):
    return {word for word in QUALIFIERS if word in text}


def name_words(text):
    return set(re.findall(r'[a-z]+', text)) - FILLER


def identity_compatible(food, candidate, extra=(), read=False):
    """Whether the candidate can be the food the model named (`read`: the parser read the user's own words as it).

    A qualifier only the database name carries is the recipe the record assumes, not another food, when the
    record lists the model's very name among its own (“süt” for “Tam yağlı süt”, “yoğurtlu mantı” for
    “Mantı (yoğurtlu, tereyağı soslu)”) or when the user's words were read as this record. A qualifier the
    model said stays binding, and so does a raw record unless the model says the food is raw.
    """
    name, target = normalized(food.get('name', '')), normalized(candidate['name'])
    said, named = qualifiers(name), qualifiers(target)
    if said != named:
        terms = candidate['search_terms']
        listed = any(name_words(term) == name_words(name) for term in terms)
        covered = read and said <= named.union(*map(qualifiers, terms))
        if not (listed or covered):
            return False
    # A raw or dry record (“Tavuk göğsü (çiğ)”, “Şehriye (kuru)”) is the food only when the model says it is uncooked:
    # cooked şehriye has about a third of the dry record's energy. Without a cooked record the AI values stay.
    if is_raw(candidate) and not says_raw(food):
        return False
    methods = ('haslama', 'izgara', 'kizartma', 'firinda')
    declared_methods = {word for word in methods if word in name}
    target_methods = {word for word in methods if word in target}
    if declared_methods and target_methods and not declared_methods & target_methods:
        return False
    brands = {normalized(item['brand']) for item in [*catalog().values(), *extra] if item.get('brand')}
    explicit = {brand for brand in brands if brand and re.search(rf'(?<!\w){re.escape(brand)}(?!\w)', name)}
    if explicit and normalized(candidate.get('brand', '')) not in explicit:
        return False
    if candidate.get('brand') and normalized(candidate['brand']) not in name:
        return False
    # Unknown brands/recipe additions must survive even when match_name is generic.
    tokens = name_words(name)
    candidate_tokens = set(re.findall(r'[a-z]+', ' '.join(candidate['search_terms'])))
    # A compound ending is not an addition: “Köfte ekmeği” is the record's “köfte ekmek”.
    if not all(token in candidate_tokens or stem(token) in candidate_tokens for token in tokens):
        return False
    # The user's own words read as this record name it, even when the model shortens it: “mercimek” for “mercimek çorbası”.
    if not read and not names_the_record(name, candidate):
        return False
    # Plain chickpeas the model calls plant food are not "Nohut yemeği (etli)", though the record lists "nohut".
    origin, record_origin = food.get('protein_origin'), candidate.get('protein_origin')
    if not read and (origin, record_origin) in (('plant', 'animal'), ('plant', 'mixed'), ('animal', 'plant')):
        return False
    state = food.get('cooking_state')
    other = candidate.get('cooking_state')
    if state in ('raw', 'cooked') and other in ('raw', 'cooked') and state != other:
        return False
    return candidate.get('basis_unit', 'g') == 'g'  # AI grams cannot replace a volume label without density.


# Filler that says nothing in a record's name either (“pişmiş bulgur” is bulgur); “taze” and “orta” do there:
# “taze fasulye” is not “kuru fasulye”, “orta şekerli” is a coffee.
QUIET = FILLER - {'taze', 'orta'}


def names_the_record(name, candidate):
    """Whether the model's name names the record itself, not a dish it is only one ingredient of.

    One of the record's own names has to say nothing the model did not: “patlıcan” is not Şakşuka (“patlıcan şakşuka”)
    and “mantar” is not “Mantar çorbası”, while “süt” is “Tam yağlı süt”, which lists “süt”. A bracket is the recipe
    the record assumes (“Pirinç pilavı (tereyağlı)”), not part of its name. As in the word check, a compound ending
    is no word of its own: “köfte ekmeği” names “köfte ekmek”.
    """
    said = {stem(word) for word in re.findall(r'[a-z]+', name)} | QUIET
    names = ({stem(word) for word in re.findall(r'[a-z]+', re.sub(r'\([^)]*\)', ' ', term))}
             for term in candidate['search_terms'])
    return any(words - QUIET and words <= said for words in names)


# ---------- Amount: grams against the database measure ----------

def measure_of(amount_text, food):
    """(quantity, unit) the model wrote in amount_text ("1 porsiyon", "2 adet"), when the food has that measure."""
    from ..quick_entry import LEADING, UNIT_WORDS, amount
    text = SKEWER.sub('adet', normalized(amount_text or ''))
    text = re.sub(r'\b(?:yaklasik|tahminen|kadar|civari|orta boy|orta)\b', ' ', text).strip()
    found = LEADING.fullmatch(text)
    if not found or not found['unit']:
        return None
    unit = UNIT_WORDS.get(found['unit'])
    if unit in (None, 'g', 'kg', 'ml', 'l', 'cl', 'bardak'):
        return None  # a weight is the model's own estimate, not a database measure
    try:
        quantity = amount(found['quantity']) if found['quantity'] else 1
    except (ValueError, ZeroDivisionError):
        return None
    grams = unit_grams(food, unit)
    if not grams or not 0 < quantity <= 50:
        return None
    return quantity, unit, quantity * grams


def said_measure(amount_text, glass='su_bardagi'):
    """(quantity, unit) of the household measure the model estimated in ("1 kase", "6 tane"), so the meal
    shows "1 kase" rather than the grams behind it; "bardak" is `glass` (quick_entry.glass_unit). None for
    grams or for text without a measure."""
    from ..food_catalog import UNIT_LABELS
    from ..quick_entry import LEADING, UNIT_WORDS, amount
    text = SKEWER.sub('adet', normalized(amount_text or ''))
    text = re.sub(r'\b(?:yaklasik|tahminen|kadar|civari|boy|orta|buyuk|kucuk|iri|minik)\b', ' ', text)
    found = LEADING.fullmatch(re.sub(r'\s+', ' ', text).strip())
    if not found or not (found['unit'] or found['quantity'] and not found['food']):
        return None
    # "1 orta boy" is one of it.
    unit = {'bardak': glass, None: 'adet'}.get(UNIT_WORDS.get(found['unit']), UNIT_WORDS.get(found['unit']))
    if unit in (None, 'g', 'kg', 'ml', 'l', 'cl') or unit not in UNIT_LABELS:
        return None
    try:
        quantity = amount(found['quantity']) if found['quantity'] else 1
    except (ValueError, ZeroDivisionError):
        return None
    return (quantity, unit) if 0 < quantity <= (50 if found['unit'] else 20) else None


def with_said_measure(item, amount_text, candidate=None, photo=False, user_unit=None):
    """The ingredient counted in the measure the model said, its grams unchanged: a database food only in a
    measure it has ("1 kepçe" chicken is not one) and only when the grams fit it, half to twice the database's
    grams for one (80 g chickpeas is not "1 tabak" of 250 g) and a serving within a quarter of it (three skewers,
    270 g, are not "1 porsiyon" of 180 g; one skewer is not either); an estimate only from what the user wrote. The
    measure the user wrote (`user_unit`) stays whatever its grams. A photo's measure for a food the database
    lacks is the model's guess, and its grams stay."""
    from ..quick_entry import glass_unit
    measure = said_measure(amount_text, glass_unit(candidate, item.get('name')))
    if not measure or not item.get('grams') or item.get('unit'):
        return item
    quantity, unit = measure
    if candidate is None:
        if photo:
            return item
    else:
        one = unit_grams(candidate, unit)
        low, high = SERVING_FIT if unit in SERVING_UNITS else MEASURE_FIT
        if one is None or unit != user_unit and not low <= item['grams'] / quantity / one <= high:
            return item
    item.update(quantity=round(quantity, 6), unit=unit, unit_grams=round(item['grams'] / quantity, 6))
    return item


def catalog_measure(item, candidate):
    """An estimate in grams counted in one of the database food's own measures when it comes out round
    (150 g chicken is "1 porsiyon", 50 g bread "2 dilim"); otherwise its grams stay. A dish served in pieces
    is counted in whole pieces: 270 g şiş kebap is "3 adet", not "1,5 porsiyon"."""
    units = (candidate or {}).get('units') or {}
    if not units or item.get('unit') or not item.get('grams'):
        return item
    order = dict.fromkeys(u for u in (candidate.get('default_unit'), *units) if u in units)
    if served_in_pieces(candidate):
        count = item['grams'] / units['adet']
        if 1 <= round(count) <= 10 and abs(count - round(count)) <= .02:
            item.update(quantity=round(count), unit='adet', unit_grams=round(item['grams'] / round(count), 6))
            return item
        order.pop('adet')
    for unit in order:
        quantity = item['grams'] / units[unit]
        if .5 <= quantity <= 10 and abs(quantity * 2 - round(quantity * 2)) <= .04:
            quantity = round(quantity * 2) / 2
            item.update(quantity=quantity, unit=unit, unit_grams=round(item['grams'] / quantity, 6))
            break
    return item


def reference_source(reference):
    """'text' for an amount the user wrote, 'usual' for the amount they usually have, else 'default'."""
    return 'text' if reference['explicit'] else 'usual' if reference.get('usual') else 'default'


def amount_reference(food, candidate, reference):
    """The grams our database gives for this ingredient's amount, and where that came from."""
    if reference and candidate is reference['food']:
        return {'grams': reference['grams'], 'source': reference_source(reference),
                'text': reference['text'], 'unit': reference.get('unit'), 'quantity': reference.get('quantity')}
    if candidate is None:
        return None
    measure = measure_of(food.get('amount_text'), candidate)
    if measure:
        quantity, unit, grams = measure
        return {'grams': grams, 'source': 'measure', 'text': food.get('amount_text'), 'unit': unit, 'quantity': quantity}
    return None


def amount_check(ai_grams, ref, candidate):
    if not ref:
        return trust.check('amount', 'Miktar', None)
    score = trust.ratio_score(ai_grams, ref['grams'], .03 if ref.get('unit') in ('g', 'ml') else AMOUNT_TOLERANCE)
    if ref['source'] == 'usual':
        message = f'{candidate["name"]} için her zamanki miktarın {trust.fmt(ref["grams"], 0)} g; AI {trust.fmt(ai_grams, 0)} g dedi.'
        return trust.check('amount', 'Miktar', score, message, reference=round(ref['grams'], 1), source=ref['source'])
    said = f'“{ref["text"]}”' if ref['source'] in ('text', 'measure') and ref.get('text') else f'{candidate["name"]} porsiyonu'
    message = f'{said} veritabanında {trust.fmt(ref["grams"], 0)} g; AI {trust.fmt(ai_grams, 0)} g dedi.'
    return trust.check('amount', 'Miktar', score, message, reference=round(ref['grams'], 1), source=ref['source'])


# ---------- One ingredient ----------

def check(food, extra=(), reference=None, photo=False, final=True, asked=False):
    """The verification record for one AI ingredient (dict with the model's fields).

    `reference` is the parser's reading of the same words: {'food', 'grams', 'explicit', 'text'}. A dry reference
    (`dry`, from dry_references) is an uncooked measure: whatever the model calls the cooked dish and whatever grams it
    gives (dry or cooked weight), its energy is compared with the dry record at the grams the user measured.
    With `final` False, values or grams that disagree with the database are kept and listed in
    `retry` for the model to correct; the database is used only on the final round. `asked` says
    the model was already asked about these values once.
    """
    grams = float(food['grams'])
    ai = {key: float(food[key]) for key in ('calories', 'protein', 'carbs', 'fat')}
    shown, named, reads_as = own_reading(food, extra)
    queries, candidates = candidates_for(food, extra)
    dry = bool(reference and reference.get('dry'))
    basis = reference['grams'] if dry else grams  # grams the database values are compared at
    for found in (named, reference and reference['food']):
        if found and all(c['key'] != found['key'] for c in candidates):
            candidates.insert(0, found)
    if reads_as:
        # The model's words name their own food: a record that is that food with another one ("yarım ekmek
        # kokoreç" for "Yarım ekmek") is not what it wrote, unless the model's values are that record's.
        def agreement(candidate):
            return nutrient_agreement(ai, database_values(candidate, basis))
        as_read = max(map(agreement, reads_as.values()))
        candidates = [c for c in candidates if c['key'] in reads_as or (reference and c['key'] == reference['food']['key'])
                      or agreement(c) > as_read or not with_another_food(c, shown, reads_as, extra)]
    scored = []
    cooked = food.get('cooking_state') == 'cooked'
    for candidate in candidates:
        if not compatible_foods(food.get('name'), candidate['name']):
            continue
        # A generic match_name must not erase the dish's ingredients: yogurt
        # pasta is not plain pasta just because the model searched for pasta.
        name = min(name_score(queries, candidate), name_score([shown], candidate))
        read = reference is not None and candidate['key'] == reference['food']['key']
        if read:
            name = max(name, .9)  # the parser read the user's own words as this food
        if named and candidate['key'] == named['key']:
            name = max(name, .9)  # and the model's own words, the same way
        if read and dry:
            pass  # the user's words say the food was measured uncooked; the model's cooked name and state do not decide it
        elif not identity_compatible({**food, 'name': shown}, candidate, extra, read=read):
            name = 0.0
        agree = nutrient_agreement(ai, database_values(candidate, basis))
        rank = name * .6 + agree * .4 - (RAW_PENALTY if cooked and is_raw(candidate) else 0)
        scored.append((rank, name, agree, candidate, dish_score({**food, 'name': shown} if named else food, candidate)))
    # The parser's reading first; then the dish the model named ("Çılbır") before the generic
    # ingredient its match_name points to ("yumurta"); then name and nutrient agreement.
    scored.sort(key=lambda row: (-(reference is not None and row[3]['key'] == reference['food']['key'] and row[1] >= NAME_MATCH),
                                 -(round(row[4], 1) if row[4] >= NAME_MATCH else 0), -row[0]))
    scored = [row[:4] for row in scored]
    energy = energy_consistency(ai)
    model = float(food.get('confidence') if food.get('confidence') is not None else .5)
    named_rows = [row for row in scored if row[1] >= NAME_MATCH]
    matched = named_rows[0] if named_rows else None
    if matched and matched[2] < NUTRIENTS_MATCH and not (reference and matched[3]['key'] == reference['food']['key']):
        # Plain boiled bulgur is "Haşlanmış bulgur", not the "Bulgur pilavı" the bare name reads as: among the records the
        # name allows, one whose values agree is the food. The user's own words read as a record keep it.
        matched = next((row for row in named_rows if row[2] >= NUTRIENTS_MATCH), matched)
    checks = []
    if matched:
        _, name, agree, candidate = matched
        if reference and candidate['key'] == reference['food']['key']:
            reference = {**reference, 'food': candidate}
        ref = amount_reference(food, candidate, reference)
        # The model's grams may be the cooked weight of a dry measure: only the energy is comparable.
        amount = trust.check('amount', 'Miktar', None) if dry else amount_check(grams, ref, candidate)
        if photo and amount['score'] is not None and ref['source'] != 'text':
            amount['weight'] = .5  # a visual estimate may be right where a standard portion is not
        checks += [
            trust.check('name', 'Ad', name, None if name >= .8 else f'Ad, veritabanındaki “{candidate["name"]}” ile tam eşleşmiyor.',
                        weight=WEIGHTS['name']),
            trust.check('nutrients', 'Besin değerleri', agree,
                        None if agree >= NUTRIENTS_MATCH else f'Değerler veritabanındaki “{candidate["name"]}” ile uyuşmuyor.', weight=WEIGHTS['nutrients']),
            {**amount, 'weight': amount['weight'] * WEIGHTS['amount']},
        ]
    else:
        name = agree = 0.0
        candidate, ref, amount = None, None, trust.check('amount', 'Miktar', None)
        checks.append(trust.check('name', 'Ad', 0, 'Veritabanında karşılığı bulunamadı.', weight=0))
    checks += [
        trust.check('energy', 'Kalori–makro tutarlılığı', energy,
                    None if energy >= .6 else 'AI’nın kalori ve makro değerleri birbiriyle tutarsız.', weight=WEIGHTS['energy']),
        trust.check('model', 'Modelin kendi güveni', model, weight=WEIGHTS['model']),
    ]
    if candidate:
        record = trust.combine(checks)
    else:
        record = trust.combine(checks, cap=UNMATCHED_CAP)
        record['score'] = round(min(UNMATCHED_CAP, .25 * energy + .15 * model), 2)
        record['needs_review'] = True
    limit = record['threshold']
    # Grams the user wrote ("150 g") win over the model. A household measure ("1 porsiyon") that the
    # model weighed differently from our database is not replaced: the row is marked for the user.
    amount_off = ref is not None and not dry and amount['level'] != 'ok' and (not photo or ref['source'] == 'text')
    written = amount_off and ref['source'] == 'text' and ref.get('unit') in ('g', 'ml')
    # A photo's grams stay, but not against the model's own count: "1 adet" lahmacun is not 400 g when one is 140 g.
    counted = (photo and not dry and ref is not None and ref['source'] == 'measure' and ref.get('unit') == 'adet'
               and ref['grams'] > 0 and not MEASURE_FIT[0] <= grams / ref['grams'] <= MEASURE_FIT[1])
    # Values that disagree with the database at the model's own grams (the amount aside). A failed nutrient check
    # counts on its own: a sure name and the model's own confidence must not keep 100 g values written for 150 g.
    values_off = candidate is not None and (agree < NUTRIENTS_MATCH or
                                            trust.combine([c for c in checks if c['key'] != 'amount'])['score'] < limit)
    # Written amounts, the model's own measure ("1 kase") and far-off guesses still go back to the model.
    assumed_near = (amount_off and ref['source'] in ('default', 'usual') and ref['grams'] > 0
                    and ASSUMED_RANGE[0] <= grams / ref['grams'] <= ASSUMED_RANGE[1])
    retry = [] if final else [message for message in (
        values_off and (f'{food.get("name")}: {round(ai["calories"])} kcal. Kullanıcı “{ref["text"]}” yazdı, bu pişmemiş ölçü; '
                    f'veritabanındaki “{candidate["name"]}” {trust.fmt(basis, 0)} g için {round(database_values(candidate, basis)["calories"])} '
                    'kcal. Kalori bu kuru ölçüden gelir, pişmiş ağırlıktan ya da pişmiş 100 g değerinden değil.' if dry else
                    f'{food.get("name")}: {round(ai["calories"])} kcal / {trust.fmt(grams, 0)} g; veritabanındaki '
                    f'“{candidate["name"]}” aynı gram için {round(database_values(candidate, grams)["calories"])} kcal.'),
        amount_off and not assumed_near and f'{food.get("name")}: {amount["message"]}') if message]
    if retry:
        values_off = written = False  # the model gets one more try before the database is used
    decision = ('database' if candidate and (values_off or written or counted) else
                'ai_checked' if candidate else 'ai_unverified')
    used_grams = ref['grams'] if written or counted or (dry and decision == 'database') else grams
    # A fallback that would multiply the energy ("2 yumurtalı omlet" read as two omelettes) is not trusted
    # either: the AI values stay and the row is marked for the user to check.
    blown_up = False
    if decision == 'database' and used_grams != grams:
        fallback_kcal = database_values(candidate, used_grams)['calories']
        portion = unit_grams(candidate, candidate.get('default_unit') or 'porsiyon') or 100
        if fallback_kcal > BLOWUP * max(ai['calories'], 1) and fallback_kcal > BLOWUP * database_values(candidate, portion)['calories']:
            blown_up, decision, used_grams = True, 'ai_checked', grams
    if decision == 'database':
        record['fallbacks'] = [trust.fallback('calories', 'Besin değerleri', round(ai['calories'], 1),
                                              round(database_values(candidate, used_grams)['calories'], 1), 'database')]
        if used_grams != grams:
            record['fallbacks'].insert(0, trust.fallback('grams', 'Miktar', round(grams, 1), round(used_grams, 1), 'measure' if counted else 'text'))
    warning = None
    if decision == 'database':
        warning = (f'{amount["message"]} Yazdığın miktar kullanıldı.' if written and not values_off else
                   f'{amount["message"]} Adet sayısı kullanıldı; miktarı kontrol et.' if counted and not values_off else
                   f'AI {round(ai["calories"])} kcal tahmin etti; {"yeniden denemede de " if asked else ""}veritabanındaki “{candidate["name"]}” ile '
                   f'uyuşmadı, veritabanı değeri kullanıldı. Miktarı kontrol et.')
    elif decision == 'ai_unverified':
        warning = 'Veritabanında karşılığı yok; bu AI tahmini. Değerleri kontrol et.'
    elif amount_off and not retry:
        warning = f'{amount["message"]} AI miktarı bırakıldı; kontrol et.'
    if blown_up:
        warning = (f'{amount["message"]} Veritabanı miktarı {round(fallback_kcal)} kcal ederdi; bir porsiyonun iki katından fazla '
                   'olduğu için AI değeri bırakıldı. Miktarı kontrol et.')
    review = decision != 'ai_checked' or blown_up or bool(amount_off and not retry) or bool(retry)
    return {
        **record, 'score_kind': 'heuristic_match', 'calibrated': False,
        'delta': {k: round(v - ai[k], 1) for k, v in database_values(candidate, basis).items()} if candidate else None,
        'confidence': record['score'], 'decision': decision, 'needs_review': review,
        'values_from': 'database' if decision == 'database' else 'ai', 'retry': retry,
        'scores': {'name': round(name, 2), 'nutrients': round(agree, 2), 'amount': amount['score'],
                   'energy': round(energy, 2), 'model': round(model, 2)},
        'candidate': {'key': candidate['key'], 'name': candidate['name'],
                      'values': {k: round(v, 1) for k, v in database_values(candidate, basis).items()}} if candidate else None,
        'amount': {'ai': round(grams, 1), 'reference': round(ref['grams'], 1), 'source': ref['source'], 'text': ref.get('text'),
                   'used': round(used_grams, 1)} if ref else None,
        # Database foods the user can swap in with one tap.
        'alternatives': [public_food(row[3]) for row in scored[:3] if decision != 'database' or row[3] is not candidate],
        'ai_values': {'name': food.get('name'), 'grams': grams, **{k: round(v, 1) for k, v in ai.items()},
                      'fiber': food.get('fiber')},
        'warning': warning,
        '_food': candidate, '_grams': used_grams, '_reference': ref,
    }


def ai_ingredient(food):
    """An AI ingredient in the shape meal_values accepts."""
    item = {key: food.get(key) for key in ('name', 'grams', 'calories', 'protein', 'carbs', 'fat', 'fiber',
                                          'protein_origin', 'quality', 'cooking_state', 'cooking_method')}
    item = {k: v for k, v in item.items() if v is not None or k == 'fiber'}
    item.setdefault('protein_origin', 'unknown')
    item.setdefault('quality', 'unknown')
    item['source'] = 'AI tahmini'
    item['data_quality'] = {'amount_method': 'estimated', 'nutrient_method': 'estimated', 'verification': 'unverified'}
    return item


# ---------- The user's own words, read without AI ----------

def text_references(message, user=None, extra=(), usual=None):
    """Foods the deterministic parser found in the text, each with its grams and whether the amount was written.

    `usual` (food_key -> {'unit', 'quantity', 'grams'}, food_history.summary) is the amount the user usually
    has: for a food written without an amount it replaces the database's standard portion as the reference."""
    from ..quick_entry import parse_reference_description
    from ..services import APIError
    if not (message or '').strip():
        return []
    try:
        parsed = parse_reference_description(message, user)
    except APIError:
        return []
    foods = {**catalog(), **{food['key']: food for food in extra}}
    references = []
    for row in parsed['items']:
        key = (row.get('food') or {}).get('food_key')
        if row.get('status') != 'matched' or row.get('match') != 'exact' or key not in foods:
            references.append({'food': None, 'text': row['text'], 'words': food_words(row.get('query'))})
            continue
        reference = {'food': foods[key], 'grams': row['food']['grams'], 'explicit': not row.get('amount_assumed'),
                     'text': row['text'], 'unit': row['food'].get('unit') or 'g', 'quantity': row['food'].get('quantity'),
                     'words': food_words(row.get('query')), 'used': False}
        habit = (usual or {}).get(key)
        if habit and not reference['explicit']:
            household = habit['unit'] not in ('g', 'ml')
            reference.update(grams=habit['grams'], unit=habit['unit'] if household else 'g',
                             quantity=habit['quantity'] if household else habit['grams'], usual=True)
        references.append(reference)
    return references


# ---------- A dry or raw measure the user wrote ----------

# “80 gram kuru makarnayı haşlayıp”, “yarım su bardağı pirinçten pilav yaptım”: the amount is the uncooked food, whatever
# the model calls the dish. Its energy is the dry record's for that amount; cooking adds water, not energy.
STATE_WORD = r'(?:kuru|cig|pismemis)'
# “pirinçten pilav”, “mercimekten çorba yaptım”: the food a dish was made from. “tavuktan yedim” is only a share of it.
MADE_FROM = re.compile(r'[dt][ae]n$')
COOKED_INTO = re.compile(r'(?:pilav|corba|lapa|yap(?:tim|tik|ip)|pisir(?:dim|dik|ip)|hasla(?:dim|dik|yip)|kavur(?:dum|duk|up))\b')
# “… yarısını yedim”: how much of the cooked dish was eaten is not the measure the user wrote.
SHARE_EATEN = re.compile(r'\b(?:yarisini|yarisi|birazini|bir kismini|ceyregini|ucte birini)\b')


def dry_names():
    """Name → raw catalog record for every name a raw or dry record goes by, without its state words (“pirinç” for
    “Pirinç (kuru, pişmemiş)” and “kuru pirinç”). Records without a brand come first. Only the data says a record is
    uncooked: “Çiğ köfte” is a dish, not raw köfte."""
    names = {}
    for candidate in sorted(catalog().values(), key=lambda item: bool(item.get('brand'))):
        uncooked = candidate.get('cooking_state') == 'raw' or candidate['key'].endswith('_raw')
        if not uncooked or candidate.get('basis_unit', 'g') != 'g':
            continue
        for term in [candidate['name'], *candidate['search_terms']]:
            base = re.sub(rf'\b{STATE_WORD}\b', ' ', re.sub(r'\([^)]*\)', ' ', normalized(term)))
            base = re.sub(r'\s+', ' ', re.sub(r'[^\w\s]', ' ', base)).strip()
            if len(base) >= 3:
                names.setdefault(base, candidate)
    return names


def dry_references(message):
    """Uncooked foods the user measured in the text, each with the grams of that measure and the words that pair it
    with the model's dish: the food's own name and the dish it was made into (“pilav”)."""
    from ..quick_entry import QUANTITY, UNIT_PATTERN, UNIT_WORDS, amount
    text = normalized(message or '')
    if not text or SHARE_EATEN.search(text):
        return []
    names = dry_names()
    pattern = re.compile(rf'(?<!\w)(?P<quantity>{QUANTITY})\s*(?P<unit>{UNIT_PATTERN})\s+(?P<state>{STATE_WORD}\s+)?'
                         rf'(?P<food>{"|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))})'
                         rf'(?P<suffix>\w*)(?:\s+(?P<next>\w+))?')
    references = []
    for found in pattern.finditer(text):
        unit = UNIT_WORDS[found['unit']]
        made_into = bool(MADE_FROM.search(found['suffix']) and found['next'] and COOKED_INTO.match(found['next']))
        if not (found['state'] or made_into):
            continue
        candidate = names[found['food']]
        try:
            quantity = amount(found['quantity'])
        except (ValueError, ZeroDivisionError):
            continue
        per_unit = {'g': 1, 'kg': 1000}.get(unit) or unit_grams(candidate, unit)
        if not per_unit or not 0 < quantity * per_unit <= 2000:
            continue
        end = found.end('suffix')
        words = [found['food']] + ([found['next']] if made_into and not re.match(r'yap|pisir|hasla|kavur', found['next']) else [])
        # `dry_words` pair it with the model's dish (pairs_with_dry); `words` place it among the parts of the text (left_out).
        references.append({'food': candidate, 'grams': quantity * per_unit, 'explicit': True, 'text': text[found.start():end],
                           'unit': 'g' if unit == 'kg' else unit, 'quantity': quantity * 1000 if unit == 'kg' else quantity,
                           'used': False, 'dry': True, 'dry_words': words, 'words': food_words(' '.join(words))})
    return references


def pairs_with_dry(food, reference):
    """Whether the model's food is the dish the user's dry measure went into: its name says the food or the dish."""
    said = re.findall(r'[a-z]+', normalized(f'{food.get("name") or ""} {food.get("match_name") or ""}'))
    return any(all(any(word.startswith(stem) for word in said) for stem in stems.split())
               for stems in reference['dry_words'])


def pick_reference(food, references, extra=()):
    """The food the parser read in the user's text that this AI ingredient is, or None.

    Either the model's name scores as that food's name, or the model's own words read as that very food
    the way the parser reads the user's: "Yarım ekmek arası köfte" and "köfte ekmeği" are the 255 g
    sandwich of "yarım ekmek arası köfte". A name with more in it ("Kaşarlı köfte ekmek") is not that food.
    Words that read as another food are that food, not the one whose name begins with them: "Ekmek" at bread's
    values is the bread of the sandwich. Only the model's values can say it wrote the user's food short:
    "Mercimek" at soup values is the "mercimek çorbası" the user wrote, not boiled lentils.
    A dry measure the user wrote (dry_references) pairs only with the dish it went into.
    """
    for reference in references:
        if (reference.get('dry') and not reference['used'] and pairs_with_dry(food, reference)
                and compatible_foods(food.get('name'), reference['food']['name'])):
            reference['used'] = True
            return reference
    queries = [q for q in dict.fromkeys([food.get('match_name') or '', food.get('name') or '']) if q.strip()]
    open_references = [r for r in references if r['food'] is not None and not r['used'] and not r.get('dry')]
    shown, _, reads_as = own_reading(food, extra) if open_references else (None, None, {})
    if reads_as:
        grams = float(food['grams'])
        ai = {key: float(food[key]) for key in ('calories', 'protein', 'carbs', 'fat')}

        def agreement(candidate):
            return nutrient_agreement(ai, database_values(candidate, grams))
        as_read = max(map(agreement, reads_as.values()))
    best, best_score = None, PAIR_MATCH
    for reference in open_references:
        if not compatible_foods(food.get('name'), reference['food']['name']):
            continue
        if reads_as and reference['food']['key'] not in reads_as and agreement(reference['food']) <= as_read:
            continue  # the model's words and values are another food's
        score = name_score(queries, reference['food'])
        if reference['food']['key'] in reads_as and identity_compatible({**food, 'name': shown}, reference['food'], extra):
            score = 1.0
        if score >= best_score:
            best, best_score = reference, score
    if best is not None:
        best['used'] = True
    return best


def reference_item(reference):
    """The food the parser read in the user's text, at the amount it read, as a draft ingredient."""
    measured = reference.get('quantity') and reference['unit'] not in (None, 'g', 'ml')
    return (food_item(reference['food'], reference['grams'], reference['quantity'], reference['unit']) if measured
            else food_item(reference['food'], reference['grams']))


def missing_record(reference, message=None, label='Atlanan besin'):
    """A food the user wrote that the model left out, added from the database."""
    grams = reference['grams']
    record = trust.combine([trust.check('coverage', label, 0.0,
                                        message or f'AI “{reference["text"]}” yazdığını atlamıştı; veritabanından eklendi.')])
    record['fallbacks'] = [trust.fallback('food', 'Besin', None, reference['food']['name'], 'database')]
    return {
        **record, 'confidence': record['score'], 'decision': 'database', 'needs_review': True, 'added': True,
        'scores': {'name': 1.0, 'nutrients': None, 'amount': None, 'energy': None, 'model': None},
        'candidate': {'key': reference['food']['key'], 'name': reference['food']['name'],
                      'values': {k: round(v, 1) for k, v in database_values(reference['food'], grams).items()}},
        'amount': {'ai': None, 'reference': round(grams, 1), 'source': reference_source(reference),
                   'text': reference['text'], 'used': round(grams, 1)},
        'alternatives': [], 'ai_values': {'name': None, 'grams': None, 'calories': None, 'protein': None, 'carbs': None, 'fat': None, 'fiber': None},
        'warning': message or f'“{reference["text"]}” AI yanıtında yoktu; veritabanından eklendi.',
    }


# ---------- Foods the model left out ----------

# Words that say how much, how or in what state a food was eaten, not which food it is.
NOT_FOOD = frozenset((
    've', 'ile', 'bir', 'biraz', 'yarim', 'yarisi', 'tam', 'az', 'yagli', 'yagsiz', 'sade', 'light', 'sekersiz', 'tuzsuz',
    'haslanmis', 'haslama', 'izgara', 'kizartma', 'kizarmis', 'firinda', 'pismis', 'cig', 'kuru', 'taze', 'ev', 'yapimi',
    'usulu', 'buyuk', 'kucuk', 'orta', 'boy', 'arasi', 'porsiyon', 'adet', 'dilim', 'kase', 'tabak', 'bardak', 'bardagi',
    'kasik', 'kasigi', 'yemek', 'yemegi'))
# A food the user wrote is one part of a dish the model wrote when it carries a real share of the dish's recipe.
RECIPE_SHARE = .1


def food_words(text):
    """The words of a name that say which food it is: "Haşlanmış yulaf (1 kase)" → ["yulaf"]."""
    words = re.findall(r'[a-z]+', NAME_NOTE.sub(' ', normalized(text or '')))
    return list(dict.fromkeys(word for word in words if word not in NOT_FOOD))


def stem(word):
    """The name without the compound ending Turkish adds to it: çorbası → çorba, ayranı → ayran, ekmeği → ekmek."""
    for ending in ('si', 'su', 'i', 'u'):
        base = word[:-len(ending)]
        if word.endswith(ending) and len(base) >= 3:
            return base[:-1] + {'g': 'k', 'b': 'p', 'd': 't'}.get(base[-1], base[-1])
    return word


def same_word(a, b):
    return a == b or stem(a) == b or a == stem(b) or stem(a) == stem(b)


def shared(words, other):
    """How many of `words` the other name has too."""
    return sum(any(same_word(word, o) for o in other) for word in words)


def naming(part, food, candidate):
    """(strength, share) of how plainly a model ingredient names a part of the user's text; strength 0 when it does not.

    The part's own words count ("Sade ayran" has "ayran"), and so does a name our database knows its food
    by ("Yulaf ezmesi" for "1 kase yulaf"). The same database food is the plainest of all.
    """
    reference = part['food']
    if reference is not None and candidate is not None and candidate['key'] == reference['key']:
        return len(part['words']) + 10, 1.0
    names = [words for words in (food_words(food.get('name')), food_words(food.get('match_name'))) if words]
    strength = max((shared(part['words'], words) for words in names), default=0)
    share = strength / len(part['words']) if part['words'] else 0
    for term in reference['search_terms'] if reference is not None else ():
        term = food_words(term)
        if term and any(shared(term, words) == len(term) for words in names):
            strength = max(strength, len(term))
    return strength, share


def base_key(key):
    return key.removesuffix('_raw')


def holds(food, candidate, reference, written, dishes):
    """The model cooked a food the user wrote on its own into this dish: "Sütlü yulaf ezmesi" holds
    "1 su bardağı süt", as does our recipe "Sütlü yulaf lapası". Not when the user wrote that dish
    too ("1 bardak süt ve 1 sütlü kahve"): then the separate food is a second one."""
    if reference['words']:
        head = stem(reference['words'][-1])
        dish_words = {head + 'li', head + 'lu'}
        names = {*food_words(food.get('name')), *food_words(food.get('match_name'))}
        if names & dish_words and not written & dish_words:
            return True
    recipe = (candidate or {}).get('recipe') or ()
    return candidate is not None and candidate['key'] not in dishes and any(
        base_key(item['key']) == base_key(reference['food']['key']) for item in recipe)


def part_of(candidate, reference):
    """The model wrote the user's dish as its ingredients: "Yumurta" and "Sivri biber" for menemen."""
    recipe = reference['food'].get('recipe') or ()
    total = sum(item['grams'] for item in recipe)
    return candidate is not None and any(
        base_key(item['key']) == base_key(candidate['key']) and item['grams'] >= RECIPE_SHARE * total for item in recipe)


def recipe_part(food, candidate, item):
    """The model's ingredient is this ingredient of a recipe: the same database food, a name of it in the model's
    words ("Patlıcan" for the fried eggplant of şakşuka, "Kıyma" for raw mince) or, for fat, any cooking fat."""
    record = catalog().get(item['key'])
    if record is None:
        return False
    if candidate is not None and (base_key(candidate['key']) == base_key(item['key'])
                                  or candidate.get('category') == record.get('category') == 'fat'):
        return True
    words = food_words(display_name(food)) or food_words(food.get('match_name'))
    return bool(words) and any(shared(words, food_words(term)) == len(words) for term in record['search_terms'])


def item_energy(item):
    record = catalog().get(item['key'])
    return (record['per_100g'].get('calories') or 0) * item['grams'] / 100 if record else 0


def written_as_parts(references, foods, candidates, paired):
    """[(reference, owner, parts)]: a dish the user wrote that the model also wrote as its ingredients.

    "1 porsiyon şakşuka" answered with "Patlıcan" and "Zeytinyağı" is the şakşuka: those rows are its parts, not
    more food. `owner` is the model's own row for the dish, if it wrote one ("Mercimek" for the soup); without it
    one part must carry a real share of the recipe's energy (the water of a soup carries none). A part the user wrote on its own is not folded: the "ekmek"
    of "menemen ve ekmek" is paired with its own text, and an ingredient that names another part of the text
    belongs there.
    """
    free = [index for index, reference in enumerate(paired) if reference is None]
    folds = []
    for reference in references:
        recipe = (reference['food'] or {}).get('recipe') or ()
        if not recipe:
            continue
        owner = next((index for index, paired_with in enumerate(paired) if paired_with is reference), None)
        energy = {id(item): item_energy(item) for item in recipe}
        total = sum(energy.values()) or 1
        parts, share = [], 0.0
        for index in free:
            if any(part is not reference and naming(part, foods[index], candidates[index])[0] for part in references):
                continue
            items = [item for item in recipe if recipe_part(foods[index], candidates[index], item)]
            if items:
                parts.append(index)
                share = max(share, *(energy[id(item)] / total for item in items))
            elif owner is None and naming(reference, foods[index], candidates[index])[0]:
                owner = index  # the dish in the model's own words, though no database food matched it
        if parts and (owner is not None or share >= RECIPE_SHARE):
            folds.append((reference, owner, parts))
    return folds


def dish_record(reference, names):
    """The dish the user wrote, from the database, in place of the ingredients the model wrote it as."""
    message = f'AI “{reference["text"]}” yerine malzemelerini yazmıştı ({", ".join(names)}); yemek veritabanından alındı.'
    return {**missing_record(reference, message, 'Malzemeleriyle yazılan yemek'), 'added': False, 'folded': names}


def left_out(references, foods, candidates, paired):
    """The foods of the text no ingredient of the model accounts for: the ones it really left out.

    An ingredient paired with a food by name (pick_reference) accounts for it. Every other ingredient
    belongs to the part of the text it names best, which may be a part our parser could not read: the
    model wrote the user's food in other words ("Sade ayran", "Haşlanmış yulaf", "Yarım ekmek arası köfte"),
    so adding it from the database would count it twice. A food is accounted for, too, when the model
    cooked it into a dish or wrote the user's dish as its ingredients.
    """
    free = [index for index, reference in enumerate(paired) if reference is None]
    placed = set()
    for index in free:
        best, best_score = None, (0, 0, False)
        for part in references:
            # On a tie, a food nothing accounts for yet.
            score = (*naming(part, foods[index], candidates[index]), part['food'] is not None and not part['used'])
            if score[0] and score > best_score:
                best, best_score = part, score
        if best is not None:
            placed.add(index)
            if best['food'] is not None:
                best['used'] = True
    written = {word for part in references for word in part['words']}
    dishes = {part['food']['key'] for part in references if part['food'] is not None}
    missing = []
    for reference in references:
        if reference['food'] is None or reference['used'] or reference.get('add') is False:
            continue
        if any(holds(food, candidate, reference, written, dishes) for food, candidate in zip(foods, candidates)):
            continue
        if any(part_of(candidates[index], reference) for index in free if index not in placed):
            continue
        missing.append(reference)
    return missing


def own_foods(user):
    """The user's own foods, shaped like catalog foods."""
    if user is None:
        return []
    from ..models import UserFood
    return [user_food_entry(row) for row in UserFood.objects.filter(user=user).order_by('pk')[:500]]


def database_option(food, extra=()):
    """A generic dish's other likely kind ("Kıymalı makarna" for "makarna"): the model names it, the
    database values it at the amount written ("1 tabak" in that dish's own plate, or the model's grams).
    None when the database has no such dish: an option is never shown with values nobody checked."""
    queries, candidates = candidates_for(food, extra)
    named = {**food, 'name': display_name(food)}
    best = None
    for candidate in candidates:
        if not compatible_foods(food.get('name'), candidate['name']):
            continue
        # The option's amount is a household measure or the model's grams (ml for a drink), so a
        # volume-labelled food is compatible here, unlike for AI values in check().
        if not identity_compatible(named, {**candidate, 'basis_unit': 'g'}, extra):
            continue
        name = min(name_score(queries, candidate), name_score([named['name']], candidate))
        rank = (round(dish_score(food, candidate), 1), name)
        if name >= NAME_MATCH and (best is None or rank > best[0]):
            best = (rank, candidate)
    grams = float(food.get('grams') or 0)
    if best is None or grams <= 0:
        return None
    candidate = best[1]
    measure = measure_of(food.get('amount_text'), candidate)
    item = food_item(candidate, measure[2], measure[0], measure[1]) if measure else food_item(candidate, grams)
    return {'status': 'matched', 'text': food['name'], 'query': candidate['name'], 'match': 'database', 'food': item,
            'catalog': public_food(candidate)}


def verify_foods(foods, user=None, message='', photo=False, final=True, add_missing=True, asked=False, usual=None):
    """Ingredients ready for a draft, each with its verification record, and a meal summary.

    `message` is what the user wrote (the meal text, or the description sent with a photo).
    Without `add_missing` (a dish's alternatives) foods of the text the model left out are not added.
    `usual` is the amount the user usually has of a food (see text_references).
    """
    foods = distinct(foods) if photo else as_written(foods, message)
    extra = own_foods(user)
    references = text_references(message, user, extra, usual)
    for dry in dry_references(message):
        # The parser read the same measure (“60 g kuru şehriye”): it is that reference, now known to be uncooked.
        same = next((r for r in references if r['food'] is not None and r['food']['key'] == dry['food']['key']
                     and r['grams'] == dry['grams']), None)
        if same:
            same.update(dry=True, dry_words=dry['dry_words'])
        else:
            references.append({**dry, 'add': False})  # a dish the model named otherwise is not added a second time
    items, records, candidates, paired = [], [], [], []
    for food in foods:
        reference = pick_reference(food, references, extra)
        record = check(food, extra, reference, photo=photo, final=final, asked=asked)
        candidate, grams, ref = record.pop('_food'), record.pop('_grams'), record.pop('_reference')
        # Grams the user wrote stay grams; otherwise the amount is said in a measure (verify.with_said_measure).
        said_grams = ref is not None and ref.get('unit') in ('g', 'ml') and ref['source'] == 'text'
        user_unit = ref.get('unit') if ref is not None and ref['source'] == 'text' else None
        candidates.append(candidate)
        paired.append(reference)
        if record['decision'] == 'database':
            measured = ref is not None and grams == ref['grams'] and ref.get('quantity') and ref.get('unit') not in (None, 'g', 'ml')
            item = food_item(candidate, grams, ref['quantity'], ref['unit']) if measured else food_item(candidate, grams)
            item['data_quality']['amount_method'] = 'estimated' if not measured or ref['source'] == 'default' else 'household'
            if not measured and not said_grams:
                catalog_measure(with_said_measure(item, food.get('amount_text'), candidate, user_unit=user_unit), candidate)
        else:
            item = ai_ingredient(food)
            if not said_grams:
                catalog_measure(with_said_measure(item, food.get('amount_text'), candidate, photo=photo, user_unit=user_unit), candidate)
        if food.get('amount_text'):
            record['amount_text'] = food['amount_text']
        if food.get('assumptions'):
            record['assumptions'] = food['assumptions']
        items.append(item)
        records.append(record)
    if not photo and add_missing:
        # A dish the user wrote that the model also wrote as its ingredients is counted once, as the dish.
        foods, folded = list(foods), {}
        for reference, owner, parts in written_as_parts(references, foods, candidates, paired):
            names = [foods[index].get('name') for index in parts]
            reference['used'] = True
            if owner is None:
                folded[parts[0]] = reference_item(reference), dish_record(reference, names)
                foods[parts[0]], candidates[parts[0]], paired[parts[0]] = {}, reference['food'], reference
            else:
                note = f'AI ayrıca malzemelerini de yazmıştı ({", ".join(names)}); yemeğin içinde sayıldı.'
                records[owner] = {**records[owner], 'needs_review': True, 'folded': names,
                                  'warning': ' '.join(filter(None, [records[owner].get('warning'), note]))}
            folded.update({index: None for index in parts if index not in folded})
        keep = [index for index in range(len(foods)) if folded.get(index, True) is not None]
        items = [folded[index][0] if index in folded else items[index] for index in keep]
        records = [folded[index][1] if index in folded else records[index] for index in keep]
        foods, candidates, paired = ([values[index] for index in keep] for values in (foods, candidates, paired))
        # Foods written in the text that the model dropped: our parser read them, so they are not lost.
        for reference in left_out(references, foods, candidates, paired):
            reference['used'] = True
            items.append(reference_item(reference))
            records.append(missing_record(reference))
    return items, summary(records, items)


def summary(records, items):
    weights = [max(float(item.get('calories') or 0), 1) for item in items]
    merged = trust.merge(records, weights)
    return {
        'score_kind': 'heuristic_match', 'calibrated': False,
        'confidence': merged['score'] or 0, 'score': merged['score'], 'threshold': threshold(),
        'counts': {key: sum(r['decision'] == key for r in records) for key in ('ai_checked', 'database', 'ai_unverified')},
        'needs_review': sum(r['needs_review'] for r in records),
        'added': sum(bool(r.get('added')) for r in records),
        'fallbacks': merged['fallbacks'],
        # What to ask the model to correct before the database is used (verify_foods with final=False).
        'retry': [message for r in records for message in r.get('retry') or []],
        'items': records,
    }


# ---------- Meal title ----------

# Words a meal title adds to its foods without naming one: "Tavuklu kısır tabağı", "Karışık salata".
TITLE_WORDS = frozenset('salata tabak kase ogun menu karisik yemek porsiyon sepet kahvalti ogle aksam'.split())
TITLE_PARTS = 3
TITLE_SHARE = .1  # a row named in the title carries at least a tenth of the meal's energy


def turkish_lower(text):
    return text.replace('I', 'ı').replace('İ', 'i').lower()


def title_name(name):
    """A row's name as a title part: without notes in brackets or what follows a comma ("Tavuk göğsü, ızgara")."""
    return re.sub(r'\s*\([^)]*\)', '', name or '').split(',')[0].strip()


def title_holds(title, rows, extra=()):
    """Whether the model's title names the meal's rows: every food word of it is a row's food ("Tavuklu kısır"
    for chicken and kısır), or it is a database dish the verified rows are ingredients of ("Menemen" written as
    eggs, tomato and pepper). "Türk salatası" for grilled chicken, couscous and chickpeas is neither."""
    from ..quick_entry import named_food
    words = [word for word in food_words(title) if word not in PLAIN_FORM and not any(same_word(word, w) for w in TITLE_WORDS)]
    if not words:
        return False
    names = [word for food, record, candidate in rows
             for name in (food.get('name'), (record.get('ai_values') or {}).get('name'), (candidate or {}).get('name'))
             for word in food_words(name)]

    def named(word):
        return any(same_word(word, name) or word in (name + 'li', name + 'lu') for name in names)
    if all(map(named, words)):
        return True
    dish = named_food(title, extra)
    checked = [(food, candidate) for food, record, candidate in rows if record['decision'] != 'ai_unverified' and candidate]
    return bool(dish and dish.get('recipe') and len(checked) >= 2 and all(
        candidate['key'] == dish['key'] or any(recipe_part(food, candidate, item) for item in dish['recipe'])
        for food, candidate in checked))


def meal_title(title, items, records, extra=()):
    """The title of a meal draft. The model's own title stays only when it names the rows (title_holds); otherwise the
    title is the rows that carry a real share of the meal's energy, largest first, checked or not: "Tavuk göğsü,
    kısır ve nohut". Cooking fat, sauces and drinks are the meal's extras, not its name."""
    rows = [(item, record, catalog().get((record.get('candidate') or {}).get('key') or '')) for item, record in zip(items, records)]
    if title and title_holds(title, rows, extra):
        return title
    total = sum(float(item.get('calories') or 0) for item in items) or 1
    main = [row for row in rows if (row[2] or {}).get('category') not in ('fat', 'sauce', 'drink')] or rows
    main.sort(key=lambda row: -float(row[0].get('calories') or 0))
    named = [row for row in main if float(row[0].get('calories') or 0) >= TITLE_SHARE * total] or main[:1]
    parts = list(dict.fromkeys(name for name in (title_name(row[0].get('name')) for row in named) if name))[:TITLE_PARTS]
    if not parts:
        return title
    parts = [parts[0]] + [turkish_lower(part) for part in parts[1:]]
    return (parts[0] if len(parts) == 1 else ', '.join(parts[:-1]) + ' ve ' + parts[-1])[:160]
