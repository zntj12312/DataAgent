"""AIO extension for task-local business mounts and teardown on final lease release."""

import logging
from pathlib import Path
import stat

from deerflow.community.aio_sandbox import AioSandboxProvider
from deerflow.config.paths import get_paths

LOGGER = logging.getLogger(__name__)
RUNNER_PATH = "/opt/dataagent-a2/engine.py"


def reject_indirection(path, root):
    relative = path.relative_to(root)
    node = root
    for part in ("", *relative.parts):
        node = node / part
        try:
            info = node.lstat()
        except FileNotFoundError:
            break
        is_reparse_point = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        if stat.S_ISLNK(info.st_mode) or is_reparse_point:
            raise ValueError("A2 data directories cannot include symbolic links or reparse points.")
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("A2 mount source must be a directory.")


class TaskDataSandboxProvider(AioSandboxProvider):
    def _load_config(self):
        config = super()._load_config()
        if (config["network"]["mode"] != "isolated" or config["mounts"] or config["environment"]
                or config["provisioner_url"] or config["thread_data_mounts"] is False):
            raise ValueError("A2 requires isolated local AIO without operator mounts or environment injection.")
        return config

    def _get_extra_mounts(self, thread_id, *, user_id=None):
        if not thread_id or not user_id:
            raise ValueError("A2 requires an owner and task thread.")
        paths = get_paths()
        root = paths.base_dir
        mount_specs = (
            (paths.sandbox_uploads_dir(thread_id, user_id=user_id), "/mnt/user-data/uploads", True),
            (paths.sandbox_work_dir(thread_id, user_id=user_id), "/mnt/user-data/workspace", False),
            (paths.sandbox_outputs_dir(thread_id, user_id=user_id), "/mnt/user-data/outputs", False),
        )
        mounts = []
        for source, destination, read_only in mount_specs:
            reject_indirection(source, root)
            source.mkdir(parents=True, exist_ok=True)
            reject_indirection(source, root)
            mounts.append((str(source), destination, read_only))
        return mounts

    def release(self, sandbox_id):
        # The upstream destroy path already reserves idle teardown and fences active holders.
        try:
            self.destroy(sandbox_id)
        except Exception:
            LOGGER.exception("A2 could not recycle the released sandbox %s", sandbox_id)


class TaskAioProvider(TaskDataSandboxProvider):
    def _get_extra_mounts(self, thread_id, *, user_id=None):
        mounts = super()._get_extra_mounts(thread_id, user_id=user_id)
        runner = Path(__file__).resolve().with_name("engine.py")
        return [*mounts, (str(runner), RUNNER_PATH, True)]
