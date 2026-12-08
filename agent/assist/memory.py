"""One write path for coach, background extraction and user corrections.

The model proposes a fact; an exact user quotation, polarity and uncertainty checks
ground it. These conservative checks are not a general natural-language entailment
proof. Unsupported/ambiguous health statements remain outside the health profile.
Profile is the authority for linked health facts; notes carry their provenance.
"""
import re
from contextlib import contextmanager
from contextvars import ContextVar
from django.db import transaction
from django.utils import timezone
from ..food_catalog import normalized
from ..health_profile import HEALTH_KEYS, health_profile_values
from ..models import ChatMessage, CoachNote, Profile
from ..services import APIError, text

LIMIT = 30
FIELDS = ('text', 'category', 'fact_key', 'fact_value', 'source', 'source_message_id', 'source_quote')
UNCERTAIN = re.compile(r'\b(acaba|belki|sanirim|galiba|eger|varsay|ornegin|olabilir|olsa|olsay|suphe|tahmin|ihtimal|'
                       r'sanki|dusunuyor|zanned|zannet|bilmiyor)\w*')
QUESTION = re.compile(r'\?|\b(mi|mu|miyim|muyum|midir|mudur|misin|musun|miydi|muydu)\b')
OTHERS = re.compile(r'\b(?:(?:annem|babam|kardesim|arkadasim|esim|kocam|karim|sevgilim|nisanlim|oglum|kizim|cocugum|cocuklarim|ablam|abim|'
                    r'agabeyim|teyzem|dayim|amcam|halam|yegenim|torunum|hastam|danisanim|musterim)\w*|'
                    r'(?:annesi|babasi|kardesi|arkadasi|esi|kocasi|karisi|oglu|kizi|cocugu|sevgilisi)(?:nin|nde|ne|ni)?)\b')
# What was true once, or what the user intends, is not a lasting fact about them now.
PAST = re.compile(r'\b(?:eskiden|onceden|bir zamanlar|vardi\w*|yoktu\w*|gecti|gecmisti|kalmadi|iyilesti|duzeldi|biraktim)\b'
                  r'|\w+y(?:di|du)(?:m|k|n|niz)?\b|\w+yordu\w*')
INTENT = re.compile(r'\b(?:dusunuyorum|planliyorum|niyetindeyim|niyetim|istiyorum|isterim)\b|\w+(?:acak|ecek|acag|eceg)\w*')
TEMPORARY = re.compile(r'\b(bugun|simdilik|bu aksam|bu sabah|yarin)\b')
# Besides “yok”, “değil” and “-miyor”, the negative aorist people use for habits: “kırmızı et yemem”.
NEGATIVE = re.compile(r'\b(yok\w*|degil\w*|olmad\w*|\w*miyor\w*|\w*muyor\w*|yemem|yiyemem|icmem|icemem|sevmem|istemem|'
                      r'yapmam|tuketmem|kullanmam)\b')
# Words that ask the coach to keep what was said a little earlier, rather than in the latest message
# (“hatırlat” asks for a reminder task, not a note).
KEEP_REQUEST = re.compile(r'\b(hatirla(?!t)\w*|unutma\w*|not al\w*|not et\w*|aklinda tut\w*)')
# One health fact per note: the note's key decides which profile field it changes.
HEALTH_TOPICS = (r'alerji', r'laktoz.*(?:intoler|hassas)', r'glutensiz')
FLAG_LABELS = {'lactose_intolerance': 'Laktoz intoleransı', 'gluten_free': 'Glutensiz beslenme'}
_turn = ContextVar('coach_memory_turn', default=None)


@contextmanager
def turn_guard(user):
    """Around a coach turn: a note the user edits or deletes meanwhile (in the notes window) is not
    overwritten by that turn's own writes or by the scan of its message, which were based on the old note."""
    revision = Profile.objects.filter(user=user).values_list('memory_revision', flat=True).first() or 0
    token = _turn.set({'user_id': user.pk, 'revision': revision})
    try:
        yield
    finally:
        _turn.reset(token)


