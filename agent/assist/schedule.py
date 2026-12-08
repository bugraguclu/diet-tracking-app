"""The coach's own tasks (CoachTask): at set times, or when a day's numbers cross a line.

The worker (management/commands/runworker.py) calls run_due() between photo jobs. A scheduled
task asks the coach its prompt as if the user had sent it, with the reading tools only: the user
is not there to see or undo a change. A time missed by longer than its LATE window (the worker
was down) is skipped to the next one, so a morning plan does not arrive in the evening. A
condition is checked against today's totals in the user's timezone: 'above' speaks as soon as the
line is crossed, 'below' from its time on, each at most once a day; it needs a daily target for
its value. Either way the coach's message lands in the chat unseen, under the task's name;
a condition whose coach call fails still sends its numbers.
"""
import logging
from datetime import datetime, time as clock, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from ..models import AiLog, ChatMessage, CoachTask, Profile
from ..services import APIError, ai_headroom, ai_request, goal_for, text, totals

logger = logging.getLogger(__name__)

MAX_TASKS = 20
MAX_FAILURES = 3
RETRY = timedelta(minutes=10)
BUSY_RETRY = timedelta(minutes=2)
LATE = {'daily': timedelta(hours=3), 'weekly': timedelta(days=1), 'monthly': timedelta(days=3)}
CONDITION_FIELDS = ('metric', 'comparison', 'percent', 'time')
FREQUENCIES = {'daily': 'Her gün', 'weekly': 'Her hafta', 'monthly': 'Her ay'}
WEEKDAYS = ['Pazartesi', 'Salı', 'Çarşamba', 'Perşembe', 'Cuma', 'Cumartesi', 'Pazar']
METRICS = {'calories': ('Kalori', 'kcal'), 'protein': ('Protein', 'g'), 'carbs': ('Karbonhidrat', 'g'),
           'fat': ('Yağ', 'g'), 'fiber': ('Lif', 'g'), 'water': ('Su', 'ml')}
COMPARISONS = ('above', 'below')
CONDITION_ASK = 'Bu durumu bana kısaca bildir ve bugün için tek bir öneri ver.'


def zone_of(user):
    name = Profile.objects.filter(user=user).values_list('timezone', flat=True).first() or settings.TIME_ZONE
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(settings.TIME_ZONE)


def parse_time(value, label='Saat'):
    value = str(value or '').strip()
    try:
        hour, minute = (int(part) for part in value.split(':'))
    except ValueError:
        raise APIError(f'{label} SS:DD biçiminde olmalı.')
    if not (0 <= hour < 24 and 0 <= minute < 60):
        raise APIError(f'{label} SS:DD biçiminde olmalı.')
    return f'{hour:02d}:{minute:02d}'


def next_run(task, after, zone=None):
    """The first time after `after` a scheduled task is due, in the user's timezone."""
    zone = zone or zone_of(task.user)
    hour, minute = (int(part) for part in task.time.split(':'))
    start = after.astimezone(zone).date()
    for offset in range(0, 370):
        day = start + timedelta(days=offset)
        if task.frequency == 'weekly' and day.weekday() != task.weekday:
            continue
        if task.frequency == 'monthly' and day.day != task.month_day:
            continue
        due = datetime.combine(day, clock(hour, minute), zone)
        if due > after:
            return due
    return None


def describe(task):
    """When the task speaks, in the words the chat shows: "Her pazartesi 09:00"."""
    if task.kind == 'schedule':
        if task.frequency == 'weekly':
            return f'Her {WEEKDAYS[task.weekday].lower()} {task.time}'
        if task.frequency == 'monthly':
            return f'Her ayın {task.month_day}. günü {task.time}'
        return f'Her gün {task.time}'
    label = METRICS[task.metric][0]
    if task.comparison == 'above':
        return f'{label} hedefi %{task.percent} aşılırsa'
    return f'{label} hedefinin %{task.percent} altında kalırsa · {task.time}'


def task_data(task):
    return {'id': task.pk, 'kind': task.kind, 'title': task.title, 'prompt': task.prompt, 'frequency': task.frequency,
            'time': task.time, 'weekday': task.weekday, 'month_day': task.month_day, 'metric': task.metric,
            'comparison': task.comparison, 'percent': task.percent, 'active': task.active, 'notify': task.notify,
            'when': describe(task), 'next_run_at': task.next_run_at.isoformat() if task.next_run_at else None,
            'last_run_at': task.last_run_at.isoformat() if task.last_run_at else None}


