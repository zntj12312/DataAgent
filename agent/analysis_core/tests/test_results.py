from hashlib import sha256
from io import BytesIO
import json
import unittest

from PIL import Image

from analysis_core.container_artifacts import chart
from analysis_core.journal import normalized_arguments
from analysis_core.results import BusinessError, Result, build_result, canonical, chart_inputs, check_coverage, report
from analysis_core.submit import Scope
from sandbox_runtime.engine import analyze


CSV = b'date,category,amount\n2026-01-01,A,10\n2026-02-01,B,20\n'


def item(operation, arguments=None, raw=CSV):
    args = normalized_arguments(operation, arguments or {})
    return dict(ref=f'ref-{operation}', operation=operation, arguments=args,
                input_sha256=sha256(raw).hexdigest(), data=analyze(raw, operation, args))


class ResultsTest(unittest.TestCase):
    def test_schema_and_lineage(self):
        model = build_result([item('schema'), item('group', {'group_by': 'category', 'value_column': 'amount'})])
        check_coverage(model, Scope(operations=['group'], expected_args={'group': {'group_by': 'category'}}))
        self.assertEqual(Result.model_validate_json(canonical(model)), model)
        self.assertEqual(model.findings[-1].ref, 'ref-group')
        self.assertIn('| A | 10 |', report(model))
        self.assertEqual([x.name for x in model.artifacts], ['result.json', 'report.md', 'groups.png'])

    def test_business_failure(self):
        groups = item('group', {'group_by': 'category', 'value_column': 'amount'})
        for code, evidence in [
            ('missing_schema', [groups]),
            ('duplicate_evidence', [item('schema'), groups, groups]),
            ('input_mismatch', [item('schema'), groups | {'input_sha256': 'a' * 64}]),
            ('empty_result', [item('schema'), groups | {'data': groups['data'] | {'groups': []}}]),
        ]:
            with self.subTest(code=code), self.assertRaisesRegex(BusinessError, code):
                build_result(evidence)
        result = build_result([item('schema'), groups])
        with self.assertRaisesRegex(BusinessError, 'missing_required_analysis'):
            check_coverage(result, Scope(operations=['trend']))
        with self.assertRaisesRegex(BusinessError, 'parameter_mismatch'):
            check_coverage(result, Scope(operations=['group'], expected_args={'group': {'group_by': 'date'}}))

    def test_untrusted_labels_stay_in_data(self):
        raw = CSV.replace(b',A,10', b',<script>|[run](https://example.invalid),10')
        result = build_result([item('schema', raw=raw), item('group', {'group_by': 'category', 'value_column': 'amount'}, raw)])
        self.assertIn('<script>', json.loads(canonical(result))['evidence'][-1]['data']['groups'][0]['key'])
        self.assertNotIn('<script>', report(result))
        self.assertNotIn('](https://', report(result))

    def test_report_highlights_evidence_for_group_and_trend(self):
        group = item('group', {'group_by': 'category', 'value_column': 'amount'})
        trend = item('trend', {'date_column': 'date', 'value_column': 'amount', 'grain': 'month'})
        rendered = report(build_result([item('schema'), group, trend]))
        self.assertIn('## 主要发现', rendered)
        self.assertIn('最高值为 20（B），最低值为 10（A）。证据 `ref-group`', rendered)
        self.assertIn('2026-01 为 10，2026-02 为 20，首末期相差 10。证据 `ref-trend`', rendered)

    def test_chart_contains_exact_evidence_as_accessible_text(self):
        group = item('group', {'group_by': 'category', 'value_column': 'amount'})
        result = build_result([item('schema'), group])
        payload = chart_inputs(result)['groups.png']
        with Image.open(BytesIO(chart('groups.png', payload))) as image:
            self.assertEqual(image.size, (1000, 540))
            accessible = json.loads(image.info['DataAgent evidence'])
        self.assertEqual(accessible, {'x_axis': 'category', 'y_axis': 'sum(amount)', 'points': [['A', 10], ['B', 20]]})


if __name__ == '__main__':
    unittest.main()
