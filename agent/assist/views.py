"""/api/ai/… endpoints. Every result is a suggestion the user confirms, except the coach's:
it changes the user's data with its tools, and each change can be undone from the chat."""
import json
import hashlib
import uuid
import logging
import re
from django.db import transaction
from django.db.models import F, Prefetch, Q
from django.conf import settings
from django.utils import timezone
from django.http import FileResponse, StreamingHttpResponse
from ..models import AiFeedback, AiLog, AssistantAction, ChatAttachment, ChatMessage, ChatSummary, CoachNote, CoachTask, PersonalGoal, Profile
from ..services import APIError, ai_request, day, limit, number, text
from ..views import endpoint, owned
from . import actions, attachments, client, memory, registry, schedule, tasks, tools
from . import chat_search as chat_search_module

logger = logging.getLogger(__name__)
FEATURES = {'meal_photo': 'vision', 'meal_text': 'chat', 'goal': 'chat', 'profile': 'chat',
            'measurement_text': 'chat', 'measurement_photo': 'vision', 'coach': 'chat'}


def require(kind, message):
    if not client.ready(kind):
        raise APIError(message, 503, 'ai_unavailable')


@endpoint()
def status(request):
    from .confidence import threshold
    return {'features': {name: client.ready(kind) for name, kind in FEATURES.items()},
            'versions': {name: task.version for name, task in registry.TASKS.items()},
            'match_threshold': threshold(), 'confidence_threshold': threshold()}


def meal_slot(data):
    """The date, meal type and time chosen in the meal editor, each optional: the coach reads
    "her zamanki" against the meal being added."""
    from ..services import day
    from ..views import MEAL_TYPES
    slot = {}
    if data.get('date') not in (None, ''):
        slot['date'] = str(day(data['date']))
    if data.get('meal_type') not in (None, ''):
        if data['meal_type'] not in MEAL_TYPES:
            raise APIError('Öğün türünü seçin.')
        slot['meal_type'] = data['meal_type']
    if data.get('time') not in (None, ''):
        if not isinstance(data['time'], str) or not re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', data['time']):
            raise APIError('Saat SS:DD biçiminde olmalı.')
        slot['time'] = data['time']
    return slot or None


def reference_fallback(user, message):
    """The same words calculated from the food database, as “Yazarak ekle” does, for when the coach
    cannot answer: the user gets a result instead of an error. None unless every food was recognized."""
    from ..lifecycle import new_draft, versions
    from .meal_choices import reference_choices
    limit(f'food_reference:{user.pk}', 600, 3600)
    try:
        reference = reference_choices(message, user)
    except APIError:
        return None
    if not reference['foods'] or reference['unresolved']:
        return None
    for row in reference['items']:
        for option in row.get('alternatives') or []:
            option['food']['versions'] = versions('reference')
    return {**new_draft(user, reference, 'reference'), 'fallback': True}


@endpoint(('POST',), transactional=False)
def meal_text(request):
    """“Koçun ile ekle” in the meal editor: the parser's reading when it is the meal, otherwise the coach
    reads the meal with what it knows about the user (tasks.meal_from_text, assist/context.for_meal).
    The draft is saved only when the user confirms it. When the model is busy, slow or failing, the
    database's reading of the same words comes back instead (`draft.fallback`); an answer about the
    words themselves ("not food") is still an error."""
    from django.utils import timezone
    from ..meta import DataMeta, with_meta
    require('chat', 'Koçun ile ekleme şu anda kullanılamıyor. Yazarak ekleyebilirsin.')
    message = text(request.data.get('message', ''), 'Yemek açıklaması', 2000, True)
    slot = meal_slot(request.data)
    source = 'ai_text'
    try:
        with ai_request(request.user):
            draft = tasks.meal_from_text(request.user, message, slot=slot)
    except APIError as error:
        draft = reference_fallback(request.user, message) if error.status >= 429 else None
        if draft is None:
            raise
        source = 'reference_parser'
    now = timezone.now()
    return with_meta({'draft': draft}, DataMeta(source=source, fetched_at=now, as_of=None, served_from='live'), now=now)


