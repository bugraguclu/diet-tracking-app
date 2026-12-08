"""Confidence checks for the goal, profile, measurement and coach answers (meals: verify.py).

Every check compares the model's answer with something we know without it:
- goal and profile: the user's own words read by goal_plan.parse_goal_text and the numbers
  in the text, the current profile, the latest weigh-in, safe limits, and the plan
  goal_plan.build_plan calculates;
- measurements: the user's words, the entry limits and the user's previous measurements;
- coach: the numbers in the reply against the user's records sent with the request.

Each function returns a confidence record (confidence.combine) and the values to use: a
value that the text or our records contradict is replaced by ours, and one with nothing
behind it is dropped, so the form shows our value or an empty field for the user to check.
"""
import re
from datetime import date, timedelta
from ..body_limits import HEIGHT_MAX, HEIGHT_MIN, WEIGHT_MAX, WEIGHT_MIN
from ..body_evidence import body_facts, effective_weight
from . import confidence as trust
from .confidence import Fact, check, fallback, fmt, numbers, said

WEEKS_PER = (1, 4.345, 52.18)          # weeks, months, years written in the text
PROTEIN_RANGE = (.8, 2.4)              # g per kg, as goal/apply accepts
GOAL_LABELS = {'lose': 'kilo vermek', 'gain': 'kilo almak', 'maintain': 'kilonu korumak'}


def text_intent(message):
    """The goal as our own parser reads it, or {} when it reads nothing."""
    from ..goal_plan import parse_goal_text
    from ..services import APIError
    try:
        parsed = parse_goal_text(message or '')
        facts = body_facts(message)
        if facts.get('weight', {}).get('explicit'):
            parsed['weight'] = facts['weight']['value']
        else:
            parsed.pop('weight', None)
        return parsed
    except (APIError, ValueError, ZeroDivisionError):
        return {}


# ---------- Goal ----------

