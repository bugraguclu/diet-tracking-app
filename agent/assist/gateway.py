"""Vercel AI Gateway in front of NVIDIA, per task: AI_ROUTES=meal_photo=deepseek/deepseek-v4.1-flash,...

Off while AI_GATEWAY_API_KEY or AI_ROUTES is empty: nothing here runs and every request goes to NVIDIA
exactly as before. A routed task asks its Vercel model first (client.via_gateway, from complete() and
tool_round()); when that fails for any reason, the same request goes on to today's NVIDIA model within
the same job, and the user notices nothing but the wait.

The body is today's OpenAI request with thinking off (`reasoning.effort: none`), `json_schema` output for
schema tasks, no NVIDIA extensions (`chat_template_kwargs`, `nvext`), and `providerOptions.gateway` keeping
Vercel to AI_GATEWAY_PROVIDERS (`only`) and to providers that do not train on prompts
(`disallowPromptTraining`). Docs: vercel.com/docs/ai-gateway, openai-chat-completions/advanced and
/reasoning, models-and-providers/provider-filtering-and-ordering, security-and-compliance/disallow-prompt-training.

Web and worker processes decide alike from RateBucket rows:
    ai-gateway:off:credit      after a 402: until the balance is above AI_GATEWAY_MIN_BALANCE again, read
                               every 10 minutes; 6 hours while the balance cannot be read
    ai-gateway:off:auth        after a 401 or 403: an hour
    ai-gateway:off:busy        after 3 busy answers, timeouts or network errors in a row: 5 minutes
    ai-gateway:strikes         that run; a good answer ends it
    ai-gateway:balance         the balance in cents (GET /v1/credits), kept 10 minutes
    ai-gateway:balance:unread  a read that failed, also kept 10 minutes
A balance under AI_GATEWAY_MIN_BALANCE skips Vercel; one that cannot be read does not (a 402 stops it
anyway). Vercel calls have their own window (AI_GATEWAY_RATE_LIMIT_PER_MINUTE) and never use NVIDIA's.
Nothing here buys credits or changes billing: buying credits would end the free monthly credit for good.
"""
import asyncio
import math
import re
from datetime import timedelta
from decimal import Decimal, InvalidOperation
import httpx
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from ..models import RateBucket
from ..services import APIError, limit
from . import registry

OFF = 'ai-gateway:off:'
STRIKES = 'ai-gateway:strikes'
BALANCE = 'ai-gateway:balance'
UNREAD = 'ai-gateway:balance:unread'
PAUSES = {'credit': timedelta(hours=6), 'auth': timedelta(hours=1), 'busy': timedelta(minutes=5)}
READ_EVERY = timedelta(minutes=10)
STRIKE_LIMIT = 3
CREDITS_SECONDS = 5
BUSY_REASONS = ('rate_limited', 'server_error', 'timeout', 'network')
# Why a routed request went on to NVIDIA, as kept in the AI log ('error' on the Vercel round,
# 'fallback_reason' on the NVIDIA round after it); ai_report shows these labels.
REASONS = {
    'unauthorized': 'Vercel anahtarı geçersiz (401)',
    'no_credit': 'Vercel kredisi bitti (402)',
    'forbidden': 'Vercel izin vermedi (403)',
    'not_found': 'Vercel modeli bulamadı (404)',
    'rejected': 'Vercel isteği reddetti',
    'rate_limited': 'Vercel yoğun (429)',
    'server_error': 'Vercel hata verdi (5xx)',
    'timeout': 'Vercel zamanında yanıt vermedi',
    'network': 'Vercel’e ulaşılamadı',
    'invalid': 'Vercel yanıtı kullanılamadı',
    'off_credit': 'Vercel kapalı: kredi bitmişti',
    'off_auth': 'Vercel kapalı: anahtar veya izin hatası',
    'off_busy': 'Vercel kapalı: art arda yoğundu',
    'low_balance': 'Vercel bakiyesi eşiğin altında',
    'window': 'Vercel’in dakikalık sınırı doluydu',
    'no_time': 'İşin süresinde Vercel’e yer yoktu',
    'failed_earlier': 'Vercel bu işte zaten başarısız olmuştu',
    'unexpected': 'Vercel denemesinde beklenmeyen hata',
}
SECRET = re.compile(r'\b(?:vck|sk|nvapi)[-_][A-Za-z0-9_\-]{6,}')


