"""One confidence score for every AI answer we can check against our own data.

A feature turns an AI answer into checks. Each check compares one thing the model said
with something known without the model: the food database, the user's own words read by
our deterministic parsers, the user's records, the app's own calculations or a safe range.
A check scores 0–1 and has a weight; the confidence is their weighted mean. A `hard` check
that fails means the value is wrong or unsafe and caps the confidence below the threshold,
whatever else agrees. Checks with nothing to compare (score None) are listed but not counted.

Below the threshold the feature uses our own value where it has one (database values, the
parsed text, the previous record) and asks the user to confirm. The same record is returned
with the result, written to the AI log and read by the AI report, so production and the
evaluation runs judge an answer the same way.

Record (JSON; shared by every feature and the frontend):
    {"score": .82, "threshold": .65, "needs_review": false, "verified": true,
     "checks": [{"key": "amount", "label": "Miktar", "score": .4, "weight": 1, "level": "fail",
                 "message": "AI 150 g dedi; veritabanında 1 porsiyon 200 g.", "hard": false}],
     "reasons": ["AI 150 g dedi; veritabanında 1 porsiyon 200 g."],
     "fallbacks": [{"field": "grams", "label": "Miktar", "ai": 150, "used": 200, "source": "database"}]}

Other features build their checks with `check()` and `combine()`; numbers an assistant
states about the user's records are checked with `check_claims()` and a list of `Fact`s.
"""
import math
import re
from dataclasses import dataclass

LEVEL_OK, LEVEL_WARN = .8, .5
HARD_CAP = .35          # a contradicted or unsafe value never stays above this
NUMBER = re.compile(r'(?<![\d.,])\d+(?:[.,]\d+)?')


def threshold():
    from .client import setting
    try:
        return float(setting('AI_CONFIDENCE_THRESHOLD', setting('AI_MATCH_THRESHOLD', .65)))
    except (TypeError, ValueError):
        return .65


def level_of(score):
    if score is None:
        return 'none'
    return 'ok' if score >= LEVEL_OK else 'warn' if score >= LEVEL_WARN else 'fail'


def check(key, label, score, message=None, *, weight=1.0, hard=False, **extra):
    """One comparison. `message` says what disagrees; it is shown only when the check is not ok."""
    score = None if score is None else round(max(0.0, min(1.0, float(score))), 2)
    return {'key': key, 'label': label, 'score': score, 'weight': weight, 'level': level_of(score),
            'message': message, 'hard': bool(hard), **extra}


def combine(checks, *, limit=None, cap=None, fallbacks=()):
    """The confidence record for these checks. `cap` bounds the score (e.g. nothing matched)."""
    limit = threshold() if limit is None else limit
    counted = [c for c in checks if c['score'] is not None and c['weight'] > 0]
    score = None
    if counted:
        score = sum(c['score'] * c['weight'] for c in counted) / sum(c['weight'] for c in counted)
        if any(c['hard'] and c['level'] == 'fail' for c in counted):
            score = min(score, HARD_CAP)
        if cap is not None:
            score = min(score, cap)
        score = round(score, 2)
    return {
        'score': score, 'threshold': limit, 'verified': bool(counted), 'score_kind': 'heuristic_match', 'calibrated': False,
        'needs_review': score is not None and score < limit or any(c.get('review') for c in checks),
        'coverage': {'checked': len(counted), 'unverified': sum(c['score'] is None for c in checks)},
        'checks': checks,
        'reasons': [c['message'] for c in checks if c['message'] and (c['level'] in ('warn', 'fail') or c.get('review'))],
        'fallbacks': list(fallbacks),
    }


def merge(records, weights=None, *, limit=None):
    """One record for several (e.g. the ingredients of a meal), weighted by `weights`."""
    limit = threshold() if limit is None else limit
    pairs = [(r, w) for r, w in zip(records, weights or [1] * len(records)) if r and r.get('score') is not None]
    score = round(sum(r['score'] * w for r, w in pairs) / (sum(w for _, w in pairs) or 1), 2) if pairs else None
    return {'score': score, 'threshold': limit, 'verified': bool(pairs), 'score_kind': 'heuristic_match', 'calibrated': False,
            'needs_review': any(r.get('needs_review') for r in records if r),
            'reasons': [m for r in records if r for m in r.get('reasons') or []],
            'fallbacks': [f for r in records if r for f in r.get('fallbacks') or []]}