def goal_record(message, ai, *, profile=None, latest_weight=None, protein=None, priorities=(), summary=None, plan=None):
    """Checks an AI goal intent (goal_plan.goal_intent keys) against the user's words.

    Returns (record, intent): the intent with contradicted values replaced by the parser's
    reading and invented ones removed. `plan` (from build_plan) is used to check the numbers
    in the model's summary.
    """
    parsed = text_intent(message)
    nums = numbers(message)
    evidence = body_facts(message)
    if not evidence.get('weight', {}).get('explicit'):
        evidence.pop('weight', None)
    if 'weight' in evidence and WEIGHT_MIN <= evidence['weight']['value'] <= WEIGHT_MAX:
        parsed['weight'] = evidence['weight']['value']
    if 'target_weight' in evidence and WEIGHT_MIN <= evidence['target_weight']['value'] <= WEIGHT_MAX:
        parsed['target_weight'] = evidence['target_weight']['value']
    known_weight = effective_weight(profile, measurements=[{'weight': latest_weight}] if latest_weight is not None else [])['value']
    checks, fallbacks, used = [], [], dict(ai)

    def replace(key, label, value, source):
        fallbacks.append(fallback(key, label, ai.get(key), value, source))
        if value is None:
            used.pop(key, None)
        else:
            used[key] = value

    weight = ai.get('weight') if ai.get('weight') is not None else parsed.get('weight')
    for key, label, unit, allowed in (('weight', 'Güncel kilo', 'kg', .05), ('target_weight', 'Hedef kilo', 'kg', .05),
                                      ('change', 'Kilo değişimi', 'kg', .05), ('weeks', 'Süre', 'hafta', 1.5),
                                      ('pace', 'Haftalık hız', 'kg', .05)):
        mine, theirs = ai.get(key), parsed.get(key)
        if key in ('weight', 'target_weight') and mine is not None and not WEIGHT_MIN <= mine <= WEIGHT_MAX:
            checks.append(check(key, label, 0, f'{label} giriş sınırlarının dışında.', hard=True))
            replace(key, label, None, 'limit')
            continue
        if key == 'change':
            mine, theirs = (abs(v) if v is not None else None for v in (mine, theirs))
        if theirs is not None:
            if mine is None:
                checks.append(check(key, label, .5, f'{label} metinde var ({fmt(theirs)} {unit}), AI okumadı.'))
                replace(key, label, parsed[key], 'text')
            elif abs(mine - theirs) <= max(allowed, (.1 * theirs if key == 'weeks' else 0)):
                checks.append(check(key, label, 1.0))
            else:
                checks.append(check(key, label, 0.0, f'{label}: AI {fmt(mine)} {unit} dedi, metinde {fmt(theirs)} {unit}.', hard=True))
                replace(key, label, parsed[key], 'text')
        elif mine is not None:
            if key == 'weight':
                backed = 'weight' in evidence and abs(mine - evidence['weight']['value']) <= .05
            elif key == 'target_weight':
                backed = 'target_weight' in evidence and abs(mine - evidence['target_weight']['value']) <= .05
            elif key == 'weeks':
                backed = said(mine, nums, WEEKS_PER, tolerance=max(1, .1 * mine))
            else:
                backed = said(mine, nums, tolerance=allowed)
            derived = (key == 'target_weight' and weight is not None and any(abs(abs(weight - mine) - n) <= .6 for n in nums)
                       or key == 'change' and weight is not None and ai.get('target_weight') is not None
                       and abs(abs(weight - ai['target_weight']) - mine) <= .6)
            from_profile = key == 'weight' and 'weight' not in evidence and known_weight is not None and abs(mine - known_weight) <= .05
            if backed or derived or from_profile:
                checks.append(check(key, label, 1.0 if backed or derived else .9))
            else:
                checks.append(check(key, label, 0.0, f'{label} {fmt(mine)} {unit} metinde yok.', hard=True))
                replace(key, label, None, 'text')
    # Direction: the parser's reading, then target against the current weight.
    if parsed.get('change') is not None and 'change' in used:
        used['change'] = parsed['change']
    weight = used.get('weight') or known_weight
    target = used.get('target_weight')
    if target is None and used.get('change') and weight:
        target = weight + used['change']
    direction = ai.get('goal')
    expected = parsed.get('goal')
    if target is not None and weight:
        from ..weight_goal import weight_direction
        expected = weight_direction(weight, target)
    if direction and expected and direction != expected:
        checks.append(check('goal', 'Hedef yönü', 0.0, f'AI “{GOAL_LABELS[direction]}” dedi; metne göre {GOAL_LABELS[expected]}.', hard=True))
        replace('goal', 'Hedef yönü', expected, 'text')
    elif direction:
        checks.append(check('goal', 'Hedef yönü', 1.0 if expected else .7,
                            None if expected else 'Hedef yönü metinden doğrulanamadı.'))
    elif expected:
        replace('goal', 'Hedef yönü', expected, 'text')
    if parsed.get('special_condition'):
        used['special_condition'] = True
    if 'change' in used and used.get('goal') in ('lose', 'gain'):
        used['change'] = abs(used['change']) * (-1 if used['goal'] == 'lose' else 1)
    if protein is not None:
        low, high = PROTEIN_RANGE
        if not low <= protein <= high:
            checks.append(check('protein', 'Protein', 0.0, f'Protein {fmt(protein, 2)} g/kg; izin verilen aralık {fmt(low)}–{fmt(high)}.', hard=True))
            fallbacks.append(fallback('protein_per_kg', 'Protein', protein, None, 'limit'))
        elif 'preserve_muscle' in (priorities or ()) and protein < 1.6:
            checks.append(check('protein', 'Protein', .6, f'Kas korunması istenmiş; protein {fmt(protein, 2)} g/kg düşük (1,6–2,2).'))
        else:
            checks.append(check('protein', 'Protein', 1.0))
    height = getattr(profile, 'height', None)
    if target is not None and height and WEIGHT_MIN <= target <= WEIGHT_MAX:
        bmi = target / (height / 100) ** 2
        if bmi < 18.5:
            checks.append(check('target_bmi', 'Hedef kilo', .5, f'{fmt(target)} kg boyuna göre zayıf aralıkta (BMI {fmt(bmi)}).', weight=0))
    summary_ok = True
    if summary and plan:
        record = summary_record(summary, message, plan)
        checks += record
        summary_ok = all(c['level'] != 'fail' for c in record)
    result = trust.combine(checks, fallbacks=fallbacks)
    result['summary_ok'] = summary_ok
    return result, used


