# Kubernetes baseline

This directory assumes PostgreSQL, Redis, and S3-compatible object storage are managed dependencies. It deliberately does not deploy databases or MinIO with development credentials.

Bootstrap the four non-superuser PostgreSQL roles from `deploy/postgres` through the platform DBA path, then create two distinct Kubernetes Secrets outside source control. `reportflow-runtime` is consumed only by API, Worker, and preflight; its database URL must authenticate as the table-scoped `reportflow_runtime` role. `reportflow-migration` is consumed only by the one-shot migration Job and contains only the schema-owner database URL:

```bash
kubectl create secret generic reportflow-runtime \
  --from-literal=REPORTFLOW_DATABASE_URL='postgresql+asyncpg://reportflow_runtime:password@db.example.com:5432/reportflow?ssl=verify-full' \
  --from-literal=REPORTFLOW_REDIS_URL='rediss://user:password@redis.example.com:6379/0' \
  --from-literal=REPORTFLOW_S3_ENDPOINT_URL='https://s3.example.com' \
  --from-literal=REPORTFLOW_S3_BUCKET='reportflow-prod' \
  --from-literal=REPORTFLOW_S3_REGION='us-east-1' \
  --from-literal=REPORTFLOW_S3_ACCESS_KEY_ID='managed-by-secret-manager' \
  --from-literal=REPORTFLOW_S3_SECRET_ACCESS_KEY='managed-by-secret-manager' \
  --from-literal=REPORTFLOW_OIDC_ISSUER='https://issuer.example.com' \
  --from-literal=REPORTFLOW_OIDC_AUDIENCE='reportflow' \
  --from-literal=REPORTFLOW_OIDC_JWKS_URL='https://issuer.example.com/.well-known/jwks.json'

kubectl create secret generic reportflow-migration \
  --from-literal=REPORTFLOW_DATABASE_URL='postgresql+asyncpg://reportflow_migration:password@db.example.com:5432/reportflow?ssl=verify-full'
```

Do not copy Redis, S3, OIDC, DeepSeek, runtime, provisioner, or backup credentials into `reportflow-migration`. The migration entrypoint loads only `DatabaseMigrationSettings`, upgrades Alembic, then reapplies the exact runtime/provisioner/backup grants. Missing roles or ownership errors fail the Job. API/Worker never mount `reportflow-migration`; the signed release verifier and static supply-chain check enforce both directions.

Production validation rejects PostgreSQL URLs unless they use the asyncpg-compatible `ssl=verify-full` query and rejects Redis URLs unless they use `rediss://`. The base ConfigMap points `PGSSLROOTCERT` to the image system CA bundle; Redis also validates the certificate and hostname against that bundle. For a private CA, mount it through an overlay, update `PGSSLROOTCERT`, and add the mounted CA path as Redis `ssl_ca_certs`; never weaken verification to make a rollout pass.

The production ConfigMap sets `REPORTFLOW_API_ALLOWED_HOSTS=reportflow-api` so Kubernetes probes work with their explicit Host header. Every deployment overlay must append the exact external Ingress host names without scheme or port; a wildcard is rejected. Production also disables OpenAPI docs. Uvicorn runs one process per Pod with bounded connection concurrency, backlog, keep-alive, graceful shutdown, and incomplete h11 event size, while ignoring forwarded headers; source limiting therefore continues to use the socket peer.

API readiness runs PostgreSQL, Redis, and object-store checks concurrently, shares one in-flight check across callers, and fails within `REPORTFLOW_READINESS_TIMEOUT_SECONDS=2.5`, below the Kubernetes 5-second probe timeout. S3 health checks use a separate client with one total attempt and `REPORTFLOW_S3_HEALTHCHECK_TIMEOUT_SECONDS=1` for both connect and read timeouts; the 60-second business read timeout is not used. Keep twice the S3 health-check timeout below the application readiness timeout, and keep the application timeout below every upstream probe timeout.

