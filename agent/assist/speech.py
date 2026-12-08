"""Private, bounded Turkish dictation. Audio is never saved to the notebook."""
import base64
import re

import httpx
from django.conf import settings

from ..services import APIError, ai_request, limit
from ..views import endpoint
from .budget import job_budget, remaining
from .client import provider_post

GROQ_URL = 'https://api.groq.com/openai/v1/audio/transcriptions'
CF_URL = 'https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/@cf/openai/whisper-large-v3-turbo'
CONTEXT = 'Türkçe beslenme günlüğü. Yumurta, yoğurt, bulgur, mercimek, gram, porsiyon, kalori.'


def providers():
    available = []
    if settings.GROQ_API_KEY:
        available.append('groq')
    if settings.CLOUDFLARE_API_TOKEN and re.fullmatch(r'[a-fA-F0-9]{32}', settings.CLOUDFLARE_ACCOUNT_ID):
        available.append('cloudflare')
    return available


def audio_data(upload):
    maximum = settings.VOICE_MAX_AUDIO_BYTES
    if not upload or not upload.size:
        raise APIError('Ses kaydı boş. Tekrar konuşmayı dene.', 400, 'voice_empty')
    if upload.size > maximum:
        raise APIError('Ses kaydı çok büyük. Daha kısa bir kayıtla tekrar dene.', 413, 'voice_too_large')
    data = upload.read(maximum + 1)
    if len(data) > maximum:
        raise APIError('Ses kaydı çok büyük. Daha kısa bir kayıtla tekrar dene.', 413, 'voice_too_large')
    # Use the container signature, not a user-controlled filename or MIME type.
    if data.startswith(b'\x1aE\xdf\xa3'):
        extension, mime = 'webm', 'audio/webm'
    elif len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WAVE':
        extension, mime = 'wav', 'audio/wav'
    elif data.startswith(b'OggS'):
        extension, mime = 'ogg', 'audio/ogg'
    elif len(data) >= 12 and data[4:8] == b'ftyp':
        extension, mime = 'mp4', 'audio/mp4'
    elif data.startswith(b'fLaC'):
        extension, mime = 'flac', 'audio/flac'
    elif data.startswith(b'ID3') or (len(data) > 2 and data[0] == 0xff and data[1] & 0xe0 == 0xe0):
        extension, mime = 'mp3', 'audio/mpeg'
    else:
        raise APIError('Ses biçimi okunamadı. Mikrofonla yeni bir kayıt oluştur.', 415, 'voice_format')
    return data, extension, mime


class ProviderFailure(Exception):
    """Do not expose provider bodies, request headers, or credentials to the client."""


def provider_text(provider, data, extension, mime):
    if provider == 'groq':
        url = GROQ_URL
        token = settings.GROQ_API_KEY
        payload = {'data': {'model': settings.GROQ_SPEECH_MODEL, 'language': 'tr',
                            'response_format': 'verbose_json', 'temperature': '0', 'prompt': CONTEXT},
                   'files': {'file': (f'dictation.{extension}', data, mime)}}
    else:
        url = CF_URL.format(account=settings.CLOUDFLARE_ACCOUNT_ID)
        token = settings.CLOUDFLARE_API_TOKEN
        payload = {'json': {'audio': base64.b64encode(data).decode('ascii'), 'language': 'tr',
                            'task': 'transcribe', 'vad_filter': True, 'initial_prompt': CONTEXT,
                            'condition_on_previous_text': False}}
    try:
        # Separate per-provider budgets leave time for the backup after a stalled primary.
        with job_budget(min(settings.VOICE_PROVIDER_TIMEOUT_SECONDS, remaining())):
            response = provider_post(url, headers={'Authorization': f'Bearer {token}', 'Accept': 'application/json'},
                                     timeout=httpx.Timeout(min(settings.VOICE_PROVIDER_TIMEOUT_SECONDS, remaining()), connect=5),
                                     **payload)
            remaining()
        if not response.is_success:
            raise ProviderFailure()
        body = response.json()
        if not isinstance(body, dict):
            raise ProviderFailure()
        if provider == 'cloudflare':
            if body.get('success') is not True:
                raise ProviderFailure()
            body = body.get('result')
            if not isinstance(body, dict):
                raise ProviderFailure()
        spoken = body.get('text')
        if not isinstance(spoken, str):
            raise ProviderFailure()
        segments = body.get('segments')
        if provider == 'groq' and isinstance(segments, list) and segments:
            # Whisper may emit words over silence. Discard only clearly non-speech segments.
            if all(isinstance(s, dict) and isinstance(s.get('no_speech_prob'), (float, int))
                   and s['no_speech_prob'] >= .8 for s in segments):
                spoken = ''
        return ' '.join(spoken.split())
    except (httpx.HTTPError, TimeoutError, ValueError, APIError) as exc:
        raise ProviderFailure() from exc


def transcribe(data, extension, mime):
    available = providers()
    if not available:
        raise APIError('Sesle yazma bağlantısı henüz kurulmadı.', 503, 'voice_unavailable')
    with job_budget(settings.VOICE_JOB_SECONDS):
        for provider in available:
            try:
                spoken = provider_text(provider, data, extension, mime)
            except ProviderFailure:
                continue
            if not spoken:
                raise APIError('Konuşma algılanmadı. Mikrofona biraz daha yakın konuşup tekrar dene.', 422, 'voice_no_speech')
            return {'text': spoken[:2000], 'provider': provider, 'truncated': len(spoken) > 2000}
    raise APIError('Ses şu anda yazıya çevrilemiyor. Biraz sonra tekrar dene.', 503, 'voice_retryable')


@endpoint(('GET', 'POST'), transactional=False)
def dictation(request):
    if request.method == 'GET':
        return {'ready': bool(providers()), 'providers': providers(),
                'max_bytes': settings.VOICE_MAX_AUDIO_BYTES, 'max_seconds': settings.VOICE_MAX_SECONDS}
    if not providers():
        raise APIError('Sesle yazma bağlantısı henüz kurulmadı.', 503, 'voice_unavailable')
    if len(request.FILES.getlist('audio')) != 1 or len(request.FILES) != 1:
        raise APIError('Tek bir ses kaydı gönder.', 400, 'voice_file')
    data, extension, mime = audio_data(request.FILES['audio'])
    # Speech has its own allowance; reaching a chat quota does not disable dictation.
    limit(f'voice-minute:{request.user.pk}', settings.VOICE_RATE_LIMIT_PER_MINUTE, 60)
    limit(f'voice-hour:{request.user.pk}', settings.VOICE_RATE_LIMIT_PER_HOUR, 3600)
    limit('voice-minute:site', settings.VOICE_SITE_RATE_LIMIT_PER_MINUTE, 60)
    with job_budget(settings.VOICE_JOB_SECONDS), ai_request(request.user):
        return transcribe(data, extension, mime)
