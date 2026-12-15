"""Use the original MockAgent with the same fixed work in both release images."""

import json
import os
from time import sleep, time

from app.agents.mock import MockAgent

original_execute = MockAgent.execute
delay = float(os.environ["R6_MOCK_DELAY"])


def measured_execute(self, payload):
    started = time()
    try:
        sleep(delay)
        return original_execute(self, payload)
    finally:
        measurement = {
            "task_id": str(payload.task_id),
            "owner_id": str(payload.owner_id),
            "started": started,
            "finished": time(),
            "pid": os.getpid(),
        }
        print("R6_MOCK " + json.dumps(measurement), flush=True)


MockAgent.execute = measured_execute
