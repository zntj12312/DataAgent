"""Private HTTP client and business acceptance gate for a single DataAgent task."""

from hashlib import sha256
from io import BytesIO
import json
import re
from time import monotonic, sleep
from typing import Literal

from PIL import Image
from pydantic import Field, ValidationError, model_validator

from .container_artifacts import HEIGHT, PNG_EVIDENCE, WIDTH
from .journal import MAX_TOOLS, PUBLISH_TOOL, as_dicts, decode, resolve_evidence, tool_attempts
from .results import BusinessError, MAX_FILE, OUTPUT_ROOT, Publication, Record, Result, build_result, canonical, chart_inputs, check_coverage, report

REQUEST_LIMIT = 2 * 1024 * 1024
TASK_SECONDS = 75
Operation = Literal['describe', 'iqr', 'filter', 'group', 'trend']
FAILURE = {
    'unsupported_analysis': '当前支持 CSV 概况、IQR 异常、筛选、分组和趋势，所请求的分析超出范围。',
    'missing_columns': '数据缺少所需列，或列无法用于所请求的分析。',
    'unknown_column': '所请求的列不存在。',
    'wrong_type': '列或参数的数据类型不符合工具要求。',
    'invalid_arguments': '工具参数未通过校验。',
    'empty_result': '筛选或聚合没有可用于该分析的结果。',
    'no_eligible_numeric_values': '没有符合异常分析条件的有效数值。',
    'tool_failed': '必要的分析工具执行失败。',
    'missing_required_analysis': '缺少请求要求的分析工具证据。',
    'parameter_mismatch': '工具证据的参数与请求要求不一致。',
    'artifact_execution_failed': '证据已获得，产物生成执行失败。',
    'artifact_mismatch': '产物大小、类型、哈希、内容或引用未通过校验。',
    'missing_publication': '没有获得基于实际工具证据的已发布结果。',
    'deadline_exceeded': '任务超过时间预算。',
    'tool_budget_exceeded': '任务超过工具调用预算。',
    'model_budget_exceeded': '任务超过模型调用预算。',
    'context_budget_exceeded': '任务超过模型上下文预算。',
    'gateway_run_failed': 'Gateway 运行异常结束。',
}


class Scope(Record):
    operations: list[Operation] = Field(max_length=5)
    expected_args: dict[Operation, dict] = Field(default_factory=dict)

    @model_validator(mode='after')
    def check_scope(self):
        if len(self.operations) != len(set(self.operations)) or not set(self.expected_args).issubset(self.operations):
            raise ValueError('Expected arguments must refer to a unique required operation.')
        return self


def verify_publication(checkpoint, scope, raw, download):
    return verify_publication_digest(checkpoint, scope, sha256(raw).hexdigest(), download)


def verify_publication_digest(checkpoint, scope, input_sha256, download):
    messages = as_dicts(checkpoint['messages'])
    if tool_attempts(messages) > MAX_TOOLS:
        raise BusinessError('tool_budget_exceeded')
    for message in messages:
        reason = message.get('additional_kwargs', {}).get('a3_budget_reason')
        if message.get('type') == 'ai' and reason in {'model_budget_exceeded', 'context_budget_exceeded'}:
            raise BusinessError(reason)
    calls = [message for message in messages if message.get('type') == 'tool']
    publications = [decode(message['content']) for message in calls if message.get('name') == PUBLISH_TOOL]
    accepted = [result for result in publications if result.get('status') == 'ok']
    if not accepted:
        for result in reversed([decode(message['content']) for message in calls]):
            if result.get('status') == 'error':
                raise BusinessError(result.get('error', {}).get('code', 'tool_failed'))
        raise BusinessError('missing_publication')
    if len(accepted) != 1:
        raise BusinessError('invalid_publication')
    try:
        publication = Publication.model_validate(accepted[0])
        result = build_result(resolve_evidence(messages, publication.refs))
        check_coverage(result, scope)
        if result.input_sha256 != input_sha256:
            raise BusinessError('input_mismatch')
        known = {artifact.name for artifact in result.artifacts}
        if ({file.name for file in publication.files} != known or len(publication.files) != len(known)
                or set(checkpoint.get('artifacts', [])) != {OUTPUT_ROOT + name for name in known}):
            raise BusinessError('artifact_mismatch')

        outputs, chart_evidence = {}, {}
        for record in publication.files:
            data = download(record.name)
            if len(data) != record.size or sha256(data).hexdigest() != record.sha256:
                raise BusinessError('artifact_mismatch')
            if record.name.endswith('.png'):
                with Image.open(BytesIO(data)) as image:
                    if image.format != 'PNG' or image.size != (WIDTH, HEIGHT):
                        raise BusinessError('artifact_mismatch')
                    chart_evidence[record.name] = image.info.get(PNG_EVIDENCE)
                    image.verify()
            outputs[record.name] = data
        if outputs['result.json'] != canonical(result) or Result.model_validate_json(outputs['result.json']) != result:
            raise BusinessError('artifact_mismatch')
        if outputs['report.md'] == report(result).encode():
            if {name: json.loads(metadata) for name, metadata in chart_evidence.items()} != chart_inputs(result):
                raise BusinessError('artifact_mismatch')
        elif outputs['report.md'] != report(result, legacy=True).encode():
            raise BusinessError('artifact_mismatch')
    except BusinessError:
        raise
    except (OSError, ValidationError, ValueError, KeyError, TypeError):
        raise BusinessError('artifact_mismatch') from None
    return result, outputs


