"""Judges logged AI answers against our food database, the user's own words and the
deterministic calculations, and writes the result to an Excel workbook.

Each request gets one verdict with its reasons:
    Doğru          everything that could be checked agrees
    Kısmen doğru   small differences or something the user did not say
    Yanlış         a value contradicts the database, the text or a safe limit
    Doğrulanamadı  nothing to compare with (e.g. a food missing from the database)
    Yanıt alınamadı  the provider failed; the model is not judged
"""
import re
from collections import Counter, defaultdict
from .client import parse_json
from .schema import SchemaError, conform
from . import registry

RIGHT, PARTLY, WRONG, UNKNOWN, NO_ANSWER = 'Doğru', 'Kısmen doğru', 'Yanlış', 'Doğrulanamadı', 'Yanıt alınamadı'
VERDICTS = [RIGHT, PARTLY, WRONG, UNKNOWN, NO_ANSWER]
FEATURE_LABELS = {'meal_text': 'Metinden öğün', 'meal_photo': 'Fotoğraftan öğün', 'goal': 'Hedef belirleme',
                  'profile': 'Profil doldurma', 'measurement_text': 'Metinden ölçüm',
                  'measurement_photo': 'Fotoğraftan ölçüm', 'coach': 'Koç sohbeti'}
TASK_OF = {'meal_text': 'meal_text', 'meal_photo': 'meal_photo', 'goal': 'goal_plan', 'profile': 'profile_fill',
           'measurement_text': 'measurement_text', 'measurement_photo': 'measurement_photo', 'coach': 'coach_tools'}
DECISIONS = {'ai_checked': 'AI değeri kaldı', 'database': 'Veritabanı değeri kullanıldı', 'ai_unverified': 'Doğrulanmamış AI değeri'}
NUMBER = re.compile(r'(?<![\d.,])\d+(?:[.,]\d+)?')
MEASURE_LABELS = {'weight': 'kilo', 'body_fat': 'yağ oranı', 'muscle_mass': 'kas kütlesi', 'waist': 'bel', 'hip': 'kalça',
                  'chest': 'göğüs', 'arm': 'kol', 'thigh': 'bacak', 'height': 'boy'}


def fmt(value, digits=1):
    if value is None:
        return '—'
    value = round(float(value), digits)
    return (f'{value:g}' if value != int(value) else str(int(value))).replace('.', ',')


def numbers(text):
    return [float(n.replace(',', '.')) for n in NUMBER.findall(text or '')]


def said(value, nums, scale=(1,), tolerance=.05):
    return value is not None and any(abs(n * s - value) <= tolerance * max(1, s) for n in nums for s in scale)


def parsed_answer(log):
    """The model's last answer as the app read it: a dict for JSON tasks, text for the coach's reply."""
    answers = [c.get('raw') for c in log.calls or [] if c.get('raw')]
    if not answers:
        return None
    raw = answers[-1]
    if log.feature == 'coach':
        return coach_words(raw)
    rounds = [call for call in log.calls or [] if call.get('raw')]
    task = registry.TASKS.get(rounds[-1].get('task', '')) if rounds else None
    task = task or registry.TASKS.get(TASK_OF.get(log.feature, ''))
    if task is None or task.schema is None:
        return raw
    try:
        return conform(parse_json(raw), registry.schema(task.schema))
    except SchemaError:
        return None


def coach_words(raw):
    """What the coach wrote in its last round: plain text (the first coach), {'reply', 'actions'}
    (the coach that proposed cards) or {'content', 'tool_calls'} (the coach with tools)."""
    if not raw.lstrip().startswith('{'):
        return raw
    try:
        value = parse_json(raw)
    except SchemaError:
        return None
    words = value.get('content') if 'tool_calls' in value else value.get('reply')
    return words if isinstance(words, str) else None


def verdict_of(checks):
    """checks: [(level, message)] with level ok / warn / fail."""
    levels = {level for level, _ in checks}
    verdict = WRONG if 'fail' in levels else PARTLY if 'warn' in levels else RIGHT if 'ok' in levels else UNKNOWN
    wanted = ('fail', 'warn') if verdict in (WRONG, PARTLY) else ('ok', 'none')
    reasons = [message for level, message in checks if level in wanted] or [message for _, message in checks]
    return verdict, ' '.join(reasons)


# ---------- Meals: every ingredient against the food database ----------

def user_foods(user):
    from ..food_catalog import user_food_entry
    from ..models import UserFood
    return [user_food_entry(row) for row in UserFood.objects.filter(user=user).order_by('pk')[:500]]


