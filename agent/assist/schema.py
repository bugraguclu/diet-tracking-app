"""A small JSON Schema subset checker for model output.

Models drift from a schema in predictable ways: numbers as strings with a decimal
comma, extra keys, missing optional keys. Those are repaired here; anything else is
reported so the caller can ask the model once more or give up.
"""
import math

TYPES = {'object': dict, 'array': list, 'string': str, 'boolean': bool}


class SchemaError(ValueError):
    def __init__(self, errors):
        super().__init__('; '.join(errors[:8]))
        self.errors = errors


def _number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        cleaned = value.strip().replace(',', '.').rstrip('%').strip()
        try:
            parsed = float(cleaned)
        except ValueError:
            return None
        return parsed if math.isfinite(parsed) else None
    return None


def _conform(value, schema, path, errors):
    allowed = schema.get('type')
    allowed = [allowed] if isinstance(allowed, str) else list(allowed or [])
    if value is None:
        if ('null' in allowed or not allowed) and ('enum' not in schema or None in schema['enum']):
            return None
        errors.append(f'{path}: boş olamaz')
        return None
    if 'number' in allowed or 'integer' in allowed:
        if not isinstance(value, (dict, list)):
            parsed = _number(value)
            if parsed is not None:
                if 'integer' in allowed and 'number' not in allowed:
                    if parsed != int(parsed):
                        errors.append(f'{path}: tam sayı olmalı')
                        return None
                    parsed = int(parsed)
                if 'minimum' in schema and parsed < schema['minimum'] or 'maximum' in schema and parsed > schema['maximum']:
                    errors.append(f'{path}: {schema.get("minimum")}–{schema.get("maximum")} aralığında olmalı')
                    return None
                return parsed
    if 'string' in allowed and isinstance(value, str):
        if 'enum' in schema and value not in schema['enum']:
            errors.append(f'{path}: izin verilmeyen değer {value!r}')
            return None
        if len(value) > schema.get('maxLength', 10000):
            value = value[:schema['maxLength']].rstrip()
        return value
    if 'boolean' in allowed and isinstance(value, bool):
        return value
    if 'array' in allowed and isinstance(value, list):
        if len(value) > schema.get('maxItems', 1000):
            errors.append(f'{path}: en fazla {schema["maxItems"]} öğe')
            return None
        items = schema.get('items', {})
        return [_conform(item, items, f'{path}[{index}]', errors) for index, item in enumerate(value)]
    if 'object' in allowed and isinstance(value, dict):
        props = schema.get('properties', {})
        result = {}
        for key, sub in props.items():
            if key in value and not (value[key] is None and key not in schema.get('required', []) and 'null' not in _types(sub)):
                result[key] = _conform(value[key], sub, f'{path}.{key}', errors)
            elif key in schema.get('required', []):
                errors.append(f'{path}.{key}: eksik')
            else:
                result[key] = None if 'null' in _types(sub) else [] if 'array' in _types(sub) else None
        if schema.get('additionalProperties', True) is not False:
            result.update({k: v for k, v in value.items() if k not in props})
        return result
    if 'enum' in schema and value in schema['enum']:
        return value
    errors.append(f'{path}: beklenen tür {"/".join(allowed)}')
    return None


def _types(schema):
    allowed = schema.get('type')
    return [allowed] if isinstance(allowed, str) else list(allowed or [])


def conform(value, schema):
    """The value cleaned to the schema, or SchemaError listing what is wrong."""
    errors = []
    result = _conform(value, schema, '$', errors)
    if errors:
        raise SchemaError(errors)
    return result