def submit(client, headers, instruction, raw, scope, *, deadline=TASK_SECONDS, diagnostics=False):
    if not 0 < len(raw) <= REQUEST_LIMIT or not instruction.strip() or len(instruction.encode()) > 4000:
        raise ValueError('Task requires a 1–4000 byte instruction and a CSV up to 2 MiB.')
    if not 0 < deadline <= TASK_SECONDS:
        raise ValueError('Invalid task deadline.')
    started = monotonic()
    thread_id = client.post('/api/threads', headers=headers, json={}).raise_for_status().json()['thread_id']
    thread = f'/api/threads/{thread_id}'
    client.post(thread + '/uploads', headers=headers, files={'files': ('dataset.csv', raw, 'text/csv')}).raise_for_status()
    request = {'assistant_id': 'dataagent', 'input': {'messages': [{'role': 'user', 'content': instruction}]},
               'context': {'interaction_mode': 'autonomous', 'subagent_enabled': False, 'thinking_enabled': False}}
    record = client.post(thread + '/runs', headers=headers, json=request).raise_for_status().json()
    run_url = thread + '/runs/' + record['run_id']
    outcome = {'thread': thread_id, 'run_url': run_url, 'run_id': record['run_id']}
    statuses = [record['status']]
    while record['status'] in {'pending', 'running'} and monotonic() - started < deadline:
        sleep(0.25)
        record = client.get(run_url, headers=headers).raise_for_status().json()
        if record['status'] != statuses[-1]:
            statuses.append(record['status'])
    outcome.update(gateway_status=record['status'], statuses=statuses)

    def download(name):
        # The owner route may resolve an artifact, but only fixed names from the verified receipt can be downloaded.
        with client.stream('GET', thread + '/artifacts' + OUTPUT_ROOT + name,
                           params={'download': 'true'}, headers=headers) as response:
            if response.status_code != 200:
                raise BusinessError('artifact_mismatch')
            data = bytearray()
            for chunk in response.iter_bytes():
                data.extend(chunk)
                if len(data) > MAX_FILE:
                    raise BusinessError('artifact_mismatch')
        return bytes(data)

    try:
        if monotonic() - started >= deadline:
            if record['status'] in {'pending', 'running'}:
                response = client.post(run_url + '/cancel', headers=headers, params={'action': 'interrupt'})
                outcome['cancel_status'] = response.status_code
            raise BusinessError('deadline_exceeded')
        checkpoint = client.get(thread + '/state', headers=headers).raise_for_status().json()
        if diagnostics:
            outcome['checkpoint'] = checkpoint
        if record['status'] != 'success':
            raise BusinessError('gateway_run_failed')
        result, files = verify_publication(checkpoint['values'], scope, raw, download)
        if monotonic() - started >= deadline:
            raise BusinessError('deadline_exceeded')
        outcome.update(business_status='success', result=result, files=files)
    except BusinessError as error:
        code = error.code if re.fullmatch(r'[a-z_]{1,48}', str(error.code)) else 'invalid_evidence'
        outcome.update(business_status='failed', reason=code, message=FAILURE.get(code, '分析证据或执行结果未通过验收。'))
    outcome['elapsed_seconds'] = round(monotonic() - started, 3)
    return outcome
