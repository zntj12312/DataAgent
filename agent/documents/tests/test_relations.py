from unittest import TestCase

from documents.semantic import propose_bindings


class Proposals(TestCase):
    def test_unique_key_from_profile_and_missing(self):
        fields = [
            {
                "field_id": "id",
                "display_name": "批次编号",
                "required": True,
                "data_type": "text",
            },
            {
                "field_id": "amount",
                "display_name": "数量",
                "required": True,
                "data_type": "integer",
            },
        ]
        ctx = {
            "schema": {"fields": fields},
            "source_scope": {"identity_fields": []},
            "tables": [
                {
                    "document_id": "a",
                    "table_id": "t",
                    "headers": [
                        {
                            "column": 1,
                            "text": "批次编号",
                            "distinct": 3,
                            "missing": 0,
                            "rows": 3,
                        }
                    ],
                }
            ],
        }
        mappings = [
            {"document_id": "a", "table_id": "t", "columns": {"1": "id", "2": "amount"}}
        ]
        assert propose_bindings(ctx, mappings, [])["tables"][0]["keys"] == ["id"]
        ctx["tables"][0]["headers"][0]["distinct"] = 2
        assert propose_bindings(ctx, mappings, [])["tables"][0]["keys"] == []

    def test_injected_proposal_keeps_balance_and_repayment_separate(self):
        import json
        from uuid import uuid4

        from langchain_core.messages import ToolMessage
        from documents.extraction import CONTEXT, SUBMIT
        from documents.offline_extraction import decision

        left, right = [
            {"document_id": str(uuid4()), "table_id": k} for k in ("loans", "ledger")
        ]
        fields = ["contract", "line", "balance", "paid", "day"]
        data = {
            "goal": "汇总还款额，取月末余额",
            "source_scope": {"identity_fields": ["contract"]},
            "schema": {"fields": [{"field_id": x, "display_name": x} for x in fields]},
            "fragments": [],
            "tables": [
                left | {"headers": [{"column": 1, "text": "contract"}]},
                right
                | {
                    "headers": [
                        {"column": i, "text": x} for i, x in enumerate(fields, 1)
                    ]
                },
            ],
        }
        msg = ToolMessage(
            name=CONTEXT,
            tool_call_id="test",
            content=json.dumps({"status": "ok", "data": data}),
        )
        rules = {
            "paid": {"method": "sum"},
            "balance": {"method": "latest", "order_by": "day"},
        }

        def model(messages):
            packet = json.loads(messages[1]["content"])
            assert packet["mappings"][1]["columns"]["5"] == "day"
            assert "retain_left" in messages[0]["content"]
            assert [r["shared_fields"] for r in packet["relation_options"]] == [["contract"], ["contract"]]
            assert not packet["relation_options"][0]["unique_single_fields"]
            return json.dumps(
                {
                    "tables": [
                        left | {"role": "detail", "keys": ["contract"], "on": []},
                        right
                        | {
                            "role": "related",
                            "keys": ["line"],
                            "on": ["contract"],
                            "reducers": rules,
                            "unmatched": "retain_left",
                        },
                    ],
                    "units": [],
                }
            )

        name, params = decision([msg], semantic_model=model)
        proposal = params["outcome"]["binding"]["tables"][1]
        assert name == SUBMIT and proposal["reducers"] == rules
        assert proposal["unmatched"] == "retain_left"
        rules["paid"] = {"method": "custom_sql"}
        with self.assertRaises(ValueError):
            decision([msg], semantic_model=model)


    def test_report_fragments_page_without_overwriting_sources(self):
        import asyncio
        from unittest.mock import patch
        from uuid import uuid4
        from documents import extraction
        from documents.extraction_contracts import Preparation
        from documents.plugin import Batch

        batch = Batch(sources=[
            {"document_id":uuid4(),"document_type":"xlsx","digest":"e"*64}
            for _ in range(24)
        ])
        self.assertEqual(len(batch.sources),24)
        fragments = [
            {"document_id":batch.sources[i%24].document_id,"logical_record_id":uuid4(),
             "source_location":{"kind":"xlsx","sheet":"test","row":i+1,"column":1},
             "text":"范围说明"} for i in range(96)
        ]
        data = {"goal":"核对范围","tables":[],"fragments":fragments,
                "source_scope":{"subject":"门店","period":"2026-04","identity_fields":[]}}
        packet = Preparation.model_validate(data)
        with patch.object(extraction,"_preparation",return_value=(packet,None)), patch.object(
            extraction,"_tool_count",side_effect=range(6)
        ):
            pages = []
            for _ in range(6):
                result = asyncio.run(extraction._read_fragment(len(pages), None))
                pages.extend(result["data"]["pages"])
        assert [p["index"] for p in pages] == list(range(96))
        assert [p["document_id"] for p in pages] == [str(f["document_id"]) for f in fragments]
        with self.assertRaises(ValueError):
            Preparation.model_validate(data|{"fragments":fragments+fragments[:1]})

    def test_generic_fragment_reads_continue_past_six_and_preserve_last_anchor(self):
        import asyncio
        import json
        from types import SimpleNamespace
        from unittest.mock import patch
        from uuid import uuid4
        from documents import extraction
        from documents.extraction_contracts import Preparation
        from documents.offline_extraction import decision, CONTEXT, SUBMIT, READ

        fragments = [
            {"document_id":str(uuid4()),"logical_record_id":str(uuid4()),
             "source_location":{"kind":"xlsx","sheet":"test","row":i+1,"column":1},
             "text":f"金额：{i}"} for i in range(29)
        ]
        data = {"goal":"汇总","tables":[],"fragments":fragments}
        packet = Preparation.model_validate(data)
        context = data | {"schema":{"fields":[{"field_id":"amount","display_name":"金额","data_type":"decimal"}]}}
        def turn(name, content):
            return SimpleNamespace(name=name, content=json.dumps({"status":"ok","data":content}))
        feedback = [turn(CONTEXT,context)]
        with patch.object(extraction,"_preparation",return_value=(packet,None)), patch.object(
            extraction,"_tool_count",side_effect=range(6)
        ):
            for _ in range(6):
                name, arg = decision(feedback)
                self.assertEqual(name, READ)
                page = asyncio.run(extraction._read_fragment(arg["index"],None))
                feedback.append(turn(READ,page["data"]))
        name, result = decision(feedback)
        self.assertEqual(name, SUBMIT)
        values = result["outcome"]["candidates"]
        self.assertEqual([v["document_id"] for v in values], [f["document_id"] for f in fragments])
        self.assertEqual(values[-1]["extracted_value"],"28")

    def test_binding_repair_describes_contract_not_business_answers(self):
        from documents.live_extraction import relation_feedback, relation_options
        from uuid import uuid4

        a,b=({"document_id":str(uuid4()),"table_id":name} for name in ("客户","变更"))
        context={"tables":[a|{"headers":[{"column":1,"rows":3,"distinct":3,"missing":0}]},
                           b|{"headers":[{"column":1,"rows":7,"distinct":3,"missing":0}]}],
                 "schema":{"fields":[{"field_id":"user","data_type":"text"}]}}
        options=relation_options(context,[item|{"columns":{"1":"user"}} for item in (a,b)])
        assert options[1]["match_counts"]["user"]["rows"]==7
        proposal={"tables":[a|{"role":"related","include_fields":[]}]}
        details=relation_feedback(context, proposal, ["missing_detail","invalid_projection"])
        assert [(i["table_id"],i["violation"]) for i in details["issues"]]==[
            ("变更","omitted_table"),("客户","empty_projection_without_match_flag")]
        assert "unmatched" not in proposal["tables"][0]
        assert not any("values" in item or "reducers" in item for item in details["issues"])
        valid={"tables":[a|{"role":"detail"}, b|{"role":"related","include_fields":[],"unmatched":"retain_left"}]}
        assert not relation_feedback(context, valid, [])["issues"]