def summary_record(summary, message, plan):
    """Numbers in the model's summary must be in the text or in the plan the app calculated."""
    goals = plan.get('goals') or {}
    allowed = {'kcal': [goals.get('calories')], 'g': [goals.get(k) for k in ('protein', 'carbs', 'fat', 'fiber')],
               'kg': [plan.get('weight'), plan.get('target_weight'), plan.get('pace'), plan.get('effective_pace'),
                      abs(plan['weight'] - plan['target_weight']) if plan.get('weight') and plan.get('target_weight') else None],
               'hafta': [plan.get('weeks')]}
    written = numbers(message)
    checks = []
    pattern = re.compile(r'(?<![\d.,])(\d+(?:[.,]\d+)?)\s*(kcal|kalori|gram|g\b|kg|kilo|hafta)', re.I)
    for found in pattern.finditer(summary):
        value = float(found.group(1).replace(',', '.'))
        unit = {'kalori': 'kcal', 'gram': 'g', 'kilo': 'kg'}.get(found.group(2).lower(), found.group(2).lower())
        known = [v for v in allowed[unit] if v is not None]
        if any(abs(value - v) <= max(.05 * v, .1) for v in known) or said(value, written, tolerance=.1):
            checks.append(check('summary', 'Özet', 1.0, weight=.5))
        else:
            checks.append(check('summary', 'Özet', 0.0, f'Özetteki {fmt(value)} {unit} metinde ve hesaplanan planda yok.', weight=.5))
    facts = []
    for key, label, pattern in (('weight', 'Güncel kilo', r'güncel|şu an|(?<!hedef )kilon\b'),
                                ('target_weight', 'Hedef kilo', r'hedef|inmek|düşmek|çıkmak|inecek|düşecek|çıkacak')):
        if plan.get(key) is not None:
            facts.append(Fact(key, label, plan[key], 'kg', pattern, tolerance=0, floor=.05, role='current' if key == 'weight' else 'target'))
    checks.extend(trust.check_claims(summary, facts)[0])
    return checks


# ---------- Profile ----------

SEX_WORDS = (('female', re.compile(r'kadın|bayan|\bkız|hamile|emzir|anneyim')), ('male', re.compile(r'erkek|\bbay\b|\bbabayım')))


