"""The coach's once-per-account birth conversation, shared by both chat surfaces.

The opening and identity save do not depend on a model. Profile row locks and
chat request identities make refreshes, parallel tabs and retries idempotent.
"""
import hashlib
import json
import re
import uuid

from django.db import transaction
from django.utils import timezone

from ..food_catalog import normalized
from ..models import ChatMessage, Profile
from ..services import APIError, limit, text
from ..views import endpoint
from . import name_meanings

GREETING = 'Merhaba, sen kimsin?'
WELCOME = ('Merhaba! Ben… Şey, henüz bir ismim yok. Ama ben senin koçunum! '
           'Öğünlerini kaydedebilir, beslenmeni takip edebilir, hedeflerini belirlemene ve '
           'sana uygun alışkanlıklar kazanmana yardımcı olabilirim. Birlikte sana iyi gelen düzeni bulabiliriz.')
NAME_QUESTION = 'Bana nasıl seslenmek istersin?'
PROFILE_INVITE = ('İlk iş profilini doldurmakla başlayalım mı? Bana kendinden bahset, ben bilgilerini '
                  'profilindeki yerlerine ekleyeyim. Yaşın, boyun ve kilonla başlayabiliriz.')
DEFAULT_NAME = 'Koçun'
# A bare answer is a name only in the naming step. Actual work and self-introductions
# keep using the ordinary coach; they must not be mistaken for the coach's new name.
NON_NAMES = set(('merhaba selam tamam evet hayir yok bilmiyorum sonra simdi bugun yarin dun ben benim '
                 'bana sen senin sana nasil neden ne kim profil profilim profilimi hedef hedefim hedefimi '
                 'kilo kalori yedim ictim istiyorum olsun lutfen tesekkur tesekkurler baslayalim '
                 'yardim et doldur dolduralim kaydet degistir oner yap bosver gec atla istemiyorum '
                 'kadin erkek yas boy kilo dusuk hafif orta yuksek hareketli hareketsiz spor beslenmek '
                 'saglikli basla sil kaldir anlat bilmiyom').split())
NAME_PATTERN = r"[^\W\d_]+(?:[ '\-][^\W\d_]+){0,2}"


def state(profile, user):
    stage = ('complete' if profile.coach_intro_completed_at or profile.coach_name != DEFAULT_NAME
             else 'awaiting_name' if profile.coach_intro_started_at else 'pending')
    return {'stage': stage}


def data(user, reply=None):
    from .views import chat_data
    result = chat_data(user)
    if reply:
        result.update(reply_id=reply.pk, check=None)
    return result


def start(user):
    with transaction.atomic():
        profile = Profile.objects.select_for_update().get(user=user)
        if state(profile, user)['stage'] == 'pending':
            profile.coach_intro_started_at = timezone.now()
            profile.save(update_fields=['coach_intro_started_at'])
            for role, content in [('user', GREETING), ('assistant', WELCOME), ('assistant', NAME_QUESTION)]:
                ChatMessage.objects.create(user=user, role=role, content=content)
    return data(user)


def extracted_name(message):
    value = message.strip().rstrip('.!').strip()
    # "Adın Duru olsun", "Sana Duru diyeyim" and a plain "Duru." all work.
    explicit = re.fullmatch(r"(?:adın|ismin|senin adın|senin ismin)\s+(.+?)(?:\s+olsun)?", value, re.I)
    explicit = explicit or re.fullmatch(r'sana\s+(.+?)\s+(?:diyeyim|diyeceğim|diye seslenmek istiyorum)', value, re.I)
    if explicit:
        value = explicit[1].strip(' "“”')
    if not explicit and len(value.split()) > 1 and not all(word[0].isupper() for word in value.split()):
        return None
    if not re.fullmatch(NAME_PATTERN, value) or len(value) > 40:
        return None
    if any(word in NON_NAMES for word in normalized(value).split()):
        return None
    return display(value)


def display(value):
    """Preserve deliberate capitalisation, otherwise capitalise Turkish initials."""
    return ' '.join(word[0].replace('i', 'İ').upper() + word[1:] if word.islower() else word for word in value.split())


# A new name given later in the ordinary chat: "Bundan sonra senin adın Ali", "Adını Ali yap",
# "Sana artık Ali diyeceğim". Each pattern covers a whole clause, so "benim adım Ali" (the
# user's own name) and "adın Ali mi?" (a question) are not renames.
LATER = r'(?:(?:artık|bundan\s+sonra|bugünden\s+sonra|bundan\s+böyle)\s+)?'
NAME = r"(?P<name>[^\W\d_]+(?:[ '\-][^\W\d_]+){0,2}?)"
RENAMES = [re.compile(pattern, re.I) for pattern in (
    rf'\b(?:ad[ıi]n|ismin)\s+{LATER}{NAME}(?:\s+(?:olsun|olacak|olarak\s+kalsın))?\s*$',
    rf'\b(?:ad[ıi]n[ıi]|ismini)\s+{LATER}{NAME}\s+(?:olarak\s+|diye\s+)?'
    r'(?:yap|yapıyorum|yapalım|yapayım|koy|koyuyorum|koyalım|koyayım|değiştir|değiştiriyorum|değiştirelim|güncelle)\s*$',
    rf'\bsana\s+{LATER}{NAME}\s+(?:diyeyim|diyeceğim|diyorum|diyelim|diye\s+(?:seslen|hitap\s+ed|çağır)\w*)\s*$',
)]
QUESTION_WORDS = {'mi', 'mu'}


