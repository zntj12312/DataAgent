"""Offline negative controls on real parse blocks. No baseline file, model service or database."""

import copy
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT.parent / "agent")]

from types import SimpleNamespace as Row

from app.schemas.workflow_documents import DocumentParseResult
from app.services.document_evidence import EvidenceError
from app.services.source_discovery import build, packet, wire

PARSE = """
import sys,json,hashlib,uuid
from pathlib import Path
sys.path[:0]=["/opt/dataagent-p1", "/opt/dataagent-p1/vendor"]
from documents.blocks import parse_blocks
for f in sorted(Path("/inputs").iterdir()):
    doc=parse_blocks(f,str(uuid.uuid4()),f.suffix[1:],hashlib.sha256(f.read_bytes()).hexdigest())
    print(json.dumps(doc,ensure_ascii=False,separators=(',',':')))
"""


def controls(docs):
    inputs = [
        (
            Row(input_sha256=d.document_metadata["sha256"]),
            Row(
                id=d.document_id,
                sha256=d.document_metadata["sha256"],
                file_name=str(d.document_id),
            ),
        )
        for d in docs
    ]
    raw = packet(docs, inputs)
    assert len(raw["files"]) == 8 and len(raw["tables"]) >= 4
    assert all(
        t["positions"] and len(t["rows"]) == len(t["positions"])
        for t in raw["tables"].values()
    )
    assert all(s["location"] for s in raw["sections"].values())
    version = uuid4()
    baseline = build(raw, version)
    main = baseline["review"]["primary"]
    assert not baseline["review"]["blockers"] and len(baseline["lineage"]) == len(
        raw["tables"][main]["rows"]
    )
    from tempfile import TemporaryDirectory

    from app.services.dataset_storage import owned_file
    from app.services.workflow_storage import ARTIFACT_LIMIT, checked_bytes

    frozen = sha256(wire(baseline)).hexdigest()
    for mutation in (
        "block_hash",
        "block_order",
        "manifest",
        "file_hash",
        "changed_input",
    ):
        altered = copy.deepcopy(docs)
        d = next(doc for doc in altered if doc.document_type == "csv")
        t = next(iter(d.document_metadata["tables"].values()))
        if mutation == "block_hash":
            t["blocks"][0]["rows"][0][0] = "altered"
        elif mutation == "block_order":
            t["blocks"][0]["start"] += 1
        elif mutation == "manifest":
            t["count"] += 1
        elif mutation == "file_hash":
            d.document_metadata["sha256"] = "f" * 64
        else:
            d.sections.clear()
            t["blocks"][0]["rows"][0][0] = "changed"
            t["blocks"][0]["sha256"] = sha256(wire(t["blocks"][0]["rows"])).hexdigest()
        try:
            candidate = build(packet(altered, inputs), version)
            with TemporaryDirectory() as folder:
                item = owned_file(Path(folder), uuid4(), uuid4(), ".json")
                item.live.parent.mkdir(parents=True, exist_ok=True)
                item.live.write_bytes(wire(candidate))
                checked_bytes(item, frozen, ARTIFACT_LIMIT)
        except (EvidenceError, ValueError) as exc:
            print(mutation, str(exc))
        else:
            raise AssertionError(mutation)


if __name__ == "__main__":
    inputs = (Path(sys.argv[1]) / "inputs").resolve()
    assert len(list(inputs.iterdir())) == 8 and all(
        f.is_file()
        and not f.is_symlink()
        and f.suffix in {".docx", ".pdf", ".xlsx", ".csv"}
        for f in inputs.iterdir()
    )
    output = subprocess.check_output(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--memory",
            "768m",
            "--cpus",
            "1",
            "--mount",
            f"type=bind,src={inputs},dst=/inputs,readonly",
            "--entrypoint",
            "python3",
            "dataagent-context-stack:local",
            "-I",
            "-B",
            "-c",
            PARSE,
        ],
        timeout=90,
    )
    controls(
        [DocumentParseResult.model_validate_json(line) for line in output.splitlines()]
    )