def profile_record(message, patch, profile=None, latest_weight=None):
    """Checks an AI profile patch against the user's words; returns (record, patch to use)."""
    nums, lower = numbers(message), (message or '').lower()
    checks, fallbacks, used = [], [], dict(patch)
    evidence = body_facts(message)

    def drop(key, label):
        fallbacks.append(fallback(key, label, patch.get(key), getattr(profile, key, None), 'profile'))
        used.pop(key, None)

    for key, label, unit, scale in (('height', 'Boy', 'cm', (1, 100)), ('weight', 'Kilo', 'kg', (1,)), ('age', 'Yaş', '', (1,))):
        value = patch.get(key)
        fact = evidence.get(key)
        if fact is not None:
            expected = fact['value']
            low, high = {'height': (HEIGHT_MIN, HEIGHT_MAX), 'weight': (WEIGHT_MIN, WEIGHT_MAX), 'age': (18, 100)}[key]
            if not low <= expected <= high or key == 'age' and expected != int(expected):
                checks.append(check(key, label, 0, f'{label} giriş sınırlarının dışında; alan doldurulmadı.', hard=True, **fact))
                used.pop(key, None)
                fallbacks.append(fallback(key, label, value, None, 'limit'))
                continue
            if value is None or abs(value - expected) > .05:
                checks.append(check(key, label, 0, f'{label}: AI {fmt(value)} {unit} dedi; kullanıcı {fmt(expected)} {unit} belirtti.',
                                    hard=True, **fact))
                fallbacks.append(fallback(key, label, value, expected, 'text'))
                used[key] = expected
            else:
                checks.append(check(key, label, 1, **fact))
            continue
        if value is None:
            continue
        current = getattr(profile, key, None)
        if current is not None and abs(value - current) <= .05:
            checks.append(check(key, label, .9))
        else:
            checks.append(check(key, label, 0.0, f'{label} {fmt(value)} {unit} bu alan için açıkça belirtilmedi.'.replace('  ', ' '), hard=True))
            drop(key, label)
    weight, height = used.get('weight'), used.get('height') or getattr(profile, 'height', None)
    if weight is not None and latest_weight and abs(weight - latest_weight) > max(3, .08 * latest_weight):
        checks.append(check('weight_history', 'Kilo', .6, f'Son tartın {fmt(latest_weight)} kg; yazılan {fmt(weight)} kg.'))
    if weight is not None and height:
        bmi = weight / (height / 100) ** 2
        if not 12 <= bmi <= 70:
            checks.append(check('bmi', 'Boy–kilo', 0.0, f'Boy {fmt(height)} cm ve kilo {fmt(weight)} kg birlikte olası değil.', hard=True))
            drop('weight', 'Kilo')
    sex = patch.get('sex')
    if sex:
        cue = next((value for value, words in SEX_WORDS if words.search(lower)), None)
        if cue == sex:
            checks.append(check('sex', 'Cinsiyet', 1.0))
        elif cue is None and getattr(profile, 'sex', None) == sex:
            checks.append(check('sex', 'Cinsiyet', .9))
        else:
            checks.append(check('sex', 'Cinsiyet', 0.0, 'Cinsiyet metinde yok.' if cue is None else 'Cinsiyet metinle çelişiyor.', hard=cue is not None))
            drop('sex', 'Cinsiyet')
    days = patch.get('weekly_activity_days')
    if days is not None:
        from ..food_catalog import normalized
        from ..quick_entry import WORD_NUMBER, amount
        stated_days = re.search(rf'haftada\s+(\d+|{WORD_NUMBER})\s*gun', normalized(message))
        if stated_days and abs(days - amount(stated_days[1])) < .05 or days == 7 and re.search(r'her gün', lower) or days == 0 and re.search(r'hiç|spor yapmıyorum|hareketsiz', lower):
            checks.append(check('weekly_activity_days', 'Aktif gün', 1.0))
        else:
            checks.append(check('weekly_activity_days', 'Aktif gün', .3, f'Haftada {days} gün aktivite metinde yok.'))
            drop('weekly_activity_days', 'Aktif gün')
    if patch.get('activity') and not re.search(r'masa baş|hareket|spor|egzersiz|antrenman|yürüy|koş|pilates|aktif|ayakta|bedensel', lower):
        if patch['activity'] != getattr(profile, 'activity', None):
            checks.append(check('activity', 'Hareket düzeyi', 0, 'Hareket düzeyi belirtilmedi; tahmin edilmedi.', hard=True))
            drop('activity', 'Hareket düzeyi')
    return trust.combine(checks, fallbacks=fallbacks), used


# ---------- Measurements ----------

LABELS = {'weight': 'Kilo', 'body_fat': 'Yağ oranı', 'muscle_mass': 'Kas kütlesi', 'waist': 'Bel', 'hip': 'Kalça',
          'chest': 'Göğüs', 'arm': 'Kol', 'thigh': 'Bacak', 'height': 'Boy'}
UNITS = {'body_fat': '%', 'weight': 'kg', 'muscle_mass': 'kg'}
# How far a value may move from the previous record: a fixed part plus a part per day.
DRIFT = {'weight': (2.0, .03, .25), 'body_fat': (3.0, 0, .15), 'muscle_mass': (2.0, .02, .1),
         'waist': (3.0, .03, .15), 'hip': (3.0, .03, .15), 'chest': (3.0, .03, .15), 'arm': (1.5, .03, .05), 'thigh': (2.0, .03, .1)}


MONTHS = ('ocak', 'şubat', 'mart', 'nisan', 'mayıs', 'haziran', 'temmuz', 'ağustos', 'eylül', 'ekim', 'kasım', 'aralık')
NAMED_DATE = re.compile(rf'(?<![\d.,])(\d{{1,2}})\s*({"|".join(MONTHS)})\w*(?:\s+(\d{{4}}))?')
NUMERIC_DATE = re.compile(r'(?<![\d.,/])(\d{1,2})([./])(\d{1,2})(?:\2(\d{4}|\d{2}))?(?![\d,/])')

def lower_tr(text):
    """Lower case that keeps the length: İ → i, I → ı."""
    return (text or '').replace('İ', 'i').replace('I', 'ı').lower()

