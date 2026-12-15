"""Initialize the native AIO provider on startup so it can adopt crashed leases."""

import asyncio

from deerflow.sandbox import get_sandbox_provider


class SandboxRecovery:
    async def start(self, deps):
        await asyncio.to_thread(get_sandbox_provider)

    async def stop(self):
        # The Gateway owns teardown after its worker drains.
        return None


def install(registry, config):
    registry.service(SandboxRecovery())
