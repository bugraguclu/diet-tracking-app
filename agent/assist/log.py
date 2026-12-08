"""Every AI request with the model's raw answer and what the user got back, for review.

Kept per request: the user's text, the context the model was given, each provider round
(model, prompt version, raw answer, time), the tools the coach ran, the result the app
returned and its metrics (assist/metrics.py: rounds, waits, tokens, tool times). Photos are
not copied: a measurement photo is kept as its size and SHA-256, a meal photo as the id
of the photo the user already owns. Rows go with the account and after AI_LOG_DAYS
(default 90; 0 turns logging off). Only superusers see them, in Django admin and through
the `ai_report` command; no API returns them.
"""
import contextvars
import hashlib
import inspect
import json
import logging
import time
from functools import wraps

_calls = contextvars.ContextVar('ai_log_calls', default=None)
logger = logging.getLogger(__name__)


def days():
    from .client import setting
    try:
        return max(0, int(setting('AI_LOG_DAYS', 90)))
    except (TypeError, ValueError):
        return 90


def note(task, call):
    """Called by the client for every provider round of the current request."""
    calls = _calls.get()
    if calls is not None:
        calls['rounds'].append({'task': task.name, 'model': call.get('model'), 'prompt_version': task.version, **call})


def note_tool(event):
    """Called for every tool the coach runs in the current request (assist/tools.execute)."""
    calls = _calls.get()
    if calls is not None:
        calls.setdefault('tools', []).append(event)


def flag(key, value=True):
    """Marks something about the current request for its metrics (a shortcut, a rewritten reply)."""
    calls = _calls.get()
    if calls is not None:
        calls.setdefault('flags', {})[key] = value


def note_context(context):
    calls = _calls.get()
    if calls is not None and context is not None:
        if calls.get('input_context') is None:
            calls['input_context'] = plain(context)
        calls['context'] = plain(context)


def plain(value):
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def image_info(data):
    return {'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()} if data else None


def save(user, feature, text, image, state, started, result=None, error=None):
    if not (state['rounds'] or state.get('tools')) or not getattr(user, 'pk', None):
        return  # stopped before the model was asked or a tool ran, or a check run without a user
    from ..models import AiLog
    from .metrics import summary
    try:
        row = AiLog.objects.create(
            user=user, feature=feature,
            status='error' if error else 'ok', error_code=getattr(error, 'code', '') or ('exception' if error else ''),
            error=(getattr(error, 'message', '') or (type(error).__name__ if error else ''))[:300],
            input_text=text or '', image=image, context=plain(state.get('context')), input_context=plain(state.get('input_context')), calls=plain(state['rounds']),
            result=plain(result), duration_ms=round((time.monotonic() - started) * 1000),
            metrics=plain(summary(feature, state, result, error)))
        return str(row.pk)
    except Exception:
        # The log must never cost the user their result.
        logger.exception('AI log could not be saved')


def recorded(feature):
    """Logs one call of an AI task. The task's `user`, `message`/`description` and
    `image`/`photo` arguments are what is recorded; `measurement` picks its feature by input."""
    def decorate(fn):
        signature = inspect.signature(fn)

        if inspect.isgeneratorfunction(fn):
            @wraps(fn)
            def streamed(*args, **kwargs):
                if not days():
                    return (yield from fn(*args, **kwargs))
                bound = inspect.signature(fn).bind_partial(*args, **kwargs)
                given = bound.arguments
                name = feature or fn.__name__
                text = given.get('message', '') or ''
                image = bool(given.get('image') or given.get('images') or given.get('attachments'))
                state = {'rounds': [], 'context': None, 'input_context': None, 'tools': [], 'flags': {}}
                token = _calls.set(state)
                started = time.monotonic()
                try:
                    result = yield from fn(*args, **kwargs)
                except Exception as error:
                    save(given.get('user'), name, text, image, state, started, error=error)
                    raise
                finally:
                    _calls.reset(token)
                log_id = save(given.get('user'), name, text, image, state, started, result=result)
                if log_id and isinstance(result, dict):
                    result['ai_log_id'] = log_id
                return result
            return streamed

        @wraps(fn)
        def inner(*args, **kwargs):
            if not days():
                return fn(*args, **kwargs)
            given = signature.bind(*args, **kwargs).arguments
            name = feature(given) if callable(feature) else feature
            text = given.get('message') or given.get('description') or ''
            photo = given.get('photo')
            image = {'photo': str(photo.pk)} if photo is not None else image_info(given.get('image'))
            if given.get('images'):
                fingerprints = [image_info(data) for data in given['images']]
                image = fingerprints[0] if len(fingerprints) == 1 else {'images': fingerprints}
            if photo is not None:
                photos = photo.analysis_photos()
                if len(photos) > 1:
                    image['photos'] = [str(item.pk) for item in photos]
            state = {'rounds': [], 'context': None, 'input_context': None, 'tools': [], 'flags': {}}
            token = _calls.set(state)
            started = time.monotonic()
            try:
                result = fn(*args, **kwargs)
            except Exception as error:
                save(given.get('user'), name, text, image, state, started, error=error)
                raise
            finally:
                _calls.reset(token)
            log_id = save(given.get('user'), name, text, image, state, started, result=result)
            if log_id and isinstance(result, dict):
                result['ai_log_id'] = log_id
            return result
        return inner
    return decorate


def finalize(user, log_id, result):
    """Record a caller's final preview (e.g. goals/plan's merged form context)."""
    if not log_id:
        return
    from ..models import AiLog
    try:
        AiLog.objects.filter(user=user, pk=log_id, status='ok').update(result=plain(result))
    except Exception:
        logger.exception('AI final preview could not be logged')
