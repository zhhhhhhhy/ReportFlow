from __future__ import annotations

import asyncio
import sys

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError

from reportflow.auth import Principal
from reportflow.db import (
    AuditEvent,
    Base,
    Membership,
    Tenant,
    User,
    create_engine_and_session,
)
from reportflow.repositories import IdentityNotProvisioned, IdentityRepository
from scripts import provision_identity as identity_command
from scripts.provision_identity import provision_identity, revoke_identity


async def _create_database(database_url: str) -> None:
    engine, _session_factory = create_engine_and_session(database_url)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    await engine.dispose()


def test_provision_identity_is_idempotent_updates_role_and_audits(tmp_path):
    async def scenario() -> None:
        database_url = f"sqlite+aiosqlite:///{tmp_path / 'identity.db'}"
        await _create_database(database_url)

        created = await provision_identity(
            database_url,
            tenant_id="tenant-a",
            tenant_name="Tenant A",
            subject="oidc-subject",
            email="user@example.com",
            role="member",
            request_id="approval-1",
        )
        updated = await provision_identity(
            database_url,
            tenant_id="tenant-a",
            tenant_name="Tenant A",
            subject="oidc-subject",
            email="user@example.com",
            role="editor",
            request_id="approval-2",
        )

        engine, session_factory = create_engine_and_session(database_url)
        async with session_factory() as session:
            tenant = await session.get(Tenant, "tenant-a")
            result = await session.execute(
                select(User).where(User.subject == "oidc-subject")
            )
            user = result.scalar_one()
            membership = await session.get(Membership, ("tenant-a", user.id))
            first_audit = (
                await session.execute(
                    select(AuditEvent).where(AuditEvent.request_id == "approval-1")
                )
            ).scalar_one()
            second_audit = (
                await session.execute(
                    select(AuditEvent).where(AuditEvent.request_id == "approval-2")
                )
            ).scalar_one()
            assert tenant is not None
            assert membership is not None
            assert membership.role == "editor"
            assert created.changed is True
            assert created.action == "identity.membership.provisioned"
            assert updated.changed is True
            assert updated.action == "identity.membership.role_changed"
            assert first_audit.outcome == "changed"
            assert first_audit.metadata_json["previous_role"] is None
            assert second_audit.metadata_json == {
                "changed_fields": ["role"],
                "previous_role": "member",
                "role": "editor",
            }
            serialized_metadata = str(
                [first_audit.metadata_json, second_audit.metadata_json]
            )
            assert "oidc-subject" not in serialized_metadata
            assert "user@example.com" not in serialized_metadata
        await engine.dispose()

    asyncio.run(scenario())


def test_revoke_identity_is_idempotent_and_audited(tmp_path):
    async def scenario() -> None:
        database_url = f"sqlite+aiosqlite:///{tmp_path / 'identity.db'}"
        await _create_database(database_url)
        await provision_identity(
            database_url,
            tenant_id="tenant-a",
            tenant_name="Tenant A",
            subject="oidc-subject",
            email=None,
            role="admin",
            request_id="approval-provision",
        )

        revoked = await revoke_identity(
            database_url,
            tenant_id="tenant-a",
            subject="oidc-subject",
            request_id="approval-revoke-1",
        )
        repeated = await revoke_identity(
            database_url,
            tenant_id="tenant-a",
            subject="oidc-subject",
            request_id="approval-revoke-2",
        )

        engine, session_factory = create_engine_and_session(database_url)
        async with session_factory() as session:
            user = (
                await session.execute(
                    select(User).where(User.subject == "oidc-subject")
                )
            ).scalar_one()
            assert await session.get(Membership, ("tenant-a", user.id)) is None
            audits = (
                await session.execute(
                    select(AuditEvent)
                    .where(AuditEvent.action == "identity.membership.revoked")
                    .order_by(AuditEvent.request_id)
                )
            ).scalars().all()
            assert [item.outcome for item in audits] == ["changed", "unchanged"]
            assert audits[0].metadata_json == {
                "changed": True,
                "previous_role": "admin",
            }
            assert audits[1].metadata_json == {
                "changed": False,
                "previous_role": None,
            }
        locked_identities = IdentityRepository(
            session_factory,
            allow_auto_provision=False,
        )
        with pytest.raises(IdentityNotProvisioned):
            await locked_identities.ensure_principal(
                Principal(subject="oidc-subject", tenant_id="tenant-a")
            )
        await engine.dispose()
        assert revoked.changed is True
        assert repeated.changed is False

    asyncio.run(scenario())