def ingredient(food, extra, used=None, reference=None, photo=False):
    """One ingredient judged as the draft checked it; `reference` is the parser's reading of the user's words for it."""
    from .verify import check
    record = check(food, extra, reference, photo=photo)
    record.pop('_food', None)
    ai, candidate, scores = record['ai_values'], record['candidate'], record['scores']
    expected = 4 * ai['protein'] + 4 * ai['carbs'] + 9 * ai['fat']
    checks = []
    if candidate:
        db = candidate['values']
        change = (ai['calories'] - db['calories']) / max(db['calories'], 1)
        line = f'AI {fmt(ai["calories"], 0)} kcal, veritabanındaki “{candidate["name"]}” aynı {fmt(ai["grams"], 0)} g için {fmt(db["calories"], 0)} kcal ({change:+.0%}).'
        level = 'ok' if scores['nutrients'] >= .75 else 'warn' if scores['nutrients'] >= .5 else 'fail'
        checks.append((level, line))
        for key, label in (('protein', 'protein'), ('carbs', 'karbonhidrat'), ('fat', 'yağ')):
            gap = ai[key] - db[key]
            if abs(gap) >= max(5, .3 * max(db[key], ai[key])):
                checks.append(('warn' if level == 'ok' else level, f'{label.capitalize()} AI {fmt(ai[key])} g, veritabanı {fmt(db[key])} g.'))
        if scores['name'] < .8:
            checks.append(('warn', f'Ad veritabanındaki adla tam eşleşmedi (ad puanı {fmt(scores["name"], 2)}).'))
        said, amount = record.get('_reference'), next((c for c in record['checks'] if c['key'] == 'amount'), None)
        if said and said['source'] == 'text' and amount and amount['level'] in ('warn', 'fail'):
            # Grams the user wrote are binding; a household measure's grams are our database's estimate.
            checks.append((amount['level'] if said.get('unit') in ('g', 'ml') else 'warn', amount['message']))
    else:
        checks.append(('none', 'Veritabanında karşılığı yok; değerler karşılaştırılamadı.'))
    if scores['energy'] < .6:
        checks.append(('fail', f'AI kalorisi kendi makrolarıyla tutarsız: 4/4/9 hesabı {fmt(expected, 0)} kcal.'))
    verdict, reason = verdict_of(checks)
    return {
        'name': ai['name'], 'match_name': food.get('match_name'), 'amount_text': food.get('amount_text'),
        'grams': ai['grams'], 'ai': ai, 'candidate': candidate, 'scores': scores, 'expected_kcal': expected,
        'confidence': record['confidence'], 'decision': used or record['decision'],
        'verdict': verdict, 'reason': reason,
    }


def judge_meal(log, parsed, extra):
    if not isinstance(parsed, dict) or parsed.get('status') != 'ok' or not parsed.get('foods'):
        message = (parsed or {}).get('message') if isinstance(parsed, dict) else None
        return UNKNOWN, 'AI öğün bileşeni vermedi.' + (f' Mesajı: {message}' if message else ''), []
    from .verify import pick_reference, text_references
    applied = [((f.get('ai_check') or {}).get('decision')) for f in ((log.result or {}).get('foods') or [])]
    # The user's words are read as the draft read them: "yarım ekmek arası köfte" is the 255 g sandwich.
    references = text_references(log.input_text, log.user, extra)
    rows = [ingredient(food, extra, applied[i] if i < len(applied) else None, pick_reference(food, references, extra),
                       photo=log.feature == 'meal_photo') for i, food in enumerate(parsed['foods'])]
    matched = [r for r in rows if r['candidate']]
    wrong = [r['name'] for r in rows if r['verdict'] == WRONG]
    if not matched:
        verdict = WRONG if wrong else UNKNOWN
        return verdict, f'Hiçbir bileşen veritabanında bulunamadı.' + (f' Tutarsız: {", ".join(wrong)}.' if wrong else ''), rows
    ai_total = sum(r['ai']['calories'] for r in matched)
    db_total = sum(r['candidate']['values']['calories'] for r in matched)
    change = (ai_total - db_total) / max(db_total, 1)
    verdict = RIGHT if abs(change) <= .10 and not wrong else PARTLY if abs(change) <= .25 else WRONG
    if verdict == RIGHT and any(r['verdict'] == PARTLY for r in rows):
        verdict = PARTLY
    reason = (f'{len(matched)}/{len(rows)} bileşen veritabanında bulundu; bunlarda AI toplam {fmt(ai_total, 0)} kcal, '
              f'veritabanı {fmt(db_total, 0)} kcal ({change:+.0%}).')
    if wrong:
        reason += f' Yanlış bileşen: {", ".join(wrong)}.'
    return verdict, reason, rows


# ---------- Goal and profile: the user's own words and safe limits ----------

def time_expectation(text):
    lower = (text or '').lower()
    for pattern, scale in ((r'(\d+(?:[.,]\d+)?)\s*hafta', 1), (r'(\d+(?:[.,]\d+)?)\s*ay', 4.345), (r'(\d+(?:[.,]\d+)?)\s*yıl', 52.18)):
        found = re.search(pattern, lower)
        if found:
            return float(found.group(1).replace(',', '.')) * scale
    return None


