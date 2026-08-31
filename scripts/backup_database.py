#!/usr/bin/env python3
"""Run pg_dump from REPORTFLOW_DATABASE_URL without putting the password in argv."""

from __future__ import annotations

import argparse
import os
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse


class BackupCommandError(RuntimeError):
    pass


def _connection_args(database_url: str, output: Path) -> tuple[list[str], dict[str, str]]:
    normalized = database_url.strip()
    if normalized.startswith("postgresql+asyncpg://"):
        normalized = "postgresql://" + normalized.removeprefix("postgresql+asyncpg://")
    parsed = urlparse(normalized)
    if parsed.scheme not in {"postgresql", "postgres"} or not parsed.hostname:
        raise BackupCommandError("REPORTFLOW_DATABASE_URL 必须是 PostgreSQL URL")
    database = unquote(parsed.path.lstrip("/"))
    if not database:
        raise BackupCommandError("数据库 URL 缺少数据库名")
    query = parse_qs(parsed.query, keep_blank_values=True)
    unsupported = set(query) - {"ssl", "sslmode"}
    if unsupported:
        raise BackupCommandError("数据库 URL 包含不支持的 pg_dump 参数")
    if any(len(values) != 1 for values in query.values()):
        raise BackupCommandError("数据库 URL 包含重复连接参数")

    args = [
        "pg_dump",
        "--format=custom",
        "--no-password",
        "--file",
        str(output),
        "--host",
        parsed.hostname,
        "--port",
        str(parsed.port or 5432),
        "--dbname",
        database,
    ]
    if parsed.username:
        args.extend(("--username", unquote(parsed.username)))
    environment = os.environ.copy()
    if parsed.password is not None:
        environment["PGPASSWORD"] = unquote(parsed.password)
    if "ssl" in query and "sslmode" in query:
        raise BackupCommandError("数据库 URL 不能同时配置 ssl 和 sslmode")
    ssl_parameter = "ssl" if "ssl" in query else "sslmode"
    if ssl_parameter in query:
        sslmode = query[ssl_parameter][0]
        if sslmode not in {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}:
            raise BackupCommandError("数据库 URL 的 sslmode 无效")
        environment["PGSSLMODE"] = sslmode
    return args, environment


def run_backup(database_url: str, output: str | Path) -> Path:
    raw_output = Path(output)
    if raw_output.is_symlink():
        raise BackupCommandError("备份输出不能是符号链接")
    output_path = raw_output.resolve()
    if output_path.exists():
        raise BackupCommandError("备份输出已存在，拒绝覆盖")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    old_umask = os.umask(0o077)
    try:
        args, environment = _connection_args(database_url, output_path)
        try:
            subprocess.run(args, env=environment, check=True)
        except FileNotFoundError as exc:
            raise BackupCommandError("pg_dump 不可用") from exc
        except subprocess.CalledProcessError as exc:
            raise BackupCommandError("pg_dump 执行失败") from exc
    finally:
        os.umask(old_umask)
    output_path.chmod(0o600)
    return output_path


def _main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    database_url = os.environ.get("REPORTFLOW_DATABASE_URL", "")
    if not database_url:
        raise BackupCommandError("缺少 REPORTFLOW_DATABASE_URL")
    output = run_backup(database_url, args.output)
    print(f"DATABASE_BACKUP_CREATED output={output}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(_main())
    except BackupCommandError as exc:
        raise SystemExit(f"DATABASE_BACKUP_FAILED: {exc}")