def clean(data, task=None):
    """The fields of a new task, or of `task` changed by `data`; raises APIError for a bad value."""
    kind = task.kind if task else data.get('kind')
    if kind not in CoachTask.KINDS:
        raise APIError('Görev türü zamanlı veya koşullu olmalı.')
    current = {name: getattr(task, name) for name in ('title', 'prompt', 'frequency', 'time', 'weekday', 'month_day', 'metric',
                                                        'comparison', 'percent', 'active', 'notify')} if task else {}
    given = {**current, **{key: value for key, value in data.items() if key in current or not task}}
    values = {'kind': kind, 'active': given.get('active', True) is not False, 'notify': given.get('notify', True) is not False}
    prompt = ' '.join(str(given.get('prompt') or '').split())
    if kind == 'schedule':
        values['prompt'] = text(prompt, 'Koçun yapacağı iş', 500, True)
        frequency = given.get('frequency') or 'daily'
        if frequency not in FREQUENCIES:
            raise APIError('Sıklık her gün, her hafta veya her ay olmalı.')
        values.update(frequency=frequency, time=parse_time(given.get('time') or '09:00'), weekday=None, month_day=None)
        if frequency == 'weekly':
            weekday = given.get('weekday')
            if not isinstance(weekday, int) or isinstance(weekday, bool) or not 0 <= weekday <= 6:
                raise APIError('Haftanın gününü seç.')
            values['weekday'] = weekday
        if frequency == 'monthly':
            month_day = given.get('month_day')
            if not isinstance(month_day, int) or isinstance(month_day, bool) or not 1 <= month_day <= 28:
                raise APIError('Ayın gününü 1 ile 28 arasında seç.')
            values['month_day'] = month_day
        values.update(metric='', comparison='', percent=None)
    else:
        metric, comparison, percent = given.get('metric'), given.get('comparison'), given.get('percent')
        if metric not in METRICS:
            raise APIError('Takip edilecek değeri seç.')
        if comparison not in COMPARISONS:
            raise APIError('Hedefin üstünde mi altında mı kalınca uyarılacağını seç.')
        most = 99 if comparison == 'below' else 200
        if not isinstance(percent, int) or isinstance(percent, bool) or not 1 <= percent <= most:
            raise APIError(f'Hedeften sapma %1 ile %{most} arasında tam sayı olmalı.')
        values.update(metric=metric, comparison=comparison, percent=percent, prompt=text(prompt, 'Koçun yapacağı iş', 500),
                      time=parse_time(given.get('time') or '21:00', 'Kontrol saati'), frequency='', weekday=None, month_day=None)
    probe = CoachTask(**{key: value for key, value in values.items() if key != 'title'})
    title = ' '.join(str(given.get('title') or '').split())
    values['title'] = text(title, 'Görev adı', 80) or (short(prompt, 60) if kind == 'schedule' else describe(probe))
    return values


def short(words, size):
    """`words` cut at a word to at most `size` characters, for a title made from the prompt."""
    if len(words) <= size:
        return words
    cut = words[:size - 1].rsplit(' ', 1)[0] if ' ' in words[:size - 1] else words[:size - 1]
    return cut.rstrip(' ,.;:') + '…'


def twin(user, values, task=None):
    """Another task of the user's that does the same at the same time: for a schedule the same
    times with the same job or name, for a condition the same line."""
    if values['kind'] == 'schedule':
        timing = {key: values[key] for key in ('frequency', 'time', 'weekday', 'month_day')}
    else:
        timing = {key: values[key] for key in ('metric', 'comparison', 'percent')}
        if values['comparison'] == 'below':
            timing['time'] = values['time']
    same = lambda words: ' '.join(str(words or '').split()).casefold()
    for other in CoachTask.objects.filter(user=user, kind=values['kind'], **timing).exclude(pk=task.pk if task else None):
        if values['kind'] == 'condition' or same(other.prompt) == same(values['prompt']) or same(other.title) == same(values['title']):
            return other
    return None


