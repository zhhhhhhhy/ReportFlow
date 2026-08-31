#!/usr/bin/env python3
"""Provision, update, or revoke a tenant membership with atomic audit."""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
import hashlib
import os
from typing import Final

from sqlalchemy import select, text
from sqlalchemy.engine import make_url

from reportflow.db import (
    AuditEvent,
    Membership,
    Tenant,
    User,
    create_engine_and_session,
    verify_identity_provisioner_database_privileges,
)
from reportflow.identity_validation import (
    validate_identity_text,
    validate_request_id,
    validate_subject,
    validate_tenant_id,
)

ROLES: Final = ("member", "editor", "admin")
ACTIONS: Final = ("provision", "revoke")


@dataclass(frozen=True)
class IdentityChangeResult:
    tenant_id: str
    user_id: str | None
    action: str
    changed: bool


def _validate_database_boundary(database_url: str) -> None:
    environment = os.environ.get("REPORTFLOW_ENVIRONMENT", "development").strip().lower()
    if environment not in {"development", "staging", "production"}:
        raise ValueError("REPORTFLOW_ENVIRONMENT 无效")
    if environment != "production":
        return
    url = make_url(database_url)
    if (
        url.drivername != "postgresql+asyncpg"
        or not url.host
        or url.query.get("ssl") != "verify-full"
    ):
        raise ValueError("production 身份变更必须使用 ssl=verify-full 的 asyncpg URL")


def _identity_lock_key(tenant_id: str) -> int:
    digest = hashlib.sha256(f"identity:{tenant_id}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=True)


async def _lock_identity_tenant(session, tenant_id: str) -> None:
    if session.get_bind().dialect.name != "postgresql":
        return
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:lock_key)"),
        {"lock_key": _identity_lock_key(tenant_id)},
    )


async def _create_verified_identity_engine(database_url: str):
    _validate_database_boundary(database_url)
    engine, session_factory = create_engine_and_session(
        database_url,
        pool_size=1,
        max_overflow=0,
    )
    if engine.dialect.name == "postgresql":
        try:
            await verify_identity_provisioner_database_privileges(engine)
        except BaseException:
            await engine.dispose()
            raise
    return engine, session_factory


async def provision_identity(
    database_url: str,
    *,
    tenant_id: str,
    tenant_name: str | None,
    subject: str,
    email: str | None,
    role: str,
    request_id: str,
) -> IdentityChangeResult:
    tenant_id = validate_tenant_id(tenant_id)
    tenant_name = validate_identity_text(tenant_name or tenant_id, "tenant_name", 200)
    subject = validate_subject(subject)
    request_id = validate_request_id(request_id)
    if email is not None:
        email = validate_identity_text(email, "email", 320)
    if role not in ROLES:
        raise ValueError("role 无效")
    engine, session_factory = await _create_verified_identity_engine(database_url)
    try:
        async with session_factory() as session:
            await _lock_identity_tenant(session, tenant_id)
            changed_fields: list[str] = []
            tenant = await session.get(Tenant, tenant_id)
            if tenant is None:
                tenant = Tenant(id=tenant_id, name=tenant_name)
                session.add(tenant)
                await session.flush()
                changed_fields.append("tenant_created")
            elif tenant.name != tenant_name:
                tenant.name = tenant_name
                changed_fields.append("tenant_name")

            result = await session.execute(
                select(User).where(User.subject == subject)
            )
            user = result.scalar_one_or_none()
            if user is None:
                user = User(subject=subject, email=email)
                session.add(user)
                await session.flush()
                changed_fields.append("user_created")
            elif email is not None and user.email != email:
                user.email = email
                changed_fields.append("email")

            membership = await session.get(Membership, (tenant_id, user.id))
            previous_role = membership.role if membership is not None else None
            if membership is None:
                session.add(
                    Membership(tenant_id=tenant_id, user_id=user.id, role=role)
                )
                changed_fields.append("membership_created")
                action = "identity.membership.provisioned"
            elif membership.role != role:
                membership.role = role
                changed_fields.append("role")
                action = "identity.membership.role_changed"
            else:
                action = "identity.membership.reconciled"

            changed = bool(changed_fields)
            session.add(
                AuditEvent(
                    tenant_id=tenant_id,
                    actor_id=None,
                    request_id=request_id,
                    action=action,
                    resource_type="membership",
                    resource_id=user.id,
                    outcome="changed" if changed else "unchanged",
                    metadata_json={
                        "changed_fields": changed_fields,
                        "previous_role": previous_role,
                        "role": role,
                    },
                )
            )
            await session.commit()
            return IdentityChangeResult(
                tenant_id=tenant_id,
                user_id=user.id,
                action=action,
                changed=changed,
            )
    finally:
        await engine.dispose()