def fallback(field, label, ai, used, source):
    return {'field': field, 'label': label, 'ai': ai, 'used': used, 'source': source}


# ---------- Comparing numbers ----------

def numbers(text):
    """Every number written in the text, with a decimal comma read as a point."""
    return [float(n.replace(',', '.')) for n in NUMBER.findall(text or '')]


def said(value, nums, scale=(1,), tolerance=.05):
    """True when the value is one of the numbers, or one times a scale (1,65 m → 165 cm), within `tolerance` of the value's unit."""
    return value is not None and any(abs(n * s - value) <= tolerance for n in nums for s in scale)


def ratio_score(ai, reference, tolerance=.15, zero_at=1.0):
    """1 while ai is within ±tolerance of the reference, falling to 0 at a factor of 2**zero_at."""
    if ai is None or reference is None:
        return None
    if reference <= 0 or ai <= 0:
        return 1.0 if abs(ai - reference) < 1e-9 else 0.0
    gap = abs(math.log(ai / reference))
    low, high = math.log(1 + tolerance), math.log(2) * zero_at
    return max(0.0, 1 - max(0.0, gap - low) / (high - low)) if high > low else float(gap <= low)


def closeness(ai, reference, allowed):
    """1 within `allowed`, 0 at three times it."""
    if ai is None or reference is None:
        return None
    gap = abs(ai - reference)
    return 1.0 if gap <= allowed else max(0.0, 1 - (gap - allowed) / (2 * allowed))


def fmt(value, digits=1):
    if value is None:
        return '—'
    value = round(float(value), digits)
    return (f'{value:g}' if value != int(value) else str(int(value))).replace('.', ',')


# ---------- Numbers an assistant states about the user's records ----------

@dataclass(frozen=True)
class Fact:
    """A value from the user's records and the words that make a sentence about it.

    `unit` is kcal, g, kg, cm, % or dk. `pattern` is the keyword ("kalan", "ortalama") that
    must occur in the same list item as the number, or at the head of the list a bare item
    ("protein 104 g") continues. `requires` must stand next to the number in that item
    ("60 g protein", "protein 60 g"), and `exclude` rules the clause out ("öğün" in "600 kcal'lik
    bir öğün"). `yields` rules the fact out where that word speaks too ("Kalan hedefin: 1280 kcal"
    is what is left, not the daily goal). `role` is 'current' or 'target' for a weight: "80 kg'dan"
    is never a target and "70 kg'ya" never the current weight. A `today` fact holds today's
    records (what is left, what was eaten): after the reply turns to another day ("13 Ekim'de",
    "dün") it is not checked until the reply comes back to today.
    """
    key: str
    label: str
    value: float
    unit: str
    pattern: str
    requires: str = ''
    exclude: str = ''
    tolerance: float = .05      # relative
    floor: float = 0            # absolute allowance, e.g. 15 kcal for rounding
    reach: int = 40             # characters between the keyword and the number
    yields: str = ''
    role: str = ''
    today: bool = False


UNITS = {'kcal': 'kcal', 'kalori': 'kcal', 'kkal': 'kcal', 'g': 'g', 'gr': 'g', 'gram': 'g', 'kg': 'kg', 'kilo': 'kg',
         'cm': 'cm', '%': '%', 'yüzde': '%', 'dk': 'dk', 'dakika': 'dk'}
THOUSANDS = re.compile(r'\d{1,3}(?:\.\d{3})+')
CLAIM = re.compile(r'(?<![\d.,])(?P<n>\d{1,3}(?:\.\d{3})+(?![\d,])|\d+(?:[.,]\d+)?)\s*'
                   r'(?P<u>kalori|gram|kilo(?!met)|dakika|(?:kcal|kkal|gr|g|kg|cm|dk)(?![a-zçğıöşü])|%)',
                   re.I)