Multipart template/image bodies acquire an upload slot and enter an actual-byte/time-bounded spool before FastAPI parses them. The 512 MiB upload spool budget accounts for both the ingress spool and Starlette's multipart spool; the 1 GiB shared API temp budget covers the combined configured upload and download peaks and must remain no larger than the Pod `/tmp` `emptyDir.sizeLimit` and ephemeral-storage limit. Patch file sizes, concurrency, and all three budgets together.

The production ConfigMap also bounds optional DeepSeek refinement to a 20-second total timeout, four concurrent calls per API Pod, a 0.5-second bulkhead wait, and a circuit that opens for 60 seconds after three failures. There are no inline retries because deterministic rule suggestions are the immediate fallback. Size these per-Pod values together with API replicas and provider quotas; never treat LLM availability as API readiness.

The production ConfigMap bounds the OIDC JWKS cache to 300 seconds, unknown-key forced refreshes to at most one per 30 seconds, lock wait to 2 seconds, network timeout to 10 seconds, and clock leeway to 30 seconds. Preflight performs a fresh HTTPS JWKS fetch and requires at least one compatible signing key before traffic. Runtime JWKS failures produce retryable 503 responses while malformed credentials remain 401; do not compensate for IdP outages by enabling development authentication or widening algorithms.

The production ConfigMap requires S3 `AES256` server-side encryption and bucket versioning. Preflight writes and HEADs an encrypted probe, verifies the returned algorithm, deletes the exact returned `VersionId`, and requires `get_bucket_versioning` to return `Enabled`. Apply the reviewed policy in `deploy/s3` after replacing the example bucket name. For AWS KMS, patch the algorithm to `aws:kms`, inject the canonical `REPORTFLOW_S3_KMS_KEY_ID` through the runtime Secret, choose bucket-key behavior, and update the bucket policy to require the same key. Do not place a real KMS key ID in the base ConfigMap. Before enabling this on an existing bucket, inventory and re-encrypt retained legacy objects; reads fail closed when the service does not confirm the configured algorithm.

The base ConfigMap bounds PostgreSQL runtime statements, lock waits, and idle transactions at 30s/5s/30s. Alembic uses separate 300s/10s statement/lock limits and a minimal configuration model, so schema work is not forced through request latency settings or unrelated application secrets. The migration owner reconciles grants after every upgrade; production preflight then rejects a runtime role with superuser/owner attributes, database/schema create or temporary privileges, missing required DML, or forbidden DML. Validate timeouts and the exact privilege matrix against the target PostgreSQL service before traffic.

With the staging runtime Secret and ConfigMap injected, run `python scripts/postgres_timeout_drill.py --json`. The drill refuses non-staging or non-verified-TLS targets, uses only session settings, `pg_sleep`, and a random advisory lock, and reports exception types rather than database error text.

Before exposing production traffic, provision tenant membership with a separate Secret authenticating as `reportflow_provisioner`; never reuse the runtime or migration URL:

```bash
REPORTFLOW_ENVIRONMENT=production REPORTFLOW_DATABASE_URL="$REPORTFLOW_PROVISIONER_DATABASE_URL" python scripts/provision_identity.py --action provision --tenant-id tenant-a --tenant-name "Tenant A" --subject "oidc-subject" --role member --request-id CHG-20260811-001
```

Backup jobs similarly inject a `reportflow_backup` URL only into the backup process. Keep provisioner and backup credentials out of long-running Pods.

The four checked-in workloads deliberately use an unpullable `reportflow.invalid` all-zero digest. Do not edit the base to a tag or apply it directly. After publishing, scan the exact target registry manifest digest and use `scripts/release_bundle.py` to produce and independently verify a signed release directory that binds the digest, CycloneDX SBOM, source revision, schema head, and rendered manifests. The Dockerfile pins its Python base by full digest, while checked-in CI scans the exact local `reportflow:dev` image and retains its SBOM plus local image ID for 30 days; local image evidence is not a registry manifest digest. The complete trust boundary and commands are in `docs/RELEASE_ARTIFACTS.md`.

