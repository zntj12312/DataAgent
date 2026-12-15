"""Generate a private Redis profile without replacing existing credentials."""

import argparse
import os
import re
from hashlib import sha256
from pathlib import Path
from secrets import token_hex

ROOT = Path(__file__).resolve().parents[1]
NAMESPACE = re.compile(r"[a-z][a-z0-9_-]{0,31}")
APP_AREAS = ("infra", "rate", "progress")
# Kombu's direct queues and Redis ACK emulation. Remote control, gossip and
# events are disabled, so the broker role has no channel permissions.
BROKER_COMMANDS = (
    "+hello +multi +exec +discard +watch +unwatch +lpush +rpush +lpop +rpop "
    "+brpop +llen +sadd +smembers +srem +hset +hget +hdel +zadd +zrem +zrange "
    "+evalsha +script|exists +script|load"
)


RATE_COMMANDS = (
    "+eval +time +type +zscore +zcount +zrange +zremrangebyscore +zadd +pexpire"
)
PROGRESS_COMMANDS = (
    "+eval +time +type +xadd +xread +xrange +xrevrange +pexpireat "
    "+zadd +zcard +zscore +zremrangebyscore"
)


def rate_selector(namespace: str) -> str:
    return f"(~dataagent:{namespace}:v1:rate:* {RATE_COMMANDS})"


def progress_selector(namespace: str) -> str:
    return f"(~dataagent:{namespace}:v1:progress:* {PROGRESS_COMMANDS})"


def _write(path: Path, content: str, mode: int = 0o600) -> None:
    with open(
        path,
        "x",
        encoding="utf-8",
        newline="\n",
        opener=lambda path, flags: os.open(path, flags, mode),
    ) as target:
        target.write(content)


def create_profile(directory: Path, namespace: str) -> None:
    if not NAMESPACE.fullmatch(namespace):
        raise ValueError("Invalid Redis namespace")

    directory.mkdir(mode=0o700)
    app, broker, health = (token_hex(24) for _ in range(3))
    app_hash, broker_hash, health_hash = (
        sha256(secret.encode("ascii")).hexdigest() for secret in (app, broker, health)
    )
    prefix = f"dataagent:{namespace}:v1:"
    app_keys = " ".join(f"~{prefix}{area}:*" for area in APP_AREAS)
    access = (
        "+ping +select +client|id +get +set +del +exists +expire +pexpire +ttl +pttl"
    )

    # Files mounted as Compose secrets must also be readable by Redis and the probe.
    # On POSIX the containing directory is owner-only.
    _write(
        directory / "users.acl",
        "user default reset off\n"
        f"user dataagent_app on #{app_hash} {app_keys} {access} "
        f"{rate_selector(namespace)} {progress_selector(namespace)}\n"
        f"user dataagent_broker on #{broker_hash} ~{prefix}broker:* {access} {BROKER_COMMANDS}\n"
        f"user dataagent_health on #{health_hash} +ping\n",
        0o644,
    )
    _write(directory / "health-password", f"{health}\n", 0o644)
    _write(directory / "broker.env", f"REDIS_BROKER_PASSWORD={broker}\n")
    _write(
        directory / "compose.env",
        "REDIS_ENABLED=true\n"
        f"REDIS_NAMESPACE={namespace}\n"
        f"REDIS_APP_PASSWORD={app}\n"
        f'REDIS_ACL_FILE="{(directory / "users.acl").resolve().as_posix()}"\n'
        f'REDIS_HEALTH_PASSWORD_FILE="{(directory / "health-password").resolve().as_posix()}"\n',
    )


def upgrade_rate_acl(directory: Path, namespace: str) -> Path:
    source = directory / "users.acl"
    lines = source.read_text(encoding="utf-8").splitlines()
    app_rows = [
        index
        for index, line in enumerate(lines)
        if line.startswith("user dataagent_app ")
    ]
    if len(app_rows) != 1:
        raise ValueError("Expected one generated application account")
    index = app_rows[0]
    tokens = lines[index].split()
    if f"~dataagent:{namespace}:v1:rate:*" not in tokens:
        raise ValueError("Profile namespace does not match the existing ACL")
    selector = rate_selector(namespace)
    if " " + selector in lines[index]:
        return source
    if "(" in lines[index].replace(" " + progress_selector(namespace), "", 1):
        raise ValueError("Existing custom selectors require an explicit ACL review")
    lines[index] += " " + selector
    target = directory / "users-r2.acl"
    _write(target, "\n".join(lines) + "\n", 0o644)
    return target