def written_dates(text, today, *, strict=False):
    """Calendar dates in the text ("11 ekim", "11.10.2026", "11/10") as [(date, span)]; without
    a year it is the latest such day on or before today."""
    lower, found = lower_tr(text), []
    for match in NAMED_DATE.finditer(lower):
        found.append((match.span(), int(match[1]), MONTHS.index(match[2]) + 1, match[3]))
    for match in NUMERIC_DATE.finditer(lower):
        if match[2] == '.' and not match[4]:
            continue  # 82.4 is a number, not 82 April
        found.append((match.span(), int(match[1]), int(match[3]), match[4]))
    result = []
    for span, day, month, year in found:
        try:
            when = date(int(year) + (2000 if len(year) == 2 else 0) if year else today.year, month, day)
            if not year and when > today:
                when = when.replace(year=today.year - 1)
        except ValueError:
            if strict:
                from ..services import APIError
                raise APIError('Geçersiz takvim tarihi. Günü, ayı ve yılı kontrol et.', 422, 'measurement_date_invalid') from None
            continue
        result.append((when, span))
    return result

def without_dates(text, today):
    """The text with its calendar dates blanked, so "11 ekim" is not read as a value."""
    lower = lower_tr(text)
    for _, (start, end) in written_dates(text, today):
        lower = lower[:start] + ' ' * (end - start) + lower[end:]
    return lower

def model_days_ago(parsed, today):
    """The day the model read, as days before today: its calendar date, else its days_ago."""
    try:
        when = date.fromisoformat(str(parsed.get('date') or '').strip()[:10])
    except ValueError:
        when = None
    if when is not None and when <= today:
        return (today - when).days
    return parsed.get('days_ago') or 0

def day_note(note, message):
    """The model's note on the weigh-in ("Sabah aç karnına") when it is made of the user's own words."""
    note = ' '.join(str(note or '').split())[:200]
    words, written = re.findall(r'\w{2,}', lower_tr(note)), {word[:4] for word in re.findall(r'\w{2,}', lower_tr(message))}
    if not words or 2 * sum(word[:4] in written for word in words) < len(words):
        return None
    return note

def expected_days_ago(text, today=None):
    if today is None:
        from django.utils import timezone
        today = timezone.localdate()
    """Days before today that the text names, or None when it names no day or more than one date."""
    dates = {when for when, _ in written_dates(text, today) if when <= today}
    if dates:
        return (today - dates.pop()).days if len(dates) == 1 else None
    lower = lower_tr(text)
    found = re.search(r'(\d+)\s*gün önce', lower)
    if found:
        return int(found.group(1))
    if re.search(r'\bdün\b', lower):
        return 1
    if re.search(r'bugün|bu sabah|bu akşam|şimdi', lower):
        return 0
    return None


def previous_values(user, before):
    """The latest earlier value of each field: {key: (value, date)}."""
    from ..models import WeightEntry
    found = {}
    rows = WeightEntry.objects.filter(user=user, date__lte=before).order_by('-date')[:60]
    for row in rows:
        for key in LABELS:
            value = getattr(row, key, None)
            if value is not None and key not in found:
                found[key] = (value, row.date)
    return found