def routes(value=None):
    """{task name: Vercel model} from AI_ROUTES, or from `value` in the same form
    ('meal_photo=deepseek/deepseek-v4.1-flash,meal_text=...' or a dict)."""
    value = (getattr(settings, 'AI_ROUTES', '') if value is None else value) or ''
    pairs = value.items() if isinstance(value, dict) else (part.partition('=')[::2] for part in str(value).split(','))
    return {name.strip(): model.strip() for name, model in pairs if name.strip() and model.strip()}


def model_for(task):
    """The Vercel model this task asks first, or '' (then only NVIDIA is asked, as before)."""
    return routes().get(task.name, '') if getattr(settings, 'AI_GATEWAY_API_KEY', '') else ''


def providers():
    return [name.strip() for name in (getattr(settings, 'AI_GATEWAY_PROVIDERS', '') or '').split(',') if name.strip()]


def url():
    return settings.AI_GATEWAY_URL


def credits_url():
    """GET /v1/credits, next to the chat completions endpoint."""
    return url().split('/chat/completions')[0].rstrip('/') + '/credits'


def headers():
    return {'Authorization': f'Bearer {settings.AI_GATEWAY_API_KEY}', 'Accept': 'application/json'}


def seconds(task, tools=False):
    """The longest one Vercel answer may take for this kind of call before NVIDIA is asked."""
    kind = 'TOOLS' if tools else 'VISION' if task.kind == 'vision' else 'TEXT'
    return float(getattr(settings, f'AI_GATEWAY_{kind}_SECONDS'))


def body(task, messages, model, *, tools=None, choice=None):
    """Today's request as Vercel takes it: thinking off, json_schema output, no NVIDIA extensions, only
    AI_GATEWAY_PROVIDERS and none that trains on prompts. Images stay data URLs inside `messages`."""
    data = {'model': model, 'messages': messages, 'temperature': task.temperature, 'top_p': .9, 'max_tokens': task.max_tokens}
    if tools is not None:
        data['tools'], data['tool_choice'] = tools, choice
    elif task.schema:
        data['response_format'] = {'type': 'json_schema', 'json_schema': {
            'name': task.schema.replace('.', '_'), 'schema': registry.wire_schema(task.schema), 'strict': True}}
    gateway = {'disallowPromptTraining': True}
    if providers():
        gateway['only'] = providers()
    return {**data, **reasoning(), 'providerOptions': {'gateway': gateway}}


def reasoning():
    """Thinking off: {'reasoning': {'effort': 'none'}} (AI_GATEWAY_REASONING=none, the default). 'off' sends
    {'enabled': false} instead and 'omit' nothing, for a model whose catalog entry does not take 'none'."""
    value = (getattr(settings, 'AI_GATEWAY_REASONING', '') or 'none').strip()
    if value == 'omit':
        return {}
    return {'reasoning': {'enabled': False} if value == 'off' else {'effort': value}}


def reason_for(status):
    """Why a Vercel answer with this HTTP status goes on to NVIDIA ('' for 200)."""
    if status == 200:
        return ''
    known = {401: 'unauthorized', 402: 'no_credit', 403: 'forbidden', 404: 'not_found', 429: 'rate_limited'}
    return known.get(status, 'server_error' if status >= 500 else 'rejected')


# ---------- Shared state: pauses, the run of busy answers, the balance ----------

def skip_reason():
    """Why Vercel is not asked right now, or '' when it is."""
    now = timezone.now()
    paused = {row.key[len(OFF):] for row in RateBucket.objects.filter(key__startswith=OFF, expires_at__gt=now)}
    for name in ('auth', 'busy'):
        if name in paused:
            return 'off_' + name
    left = balance()
    minimum = Decimal(str(settings.AI_GATEWAY_MIN_BALANCE))
    if 'credit' in paused:
        if left is None or left <= minimum:
            return 'off_credit'
        RateBucket.objects.filter(key=OFF + 'credit').delete()  # topped up, or the monthly credit is back
    elif left is not None and left < minimum:
        return 'low_balance'
    return ''


def record(reason):
    """Shared state after one Vercel answer: '' (a good answer), or why it went on to NVIDIA."""
    now = timezone.now()
    if not reason:
        RateBucket.objects.filter(key=STRIKES).delete()
    elif reason == 'no_credit':
        pause('credit')
        # The money just ran out: read the balance again in 10 minutes, not a reading from before.
        RateBucket.objects.update_or_create(key=BALANCE, defaults={'count': 0, 'expires_at': now + READ_EVERY})
    elif reason in ('unauthorized', 'forbidden'):
        pause('auth')
    elif reason in BUSY_REASONS:
        with transaction.atomic():
            row, _ = RateBucket.objects.select_for_update().get_or_create(key=STRIKES, defaults={'expires_at': now})
            row.count = row.count + 1 if row.expires_at > now else 1
            row.expires_at = now + READ_EVERY  # a run lapses 10 minutes after its last strike
            if row.count < STRIKE_LIMIT:
                row.save()
                return
            row.delete()
        pause('busy')


