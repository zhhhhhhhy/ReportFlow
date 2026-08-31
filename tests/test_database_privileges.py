from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects.postgresql import dialect as postgresql_dialect

from reportflow.config import DatabaseMigrationSettings
from reportflow.db import (
    IDENTITY_PROVISIONER_TABLE_PRIVILEGE_POLICY,
    RUNTIME_TABLE_PRIVILEGE_POLICY,
    apply_database_role_grants,
    verify_identity_provisioner_database_privileges,
    verify_runtime_database_privileges,
)


class _ScalarResult:
    def __init__(self, value):
        self.value = value

    def scalar_one(self):
        return self.value


class _AsyncContext:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        return self.connection

    async def __aexit__(self, exc_type, exc, traceback):
        return False


class _PrivilegeConnection:
    def __init__(self, overrides=None, policy=None):
        self.overrides = overrides or {}
        self.policy = policy or RUNTIME_TABLE_PRIVILEGE_POLICY
        self.calls = []

    async def execute(self, statement, parameters=None):
        sql = str(statement)
        self.calls.append((sql, parameters))
        if "FROM pg_roles WHERE rolname = current_user" in sql:
            return _ScalarResult(self.overrides.get("role_attributes", False))
        if parameters is not None:
            key = (parameters["table_name"], parameters["privilege"])
            if key in self.overrides:
                return _ScalarResult(self.overrides[key])
            table_name = parameters["table_name"].removeprefix("public.")
            required, _forbidden = self.policy[table_name]
            return _ScalarResult(parameters["privilege"] in required)
        fixed = {
            "SELECT has_database_privilege(current_user, current_database(), 'CONNECT')": True,
            "SELECT has_database_privilege(current_user, current_database(), 'CREATE')": False,
            "SELECT has_database_privilege(current_user, current_database(), 'TEMPORARY')": False,
            "SELECT has_schema_privilege(current_user, 'public', 'USAGE')": True,
            "SELECT has_schema_privilege(current_user, 'public', 'CREATE')": False,
        }
        return _ScalarResult(self.overrides.get(sql, fixed[sql]))


class _PrivilegeEngine:
    def __init__(self, connection):
        self.connection = connection

    def connect(self):
        return _AsyncContext(self.connection)


class _GrantConnection:
    dialect = postgresql_dialect()

    def __init__(self, *, missing_role=None, current_role="reportflow_migration"):
        self.missing_role = missing_role
        self.current_role = current_role
        self.statements = []

    async def execute(self, statement, parameters=None):
        sql = str(statement)
        self.statements.append((sql, parameters))
        if sql == "SELECT current_user":
            return _ScalarResult(self.current_role)
        if sql == "SELECT current_database()":
            return _ScalarResult("reportflow")
        if "SELECT EXISTS" in sql:
            return _ScalarResult(parameters["role_name"] != self.missing_role)
        return _ScalarResult(None)


class _GrantEngine:
    def __init__(self, connection):
        self.connection = connection

    def begin(self):
        return _AsyncContext(self.connection)


def test_migration_settings_are_isolated_from_runtime_dependencies():
    settings = DatabaseMigrationSettings(
        REPORTFLOW_ENVIRONMENT="production",
        REPORTFLOW_DATABASE_URL=(
            "postgresql+asyncpg://migration:secret@db.example/reportflow"
            "?ssl=verify-full"
        ),
        _env_file=None,
    )

    assert settings.database_runtime_role == "reportflow_runtime"
    assert not hasattr(settings, "redis_url")
    assert not hasattr(settings, "s3_secret_access_key")
    assert not hasattr(settings, "oidc_issuer")


def test_migration_settings_reject_insecure_database_and_role_names():
    with pytest.raises(ValueError, match="ssl=verify-full"):
        DatabaseMigrationSettings(
            REPORTFLOW_ENVIRONMENT="production",
            REPORTFLOW_DATABASE_URL=(
                "postgresql+asyncpg://migration:secret@db.example/reportflow"
            ),
            _env_file=None,
        )
    with pytest.raises(ValueError, match="角色名"):
        DatabaseMigrationSettings(
            REPORTFLOW_DATABASE_RUNTIME_ROLE="unsafe-role;drop",
            _env_file=None,
        )
    with pytest.raises(ValueError, match="彼此不同"):
        DatabaseMigrationSettings(
            REPORTFLOW_DATABASE_RUNTIME_ROLE="same_role",
            REPORTFLOW_DATABASE_BACKUP_ROLE="same_role",
            _env_file=None,
        )
    with pytest.raises(ValueError, match="lock timeout"):
        DatabaseMigrationSettings(
            REPORTFLOW_DATABASE_MIGRATION_STATEMENT_TIMEOUT_MS=10_000,
            REPORTFLOW_DATABASE_MIGRATION_LOCK_TIMEOUT_MS=10_001,
            _env_file=None,
        )


def test_runtime_database_privilege_policy_accepts_exact_matrix():
    connection = _PrivilegeConnection()
    asyncio.run(verify_runtime_database_privileges(_PrivilegeEngine(connection)))

    table_checks = [parameters for _sql, parameters in connection.calls if parameters]
    expected_count = sum(
        len(required) + len(forbidden)
        for required, forbidden in RUNTIME_TABLE_PRIVILEGE_POLICY.values()
    )
    assert len(table_checks) == expected_count


