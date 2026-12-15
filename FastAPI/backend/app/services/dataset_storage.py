"""Local storage for CSV data identified by its owner and dataset UUIDs."""

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import BinaryIO
from uuid import UUID

COPY_CHUNK_SIZE = 1024 * 1024


class UploadTooLarge(ValueError):
    """The file exceeded the configured byte limit during copying."""


def is_regular_file(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or is_reparse_point(info):
        raise OSError("Dataset storage entries must be regular files")
    return True


def is_reparse_point(info: os.stat_result) -> bool:
    return bool(
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def read_bounded(path: Path, max_bytes: int) -> bytes:
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or is_reparse_point(before):
        raise OSError("Storage entries must be regular files")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as source:
        opened = os.fstat(source.fileno())
        if (opened.st_dev, opened.st_ino) != (
            before.st_dev,
            before.st_ino,
        ) or opened.st_nlink != 1:
            raise OSError("Storage entry changed or contains another link")
        result = source.read(max_bytes + 1)
    if len(result) > max_bytes:
        raise UploadTooLarge
    return result


@dataclass(frozen=True)
class DatasetFile:
    live: Path
    key: str

    @property
    def tombstone(self) -> Path:
        return self.live.with_name(f".{self.live.name}.deleting")

    @contextmanager
    def stage_upload(
        self, source: BinaryIO, max_bytes: int, *, attempt: str = ""
    ) -> Iterator[tuple[Path, int]]:
        self.live.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        size = 0
        try:
            with NamedTemporaryFile(
                dir=self.live.parent,
                prefix=f".{self.live.stem}.upload-{attempt}",
                delete=False,
            ) as target:
                temporary = Path(target.name)
                while chunk := source.read(min(COPY_CHUNK_SIZE, max_bytes - size + 1)):
                    size += len(chunk)
                    if size > max_bytes:
                        raise UploadTooLarge
                    target.write(chunk)
            yield temporary, size
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def publish(self, temporary: Path) -> None:
        # Both entries are in the same directory. Linking creates the target
        # atomically and fails if an entry already exists.
        os.link(temporary, self.live)

    def discard_upload(self) -> None:
        self.live.unlink(missing_ok=True)

    def readable_path(self) -> Path:
        if is_regular_file(self.live):
            return self.live
        if is_regular_file(self.tombstone):
            return self.tombstone
        raise FileNotFoundError

    def stage_delete(self) -> None:
        has_live = is_regular_file(self.live)
        has_tombstone = is_regular_file(self.tombstone)
        if has_live and has_tombstone:
            raise OSError("Dataset has two storage entries")
        if has_live:
            self.live.rename(self.tombstone)

    def restore_delete(self) -> None:
        if is_regular_file(self.tombstone):
            if is_regular_file(self.live):
                raise OSError("Cannot restore over an existing dataset")
            self.tombstone.rename(self.live)

    def finish_delete(self) -> None:
        self.tombstone.unlink(missing_ok=True)


def owned_file(root: Path, owner_id: UUID, object_id: UUID, suffix: str) -> DatasetFile:
    root = root.resolve()
    directory = root / str(owner_id)
    if directory.resolve() != directory:
        raise OSError("Owner directory must be inside its storage root")
    try:
        info = directory.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISDIR(info.st_mode) or is_reparse_point(info):
            raise OSError("Owner directory must be a regular directory")
    name = f"{object_id}{suffix}"
    return DatasetFile(directory / name, f"{owner_id}/{name}")


class LocalDatasetStorage:
    def __init__(self, root: Path) -> None:
        self.root = root

    def dataset(self, owner_id: UUID, dataset_id: UUID) -> DatasetFile:
        return owned_file(self.root, owner_id, dataset_id, ".csv")