Before deployment, label the namespaces that may reach API business port 8000 and scrape API/Worker metrics: `kubectl label namespace <ingress-namespace> reportflow.network/ingress=true --overwrite` and `kubectl label namespace <metrics-namespace> reportflow.network/metrics=true --overwrite`. Prometheus scrapes API 9091 and Worker 9090; production port 8000 does not expose `/metrics`. The built-in source limiter keys on the socket peer and deliberately ignores arbitrary forwarded headers. If that peer is an Ingress Pod, calibrate `REPORTFLOW_RATE_LIMIT_SOURCE_REQUESTS` for per-peer aggregate traffic while preserving the lower credential limit. Keep one process per container and scale with Deployment replicas.

Run only from a verified generated release directory. Its migration and preflight Job names include the source revision, so releases do not overwrite an immutable old Job:

```bash
python scripts/release_bundle.py verify <approved verification arguments>
kubectl apply -f reportflow-release/manifests/configmap.yaml
kubectl apply -f reportflow-release/manifests/network-policy.yaml
kubectl apply -f reportflow-release/manifests/migration-job.yaml
kubectl wait --for=condition=complete --timeout=10m job/reportflow-migrate-<source-prefix>
kubectl apply -f reportflow-release/manifests/preflight-job.yaml
kubectl wait --for=condition=complete --timeout=5m job/reportflow-preflight-<source-prefix>
kubectl apply -k reportflow-release/manifests
kubectl rollout status deployment/reportflow-api
kubectl rollout status deployment/reportflow-worker
```

Expose the API only after both Jobs succeed and preflight reports `database_privileges=passed`. The 0010 cleanup-claim migration is nullable, but old Workers do not fence on its new token. If artifact cleanup was enabled on 0009 or earlier, first roll out the old image with retention duration removed and both cleanup/approval flags disabled, wait until all old Workers observe that configuration, then run the 0010 migration and new rollout. Re-enable an approved cleanup policy only in a separate release after all Workers run 0010-aware code. API and Worker run through `reportflow.api_server` and `reportflow.worker_server`, which configure allowlisted JSON logs before starting runtime work. The API baseline mounts a dedicated 1 GiB `emptyDir` for verified artifact-download spooling and sets a matching 1 GiB `ephemeral-storage` limit. If `REPORTFLOW_MAX_ARTIFACT_BYTES`, `REPORTFLOW_MAX_CONCURRENT_ARTIFACT_DOWNLOADS`, or `REPORTFLOW_ARTIFACT_DOWNLOAD_SPOOL_BUDGET_BYTES` changes, patch and validate all three resource values together; the storage limit must not be below the configured spool budget. The Worker has a 2 GiB container memory limit; each DOCX/PDF render runs in a spawned child with a 1 GiB address-space limit and a 120-second hard deadline, and all images for one job are capped at 100 MiB. The baseline image installs LibreOffice Writer plus Noto CJK fonts, enables `/usr/bin/soffice`, and both the preflight Job and Worker startup perform a minimal DOCX-to-PDF conversion before processing PDF jobs. Keep the child limit below the Pod limit and validate OOM/timeout, Chinese-font fidelity, complex layouts, and concurrent LibreOffice behavior in the target image before changing these values. The baseline also includes API/Worker PodDisruptionBudgets, non-root/read-only-root/no-new-privileges container policies, separate Worker liveness and dependency-readiness markers, and NetworkPolicies that limit ingress plus DNS/HTTPS/PostgreSQL/Redis egress. Worker jobs renew a 300-second fenced database lease every 30 seconds; the 180-second termination grace period lets normal in-flight work drain before a forced retry. Worker readiness requires successful PostgreSQL, Redis, and object-storage checks and is cleared before shutdown. TLS, log shipping, edge rate limiting, backups, and the actual CNI enforcement remain target-cluster responsibilities. Backup jobs must mount the Ed25519 private key read-only from Secret Manager with owner-only permissions; restore jobs receive only the reviewed public key and expected Key ID. Keep retired public keys available for the full retention period of backups they verify.
