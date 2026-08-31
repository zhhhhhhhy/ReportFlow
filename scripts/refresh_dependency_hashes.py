#!/usr/bin/env python3
"""Verify or refresh wheel-only SHA-256 hashes in ReportFlow lock files."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
LOCK_FILES = (
    ROOT / "requirements.lock",
    ROOT / "requirements-test.lock",
    ROOT / "requirements-build.lock",
)
EXACT_REQUIREMENT = re.compile(
    r"\A([A-Za-z0-9_.-]+)==([A-Za-z0-9][A-Za-z0-9.!+_-]*)\Z"
)
HASH_OPTION = re.compile(r"\A--hash=sha256:([0-9a-f]{64})\Z")
PYPI_HOST = "pypi.org"
MAX_METADATA_BYTES = 16 * 1024 * 1024


class LockError(RuntimeError):
    pass


def parse_lock(path: Path, *, require_hashes: bool = True) -> list[tuple[str, str, tuple[str, ...]]]:
    logical_lines: list[str] = []
    current = ""
    for number, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith(("-r", "--requirement", "--index-url", "--extra-index-url")):
            raise LockError(f"{path.name}:{number}: lock directives are forbidden")
        continued = stripped.endswith("\\")
        fragment = stripped[:-1].strip() if continued else stripped
        current = f"{current} {fragment}".strip()
        if not continued:
            logical_lines.append(current)
            current = ""
    if current:
        raise LockError(f"{path.name}: unterminated requirement continuation")

    parsed: list[tuple[str, str, tuple[str, ...]]] = []
    seen_names: set[str] = set()
    for logical in logical_lines:
        tokens = logical.split()
        match = EXACT_REQUIREMENT.fullmatch(tokens[0]) if tokens else None
        if match is None:
            raise LockError(f"{path.name}: requirement is not exact-pinned")
        name, version = match.groups()
        normalized_name = re.sub(r"[-_.]+", "-", name).lower()
        if normalized_name in seen_names:
            raise LockError(f"{path.name}: duplicate requirement {name}")
        seen_names.add(normalized_name)
        hashes: list[str] = []
        for token in tokens[1:]:
            hash_match = HASH_OPTION.fullmatch(token)
            if hash_match is None:
                raise LockError(f"{path.name}: unsupported lock token")
            hashes.append(hash_match.group(1))
        if require_hashes and not hashes:
            raise LockError(f"{path.name}: requirement lacks sha256 wheel hashes")
        if len(hashes) != len(set(hashes)):
            raise LockError(f"{path.name}: duplicate sha256 hash")
        parsed.append((name, version, tuple(hashes)))
    if not parsed:
        raise LockError(f"{path.name}: lock file is empty")
    return parsed


def _fetch_wheel_hashes(name: str, version: str) -> tuple[str, str, tuple[str, ...]]:
    url = f"https://{PYPI_HOST}/pypi/{quote(name, safe='')}/{quote(version, safe='')}/json"
    request = Request(url, headers={"User-Agent": "reportflow-lock-refresh/1"})
    try:
        with urlopen(request, timeout=20) as response:  # noqa: S310 - fixed HTTPS host
            final = urlparse(response.geturl())
            if final.scheme != "https" or final.hostname != PYPI_HOST:
                raise LockError(f"unexpected metadata redirect for {name}")
            content_length = response.headers.get("Content-Length")
            if content_length and int(content_length) > MAX_METADATA_BYTES:
                raise LockError(f"metadata too large for {name}")
            encoded = response.read(MAX_METADATA_BYTES + 1)
    except LockError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise LockError(f"failed to fetch metadata for {name}=={version}") from exc
    if len(encoded) > MAX_METADATA_BYTES:
        raise LockError(f"metadata too large for {name}")
    try:
        payload = json.loads(encoded)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LockError(f"invalid metadata for {name}=={version}") from exc
    if str(payload.get("info", {}).get("version")) != version:
        raise LockError(f"metadata version mismatch for {name}=={version}")
    hashes = sorted(
        {
            item.get("digests", {}).get("sha256")
            for item in payload.get("urls", [])
            if isinstance(item, dict)
            and item.get("packagetype") == "bdist_wheel"
            and not item.get("yanked", False)
            and isinstance(item.get("filename"), str)
            and item["filename"].endswith(".whl")
            and HASH_OPTION.fullmatch(
                f"--hash=sha256:{item.get('digests', {}).get('sha256', '')}"
            )
        }
    )
    if not hashes:
        raise LockError(f"no non-yanked wheels for {name}=={version}")
    return name, version, tuple(hashes)


def _render_lock(path: Path, records: list[tuple[str, str, tuple[str, ...]]]) -> str:
    kind = {
        "requirements.lock": "runtime",
        "requirements-test.lock": "test-only",
        "requirements-build.lock": "PEP 517 build backend",
    }[path.name]
    lines = [
        f"# ReportFlow {kind} lock for wheel-only, hash-verified installation.",
        "# Generated by scripts/refresh_dependency_hashes.py from official PyPI metadata.",
        "# Review version changes separately; this command refreshes hashes for existing pins.",
    ]
    for name, version, hashes in records:
        lines.append(f"{name}=={version} \\")
        for index, digest in enumerate(hashes):
            suffix = " \\" if index < len(hashes) - 1 else ""
            lines.append(f"    --hash=sha256:{digest}{suffix}")
    return "\n".join(lines) + "\n"


def refresh_lock(path: Path) -> None:
    pins = parse_lock(path, require_hashes=False)
    with ThreadPoolExecutor(max_workers=8) as executor:
        refreshed = list(
            executor.map(
                lambda item: _fetch_wheel_hashes(item[0], item[1]),
                pins,
            )
        )
    rendered = _render_lock(path, refreshed)
    temporary = path.with_suffix(path.suffix + ".tmp")
    if temporary.exists() or temporary.is_symlink():
        raise LockError(f"temporary lock path already exists: {temporary.name}")
    try:
        temporary.write_text(rendered, encoding="utf-8")
        parse_lock(temporary)
        temporary.replace(path)
    finally:
        if temporary.exists():
            temporary.unlink()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write",
        action="store_true",
        help="refresh wheel hashes for the existing exact version pins from official PyPI",
    )
    args = parser.parse_args()
    try:
        if args.write:
            for path in LOCK_FILES:
                refresh_lock(path)
        for path in LOCK_FILES:
            parse_lock(path)
    except (LockError, OSError) as exc:
        print(f"DEPENDENCY_HASH_LOCK_FAILED type={type(exc).__name__}")
        return 1
    print("DEPENDENCY_HASH_LOCK_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