def save(user, data, task=None):
    """Creates or changes a task and works out when it runs next. A condition is kept only for
    a value with a daily target; changing what it watches lets it speak again today. A task that
    would repeat another one is refused, so the same message does not arrive twice."""
    values = clean(data, task)
    # Pausing or muting is always allowed, also for twins kept from before this check.
    changed = task is None or (values['active'] and not task.active) or any(
        getattr(task, key) != value for key, value in values.items() if key not in ('active', 'notify'))
    existing = values['active'] and changed and twin(user, values, task)
    if existing:
        hint = '' if existing.active else ' Durdurulmuş; açman yeterli.'
        raise APIError(f'Bu görev zaten kurulu: "{existing.title}".{hint}', 409, 'duplicate_task')
    if task is None:
        if CoachTask.objects.filter(user=user).count() >= MAX_TASKS:
            raise APIError(f'En fazla {MAX_TASKS} görev kurulabilir; önce birini sil.', 409, 'too_many_tasks')
        task = CoachTask(user=user)
    elif task.kind == 'condition' and any(getattr(task, name) != values[name] for name in CONDITION_FIELDS):
        task.last_fired_on = None
    if values['kind'] == 'condition' and values['active'] and not target_of(user, values['metric']):
        raise APIError(f'{METRICS[values["metric"]][0]} için günlük hedefin yok; önce hedefini belirle.', 409, 'no_target')
    for key, value in values.items():
        setattr(task, key, value)
    task.failures = 0
    task.next_run_at = next_run(task, timezone.now()) if task.kind == 'schedule' and task.active else None
    task.save()
    return task


# ---------- Conditions ----------

def target_of(user, metric, day=None):
    """The daily target the condition compares with on `day` (today in the user's timezone), or 0."""
    if metric == 'water':
        return Profile.objects.filter(user=user).values_list('water_target', flat=True).first() or 0
    day = day or timezone.now().astimezone(zone_of(user)).date()
    return (goal_for(user, day) or {}).get(metric) or 0


def condition_state(task, now=None):
    """Today's value against the target, and whether the condition holds now:
    {'value', 'target', 'percent' (how far from the target), 'met'} or None without a target."""
    zone = zone_of(task.user)
    local = (now or timezone.now()).astimezone(zone)
    with timezone.override(zone):
        today = local.date()
        target = target_of(task.user, task.metric, today)
        if not target:
            return None
        values = totals(task.user, today)
    value = values.get(task.metric) or 0
    off = round((value - target) / target * 100)
    if task.comparison == 'above':
        met = value > target * (1 + task.percent / 100)
    else:
        met = local.strftime('%H:%M') >= task.time and value < target * (1 - task.percent / 100)
    return {'date': str(today), 'value': value, 'target': target, 'percent': off, 'met': met}


def amount(value, unit):
    return f'{round(value):,}'.replace(',', '.') + f' {unit}'


def condition_line(task, state):
    label, unit = METRICS[task.metric]
    side = f'%{abs(state["percent"])} üstünde' if state['percent'] >= 0 else f'%{abs(state["percent"])} altında'
    return f'{label}: {amount(state["value"], unit)} / {amount(state["target"], unit)}, hedefin {side}.'


# ---------- Running ----------

def deliver(task, content, sources=(), log_id=None):
    # Linked to its request log, the message can be reported like any other reply.
    log = AiLog.objects.filter(user=task.user, pk=log_id).first() if log_id else None
    return ChatMessage.objects.create(user=task.user, role='assistant', content=content, sources=list(sources), task=task,
                                      ai_log=log, seen=False)


def ask_coach(task, message, note):
    from . import tasks as ai_tasks
    with ai_request(task.user, wait=0):
        return ai_tasks.coach_answer(task.user, message, task_note=note)