@endpoint(('POST',), transactional=False)
def goal(request):
    require('chat', 'AI ile hedef belirleme henüz kurulmadı. Formu elle doldurabilirsin.')
    message = text(request.data.get('message', ''), 'Hedef', 1000, True)
    with ai_request(request.user):
        return {'suggestion': tasks.goal_from_text(request.user, message)}


@endpoint(('POST',))
def goal_apply(request):
    """Saves a goal plan the user confirmed (possibly edited): profile goal fields,
    daily targets with their calculation, and the habits they kept."""
    from ..views import personal_goal_data, personal_goal_values, running_goals, save_goals
    from ..services import record_profile_weight
    from ..weight_goal import reconcile_profile_goal
    from ..body_limits import WEIGHT_MAX, WEIGHT_MIN
    d = request.data
    if d.get('approved') is not True:
        raise APIError('Planı onaylayın.')
    p = Profile.objects.select_for_update().get(user=request.user)
    from ..goal_tracking import state_for, capture_plan
    objective_state = state_for(request.user, p)
    from ..views import profile_data
    before = profile_data(p)
    goal = d.get('goal')
    if goal not in ('lose', 'gain', 'maintain'):
        raise APIError('Hedef yönünü seçin.')
    weight = number(d.get('weight'), 'Güncel kilo', WEIGHT_MIN, WEIGHT_MAX, optional=True)
    target = None if goal == 'maintain' else number(d.get('target_weight'), 'Hedef kilo', WEIGHT_MIN, WEIGHT_MAX, optional=True)
    pace = None if goal == 'maintain' else number(d.get('pace'), 'Haftalık hız', .1, float('inf'), optional=True)
    protein = number(d.get('protein_per_kg'), 'Kilo başına protein', .8, 2.4, optional=True)
    p.goal, p.target_weight, p.goal_pace = goal, target, pace
    from ..services import DIET_PATTERNS, MEAL_PATTERNS
    for key, choices in (('diet_pattern', DIET_PATTERNS), ('meal_pattern', MEAL_PATTERNS)):
        if d.get(key) is not None:
            if d[key] not in choices:
                raise APIError('Beslenme düzenini kontrol et.')
            if key == 'diet_pattern' and d[key] != p.diet_pattern and protein is None:
                # As in the profile: a new pattern starts from its own protein level.
                p.protein_per_kg = DIET_PATTERNS[d[key]].get('protein_per_kg')
            setattr(p, key, d[key])
    if protein is not None:
        p.protein_per_kg = protein
    if weight is not None:
        p.weight = weight
    reconcile_profile_goal(p, before, {'goal': goal, 'target_weight': target, 'goal_pace': pace})
    if target is not None and p.start_weight is None:
        p.start_weight = weight or p.weight
    p.onboarding_done = True
    goals = d.get('goals')
    if goals is not None:
        if not isinstance(goals, dict):
            raise APIError('Günlük hedefler geçersiz.')
        save_goals(request.user, {**goals, 'goal_method': 'suggested', 'pace': pace or '', 'protein_per_kg': protein or ''}, p)
    capture_plan(request.user, d.get('objective'), objective_state, profile=p, persist=False)
    p.save()
    if weight is not None:
        record_profile_weight(request.user, weight, p.height)
    created = []
    habits = d.get('habits') or []
    if not isinstance(habits, list) or len(habits) > 5:
        raise APIError('Alışkanlık listesi geçersiz.')
    for habit in habits:
        if not isinstance(habit, dict):
            raise APIError('Alışkanlık geçersiz.')
        values = personal_goal_values({k: habit.get(k) for k in ('kind', 'title', 'target_days') if k in habit})
        if values['kind'] != 'custom' and running_goals(request.user).filter(kind=values['kind']).exists():
            continue
        if PersonalGoal.objects.filter(user=request.user).count() >= 50:
            break
        created.append(personal_goal_data(PersonalGoal.objects.create(user=request.user, **values)))
    from ..views import profile_data
    from ..services import goal_for
    return {'profile': profile_data(p), 'goals': goal_for(request.user, timezone.localdate()), 'habits': created}