PERCENT_FIRST = re.compile(r'(?:%|yüzde)\s*(?P<n>\d+(?:[.,]\d+)?)', re.I)
CLAUSE_END = re.compile(r'[.;!?](?=\s|$)|\n')
QUOTED = re.compile(r'"[^"\n]*"|“[^”\n]*”|«[^»\n]*»')
RANGE_BEFORE = re.compile(r'\d\s*[–—-]\s*$')
RANGE_AFTER = re.compile(r'\s*[–—-]\s*\d')
# "-57 kcal": a minus that touches the number and follows no digit or word is its sign, not a range or a list dash.
MINUS = re.compile(r'(?<![\w.,])[-−]$')


def clause_around(text, start, end):
    """(left, right) of the clause holding text[start:end]: "1450 kcal kaldı; 150 g tavuk" holds two claims.
    A colon does not end one: in "Kalan: 1450 kcal" the word and the number make one claim."""
    left = max([m.end() for m in CLAUSE_END.finditer(text, 0, start)], default=0)
    right = next((m.start() for m in CLAUSE_END.finditer(text, end)), len(text))
    return left, right


# A list inside a clause: "protein 104 g, karbonhidrat 161 g ve lif 22 g (5 kg vermek)". A comma
# between digits is a decimal comma ("68,4 kg"), not the end of an item.
ITEM_END = re.compile(r'(?<!\d),|,(?!\d)|\s+ve\s+|[()]')
# "80 kg'dan 70 kg'ya", "80 kilodan 70 kiloya": where a weight starts and where it goes.
FROM_WEIGHT = re.compile(r"['’]?[dt][ae]n\b")
TO_WEIGHT = re.compile(r"['’]?y?[ae]\b")
NUTRIENT = re.compile(r'protein|karbonhidrat|yağ|lif\b|lifi')
LIST_VERB = re.compile(r'\b(?:kaldı|kalıyor|kalmış|kalan|aldın|yedin|tükettin|içtin)\W*$')
# What a bare item ("protein 104 g", "- Kalori: 1270 kcal") holds besides its number.
BARE_WORDS = re.compile(r'\b(?:kcal|kkal|kalori\w*|gr|g|gram|kg|kilo|cm|dk|dakika|yüzde|protein\w*|karbonhidrat\w*'
                        r'|yağ\w*|lif\w*|de|da|ise|yaklaşık)\b')


def list_items(clause):
    """[(start, end, in_parentheses)] of the items of the clause's list."""
    items, start, aside = [], 0, False
    for found in ITEM_END.finditer(clause):
        items.append((start, found.start(), aside))
        start = found.end()
        aside = {'(': True, ')': False}.get(found.group(), aside)
    items.append((start, len(clause), aside))
    return items


def bare(item):
    rest = BARE_WORDS.sub(' ', re.sub(r'[\d.,%]+', ' ', item))
    return not re.search(r'[^\W\d_]', rest)


def item_at(items, start):
    return next((i for i, (a, b, _) in enumerate(items) if a <= start < b), len(items) - 1)


def item_scope(clause, start):
    """The words that speak about the number at clause[start]: its item, and for a bare item the list before it."""
    items = list_items(clause)
    index = item_at(items, start)
    a, b, aside = items[index]
    if aside or not bare(clause[a:b]):
        return clause[a:b]
    return ' '.join(clause[x:y] for x, y, other in items[:index + 1] if not other)


