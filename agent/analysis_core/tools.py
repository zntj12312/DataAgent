"""A3 exposes typed analysis tools plus one bounded publication operation."""

import json
from pathlib import Path
from typing import Annotated, Literal

from langchain.tools import ToolRuntime
from langchain_core.messages import ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.types import Command
from pydantic import Field, StringConstraints, ValidationError, model_validator

from sandbox_runtime.tools import CSV_TOOLS as A2_CSV_TOOLS, RuntimeArgs
from deerflow.community.aio_sandbox.aio_sandbox import AioSandbox
from deerflow.sandbox.lease import run_sync_lifecycle_operation
from deerflow.sandbox.tools import ensure_sandbox_initialized_async

from .container_artifacts import REQUEST, RUNNER
from .journal import MAX_TOOLS, PUBLISH_TOOL, SKILL_NAME, SKILL_PATH, SKILL_READER, as_dicts, decode, normalized_arguments, resolve_evidence, skill_loaded, tool_attempts
from .results import BusinessError, MAX_EVIDENCE, MAX_FILE, OUTPUT_ROOT, Publication, build_result, canonical, chart_inputs, model_projection, report

SKILL_FILE = Path(__file__).with_name('skills') / 'public' / SKILL_NAME / 'SKILL.md'
MAX_PROJECTION = 8_192


def denied(code):
    return {'status': 'error', 'error': {'code': code}}


def invalid_arguments(_error):
    return json.dumps(denied('invalid_arguments'))


def checkpoint(runtime):
    return as_dicts(runtime.state.get('messages', []))


def guard(messages, *, needs_skill=True):
    if tool_attempts(messages) > MAX_TOOLS:
        return 'tool_budget_exceeded'
    if needs_skill and not skill_loaded(messages):
        return 'skill_required'
    return None


def wrap(original):
    async def execute(runtime: ToolRuntime, **args):
        if code := guard(checkpoint(runtime)):
            return denied(code), None
        response = await original.coroutine(runtime=runtime, **args)
        if response.get('status') != 'ok':
            return response, None
        evidence = {key: response[key] for key in ('operation', 'input_sha256', 'data')}
        evidence.update(ref=runtime.tool_call_id, arguments=normalized_arguments(evidence['operation'], args))
        content = model_projection(evidence)
        if len(canonical(evidence)) > MAX_EVIDENCE or len(canonical(content)) > MAX_PROJECTION:
            return denied('evidence_limit'), None
        return content, evidence

    return original.model_copy(update={'coroutine': execute, 'response_format': 'content_and_artifact'})


class SkillArgs(RuntimeArgs):
    model_config = {'extra': 'forbid', 'arbitrary_types_allowed': True}
    path: Literal[SKILL_PATH]


async def read_skill(path: str, runtime: ToolRuntime):
    if code := guard(checkpoint(runtime), needs_skill=False):
        return denied(code)
    if path != SKILL_PATH:
        return denied('invalid_arguments')
    with SKILL_FILE.open('rb') as stream:
        data = stream.read(8193)
    if len(data) > 8192:
        return denied('skill_limit')
    return data.decode('utf-8')


read_dataagent_skill = StructuredTool.from_function(
    coroutine=read_skill, name=SKILL_READER, args_schema=SkillArgs, handle_validation_error=invalid_arguments,
    description='Read and activate the one registered DataAgent SKILL.md at its advertised path.',
)


Reason = Literal['unsupported_analysis', 'missing_columns', 'invalid_arguments', 'empty_result', 'no_eligible_numeric_values', 'tool_failed']


class CompleteArgs(RuntimeArgs):
    model_config = {'extra': 'forbid', 'arbitrary_types_allowed': True}
    status: Literal['publish', 'unable']
    refs: list[Annotated[str, StringConstraints(pattern=r'^[A-Za-z0-9_-]{1,128}$')]] = Field(default_factory=list, max_length=6)
    reason: Reason | None = None

    @model_validator(mode='after')
    def check_mode(self):
        if self.status == 'publish' and (len(self.refs) < 2 or self.reason is not None):
            raise ValueError('Publication requires schema and analysis references.')
        if self.status == 'unable' and (self.reason is None or self.refs):
            raise ValueError('Failure requires a typed reason and no references.')
        return self


async def complete(status: str, runtime: ToolRuntime, refs=None, reason=None):
    messages = checkpoint(runtime)
    if code := guard(messages):
        return denied(code)
    last_model_call = next(message for message in reversed(messages) if message.get('type') == 'ai')
    if len(last_model_call['tool_calls']) != 1:
        return denied('parallel_publication')
    if status == 'unable':
        return denied(reason)
    if any(message.get('name') == PUBLISH_TOOL and decode(message.get('content')).get('status') == 'ok'
           for message in messages if message.get('type') == 'tool'):
        return denied('already_published')
    try:
        result = build_result(resolve_evidence(messages, refs))
        payload = canonical({'result': canonical(result).decode(), 'report': report(result), 'charts': chart_inputs(result)})
    except BusinessError as error:
        return denied(error.code)
    except (ValidationError, ValueError, KeyError, TypeError):
        return denied('invalid_evidence')
    if len(payload) > MAX_FILE * 2:
        return denied('artifact_limit')

    sandbox = await ensure_sandbox_initialized_async(runtime)
    if not isinstance(sandbox, AioSandbox):
        return denied('sandbox_required')
    try:
        await run_sync_lifecycle_operation(sandbox.write_file, REQUEST, payload.decode())
        output = await run_sync_lifecycle_operation(sandbox.execute_command, f'python3 -I -B {RUNNER}',
                                                   env={'PYTHONUTF8': '1'}, timeout=12)
        lines = [line.removeprefix('A3_RECEIPT=') for line in output.splitlines() if line.startswith('A3_RECEIPT=')]
        if len(lines) != 1 or len(lines[0]) > 4096:
            return denied('artifact_execution_failed')
        receipt = Publication(status='ok', refs=refs, files=json.loads(lines[0]))
        if {file.name for file in receipt.files} != {file.name for file in result.artifacts}:
            return denied('invalid_artifacts')
    except (ValidationError, ValueError, OSError, RuntimeError):
        return denied('artifact_execution_failed')
    return Command(update={'artifacts': [OUTPUT_ROOT + file.name for file in receipt.files],
                           'messages': [ToolMessage(content=receipt.model_dump_json(), name=PUBLISH_TOOL,
                                                    tool_call_id=runtime.tool_call_id)]})


present_files = StructuredTool.from_function(
    coroutine=complete, name=PUBLISH_TOOL, args_schema=CompleteArgs, handle_validation_error=invalid_arguments,
    description='Publish using successful recorded evidence refs, or declare inability with a supported reason. No statistics or paths are accepted.',
)

csv_schema, csv_describe, csv_iqr, csv_filter, csv_group, csv_trend = map(wrap, A2_CSV_TOOLS)
