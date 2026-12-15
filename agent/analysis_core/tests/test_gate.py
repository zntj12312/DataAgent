from hashlib import sha256
from types import SimpleNamespace
import unittest

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from pydantic import ValidationError

from analysis_core.budget import DataAgentBudget, refusal
from analysis_core.container_artifacts import chart
from analysis_core.journal import PUBLISH_TOOL, SKILL_PATH, SKILL_READER, resolve_evidence
from analysis_core.results import BusinessError, FileReceipt, OUTPUT_ROOT, build_result, canonical, chart_inputs, model_projection, report
from analysis_core.submit import Scope, verify_publication

from test_results import CSV, item


def journal(analysis=None):
    items = [item('schema'), analysis or item('describe', {'columns': ['amount']})]
    messages = [{'type': 'tool', 'name': SKILL_READER, 'tool_call_id': 'skill',
                 'additional_kwargs': {'skill_context_entry': {'path': SKILL_PATH}}}]
    for evidence in items:
        name, ref = 'csv_' + evidence['operation'], evidence['ref']
        messages.extend([
            {'type': 'ai', 'tool_calls': [{'id': ref, 'name': name, 'args': evidence['arguments']}]},
            {'type': 'tool', 'name': name, 'status': 'success', 'tool_call_id': ref, 'artifact': evidence,
             'content': canonical(model_projection(evidence)).decode()},
        ])
    return messages, items


def receipt(outputs, refs):
    contents = {'status': 'ok', 'refs': refs,
                'files': [{'name': name, 'size': len(data), 'sha256': sha256(data).hexdigest()}
                          for name, data in outputs.items()]}
    return {'type': 'tool', 'name': PUBLISH_TOOL, 'content': canonical(contents).decode()}


class GateTest(unittest.TestCase):
    def test_model_and_context_limits(self):
        req = SimpleNamespace(state={'messages': [AIMessage(content='tool') for _ in range(12)]},
                              messages=[], system_message=SystemMessage(content='rules'))
        self.assertEqual(refusal(req), 'model_budget_exceeded')
        output = DataAgentBudget().wrap_model_call(req, lambda _: self.fail('Called the underlying model'))
        self.assertEqual(output.result[0].additional_kwargs['a3_budget_reason'], 'model_budget_exceeded')
        req.state = {'messages': []}
        req.messages = [HumanMessage(content='x' * 131072)]
        self.assertEqual(refusal(req), 'context_budget_exceeded')

    def test_only_trusted_tool_results_are_evidence(self):
        messages, items = journal()
        self.assertEqual(resolve_evidence(messages, ['ref-describe']), [items[1]])
        messages[-1]['artifact'] = items[1] | {'arguments': {'columns': ['fabricated']}}
        with self.assertRaisesRegex(BusinessError, 'invalid_evidence_ref'):
            resolve_evidence(messages, ['ref-describe'])
        with self.assertRaisesRegex(BusinessError, 'skill_required'):
            resolve_evidence(messages[1:], ['ref-schema'])

    def test_artifact_integrity_requires_rebuilding_report(self):
        messages, items = journal()
        result = build_result(items)
        files = {'result.json': canonical(result), 'report.md': report(result).encode()}
        state = {'messages': messages, 'artifacts': [OUTPUT_ROOT + name for name in files]}
        scope = Scope(operations=['describe'])
        refs = ['ref-schema', 'ref-describe']
        messages.append(receipt(files, refs))
        self.assertEqual(verify_publication(state, scope, CSV, files.__getitem__)[0], result)
        files['report.md'] = report(result, legacy=True).encode()
        messages[-1] = receipt(files, refs)
        self.assertEqual(verify_publication(state, scope, CSV, files.__getitem__)[0], result)
        files['report.md'] += b'\nFabricated amount: 999999.'
        messages[-1] = receipt(files, refs)
        with self.assertRaisesRegex(BusinessError, 'artifact_mismatch'):
            verify_publication(state, scope, CSV, files.__getitem__)
        with self.assertRaises(ValidationError):
            FileReceipt(name='../other/evil.html', size=1, sha256='0' * 64)

    def test_filter_gate_accepts_reordered_and_conditions_only(self):
        conditions = [{'column': 'amount', 'op': 'ge', 'value': 10},
                      {'column': 'category', 'op': 'eq', 'value': 'A'}]
        columns = ['category', 'amount']
        messages, items = journal(item('filter', {'conditions': conditions, 'columns': columns}))
        result = build_result(items)
        files = {'result.json': canonical(result), 'report.md': report(result).encode()}
        state = {'messages': messages, 'artifacts': [OUTPUT_ROOT + name for name in files]}
        messages.append(receipt(files, ['ref-schema', 'ref-filter']))
        scope = Scope(operations=['filter'], expected_args={'filter': {'conditions': conditions[::-1], 'columns': columns}})
        self.assertEqual(verify_publication(state, scope, CSV, files.__getitem__)[0], result)
        for altered in ({'conditions': conditions[:1]}, {'conditions': conditions[:1] * 2},
                        {'conditions': conditions, 'columns': columns + ['extra']},
                        {'conditions': conditions, 'columns': columns[::-1]}):
            with self.subTest(altered=altered), self.assertRaisesRegex(BusinessError, 'parameter_mismatch'):
                verify_publication(state, Scope(operations=['filter'], expected_args={'filter': altered}), CSV, files.__getitem__)

    def test_new_chart_receipt_requires_the_recorded_axes_and_points(self):
        messages, items = journal(item('group', {'group_by': 'category', 'value_column': 'amount'}))
        result = build_result(items)
        name = 'groups.png'
        evidence = chart_inputs(result)[name]
        files = {'result.json': canonical(result), 'report.md': report(result).encode(), name: chart(name, evidence)}
        scope = Scope(operations=['group'])
        state = {'messages': messages, 'artifacts': [OUTPUT_ROOT + filename for filename in files]}
        refs = ['ref-schema', 'ref-group']
        messages.append(receipt(files, refs))
        self.assertEqual(verify_publication(state, scope, CSV, files.__getitem__)[0], result)
        files[name] = chart(name, evidence | {'points': [['A', 111], ['B', 222]]})
        messages[-1] = receipt(files, refs)
        with self.assertRaisesRegex(BusinessError, 'artifact_mismatch'):
            verify_publication(state, scope, CSV, files.__getitem__)

    def test_group_labels_are_not_model_context(self):
        group = item('group', {'group_by': 'category', 'value_column': 'amount'}, CSV.replace(b',A,', b',INJECTION,'))
        self.assertNotIn('INJECTION', canonical(model_projection(group)).decode())
        self.assertIn('INJECTION', canonical(group).decode())