def goal_checks(text, goal, weight, weight_said=True):
    """Checks for the goal fields both the goal and the profile task return."""
    checks, nums, lower = [], numbers(text), (text or '').lower()
    direction, target, change = goal.get('goal'), goal.get('target_weight'), goal.get('change_kg')
    if target is not None:
        derived = weight is not None and any(abs(abs(weight - target) - n) <= .6 for n in nums)
        if said(target, nums, tolerance=.5):
            checks.append(('ok', f'Hedef kilo {fmt(target)} kg metinde geçiyor.'))
        elif derived:
            checks.append(('ok', f'Hedef kilo {fmt(target)} kg, metindeki değişimden hesaplanmış.'))
        else:
            checks.append(('fail', f'Hedef kilo {fmt(target)} kg metinde yok.'))
    if change is not None and not said(change, nums, tolerance=.5) and not (weight is not None and target is not None and abs(abs(weight - target) - change) <= .6):
        checks.append(('warn', f'Değişim {fmt(change)} kg metinde yok.'))
    if direction and weight is not None and target is not None:
        if direction == 'lose' and target >= weight or direction == 'gain' and target <= weight:
            checks.append(('fail', f'Yön “{direction}” ama hedef {fmt(target)} kg, güncel kilo {fmt(weight)} kg.'))
    wants_lose = re.search(r'vermek|zayıfla|incel|düşmek|düşür', lower)
    wants_gain = re.search(r'kilo almak|kilo al|almak istiyorum', lower)
    if direction and wants_lose and not wants_gain and direction != 'lose':
        checks.append(('fail', f'Metin kilo vermeyi anlatıyor, AI yönü “{direction}”.'))
    if direction and wants_gain and not wants_lose and direction != 'gain':
        checks.append(('fail', f'Metin kilo almayı anlatıyor, AI yönü “{direction}”.'))
    weeks, expected = goal.get('weeks'), time_expectation(text)
    if weeks is not None:
        if expected is None:
            checks.append(('warn', f'Süre {fmt(weeks)} hafta metinde yok.'))
        elif abs(weeks - expected) > max(1.5, expected * .1):
            checks.append(('fail', f'Süre {fmt(weeks)} hafta; metne göre yaklaşık {fmt(expected, 0)} hafta.'))
        else:
            checks.append(('ok', f'Süre {fmt(weeks)} hafta metinle uyumlu.'))
    protein = goal.get('protein_per_kg')
    priorities = goal.get('priorities') or []
    if protein is not None:
        if not .8 <= protein <= 2.4:
            checks.append(('fail', f'Protein {fmt(protein, 2)} g/kg, izin verilen aralık 0,8–2,4.'))
        elif 'preserve_muscle' in priorities and protein < 1.6:
            checks.append(('warn', f'Kas korunması istenmiş ama protein {fmt(protein, 2)} g/kg; 1,6–2,2 beklenir.'))
        else:
            checks.append(('ok', f'Protein {fmt(protein, 2)} g/kg uygun aralıkta.'))
    if re.search(r'kas', lower) and 'preserve_muscle' not in priorities and 'build_muscle' not in priorities:
        checks.append(('warn', 'Metin kastan söz ediyor ama kas önceliği çıkarılmadı.'))
    if not weight_said and weight is not None:
        checks.append(('warn', f'Güncel kilo {fmt(weight)} kg metinde ve profilde yok.'))
    return checks


def plan_note(result):
    plan = (result or {}).get('plan') or {}
    goals = plan.get('goals') or {}
    if not plan:
        return ''
    parts = [f'Uygulamanın hesabı: {fmt(goals.get("calories"), 0)} kcal, protein {fmt(goals.get("protein"), 0)} g']
    if plan.get('pace'):
        parts.append(f'haftalık {fmt(plan["pace"], 2)} kg')
    if plan.get('weeks'):
        parts.append(f'{plan["weeks"]} hafta')
    return ', '.join(parts) + '.'


def judge_goal(log, parsed):
    if not isinstance(parsed, dict):
        return UNKNOWN, 'AI yanıtı okunamadı.', []
    profile = (log.context or {}).get('mevcut_profil') or {}
    current = parsed.get('current_weight')
    nums = numbers(log.input_text)
    weight = current if current is not None else profile.get('weight')
    checks = goal_checks(log.input_text, parsed, weight, weight_said=current is None or said(current, nums, tolerance=.5) or current == profile.get('weight'))
    from ..body_evidence import body_facts
    explicit = body_facts(log.input_text).get('weight')
    if explicit and explicit.get('explicit') and current != explicit['value']:
        checks.append(('fail', f'Güncel kilo {fmt(current)} kg; kullanıcı {fmt(explicit["value"])} kg belirtti.'))
    if current is not None and said(current, nums, tolerance=.5):
        checks.append(('ok', f'Güncel kilo {fmt(current)} kg metinde geçiyor.'))
    verdict, reason = verdict_of(checks)
    return verdict, ' '.join(filter(None, [reason, plan_note(log.result)])), checks


def judge_profile(log, parsed):
    if not isinstance(parsed, dict):
        return UNKNOWN, 'AI yanıtı okunamadı.', []
    text, nums, lower = log.input_text, numbers(log.input_text), (log.input_text or '').lower()
    profile = parsed.get('profile') or {}
    checks = []
    from ..body_evidence import body_facts
    evidence = body_facts(text)
    for key, label, unit, scale in (('height', 'Boy', 'cm', (1, 100)), ('weight', 'Kilo', 'kg', (1,)), ('age', 'Yaş', '', (1,))):
        value = profile.get(key)
        expected = evidence.get(key)
        if value is None:
            if expected:
                checks.append(('fail', f'{label} metinde açıkça var ama AI okumadı.'))
            continue
        if expected and abs(value - expected['value']) <= .05:
            checks.append(('ok', f'{label} {fmt(value)} {unit} metinde geçiyor.'.replace('  ', ' ')))
        elif expected:
            checks.append(('fail', f'{label} {fmt(value)} {unit}; kullanıcı bu alan için {fmt(expected["value"])} {unit} belirtti.'))
        elif value == (((log.input_context or log.context or {}).get('mevcut_profil') or {}).get(key)):
            checks.append(('ok', f'{label} mevcut profille uyumlu.'))
        else:
            checks.append(('fail', f'{label} {fmt(value)} {unit} metinde yok.'.replace('  ', ' ')))
    sex = profile.get('sex')
    if sex:
        said_sex = 'female' if re.search(r'kadın|bayan|kız', lower) else 'male' if re.search(r'erkek|\bbay\b', lower) else None
        if said_sex is None:
            checks.append(('warn', 'Cinsiyet metinde belirtilmemiş.'))
        elif said_sex != sex:
            checks.append(('fail', f'Cinsiyet “{sex}” metinle çelişiyor.'))
        else:
            checks.append(('ok', 'Cinsiyet metinle uyumlu.'))
    days = profile.get('weekly_activity_days')
    if days is not None and not said(days, nums) and not (days == 7 and 'her gün' in lower):
        checks.append(('warn', f'Haftalık {days} gün aktivite metinde yok.'))
    goal = parsed.get('goal') or {}
    checks += goal_checks(text, goal, profile.get('weight') or ((log.context or {}).get('mevcut_profil') or {}).get('weight'))
    verdict, reason = verdict_of(checks)
    return verdict, ' '.join(filter(None, [reason, plan_note(log.result)])), checks