@endpoint(('POST',), transactional=False)
def profile(request):
    require('chat', 'AI ile profil doldurma henüz kurulmadı. Profilini elle düzenleyebilirsin.')
    message = text(request.data.get('message', ''), 'Mesaj', 2000, True)
    with ai_request(request.user):
        return tasks.profile_fill(request.user, message)


@endpoint(('POST',), transactional=False)
def measurement(request):
    from ..views import clean_photo
    files = request.FILES.getlist('photo') + request.FILES.getlist('photos')
    if files:
        require('vision', 'Fotoğraftan okuma bu ortamda kapalı. Ölçümünü elle doldurabilirsin.')
        if not 1 <= len(files) <= settings.MAX_ANALYSIS_PHOTOS:
            raise APIError('Fotoğraflar eklenemedi. Fotoğrafı yeniden seçip tekrar deneyin.')
        with ai_request(request.user):
            limit(f'upload:{request.user.pk}', 20)
            images = [clean_photo(file)[0].getvalue() for file in files]
            return tasks.measurement(request.user, images=images)
    require('chat', 'AI bu ortamda kapalı. Ölçümünü elle doldurabilirsin.')
    message = text(request.data.get('message', ''), 'Ölçüm', 1000, True)
    with ai_request(request.user):
        return tasks.measurement(request.user, message=message)


def action_data(action, base=None):
    expired = action.status == 'proposed' and (action.created_at < timezone.now() - actions.EXPIRES or action.payload.get('_superseded'))
    if action.status == 'proposed' and '_base' in action.payload:
        from .proposals import baseline
        expired = expired or action.payload['_base'] != (base if base is not None else baseline(action.user_id))
    card = dict(action.card)
    if action.status == 'applied' and '_base' in action.payload:
        card.pop('button', None)  # approved cards use the existing undo UI
    return {'id': str(action.id), 'kind': action.kind, **card,
            'status': 'expired' if expired else 'incomplete' if action.status == 'proposed' and action.payload.get('_incomplete') else action.status,
            'undoable': tools.undoable(action)}


HISTORY = 100   # messages the chat loads; a search result further back is loaded with `around`
AROUND = 30     # messages on each side of a search result


def message_data(m, base=None):
    return {'id': m.id, 'role': m.role, 'content': m.content, 'created_at': m.created_at.isoformat(), 'pinned': m.pinned,
            'ai_log_id': str(m.ai_log_id) if m.ai_log_id else None,
            'feedback': [feedback_data(f) for f in m.ai_log.feedback.all()] if m.ai_log_id else [],
            'actions': [action_data(a, base=base) for a in m.actions.all()],
            'attachments': [attachments.data(a) for a in m.attachments.all()],
            'sources': m.sources or [], 'task': {'id': m.task_id, 'title': m.task.title, 'kind': m.task.kind} if m.task_id else None}


def chat_history(user, limit=HISTORY, around=None):
    """The latest messages, oldest first; with `around` (a message id), the messages on both sides of it."""
    # History needs identifiers and report state, not every raw model response/context.
    feedback = AiFeedback.objects.only('id', 'log_id', 'category', 'note', 'expected_value', 'status', 'action_id')
    logs = AiLog.objects.only('id').prefetch_related(Prefetch('feedback', queryset=feedback))
    rows = ChatMessage.objects.filter(user=user).select_related('task').prefetch_related('actions', 'attachments', Prefetch('ai_log', queryset=logs))
    if around is None:
        latest_ids = list(ChatMessage.objects.filter(user=user).order_by('-id').values_list('id', flat=True)[:limit])
        rows = list(rows.filter(Q(id__in=latest_ids) | Q(pinned=True)).order_by('id'))
    else:
        rows = list(rows.filter(id__lte=around).order_by('-id')[:AROUND + 1])[::-1] + list(rows.filter(id__gt=around).order_by('id')[:AROUND])
    from .proposals import baseline
    base = baseline(user) if any(a.status == 'proposed' and '_base' in a.payload for m in rows for a in m.actions.all()) else None
    return [message_data(m, base) for m in rows]


