"""Every AI task with its prompt and output schema version.

Prompts and schemas live as files next to this module so a change is a reviewable
diff. To change one, add a new file with the next version and point the task at it;
old versions stay so stored drafts can be traced to the exact prompt that produced them.
"""
import hashlib
import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SYSTEM_PROMPT = 'system.v1'


@dataclass(frozen=True)
class Task:
    name: str
    prompt: str            # file in prompts/, without .md
    schema: str | None     # file in schemas/, without .json; None for free text
    kind: str              # 'chat' or 'vision': which NVIDIA model and URL to use
    max_tokens: int
    temperature: float = .1
    system: str = SYSTEM_PROMPT    # the shared rules; the coach's own, as it may change data

    soul: str | None = None

    @property
    def version(self):
        """Stored with every result, e.g. 'meal_text.v1+meal.v1+system.v1'."""
        parts = [part for part in (self.prompt, self.schema, self.system) if part]
        if self.soul:
            digest = hashlib.sha256(prompt(self.soul).encode('utf-8')).hexdigest()[:12]
            parts.append(f'{self.soul}.{digest}')
        return '+'.join(parts)


TASKS = {task.name: task for task in [
    Task('legacy_meal_text', 'legacy_meal.v1', 'legacy_meal.v1', 'chat', 3500),
    Task('legacy_profile', 'legacy_profile.v1', 'legacy_profile.v1', 'chat', 1500),
    Task('legacy_measurement_text', 'legacy_measurement.v1', 'legacy_measurement.v1', 'chat', 600),
    Task('legacy_measurement_photo', 'legacy_measurement.v1', 'legacy_measurement.v1', 'vision', 2000),
    Task('meal_photo', 'meal_photo.v16', 'meal_photo.v2', 'vision', 3500),
    Task('meal_text', 'meal_text.v6', 'meal_text.v3', 'chat', 5000),
    Task('goal_plan', 'goal_plan.v3', 'goal.v2', 'chat', 1200),
    Task('profile_fill', 'profile_fill.v4', 'profile_fill.v3', 'chat', 1500),
    Task('measurement_text', 'measurement.v3', 'measurement.v2', 'chat', 1000),
    Task('measurement_photo', 'measurement.v2', 'measurement.v2', 'vision', 2000),  # a thinking model needs room before the JSON
    Task('coach_chat', 'coach_chat.v6', None, 'chat', 900, .4, soul='soul'),
    # One round of the coach's tool loop (assist/agent.py): it reads and changes the user's data with tools.
    Task('coach_tools', 'coach_tools.v24', None, 'chat', 1200, .3, system='agent_system.v4', soul='soul'),
    Task('coach_memory', 'coach_memory.v3', 'coach_memory.v2', 'chat', 1800, .1),
    Task('coach_image', 'coach_image.v1', None, 'vision', 1800),
]}


@lru_cache(maxsize=None)
def prompt(name):
    return (ROOT / 'prompts' / f'{name}.md').read_text(encoding='utf-8').strip()


@lru_cache(maxsize=None)
def schema(name):
    return json.loads((ROOT / 'schemas' / f'{name}.json').read_text(encoding='utf-8'))


def wire_schema(name):
    """Provider strict schema, independent of local optional/default semantics."""
    def convert(node, optional=False):
        result = {k: v for k, v in node.items() if k not in ('$id', 'title')}
        types = result.get('type', [])
        types = [types] if isinstance(types, str) else list(types)
        if optional and 'null' not in types:
            types.append('null')
            if 'enum' in result:
                result['enum'] = [*result['enum'], None]
        if types:
            result['type'] = types[0] if len(types) == 1 else types
        if 'properties' in result:
            required = node.get('required', [])
            result['properties'] = {key: convert(value, key not in required)
                                    for key, value in node['properties'].items()}
            result['required'] = list(node['properties'])
            result['additionalProperties'] = False
        if 'items' in result:
            result['items'] = convert(node['items'])
        return result
    return convert(schema(name))