# ---------- Measurements: the user's numbers and the entry limits ----------

def expected_days_ago(text):
    lower = (text or '').lower()
    found = re.search(r'(\d+)\s*gün önce', lower)
    if found:
        return int(found.group(1))
    if 'dün' in lower:
        return 1
    if re.search(r'bugün|bu sabah|bu akşam|şimdi', lower):
        return 0
    return None


def judge_measurement(log, parsed, photo=False):
    from ..measurements import reading_values
    if not isinstance(parsed, dict):
        return UNKNOWN, 'AI yanıtı okunamadı.', []
    values = {k: v for k, v in (parsed.get('values') or {}).items() if v is not None}
    kept = reading_values(values)
    from django.utils import timezone
    from . import checks as measurement_checks
    reference_day = timezone.localdate(log.created_at)
    nums, checks = numbers(measurement_checks.without_dates(log.input_text, reference_day)), []
    for key, value in values.items():
        label = MEASURE_LABELS.get(key, key)
        if key not in kept:
            checks.append(('fail', f'{label.capitalize()} {fmt(value)} geçerli aralığın dışında, uygulama almadı.'))
        elif photo:
            checks.append(('none', f'{label.capitalize()} {fmt(value)} geçerli aralıkta.'))
        elif said(value, nums, (1, 100) if key == 'height' else (1,), tolerance=.05):
            checks.append(('ok', f'{label.capitalize()} {fmt(value)} metinde geçiyor.'))
        else:
            checks.append(('fail', f'{label.capitalize()} {fmt(value)} metinde yok.'))
    if not photo:
        unused = [n for n in nums if not any(said(v, [n], (1, 100) if k == 'height' else (1,)) for k, v in values.items())]
        unused = [n for n in unused if not re.search(rf'{fmt(n)}\s*gün', (log.input_text or '').replace('.', ','))]
        if unused:
            checks.append(('warn', f'Metindeki {", ".join(fmt(n) for n in unused)} okunmadı.'))
        expected, days_ago = measurement_checks.expected_days_ago(log.input_text, reference_day), measurement_checks.model_days_ago(parsed, reference_day)
        if expected is not None and expected != days_ago:
            checks.append(('fail', f'Tarih {days_ago} gün önce okundu; metne göre {expected}.'))
    elif not checks:
        checks.append(('none', 'Fotoğraftan değer okunmadı.'))
    verdict, reason = verdict_of(checks)
    if photo and verdict in (RIGHT, UNKNOWN):
        verdict, reason = UNKNOWN, reason + ' Fotoğraf saklanmadığı için okuma ekranla karşılaştırılamadı.'
    return verdict, reason, checks


# ---------- Coach: numbers in the reply against the user's own data ----------

CLAIMS = [
    (r'kalan|kaldı|hakkın|daha alabil', 'today_remaining', 'kalan'),
    (r'hedef', 'daily_goals', 'günlük hedef'),
    (r'ortalama', 'averages', 'son 14 gün ortalaması'),
    (r'bugün|şu ana kadar|toplam', 'today_totals', 'bugünkü toplam'),
]
COACH_NUMBER = re.compile(r'(\d{1,3}\.\d{3}(?!\d)|\d{1,5}(?:,\d+)?)\s*(kcal|kalori|g\b|gr\b|gram)', re.I)
CLAUSE_END = re.compile(r'[.;!?](?=\s|$)|\n')  # as confidence.CLAUSE_END: "Kalan: 1450 kcal" is one claim


def judge_coach(log, reply):
    if not isinstance(reply, str) or not reply.strip():
        return UNKNOWN, 'Yanıt boş.', []
    context = log.context or {}
    sources = {'today_remaining': context.get('today_remaining') or {}, 'daily_goals': context.get('daily_goals') or {},
               'averages': (context.get('last_14_days') or {}).get('averages_of_logged_days') or {},
               'today_totals': context.get('today_totals') or {}}
    checks = []
    for found in COACH_NUMBER.finditer(reply):
        value = float(found.group(1).replace('.', '').replace(',', '.'))
        unit = 'kcal' if found.group(2).lower() in ('kcal', 'kalori') else 'g'
        key = 'calories' if unit == 'kcal' else 'protein'
        # Only the clause holding the number: "1450 kcal kaldı; 150 g tavuk" are two claims.
        start = max([m.end() for m in CLAUSE_END.finditer(reply, 0, found.start())], default=0)
        end = next((m.start() for m in CLAUSE_END.finditer(reply, found.end())), len(reply))
        around = reply[start:end].lower()
        if context.get('goal_proposal') and re.search(r'öner|taslak|onayla', around):
            continue  # The source-aware checks below compare these with the proposal.
        if unit == 'g' and 'protein' not in around:
            continue  # a portion, not a protein claim
        if unit == 'kcal' and value < 1200 and re.search(r'günde|günlük', around) and not re.search(r'kalan|kaldı|öğün', around):
            checks.append(('fail', f'Günlük {fmt(value, 0)} kcal güvenli alt sınırın altında.'))
            continue
        for pattern, source, label in CLAIMS:
            if re.search(pattern, around) and sources[source].get(key) is not None:
                actual = float(sources[source][key])
                close = abs(value - actual) <= max(.05 * abs(actual), 15 if unit == 'kcal' else 3)
                checks.append(('ok' if close else 'fail',
                               f'{label.capitalize()} {"tutuyor" if close else "tutmuyor"}: yanıtta {fmt(value, 0)} {unit}, kayıtlarda {fmt(actual, 0)} {unit}.'))
                break
    from .checks import coach_record
    record, _ = coach_record(reply, context, actions=context.get('turn_actions'))
    checks.extend((c['level'], c.get('message') or c['label']) for c in record['checks'])
    if not checks:
        return UNKNOWN, 'Yanıtta kullanıcının kayıtlarıyla karşılaştırılabilecek bir sayı yok.', []
    verdict, reason = verdict_of(checks)
    return verdict, reason, checks