def notes_data(user):
    return [{'id': note.pk, 'text': note.text, 'created_at': note.created_at.isoformat(),
             'updated_at': note.updated_at.isoformat(), 'category': note.category, 'source': note.source,
             'source_message_id': note.source_message_id, 'source_quote': note.source_quote, 'history': note.history,
             'health_linked': note.fact_key.startswith('health.')}
            for note in CoachNote.objects.filter(user=user)]


def summaries_data(user):
    return [{'id': row.pk, 'date': str(row.date), 'text': row.text} for row in tasks.summary_rows(user).order_by('-date')]


def unread(user):
    return ChatMessage.objects.filter(user=user, seen=False).count()


def chat_data(user, starters=False, around=None):
    """The stored conversation and where the part the coach reads begins: `session_start`, and
    `session_new` when the user started it ("Yeni sohbet") rather than the day. The screens show
    earlier messages above a divider. `notes` are what the coach keeps; `unread` counts the
    messages its tasks left since the chat was last opened. With `around`, the messages on both
    sides of that one (a search result) instead of the latest."""
    profile, _ = Profile.objects.get_or_create(user=user)
    start = tasks.session_start(profile)
    ready = client.ready('chat')
    from .introduction import state as introduction_state
    return {'coach_name': profile.coach_name, 'introduction': introduction_state(profile, user),
            'messages': chat_history(user, around=around), 'ready': ready, 'session_start': start.isoformat(),
            'session_new': start == profile.chat_started_at, 'notes': notes_data(user), 'unread': unread(user),
            'starters': tasks.starters(user) if ready and starters else [],
            **({'around': around} if around is not None else {})}


@endpoint(('GET', 'POST', 'DELETE'), transactional=False)
def chat(request):
    """The home screen coach. Shares the stored conversation with the Assistant page.
    The changes it made in a turn are stored with its reply; `chat_action` undoes one."""
    if request.method == 'DELETE':
        with transaction.atomic():
            Profile.objects.filter(user=request.user).update(chat_revision=F('chat_revision') + 1)
            ChatMessage.objects.filter(user=request.user).delete()
            ChatSummary.objects.filter(user=request.user).delete()  # written from those messages
            # The request log keeps the same words and the context sent with them.
            AiLog.objects.filter(user=request.user, feature='coach').delete()
        return {'deleted': True}
    if request.method == 'POST':
        from .introduction import maybe_name
        named = maybe_name(request)
        if named is not None:
            return named
        if 'text/event-stream' in request.headers.get('Accept', ''):
            return streamed_turn(request)
        message, files, revision, viewing, identity, fingerprint = turn_request(request)
        saved = saved_turn(request.user, identity, fingerprint)
        if saved:
            return saved
        staged = []
        try:
            with ai_request(request.user), memory.turn_guard(request.user):
                saved = saved_turn(request.user, identity, fingerprint)
                if saved:
                    return saved
                staged, message = staged_message(request.user, files, message)
                from .turn_revision import turn_revision
                with turn_revision(request.user, revision):
                    answer = tasks.coach_answer(request.user, message, attachments=staged, viewing=viewing)
                return save_turn(request.user, message, staged, answer, revision, identity, fingerprint)
        except Exception:
            attachments.discard(staged)
            raise

    around = request.GET.get('around') if request.method == 'GET' else None
    if request.method == 'GET' and request.GET.get('day'):
        # A day's conversation (a source the coach read with get_chat), from its first message.
        from ..services import day as parse_day
        first = ChatMessage.objects.filter(user=request.user, created_at__date=parse_day(request.GET['day'])).order_by('id').first()
        if first is None:
            raise APIError('Bu gün sohbet yok.', 404, 'not_found')
        around = str(first.pk)
    if around is not None:
        if not around.isdigit() or not ChatMessage.objects.filter(user=request.user, pk=around).exists():
            raise APIError('Mesaj bulunamadı.', 404, 'not_found')
        around = int(around)
    result = chat_data(request.user, starters=request.method == 'GET' and around is None, around=around)
    return result


