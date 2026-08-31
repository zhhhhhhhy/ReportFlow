#!/usr/bin/env python3
"""Fail if a high-confidence API key or non-empty secret assignment is committed."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP_PARTS = {".git", ".venv", "__pycache__", ".pytest_cache"}
ASSIGNMENT = re.compile(
    r"(?i)^(?:DEEPSEEK_API_KEY|REPORTFLOW_S3_SECRET_ACCESS_KEY)[ \t]*=[ \t]*(.*)$"
)
PLACEHOLDERS = {"", "reportflow-dev-only", "managed-by-secret-manager"}
TOKEN_PATTERN = re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")



def main() -> int:
    findings: list[str] = []
    for path in ROOT.rglob("*"):
        if not path.is_file() or any(part in SKIP_PARTS for part in path.parts):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if TOKEN_PATTERN.search(text):
            findings.append(str(path.relative_to(ROOT)))
            continue
        if any(
            (match := ASSIGNMENT.match(line)) is not None
            and match.group(1).strip().strip('\"\'') not in PLACEHOLDERS
            and len(match.group(1).strip()) >= 8
            for line in text.splitlines()
        ):
            findings.append(str(path.relative_to(ROOT)))
    if findings:
        print("Potential secret material found:")
        print("\n".join(sorted(findings)))
        return 1
    print("NO_LITERAL_SECRETS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
