from pathlib import Path

from sandbox_runtime.provider import TaskAioProvider as A2TaskAioProvider

from .container_artifacts import RUNNER


class TaskAioProvider(A2TaskAioProvider):
    def _get_extra_mounts(self, thread_id, *, user_id=None):
        mounts = super()._get_extra_mounts(thread_id, user_id=user_id)
        return [*mounts, (str(Path(__file__).with_name('container_artifacts.py').resolve()), RUNNER, True)]