def upgrade_broker_acl(directory: Path, namespace: str) -> Path:
    source = directory / "users-r2.acl"
    if not source.exists():
        source = directory / "users.acl"
    lines = source.read_text(encoding="utf-8").splitlines()
    broker_rows = [
        index
        for index, line in enumerate(lines)
        if line.startswith("user dataagent_broker ")
    ]
    if len(broker_rows) != 1:
        raise ValueError("Expected one generated broker account")
    index = broker_rows[0]
    tokens = lines[index].split()
    if f"~dataagent:{namespace}:v1:broker:*" not in tokens:
        raise ValueError("Profile namespace does not match the existing ACL")
    if lines[index].endswith(" " + BROKER_COMMANDS):
        return source
    if "&" in lines[index] or "(" in lines[index]:
        raise ValueError("Existing custom broker ACL requires explicit review")
    lines[index] += " " + BROKER_COMMANDS
    target = directory / "users-r3.acl"
    _write(target, "\n".join(lines) + "\n", 0o644)
    return target


def upgrade_progress_acl(directory: Path, namespace: str) -> Path:
    source = next(
        (
            directory / name
            for name in ("users-r3.acl", "users-r2.acl")
            if (directory / name).exists()
        ),
        directory / "users.acl",
    )
    lines = source.read_text(encoding="utf-8").splitlines()
    app_rows = [
        i for i, line in enumerate(lines) if line.startswith("user dataagent_app ")
    ]
    if len(app_rows) != 1:
        raise ValueError("Expected one generated application account")
    index = app_rows[0]
    if f"~dataagent:{namespace}:v1:progress:*" not in lines[index].split():
        raise ValueError("Profile namespace does not match the existing ACL")
    selector = progress_selector(namespace)
    if " " + selector in lines[index]:
        return source
    lines[index] += " " + selector
    target = directory / "users-r4.acl"
    _write(target, "\n".join(lines) + "\n", 0o644)
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", default="local")
    parser.add_argument(
        "--upgrade-rate-acl",
        action="store_true",
        help="Create a separate R2 ACL for an existing R1 profile",
    )
    parser.add_argument(
        "--upgrade-broker-acl",
        action="store_true",
        help="Create a separate R3 broker ACL for an existing profile",
    )
    parser.add_argument("--upgrade-progress-acl", action="store_true")
    args = parser.parse_args()
    if (
        sum((args.upgrade_rate_acl, args.upgrade_broker_acl, args.upgrade_progress_acl))
        > 1
    ):
        parser.error("Select one ACL upgrade at a time.")
    if not NAMESPACE.fullmatch(args.namespace):
        parser.error("Use a lowercase Redis namespace of up to 32 characters.")
    parent = ROOT / ".dataagent"
    parent.mkdir(exist_ok=True)
    directory = parent / f"redis-{args.namespace}"
    if args.upgrade_progress_acl:
        try:
            target = upgrade_progress_acl(directory, args.namespace)
        except FileExistsError:
            parser.exit(1, "Keeping the existing users-r4.acl file.\n")
        except (OSError, ValueError):
            parser.exit(1, "Could not prepare the R4 ACL from the existing profile.\n")
        print(f"Redis progress ACL ready at {target.relative_to(ROOT)}.")
        return
    if args.upgrade_broker_acl:
        try:
            target = upgrade_broker_acl(directory, args.namespace)
        except FileExistsError:
            parser.exit(1, "Keeping the existing users-r3.acl file.\n")
        except (OSError, ValueError):
            parser.exit(1, "Could not prepare the R3 ACL from the existing profile.\n")
        print(f"Redis broker ACL ready at {target.relative_to(ROOT)}.")
        return
    if args.upgrade_rate_acl:
        try:
            target = upgrade_rate_acl(directory, args.namespace)
        except FileExistsError:
            parser.exit(1, "Keeping the existing users-r2.acl file.\n")
        except (OSError, ValueError):
            parser.exit(1, "Could not prepare the R2 ACL from the existing profile.\n")
        print(f"Redis ACL ready at {target.relative_to(ROOT)}.")
        return
    try:
        create_profile(directory, args.namespace)
    except FileExistsError:
        parser.exit(
            1, f"Keeping the existing Redis profile at {directory.relative_to(ROOT)}.\n"
        )
    print(f"Created Redis profile at {directory.relative_to(ROOT)}.")


if __name__ == "__main__":
    main()