def nearest_fact(facts, unit, clause, start, end, tail=''):
    """The facts the number at clause[start:end] may state, and whether the match is sure.

    The number's own list item decides: its nutrient word ("protein 104 g", "104 g protein")
    and its keyword. "protein 104 g, karbonhidrat 161 g" holds two claims; a word of the next
    item never names this number. A bare item without a keyword continues the list it is part of:
    in "Kalan: 1450 kcal, 60 g protein" the 60 is what is left too. A bracketed aside never does.
    `tail` is the text after the number's unit, read for a weight's direction ("80 kg'dan").
    Returns ([], False) when nothing fits; more than one fact means the words do not decide.
    A match from a list head over an item with other words, or from a direction alone, is not sure.
    """
    items = list_items(clause)
    index = item_at(items, start)
    a, b, aside = items[index]
    item = clause[a:b]
    role = 'current' if FROM_WEIGHT.match(tail) else 'target' if TO_WEIGHT.match(tail) else ''
    fits, named = [], {}
    for fact in facts:
        if fact.unit != unit or fact.exclude and re.search(fact.exclude, clause) or role and fact.role and fact.role != role:
            continue
        if fact.requires:
            # The word must stand next to the number in its own item: "60 g protein" / "proteinin 60 g".
            near = [m for m in re.finditer(fact.requires, item) if start - a - 14 <= m.start() < end - a + 18]
            if not near:
                continue
            named[fact] = min(abs(m.start() - (start - a)) for m in near)
        fits.append(fact)
    if named:
        # Two nutrient words in one item: the nearest one names the number.
        nearest = min(named.values())
        fits = [fact for fact in fits if named.get(fact, nearest) == nearest]

    # The verb that ends a list ("…, 93 g protein ve 35 g yağ kaldı") speaks for the items before it
    # when only bare items stand between and the last one is a bare item with that verb.
    closing = ''
    if not aside and index < len(items) - 1:
        last_start, last_end, last_aside = items[-1]
        verb = LIST_VERB.search(clause[last_start:last_end])
        if not last_aside and verb and bare(clause[last_start:last_start + verb.start()]) and all(
                not other and bare(clause[x:y]) for x, y, other in items[index + 1:-1]):
            closing = clause[last_start:last_end]

    def keyed(text_, at=None):
        # A keyword with another number between it and this one names that number: in "hedefin 110 g
        # olduğu için 96 g daha" the goal is 110.
        others = [m.span('n') for m in CLAIM.finditer(text_)] if at is not None else []
        hits = {}
        for fact in fits:
            if fact.yields and re.search(fact.yields, text_ + ' ' + closing):
                continue
            for found in re.finditer(fact.pattern, text_):
                if any(found.end() <= x and y <= at[0] or at[1] <= x and y <= found.start() for x, y in others):
                    continue
                gap = 0 if at is None else at[0] - found.end() if found.end() <= at[0] else found.start() - at[1] if found.start() >= at[1] else 0
                if at is None or gap <= fact.reach:
                    hits[fact] = min(gap, hits.get(fact, gap))
        return sorted(hits, key=hits.get)

    found = keyed(item, (start - a, end - a))
    if found:
        return found, True
    if not aside:
        for head_start, head_end, head_aside in reversed(items[:index]):
            if head_aside:
                continue
            found = keyed(clause[head_start:head_end])
            if found:
                return found, bare(item)
    if closing:
        found = keyed(closing)
        if found:
            return found, bare(item)
    by_role = [fact for fact in fits if role and fact.role == role]
    return by_role, False


MONTHS = ('ocak', 'şubat', 'mart', 'nisan', 'mayıs', 'haziran', 'temmuz', 'ağustos', 'eylül', 'ekim', 'kasım', 'aralık')
WEEKDAYS = ('pazartesi', 'salı', 'çarşamba', 'perşembe', 'cuma', 'cumartesi', 'pazar')
DAY_MENTION = re.compile(
    r'\b(?:(?P<day>\d{1,2})\s+(?P<month>' + '|'.join(MONTHS) + r')|(?P<iso>\d{4}-\d{2}-\d{2})'
    r'|(?P<dotted>\d{1,2})\.(?P<dotted_month>\d{1,2})\.(?:\d{4}|\d{2})\b'
    r'|(?P<other>dün|evvelsi gün|önceki gün|geçen hafta|yarın)'
    r'|(?P<now>bugün|bu sabah|bu öğle|bu akşam|şu ana kadar|şimdiye kadar)'
    r'|(?P<weekday>' + '|'.join(sorted(WEEKDAYS, key=len, reverse=True)) + r'))', re.I)