def turn_request(request):
    """A coach message checked before the model is asked: (message, files, chat revision)."""
    if 'apply_message_id' in request.data:
        # A page opened before the coach had tools may still offer an approve button.
        raise APIError('Bu öneri artık uygulanamıyor. Koçuna yeniden yaz; değişikliği kendisi yapar.', 410, 'action_expired')
    require('chat', 'Beslenme asistanı henüz kullanıma hazır değil.')
    files = request.FILES.getlist('attachments')
    incoming = request.POST if request.content_type == 'multipart/form-data' else request.data
    message = text(incoming.get('message', ''), 'Mesaj', 2000, not files)
    limit(f'chat:{request.user.pk}', 10, 60)
    viewing = day(incoming['date']) if incoming.get('date') else None
    try:
        identity = uuid.UUID(str(incoming['request_id'])) if incoming.get('request_id') else None
    except (ValueError, TypeError, AttributeError):
        raise APIError('Mesaj kimliği geçersiz.')
    digest = hashlib.sha256(json.dumps([message, str(viewing)], ensure_ascii=False).encode())
    for file in files:
        digest.update(json.dumps([file.name, file.size], ensure_ascii=False).encode())
        for chunk in file.chunks():
            digest.update(chunk)
        file.seek(0)
    return message, files, Profile.objects.get(user=request.user).chat_revision, viewing, identity, digest.hexdigest()


def saved_turn(user, identity, fingerprint):
    if identity is None:
        return None
    reply = ChatMessage.objects.filter(request_id=identity).first()
    if reply is None:
        return None
    if reply.user_id != user.pk or reply.request_fingerprint != fingerprint:
        raise APIError('Mesaj kimliği başka bir istekte kullanıldı.', 409, 'request_conflict')
    return {**chat_data(user), 'reply_id': reply.pk}


def staged_message(user, files, message):
    """The uploaded attachments, and the message (for attachments sent without words, what to do with them)."""
    staged = attachments.upload(user, files)
    if not message:
        message = attachments.PHOTO_MEAL if any(a.photo_id for a in staged) else attachments.FILE_REVIEW
    return staged, message


def save_turn(user, message, staged, answer, revision, identity=None, fingerprint=None):
    """Stores a turn: the user's message with its attachments, the reply and the changes it made, and
    returns the conversation with the check of the reply's numbers."""
    with transaction.atomic():
        current = Profile.objects.select_for_update().filter(user=user).first()
        # A cleared notebook invalidates the whole in-flight turn, including earlier actions.
        if not current or current.chat_revision != revision:
            attachments.discard(staged)
            raise APIError('Sohbet bu sırada temizlendi. Mesaj kaydedilmedi.', 409, 'chat_changed')
        user_message = ChatMessage.objects.create(user=user, role='user', content=message)
        for attachment in staged:
            attachment.message = user_message
            attachment.save(update_fields=['message'])
        log = AiLog.objects.filter(user=user, pk=answer['ai_log_id']).first() if answer.get('ai_log_id') else None
        reply = ChatMessage.objects.create(user=user, role='assistant', content=answer['reply'], ai_log=log, sources=answer.get('sources') or [], request_id=identity, request_fingerprint=fingerprint)
        for done in answer['actions']:
            delta = (done.get('result') or {}).get('undo', {}).get('memory')
            if delta and delta['after'] and delta['after']['source_message_id'] is None and delta['after']['source_quote'] in message:
                # Only while the note is still the coach's write: an edit made meanwhile has its own source.
                if CoachNote.objects.filter(user=user, pk=delta['note_id'], source='coach', source_message__isnull=True,
                                            updated_at=delta['after']['updated_at']).update(source_message=user_message):
                    delta['after']['source_message_id'] = user_message.pk
            proposed = done.get('status') == 'proposed'
            if proposed:
                kinds = [done['kind']] + (['update_profile'] if done['kind'] == 'set_goal' and done['payload'].get('profile') else [])
                for older in AssistantAction.objects.select_for_update().filter(user=user, kind__in=kinds, status='proposed'):
                    older.payload = {**older.payload, '_superseded': True}
                    older.save(update_fields=['payload'])
            AssistantAction.objects.create(user=user, message=reply, kind=done['kind'], card=done['card'],
                                           payload=done['payload'], result=done['result'],
                                           status='proposed' if proposed else 'applied',
                                           decided_at=None if proposed else timezone.now())
    result = chat_data(user)
    result['reply_id'] = reply.pk
    result['check'] = answer['check']  # for the reply just added
    return result