def test_runtime_database_privilege_policy_rejects_owner_and_forbidden_dml():
    with pytest.raises(RuntimeError, match="高权限"):
        asyncio.run(
            verify_runtime_database_privileges(
                _PrivilegeEngine(_PrivilegeConnection({"role_attributes": True}))
            )
        )

    connection = _PrivilegeConnection(
        {("public.audit_events", "SELECT"): True}
    )
    with pytest.raises(RuntimeError, match="禁止的表权限"):
        asyncio.run(verify_runtime_database_privileges(_PrivilegeEngine(connection)))


def test_identity_provisioner_privilege_policy_accepts_only_lifecycle_dml():
    connection = _PrivilegeConnection(
        policy=IDENTITY_PROVISIONER_TABLE_PRIVILEGE_POLICY
    )
    asyncio.run(
        verify_identity_provisioner_database_privileges(
            _PrivilegeEngine(connection)
        )
    )
    table_checks = [parameters for _sql, parameters in connection.calls if parameters]
    expected_count = sum(
        len(required) + len(forbidden)
        for required, forbidden in IDENTITY_PROVISIONER_TABLE_PRIVILEGE_POLICY.values()
    )
    assert len(table_checks) == expected_count

    with pytest.raises(RuntimeError, match="禁止的表权限"):
        asyncio.run(
            verify_identity_provisioner_database_privileges(
                _PrivilegeEngine(
                    _PrivilegeConnection(
                        {("public.audit_events", "SELECT"): True},
                        policy=IDENTITY_PROVISIONER_TABLE_PRIVILEGE_POLICY,
                    )
                )
            )
        )
    with pytest.raises(RuntimeError, match="缺少必需的表权限"):
        asyncio.run(
            verify_identity_provisioner_database_privileges(
                _PrivilegeEngine(
                    _PrivilegeConnection(
                        {("public.memberships", "DELETE"): False},
                        policy=IDENTITY_PROVISIONER_TABLE_PRIVILEGE_POLICY,
                    )
                )
            )
        )


def test_grant_reconciliation_revokes_ambient_access_and_grants_exact_runtime_dml():
    connection = _GrantConnection()
    asyncio.run(
        apply_database_role_grants(
            _GrantEngine(connection),
            runtime_role="reportflow_runtime",
            identity_provisioner_role="reportflow_provisioner",
            backup_role="reportflow_backup",
        )
    )
    statements = "\n".join(sql for sql, _parameters in connection.statements)

    assert 'REVOKE CREATE, TEMPORARY ON DATABASE "reportflow" FROM PUBLIC' in statements
    assert 'REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM "reportflow_runtime"' in statements
    assert 'GRANT INSERT ON TABLE public."audit_events" TO "reportflow_runtime"' in statements
    assert 'GRANT SELECT ON TABLE public."audit_events" TO "reportflow_runtime"' not in statements
    assert 'GRANT SELECT, INSERT, UPDATE ON TABLE public."tenants" TO "reportflow_provisioner"' in statements
    assert 'GRANT SELECT, INSERT, UPDATE ON TABLE public."users" TO "reportflow_provisioner"' in statements
    assert 'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public."memberships" TO "reportflow_provisioner"' in statements
    assert 'GRANT INSERT ON TABLE public."audit_events" TO "reportflow_provisioner"' in statements
    assert 'GRANT SELECT ON TABLE public."audit_events" TO "reportflow_provisioner"' not in statements


def test_grant_reconciliation_fails_closed_for_missing_or_reused_role():
    with pytest.raises(RuntimeError, match="角色不存在"):
        asyncio.run(
            apply_database_role_grants(
                _GrantEngine(_GrantConnection(missing_role="reportflow_backup")),
                runtime_role="reportflow_runtime",
                identity_provisioner_role="reportflow_provisioner",
                backup_role="reportflow_backup",
            )
        )
    with pytest.raises(RuntimeError, match="不能复用"):
        asyncio.run(
            apply_database_role_grants(
                _GrantEngine(_GrantConnection(current_role="reportflow_runtime")),
                runtime_role="reportflow_runtime",
                identity_provisioner_role="reportflow_provisioner",
                backup_role="reportflow_backup",
            )
        )



def test_migration_entrypoint_upgrades_before_reconciling_grants(monkeypatch, capsys):
    from scripts import migrate_database

    calls = []
    settings = SimpleNamespace()
    monkeypatch.setattr(
        migrate_database,
        "DatabaseMigrationSettings",
        lambda: settings,
    )
    monkeypatch.setattr(
        migrate_database.command,
        "upgrade",
        lambda config, target: calls.append(("upgrade", target)),
    )

    async def fake_apply_grants(received):
        assert received is settings
        calls.append(("grants", None))

    monkeypatch.setattr(migrate_database, "apply_grants", fake_apply_grants)

    assert migrate_database.main() == 0
    assert calls == [("upgrade", "head"), ("grants", None)]
    assert capsys.readouterr().out.strip() == "DATABASE_MIGRATION_AND_GRANTS_OK"


def test_migration_entrypoint_redacts_failures(monkeypatch, capsys):
    from scripts import migrate_database

    monkeypatch.setattr(
        migrate_database,
        "DatabaseMigrationSettings",
        lambda: SimpleNamespace(),
    )

    def fail_upgrade(config, target):
        raise RuntimeError("postgresql://owner:secret-value@db.example/reportflow")

    monkeypatch.setattr(migrate_database.command, "upgrade", fail_upgrade)

    assert migrate_database.main() == 1
    output = capsys.readouterr().out.strip()
    assert output == "DATABASE_MIGRATION_FAILED type=RuntimeError"
    assert "secret-value" not in output
