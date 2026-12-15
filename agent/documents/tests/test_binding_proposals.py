from unittest import TestCase
from uuid import uuid4

from documents.extraction import _matches_outcome
from documents.extraction_contracts import Outcome, Preparation
from documents.semantic import propose_bindings


class TestSourceProposal(TestCase):
    def test_scope_and_proposal(self):
        doc = str(uuid4())
        ref = {"document_id": doc, "table_id": "North"}
        text = "本期全部门店的销量按件统计"
        schema = {
            "fields": [
                {
                    "field_id": k,
                    "data_type": t,
                    "display_name": n,
                    "description": n,
                    "semantic_definition": n,
                }
                for k, t, n in [("order", "text", "订单"), ("qty", "integer", "销量")]
            ]
        }
        fragment = {
            "text": text,
            "source_location": {"kind": "pdf", "page": 2},
            "logical_record_id": str(uuid4()),
            "document_id": str(uuid4()),
            "offset": 0,
        }
        context = {
            "schema": schema,
            "goal": "计算销量",
            "source_scope": {
                "identity_fields": ["order"],
                "period": "2026-04",
                "subject": "全部门店",
                "required_units": ["qty"],
            },
            "tables": [
                ref
                | {
                    "headers": [
                        {"column": 1, "text": "订单"},
                        {"column": 2, "text": "销量"},
                    ]
                }
            ],
            "fragments": [fragment],
        }
        packet = Preparation.model_validate(context)
        mappings = [ref | {"columns": {1: "order", 2: "qty"}}]
        candidate = propose_bindings(context, mappings, [fragment | {"index": 0}])
        self.assertEqual(
            candidate["units"],
            [{"quote": text, "field_id": "qty", "unit": "件", "fragment": 0}],
        )
        outcome = Outcome.model_validate(
            {
                "schema": schema,
                "candidates": [],
                "table_mappings": mappings,
                "binding": candidate,
            }
        )
        self.assertTrue(_matches_outcome(packet, outcome))
        outcome.binding.units[0].quote = "另一个文件的虚假声明"
        self.assertFalse(_matches_outcome(packet, outcome))

    def test_structured_model_receives_only_authorized_fragments(self):
        from documents.live_extraction import propose_sources

        doc = str(uuid4())
        ref = {"document_id": doc, "table_id": "t"}
        packet = {
            "goal": "复核销量",
            "schema": {"fields": []},
            "tables": [],
            "source_scope": {},
            "report_requirements": ["按门店"],
            "fragments": [{"text": "UNREAD"}],
        }

        def complete(messages):
            self.assertNotIn("UNREAD", messages[1]["content"])
            self.assertIn("已读片段", messages[1]["content"])
            self.assertIn("按门店", messages[1]["content"])
            return '{"tables":[],"units":[]}'

        result = propose_sources(
            complete, packet, [ref], [{"index": 0, "text": "已读片段"}]
        )
        self.assertEqual(result["read_indices"], [0])
        with self.assertRaises(ValueError):
            propose_sources(
                lambda m: '{"tables":[],"units":[],"read_indices":[1]}', packet, [], []
            )

    def test_association_proposal(self):
        context = {
            "source_scope": {"identity_fields": ["order"]},
            "schema": {
                "fields": [
                    {
                        "field_id": "order",
                        "display_name": "订单",
                        "required": True,
                        "data_type": "text",
                    },
                    {
                        "field_id": "sales",
                        "display_name": "实收",
                        "required": True,
                        "data_type": "decimal",
                    },
                    {
                        "field_id": "coupon",
                        "display_name": "核销号",
                        "required": False,
                        "data_type": "text",
                    },
                    {
                        "field_id": "discount",
                        "display_name": "优惠",
                        "required": False,
                        "data_type": "decimal",
                    },
                ]
            },
        }
        mappings = [
            {
                "document_id": str(uuid4()),
                "table_id": "t",
                "columns": dict(enumerate(names, 1)),
            }
            for names in (["order", "coupon", "discount"], ["order", "sales"])
        ]
        proposal = propose_bindings(context, mappings, [])
        self.assertEqual(proposal["tables"][0]["keys"], ["coupon"])
        self.assertEqual(proposal["tables"][0]["on"], ["order"])
        self.assertEqual(proposal["tables"][1]["role"], "detail")
