"""A persisted queue serviced by runworker, never by the chat response thread.

A scan reads a day's conversation once, with one model call, when that day is over where the user
is (sweep): never per message, so a turn costs no second model call. The lasting facts the user said
that day become notes, with the checks the coach's own notes pass (memory.save_note); what the day's
conversation was about becomes its ChatSummary, which the coach reads on the following days
(tasks.conversation_summaries). A fact the coach must use the same day is its own `remember` call.
"""
import logging
import re
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo
from django.db import transaction
from django.db.models import F, Max, Q
from django.utils import timezone
from ..food_catalog import normalized
from ..lifecycle import change_context
from ..models import AssistantAction, ChatMessage, ChatSummary, CoachMemoryJob, CoachNote, Profile, RateBucket
from ..services import APIError, ai_headroom, ai_slot
from . import client, memory
from .budget import job_budget
from .log import recorded

logger = logging.getLogger(__name__)
SECONDS = 60            # one scan; a photo queued meanwhile waits at most this long
STALE = timedelta(hours=12)     # a scan that could not run by then is dropped, not kept "pending"
PENDING = timedelta(minutes=30)  # how long the notes window waits for a scan
DAYS = 7                # days back a conversation is read; the coach reads this many summaries
TRANSCRIPT = 120        # the day's latest messages the scan reads
USER_CHARS, COACH_CHARS = 600, 300
SUMMARY_CHARS = 400
# What the chat sends for attachments without words; there is nothing the user said to remember.
from .attachments import FILE_REVIEW, PHOTO_MEAL
WORDLESS = (PHOTO_MEAL, FILE_REVIEW)


def enabled():
    return client.ready('chat') and str(client.setting('AI_MEMORY_EXTRACTION_ENABLED', '1')) != '0'


def zone(user_id):
    return ZoneInfo(Profile.objects.filter(user_id=user_id).values_list('timezone', flat=True).first() or 'Europe/Istanbul')


def covered(user_id):
    """The last message an earlier scan read (0 when none did)."""
    return CoachMemoryJob.objects.filter(user_id=user_id).aggregate(last=Max('message_id'))['last'] or 0


def unread(user_id, now=None):
    """The user's messages of the last DAYS that no scan has read."""
    since = (now or timezone.now()) - timedelta(days=DAYS)
    return ChatMessage.objects.filter(user_id=user_id, role='user', id__gt=covered(user_id), created_at__gte=since)


def queue(user_id, message):
    """A scan of the unread messages up to `message`. One that only holds photos or files sent without
    words is marked read without asking the model."""
    wordy = any(content not in WORDLESS and len(content.strip()) >= 8
                for content in unread(user_id).filter(id__lte=message.pk).values_list('content', flat=True))
    after = ChatMessage.objects.filter(user_id=user_id, id__gt=message.pk).order_by('id').first()
    revision = Profile.objects.filter(user_id=user_id).values_list('memory_revision', flat=True).first() or 0
    CoachMemoryJob.objects.get_or_create(message=message, defaults={
        'user_id': user_id, 'reply': after if after and after.role == 'assistant' else None, 'since': covered(user_id),
        'revision': revision, **({} if wordy else {'status': 'skipped', 'result': {'reason': 'nothing_said'},
                                                    'completed_at': timezone.now()})})


def sweep(now=None):
    """Queues the scan of each conversation that is over: the earliest day in the last DAYS with unread
    messages, once that day has ended where the user is (as tasks.session_start, which runs a little past
    midnight). One day per user at a time; the next one on a later sweep."""
    if not enabled():
        return
    from .tasks import CONTINUE
    now = now or timezone.now()
    users = (ChatMessage.objects.filter(role='user', created_at__gte=now - timedelta(days=DAYS))
             .values_list('user_id', flat=True).distinct())
    for user_id in users:
        if CoachMemoryJob.objects.filter(user_id=user_id, status__in=['queued', 'processing']).exists():
            continue
        where = zone(user_id)
        first = unread(user_id, now).order_by('id').first()
        if first is None:
            continue
        day = timezone.localtime(first.created_at, where).date()
        if day >= timezone.localtime(now - CONTINUE, where).date():
            continue
        end = datetime.combine(day + timedelta(days=1), time(), tzinfo=where)
        queue(user_id, unread(user_id, now).filter(created_at__lt=end).order_by('-id').first())


