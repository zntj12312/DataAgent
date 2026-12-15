
"""Fixed AIO entry point for a validated upload basename and SHA-256."""

import json
from pathlib import Path
import re
import sys
from uuid import UUID

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "vendor")]

from documents.parser import WIRE_PREFIX, parse_document

BASENAME = re.compile(r"p1-([0-9a-f]{32})\.(csv|xlsx|docx|pdf|png|jpeg)")
DIGEST = re.compile(r"[0-9a-f]{64}")
UPLOADS = Path("/mnt/user-data/uploads")


def main():
    blocks = sys.argv[3:] == ["--blocks"]
    if (not blocks and len(sys.argv) != 3) or (match := BASENAME.fullmatch(sys.argv[1])) is None:
        return 2
    digest = sys.argv[2]
    if not DIGEST.fullmatch(digest):
        return 2
    document_id, document_type = match.groups()
    parser = parse_document
    if blocks:
        from documents.blocks import parse_blocks
        parser = parse_blocks
    parsed = parser(UPLOADS / match[0], str(UUID(hex=document_id)), document_type, digest)
    print(WIRE_PREFIX + json.dumps(parsed, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