def turn_revision(user):
    """The revision the coach's turn saw (with its own writes), or the current one outside a turn."""
    current = _turn.get()
    if current is not None and current['user_id'] == user.pk:
        return current['revision']
    return Profile.objects.get(user=user).memory_revision


def check_turn(profile):
    current = _turn.get()
    if current is not None and current['user_id'] == profile.user_id and current['revision'] != profile.memory_revision:
        raise APIError('Notlar bu konuşma sırasında kullanıcı tarafından değiştirildi. Güncel bilgiyi yeniden sor.', 409, 'memory_conflict')


def state(note):
    return {key: getattr(note, key) for key in FIELDS} | {'updated_at': note.updated_at.isoformat()}


def bump(profile, *, own_turn=False, by_user=False):
    """`by_user`: the user changed the notes themselves, so a later scan does not take a fact back
    from a message they sent before (memory_worker.said)."""
    profile.memory_revision += 1
    fields = {'memory_revision': profile.memory_revision}
    if by_user:
        fields['memory_edited_at'] = profile.memory_edited_at = timezone.now()
    Profile.objects.filter(pk=profile.pk).update(**fields)
    current = _turn.get()
    if own_turn and current is not None and current['user_id'] == profile.user_id:
        current['revision'] = profile.memory_revision


def negative(value):
    return bool(NEGATIVE.search(normalized(value)))


def clauses(value):
    return [part.strip() for part in re.split(r'(?<!\d)\.|\.(?!\d)|[!;\n]+|,(?!\d)|\b(?:ama|fakat)\b', value) if part.strip()]


def scope_correction(part, note):
    """The common unpunctuated “sabah değil akşam ...” correction."""
    correction = re.search(r'\b(sabah|aksam|ogle|gece)\w*\s+degil\s+(sabah|aksam|ogle|gece)', normalized(part))
    if correction and correction.group(2) in normalized(note) and correction.group(1) not in normalized(note):
        return part[correction.start(2):]
    return part