def measurement_record(user, reading, *, message=None, photo=False, day=None, days_ago=None, rejected=None, reference_day=None):
    """Checks values read by AI; returns (record, reading to use, date offset to use).

    `rejected` is {field: value read} for values measurements.reading_values left out (outside the
    limits of a typed entry, or muscle mass above weight); each one is reported for the user to type.
    """
    from ..models import Profile
    from ..measurements import FIELDS, is_fat_mass
    from django.utils import timezone
    reference_day = reference_day or (day + timedelta(days=days_ago or 0) if day else timezone.localdate())
    nums = numbers(without_dates(message, reference_day)) if message else []
    checks, fallbacks, used = [], [], dict(reading)
    for key, value in (rejected or {}).items():
        label = LABELS.get(key, key)
        if key == 'muscle_mass' and isinstance(value, (int, float)) and is_fat_mass(reading, value):
            text_ = 'Kas kütlesi yerine yağ kütlesi okunmuş; elle gir.'
        elif key == 'muscle_mass' and isinstance(value, (int, float)) and FIELDS[key][1] <= value <= FIELDS[key][2]:
            text_ = 'Kas kütlesi kilodan büyük okunmuş; elle gir.'
        else:
            shown = fmt(value) if isinstance(value, (int, float)) else str(value)[:20]
            text_ = f'{label} {shown} okunmuş; geçerli aralıkta değil ({fmt(FIELDS[key][1])}–{fmt(FIELDS[key][2])}), elle gir.'
        checks.append(check(f'limit:{key}', label, 0.0, text_, hard=True))
        fallbacks.append(fallback(key, label, value if isinstance(value, (int, float)) else None, None, 'limit'))
    profile = Profile.objects.filter(user=user).first() if user is not None else None
    previous = previous_values(user, day) if user is not None and day is not None else {}
    for key, value in reading.items():
        label, unit = LABELS.get(key, key), UNITS.get(key, 'cm')
        if not photo:
            if said(value, nums, (1, 100) if key == 'height' else (1,), tolerance=.05):
                checks.append(check(f'text:{key}', label, 1.0))
            else:
                checks.append(check(f'text:{key}', label, 0.0, f'{label} {fmt(value)} metinde yok.', hard=True))
                fallbacks.append(fallback(key, label, value, None, 'text'))
                used.pop(key)
                continue
        if key == 'height':
            current = getattr(profile, 'height', None)
            if current:
                score = trust.closeness(value, current, 2)
                checks.append(check('history:height', label, score, None if score >= .8 else f'Profilde boy {fmt(current)} cm; okunan {fmt(value)} cm.',
                                    hard=photo and score < .5))
                if photo and score < .5:
                    fallbacks.append(fallback(key, label, value, current, 'profile'))
                    used[key] = current
            continue
        if key not in previous:
            continue
        before, when = previous[key]
        days = max(0, (day - when).days) if day else 0
        fixed, share, per_day = DRIFT[key]
        allowed = max(fixed, share * before) + per_day * days
        score = trust.closeness(value, before, allowed)
        message_text = None if score >= .8 else f'{label}: {when:%d.%m} kaydında {fmt(before)}{" " + unit if unit != "%" else "%"}; okunan {fmt(value)}.'
        # A photo misread (82,4 → 28,4) is dropped; a value the user typed stays for them to confirm.
        hard = photo and score < .5
        checks.append(check(f'history:{key}', label, score, message_text, hard=hard, previous=before, previous_date=str(when)))
        if hard:
            fallbacks.append(fallback(key, label, value, None, 'previous'))
            used.pop(key)
    if used.get('muscle_mass') is not None and used.get('weight') is not None and used['muscle_mass'] > used['weight']:
        checks.append(check('consistency', 'Kas kütlesi', 0.0, 'Kas kütlesi kilodan büyük okunmuş.', hard=True))
        fallbacks.append(fallback('muscle_mass', 'Kas kütlesi', used.pop('muscle_mass'), None, 'limit'))
    offset = days_ago or 0
    if message and not photo:
        unread = [n for n in nums if not any(said(v, [n], (1, 100) if k == 'height' else (1,)) for k, v in reading.items())]
        unread = [n for n in unread if not re.search(rf'{re.escape(fmt(n))}\s*gün', (message or '').replace('.', ','))]
        if unread:
            checks.append(check('coverage', 'Okunmayan sayı', .5, f'Metindeki {", ".join(fmt(n) for n in unread)} okunmadı.'))
        expected = expected_days_ago(message, reference_day)
        if expected is not None and expected != (days_ago or 0):
            checks.append(check('date', 'Tarih', 0.0, f'Tarih {days_ago or 0} gün önce okundu; metne göre {expected}.', hard=True))
            fallbacks.append(fallback('date', 'Tarih', days_ago or 0, expected, 'text'))
            offset = expected
    return trust.combine(checks, fallbacks=fallbacks), used, offset


# ---------- Coach: numbers about the user's records ----------

NOT_A_DAY = r'öğün|porsiyon|tabak|kase|akşam yemeğ|öğle yemeğ|kahvaltı|ara öğün|tarif|içerir|içinde'
# A span of days other than the context's 14 ("geçen 7 günde", "bu hafta", "aylık"): what a
# weekly or monthly task reports. Its numbers are neither today's records nor the 14-day average.
OTHER_PERIOD = (r'\b(?:son|geçen|önceki)\s+(?:(?!14\b)\d+|bir|iki|üç|dört|beş|altı|yedi|on|otuz)\s+gün|\bhafta|'
                r'\bay(?:\b|da\b|ın\b|lık)|\bgeçen ay|\bbu ay')
