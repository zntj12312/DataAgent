"""Deterministic local chat-model adapter used only for the A1 fixture."""

import re
from uuid import uuid4

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.utils.function_calling import convert_to_openai_tool

from verify_gateway import CSV_NAME, OUTPUT_NAME


TOOL_NAMES = frozenset({"read_file", "write_file", "present_files"})
OUTPUT_PATH = f"/mnt/user-data/outputs/{OUTPUT_NAME}"


class FixtureModel(BaseChatModel):
    model: str = "a1-offline"

    @property
    def _llm_type(self):
        return "a1-offline"

    def bind_tools(self, tools, *, tool_choice=None, **kwargs):
        names = {convert_to_openai_tool(tool)["function"]["name"] for tool in tools}
        if names != TOOL_NAMES:
            raise RuntimeError(f"A1 expected only {sorted(TOOL_NAMES)}, got {sorted(names)}")
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        seen = {}
        for message in reversed(messages):
            if isinstance(message, HumanMessage) and "Run the A1 synthetic fixture." in message.text:
                break
            if isinstance(message, ToolMessage):
                seen.setdefault(message.name, message.text)
        if "read_file" not in seen:
            response = self.call("read_file", {"path": f"/mnt/user-data/uploads/{CSV_NAME}"})
        elif "write_file" not in seen:
            match = re.search(r"sample,value\r?\n([0-9a-f]{32}),7", seen["read_file"])
            if not match:
                raise RuntimeError("A1 read_file did not return the synthetic fixture")
            content = f"# A1 synthetic fixture\n\nsample,value\n{match[1]},7\n"
            response = self.call("write_file", {"path": OUTPUT_PATH, "content": content})
        elif "present_files" not in seen:
            if seen["write_file"].startswith("Error"):
                raise RuntimeError("A1 write_file reported an error")
            response = self.call("present_files", {"filepaths": [OUTPUT_PATH]})
        else:
            if "Successfully presented files" not in seen["present_files"]:
                raise RuntimeError("A1 present_files did not publish the artifact")
            response = AIMessage(content="A1 fixture copied and presented.")
        return ChatResult(generations=[ChatGeneration(message=response)])

    @staticmethod
    def call(name, args):
        return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": f"a1-{uuid4().hex}"}])