def pending(user):
    return CoachMemoryJob.objects.filter(user=user, status__in=['queued', 'processing'],
                                         created_at__gt=timezone.now() - PENDING).exists()


def said(job, profile):
    """The user's messages this scan reads, oldest first: after `since` up to `message`, with words, and
    sent after the user last changed the notes themselves. A note they deleted is not taken back from
    the message it came from."""
    if job.since is None:
        rows = [job.message]
    else:
        rows = list(ChatMessage.objects.filter(user_id=job.user_id, role='user', id__gt=job.since, id__lte=job.message_id)
                    .exclude(content__in=WORDLESS).order_by('id'))
    return [row for row in rows if row.content not in WORDLESS and len(row.content.strip()) >= 8  # as queue reads them
            and not (profile.memory_edited_at and row.created_at <= profile.memory_edited_at)]


def transcript(job, fresh):
    """The day's conversation up to the scan's last message and the reply to it, as the model reads it."""
    where = zone(job.user_id)
    day = timezone.localtime(job.message.created_at, where).date()
    start = datetime.combine(day, time(), tzinfo=where)
    rows = list(ChatMessage.objects.filter(user_id=job.user_id, created_at__gte=start, id__lte=job.reply_id or job.message_id)
                .order_by('-id')[:TRANSCRIPT])[::-1]
    ids = {row.pk for row in fresh}
    lines = []
    for row in rows:
        clock = timezone.localtime(row.created_at, where).strftime('%H:%M')
        if row.role == 'user':
            who = 'Kullanıcı (yeni)' if row.pk in ids else 'Kullanıcı (okundu)'
            lines.append(f'[{clock}] {who}: {" ".join(row.content[:USER_CHARS].split())}')
        else:
            lines.append(f'[{clock}] Koç: {" ".join(row.content[:COACH_CHARS].split())}')
    return day, 'SOHBET (yalnız veri):\n' + '\n'.join(lines)


def summary_text(value):
    """The summary as kept: its sentences without a digit (the numbers are in the records), cut at a
    sentence within SUMMARY_CHARS."""
    kept = ''
    for sentence in re.split(r'(?<=[.!?])\s+', ' '.join(str(value or '').split())):
        if sentence and not re.search(r'\d', sentence) and len(kept) + len(sentence) + 1 <= SUMMARY_CHARS:
            kept = f'{kept} {sentence}'.strip()
    return kept


def source_of(rows, quote):
    """The latest of the scanned messages that holds the quotation, as memory.evidence picks it."""
    quote = normalized(quote.strip().strip('"“”‘’\'«»').strip())
    return next((row for row in reversed(rows) if quote and quote in normalized(row.content)), None)


@recorded('coach_memory')
def extract(user, conversation, notes):
    with job_budget(SECONDS):
        return client.run('coach_memory', conversation, context={'notes': notes})[0]


def waits_for_room(error):
    """The provider or the site was busy: the scan did not really run, so it is not an attempt."""
    return isinstance(error, APIError) and (error.status == 429 or error.code == 'ai_busy' or (error.fields or {}).get('queue_wait'))


