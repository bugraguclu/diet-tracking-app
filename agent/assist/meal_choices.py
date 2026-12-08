"""Recognizable generic dishes keep usable portions and selectable recipes."""
from ..food_catalog import UNIT_LABELS, catalog, food_item, public_food, unit_grams
from ..quick_entry import VARIANTS, parse_reference_description
from ..services import APIError, food_values


def reference_choices(message, user):
    try:
        draft = parse_reference_description(message, user)
    except APIError:
        return None
    for row in draft['items']:
        keys = VARIANTS.get(row['query'], ())
        if row['status'] != 'matched' or not keys or row['catalog']['source'] == 'user':
            continue
        generic = row['query']
        original = row['food']
        options = []
        for key in keys:
            candidate = catalog()[key]
            unit = original.get('unit', 'g')
            quantity = original.get('quantity', original['grams'])
            per_unit = unit_grams(candidate, unit)
            # Physical amounts stay fixed; counted servings use each recipe's portion.
            if per_unit is None:
                unit, quantity, per_unit = 'g', original['grams'], 1
            item = food_item(candidate, quantity * per_unit, quantity, unit)
            try:
                food_values(item)
            except APIError:
                continue
            options.append({
                'status': 'matched', 'text': row['text'], 'query': candidate['name'], 'match': 'database',
                'food': item, 'catalog': public_food(candidate),
            })
        if not options:
            continue
        row.update(options[0])
        row['alternatives'] = options[1:]
        row['choice_query'] = generic
        row['choice_label'] = row['text']
        if row.get('amount_assumed'):
            unit = original.get('unit', 'g')
            quantity = original.get('quantity', original['grams'])
            row['assumption'] = f'Miktar belirtilmediği için {quantity:g} {UNIT_LABELS[unit]} varsayıldı.'
    return draft


def merge_reference_choices(items, reference):
    """Use the user's generic wording even if the model chose a specific recipe."""
    from .verify import food_words, shared
    if not reference:
        return items
    result = list(items)
    used = set()
    for row in reference['items']:
        if not row.get('alternatives'):
            continue
        generic = row['choice_query']
        words = food_words(generic)
        for index, existing in enumerate(result):
            # "Bulgur pilavı" is the user's "pilav" even when the database could not check it.
            names = (food_words(existing.get('query')), food_words(existing['food']['name']))
            candidate_key = (existing['food'].get('ai_check', {}).get('candidate') or {}).get('key')
            existing_key = existing['food'].get('food_key') or candidate_key
            if index not in used and (existing_key in VARIANTS[generic] or any(shared(words, name) == len(words) for name in names)):
                result[index] = row
                used.add(index)
                break
        else:
            result.append(row)
    return result