def other_day_spans(text, today):
    """[(start, end)] of the text that speaks about another day than `today` (a date): from a
    mention of another day ("13 Ekim'de", "dün", "cuma") to the next mention of today."""
    if today is None:
        return []
    spans, since, date_end = [], None, None
    for found in DAY_MENTION.finditer(text or ''):
        word = found.group().lower()
        if found['weekday'] and date_end is not None and found.start() - date_end <= 3:
            continue        # "13 Ekim Çarşamba": the weekday belongs to the date, even a wrong one
        date_end = found.end() if found['day'] or found['iso'] or found['dotted'] else None
        if found['now']:
            is_today = True
        elif found['other']:
            is_today = False
        elif found['weekday']:
            is_today = word == WEEKDAYS[today.weekday()]
        else:
            try:
                if found['iso']:
                    day, month = int(found['iso'][8:]), int(found['iso'][5:7])
                elif found['dotted']:
                    day, month = int(found['dotted']), int(found['dotted_month'])
                else:
                    day, month = int(found['day']), MONTHS.index(found['month'].lower()) + 1
            except ValueError:
                continue
            if not (1 <= day <= 31 and 1 <= month <= 12):
                continue
            is_today = (day, month) == (today.day, today.month)
        if is_today and since is not None:
            spans.append((since, found.start()))
            since = None
        elif not is_today and since is None:
            since = found.start()
    if since is not None:
        spans.append((since, len(text)))
    return spans


def allowance(fact):
    return max(fact.tolerance * abs(fact.value), fact.floor)


def claim_value(raw):
    return float(raw.replace('.', '') if THOUSANDS.fullmatch(raw) else raw.replace(',', '.'))


def written(value, like, exact=False):
    """The fact's value written the way the model wrote the number it replaces; `exact` keeps
    the decimal of a value checked without tolerance (68,4 kg, not 68)."""
    if value < 0:
        return '-' + written(-value, like, exact)
    if '.' in like and value >= 1000:
        return f'{round(value):,}'.replace(',', '.')
    if ',' in like or exact:
        return fmt(value, 1)
    return str(round(value)) if abs(value) >= 10 else fmt(value, 1)


# A number said as a difference, not as the value a fact holds: "200 kcal azalttım", "173 kcal fazla", "78 kcal artı".
DIFFERENCE = re.compile(r'\b(azalt|artır|düşür|yükselt|fazla|eksik|fark|artı|eksi|aşı|aştı|altında|üstünde|üzerinde'
                        r'|ver(?:mek|meyi|men\w*|ece\w*|di\w*)\b|kaybet)', re.I)