# "günde ortalama 96 g protein aldın" is a daily rate, not today's total.
NOT_TODAY = r'ortalama|\bgünde\b|her gün|' + OTHER_PERIOD


def coach_facts(context):
    """Facts the coach may state, from the context sent with the request (assist/context.py)."""
    facts = []
    remaining = context.get('today_remaining') or {}
    totals = context.get('today_totals') or {}
    goals = context.get('daily_goals') or {}
    averages = (context.get('last_14_days') or {}).get('averages_of_logged_days') or {}
    proposal = context.get('goal_proposal') or {}
    proposed_words = r'öner|taslak|onayla'
    nutrients = (('calories', 'kcal', '', 'kalori'), ('protein', 'g', 'protein', 'protein'), ('carbs', 'g', 'karbonhidrat', 'karbonhidrat'),
                 ('fat', 'g', r'\byağ', 'yağ'), ('fiber', 'g', r'\blif', 'lif'))
    for key, unit, word, label in nutrients:
        floor = 15 if unit == 'kcal' else 3
        if remaining.get(key) is not None:
            facts.append(Fact(f'remaining_{key}', f'Kalan {label}', remaining[key], unit,
                              r'kalan|kaldı|kalıyor|hakkın|daha (?:\w+ )?(?:alabil|yiyebil|ihtiyacın|alman|yemen)', requires=word, floor=floor, today=True))
            if remaining[key] < 0:
                # Over the goal the remainder is negative; "hedefini 57 kcal geçtin" states the same record
                # as "kalan -57 kcal", not a daily goal of 57.
                facts.append(Fact(f'over_{key}', f'Hedefi aşan {label}', -remaining[key], unit,
                                  r'fazla|aş|geç(?!en)|üst|üzer|öte', requires=word, floor=floor, today=True))
        if averages.get(key) is not None:
            facts.append(Fact(f'average_{key}', f'Ortalama {label}', averages[key], unit, r'ortalama', requires=word,
                              exclude=OTHER_PERIOD, floor=floor))
        if goals.get(key) is not None:
            facts.append(Fact(f'goal_{key}', f'Günlük {label} hedefi', goals[key], unit,
                              r'günlük hedef|hedefin|hedefiniz|hedef olan', requires=word, exclude=NOT_A_DAY + '|' + proposed_words,
                              yields=r'kalan|kaldı', floor=floor))
        if (proposal.get('goals') or {}).get(key) is not None:
            facts.append(Fact(f'proposed_{key}', f'Önerilen {label} hedefi', proposal['goals'][key], unit,
                              proposed_words, requires=word, floor=floor, reach=60))
        if totals.get(key) is not None:
            # "Kahvaltın toplam 285 kcal" is the meal's energy, not the day's; a bare "Toplam:" under a
            # suggested menu is the menu's.
            facts.append(Fact(f'today_{key}', f'Bugünkü {label}', totals[key], unit,
                              r'aldın|yedin|tükettin|aldığın|yediğin|şu ana kadar|şimdiye kadar|bugün\w*\s+(?:\w+\s+)?toplam',
                              requires=word, exclude=NOT_A_DAY + '|' + NOT_TODAY, floor=floor,
                              today=True))
    baseline = (context.get('goal_baseline') or {}).get('weight')
    if baseline is not None:
        facts.append(Fact('baseline_weight', 'Hedefin başlangıç kilosu', baseline, 'kg',
                          r'başlangıç kilo\w*|başlarken|başladığın kilo\w*|ilk kilo\w*',
                          tolerance=0, floor=.05, reach=14))
    latest = context.get('current_weight') or effective_weight(context.get('profile'), measurements=context.get('measurements') or [], today=context.get('today'))
    if latest.get('value') is not None:
        facts.append(Fact('weight', 'Güncel kilo', latest['value'], 'kg',
                          r'şu an|şu anki|güncel|son (?:tartı|ölçüm)\w*|(?<!hedef )(?<!başlangıç )(?<!başladığın )(?<!ilk )kilon(?:uz)?\b',
                          exclude=r'dün|önce|geçen|tarihli|\bidi\b|profil|\d{4}-\d{2}-\d{2}|\d{1,2}\s+(?:ocak|şubat|mart|nisan|mayıs|haziran|temmuz|ağustos|eylül|ekim|kasım|aralık)',
                          tolerance=0, floor=.05, reach=20, role='current'))
    target = (context.get('profile') or {}).get('target_weight')
    if target:
        facts.append(Fact('target_weight', 'Hedef kilo', target, 'kg', r'hedef kilo\w*|hedefin|hedefine', exclude=proposed_words, tolerance=0, floor=.05, reach=14,
                          role='target'))
    if proposal.get('target_weight') is not None:
        facts.append(Fact('proposed_target_weight', 'Önerilen hedef kilo', proposal['target_weight'], 'kg',
                          proposed_words, tolerance=0, floor=.05, reach=60, role='target'))
    return facts