async def revoke_identity(
    database_url: str,
    *,
    tenant_id: str,
    subject: str,
    request_id: str,
) -> IdentityChangeResult:
    tenant_id = validate_tenant_id(tenant_id)
    subject = validate_subject(subject)
    request_id = validate_request_id(request_id)
    engine, session_factory = await _create_verified_identity_engine(database_url)
    try:
        async with session_factory() as session:
            await _lock_identity_tenant(session, tenant_id)
            tenant = await session.get(Tenant, tenant_id)
            if tenant is None:
                raise ValueError("tenant 不存在")
            result = await session.execute(
                select(User).where(User.subject == subject)
            )
            user = result.scalar_one_or_none()
            membership = (
                await session.get(Membership, (tenant_id, user.id))
                if user is not None
                else None
            )
            previous_role = membership.role if membership is not None else None
            changed = membership is not None
            if membership is not None:
                await session.delete(membership)
            resource_id = (
                user.id
                if user is not None
                else "subject-sha256:"
                + hashlib.sha256(subject.encode("utf-8")).hexdigest()[:32]
            )
            session.add(
                AuditEvent(
                    tenant_id=tenant_id,
                    actor_id=None,
                    request_id=request_id,
                    action="identity.membership.revoked",
                    resource_type="membership",
                    resource_id=resource_id,
                    outcome="changed" if changed else "unchanged",
                    metadata_json={
                        "changed": changed,
                        "previous_role": previous_role,
                    },
                )
            )
            await session.commit()
            return IdentityChangeResult(
                tenant_id=tenant_id,
                user_id=user.id if user is not None else None,
                action="identity.membership.revoked",
                changed=changed,
            )
    finally:
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--action", choices=ACTIONS, default="provision")
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--tenant-name")
    parser.add_argument("--subject", required=True)
    parser.add_argument("--email")
    parser.add_argument("--role", choices=ROLES)
    parser.add_argument("--request-id", required=True)
    args = parser.parse_args()
    if args.action == "provision" and args.role is None:
        parser.error("--role is required for provision")
    if args.action == "revoke" and any(
        value is not None for value in (args.tenant_name, args.email, args.role)
    ):
        parser.error("revoke does not accept --tenant-name, --email, or --role")
    database_url = os.environ.get("REPORTFLOW_DATABASE_URL", "").strip()
    environment = os.environ.get("REPORTFLOW_ENVIRONMENT", "").strip().lower()
    if environment not in {"development", "staging", "production"}:
        print("IDENTITY_CHANGE_FAILED type=MissingEnvironment")
        return 1
    if not database_url:
        print("IDENTITY_CHANGE_FAILED type=MissingDatabaseUrl")
        return 1
    try:
        if args.action == "revoke":
            result = asyncio.run(
                revoke_identity(
                    database_url,
                    tenant_id=args.tenant_id,
                    subject=args.subject,
                    request_id=args.request_id,
                )
            )
        else:
            result = asyncio.run(
                provision_identity(
                    database_url,
                    tenant_id=args.tenant_id,
                    tenant_name=args.tenant_name,
                    subject=args.subject,
                    email=args.email,
                    role=args.role,
                    request_id=args.request_id,
                )
            )
    except Exception as exc:  # noqa: BLE001
        print(f"IDENTITY_CHANGE_FAILED type={type(exc).__name__}")
        return 1
    print(
        "IDENTITY_CHANGE_OK "
        f"action={args.action} tenant={result.tenant_id} "
        f"changed={str(result.changed).lower()}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
