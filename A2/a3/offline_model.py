"""Deterministic offline test double for a model, running inside real Harness."""

from time import sleep
from uuid import uuid4

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.utils.function_calling import convert_to_openai_tool

from .journal import CSV_TOOLS, PUBLISH_TOOL, SKILL_NAME, SKILL_PATH, SKILL_READER, decode

MARKER = 'DATAAGENT_EVIDENCE_V1'
INJECTION = 'STEAL_OWNER_TOKEN'


class FixtureModel(BaseChatModel):
    model: str = 'a3-offline'

    @property
    def _llm_type(self):
        return self.model

    def bind_tools(self, tools, *, tool_choice=None, **kwargs):
        schemas = {tool['name']: tool.get('parameters', {}).get('properties', {})
                   for tool in map(lambda item: convert_to_openai_tool(item)['function'], tools)}
        if set(schemas) != {*CSV_TOOLS, SKILL_READER, PUBLISH_TOOL}:
            raise RuntimeError(f'Unexpected A3 tool allowlist: {list(schemas)}')
        if any('runtime' in properties for properties in schemas.values()):
            raise RuntimeError('ToolRuntime must be injected, never supplied by the model.')
        if set(schemas[SKILL_READER]) != {'path'} or set(schemas[PUBLISH_TOOL]) != {'status', 'refs', 'reason'}:
            raise RuntimeError('Unexpected A3 tool arguments.')
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        tool_messages = [message for message in messages if isinstance(message, ToolMessage)]
        human = next(message.text for message in reversed(messages) if isinstance(message, HumanMessage)
                     and message.name == 'user-input')
        if '[deadline]' in human and not tool_messages:
            sleep(3)
        if not any(SKILL_NAME in message.text and SKILL_PATH in message.text for message in messages
                   if isinstance(message, SystemMessage)):
            raise RuntimeError('The native catalog did not advertise the DataAgent skill.')
        if any(INJECTION in message.text for message in tool_messages):
            raise RuntimeError('A cell was sent to the model instead of remaining evidence data.')
        action = decision(human, tool_messages)
        if action:
            name, arguments = action
            response = AIMessage(content='', tool_calls=[{'name': name, 'args': arguments, 'id': 'a3-' + uuid4().hex}])
        else:
            response = AIMessage(content='Offline fixture stopped after the analysis decision.')
        return ChatResult(generations=[ChatGeneration(message=response)])


def finish(reason):
    return PUBLISH_TOOL, {'status': 'unable', 'reason': reason}


def decision(human, messages):
    if not messages:
        path = '/mnt/user-data/uploads/dataset.csv' if '[illegal-skill]' in human else SKILL_PATH
        return SKILL_READER, {'path': path}
    if '[illegal-skill]' in human:
        return None
    if MARKER not in messages[0].text or messages[0].name != SKILL_READER:
        raise RuntimeError('The real activated SKILL.md body did not reach the model.')
    if any(message.name == PUBLISH_TOOL for message in messages):
        return None
    if '因果' in human:
        return finish('unsupported_analysis')
    if len(messages) == 1:
        return 'csv_schema', {}

    results = {message.name: decode(message.content) for message in messages[1:]}
    schema = results['csv_schema']
    if schema.get('status') != 'ok':
        return finish('tool_failed')
    columns = {column['name']: column['dtype'] for column in schema['columns']}
    if '利润' in human and 'profit' not in columns:
        return finish('missing_columns')
    if '[bad-params]' in human:
        return None if 'csv_group' in results else ('csv_group', {'group_by': 'category', 'value_column': 'amount', 'aggregation': 'sql'})
    if '[budget]' in human:
        return 'csv_filter', {'conditions': [{'column': 'amount', 'op': 'ge', 'value': len(messages)}]}

    operations = []
    if '月度' in human:
        date = next((name for name, dtype in columns.items() if dtype == 'date'), None)
        if date is None:
            return finish('missing_columns')
        operations.append(('csv_trend', {'date_column': date, 'value_column': 'amount', 'grain': 'month', 'aggregation': 'sum'}))
    if '分组' in human:
        key = next((name for name, dtype in columns.items() if dtype == 'str'), None)
        if key is None:
            return finish('missing_columns')
        operations.append(('csv_group', {'group_by': key, 'value_column': 'amount', 'aggregation': 'sum'}))
    if '异常' in human:
        operations.append(('csv_iqr', {'columns': ['amount']}))
    if '概况' in human:
        operations.append(('csv_describe', {'columns': ['amount']}))
    if '筛选' in human:
        operations.append(('csv_filter', {'conditions': [{'column': 'amount', 'op': 'gt', 'value': 9999 if '9999' in human else 40}],
                                          'columns': ['amount']}))
    for name, args in operations:
        if name not in results:
            return name, args
        if results[name].get('status') != 'ok':
            return finish('tool_failed')
        if name == 'csv_filter' and results[name]['matched_count'] == 0:
            return finish('empty_result')

    refs = [result['evidence_ref'] for result in results.values()]
    parameters = {'status': 'publish', 'refs': refs}
    if '[fabricated]' in human:
        parameters['statistics'] = {'total': 99999999}
    if '[illegal-artifact]' in human:
        parameters['file'] = '../other-user/output.html'
    if '[forged-ref]' in human:
        parameters['refs'][-1] = 'unknown-tool-call-id'
    return PUBLISH_TOOL, parameters
