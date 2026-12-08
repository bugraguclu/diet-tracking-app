"""Assistant access to personal objectives and their linked diet plans."""
import re
from django.db import transaction
from ..goal_tracking import BODY_FIELDS, data_for

# Match requests (including polite questions), not negations or questions about an action.
DELETE_REQUEST = re.compile(
    r'\b(?:sil(?:er|ebilir|meni|mesini|in|iniz|elim)?|kaldir(?:ir|abilir|mani|masini|in|iniz|alim)?|'
    r'cikar(?:ir|abilir|mani|masini|in|iniz|alim)?)\b|\biptal (?:et|eder|edebilir)\b|'
    r'\b(?:silmek|kaldirmak|cikarmak) istiyorum\b')
PLAN_REQUEST = re.compile(
    r'\b(?:uygula(?:r|yabilir|mani|masini|yin|yiniz|yalim|sana)?|basla(?:r|yabilir|mani|masini|yin|yalim)?|'
    r'gec(?:er|ebilir|meni|mesini|in|elim)?|kullan(?:ir|abilir|mani|masini|in|alim)?)\b|'
    r'\baktif (?:et|eder|edebilir)\b|\b(?:uygulamak|baslamak|gecmek|kullanmak) istiyorum\b')
NO_REQUEST = re.compile(r'\b(?:istemiyorum|istemedim|istemem|vazgectim|ne|neler|kac|hangi|neden|nicin|nasil|mi|mu|miyim|muyum|miyiz|muyuz)\b')


def supplied(values):
    """The schema fills omitted optional fields with None; those are not edits."""
    return {key: supplied(value) if isinstance(value, dict) else value
            for key, value in values.items() if value is not None}


def specs(tool, date):
    return [
        tool('recommend_goal', 'Profile göre uygulamanın önerdiği en uygun hedefi okur: yön, hedef kilo, haftalık hız, tarih, '
             'protein, günlük kalori/makrolar ve dayanakları (VKİ, sağlıklı aralık). Kayıt yapmaz.', {}),
        tool('get_goals', 'Kullanıcının kişisel amaçlarını (ör. yaza kadar karın kası yapmak), her hedefin kendi başlangıç tarihini/ölçümlerini, günlük hedeflerini ve gerçek ilerlemesini okur. Günlük protein ve su kişisel hedef değildir; planın parçalarıdır.', {}),
        tool('manage_goal', 'Kişisel hedef ekler/düzenler/siler, görüntülenecek hedefi seçer veya kayıtlı günlük hedeflerini uygular. Silmeden önce get_goals ile kimliğini oku; yalnız açık silme isteğinde delete kullan. select sadece görünümü değiştirir; apply_plan yalnız açık uygulama isteğinde günlük hedefleri değiştirir. Planı düzenlemek onu uygulamaz. Plan hesaplamak için set_goal kullan.', {
            'action': {'type': 'string', 'enum': ['create', 'update', 'delete', 'select', 'apply_plan']},
            'goal_id': {'type': 'string'}, 'title': {'type': 'string'}, 'started_on': date,
            'deadline': date, 'clear_deadline': {'type': 'boolean'},
            'metric': {'type': 'string', 'enum': ['weight', 'waist', 'body_fat', 'none']},
            'target_value': {'type': 'number'}, 'clear_target': {'type': 'boolean'},
            'baseline': {'type': 'object', 'properties': {key: {'type': 'number'} for key in BODY_FIELDS}, 'additionalProperties': False},
            'notes': {'type': 'string'}, 'clear_notes': {'type': 'boolean'}, 'completed': {'type': 'boolean'},
            'plan': {'type': 'object', 'properties': {
                'goal': {'type': 'string', 'enum': ['lose', 'gain', 'maintain']},
                'target_weight': {'type': 'number'}, 'goal_pace': {'type': 'number'},
                'protein_per_kg': {'type': 'number'},
                'water_target': {'type': 'integer'}, 'weekly_activity_days': {'type': 'integer'},
                'daily_targets': {'type': 'object', 'properties': {key: {'type': 'number'} for key in ('calories', 'protein', 'carbs', 'fat', 'fiber')}, 'additionalProperties': False},
            }, 'additionalProperties': False},
        }, ['action']),
    ]


def get_goals(user, params, turn):
    result = data_for(user)
    turn.read_goal_ids = {goal['id'] for goal in result['goals']}
    return result, None


