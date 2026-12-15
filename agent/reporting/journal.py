"""Owner-local P4 run binding, phase receipts and retirement fence."""

import base64
import json
import sqlite3
import stat
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path
from time import time

from .contracts import canonical, digest

MAX_REVISIONS = 20


def office_key(operation, revision):
    if type(revision) is not int or not 0 <= revision <= MAX_REVISIONS:
        raise ValueError("invalid_office_revision")
    return f"{operation}:{revision}" if revision else operation


def for_thread(thread_id, owner, *, create=False):
    from documents.extraction import _thread_path

    path = _thread_path(thread_id, owner, create=create).with_name("p4-report.sqlite3")
    try:
        info = path.lstat()
    except FileNotFoundError:
        if not create:
            raise
    else:
        reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        if reparse or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("invalid report storage")
    return Journal(path)


class Journal:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def transaction(self, *, read_only=False):
        uri = self.path.as_uri() + ("?mode=ro" if read_only else "?mode=rwc")
        with closing(sqlite3.connect(uri, uri=True, timeout=2, isolation_level=None)) as connection:
            connection.row_factory = sqlite3.Row
            try:
                connection.execute("BEGIN" if read_only else "BEGIN IMMEDIATE")
                if not read_only:
                    self._initialize(connection)
                yield connection
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    @staticmethod
    def _initialize(connection):
        connection.execute("""
            CREATE TABLE IF NOT EXISTS report_state (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                retired INTEGER NOT NULL DEFAULT 0,
                preparation BLOB,
                run_id TEXT,
                outcome BLOB
            )
        """)
        connection.execute("INSERT OR IGNORE INTO report_state (singleton) VALUES (1)")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS office_phase (
                operation TEXT PRIMARY KEY,
                request_sha256 TEXT NOT NULL,
                resource TEXT NOT NULL,
                started_at REAL NOT NULL,
                finished_at REAL,
                result BLOB,
                error TEXT
            )
        """)

    def prepare(self, packet):
        encoded = canonical(packet)
        with self.transaction() as db:
            state = db.execute("SELECT retired, preparation FROM report_state").fetchone()
            if state["preparation"] == encoded:
                return True
            if state["retired"] or state["preparation"] is not None:
                return False
            db.execute("UPDATE report_state SET preparation = ?", (encoded,))
            return True

    def retired(self):
        with self.transaction(read_only=True) as db:
            return bool(db.execute("SELECT retired FROM report_state").fetchone()["retired"])

    def verified_artifact(self, revision, expected):
        """Bind each review to the successful independent Office readback on this thread."""
        with self.transaction(read_only=True) as db:
            row = db.execute(
                "SELECT result FROM office_phase WHERE operation=? AND error IS NULL "
                "AND finished_at IS NOT NULL", (office_key("verify", revision),)
            ).fetchone()
        if not row:
            raise ValueError("missing_readback")
        proof = json.loads(row["result"])
        if proof.get("passed") is not True or proof["sha256"] != expected:
            raise ValueError("readback_mismatch")

    def require_material(self, revision, material, template):
        with self.transaction(read_only=True) as db:
            row = db.execute("SELECT result FROM office_phase WHERE operation=? AND error IS NULL "
                             "AND finished_at IS NOT NULL", (office_key("render", revision),)).fetchone()
        result = json.loads(row["result"]) if row else {}
        if result.get("material_sha256") != material or result.get("template_sha256") != template:
            raise ValueError("review_material_changed")

    def reviewed_file(self, revision):
        """Resolve only this thread's independently read-back candidate, never a path from the model."""
        render_key = office_key("render", revision)
        verify_key = office_key("verify", revision)
        with self.transaction(read_only=True) as db:
            rows = db.execute(
                "SELECT operation, result FROM office_phase WHERE operation IN (?, ?) "
                "AND error IS NULL AND finished_at IS NOT NULL",
                (render_key, verify_key),
            ).fetchall()
        packets = {r["operation"]: json.loads(r["result"]) for r in rows}
        render, proof = packets[render_key], packets[verify_key]
        raw = base64.b64decode(render["content_b64"], validate=True)
        if (proof.get("passed") is not True or render["format"] not in {"docx", "xlsx"}
                or proof["sha256"] != render["sha256"] or render["sha256"] != sha256(raw).hexdigest()):
            raise ValueError("unverified_report")
        return {"candidate." + render["format"]: raw}

    def writer_steps(self, before=0):
        """Office roles see prior version links, never the reviewer's raw draft or findings."""
        from business_context import step

        with self.transaction(read_only=True) as db:
            row = db.execute("SELECT preparation FROM report_state").fetchone()
            done = {r["operation"] for r in db.execute(
                "SELECT operation FROM office_phase WHERE finished_at IS NOT NULL AND error IS NULL"
            )}
        steps = []
        if row and row["preparation"]:
            payload = json.loads(row["preparation"]).get("payload", {})
            steps = (payload.get("writing") or {}).get("workflow_steps", [])
        for revision in range(before):
            n = revision + 1
            if office_key("render", revision) in done:
                parent = f"AUDIT-{n-1:02d}" if n > 1 else "CALC-01"
                steps.append(step("WRITE", n, "已提交", parent=parent))
            if office_key("verify", revision) in done:
                steps.append(step("OFFICE", n, "已回读", parent=f"WRITE-{n:02d}"))
            if f"review:report:{revision}" in done:
                steps.append(step("AUDIT", n, "已审阅", parent=f"WRITE-{n:02d}"))
        return steps

    def writer_notes(self):
        """Writer-only projection from this thread's immutable preparation."""
        with self.transaction(read_only=True) as db:
            row = db.execute("SELECT preparation FROM report_state").fetchone()
        if row and row["preparation"]:
            payload = json.loads(row["preparation"]).get("payload", {})
            return (payload.get("writing") or {}).get("analysis")
        return None

    def findings_for_revision(self, packet):
        """Only the exact assessment already saved for this thread can start a rewrite."""
        key = f"review:report:{packet['revision']}"
        expected = digest(packet | {"stage": "report"})
        with self.transaction(read_only=True) as db:
            row = db.execute(
                "SELECT result FROM office_phase WHERE operation=? AND request_sha256=? "
                "AND finished_at IS NOT NULL AND error IS NULL", (key, expected)
            ).fetchone()
        if not row:
            raise ValueError("review_receipt_missing")
        response = json.loads(row["result"])
        if (response["fingerprint"] != expected or response["mode"] != "deepseek"
                or response["result"].get("can_revise") is not True):
            raise ValueError("review_not_revisable")
        return response["result"]["items"]

    def reserve_model(self, run_id):
        with self.transaction() as db:
            state = db.execute("SELECT retired, preparation, run_id FROM report_state").fetchone()
            if state["retired"] or state["preparation"] is None or state["run_id"] is not None:
                return None
            db.execute("UPDATE report_state SET run_id = ?", (run_id,))
            return json.loads(state["preparation"])

    def finish_model(self, run_id, result, tokens, wall_ms, model_calls=1):
        with self.transaction() as db:
            state = db.execute("SELECT * FROM report_state").fetchone()
            if state["retired"] or state["run_id"] != run_id or state["outcome"] is not None:
                return False
            outcome = {
                "result": result, "model_calls": model_calls, "tokens": tokens, "wall_ms": wall_ms,
                "preparation_sha256": digest(json.loads(state["preparation"])),
            }
            db.execute("UPDATE report_state SET outcome = ?", (canonical(outcome),))
            return True

    def outcome(self, run_id):
        with self.transaction(read_only=True) as db:
            state = db.execute("SELECT run_id, outcome FROM report_state").fetchone()
            if state["run_id"] != run_id or state["outcome"] is None:
                return None
            return json.loads(state["outcome"])

    def reserve_office(self, operation, request_sha256, resource):
        with self.transaction() as db:
            phase = db.execute("SELECT * FROM office_phase WHERE operation = ?", (operation,)).fetchone()
            if phase is not None:
                if phase["request_sha256"] != request_sha256 or phase["resource"] != resource:
                    return "changed", None
                if phase["finished_at"] is None:
                    return "active", None
                if phase["error"] is not None:
                    return "failed", phase["error"]
                return "cached", json.loads(phase["result"])
            if operation.startswith(("render:", "verify:")):
                phase, number = operation.split(":")
                n = int(number)
                if n > 1:
                    previous = (
                        f"review:report:{n - 1}" if phase == "render" else office_key("render", n)
                    )
                    if not db.execute(
                        "SELECT 1 FROM office_phase WHERE operation=? AND finished_at IS NOT NULL AND error IS NULL",
                        (previous,),
                    ).fetchone():
                        return "out_of_order", None
            if db.execute("SELECT retired FROM report_state").fetchone()["retired"]:
                return "retired", None
            if db.execute("SELECT 1 FROM office_phase WHERE finished_at IS NULL").fetchone():
                return "active", None
            db.execute(
                "INSERT INTO office_phase (operation, request_sha256, resource, started_at) VALUES (?, ?, ?, ?)",
                (operation, request_sha256, resource, time()),
            )
            return "start", None

    def finish_office(self, operation, request_sha256, result, error):
        encoded = None if result is None else canonical(result)
        with self.transaction() as db:
            db.execute("""
                UPDATE office_phase SET finished_at = ?, result = ?, error = ?
                WHERE operation = ? AND request_sha256 = ? AND finished_at IS NULL
            """, (time(), encoded, error, operation, request_sha256))

    def retire(self):
        with self.transaction() as db:
            db.execute("UPDATE report_state SET retired = 1")
            return [dict(phase) for phase in db.execute(
                "SELECT resource, started_at, finished_at, error FROM office_phase",
            )]