@pytest.mark.parametrize("tenant_id", (" tenant-a", "tenant/a", "tenant\tadmin"))
def test_provision_identity_rejects_tenant_ids_authentication_cannot_use(
    tmp_path,
    tenant_id,
):
    with pytest.raises(ValueError, match="tenant_id 无效"):
        asyncio.run(
            provision_identity(
                f"sqlite+aiosqlite:///{tmp_path / 'identity.db'}",
                tenant_id=tenant_id,
                tenant_name="Tenant A",
                subject="oidc-subject",
                email=None,
                role="member",
                request_id="approval-1",
            )
        )


def test_identity_change_rejects_unsafe_request_id_before_database_access(tmp_path):
    with pytest.raises(ValueError, match="request_id 无效"):
        asyncio.run(
            revoke_identity(
                f"sqlite+aiosqlite:///{tmp_path / 'missing.db'}",
                tenant_id="tenant-a",
                subject="oidc-subject",
                request_id="approval\nforged",
            )
        )
    assert not (tmp_path / "missing.db").exists()


def test_identity_audit_failure_rolls_back_business_change(tmp_path):
    async def scenario() -> None:
        database_url = f"sqlite+aiosqlite:///{tmp_path / 'identity.db'}"
        await _create_database(database_url)
        engine, session_factory = create_engine_and_session(database_url)
        async with engine.begin() as connection:
            await connection.execute(text("DROP TABLE audit_events"))
        await engine.dispose()

        with pytest.raises(OperationalError):
            await provision_identity(
                database_url,
                tenant_id="tenant-a",
                tenant_name="Tenant A",
                subject="oidc-subject",
                email=None,
                role="member",
                request_id="approval-1",
            )

        engine, session_factory = create_engine_and_session(database_url)
        async with session_factory() as session:
            assert await session.get(Tenant, "tenant-a") is None
            assert (
                await session.execute(
                    select(User).where(User.subject == "oidc-subject")
                )
            ).scalar_one_or_none() is None
        await engine.dispose()

    asyncio.run(scenario())


def test_identity_command_failure_output_redacts_database_url(
    monkeypatch,
    capsys,
):
    secret_url = "postgresql+asyncpg://provisioner:secret-value@db.example/reportflow"
    monkeypatch.setenv("REPORTFLOW_ENVIRONMENT", "development")
    monkeypatch.setenv("REPORTFLOW_DATABASE_URL", secret_url)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "provision_identity.py",
            "--tenant-id",
            "tenant-a",
            "--subject",
            "oidc-subject",
            "--role",
            "member",
            "--request-id",
            "approval-1",
        ],
    )

    def fail_run(coroutine):
        coroutine.close()
        raise RuntimeError(secret_url)

    monkeypatch.setattr(identity_command.asyncio, "run", fail_run)

    assert identity_command.main() == 1
    output = capsys.readouterr().out.strip()
    assert output == "IDENTITY_CHANGE_FAILED type=RuntimeError"
    assert "secret-value" not in output


def test_production_identity_database_requires_verified_asyncpg_tls(monkeypatch):
    monkeypatch.setenv("REPORTFLOW_ENVIRONMENT", "production")
    with pytest.raises(ValueError, match="ssl=verify-full"):
        identity_command._validate_database_boundary(
            "postgresql+asyncpg://provisioner:secret@db.example/reportflow"
        )
    identity_command._validate_database_boundary(
        "postgresql+asyncpg://provisioner:secret@db.example/reportflow"
        "?ssl=verify-full"
    )


def test_identity_command_requires_explicit_environment(monkeypatch, capsys):
    monkeypatch.delenv("REPORTFLOW_ENVIRONMENT", raising=False)
    monkeypatch.setenv(
        "REPORTFLOW_DATABASE_URL",
        "sqlite+aiosqlite:///identity.db",
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "provision_identity.py",
            "--tenant-id",
            "tenant-a",
            "--subject",
            "oidc-subject",
            "--role",
            "member",
            "--request-id",
            "approval-1",
        ],
    )

    assert identity_command.main() == 1
    assert capsys.readouterr().out.strip() == (
        "IDENTITY_CHANGE_FAILED type=MissingEnvironment"
    )

