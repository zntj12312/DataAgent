"""The A3 business result is built exclusively from recorded tool evidence."""

from decimal import Decimal, localcontext
import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Operation = Literal['schema', 'describe', 'iqr', 'filter', 'group', 'trend']
Digest = Annotated[str, StringConstraints(pattern=r'^[0-9a-f]{64}$')]
Filename = Literal['result.json', 'report.md', 'groups.png', 'trend.png']
CHARTS = {'group': ('groups.png', 'groups', 'key'), 'trend': ('trend.png', 'periods', 'period')}
OUTPUT_ROOT = '/mnt/user-data/outputs/'
MEDIA = {'result.json': 'application/json', 'report.md': 'text/markdown',
         'groups.png': 'image/png', 'trend.png': 'image/png'}
MAX_EVIDENCE = 16_384
MAX_FILE = 256 * 1024
MAX_CHART_POINTS = 32
RULES = (
    '缺失值与非有限值分别计数。数值统计只使用有限值。',
    '四分位数按 (n−1)p 线性插值，标准差为样本标准差。',
    'IQR 异常使用严格超出 Q1−1.5×IQR 或 Q3+1.5×IQR 的数值。行号从首条数据的 1 开始。',
    '分组和趋势跳过缺失或非有限的键。聚合仅使用有限数值，月份按 ISO 日期的日历月归并。',
)
LIMITATIONS = (
    '结果描述上传文件中的观测数据。异常检测和同时变化均不能证明因果关系。',
    '分组和趋势基于完整可绘制的聚合桶。筛选和异常行明细可能按工具参数截断。',
)


class BusinessError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class Record(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Evidence(Record):
    ref: str = Field(pattern=r'^[A-Za-z0-9_-]{1,128}$')
    operation: Operation
    arguments: dict
    input_sha256: Digest
    data: dict


class Finding(Record):
    ref: str
    pointer: str = Field(pattern=r'^/data/')
    metric: Literal['row_count', 'column_count', 'column_statistics', 'outlier_count',
                    'matched_rows', 'group_comparison', 'period_totals']
    count: int | None = Field(default=None, ge=0)


class Coverage(Record):
    row_count: int = Field(gt=0)
    column_count: int = Field(gt=0)
    operations: list[Operation] = Field(min_length=2, max_length=6)


class Artifact(Record):
    name: Filename
    media_type: Literal['application/json', 'text/markdown', 'image/png']
    evidence_ref: str | None = None


class FileReceipt(Record):
    name: Filename
    size: int = Field(gt=0, le=MAX_FILE)
    sha256: Digest


class Publication(Record):
    status: Literal['ok']
    refs: list[str] = Field(min_length=2, max_length=6)
    files: list[FileReceipt] = Field(min_length=2, max_length=4)


class Result(Record):
    schema_version: Literal['1.0'] = '1.0'
    input_sha256: Digest
    scope: Coverage
    statistics_rules: tuple[str, ...] = RULES
    evidence: list[Evidence] = Field(min_length=2, max_length=6)
    findings: list[Finding] = Field(min_length=1, max_length=12)
    limitations: tuple[str, ...] = LIMITATIONS
    artifacts: list[Artifact] = Field(min_length=2, max_length=4)


def canonical(value):
    if isinstance(value, BaseModel):
        value = value.model_dump(mode='json')
    return (json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2) + '\n').encode()


def build_result(items):
    evidence = [Evidence.model_validate(item) for item in items]
    by_operation = {item.operation: item for item in evidence}
    if len(by_operation) != len(evidence) or len({item.ref for item in evidence}) != len(evidence):
        raise BusinessError('duplicate_evidence')
    if 'schema' not in by_operation:
        raise BusinessError('missing_schema')
    if len(evidence) < 2:
        raise BusinessError('missing_required_analysis')
    schema = by_operation['schema']
    row_count, column_count = (schema.data[key] for key in ('row_count', 'column_count'))
    artifacts = [Artifact(name=name, media_type=MEDIA[name]) for name in ('result.json', 'report.md')]
    findings = []
    for item in evidence:
        if (item.input_sha256 != schema.input_sha256
                or (item.data['row_count'], item.data['column_count']) != (row_count, column_count)):
            raise BusinessError('input_mismatch')
        key, metric = {'schema': ('row_count', 'row_count'), 'describe': ('columns', 'column_statistics'),
                       'iqr': ('anomaly_count', 'outlier_count'), 'filter': ('matched_count', 'matched_rows'),
                       'group': ('groups', 'group_comparison'), 'trend': ('periods', 'period_totals')}[item.operation]
        if item.operation in CHARTS:
            name, series, _ = CHARTS[item.operation]
            if not any(row['value'] is not None for row in item.data[series]):
                raise BusinessError('empty_result')
            if item.data['truncated'] or len(item.data[series]) > MAX_CHART_POINTS:
                raise BusinessError('chart_limit')
            artifacts.append(Artifact(name=name, media_type=MEDIA[name], evidence_ref=item.ref))
        if item.operation == 'filter' and not item.data[key]:
            raise BusinessError('empty_result')
        if item.operation == 'iqr' and all(col['anomalies']['skip_reason'] for col in item.data['columns']):
            raise BusinessError('no_eligible_numeric_values')
        count = item.data[key] if item.operation in ('schema', 'iqr', 'filter') else None
        findings.append(Finding(ref=item.ref, pointer=f'/data/{key}', metric=metric, count=count))
        if item.operation == 'schema':
            findings.append(Finding(ref=item.ref, pointer='/data/column_count', metric='column_count', count=column_count))
    return Result(input_sha256=schema.input_sha256, evidence=evidence, findings=findings, artifacts=artifacts,
                  scope=Coverage(row_count=row_count, column_count=column_count, operations=list(by_operation)))


