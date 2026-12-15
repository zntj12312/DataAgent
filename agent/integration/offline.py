"""Offline fixture reads the structured request and executes the real tool loop."""

import json
from uuid import uuid4

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from analysis_core.journal import PUBLISH_TOOL, SKILL_NAME, SKILL_PATH, SKILL_READER, decode
from analysis_core.offline_model import MARKER, FixtureModel

BOUNDARY = '\n<A4_STRUCTURED_REQUEST>\n'


def decide(messages, instruction):
    if not messages:
        return SKILL_READER, {'path': SKILL_PATH}
    if messages[0].name != SKILL_READER or MARKER not in messages[0].text:
        raise RuntimeError('The DataAgent Skill was not delivered to the fixture model.')
    if any(message.name == PUBLISH_TOOL for message in messages):
        return None
    if len(messages) == 1:
        return 'csv_schema', {}
    scope = json.JSONDecoder().raw_decode(instruction.rsplit(BOUNDARY, 1)[1])[0]
    results = {message.name: decode(message.content) for message in messages[1:]}
    for name in ['csv_schema', *('csv_' + op for op in scope['operations'])]:
        if name not in results:
            return name, scope['expected_args'].get(name.removeprefix('csv_'), {})
        result = results[name]
        if result.get('status') != 'ok':
            return PUBLISH_TOOL, {'status': 'unable', 'reason': 'tool_failed'}
        if name == 'csv_filter' and result.get('matched_count') == 0:
            return PUBLISH_TOOL, {'status': 'unable', 'reason': 'empty_result'}
    return PUBLISH_TOOL, {'status': 'publish', 'refs': [value['evidence_ref'] for value in results.values()]}


class IntegrationFixture(FixtureModel):
    model: str = 'a4-offline'

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if not any(SKILL_NAME in message.text and SKILL_PATH in message.text for message in messages
                   if isinstance(message, SystemMessage)):
            raise RuntimeError('The native Skill registry did not advertise the DataAgent Skill.')
        human = next(message.text for message in reversed(messages) if isinstance(message, HumanMessage)
                     and message.name == 'user-input')
        decision = decide([m for m in messages if isinstance(m, ToolMessage)], human)
        if decision is None:
            response = AIMessage(content='Offline integration completed.')
        else:
            name, args = decision
            response = AIMessage(content='', tool_calls=[{'name': name, 'args': args, 'id': 'a4-' + uuid4().hex}])
        return ChatResult(generations=[ChatGeneration(message=response)])
