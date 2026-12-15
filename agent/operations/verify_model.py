"""Pause an offline fixture at a reproducible Gateway interruption window."""

from time import sleep

from langchain_core.messages import HumanMessage, ToolMessage

from integration.offline import IntegrationFixture


class CrashFixture(IntegrationFixture):
    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if (any(isinstance(item, HumanMessage) and '[a5-crash-window]' in item.text for item in messages)
                and any(isinstance(item, ToolMessage) and item.name == 'csv_schema' for item in messages)):
            sleep(30)
        return super()._generate(messages, stop, run_manager, **kwargs)