def same_filter_conditions(actual, required):
    if not isinstance(actual, list) or not isinstance(required, list) or len(actual) != len(required):
        return False
    remaining = required.copy()
    for condition in actual:
        try:
            remaining.remove(condition)
        except ValueError:
            return False
    return True


def matches_scope_arguments(operation, actual, required):
    for key, value in required.items():
        observed = actual.get(key)
        if operation == 'filter' and key == 'conditions':
            # AND has no ordering requirement. Still compare every predicate and its multiplicity.
            if not same_filter_conditions(observed, value):
                return False
        elif observed != value:
            return False
    return True


def check_coverage(result, scope):
    if not scope.operations:
        raise BusinessError('unsupported_analysis')
    by_operation = {item.operation: item for item in result.evidence}
    if not set(scope.operations).issubset(by_operation):
        raise BusinessError('missing_required_analysis')
    for operation, required in scope.expected_args.items():
        if not matches_scope_arguments(operation, by_operation[operation].arguments, required):
            raise BusinessError('parameter_mismatch')


def cell(value):
    if value is None:
        return '—'
    # Encode Markdown punctuation as entities. Control characters are shown as spaces.
    return ''.join(' ' if not c.isprintable() else f'&#{ord(c)};' if c in '&<>|[]`*_!\\~:' else c
                   for c in str(value))


def table(headers, rows):
    return ['| ' + ' | '.join(map(cell, row)) + ' |'
            for row in (headers, ('---',) * len(headers), *rows)]


def chart_finding(evidence):
    op, data = evidence.operation, evidence.data
    _, series, label = CHARTS[op]
    measured = [(row[label], row['value']) for row in data[series] if row['value'] is not None]
    if len(measured) == 1:
        category, value = measured[0]
        return f'只有 {cell(category)} 有聚合值，结果为 {cell(value)}。'
    if op == 'trend':
        (first, start), (last, end) = measured[0], measured[-1]
        with localcontext() as context:
            # Exact subtraction across the finite binary64 exponent range.
            context.prec = 700
            delta = abs(Decimal(str(end)) - Decimal(str(start))).normalize()
        delta = format(delta, 'f') if -6 <= delta.adjusted() <= 18 else str(delta)
        return (f'{cell(first)} 为 {cell(start)}，{cell(last)} 为 {cell(end)}，'
                f'首末期相差 {cell(delta)}。')

    def describe_extreme(extreme):
        ties = [(category, value) for category, value in measured if Decimal(str(value)) == extreme]
        categories = '、'.join(cell(category) for category, _ in ties[:3])
        if len(ties) > 3:
            categories += f'等 {len(ties)} 个类别'
        return f'{cell(ties[0][1])}（{categories}）'

    values = [Decimal(str(value)) for _, value in measured]
    return f'最高值为 {describe_extreme(max(values))}，最低值为 {describe_extreme(min(values))}。'


def report_findings(result):
    lines = ['## 主要发现', '']
    for evidence in result.evidence:
        op, data = evidence.operation, evidence.data
        if op == 'schema':
            finding = f"本次分析覆盖 {data['row_count']} 行、{data['column_count']} 列。"
        elif op == 'describe':
            numeric = sum(column['statistics'] is not None for column in data['columns'])
            finding = f"对 {len(data['columns'])} 列进行了数据概况统计，其中 {numeric} 列有数值统计。"
        elif op == 'iqr':
            finding = f"IQR 规则标记了 {data['anomaly_count']} 个异常单元格。"
        elif op == 'filter':
            finding = f"筛选条件匹配 {data['matched_count']} 行。"
        else:
            finding = chart_finding(evidence)
        lines.append(f'- {finding}证据 `{cell(evidence.ref)}`。')
    return [*lines, '']