def evidence(note, said, quote=''):
    from .tools import note_words, Turn
    wanted = note_words(note)
    if not wanted:
        raise APIError('Not, kullanıcı hakkında açık bir bilgi içermeli.')
    candidates = []
    # Seen live (Nemotron 3.5): the quote sent inside its own quotation marks, or with another case.
    quote = normalized((quote or '').strip().strip('"“”‘’\'«»').strip())
    for message in said:  # latest first; a newer denial must not fall back to an older assertion
        if quote:
            if quote not in normalized(message):
                related = [part for part in clauses(message)
                           if len(wanted & note_words(part)) >= (len(wanted) + 1) // 2]
                if related and any(negative(part) != negative(note) or QUESTION.search(normalized(part)) or UNCERTAIN.search(normalized(part))
                                   or OTHERS.search(normalized(part)) or PAST.search(normalized(part)) for part in related):
                    raise APIError('Daha yeni kullanıcı mesajı bu bilgiyle çelişiyor veya belirsiz; eski alıntıyla kaydetme.')
                continue
            # Inspect the enclosing clause too: a quote cannot crop out “yok”, “mi” or “annem”.
            # A quote can span the whole request. A daily fact in another
            # sentence must not make a recurring training schedule temporary.
            parts = [part for part in clauses(message)
                     if quote in normalized(part) or normalized(part) in quote]
        else:
            parts = clauses(message)
        for part in parts:
            part = scope_correction(part, note)
            heard = note_words(part)
            if len(wanted & heard) >= (len(wanted) + 1) // 2:
                candidates.append((part, message))
        if candidates:
            break
    if not candidates:
        raise APIError('Bu bilgi kullanıcının bu konuşmadaki mesajlarında yok; sözlerine yakın yaz.')
    part, message = max(candidates, key=lambda item: len(wanted & note_words(item[0])))
    if QUESTION.search(normalized(part)) or UNCERTAIN.search(normalized(part)) or OTHERS.search(normalized(part)):
        raise APIError('Soru, varsayım, belirsiz veya başkasına ait bilgi kalıcı not olamaz.')
    if TEMPORARY.search(normalized(part)):
        raise APIError('Bugüne veya geçici bir duruma ait bilgi kalıcı not olamaz.')
    if PAST.search(normalized(part)) or INTENT.search(normalized(part)):
        raise APIError('Geçmişte kalan veya niyet edilen bir durum kalıcı not olamaz.')
    if negative(part) != negative(note):
        raise APIError('Not, kullanıcının söylediğinin olumlu/olumsuz anlamını değiştiriyor.')
    for term in ('sabah', 'aksam', 'ogle', 'gece', 'vegan', 'vejetaryen'):
        if term in normalized(note) and term not in normalized(part):
            raise APIError('Notun zamanı veya beslenme tercihi kullanıcının sözleriyle eşleşmiyor.')
    from .actions import numbers_in
    turn = Turn(said=[part])
    if not all(turn.stated(number) for number in numbers_in(note)):
        raise APIError('Nottaki sayı kullanıcının sözlerinde yok.')
    return part[:2000], message


def validate_health_evidence(key, value, quotation):
    """Do not turn intolerance into allergy merely because one food word overlaps."""
    source = normalized(quotation)
    own = bool(re.search(r'\b(bende|benim)\b', source))
    if key.startswith('health.allergy.'):
        from .tools import note_words
        required = note_words(value['allergen'])
        own = own or bool(re.search(r'\balerjim\w*|\balerjiliyim\b', source))
        if not own or 'alerj' not in source or not required or not required.issubset(note_words(quotation)):
            raise APIError('Besin alerjisi için besin adı ve açık alerji beyanı gerekli.')
    elif key == 'health.lactose_intolerance' and not ('laktoz' in source and re.search(r'intol[ea]r|hassas', source)
            and (own or re.search(r'intol[ea]r[ai]nsim|hassasiyetim|hassasim', source))):
        raise APIError('Laktoz hassasiyeti açıkça belirtilmedi.')
    elif key == 'health.gluten_free' and not ('glutensiz' in source and
            (own or re.search(r'besleniyorum|beslenmiyorum|yiyorum|yemiyorum|degilim', source))):
        raise APIError('Glutensiz beslenme açıkça belirtilmedi.')


def describe(note):
    """Server-owned keys, rather than a model-invented key that could replace any fact."""
    value = normalized(note)
    if 'laktoz' in value and re.search(r'intoler|hassas', value):
        return 'health', 'health.lactose_intolerance', not negative(note)
    if 'glutensiz' in value:
        return 'health', 'health.gluten_free', not negative(note)
    allergy = re.search(r'^(.+?)\s+alerji\w*', note, re.I)
    if allergy:
        allergen = re.sub(r'^(?:Benim\s+|Bir de\s+)', '', allergy.group(1), flags=re.I).strip(' ,:')
        if normalized(allergen) not in {'besin', 'gida', 'bir', 'herhangi bir', 'hicbir'} and len(allergen) <= 80:
            return 'health', 'health.allergy.' + normalized(allergen), {'allergen': allergen, 'present': not negative(note)}
    if any(word in value for word in ('alerji', 'intoler', 'sakat', 'hastali', 'agri')):
        return 'health', '', None
    if re.search(r'antren|spor|yuruyus', value) and re.search(r'sabah|aksam|saat|hafta|gun|pazartesi|sali|carsamba|persembe|cuma|cumartesi|pazar', value):
        topic = 'frequency' if 'hafta' in value else 'days' if re.search(r'pazartesi|sali|carsamba|persembe|cuma|cumartesi|pazar', value) else 'time'
        activity = 'walk' if 'yuruyus' in value else 'workout'
        return 'training', f'training.{activity}.{topic}', None
    if re.search(r'vejetaryen|vegan|pesketaryen', value):
        return 'diet', 'diet.style', None
    if re.search(r'uyku|uyuyor|yatiyor|uyaniyor', value):
        return 'routine', 'routine.sleep', None
    if re.search(r'yemiyor|icmiyor|sevmiyor|tercih|seviyor', value):
        return 'preference', '', None
    return 'other', '', None


def health_change(profile, key, value):
    before = dict(profile.health_profile or {})
    after = dict(before)
    if key.startswith('health.allergy.'):
        items = [item.strip() for item in re.split(r'[,;\n]', before.get('allergies', '')) if item.strip()]
        allergen = value['allergen']
        items = [item for item in items if normalized(item) != normalized(allergen)]
        if value['present']:
            items.append(allergen)
        after['allergies'] = ', '.join(items)
    elif key.startswith('health.'):
        after[key.split('.', 1)[1]] = value
    after = health_profile_values(after)
    changes = {field: {'before': before.get(field), 'after': after.get(field), 'existed': field in before}
               for field in before.keys() | after.keys() if before.get(field) != after.get(field)}
    if changes:
        profile.health_profile = after
        profile.save(update_fields=['health_profile'])
    return changes


def health_matches(profile, key, value):
    if key.startswith('health.allergy.'):
        health = profile.health_profile or {}
        return 'allergies' in health and ((normalized(value['allergen']) in allergens(health)) == value['present'])
    field = key.split('.', 1)[1]
    return field in (profile.health_profile or {}) and profile.health_profile[field] == value


def record_source(user, message, quote, source, source_message=None):
    if source_message is None and message:
        source_message = ChatMessage.objects.filter(user=user, role='user', content=message).order_by('-id').first()
    if source_message is not None and (source_message.user_id != user.pk or source_message.role != 'user'):
        raise APIError('Not kaynağı bu kullanıcıya ait değil.')
    return {'source': source, 'source_quote': quote, 'source_message_id': source_message.pk if source_message else None}


@transaction.atomic
def save_note(user, value, *, said=(), quote='', note_id=None, source='coach', source_message=None, expected=None,
              current=None):
    """`said` is the user's recent messages, latest first; `current` the ones that are this turn's request
    (by default the latest). The coach notes a fact from an older message only when asked to keep it: the
    user may have deleted that very note since."""
    value = ' '.join(text(value, 'Not', 160, True).split())
    profile = Profile.objects.select_for_update().get(user=user)
    if source == 'coach':
        check_turn(profile)
    lowered = normalized(value)
    if sum(bool(re.search(topic, lowered)) for topic in HEALTH_TOPICS) > 1 or lowered.count('alerji') > 1:
        raise APIError('Bir notta tek bir sağlık bilgisi olabilir.' if source == 'manual'
                       else 'Bir notta tek bir sağlık bilgisi olabilir; her birini ayrı notla kaydet.')
    if source == 'manual':
        quotation, message = value, ''
    else:
        quotation, message = evidence(value, said, quote)
        now = list(said[:1] if current is None else current)
        if source == 'coach' and message not in now and not KEEP_REQUEST.search(normalized(' '.join(now))):
            raise APIError('Bu bilgi kullanıcının son mesajında yok; eski mesajdan kendiliğinden not alma. '
                           'Kullanıcı hatırlamanı isterse kaydet.')
    category, key, fact_value = describe(value)
    if source != 'manual' and key.startswith('health.'):
        validate_health_evidence(key, fact_value, quotation)
    existing = list(CoachNote.objects.filter(user=user))
    row = next((item for item in existing if item.pk == note_id), None) if note_id else None
    if note_id and row is None:
        raise APIError('Bu kimlikte not yok; coach_notes içindeki id değerini kullan.', 404)
    if row and expected is not None and row.updated_at.isoformat() != expected:
        raise APIError('Not bu sırada değişti. Listeyi yenileyip tekrar düzenle.', 409, 'memory_conflict')
    if row and source != 'manual':
        old_key = row.fact_key or describe(row.text)[1]
        from .tools import note_words
        if (old_key and key != old_key) or (not old_key and not (note_words(value) & note_words(row.text))):
            raise APIError('Güncelleme aynı bilgiye ait olmalı; ayrı bir not ekle.')
    if row is None and key:
        row = next((item for item in existing if (item.fact_key or describe(item.text)[1]) == key), None)
    if source == 'background' and row and row.source_message_id and source_message and row.source_message_id > source_message.pk:
        raise APIError('Bu bilgi daha yeni bir kullanıcı mesajıyla güncellendi.', 409, 'memory_conflict')
    duplicate = next((item for item in existing if normalized(item.text) == normalized(value) and (row is None or item.pk != row.pk)), None)
    if duplicate:
        if row is not None:
            raise APIError('Bu bilgi başka bir notta zaten var.', 409, 'memory_duplicate')
        return duplicate, None
    if row and normalized(row.text) == normalized(value) and row.fact_key == key and (
            not key.startswith('health.') or health_matches(profile, key, fact_value)):
        return row, None
    if row is None and len(existing) >= LIMIT:
        raise APIError(f'En fazla {LIMIT} not tutulur. Önce geçerliliğini yitiren bir notu sil.')
    before = state(row) if row else None
    # Health facts with known keys live in Profile. An unrecognised health note cannot
    # silently become a diagnosis or overwrite the structured health fields.
    health = {}
    if row and row.fact_key.startswith('health.') and row.fact_key != key:
        raise APIError('Sağlık notunu aynı bilgi için düzenle; kaldırmak için Sil kullan.')
    if key.startswith('health.'):
        health = health_change(profile, key, fact_value)
    if row is None:
        row = CoachNote(user=user)
    elif before:
        row.history = [*row.history, before][-20:]
    row.text, row.category, row.fact_key, row.fact_value = value, category, key, fact_value
    # The current turn is persisted after tool work; bind it in send_chat. Do not
    # accidentally attach an identical message from an older conversation.
    pending = source == 'coach' and said and message == said[0]
    for field, data in record_source(user, '' if pending else message, quotation, source, source_message).items():
        setattr(row, field, data)
    row.updated_at = timezone.now()
    row.save()
    # Background jobs are serialized per user and ordered by source message. Only
    # foreground/user corrections invalidate other pending extraction jobs.
    if source != 'background':
        bump(profile, own_turn=source == 'coach', by_user=source == 'manual')
    return row, {'note_id': row.pk, 'before': before, 'after': state(row), 'health': health}


@transaction.atomic
def delete_note(user, note_id, *, expected=None, source='manual'):
    profile = Profile.objects.select_for_update().get(user=user)
    if source == 'coach':
        check_turn(profile)
    row = CoachNote.objects.filter(user=user, pk=note_id).first()
    if row is None:
        raise APIError('Not bulunamadı.', 404)
    if expected is not None and row.updated_at.isoformat() != expected:
        raise APIError('Not bu sırada değişti. Listeyi yenile.', 409, 'memory_conflict')
    kept = state(row) | {'created_at': row.created_at.isoformat(), 'history': row.history}
    health = {}
    if row.fact_key.startswith('health.'):
        value = {'allergen': row.fact_value['allergen'], 'present': False} if row.fact_key.startswith('health.allergy.') else False
        health = health_change(profile, row.fact_key, value)
    row.delete()
    bump(profile, own_turn=source == 'coach', by_user=source == 'manual')
    return {'note_id': note_id, 'before': kept, 'after': None, 'health': health}


def undo_memory(user, change):
    """Called within the tool undo transaction and user lock; refuse newer corrections."""
    profile = Profile.objects.get(user=user)
    current = CoachNote.objects.filter(user=user, pk=change['note_id']).first()
    after, before = change['after'], change['before']
    if (after and (current is None or state(current) != after)) or (not after and current is not None):
        raise APIError('Not sonradan değişti; geri alınamaz.', 409, 'undo_conflict')
    health = dict(profile.health_profile or {})
    for key, values in change.get('health', {}).items():
        if key not in HEALTH_KEYS:
            continue
        if health.get(key) != values['after']:
            raise APIError('Sağlık bilgisi sonradan değişti; geri alınamaz.', 409, 'undo_conflict')
        if values['existed']:
            health[key] = values['before']
        else:
            health.pop(key, None)
    if before:
        if current is None:
            if CoachNote.objects.filter(user=user).count() >= LIMIT:
                raise APIError(f'Koçun en fazla {LIMIT} notu olabilir.', 409, 'undo_conflict')
            current = CoachNote(user=user, pk=change['note_id'])
        previous_state = state(current) if current.pk and current.updated_at else None
        for key in FIELDS:
            val = before.get(key)
            if key == 'source_message_id' and val and not ChatMessage.objects.filter(user=user, pk=val).exists():
                val = None
            setattr(current, key, val)
        field = current.fact_key.removeprefix('health.')
        if current.fact_key.startswith('health.') and not field.startswith('allergy.') and field not in HEALTH_KEYS:
            current.fact_key, current.fact_value = '', None
        current.history = ([*current.history, previous_state][-20:] if after and previous_state
                           else before.get('history', []))
        current.updated_at = timezone.now()
        current.save()
        if before.get('created_at'):
            CoachNote.objects.filter(pk=current.pk).update(created_at=before['created_at'])
    elif current:
        current.delete()
    if change.get('health'):
        profile.health_profile = health_profile_values(health)
        profile.save(update_fields=['health_profile'])
    bump(profile, by_user=True)  # the user pressed undo


def allergens(health):
    return {normalized(item.strip()) for item in re.split(r'[,;\n]', (health or {}).get('allergies') or '') if item.strip()}


def sync_health_notes(profile, before):
    """A Settings edit supersedes the chat's notes for the health facts it changed, under the same profile lock.

    Only facts this save changed are synced. The forms send the whole health section back, and older
    profiles hold False for every flag and an empty allergy list, so comparing notes with the saved
    profile alone turned "Fıstık alerjisi var" into "yok" when only the weight was saved. A missing
    value and False/empty are the same here: neither is something the user just said.
    """
    health, before = profile.health_profile or {}, before or {}
    changed = False
    for note in CoachNote.objects.filter(user=profile.user):
        key, value = note.fact_key, note.fact_value
        if not key:
            _, key, value = describe(note.text)  # a note from before facts had keys
        if not key.startswith('health.') or value is None:
            continue
        field = 'allergies' if key.startswith('health.allergy.') else key.split('.', 1)[1]
        if field in before and field not in health:
            note.delete()  # the user cleared this part of the health profile
            changed = True
            continue
        if key.startswith('health.allergy.'):
            name = normalized(value['allergen'])
            present = name in allergens(health)
            if (name in allergens(before)) == present:
                continue
            value = {**value, 'present': present}
            rendered = value['allergen'] + ' alerjisi' + (' var' if present else ' yok')
        else:
            if field not in FLAG_LABELS or bool(before.get(field)) == bool(health.get(field)):
                continue
            value = bool(health.get(field))
            rendered = FLAG_LABELS[field] + (' var' if value else ' yok')
        if note.fact_key == key and note.fact_value == value:
            continue
        note.history = [*note.history, state(note)][-20:]
        note.text, note.category, note.fact_key, note.fact_value = rendered, 'health', key, value
        note.source, note.source_quote, note.source_message_id = 'profile', '', None
        note.updated_at = timezone.now()
        note.save()
        changed = True
    if changed:
        bump(profile, by_user=True)
