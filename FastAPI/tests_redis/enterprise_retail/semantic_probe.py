"""Only mounted into the isolated offline integration Worker."""

import os
import signal
from pathlib import Path

from app.services.queue_worker import app
from app.services.workflow_gateway import GatewayFailure, P1Gateway

__all__ = ["app"]
parse = P1Gateway.parse


def drop_receipt(self, document, raw):
    # Die after the MySQL hold, before the first RPC. Only the isolated prefork child.
    marker = Path("/app/storage/reports") / (".semantic-" + self.thread_id.hex)
    if not marker.exists():
        marker.touch(exist_ok=False)
        os.kill(os.getpid(), signal.SIGKILL)
    parse(self, document, raw)
    raise GatewayFailure("gateway_deadline")


P1Gateway.parse = drop_receipt
