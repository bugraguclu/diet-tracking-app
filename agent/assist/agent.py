"""The coach as an agent: the model answers with tool calls, the server runs them
(assist/tools.py) and sends the results back, until the model writes its answer.

Rounds are capped and share one deadline, so a turn ends in time even when the provider
is slow. When the provider fails after a change was already saved, the turn still ends
with a short reply naming the changes: a saved change is never reported as an error.
A reply that says something was saved when no tool saved it never reaches the user: the
model is made to call the tool, and a reply still claiming it is written again (honest).
"""
import json
import logging
import re
import time
from datetime import date
from ..services import APIError
from . import client, log as ai_log, metrics, registry, tools
from .attachments import PHOTO_MEAL

MAX_ROUNDS = 6
MAX_CALLS = 8           # tool calls answered in one round; the rest are told to wait
RESULT_CHARS = 10000    # a day with its ingredients fits; a longer result is cut
TURN_SECONDS = 80       # explicit coach turn budget; independent of gthread worker timeout
logger = logging.getLogger(__name__)
COPIED = ('Yanıtın, aracın sana yazdığı hata notunu kullanıcıya aynen aktarıyor. O not sana yazıldı: ne olduğunu kullanıcıya '
          'kendi sözlerinle, üslup sinyalindeki hitapla tek kısa cümlede söyle veya eksik bilgiyi sor.')
NOT_DONE = 'Bunu şu an yapamadım. Ne istediğini biraz daha açık yazar mısın?'
HONEST = ('Bu turda hiçbir değişiklik kaydedilmedi. Yanıtını buna göre yeniden yaz: kaydettiğini, eklediğini veya not '
          'aldığını söyleme. Araç hata verdiyse nedenini söyle; bilgi eksikse kısaca sor.')


def done(turn):
    """The reply when the model could not write one after making changes: the cards say the rest."""
    if not turn.actions:
        raise APIError('AI geçerli bir yanıt üretemedi.', 502, 'ai_invalid')
    titles = list(dict.fromkeys(action['card']['title'] for action in turn.actions))
    return ', '.join([titles[0], *(title[0].lower() + title[1:] for title in titles[1:])]) + '.'


def drain(events):
    """The value a turn's event generator returns, its events ignored."""
    while True:
        try:
            next(events)
        except StopIteration as stop:
            return stop.value



def streamed(round):
    """A streamed round's text pieces as ('text', piece) events, then ('reset',) if it called tools."""
    shown = False
    while True:
        try:
            piece = next(round)
        except StopIteration as stop:
            answer = stop.value
            break
        shown = True
        yield ('text', piece)
    if shown and answer['tool_calls']:
        yield ('reset',)
    return answer


ANNOUNCES = re.compile(r'\b\w+(yorum|yoruz|cegim|cagim|cegiz|cagiz)\b')


def settled(turn, calls, results):
    """The reply that ends the turn without another round: the sentence the model wrote in its plain
    writes' `say` (tools.PLAIN_WRITES), once every call of the round was one of them and was saved, the
    sentence does not merely announce it, claims nothing else and states no number the user did not write. Else ''."""
    if not calls or len(results) != len(calls) or any(call['name'] not in tools.PLAIN_WRITES for call in calls) \
            or not all(result.get('ok') for result in results) or len(turn.spoken) != len(calls):
        return ''
    content = ' '.join(dict.fromkeys(turn.spoken))
    told = tools.normalized(content)
    if '<' in content or tools.claims(turn, content) or ANNOUNCES.search(told):
        return ''   # "Hemen ekliyorum." announces the change; the reply says it was made
    known = [*turn.heard, *tools.result_numbers(turn)]
    for raw in tools.WRITTEN_NUMBER.findall(content):
        value = tools.claim_value(raw)
        if not any(abs(value - other) <= max(.051, abs(value) * .005) for other in known):
            return ''
    return content



def run(user, message, *, context, history=(), said=(), reply='', attachments=(), asked=False, specs=None, note=''):
    return drain(events(user, message, context=context, history=history, said=said, reply=reply, attachments=attachments,
                        asked=asked, specs=specs, note=note, stream=False))


def events(user, message, *, context, history=(), said=(), reply='', attachments=(), asked=False, specs=None, note='', stream=True):
    from .budget import job_budget
    with job_budget(limit=TURN_SECONDS):
        return (yield from _run(user, message, context=context, history=history, said=said, reply=reply, attachments=attachments,
                                asked=asked, specs=specs, note=note, stream=stream))


