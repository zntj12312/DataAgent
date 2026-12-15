"""Acceptance-only SQLite write timings for the frozen Gateway subprocess."""

import json
import sqlite3
from time import perf_counter, time

from aiosqlite import Connection

_execute = Connection._execute
WRITES = {"INSERT", "UPDATE", "DELETE", "REPLACE", "BEGIN", "CREATE", "DROP"}


async def timed_execute(self, function, *args, **kwargs):
    name = getattr(function, "__name__", "")
    if (
        name in {"execute", "executemany"}
        and args
        and isinstance(args[0], str)
        and args[0].strip()
    ):
        operation = args[0].split(maxsplit=1)[0].upper()
    else:
        operation = "COMMIT" if name == "commit" else ""
    if operation not in WRITES and operation != "COMMIT":
        return await _execute(self, function, *args, **kwargs)
    start = perf_counter()
    locked = False
    try:
        return await _execute(self, function, *args, **kwargs)
    except sqlite3.OperationalError as error:
        locked = "locked" in str(error).lower() or "busy" in str(error).lower()
        raise
    finally:
        print(
            "R5_SQLITE "
            + json.dumps(
                {
                    "at": time(),
                    "elapsed_ms": round((perf_counter() - start) * 1000, 3),
                    "locked": locked,
                    "operation": operation,
                }
            ),
            flush=True,
        )


Connection._execute = timed_execute
print("R5_SQLITE_PROBE_READY", flush=True)