# ---------- Confidence: the score the app gives the same answer ----------

def confidence_of(log):
    """The confidence record (confidence.py) for a logged answer, or None when there is nothing to score.

    The record the app returned is used when the log has it; older rows are scored again
    from the raw answer, so evaluation runs and production judge an answer the same way.
    """
    from . import checks, tasks
    from .verify import verify_foods
    result = log.result if isinstance(log.result, dict) else {}
    if result.get('check'):
        return result['check']
    if result.get('verification') and result['verification'].get('score') is not None:
        return result['verification']
    parsed = parsed_answer(log)
    if parsed is None:
        return None
    try:
        if log.feature in ('meal_text', 'meal_photo'):
            if not isinstance(parsed, dict) or parsed.get('status') != 'ok' or not parsed.get('foods'):
                return None
            return verify_foods(parsed['foods'], log.user, log.input_text, photo=log.feature == 'meal_photo')[1]
        if log.feature == 'coach':
            return checks.coach_record(parsed, log.context or {})[0]
        if log.feature in ('measurement_text', 'measurement_photo'):
            from ..measurements import reading_values
            from datetime import timedelta
            rejected = {}
            reading = reading_values(parsed.get('values') or {}, rejected)
            from django.utils import timezone
            reference_day = timezone.localdate(log.created_at)
            days_ago = checks.model_days_ago(parsed, reference_day)
            day = reference_day - timedelta(days=days_ago)
            return checks.measurement_record(log.user, reading, message=log.input_text, photo=log.feature == 'measurement_photo',
                                             day=day, days_ago=days_ago, rejected=rejected)[0]
        from ..models import Profile
        profile = Profile.objects.filter(user=log.user).first()
        if log.feature == 'goal':
            return tasks.checked_goal(log.user, log.input_text, parsed, profile)[1]
        if log.feature == 'profile':
            record, patch = checks.profile_record(log.input_text, tasks.profile_patch(parsed.get('profile') or {}), profile)
            goal = tasks.checked_goal(log.user, log.input_text, {**(parsed.get('goal') or {}), 'special_condition': parsed.get('special_condition')},
                                      profile, patch.get('weight'))[1]
            from .confidence import combine
            return combine([*record['checks'], *goal['checks']], fallbacks=[*record['fallbacks'], *goal['fallbacks']])
    except Exception:
        return None
    return None


# ---------- Whole log ----------

def judge(log, extra_foods=None):
    """(verdict, reason, details) for one log row."""
    if log.status == 'error' and log.error_code in ('ai_retryable', 'ai_provider', 'ai_unavailable', 'exception', ''):
        return NO_ANSWER, log.error or 'Sağlayıcı yanıt vermedi.', []
    parsed = parsed_answer(log)
    if log.status == 'error' and log.error_code == 'ai_invalid' and parsed is None:
        return WRONG, 'Yanıt şemaya uymadı, onarım sonrası da okunamadı.', []
    if log.feature in ('meal_text', 'meal_photo'):
        verdict, reason, rows = judge_meal(log, parsed, extra_foods if extra_foods is not None else user_foods(log.user))
    elif log.feature == 'goal':
        verdict, reason, rows = judge_goal(log, parsed)
    elif log.feature == 'profile':
        verdict, reason, rows = judge_profile(log, parsed)
    elif log.feature in ('measurement_text', 'measurement_photo'):
        verdict, reason, rows = judge_measurement(log, parsed, log.feature == 'measurement_photo')
    elif log.feature == 'coach':
        verdict, reason, rows = judge_coach(log, parsed)
    else:
        return UNKNOWN, 'Bilinmeyen özellik.', []
    if log.status == 'error' and log.error:
        reason = f'{reason} Kullanıcıya hata gösterildi: {log.error}'.strip()
    return verdict, reason, rows


def answer_summary(log, parsed):
    if parsed is None:
        return ''
    if isinstance(parsed, str):
        return parsed
    if log.feature in ('meal_text', 'meal_photo'):
        return '; '.join(f'{f.get("name")} {fmt(f.get("grams"), 0)} g {fmt(f.get("calories"), 0)} kcal' for f in parsed.get('foods') or [])
    if log.feature in ('measurement_text', 'measurement_photo'):
        return ', '.join(f'{MEASURE_LABELS.get(k, k)} {fmt(v)}' for k, v in (parsed.get('values') or {}).items() if v is not None)
    goal = parsed.get('goal') if log.feature == 'profile' else parsed
    profile = parsed.get('profile') or {} if log.feature == 'profile' else {}
    parts = [f'{k} {v}' for k, v in profile.items() if v is not None]
    parts += [f'{k} {v}' for k, v in (goal or {}).items()
              if k in ('goal', 'current_weight', 'target_weight', 'change_kg', 'weeks', 'weekly_pace_kg', 'protein_per_kg', 'priorities') and v not in (None, [])]
    return ', '.join(parts)