def _run(user, message, *, context, history=(), said=(), reply='', attachments=(), asked=False, specs=None, note='', stream=False):
    """(reply, turn) for the user's message; turn.actions are the changes that were made and
    turn.sources what the reply rests on. `specs` narrows the tools (a task the coach runs on its
    own only reads); `note` is said about this message alone, after the rules."""
    task = registry.TASKS['coach_tools']
    specs = tools.SPECS if specs is None else specs
    offered = {spec['function']['name'] for spec in specs}
    turn = tools.Turn(said=[message, *said], reply=reply, attachments=list(attachments), asked=asked,
                      notes=[row['note'] for row in (context or {}).get('coach_notes') or []])
    from .context import for_model
    system = client.system_message(task, for_model(context or {}), message=message, history=history)
    notes = [note] if note else []
    if context.get('viewing_date'):
        # Seen live: with yesterday on the home screen, "bu günü değerlendir" was read as today.
        from .actions import long_date
        shown = long_date(date.fromisoformat(context['viewing_date']))
        notes.append(f'Kullanıcı ana ekranda {shown} gününe bakıyor; "bu gün", "bu günü", "buradaki", "bu öğün" o gündür. '
                     'O günü get_day ile oku.')
    if notes:
        system = {'role': 'system', 'content': system['content'] + ''.join('\n\nBU MESAJ İÇİN: ' + line for line in notes)}
    messages = [system, *history, {'role': 'user', 'content': message}]
    ai_log.note_context(context)
    from .budget import remaining
    deadline = time.monotonic() + min(TURN_SECONDS, remaining())
    photo = photo_for(message, context, turn.attachments) if 'log_meal' in offered else None
    if photo is not None:
        with client.provider_deadline(deadline):
            reply = photo_meal(user, photo, turn, messages)
        if reply:
            if stream:
                yield ('text', reply)
            return reply, turn
    corrected = set()   # one note-only round and one round that must call a tool, per turn
    force = None
    for index in range(MAX_ROUNDS):
        final = index == MAX_ROUNDS - 1
        try:
            if stream:
                answer = yield from streamed(client.stream_round(task, messages, specs, final=final, deadline=deadline,
                                                                 patient=index > 0, force=force))
            else:
                answer = client.tool_round(task, messages, specs, final=final, deadline=deadline, patient=index > 0, force=force)
        except Exception as error:
            if not turn.actions:
                raise
            if not isinstance(error, APIError):
                logger.exception('Coach round failed after changes were made')
            return done(turn), turn
        force = None
        calls = answer['tool_calls']
        if not calls and not final:
            hint = tools.nudge(turn, answer['content'])
            kind = hint and ('call' if hint.tool else 'note')
            if hint and kind not in corrected:
                # The answer is dropped and the round asked again with the note.
                corrected.add(kind)
                ai_log.flag('nudged', sorted(corrected))
                messages[0] = {'role': 'system', 'content': system['content'] + '\n\nBU MESAJ İÇİN: ' + hint.note}
                # A tool this message does not offer (a task that only reads) is not forced.
                force = hint.tool if hint.tool == 'required' or hint.tool in offered else None
                if stream:
                    yield ('reset',)
                continue
        if final or not calls:
            reply = honest(task, messages, system, answer['content'], turn, deadline, specs)
            return uncopied(task, messages, system, reply, turn, deadline, specs), turn
        if messages[0] is not system:
            # A note saying nothing was saved is out of date once the model calls tools.
            messages = [system, *messages[1:]]
        messages.append({'role': 'assistant', 'content': answer['content'] or None, 'tool_calls': [
            {'id': call['id'], 'type': 'function', 'function': {'name': call['name'], 'arguments': call['arguments']}}
            for call in calls]})
        results = []
        turn.spoken.clear()
        for position, call in enumerate(calls):
            if call['name'] not in offered:
                result = {'ok': False, 'error': 'Bu araç bu mesajda kullanılamaz; elindeki sonuçlarla yanıtla.'}
            elif position < MAX_CALLS:
                with client.provider_deadline(deadline):
                    result, _ = tools.execute(user, call['name'], call['arguments'], turn)
            else:
                result = {'ok': False, 'error': 'Bir turda en fazla 8 araç çağrısı yanıtlanır; gerekirse sonra tekrar çağır.'}
            results.append(result)
            content = json.dumps(result, ensure_ascii=False, default=str)
            if call['name'] not in ('get_goals', 'manage_goal'):
                content = content[:16000 if call['name'] == 'read_attachment' else RESULT_CHARS]
            messages.append({'role': 'tool', 'tool_call_id': call['id'], 'name': call['name'], 'content': content})
        reply = settled(turn, calls, results) if index == 0 else ''
        turn.spoken.clear()
        if reply:
            # The round that would only repeat this sentence after the results is not asked.
            ai_log.flag('settled', sorted({call['name'] for call in calls}))
            if stream:
                yield ('text', reply)
            return reply, turn
    return done(turn), turn


