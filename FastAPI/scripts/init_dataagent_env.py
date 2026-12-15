"""Create isolated DataAgent profiles without replacing existing credentials."""

import argparse
import os
from pathlib import Path
from secrets import token_hex
from string import Template

ROOT = Path(__file__).resolve().parents[1]


def create_once(path: Path, content: str) -> None:
    try:
        with open(
            path,
            "x",
            encoding="utf-8",
            opener=lambda path, flags: os.open(path, flags, 0o600),
        ) as target:
            target.write(content)
    except FileExistsError:
        print(f"Keeping {path.relative_to(ROOT)}")
    else:
        print(f"Created {path.relative_to(ROOT)}")


def deployment_profile() -> None:
    directory = ROOT / ".dataagent"
    directory.mkdir(exist_ok=True)
    database = "dataagent_p5_acceptance"
    password = token_hex(24)
    values = {
        "COMPOSE_PROJECT_NAME": "dataagent-p5-acceptance",
        "PROJECT_NAME": "DataAgent",
        "FIRST_SUPERUSER": "admin@example.com",
        "FIRST_SUPERUSER_PASSWORD": token_hex(24),
        "SECRET_KEY": token_hex(32),
        "MYSQL_DATABASE": database,
        "MYSQL_USER": database,
        "MYSQL_PASSWORD": password,
        "MYSQL_ROOT_PASSWORD": token_hex(24),
        "CONTAINER_DATABASE_URL": f"mysql+pymysql://{database}:{password}@db:3306/{database}?charset=utf8mb4",
        "BACKEND_HOST_PORT": "18005",
        "LOG_LEVEL": "INFO",
    }
    create_once(
        directory / "p5-deploy.env",
        "".join(f"{key}={value}\n" for key, value in values.items()),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--deployment",
        action="store_true",
        help="Create an isolated Compose deployment profile",
    )
    if parser.parse_args().deployment:
        deployment_profile()
        return
    template = Template((ROOT / ".env.example").read_text(encoding="utf-8"))
    for profile, filename, database, port in (
        ("dev", ".env.dataagent", "dataagent", 13307),
        ("test", ".env.test", "dataagent_test", 13308),
    ):
        content = template.substitute(
            profile=profile,
            filename=filename,
            database=database,
            port=port,
            db_password=token_hex(24),
            root_password=token_hex(24),
            admin_password=token_hex(24),
            secret_key=token_hex(32),
        )
        create_once(ROOT / filename, content)


if __name__ == "__main__":
    main()