def sse(event):
    return f'data: {json.dumps(event, ensure_ascii=False, default=str)}\n\n'


def error_event(error):
    return sse({'type': 'error', 'error': {'message': error.message, 'code': error.code, 'status': error.status}})


def streamed_turn(request):
    """POST chat/ asked with `Accept: text/event-stream`: the turn as Server-Sent Events, so the
    coach's reply shows while it is written. {"type": "text", "text"} pieces, {"type": "reset"} when
    the pieces so far were not the reply, then {"type": "done", ...what POST chat/ returns} or
    {"type": "error", "error": {...}}. The done event carries the checked reply, which replaces the
    pieces. A message refused before the model is asked (empty, over the limits)
    gets the ordinary JSON error instead."""
    from ..lifecycle import change_context
    from . import agent
    message, files, revision, viewing, identity, fingerprint = turn_request(request)
    user = request.user
    zone = Profile.objects.filter(user=user).values_list('timezone', flat=True).first()

    def events():
        with change_context(user, 'chat_stream.post'), timezone.override(zone or settings.TIME_ZONE):
            staged, said = [], message
            try:
                saved = saved_turn(user, identity, fingerprint)
                if saved:
                    yield sse({'type': 'done', **saved})
                    return
                from .turn_revision import turn_revision
                with ai_request(user), memory.turn_guard(user), turn_revision(user, revision):
                    saved = saved_turn(user, identity, fingerprint)
                    if saved:
                        yield sse({'type': 'done', **saved})
                        return
                    staged, said = staged_message(user, files, message)
                    turn = tasks.coach_events(user, said, attachments=staged, viewing=viewing)
                    try:
                        while True:
                            try:
                                event = next(turn)
                            except StopIteration as stop:
                                answer = stop.value
                                break
                            yield sse({'type': 'text', 'text': event[1]} if event[0] == 'text' else {'type': 'reset'})
                    except GeneratorExit:
                        try:
                            save_turn(user, said, staged, agent.drain(turn), revision, identity, fingerprint)
                        except Exception:
                            logger.exception('Coach turn left by the page could not be finished')
                        return
                    # Save before releasing the per-account AI lease, so a retry cannot
                    # enter between the tool changes and their durable response.
                    result = save_turn(user, said, staged, answer, revision, identity, fingerprint)
            except APIError as error:
                attachments.discard(staged)
                yield error_event(error)
                return
            except Exception:
                attachments.discard(staged)
                logger.exception('Streamed coach turn failed')
                yield error_event(APIError('Yanıt alınamadı. Biraz sonra yeniden dene.', 500, 'server_error'))
                return
            yield sse({'type': 'done', **result})

    response = StreamingHttpResponse(events(), content_type='text/event-stream; charset=utf-8')
    response['X-Accel-Buffering'] = 'no'
    response['Cache-Control'] = 'no-cache, no-store, no-transform'
    return response


@endpoint(('POST',))
def chat_pin(request, pk):
    message = owned(ChatMessage, request.user, pk)
    pinned = request.data.get('pinned')
    if not isinstance(pinned, bool):
        raise APIError('Sabitleme durumunu seçin.')
    message.pinned = pinned
    message.save(update_fields=['pinned'])
    return {'id': message.pk, 'pinned': message.pinned}


@endpoint()
def chat_attachment(request, pk):
    attachment = owned(ChatAttachment, request.user, pk)
    if attachment.message_id is None:
        raise APIError('Ek bulunamadı.', 404, 'not_found')
    file = attachment.photo.file if attachment.photo_id else attachment.file
    try:
        response = FileResponse(file.open('rb'), content_type=attachment.content_type,
                                as_attachment=not attachment.photo_id, filename=attachment.name)
    except (FileNotFoundError, ValueError):
        raise APIError('Bu ek artık saklanmıyor.', 404, 'not_found')
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, no-store'
    return response