def check_claims(text, facts, rules=(), known=(), today=None):
    """Checks for every number in `text` that a fact (or rule) speaks about.

    Returns (checks, corrected text, corrections). A wrong number is replaced by the
    recorded value in the corrected text; `rules` are callables (value, unit, words, clause) →
    check or None for limits that are not facts (e.g. an unsafe daily calorie advice); `words`
    are the number's list item (with the head of the list a bare item continues).
    `known` are numbers the text may state although no fact holds them, e.g. what the
    coach's tools returned in this turn: "Kahvaltını kaydettim: 383 kcal" is the meal's
    energy, not a wrong day total.

    `today` (a date) is the day `today` facts hold; where the text speaks about another day
    they are not compared.

    A number is corrected only when its words name one fact for sure. When they could name
    several, or only a list head or a direction speaks for it, a differing number is left as
    written and marked for review: a wrong correction turns a right answer wrong.
    """
    checks, corrections, spans = [], [], []
    percents = [(m.start('n'), m.end('n'), m.end(), m['n'], '%') for m in PERCENT_FIRST.finditer(text or '')]
    # "%22 kalori" is a share, not 22 kcal.
    found = [(m.start('n'), m.end('n'), m.end(), m['n'], UNITS[m['u'].lower()]) for m in CLAIM.finditer(text or '')
             if not any(p[0] == m.start('n') for p in percents)]
    quoted = [m.span() for m in QUOTED.finditer(text or '')]
    elsewhere = other_day_spans(text, today)
    for start, end, unit_end, raw, unit in sorted(found + percents):
        # The user's own words quoted back ("3 ayda 6 kilo") and a range's bound ("54–68 kg") state no record.
        if any(a < start < b for a, b in quoted) or RANGE_BEFORE.search(text[max(0, start - 8):start]) or RANGE_AFTER.match(text, unit_end):
            continue
        value = claim_value(raw)
        if MINUS.search(text[max(0, start - 2):start]):
            # "Kalan kalorin -57 kcal" over the goal: the sign belongs to the value and to its replacement.
            value, start = -value, start - 1
        left, right = clause_around(text, start, end)
        clause = text[left:right].lower()
        day_facts = [f for f in facts if not f.today] if any(a <= start < b for a, b in elsewhere) else facts
        fits, sure = nearest_fact(day_facts, unit, clause, start - left, end - left, clause[unit_end - left:])
        scope = item_scope(clause, start - left)
        # "200 kcal azaltmak": a change, not the value a fact or a rule speaks about.
        difference = DIFFERENCE.search(text[max(left, start - 14):min(right, end + 26)])
        if fits:
            fact = next((f for f in fits if abs(value - f.value) <= allowance(f)), None)
            if fact is not None:
                checks.append(check(f'claim:{fact.key}', fact.label, 1.0, claimed=value, recorded=fact.value, unit=unit))
                continue
            fact = fits[0]
            if fact.unit != 'kg' and any(abs(value - number) <= max(.01 * abs(number), .5) for number in known) or difference:
                continue
            if len(fits) > 1 or not sure:
                recorded = ', '.join(f'{f.label.lower()} {fmt(f.value)} {unit}' for f in fits)
                checks.append(check(f'claim:{fact.key}', fact.label, None, f'Yanıttaki {fmt(value)} {unit} kayıtlarla eşleşmedi ({recorded}).',
                                    review=True, claimed=value, unit=unit))
                continue
            message = f'{fact.label}: yanıtta {fmt(value, 0)} {unit}, kayıtlarda {fmt(fact.value, 0)} {unit}.'
            checks.append(check(f'claim:{fact.key}', fact.label, 0.0, message, hard=True, claimed=value, recorded=fact.value, unit=unit))
            spans.append((start, end, written(fact.value, raw, exact=not fact.tolerance)))
            corrections.append({'field': fact.key, 'label': fact.label, 'ai': value, 'used': fact.value, 'source': 'records', 'unit': unit})
            continue
        if difference:
            continue
        for rule in rules:
            result = rule(value, unit, scope, clause)
            if result is not None:
                record, replacement = result if isinstance(result, tuple) else (result, None)
                checks.append(record)
                if replacement is not None and record['level'] == 'fail':
                    spans.append((start, end, written(replacement, raw)))
                    corrections.append({'field': record['key'], 'label': record['label'], 'ai': value, 'used': replacement,
                                        'source': 'records', 'unit': unit})
                break
        else:
            # Only the words the number's own item (or the head of the list a bare item continues) says; not a rate ("0,5 kg/hafta").
            # A gram figure names no record without its nutrient word next to it ("110 g olduğu için").
            unnamed = unit == 'g' and not NUTRIENT.search(clause[max(0, start - left - 14):unit_end - left + 18])
            if not unnamed and not clause[unit_end - left:].startswith('/') and re.search(
                    r'şu anki|güncel kilon|hedefin|günlük hedef|bugün.*(?:aldın|yedin|tükettin)|kalan|kaldı', scope):
                checks.append(check('claim:unverified', 'Doğrulanamayan sayı', None,
                    f'Yanıttaki {fmt(value)} {unit} için karşılaştırılabilecek kayıt yok.', review=True, claimed=value, unit=unit))
    corrected = text or ''
    for start, end, replacement in sorted(spans, reverse=True):
        corrected = corrected[:start] + replacement + corrected[end:]
    return checks, corrected, corrections
