"""Offline replay of a pinned proposal. No candidate values or verification receipts."""

import json
import os
from pathlib import Path
from uuid import uuid4

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from analysis.agent_contracts import CONTEXT, EXECUTE, PROPOSE, STAGE, SUBMIT, Plan
from analysis.offline import OfflineAnalysisModel, _feedback


class RecordedModel(OfflineAnalysisModel):
    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        bundle = json.loads(Path(os.environ["P3_TEST_PROPOSAL"]).read_text(encoding="utf-8"))
        plan = Plan.model_validate(bundle["plan"])
        steps = [m for m in messages if isinstance(m, ToolMessage)]
        replies = {m.name: _feedback(m) for m in steps}
        calls = []
        if bundle.get("mode") == "proposal_only" and PROPOSE in replies:
            from analysis.offline import _decide

            decision = _decide(steps)
            action, args = decision if decision else (None, {})
        elif not steps:
            action, args = CONTEXT, {}
        elif SUBMIT in replies or not _feedback(steps[-1]):
            action = None
        elif PROPOSE not in replies:
            if replies[CONTEXT]["analysis_goal"] != bundle.get("goal", plan.analysis_goal):
                raise ValueError("replay_goal_mismatch")
            action, args = PROPOSE, {"plan": bundle["plan"]}
        else:
            args = {"plan_version_id": replies[PROPOSE]["plan_version_id"]}
            if STAGE not in replies:
                action = STAGE
                args["source"] = bundle["source"]
            elif EXECUTE not in replies:
                action = EXECUTE
                args["code_ref"] = replies[STAGE]["code_ref"]
            else:
                action = SUBMIT
                args["attempt_id"] = replies[EXECUTE]["attempt_id"]
        if action:
            calls.append({"name": action, "args": args, "id": "replay-" + uuid4().hex})
        msg = AIMessage(content="" if calls else "Offline replay complete.", tool_calls=calls)
        return ChatResult(generations=[ChatGeneration(message=msg)])