def pause(name):
    RateBucket.objects.update_or_create(key=OFF + name, defaults={'count': 1, 'expires_at': timezone.now() + PAUSES[name]})


def paused():
    """{name: until} of the pauses now in force, for the check command."""
    rows = RateBucket.objects.filter(key__startswith=OFF, expires_at__gt=timezone.now())
    return {row.key[len(OFF):]: row.expires_at for row in rows}


def balance():
    """Dollars left (to the cent), read at most every 10 minutes; None when it cannot be read."""
    now = timezone.now()
    rows = {row.key: row for row in RateBucket.objects.filter(key__in=(BALANCE, UNREAD), expires_at__gt=now)}
    if BALANCE in rows:
        return Decimal(rows[BALANCE].count) / 100
    if UNREAD in rows:
        return None
    left = read_balance()
    cents = None if left is None else max(0, int(left * 100))
    RateBucket.objects.update_or_create(key=UNREAD if cents is None else BALANCE,
                                        defaults={'count': cents or 0, 'expires_at': now + READ_EVERY})
    return None if cents is None else Decimal(cents) / 100


def read_balance():
    """The balance GET /v1/credits reports ({"balance": "95.50", "total_used": "4.50"}), or None."""
    value = credit_report()
    return value['balance'] if value else None


def credit_report():
    """{'balance', 'total_used'} in dollars, or None when Vercel does not say."""
    try:
        response = credits()
        if response.status_code != 200:
            return None
        data = response.json()
        report = {key: Decimal(str(data[key])) for key in ('balance', 'total_used') if key in data}
    except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError, AttributeError, InvalidOperation):
        return None
    if 'balance' not in report or not all(value.is_finite() for value in report.values()):
        return None
    return report


def credits(seconds=CREDITS_SECONDS):
    """The raw GET /v1/credits response, with one deadline for the whole exchange."""
    async def request():
        async with asyncio.timeout(seconds):
            async with httpx.AsyncClient() as transport:
                return await transport.get(credits_url(), headers=headers(), timeout=seconds)
    return asyncio.run(request())


def allowance():
    """One place in Vercel's own short window; False when it is full (the request goes to NVIDIA)."""
    try:
        limit('ai-gateway-minute:site', settings.AI_GATEWAY_RATE_LIMIT_PER_MINUTE, 60)
    except APIError:
        return False
    return True


# ---------- What an answer says about itself ----------

def metadata(data):
    """provider_metadata.gateway of an answer (routing, cost), at the top or on the message; {} when absent."""
    holders = [data]
    try:
        holders.append(data['choices'][0]['message'])
    except (KeyError, IndexError, TypeError):
        pass
    for holder in holders:
        meta = holder.get('provider_metadata') or holder.get('providerMetadata') if isinstance(holder, dict) else None
        if isinstance(meta, dict) and isinstance(meta.get('gateway'), dict):
            return meta['gateway']
    return {}


def served(response):
    """{'served_by', 'cost', 'generation'} of a Vercel answer, for the AI log: the provider Vercel picked,
    the dollars it charged and the generation id (GET /v1/generation)."""
    try:
        data = response.json()
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    gateway = metadata(data)
    routing = gateway.get('routing') if isinstance(gateway.get('routing'), dict) else {}
    usage = data.get('usage') if isinstance(data.get('usage'), dict) else {}
    generation = data.get('id') if str(data.get('id') or '').startswith('gen_') else gateway.get('generationId')
    found = {'served_by': routing.get('finalProvider') or routing.get('resolvedProvider'),
             'cost': dollars(gateway['cost'] if 'cost' in gateway else usage.get('cost')), 'generation': generation}
    return {key: value for key, value in found.items() if value not in (None, '')}


def dollars(value):
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return None
    return round(amount, 8) if math.isfinite(amount) else None


def error_detail(response):
    """Vercel's error type and message for the log, with anything that looks like a key masked."""
    try:
        error = response.json().get('error')
    except (ValueError, AttributeError):
        return ''
    text = ' '.join(str(error.get(key) or '') for key in ('type', 'message')) if isinstance(error, dict) else str(error or '')
    return SECRET.sub('[gizli]', text.strip())[:200]
