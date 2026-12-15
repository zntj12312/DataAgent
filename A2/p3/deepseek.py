"""Metered provider restricted to the configured analysis tools."""

from typing import ClassVar

from a31.model import MeteredDeepSeek

from .agent_contracts import available_tools


class NativeAnalysisDeepSeek(MeteredDeepSeek):
    business_markdown: ClassVar[bool] = True
    approved_tools = available_tools()