def honest(task, messages, system, reply, turn, deadline, specs=None):
    """The reply the user gets. One that claims a change no tool made in this turn is written
    again once, as text only; if it still claims one, its claiming sentences are dropped."""
    reply = reply.strip()
    if not reply:
        return done(turn)
    if not tools.claims(turn, reply):
        return reply
    turn.reply_corrected = True
    ai_log.flag('rewritten', 'claim')
    again = ''
    try:
        answer = client.tool_round(task, [{'role': 'system', 'content': system['content'] + '\n\nBU MESAJ İÇİN: ' + HONEST},
                                          *messages[1:]], tools.SPECS if specs is None else specs, final=True,
                                  deadline=deadline, patient=True)
        again = answer['content'].strip()
    except Exception as error:
        if not isinstance(error, APIError):
            logger.exception('Coach rewrite round failed')
    if again and not tools.claims(turn, again):
        return again
    kept = tools.without_claims(again or reply, turn)
    if kept:
        return kept
    return done(turn) if turn.actions else tools.UNSAVED


# ---------- A photo sent without words ----------

def photo_for(message, context, attachments):
    """The photo to log when the message is the chat's own words for a photo sent alone (PHOTO_MEAL):
    every attachment of this message is a photo. None otherwise."""
    if message != PHOTO_MEAL:
        return None
    current = set((context or {}).get('current_attachment_ids') or [])
    sent = [a for a in attachments if str(a.pk) in current]
    if not sent or not all(a.content_type.startswith('image/') and a.photo_id for a in sent):
        return None
    return sent[0]  # the other photos of the message are its primary photo's: one meal, one read


def photo_meal(user, photo, turn, messages):
    """Logs the photo's meal as log_meal would, without a model round to decide that. The reply when it
    was saved; otherwise '' and the call with its result is added to `messages`, so the model goes on
    from there (says why, or reads the photo) instead of deciding the same call again."""
    arguments = json.dumps({'attachment_id': str(photo.pk)})
    result, _ = tools.execute(user, 'log_meal', arguments, turn)
    ai_log.flag('shortcut', 'photo_meal')
    if result.get('ok'):
        # meal_type is already the name people use (tools.MEAL_NAMES): "öğle yemeği olarak ekledim".
        return f'Fotoğraftaki öğünü {result.get("meal_type") or "öğün"} olarak ekledim: {result["title"]}.'
    messages.append({'role': 'assistant', 'content': None, 'tool_calls': [
        {'id': 'call_photo', 'type': 'function', 'function': {'name': 'log_meal', 'arguments': arguments}}]})
    messages.append({'role': 'tool', 'tool_call_id': 'call_photo', 'name': 'log_meal',
                     'content': json.dumps(result, ensure_ascii=False, default=str)[:RESULT_CHARS]})
    return ''


# ---------- A reply that repeats a tool's note to the model ----------

def uncopied(task, messages, system, reply, turn, deadline, specs=None):
    """A reply that hands the user a tool's error note word for word ("Kullanıcı sana bu adı vermedi…") is
    written again once; if it still does, the sentences carrying the note are dropped."""
    errors = [event['error'] for event in turn.events if event.get('error')]
    copied = metrics.copied_error(reply, errors)
    if not copied:
        return reply
    ai_log.flag('tool_error_copied', next(event['tool'] for event in turn.events if event.get('error') == copied))
    ai_log.flag('rewritten', 'copied_error')
    again = ''
    try:
        answer = client.tool_round(task, [{'role': 'system', 'content': system['content'] + '\n\nBU MESAJ İÇİN: ' + COPIED},
                                          *messages[1:]], tools.SPECS if specs is None else specs, final=True,
                                  deadline=deadline, patient=True)
        again = answer['content'].strip()
    except Exception as error:
        if not isinstance(error, APIError):
            logger.exception('Coach rewrite round failed')
    if again and not metrics.copied_error(again, errors) and not tools.claims(turn, again):
        return again
    runs = metrics.shingles(copied)
    kept = ' '.join(sentence for sentence in re.split(r'(?<=[.!?])\s+', again or reply)
                    if len(metrics.shingles(sentence) & runs) < 2)
    return kept.strip() or (done(turn) if turn.actions else NOT_DONE)
