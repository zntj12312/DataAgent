from types import SimpleNamespace
import unittest

from model_client.terminal import EndBusinessRefusal, accepted_refusal


def messages(args=None, *, call_id='refusal-1', code='missing_columns'):
    return [
        {'type': 'ai', 'tool_calls': [{'id': 'refusal-1', 'name': 'present_files',
                                      'args': args or {'status': 'unable', 'reason': 'missing_columns'}}]},
        {'type': 'tool', 'name': 'present_files', 'tool_call_id': call_id,
         'content': '{"status":"error","error":{"code":"' + code + '"}}'},
    ]


class TerminalTest(unittest.TestCase):
    def test_valid_business_refusal_stops_provider_loop(self):
        history = messages()
        self.assertEqual(accepted_refusal(history), 'missing_columns')
        response = EndBusinessRefusal().wrap_model_call(SimpleNamespace(state={'messages': history}),
                                                        lambda _: self.fail('Provider was invoked again'))
        self.assertEqual(response.result[0].additional_kwargs['a31_terminal_reason'], 'missing_columns')

    def test_errors_without_matching_refusal_continue_normally(self):
        for history in [messages(call_id='other'), messages(code='skill_required'),
                        messages({'status': 'publish', 'refs': ['a', 'b']}),
                        messages({'status': 'unable', 'reason': []}),
                        messages({'status': 'unable', 'reason': 'invalid_arguments', 'refs': ['a']}, code='invalid_arguments')]:
            with self.subTest(history=history):
                self.assertIsNone(accepted_refusal(history))
                self.assertEqual(EndBusinessRefusal().wrap_model_call(SimpleNamespace(state={'messages': history}),
                                                                    lambda _: 'continued'), 'continued')
