"""Resolve the local or private Gateway analysis implementation."""

from collections.abc import Callable
from uuid import UUID

from app.agents.contracts import AnalysisAgent
from app.agents.deerflow import DeerFlowAnalysisAgent, RemoteRun
from app.agents.mock import MockAgent
from app.core.config import settings


def make_agent(
    persist: Callable[[UUID, UUID, RemoteRun], None], *, durable_execution: bool = False
) -> AnalysisAgent:
    if settings.ANALYSIS_AGENT == "mock":
        return MockAgent()
    token = settings.DEERFLOW_INTERNAL_TOKEN
    if token is None:
        raise RuntimeError("DeerFlow internal authentication is not configured")
    approved = settings.DEERFLOW_APPROVED_INPUT_SHA256
    return DeerFlowAnalysisAgent(
        settings.DEERFLOW_ENDPOINT,
        token.get_secret_value(),
        settings.DEERFLOW_DEADLINE_SECONDS,
        persist,
        approved_inputs=frozenset(approved.split(",")) if approved else None,
        durable_execution=durable_execution,
    )
