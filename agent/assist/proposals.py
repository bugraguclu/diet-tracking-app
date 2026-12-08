"""Drafts produced by coach tools; profile/targets are written only on card approval."""
import copy
from django.utils import timezone
from ..models import AssistantAction, Profile
from ..services import APIError, goal_for


def baseline(user, profile=None):
    from ..views import profile_data
    p = profile or Profile.objects.get(user=user)
    return {'profile': profile_data(p), 'goals': goal_for(user, timezone.localdate()),
            'revision': p.chat_revision, 'session_start': p.chat_started_at.isoformat() if p.chat_started_at else None,
            'date': str(timezone.localdate())}


def validate(user, payload):
    if payload.get('_superseded') or payload.get('_base') != baseline(user):
        raise APIError('Profilin, hedeflerin veya sohbetin değişti. Koçundan güncel bir öneri iste.', 409, 'draft_changed')
    if payload.get('_incomplete'):
        raise APIError('Hedef için eksik bilgileri koçla tamamla.', 409, 'draft_incomplete')


def pending(user, kinds):
    from .tasks import session_start
    from .actions import EXPIRES
    p = Profile.objects.get(user=user)
    latest = AssistantAction.objects.filter(user=user, kind__in=kinds, status='proposed',
        created_at__gte=max(session_start(p), timezone.now()-EXPIRES)).order_by('-created_at').first()
    if latest and latest.payload.get('_base') == baseline(user, p) and not latest.payload.get('_superseded'):
        return latest.payload
    return {}


def pending_profile(user):
    return dict(pending(user, ['update_profile','set_goal']).get('profile') or {})


def pending_goal(user):
    return dict(pending(user, ['set_goal']).get('_draft_goal') or {})


def merge_goal(previous, fresh):
    goal = dict(previous)
    if fresh.get('goal') and fresh.get('goal') != goal.get('goal'):
        for key in ('target_weight','change_kg','weeks','deadline','weekly_pace_kg'):
            goal.pop(key,None)
    if fresh.get('target_weight') is not None:
        goal.pop('change_kg',None)
    if fresh.get('change_kg') is not None:
        goal.pop('target_weight',None)
    if fresh.get('weekly_pace_kg') is not None:
        goal.pop('weeks',None);goal.pop('deadline',None)
    elif fresh.get('weeks') is not None or fresh.get('deadline'):
        goal.pop('weekly_pace_kg',None)
    goal.update(fresh)
    return goal


def profile_for(user, patch):
    p = copy.copy(Profile.objects.get(user=user))
    for key, value in patch.items():
        setattr(p, key, value)
    return p


def card(user, kind, title, lines, payload, result, *, incomplete=False, questions=()):
    payload = {**payload, '_base': baseline(user), '_incomplete': incomplete}
    result = {**result, 'saved': False, 'requires_approval': True,
              'message': 'Taslak hazır; yalnız karttaki onay düğmesiyle kaydedilir.'}
    return result, {'kind': kind, 'status': 'proposed', 'card': {'title': title, 'lines': lines,
                    'incomplete': incomplete, 'questions': list(questions),
                    'button': None if incomplete else 'Profili kaydet' if kind == 'update_profile' else 'Hedefleri kaydet'},
                    'payload': payload, 'result': result}
