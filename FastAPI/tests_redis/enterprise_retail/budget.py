"""Read-only preflight for this particular offline case. Do not instantiate Ledger or load dotenv."""
import ast
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys


def caps(file):
    assignments = {}
    for stmt in ast.parse(file.read_text(encoding="utf-8")).body:
        if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Constant):
            assignments[stmt.targets[0].id] = stmt.value.value
    return assignments


def check(agent):
    transport = caps(agent / "model_client/transport.py")
    settings = caps(agent / "model_client/configuration.py")
    assert settings["MODEL_OUTPUT_LIMIT"] == 393216
    assert transport["A5_EVALUATION_SCOPE"] == "a5-evaluation"
    ledger = (agent / ".runtime/a31-deepseek/budget.sqlite3").resolve()
    with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        anchor = db.execute("select first_attempt_after from budget_scopes where name='a5-evaluation'").fetchone()[0]

        def count(where, params=()):
            cursor = db.execute("""select count(*) requests, sum(usage_known) confirmed,
                 sum(input_tokens) input_tokens, sum(cache_hit_tokens) hits, sum(output_tokens) output_tokens,
                 sum(case when usage_known then charged_microyuan else 0 end) known_microyuan,
                 sum(case when not usage_known then charged_microyuan else 0 end) held_microyuan
                 from attempts where """ + where, params)
            return dict(zip((name[0] for name in cursor.description), cursor.fetchone(), strict=True))

        result = {"initial": count("id<=151"), "prior_demo": count("id between 152 and 156"),
                  "previous_native": count("id between 157 and 199"), "all": count("1=1"),
                  "scope": count("scope='a5-evaluation' and id>?", (anchor,)),
                  "unconfirmed": db.execute("select id,status,charged_microyuan from attempts where not usage_known").fetchall()}
        stops = db.execute(
            "SELECT id,status FROM attempts WHERE scope=? AND status IN ('http_402','input_bound_exceeded') ORDER BY id",
            (transport["RETAIL_SCOPE"],)
        ).fetchall()
    result.update(local_spending_limit_microyuan=None, retail_stops=stops,
                  budget_allows_first_request=not stops, output_cap=settings["MODEL_OUTPUT_LIMIT"])
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    check(Path(sys.argv[1]))
