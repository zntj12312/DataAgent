"""Shared ledger locking and retirement guard for the old A3.1 Gateway."""

from contextlib import contextmanager

from launch import LEGACY_GATEWAY_MESSAGE, ROOT

from .configuration import ConfigError

CONTROL = ROOT / ".runtime" / "a31-deepseek"


def environment(state, args, gateway_token, settings, ledger_path):
    raise RuntimeError(LEGACY_GATEWAY_MESSAGE)


@contextmanager
def ledger_owner(path):
    import msvcrt

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('ab+') as stream:
        stream.seek(0, 2)
        if stream.tell() == 0:
            stream.write(b'0')
            stream.flush()
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise ConfigError('另一个 A3.1 真实模型会话仍在运行。') from None
        try:
            yield
        finally:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)



if __name__ == "__main__":
    raise SystemExit(LEGACY_GATEWAY_MESSAGE)