def run(task, now=None, state=None):
    """Runs one task now and leaves its message in the chat. Raises APIError when the coach
    could not answer a scheduled task; the caller decides when to try again."""
    now = now or timezone.now()
    zone = zone_of(task.user)
    with timezone.override(zone):
        if task.kind == 'condition':
            state = state or condition_state(task, now)
            if state is None:
                raise APIError(f'{METRICS[task.metric][0]} için günlük hedef yok; koşul kontrol edilemez.', 409, 'no_target')
            line = condition_line(task, state)
            day = [{'kind': 'day', 'date': state['date']}]
            happened = 'Koşul şimdi gerçekleşti' if state['met'] else 'Kullanıcı koşulu elle kontrol ettirdi; şu an gerçekleşmiyor'
            note = (f'Bu mesaj kullanıcının kurduğu "{task.title}" koşullu görevinden geliyor ({describe(task)}). '
                    f'{happened}: {line} Kullanıcı şu an sohbette değil; kayıt değiştirme, soru sorma. '
                    'Durumu bu sayılarla tek cümlede söyle, sonra en fazla bir öneri ver.')
            try:
                answer = ask_coach(task, task.prompt or CONDITION_ASK, note)
                message = deliver(task, answer['reply'], answer['sources'] or day, answer.get('ai_log_id'))
            except APIError as error:
                logger.info('Condition task %s spoke without the coach: %s', task.pk, error.code)
                message = deliver(task, line, day)
        else:
            note = (f'Bu mesaj kullanıcının kurduğu "{task.title}" zamanlanmış görevinden geliyor ({describe(task)}). '
                    'Kullanıcı şu an sohbette değil: istenen işi yalnız okuma araçlarıyla yap, kayıt değiştirme, soru sorma. '
                    'Sonucu kısa ve dönemiyle birlikte yaz.')
            answer = ask_coach(task, task.prompt, note)
            message = deliver(task, answer['reply'], answer['sources'], answer.get('ai_log_id'))
    task.last_run_at, task.failures = now, 0
    task.save(update_fields=['last_run_at', 'failures'])
    return message


def run_schedule(task, now):
    """Claims a due scheduled task for this worker, runs it and handles failures."""
    following = next_run(task, now)
    claimed = CoachTask.objects.filter(pk=task.pk, active=True, next_run_at=task.next_run_at).update(next_run_at=following)
    if not claimed:
        return
    if now - task.next_run_at > LATE.get(task.frequency, LATE['daily']):
        logger.info('Coach task %s missed its time %s; next at %s', task.pk, task.next_run_at, following)
        return
    try:
        run(task, now)
    except APIError as error:
        if error.code == 'ai_busy':
            CoachTask.objects.filter(pk=task.pk).update(next_run_at=min(following, now + BUSY_RETRY) if following else now + BUSY_RETRY)
            return
        failures = task.failures + 1
        if failures < MAX_FAILURES and error.code in ('ai_retryable', 'ai_unavailable', 'ai_invalid'):
            retry = now + RETRY
            CoachTask.objects.filter(pk=task.pk).update(failures=failures,
                                                        next_run_at=min(following, retry) if following else retry)
            return
        CoachTask.objects.filter(pk=task.pk).update(failures=0)
        with timezone.override(zone_of(task.user)):
            deliver(task, f'"{task.title}" görevi bu kez çalışamadı: {error.message}')
    except Exception:
        logger.exception('Coach task %s failed', task.pk)
        CoachTask.objects.filter(pk=task.pk).update(failures=0)


def check_condition(task, now):
    state = condition_state(task, now)
    if not state or not state['met']:
        return
    today = datetime.fromisoformat(state['date']).date()
    claimed = (CoachTask.objects.filter(pk=task.pk, active=True)
               .filter(Q(last_fired_on__isnull=True) | ~Q(last_fired_on=today)).update(last_fired_on=today))
    if not claimed:
        return
    try:
        run(task, now, state)
    except Exception:
        logger.exception('Condition task %s failed', task.pk)


def waiting(now=None):
    """Whether a scheduled task is due and may run now (run_due would start it)."""
    due = CoachTask.objects.filter(active=True, user__is_active=True, kind='schedule', next_run_at__lte=now or timezone.now())
    return due.exclude(user__username__startswith='demo-').exists() and ai_headroom()


def run_due(now=None, conditions=True, limit=5):
    """Runs the scheduled tasks that are due (at most `limit`, and none while the site's AI places
    are taken by people) and, with `conditions`, checks every active condition. Returns how many
    tasks ran or were checked."""
    now = now or timezone.now()
    # A closed or demo account's tasks wait: nobody reads them, and the coach is not theirs to call.
    active = CoachTask.objects.filter(active=True, user__is_active=True).exclude(user__username__startswith='demo-')
    due = list(active.filter(kind='schedule', next_run_at__lte=now).select_related('user').order_by('next_run_at')[:limit])
    for task in due:
        if not ai_headroom():
            break   # people are using the coach now: the task stays due and runs on a later round
        run_schedule(task, now)
    checked = 0
    if conditions:
        for task in active.filter(kind='condition').select_related('user'):
            local = now.astimezone(zone_of(task.user))
            if task.last_fired_on and task.last_fired_on >= local.date():
                continue
            if task.comparison == 'below' and local.strftime('%H:%M') < task.time:
                continue
            check_condition(task, now)
            checked += 1
    return len(due) + checked