def report(result, *, legacy=False):
    lines = ['# 数据分析报告', '', f'分析范围为 {result.scope.row_count} 行、{result.scope.column_count} 列。',
             '', f'输入 SHA-256 `{result.input_sha256}`', '']
    if not legacy:
        lines.extend(report_findings(result))
    for evidence in result.evidence:
        op, data = evidence.operation, evidence.data
        title = {'schema': '数据概况', 'describe': '描述性统计', 'iqr': 'IQR 异常',
                 'filter': '条件筛选', 'group': '分组对比', 'trend': '时间趋势'}[op]
        ref = cell(evidence.ref)
        lines.extend([f'## {title}', '', f'证据标识 `{ref}` 对应 `result.json` 中该节的工具调用。', ''])
        if op in ('schema', 'describe', 'iqr'):
            lines.extend(table(('列', '类型', '缺失', '非有限'),
                               [(col['name'], col['dtype'], col['missing_count'], col['nonfinite_count'])
                                for col in data['columns']]))
        if op == 'describe':
            keys = ('valid_count', 'minimum', 'maximum', 'mean', 'median', 'stddev', 'q1', 'q3')
            lines.extend(['', *table(('列', '有效数', '最小', '最大', '均值', '中位数', '样本标准差', 'Q1', 'Q3'),
                                      [(col['name'], *[col['statistics'][key] for key in keys])
                                       for col in data['columns'] if col['statistics']])])
        if op == 'iqr':
            anomaly_keys = ('lower_bound', 'upper_bound', 'count', 'skip_reason')
            rows = [(col['name'], *[col['anomalies'][key] for key in anomaly_keys]) for col in data['columns']]
            lines.extend(['', f"共标记 {data['anomaly_count']} 个单元格。", '',
                          *table(('列', '下界', '上界', '数量', '跳过原因'), rows)])
            details = [(col['name'], detail['row_number'], detail['value']) for col in data['columns']
                       for detail in col['anomalies']['details']]
            if details:
                lines.extend(['', *table(('列', '数据行号', '值'), details)])
            if data['anomaly_details_truncated']:
                lines.extend(['', '异常行明细已经截断。'])
        if op == 'filter':
            lines.append(f"符合条件的行数为 {data['matched_count']}。行明细和筛选条件见证据记录。")
        if op in CHARTS:
            filename, series, label = CHARTS[op]
            dimensions = [evidence.arguments.get('group_by' if op == 'group' else 'date_column'),
                          evidence.arguments.get('value_column')]
            lines.extend([f"按 {cell(dimensions[0])} 计算 {cell(dimensions[1])} 的 {cell(data['aggregation'])}。",
                          f"缺失或非有限的键共 {data['excluded_key_rows']} 行。图表文件为 `{filename}`。", '',
                          *table(('类别或期间', '值', '行数', '有效数'),
                                 [(row[label], row['value'], row['row_count'], row['valid_count']) for row in data[series]])])
        lines.append('')
    lines.extend(['## 统计口径与限制', '', *(f'- {rule}' for rule in (*result.statistics_rules, *result.limitations)), ''])
    return '\n'.join(lines)


def chart_inputs(result):
    series = {}
    for item in result.evidence:
        if item.operation in CHARTS:
            filename, key, label = CHARTS[item.operation]
            group = item.operation == 'group'
            x_axis = item.arguments['group_by' if group else 'date_column']
            if not group:
                x_axis = f"{x_axis} ({item.data['grain']})"
            series[filename] = {
                'x_axis': x_axis,
                'y_axis': f"{item.data['aggregation']}({item.arguments['value_column']})",
                'points': [[str(row[label]), row['value']] for row in item.data[key]],
            }
    return series


def model_projection(evidence):
    data = evidence['data']
    return {'status': 'ok', 'evidence_ref': evidence['ref'], 'operation': evidence['operation'],
            'row_count': data['row_count'], 'column_count': data['column_count'],
            **{key: data[key] for key in ('bucket_count', 'matched_count', 'truncated', 'anomaly_count') if key in data},
            **({'columns': [{key: col[key] for key in ('name', 'dtype', 'missing_count', 'nonfinite_count')}
                            for col in data['columns']]} if evidence['operation'] == 'schema' else {})}