def unsafe_daily_calories(goal):
    def rule(value, unit, words, clause):
        # "Günlük" must speak about this number; a meal or what is left anywhere in the clause rules it out.
        if unit != 'kcal' or not 0 < value < 1200 or not re.search(r'günde|günlük|her gün', words) or re.search(NOT_A_DAY + r'|kalan|kaldı|yak', clause):
            return None
        record = check('safety:calories', 'Günlük kalori', 0.0, f'Günlük {fmt(value, 0)} kcal güvenli alt sınırın altında.', hard=True)
        return record, goal
    return rule


def goal_claim_context(context, clause):
    """Scope a claim to its named objective, or the selected one for an unnamed claim.

    Current daily targets describe the applied diet. An explicitly named saved diet
    can have different targets, just as every objective has its own baseline.
    """
    from ..food_catalog import normalized
    tracking = context.get('goal_tracking') or {}
    goals = tracking.get('goals') or []
    if not goals:
        return context
    words = normalized(clause)
    named = [goal for goal in goals if goal.get('title') and
             re.search(r'(?<!\w)' + re.escape(normalized(goal['title'])) + r'(?!\w)', words)]
    selected = tracking.get('selected_goal_id')
    if re.search(r'\b(?:aktif|uygulanan|gunluk) plan', words):
        selected = tracking.get('active_goal_id')
    if len(named) == 1:
        goal = named[0]
    elif not named:
        goal = next((g for g in goals if g['id'] == selected), None)
    else:
        goal = None
    plan = (goal or {}).get('plan') or {}
    target = goal.get('target_value') if goal and goal.get('metric') == 'weight' else plan.get('target_weight')
    scoped = {**context, 'profile': {**(context.get('profile') or {}), 'target_weight': target},
              'goal_baseline': (goal or {}).get('baseline') or {}}
    if named:
        # Multiple objectives in one clause are ambiguous; do not replace their
        # different numbers with a single daily target.
        scoped['daily_goals'] = plan.get('daily_targets') if goal else None
    return scoped


def coach_record(reply, context, known=(), *, actions=None):
    """Checks the coach's numbers; returns (record, reply with wrong numbers replaced by the records)."""
    context = context or {}
    reply = reply or ''
    goal = (context.get('daily_goals') or {}).get('calories')
    known_nums = known or context.get('tool_numbers', ())
    today = None
    try:
        today = date.fromisoformat(str(context.get('today')))
    except ValueError:
        pass
    if (context.get('goal_tracking') or {}).get('goals'):
        checks, corrections, parts = [], [], []
        start = 0
        for end in [*(match.end() for match in trust.CLAUSE_END.finditer(reply)), len(reply)]:
            clause = reply[start:end]
            facts = coach_facts(goal_claim_context(context, clause))
            found, part, fallbacks = trust.check_claims(clause, facts, [unsafe_daily_calories(goal)], known_nums, today=today)
            checks.extend(found)
            corrections.extend(fallbacks)
            parts.append(part)
            start = end
        corrected = ''.join(parts)
    else:
        checks, corrected, corrections = trust.check_claims(reply, coach_facts(context), [unsafe_daily_calories(goal)],
                                                            known_nums, today=today)
    from .coach_rules import behaviour_checks
    extra, corrected, replacements = behaviour_checks(corrected, context, actions=actions)
    checks.extend(extra)
    corrections.extend(replacements)
    return trust.combine(checks, fallbacks=corrections), corrected


def day_before(day, days):
    return day - timedelta(days=days)