@endpoint(('POST',))
def chat_new(request):
    """Starts a new conversation: the messages so far stay on screen, the coach no longer reads them."""
    Profile.objects.filter(user=request.user).update(chat_started_at=timezone.now())
    return chat_data(request.user, starters=True)


@endpoint()
def chat_notes(request):
    from .memory_worker import pending
    return {'notes': notes_data(request.user), 'summaries': summaries_data(request.user), 'memory_pending': pending(request.user)}


@endpoint(('DELETE',))
def chat_summary(request, pk):
    """The coach no longer reads this day's summary, and a later scan of the day does not write it again."""
    row = owned(ChatSummary, request.user, pk)
    row.text, row.deleted = '', True
    row.save(update_fields=['text', 'deleted', 'updated_at'])
    return {'summaries': summaries_data(request.user)}


@endpoint(('PUT', 'DELETE'))
def chat_note(request, pk):
    """User corrections and deletion share the same health/provenance write path."""
    owned(CoachNote, request.user, pk)
    if request.method == 'PUT':
        memory.save_note(request.user, request.data.get('text', ''), note_id=pk, source='manual',
                         expected=request.data.get('updated_at'))
    else:
        memory.delete_note(request.user, pk, expected=request.data.get('updated_at'))
    return {'notes': notes_data(request.user)}


@endpoint(('POST',))
def chat_action(request, pk):
    """Undoes a change the coach made, or applies or dismisses a card it proposed (stored
    before the coach had tools). Either happens once; an error leaves everything as it was."""
    decision = request.data.get('decision')
    if decision not in ('apply', 'dismiss', 'undo'):
        raise APIError('Uygula, vazgeç veya geri al.')
    owned(AssistantAction, request.user, pk)
    Profile.objects.select_for_update().get(user=request.user)
    action = AssistantAction.objects.select_for_update().get(pk=pk)
    if decision == 'undo':
        if action.status == 'undone':
            raise APIError('Bu değişiklik zaten geri alındı.', 409, 'action_decided')
        if action.status != 'applied' or not (action.result or {}).get('undo'):
            raise APIError('Bu değişiklik buradan geri alınamaz.', 409, 'not_undoable')
        if not tools.undoable(action):
            raise APIError('Bu değişikliğin geri alma süresi doldu.', 410, 'undo_expired')
        tools.undo(request.user, action)
        action.status = 'undone'
        action.save(update_fields=['status'])
        # An undone rename puts the previous name back on every screen.
        name = Profile.objects.filter(user=request.user).values_list('coach_name', flat=True).first()
        return {'action': action_data(action), 'result': {'refresh': True, 'coach_name': name}}
    if action.status != 'proposed':
        raise APIError('Bu öneri zaten uygulandı.' if action.status == 'applied' else 'Bu öneri kapatıldı.', 409, 'action_decided')
    if action.created_at < timezone.now() - actions.EXPIRES:
        raise APIError('Bu önerinin süresi doldu. Koçuna yeniden sor.', 410, 'action_expired')
    result = actions.apply(request.user, action) if decision == 'apply' else None
    action.status, action.result, action.decided_at = ('applied' if decision == 'apply' else 'dismissed'), result, timezone.now()
    action.save(update_fields=['status', 'result', 'decided_at'])
    return {'action': action_data(action), 'result': result}


@endpoint(('POST',))
def chat_pin(request, pk):
    message = owned(ChatMessage, request.user, pk)
    pinned = request.data.get('pinned')
    if not isinstance(pinned, bool):
        raise APIError('Sabitleme durumunu seçin.')
    message.pinned = pinned
    message.save(update_fields=['pinned'])
    return {'id': message.pk, 'pinned': message.pinned}


@endpoint()
def chat_search(request):
    """Messages of the whole conversation that contain every word of `q`, newest first."""
    query = (request.GET.get('q') or '').strip()[:80]
    return {'query': query, 'results': chat_search_module.search(request.user, query)}


@endpoint(('POST',))
def chat_seen(request):
    """The chat was opened: the tasks' messages are no longer new."""
    ChatMessage.objects.filter(user=request.user, seen=False).update(seen=True)
    return {'unread': 0}