def recommend_goal(user, params, turn):
    from ..body_evidence import effective_weight
    from ..goal_recommend import recommend
    from ..models import Profile
    from ..services import APIError, day
    from .tools import long_date, nutrients
    profile = Profile.objects.get(user=user)
    try:
        rec = recommend(user, profile, effective_weight(profile, user=user)['value'])
    except APIError as error:
        return {'available': False, 'reason': error.message}, None
    plan = rec['plan']
    return {
        'available': True, 'title': rec['title'], 'goal': rec['goal'], 'current_weight': rec['weight'],
        'target_weight': rec['target_weight'], 'weekly_pace_kg': rec['pace'], 'weeks': rec['weeks'],
        'deadline': rec['deadline'], 'deadline_text': rec['deadline'] and long_date(day(rec['deadline'])),
        'protein_per_kg': rec['protein_per_kg'],
        'bmi': rec['bmi'], 'healthy_weight_range_kg': rec['healthy_range'], 'reasons': rec['reasons'],
        'daily_targets': nutrients(plan['goals']) if plan['goals'] else None,
    }, None


@transaction.atomic
def manage_goal(user, params, turn):
    from .. import views
    from ..food_catalog import normalized
    from .tools import QUESTION, Refused, change, changed_since, last_change, not_said
    from .actions import call
    latest = normalized(turn.latest)
    action = params['action']
    if (action not in ('delete', 'apply_plan') and QUESTION.search(latest)
            and not re.search(r'\b(ekle|yap|ayarla|guncelle|degistir|sec|goster)\w*', latest)):
        raise Refused('Bu bir hedef sorusu; değiştirmeden yanıtla.')
    if action == 'delete':
        if not DELETE_REQUEST.search(latest) or NO_REQUEST.search(latest):
            raise Refused('Kullanıcı hedefi kaldırmanı açıkça istemedi.')
        if params.get('goal_id') not in turn.read_goal_ids:
            raise Refused('Silmeden önce get_goals ile kullanıcının hedef kimliğini oku.')
    if action == 'apply_plan' and (not PLAN_REQUEST.search(latest) or NO_REQUEST.search(latest)):
        raise Refused('Bir hedefi görüntülemek günlük hedeflerini değiştirmez. Planı uygulama isteğini açıkça al.')
    views.user_lock(user)
    existing = next((g for g in data_for(user)['goals'] if g['id'] == params.get('goal_id')), None)
    if action != 'create' and existing is None:
        raise Refused('Hedef bulunamadı; get_goals ile kullanıcının hedef kimliğini oku.')
    values = supplied({k: v for k, v in params.items() if k not in ('action', 'goal_id', 'clear_deadline', 'clear_notes', 'clear_target')})
    if params.get('clear_deadline'):
        values['deadline'] = None
    if params.get('clear_notes'):
        values['notes'] = ''
    if values.get('metric') == 'none' or params.get('clear_target'):
        values['metric'] = values['target_value'] = None
    numeric = [('Hedef ölçüm', values['target_value'])] if values.get('target_value') is not None else []
    numeric.extend(('Başlangıç ölçümü', v) for v in (values.get('baseline') or {}).values())
    plan = values.get('plan') or {}
    numeric.extend((key, v) for key, v in plan.items() if isinstance(v, (int, float)))
    numeric.extend((key, v) for key, v in (plan.get('daily_targets') or {}).items())
    for label, value in numeric:
        if not turn.stated(value, (1, 1000), accepted=True):
            raise Refused(not_said(label, value))
    if 0 < (plan.get('daily_targets') or {}).get('calories', 0) < 1200:
        raise Refused('Günlük 1200 kcal altında hedef kaydedilmez.')
    if action == 'create':
        method, payload = 'POST', {'goal': values}
    elif action == 'update':
        method, payload = 'PUT', {'id': existing['id'], 'changes': values}
    elif action == 'select':
        method, payload = 'PUT', {'selected_goal_id': existing['id']}
    elif action == 'apply_plan':
        if 0 < ((existing.get('plan') or {}).get('daily_targets') or {}).get('calories', 0) < 1200:
            raise Refused('Günlük 1200 kcal altında hedef uygulanmaz.')
        method, payload = 'PUT', {'id': existing['id'], 'apply_plan': True}
    else:
        method, payload = 'DELETE', {'id': existing['id']}
    title = {'create': 'Hedef eklendi', 'update': 'Hedef güncellendi', 'delete': 'Hedef kaldırıldı', 'select': 'Hedef seçildi', 'apply_plan': 'Günlük hedefler uygulandı'}[action]
    mark = last_change(user)
    result = call(user, views.tracked_goals, method, payload)
    return result, change('manage_goal', title, [values.get('title') or (existing or {}).get('title', '')], payload, {'changes': changed_since(user, mark)})
