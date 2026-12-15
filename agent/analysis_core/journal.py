"""Join real ToolMessages to their recorded model calls by tool call id."""

import json
from typing import get_args

from pydantic import ValidationError

from sandbox_runtime.params import ColumnsParams, FilterParams, GroupParams, IqrParams, Params, TrendParams

from .results import BusinessError, Operation

SKILL_NAME = 'dataagent-analysis'
SKILL_PATH = f'/mnt/skills/public/{SKILL_NAME}/SKILL.md'
SKILL_READER = 'read_dataagent_skill'
PUBLISH_TOOL = 'present_files'
CSV_TOOLS = {f'csv_{operation}': operation for operation in get_args(Operation)}
MAX_TOOLS = 10
MAX_MODEL_CALLS = 12
MAX_MODEL_CONTEXT_BYTES = 128 * 1024
PARAMETERS = {'schema': Params, 'describe': ColumnsParams, 'iqr': IqrParams,
              'filter': FilterParams, 'group': GroupParams, 'trend': TrendParams}


def decode(raw):
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def as_dicts(messages):
    return [message if isinstance(message, dict) else message.model_dump() for message in messages]


def normalized_arguments(operation, arguments):
    return PARAMETERS[operation].model_validate(arguments).model_dump(mode='json')


def tool_attempts(messages):
    return sum(len(message.get('tool_calls', ())) for message in messages if message.get('type') == 'ai')


def skill_loaded(messages):
    for message in messages:
        entry = message.get('additional_kwargs', {}).get('skill_context_entry')
        if message.get('type') == 'tool' and message.get('name') == SKILL_READER and isinstance(entry, dict):
            if entry.get('path') == SKILL_PATH:
                return True
    return False


def resolve_evidence(messages, refs):
    if not skill_loaded(messages):
        raise BusinessError('skill_required')
    calls, results = {}, {}
    for message in messages:
        if message.get('type') == 'ai':
            for call in message.get('tool_calls', ()):
                ref = call['id']
                if ref in calls:
                    raise BusinessError('duplicate_call_id')
                calls[ref] = call
        if message.get('type') == 'tool':
            ref = message.get('tool_call_id')
            if ref in results:
                raise BusinessError('duplicate_result_id')
            results[ref] = message

    items = []
    for ref in refs:
        call, message = calls.get(ref, {}), results.get(ref, {})
        name, item = call.get('name'), message.get('artifact')
        if (name not in CSV_TOOLS or name != message.get('name') or message.get('status') != 'success'
                or not isinstance(item, dict) or item.get('ref') != ref
                or item.get('operation') != CSV_TOOLS[name]):
            raise BusinessError('invalid_evidence_ref')
        try:
            if item['arguments'] != normalized_arguments(item['operation'], call.get('args')):
                raise BusinessError('invalid_evidence_ref')
        except (ValidationError, KeyError):
            raise BusinessError('invalid_evidence_ref') from None
        items.append(item)
    return items