@endpoint()
def chat_inbox(request):
    """What the tasks wrote since the chat was last opened, for the badge and notifications."""
    rows = ChatMessage.objects.filter(user=request.user, seen=False).select_related('task').order_by('-id')[:5]
    return {'unread': unread(request.user), 'messages': [
        {'id': m.id, 'content': m.content[:160], 'created_at': m.created_at.isoformat(),
         'task': {'id': m.task_id, 'title': m.task.title, 'notify': m.task.notify} if m.task_id else None} for m in rows]}


def tasks_data(user):
    return [schedule.task_data(task) for task in CoachTask.objects.filter(user=user)]


@endpoint(('GET', 'POST'))
def coach_tasks(request):
    """The coach's scheduled and conditional tasks; POST adds one."""
    if request.method == 'POST':
        task = schedule.save(request.user, request.data)
        return {'task': schedule.task_data(task), 'tasks': tasks_data(request.user)}
    return {'tasks': tasks_data(request.user), 'metrics': {key: label for key, (label, _) in schedule.METRICS.items()}}


@endpoint(('PATCH', 'DELETE'))
def coach_task(request, pk):
    task = owned(CoachTask, request.user, pk)
    if request.method == 'DELETE':
        task.delete()
        return {'tasks': tasks_data(request.user)}
    task = schedule.save(request.user, request.data, task)
    return {'task': schedule.task_data(task), 'tasks': tasks_data(request.user)}


@endpoint(('POST',), transactional=False)
def coach_task_run(request, pk):
    """Runs a task now; its message lands in the chat as it would at its time."""
    task = owned(CoachTask, request.user, pk)
    require('chat', 'Beslenme asistanı henüz kullanıma hazır değil.')
    limit(f'chat:{request.user.pk}', 10, 60)
    message = schedule.run(task)
    ChatMessage.objects.filter(pk=message.pk).update(seen=True)
    return {'message_id': message.pk, **chat_data(request.user)}


def feedback_data(row):
    return {'id': str(row.pk), 'category': row.category, 'note': row.note, 'expected_value': row.expected_value,
            'status': row.status, 'action_id': str(row.action_id) if row.action_id else None}


@endpoint(('GET', 'POST'))
def answer_feedback(request, log_id):
    """Report one owned answer; user input can never set human review status."""
    log = owned(AiLog, request.user, log_id)
    if request.method == 'GET':
        return {'feedback': [feedback_data(row) for row in log.feedback.all()]}
    limit(f'ai-feedback:{request.user.pk}', 20, 3600)
    if set(request.data) - {'category', 'note', 'expected_value', 'action_id'}:
        raise APIError('Geri bildirim alanlarını kontrol et.')
    category = request.data.get('category')
    if not isinstance(category, str) or category not in dict(AiFeedback.CATEGORIES):
        raise APIError('Hata türünü seç.')
    note = text(request.data.get('note', ''), 'Açıklama', 1000, category == 'other')
    expected = text(request.data.get('expected_value', ''), 'Beklenen değer', 300)
    action = None
    if request.data.get('action_id'):
        if not isinstance(request.data['action_id'], str):
            raise APIError('İlgili işlem kimliğini kontrol et.')
        action = owned(AssistantAction, request.user, request.data['action_id'])
        if action.message.ai_log_id != log.pk:
            raise APIError('Kayıt bulunamadı.', 404, 'not_found')
    # Serialize duplicate submissions against the retained original request.
    if not AiLog.objects.select_for_update().filter(user=request.user, pk=log.pk).exists():
        raise APIError('Kayıt bulunamadı.', 404, 'not_found')
    row, created = AiFeedback.objects.get_or_create(log=log, category=category,
        defaults={'note': note, 'expected_value': expected, 'action': action})
    if not created and (row.note, row.expected_value, row.action_id) != (note, expected, action.pk if action else None):
        row.note, row.expected_value, row.action = note, expected, action
        row.status, row.review_note, row.reviewed_by, row.reviewed_at = 'new', '', None, None
        row.regression_case = {}
        row.save()
    return {'feedback': feedback_data(row), 'message': 'Bildirimin ilgili AI yanıtına bağlandı. Teşekkürler.'}