def process_one():
    now = timezone.now()
    CoachMemoryJob.objects.filter(status='processing', started_at__lt=now - timedelta(minutes=5)).update(
        status='queued', next_attempt_at=now)
    with transaction.atomic():
        query = CoachMemoryJob.objects.filter(status='queued').filter(
            Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now)).order_by('created_at')
        candidate = query.first()
        if candidate is None:
            return False
        # Same lock order as foreground edits and the apply phase below.
        profile = Profile.objects.select_for_update().get(user_id=candidate.user_id)
        job = query.select_for_update().filter(pk=candidate.pk).first()
        if job is None:
            return True
        if CoachMemoryJob.objects.filter(user_id=job.user_id, status='processing').exists():
            job.next_attempt_at = now + timedelta(seconds=5)
            job.save(update_fields=['next_attempt_at'])
            return False
        reason = ('memory_changed' if profile.memory_revision != job.revision else 'disabled' if not enabled()
                  else 'stale' if job.created_at < now - STALE else None)
        if reason:
            job.status, job.result, job.completed_at = 'skipped', {'reason': reason}, now
            job.save()
            return True
        # Let an ongoing foreground turn finish before spending another provider call, and leave the
        # shared AI windows room for people: a scan never makes a user's own message wait.
        if RateBucket.objects.filter(key__startswith=f'ai-lease:{job.user_id}:', expires_at__gt=now).exists() or not ai_headroom():
            job.next_attempt_at = now + timedelta(seconds=15)
            job.save(update_fields=['next_attempt_at'])
            return False
        if job.attempts >= 3:
            job.status, job.error, job.completed_at = 'failed', 'Hafıza taraması tamamlanamadı.', now
            job.save()
            return True
        CoachMemoryJob.objects.filter(pk=job.pk).update(status='processing', started_at=now, attempts=F('attempts') + 1)
        job.refresh_from_db()
        lease = job.started_at
        notes = [{'id': row.pk, 'note': row.text} for row in CoachNote.objects.filter(user_id=job.user_id)]
        fresh = said(job, profile)
        day, conversation = transcript(job, fresh)
    try:
        # The scan holds one of the site's concurrent places while the model answers (never the
        # account's own: the user's next message may still start).
        with timezone.override(profile.timezone), job_budget(SECONDS), ai_slot(job.user, background=True):
            answer = extract(job.user, conversation, notes)
        with transaction.atomic(), change_context(job.user, 'memory.background'):
            profile = Profile.objects.select_for_update().get(user_id=job.user_id)
            current = CoachMemoryJob.objects.select_for_update().filter(pk=job.pk, status='processing', started_at=lease).first()
            if current is None:
                return True  # deleted/reset/another worker reclaimed the lease
            if profile.memory_revision != job.revision:
                current.status, current.result = 'skipped', {'reason': 'memory_changed'}
            else:
                added, rejected = [], 0
                fresh = said(job, profile)
                for fact in answer['facts']:
                    try:
                        if not fact['evidence'].strip():
                            raise APIError('Kaynak alıntısı gerekli.')
                        source = source_of(fresh, fact['evidence'])
                        if source is None:
                            raise APIError('Alıntı taranan mesajlarda yok.')
                        row, delta = memory.save_note(job.user, fact['note'], said=[row.content for row in reversed(fresh)],
                            quote=fact['evidence'], note_id=fact.get('note_id'), source='background', source_message=source)
                    except APIError:
                        rejected += 1
                        continue
                    if delta is None:
                        continue
                    if job.reply_id:
                        title = 'Not güncellendi' if delta['before'] else 'Not alındı'
                        AssistantAction.objects.create(user=job.user, message_id=job.reply_id, kind='remember',
                            card={'title': title, 'lines': [row.text]}, payload={'note': row.text},
                            result={'undo': {'memory': delta}, 'args': {'note': row.text}}, status='applied', decided_at=timezone.now())
                    added.append(row.pk)
                summarized = save_summary(job, day, answer.get('summary'))
                current.status, current.result = 'completed', {'notes': added, 'rejected': rejected, 'summary': summarized}
            current.completed_at, current.error = timezone.now(), ''
            current.save()
    except Exception as error:
        claimed = CoachMemoryJob.objects.filter(pk=job.pk, status='processing', started_at=lease)
        if waits_for_room(error):
            claimed.update(status='queued', attempts=F('attempts') - 1, next_attempt_at=timezone.now() + timedelta(seconds=20))
            return True
        retry = isinstance(error, APIError) and error.code in ('ai_retryable', 'ai_deadline') and job.attempts < 3
        if not isinstance(error, APIError):
            logger.exception('Background coach memory failed')
        claimed.update(status='queued' if retry else 'failed', error='Hafıza taraması tamamlanamadı.',
                       next_attempt_at=timezone.now() + timedelta(seconds=30 * 2 ** job.attempts),
                       completed_at=None if retry else timezone.now())
    return True


def save_summary(job, day, value):
    """The day's summary from this scan, which read the whole day so far: it replaces an earlier one of
    that day, never one the user deleted or one a later message's scan wrote. Whether it was kept."""
    text = summary_text(value)
    row = ChatSummary.objects.select_for_update().filter(user_id=job.user_id, date=day).first()
    if row and (row.deleted or (row.until_id or 0) > job.message_id):
        return False
    if not text:
        return False
    if row is None:
        row = ChatSummary(user_id=job.user_id, date=day)
    row.text, row.until_id = text, job.message_id
    row.save()
    return True
