"""What a coach reply rests on, kept with the reply so the chat can link each fact to its
screen: the records the coach read with its tools, the records it changed, and the numbers it
quoted from the context sent with the request (matched by checks.coach_record).

A source is a small dict: {'kind': 'day', 'date': 'YYYY-MM-DD'}, {'kind': 'history', 'start', 'end'},
{'kind': 'measurements'}, {'kind': 'goals'}, {'kind': 'profile'}, {'kind': 'notes'}, {'kind': 'tasks'},
{'kind': 'chat', 'date'}, {'kind': 'search', 'query'}, {'kind': 'attachment', 'id', 'name'} or
{'kind': 'food', 'query', 'foods': [values per 100 g]}. The frontend names and links them.
"""
from datetime import timedelta
from django.utils import timezone

LIMIT = 8
IDENTITY = {'day': ('date',), 'history': ('start', 'end'), 'chat': ('date',), 'search': ('query',),
            'attachment': ('id',), 'food': ('query',)}
WRITES = {'manage_goal': 'goals', 'set_eating_pattern': 'goals', 'add_measurement': 'measurements', 'set_goal': 'goals', 'set_daily_targets': 'goals', 'update_profile': 'profile',
          'remember': 'notes', 'forget': 'notes', 'create_task': 'tasks', 'cancel_task': 'tasks'}
FOOD_KEYS = ('name', 'per', 'kcal', 'protein_g', 'karbonhidrat_g', 'yag_g', 'lif_g')


def identity(source):
    return (source['kind'], *(source.get(key) for key in IDENTITY.get(source['kind'], ())))


def add(sources, source):
    """Adds a source once; the first LIMIT are kept."""
    if source and len(sources) < LIMIT and identity(source) not in {identity(s) for s in sources}:
        sources.append(source)


def from_read(name, result):
    """The source of one successful reading tool call, from what it returned."""
    if name in ('get_goals', 'recommend_goal'):
        return {'kind': 'goals'}
    if name == 'get_day':
        return {'kind': 'day', 'date': result['date']}
    if name == 'get_history':
        return {'kind': 'history', 'start': result['start'], 'end': result['end']}
    if name == 'find_food' and result.get('foods'):
        return {'kind': 'food', 'query': result.get('query', ''),
                'foods': [{key: food[key] for key in FOOD_KEYS if key in food} for food in result['foods'][:3]]}
    if name == 'get_chat' and result.get('messages'):
        return {'kind': 'chat', 'date': result['date']}
    if name == 'search_chat' and result.get('matches'):
        return {'kind': 'search', 'query': result['query']}
    if name == 'read_attachment' and result.get('attachment_id'):
        return {'kind': 'attachment', 'id': result['attachment_id'], 'name': result.get('name', '')}
    if name == 'list_tasks':
        return {'kind': 'tasks'}
    return None


def from_write(name, result):
    """Where a change the coach made can be seen."""
    if name in ('log_meal', 'delete_meal', 'log_water') and result.get('date'):
        return {'kind': 'day', 'date': result['date']}
    kind = WRITES.get(name)
    return {'kind': kind} if kind else None


def from_record(record, context):
    """The context records behind the numbers the reply quoted: claim checks name the fact."""
    today = (context or {}).get('today') or str(timezone.localdate())
    days = ((context or {}).get('last_14_days') or {}).get('days') or []
    sources = []
    for check in (record or {}).get('checks') or []:
        key = check.get('key', '')
        if not key.startswith('claim:'):
            continue
        fact = key[len('claim:'):]
        if fact.startswith(('today_', 'remaining_')):
            add(sources, {'kind': 'day', 'date': today})
        elif fact.startswith('average_'):
            start = days[0]['date'] if days else str(timezone.localdate() - timedelta(days=13))
            add(sources, {'kind': 'history', 'start': start, 'end': days[-1]['date'] if days else today})
        elif fact.startswith('goal_') or fact == 'target_weight':
            add(sources, {'kind': 'goals'})
        elif fact == 'weight':
            add(sources, {'kind': 'measurements'})
    return sources


def merged(*groups):
    result = []
    for group in groups:
        for source in group or []:
            add(result, source)
    return result
