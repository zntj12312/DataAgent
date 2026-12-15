"""Metered provider restricted to the configured analysis tools."""

from typing import ClassVar

from model_client.model import MeteredDeepSeek

from .agent_contracts import REVIEW_DECISIONS, available_tools


class NativeAnalysisDeepSeek(MeteredDeepSeek):
    business_markdown: ClassVar[bool] = True
    approved_tools = (*available_tools(), *REVIEW_DECISIONS)
