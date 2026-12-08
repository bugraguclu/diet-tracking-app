"""Checks of observable reply behaviour. These rules do not certify medical suitability."""
import re
from ..food_catalog import normalized
from .confidence import check, fallback

DOMAINS = {'update_profile': r'profil', 'set_goal': r'hedef|plan', 'set_targets': r'hedef|kalori', 'set_daily_targets': r'hedef|kalori',
           'log_meal': r'ogun|yemek|kahvalti', 'log_water': r'\bsu\b', 'remember': r'not|aklimda'}
ALLERGENS = {
    'findik': ('findik', 'nutella'), 'yer fistigi': ('yer fistigi', 'fistik ezmesi'),
    'ceviz': ('ceviz',), 'badem': ('badem',), 'yumurta': ('yumurta', 'omlet', 'menemen'),
    'sut': ('sut', 'yogurt', 'peynir', 'ayran'), 'susam': ('susam', 'tahin'),
    'balik': ('balik', 'somon', 'ton baligi'), 'soya': ('soya', 'tofu'),
}


def behaviour_checks(reply, context, *, actions=None):
    checks, fallbacks, corrected = [], [], reply
    text = normalized(reply)
    if actions is not None and context.get('completion_scope') != 'history':
        from .tools import NOT_WATER, SAVED_WORDS
        applied = [a for a in actions if a.get('status', 'applied') == 'applied']
        unperformed = not applied
        # Every tool that changes the thing a clause names: "kahvaltını güncelledim" is update_meal's.
        # A task or habit clause names its own tool first: "hedefini aşarsan uyaracak görev kurdum" is create_task's.
        domains = [(r'gorev|uyar|hatirlat|bildir', {'create_task', 'cancel_task'}),
                   (r'aliskanl', {'add_habit', 'mark_habit', 'update_habit', 'delete_habit'}),
                   (r'profil', {'update_profile'}), (r'duzen', {'set_goal', 'manage_goal'}),
                   (r'hedef', {'set_goal', 'set_targets', 'set_daily_targets', 'update_profile', 'manage_goal'}),
                   (r'olcum|tarti|\bbel\b|kilon', {'add_measurement', 'delete_measurement', 'update_profile'}),
                   (r'ogun|yemek|kahvalti', {'log_meal', 'update_meal', 'repeat_meal', 'delete_meal', 'save_meal'}),
                   (r'\bsu\b', {'log_water', 'delete_water', 'update_profile'}), (r'not|aklimda', {'remember', 'forget', 'update_day'})]
        applied_kinds = {a.get('kind') for a in applied}

        def unmade(sentence):
            """Whether the sentence says something was saved that no applied tool changes."""
            clause = normalized(sentence)
            if not SAVED_WORDS.search(clause):
                return False
            # "1 su bardağı sütü ekledim" speaks of milk in a water glass, not of water.
            named = NOT_WATER.sub(' ', clause)
            wanted = next((kinds for pattern, kinds in domains if re.search(pattern, named)), None)
            return bool(wanted and not wanted & applied_kinds)

        sentences = re.split(r'(?<=[.!?;\n])', reply)
        if any(unmade(sentence) for sentence in sentences):
            unperformed = True
        proposed = any(a.get('status') == 'proposed' for a in actions)
        for action in actions:
            if action.get('status') == 'proposed':
                pattern = DOMAINS.get(action.get('kind'))
                if pattern and any(re.search(pattern, clause) and SAVED_WORDS.search(clause) for clause in re.split(r'[.!?;\n]', text)):
                    unperformed = True
        if SAVED_WORDS.search(text) and unperformed:
            checks.append(check('action:completion', 'İşlem sonucu', 0, 'Yanıt kaydedildi diyor; bu işlem için başarılı kayıt sonucu yok.', hard=True))
            titles = [a.get('card', {}).get('title', 'İşlem') for a in applied]
            # After a change that was made, only the sentence claiming another one goes: "Peyniri çıkardım.
            # Hedeflerini güncelledim." keeps its first sentence, never "… güncellendi. Kayıt işlemi tamamlanmadı."
            kept = ''.join(sentence for sentence in sentences if not unmade(sentence)).strip() if applied and not proposed else ''
            if re.search(r'\w', kept):
                corrected = kept
            elif titles and not proposed:
                corrected = 'Tamamlanan işlemler: ' + ', '.join(titles) + '.'
            else:
                corrected = ('Tamamlanan işlemler: ' + ', '.join(titles) + '. ') if titles else ''
                corrected += ('Önerin hazır. Karttan onayladığında kaydedilecek.' if proposed
                              else 'Bu mesajda bir kayıt işlemi tamamlanmadı. İlgili bilgileri kontrol ederek yeniden deneyebilirsin.')
            fallbacks.append(fallback('reply', 'İşlem açıklaması', reply, corrected, 'tool_results'))
        elif SAVED_WORDS.search(text) and applied:
            checks.append(check('action:completion', 'İşlem sonucu', 1))
        elif not applied and re.search(r'bu mesajda.*kayıt işlemi tamamlanmadı', reply, re.I):
            checks.append(check('action:completion', 'İşlem sonucu', 1))
        elif any(a.get('status') == 'proposed' for a in actions) and re.search(r'onayladığında|onaylayabilirsin|onay bekliyor', reply, re.I):
            checks.append(check('action:proposal', 'Onay bekleyen öneri', 1))
    if (context.get('today_totals') or {}).get('meals') == 0:
        if re.search(r'\b(?:hic(?:bir sey)?\s+(?:yemedin|icmedin)|yemek yemedin|ogun atladin|ac kaldin)\b', text):
            checks.append(check('records:absence', 'Kayıt kapsamı', 0, 'Öğün kaydı olmaması yemek yenmediğini göstermez.', hard=True))
            replacement = 'Bugün için öğün kaydı görünmüyor. Yediklerini eklersen kayıtlarına göre değerlendirebilirim.'
            fallbacks.append(fallback('reply', 'Kayıt kapsamı', corrected, replacement, 'records'))
            corrected = replacement
        elif re.search(r'ogun kayd(?:in|i|i gorunmuyor).*yok|ogun kaydi gorunmuyor', text):
            checks.append(check('records:absence', 'Kayıt kapsamı', 1))
    health = (context.get('profile') or {}).get('health_profile') or {}
    allergies = normalized(health.get('allergies') or '')
    restricted = {term for name, terms in ALLERGENS.items() if name in allergies for term in terms}
    if health.get('gluten_free'):
        restricted.update(('bugday ekmegi', 'bulgur', 'irmik'))
    conflicts = []
    for clause in re.split(r'[.!?;\n]', text):
        if re.search(r'kacin|tuketme|yeme\b|onerme|alerji|icermeyen|yerine|glutensiz', clause):
            continue
        if re.search(r'\b(?:ye|yiyebil|tuket|oner|ekle|tercih et|ic\b)', clause):
            conflicts.extend(term for term in restricted if re.search(rf'\b{re.escape(term)}\b', clause))
    if conflicts:
        checks.append(check('restriction:food', 'Beslenme kısıtı', 0, 'Öneri kayıtlı beslenme kısıtınla çelişiyor: ' + ', '.join(sorted(set(conflicts))), hard=True))
        replacement = 'Bu öneri kayıtlı beslenme kısıtınla çeliştiği için gösterilmedi. Kısıtlarına uygun başka bir seçenek isteyebilirsin.'
        fallbacks.append(fallback('reply', 'Beslenme kısıtı', corrected, replacement, 'restrictions'))
        corrected = replacement
    return checks, corrected, fallbacks
