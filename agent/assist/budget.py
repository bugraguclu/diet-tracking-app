"""One monotonic deadline shared by all provider, fallback and repair rounds."""
import contextvars
import time
from contextlib import contextmanager
from django.conf import settings
from ..services import APIError

_deadline = contextvars.ContextVar('ai_deadline', default=None)
_job = contextvars.ContextVar('ai_job', default=None)


def seconds():
    return max(1, float(getattr(settings, 'AI_JOB_SECONDS', 180)))


def remaining():
    end = _deadline.get()
    left = end - time.monotonic() if end is not None else seconds()
    if left <= 0:
        raise APIError('AI işlemi süre sınırına ulaştı. Yeniden dene veya elle gir.', 503, 'ai_deadline')
    return left


def job():
    """What the rounds of the current job know besides its deadline (which model answered each task, a
    gateway model that already failed), shared by nested budgets. Empty, and not kept, outside a job."""
    notes = _job.get()
    return notes if notes is not None else {}


@contextmanager
def job_budget(limit=None):
    parent = _deadline.get()
    end = time.monotonic() + (seconds() if limit is None else max(.001, float(limit)))
    if parent is not None and limit is None:
        remaining()
        yield
        return
    token = _deadline.set(min(parent, end) if parent is not None else end)
    shared = _job.get() if parent is not None else None
    notes = _job.set(shared if shared is not None else {})
    try:
        remaining()
        yield
    finally:
        _job.reset(notes)
        _deadline.reset(token)