def requested_name(message):
    """The coach's new name when the user gives one in this message, else None."""
    for clause in re.finditer(r'([^,.;!?\n]+)([,.;!?\n]|$)', message or ''):
        if clause[2] == '?':
            continue
        for pattern in RENAMES:
            found = pattern.search(clause[1].strip())
            if not found:
                continue
            name = found['name'].strip(' "“”\'')
            words = normalized(name).split()
            if (re.fullmatch(NAME_PATTERN, name) and len(name) <= 40
                    and not any(word in NON_NAMES or word in QUESTION_WORDS for word in words)):
                return display(name)
    return None


def identity(value):
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        raise APIError('Mesaj kimliği geçersiz.')


def fingerprint(name, message):
    return hashlib.sha256(json.dumps(['coach_introduction', name, message], ensure_ascii=False).encode()).hexdigest()


def replay(user, request_id, digest):
    if not request_id:
        return None
    reply = ChatMessage.objects.filter(request_id=request_id).first()
    if reply is None:
        return None
    if reply.user_id != user.pk or reply.request_fingerprint != digest:
        raise APIError('Mesaj kimliği başka bir istekte kullanıldı.', 409, 'request_conflict')
    return data(user, reply)


def choose(user, name, message, request_id=None):
    digest = fingerprint(name, message)
    saved = replay(user, request_id, digest)
    if saved:
        return saved
    profile = Profile.objects.get(user=user)
    if state(profile, user)['stage'] != 'awaiting_name':
        return data(user)
    revision = profile.chat_revision
    limit(f'coach-name:{user.pk}', 10, 60)
    found = name_meanings.lookup(name)
    # The dictionaries supply plain data. No provider or instructions get executed.
    meaning = found['meaning'] if found else None
    adoption = (f'{name}… {meaning} anlamına geliyor. Bayıldım! O zaman bundan sonra ben {name}.' if meaning
                else f'{name}… Bayıldım! Bundan sonra ben {name}.')
    if found:
        adoption += f"\n\n[İsmin anlamı · {found['label']}]({found['source']})"
    with transaction.atomic():
        profile = Profile.objects.select_for_update().get(user=user)
        saved = replay(user, request_id, digest)
        if saved:
            return saved
        if state(profile, user)['stage'] != 'awaiting_name':
            return data(user)
        if profile.chat_revision != revision:
            raise APIError('Sohbet bu sırada temizlendi. İsmi yeniden gönder.', 409, 'chat_changed')
        profile.coach_name, profile.coach_intro_completed_at = name, timezone.now()
        profile.save(update_fields=['coach_name', 'coach_intro_completed_at'])
        ChatMessage.objects.create(user=user, role='user', content=message)
        ChatMessage.objects.create(user=user, role='assistant', content=adoption)
        reply = ChatMessage.objects.create(user=user, role='assistant', content=PROFILE_INVITE,
                                           request_id=request_id, request_fingerprint=digest)
    return data(user, reply)


def maybe_name(request):
    """Legacy and streaming chat clients can answer the naming question normally."""
    if request.FILES:
        return None
    incoming = request.POST if request.content_type == 'multipart/form-data' else request.data
    message = incoming.get('message', '')
    if not isinstance(message, str):
        return None
    message = message.strip()
    name = extracted_name(message)
    if not name:
        return None
    profile = Profile.objects.get(user=request.user)
    request_id = identity(incoming.get('request_id'))
    digest = fingerprint(name, message)
    saved = (replay(request.user, request_id, digest) if request_id and
             ChatMessage.objects.filter(request_id=request_id, request_fingerprint=digest).exists() else None)
    if saved:
        return saved
    if state(profile, request.user)['stage'] != 'awaiting_name':
        return None
    return choose(request.user, name, message.strip(), request_id)


@endpoint(('GET', 'POST'), transactional=False)
def introduction(request):
    if request.method == 'GET':
        profile = Profile.objects.get(user=request.user)
        return {'coach_name': profile.coach_name, 'introduction': state(profile, request.user)}
    return start(request.user)


@endpoint(('POST',), transactional=False)
def name(request):
    selected = text(request.data.get('name', ''), 'Koç adı', 40, True)
    if not re.fullmatch(NAME_PATTERN, selected):
        raise APIError('Koçun için en fazla 40 harften oluşan bir ad yaz.')
    message = text(request.data.get('message', selected), 'Mesaj', 2000, True)
    # The selected name must be the one the user actually supplied in this turn.
    if extracted_name(message) != extracted_name(selected):
        raise APIError('Seçilen ad ile mesajın uyuşmuyor.')
    selected = extracted_name(selected)
    if not selected:
        raise APIError('Koçun için bir ad yaz.')
    return choose(request.user, selected, message, identity(request.data.get('request_id')))
