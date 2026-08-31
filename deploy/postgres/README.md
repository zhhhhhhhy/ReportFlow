# PostgreSQL role boundary

ReportFlow production uses four non-superuser login roles:

- `reportflow_migration`: owns the dedicated database/schema and runs Alembic plus grant reconciliation.
- `reportflow_runtime`: used only by API, Worker, and preflight; exact DML is verified before traffic.
- `reportflow_provisioner`: used only by the bounded identity lifecycle command; it can create/update tenant, user, and membership rows, delete memberships, and append—but never read or alter—audit rows.
- `reportflow_backup`: read-only role used only by backup jobs.

A platform administrator applies `roles.sql.example` once, sets authentication through the approved secret system, and transfers all existing ReportFlow table ownership to `reportflow_migration`. Do not give any target role membership in the migration role.

Every migration Job runs `scripts/migrate_database.py`: Alembic upgrades first, then the migration owner revokes ambient `PUBLIC` access and reapplies table-specific grants from the application policy. Any missing role, ownership error, or grant error fails the Job. Production preflight reconnects with `reportflow_runtime` and rejects owner/superuser attributes, database/schema create or temporary privileges, missing required DML, and forbidden DML.

Use a dedicated database: the policy intentionally revokes `PUBLIC` temporary-table access for that database. Role names can be changed through the three `REPORTFLOW_DATABASE_*_ROLE` ConfigMap values, but must be safe lowercase PostgreSQL identifiers and remain distinct.

## Identity lifecycle

Every identity command verifies the provisioner role's exact privilege matrix before mutation, serializes changes per tenant, and writes `identity.membership.provisioned`, `identity.membership.role_changed`, or `identity.membership.revoked` in the same transaction. `--request-id` must reference the approved change record; database audit metadata never stores the OIDC subject or email. Revocation is idempotent and preserves the user row for cross-tenant memberships and audit references. Never revoke access with ad-hoc SQL.

```bash
REPORTFLOW_ENVIRONMENT=production REPORTFLOW_DATABASE_URL="$REPORTFLOW_PROVISIONER_DATABASE_URL" python scripts/provision_identity.py --action provision --tenant-id tenant-a --tenant-name "Tenant A" --subject "oidc-subject" --role member --request-id CHG-20260811-001
REPORTFLOW_ENVIRONMENT=production REPORTFLOW_DATABASE_URL="$REPORTFLOW_PROVISIONER_DATABASE_URL" python scripts/provision_identity.py --action revoke --tenant-id tenant-a --subject "oidc-subject" --request-id CHG-20260811-002
```