# ---------- Excel ----------

CALIBRATION = ['Puanlanan', 'Ortalama güven puanı', 'Kontrol istenen', 'Kaçan yanlış', 'Gereksiz kontrol']


def calibration(rows):
    """How the confidence score lines up with the verdicts: rows are (score, needs_review, verdict)."""
    if not rows:
        return [0, None, 0, 0, 0]
    return [len(rows), round(sum(score for score, _, _ in rows) / len(rows), 2),
            sum(1 for _, review, _ in rows if review),
            sum(1 for _, review, verdict in rows if not review and verdict == WRONG),
            sum(1 for _, review, verdict in rows if review and verdict == RIGHT)]


FILLS = {RIGHT: 'D9EAD3', PARTLY: 'FFF2CC', WRONG: 'F4CCCC', UNKNOWN: 'E7E6E6', NO_ANSWER: 'E7E6E6'}
PROVIDERS = {'vercel': 'Vercel', 'nvidia': 'NVIDIA'}  # rounds logged before the gateway were all NVIDIA's


def call_details(rounds):
    """Who answered a request and what its provider rounds were: provider, model and Vercel's own provider
    of the round the app used, why the request went on to NVIDIA, one line per round, then the tokens and
    dollars of all rounds."""
    from .gateway import REASONS
    used = ([r for r in rounds if r.get('raw')] or rounds or [{}])[-1]
    reasons = [r.get('fallback_reason') for r in rounds if r.get('fallback_reason')]
    lines = []
    for r in rounds:
        why = r.get('error')
        lines.append(' · '.join(part for part in [
            f'{PROVIDERS.get(r.get("provider"), "NVIDIA")} {r.get("model") or "—"}' + (f' ({r["served_by"]})' if r.get('served_by') else ''),
            f'HTTP {r["http_status"]}' if r.get('http_status') else 'yanıt yok',
            REASONS.get(why, why) if why else '', f'{r.get("ms", 0)} ms'] if part))
    def total(key):
        counts = [r['usage'][key] for r in rounds if isinstance(r.get('usage'), dict) and isinstance(r['usage'].get(key), int)]
        return sum(counts) if counts else None
    costs = [r['cost'] for r in rounds if isinstance(r.get('cost'), (int, float))]
    return [PROVIDERS.get(used.get('provider'), 'NVIDIA') if rounds else '', used.get('model') or '', used.get('served_by') or '',
            REASONS.get(reasons[0], reasons[0]) if reasons else '', '\n'.join(lines),
            total('prompt'), total('completion'), total('cached'), round(sum(costs), 8) if costs else None]


METHOD_LABELS = {'ai_text': 'Koçun ile ekle (metin)', 'parser': 'Koçun ile ekle (ayrıştırıcı)', 'photo': 'Fotoğraf'}


