"""Fence delayed coach writes against a cleared notebook or conversation."""
from contextlib import contextmanager
from contextvars import ContextVar
from django.db import transaction
from ..models import Profile
from ..services import APIError

_revision = ContextVar('coach_turn_revision', default=None)


@contextmanager
def turn_revision(user, revision):
    token = _revision.set((user.pk, revision))
    try:
        yield
    finally:
        _revision.reset(token)


@contextmanager
def guarded_write(user):
    expected = _revision.get()
    with transaction.atomic():
        # Reset takes this same row lock. Either the write precedes the reset
        # and gets erased, or it follows the reset and is refused.
        profile = Profile.objects.select_for_update().filter(user=user).first()
        if expected is not None and (not profile or expected != (user.pk, profile.chat_revision)):
            raise APIError('Veriler veya sohbet bu sırada temizlendi. İşlem iptal edildi.', 409, 'chat_changed')
        yield