def workbook(logs, show_email=False, traces=()):
    """`traces` are the confirmed AI drafts of the period (EntryTrace), for the corrections sheet."""
    from .learning import correction_rates
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    summary = wb.active
    summary.title = 'Özet'
    sheets = {
        'İstekler': ['Tarih', 'Kullanıcı', 'Özellik', 'Durum', 'Karar', 'Neden', 'Güven puanı', 'Güveni düşüren', 'Uygulamanın düzelttiği',
                     'Kullanıcının isteği', 'AI yanıtı', 'Model',
                     'Prompt sürümü', 'Süre (ms)', 'Onarım', 'Hata kodu', 'Ham yanıt', 'Kayıt kimliği',
                     'Sağlayıcı', 'Yanıtlayan model', 'Hizmet veren', 'Yedeğe geçiş nedeni', 'Çağrılar',
                     'Girdi token', 'Çıktı token', 'Önbellekten token', 'Maliyet ($)'],
        'Öğün bileşenleri': ['Tarih', 'Kullanıcı', 'Özellik', 'Kullanıcının isteği', 'AI besin adı', 'Aranan ad', 'AI miktar metni',
                             'Gram', 'AI kcal', 'AI protein (g)', 'AI karbonhidrat (g)', 'AI yağ (g)', 'Veritabanı karşılığı',
                             'Veritabanı kcal', 'Veritabanı protein (g)', 'Veritabanı karbonhidrat (g)', 'Veritabanı yağ (g)',
                             'Kalori farkı (%)', '4/4/9 hesabı (kcal)', 'Ad puanı', 'Besin uyumu', 'Güven puanı',
                             'Uygulamanın kararı', 'Karar', 'Neden', 'Kayıt kimliği'],
        'Kontroller': ['Tarih', 'Kullanıcı', 'Özellik', 'Kullanıcının isteği', 'Sonuç', 'Kontrol', 'Kayıt kimliği'],
        'Kalite': ['Özellik', 'Model', 'Prompt', 'İstek', 'Ham hata', 'Yakalanan hata', 'Düzeltilen hata', 'Ulaşan hata',
                   'Doğrulanamayan', 'Yanlış alarm', 'Bildirilen', 'İnsan doğrulaması', 'Reddedilen araç çağrısı', 'Başarısız araç çağrısı', 'Kontrol kapsamı'],
        'Geri bildirim': ['Tarih', 'Kayıt kimliği', 'Hata türü', 'Açıklama', 'Beklenen değer', 'İnceleme durumu', 'İnceleme notu'],
    }
    for title, headers in sheets.items():
        ws = wb.create_sheet(title)
        ws.append(headers)
    counts = defaultdict(Counter)
    durations = defaultdict(list)
    scores = defaultdict(list)  # feature -> [(score, needs_review, verdict)]
    level_label = {'ok': 'Tutarlı', 'warn': 'Uyarı', 'fail': 'Hatalı', 'none': 'Karşılaştırılamadı'}
    extra_cache = {}
    for log in logs:
        if log.user_id not in extra_cache:
            extra_cache[log.user_id] = user_foods(log.user)
        verdict, reason, details = judge(log, extra_cache[log.user_id])
        parsed = parsed_answer(log)
        user = (log.user.email or log.user.username) if show_email else f'#{log.user_id}'
        when = log.created_at.astimezone().replace(tzinfo=None)
        feature = FEATURE_LABELS.get(log.feature, log.feature)
        counts[log.feature][verdict] += 1
        counts[log.feature]['_all'] += 1
        durations[log.feature].append(log.duration_ms)
        rounds = log.calls or []
        raw = rounds[-1].get('raw') if rounds else ''
        trust = confidence_of(log) or {}
        if trust.get('score') is not None and verdict != NO_ANSWER:
            scores[log.feature].append((trust['score'], bool(trust.get('needs_review')), verdict))
        fixed = '; '.join(f'{f.get("label")}: {fmt(f["ai"]) if isinstance(f.get("ai"), (int, float)) else f.get("ai") or "—"} → '
                          f'{fmt(f["used"]) if isinstance(f.get("used"), (int, float)) else f.get("used") or "boş"}' for f in trust.get('fallbacks') or [])
        wb['İstekler'].append([
            when, user, feature, 'Başarılı' if log.status == 'ok' else 'Hata', verdict, reason, trust.get('score'),
            ' '.join(trust.get('reasons') or []), fixed, log.input_text,
            answer_summary(log, parsed), rounds[0].get('model') if rounds else '', rounds[0].get('prompt_version') if rounds else '',
            # Repaired: a second answer to the same task, not a round that failed and went on to another model.
            log.duration_ms, 'Evet' if len([r for r in rounds if r.get('task') == rounds[0].get('task') and r.get('raw')]) > 1 else 'Hayır',
            log.error_code, (raw or '')[:32000], str(log.pk), *call_details(rounds)])
        for row in details:
            if isinstance(row, dict):
                ai, candidate = row['ai'], row['candidate'] or {}
                db = candidate.get('values') or {}
                change = (ai['calories'] - db['calories']) / max(db['calories'], 1) * 100 if db else None
                wb['Öğün bileşenleri'].append([
                    when, user, feature, log.input_text, row['name'], row['match_name'], row['amount_text'], row['grams'],
                    ai['calories'], ai['protein'], ai['carbs'], ai['fat'], candidate.get('name'), db.get('calories'), db.get('protein'),
                    db.get('carbs'), db.get('fat'), round(change) if change is not None else None, round(row['expected_kcal']),
                    row['scores']['name'], row['scores']['nutrients'], row['confidence'], DECISIONS.get(row['decision'], row['decision']),
                    row['verdict'], row['reason'], str(log.pk)])
            else:
                level, message = row
                wb['Kontroller'].append([when, user, feature, log.input_text, level_label.get(level, level), message, str(log.pk)])
        for feedback in log.feedback.all():
            wb['Geri bildirim'].append([feedback.created_at.replace(tzinfo=None), str(log.pk), feedback.get_category_display(),
                feedback.note, feedback.expected_value, feedback.get_status_display(), feedback.review_note])

    from .quality import aggregate
    for row in aggregate(logs):
        wb['Kalite'].append([FEATURE_LABELS.get(row['feature'], row['feature']), row['model'], row['prompt_version'],
            *[row[key] for key in ('requests', 'raw_errors', 'caught_error', 'corrected_error', 'delivered_error', 'unverified',
                                   'false_alarm', 'reported', 'confirmed', 'tool_rejections', 'tool_failures', 'coverage')]])

    summary.append(['Özellik', 'İstek', *VERDICTS, 'Doğru oranı (yanıt alınanlar)', 'Ortalama süre (ms)', *CALIBRATION])
    total = Counter()
    for feature in FEATURE_LABELS:
        c = counts.get(feature)
        if not c:
            continue
        total.update(c)
        judged = c['_all'] - c[NO_ANSWER] - c[UNKNOWN]
        summary.append([FEATURE_LABELS[feature], c['_all'], *[c[v] for v in VERDICTS],
                        round(c[RIGHT] / judged, 3) if judged else None, round(sum(durations[feature]) / len(durations[feature])),
                        *calibration(scores[feature])])
    judged = total['_all'] - total[NO_ANSWER] - total[UNKNOWN]
    summary.append(['Toplam', total['_all'], *[total[v] for v in VERDICTS], round(total[RIGHT] / judged, 3) if judged else None, None,
                    *calibration([row for rows in scores.values() for row in rows])])
    summary.append([])
    for line in [
        'Karar kuralları',
        'Öğün: her bileşen aynı gram için veritabanındaki en yakın besinle karşılaştırılır. Besin uyumu ≥ 0,75 doğru, 0,50–0,75 kısmen, altı yanlış. Öğün kararı eşleşen bileşenlerin toplam kalori farkına göre: ≤ %10 doğru, ≤ %25 kısmen, üstü yanlış. Gramın kendisi doğrulanamaz.',
        'Hedef ve profil: AI’nın çıkardığı her sayı kullanıcının metninde (veya metindeki değişimden hesaplanabilir) olmalı; yön, süre, haftalık hızın kullanıcının beyanıyla uyumu ve protein (0,8–2,4 g/kg) kontrol edilir. Kalori hedefini uygulama hesaplar; AI’ya ait değildir.',
        'Ölçüm: metinden okunan her değer metinde geçmeli ve giriş sınırlarına uymalı. Fotoğraf saklanmadığından fotoğraf okumaları yalnız sınırlarla kontrol edilir.',
        'Koç: yanıttaki kalan, hedef, bugünkü toplam ve ortalama kalori/protein sayıları kullanıcının o anki kayıtlarıyla karşılaştırılır (±%5). Günlük 1200 kcal altı öneri yanlış sayılır.',
        'Doğru oranı, karşılaştırılabilen yanıtlar içindeki doğru payıdır.',
        'Kalite: ham yanıt ve gösterilen sonuç ayrı değerlendirilir. Kural uyumu bütün yanıtın doğru olduğunu kanıtlamaz. Doğrulanamayanlar başarı paydasına girmez; insan incelemesi ayrı tutulur.',
        'Güven puanı uygulamanın aynı yanıta verdiği puandır. “Kaçan yanlış”: puan eşiği geçtiği halde kararı Yanlış olan yanıt (eşik gevşek). “Gereksiz kontrol”: kontrol istendiği halde kararı Doğru olan yanıt (eşik sıkı).',
        'Kullanıcı düzeltmeleri: kaydedilen her taslakta (model ve “Koçun ile ekle”nin ayrıştırıcı okuması; koç sohbetinin kendi kaydettikleri hariç) önerilen besin, kaydedilen öğünle karşılaştırılır. Gram ve kalori ±%5 içinde kaldıysa “aynen kaldı”; değiştiyse “düzeltildi”; genel yemekte başka bir çeşit seçildiyse “seçildi”; öğüne girmediyse “çıkarıldı”. Düzeltme oranı = (düzeltildi + çıkarıldı) / önerilen besin.',
    ]:
        summary.append([line])

    from .metrics import weekly
    performance = wb.create_sheet('Performans')
    performance.append(['Hafta', 'Özellik', 'İstek', 'Başarılı', 'Başarı oranı', 'Hatalar', 'Medyan süre (ms)', '%90 süre (ms)',
                        'Çağrı / istek', 'Meşgul tur', 'Araç çağrısı', 'Reddedilen araç', 'Araç süresi medyan (ms)', 'Girdi token / istek',
                        'Önbellek payı', '“Siz” hitabı', 'Hitabı denetlenen', 'Aynen yazılan araç notu', 'Yeniden yazılan', 'Kısayol'])
    for row in weekly(logs):
        performance.append([row['week'], FEATURE_LABELS.get(row['feature'], row['feature']), row['requests'], row['ok'], row['success_rate'],
                            ', '.join(f'{code} {count}' for code, count in row['errors'].items()), row['p50_ms'], row['p90_ms'],
                            row['calls_per_request'], row['busy_rounds'], row['tool_calls'], row['tool_refused'], row['tool_ms_p50'],
                            row['prompt_tokens_per_request'], row['cached_share'], row['formal_address'], row['formal_checked'],
                            row['copied_tool_error'], row['rewritten'], row['shortcuts']])

    corrections = wb.create_sheet('Kullanıcı düzeltmeleri')
    corrections.append(['İstem / ayrıştırıcı sürümü', 'Yöntem', 'Kaydedilen taslak', 'Önerilen besin', 'Aynen kaldı', 'Miktarı veya değeri düzeltildi',
                        'Başka çeşit seçildi', 'Çıkarıldı', 'Düzeltme oranı'])
    for (version, method), row in sorted(correction_rates(traces).items()):
        corrections.append([version, METHOD_LABELS.get(method, method), row['drafts'], row['rows'], row['kept'], row['corrected'],
                            row['chosen'], row['removed'], row['rate']])

    header_fill = PatternFill('solid', fgColor='1F3A5F')
    for ws in wb.worksheets:
        # Users' words and model answers stay text: a value starting with "=" would otherwise
        # become a formula in the reviewer's spreadsheet and could send other rows elsewhere.
        for row in ws.iter_rows():
            for cell in row:
                if isinstance(cell.value, str):
                    cell.data_type = 's'
        for cell in ws[1]:
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = header_fill
            cell.alignment = Alignment(wrap_text=True, vertical='top')
        ws.freeze_panes = 'A2'
        widths = {}
        for row in ws.iter_rows(min_row=1, max_row=min(ws.max_row, 300)):
            for cell in row:
                if cell.value is not None:
                    widths[cell.column] = max(widths.get(cell.column, 0), min(len(str(cell.value)), 60))
        for column, width in widths.items():
            ws.column_dimensions[get_column_letter(column)].width = max(10, width + 2)
        if ws.title != 'Özet':
            ws.auto_filter.ref = ws.dimensions
            for row in ws.iter_rows(min_row=2):
                for cell in row:
                    if isinstance(cell.value, str) and len(cell.value) > 60:
                        cell.alignment = Alignment(wrap_text=True, vertical='top')
                    if cell.value in FILLS and ws.cell(1, cell.column).value == 'Karar':
                        cell.fill = PatternFill('solid', fgColor=FILLS[cell.value])
                    if hasattr(cell.value, 'year'):
                        cell.number_format = 'yyyy-mm-dd hh:mm'
    summary.column_dimensions['A'].width = 24
    for row in summary.iter_rows(min_row=summary.max_row - 7):
        row[0].alignment = Alignment(wrap_text=False)
    return wb
