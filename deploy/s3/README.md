# S3 production policy baseline

ReportFlow production requires bucket versioning and explicit server-side encryption on every write. The application rejects reads whose S3 response does not confirm the configured algorithm, and preflight writes and HEADs a short-lived encrypted probe object before deleting the exact returned `VersionId`. A successful preflight therefore must not leave either a current probe object or a historical probe version.

For SSE-S3, replace every `reportflow-prod` occurrence in `bucket-policy-aes256.example.json` with the real bucket name before applying it. The policy denies plaintext transport, missing encryption headers, and algorithms other than `AES256`.

For AWS KMS, set `REPORTFLOW_S3_SERVER_SIDE_ENCRYPTION=aws:kms`, inject the canonical `REPORTFLOW_S3_KMS_KEY_ID` through Secret Manager, choose `REPORTFLOW_S3_BUCKET_KEY_ENABLED`, and adapt the policy to require both `aws:kms` and the same canonical key ID. Grant the runtime principal only the bucket/object and KMS operations it needs. Do not commit a real key ARN or credential here.

Before rollout, enable bucket versioning externally. The production preflight requires `get_bucket_versioning` to return `Enabled`; `Suspended` and absent status fail deployment. Bucket policy, versioning, lifecycle, replication, and KMS key rotation remain platform-owned controls and must be included in backup/restore evidence.

Enabling this contract is a migration gate: objects written before SSE enforcement may be rejected on read. Inventory existing keys and rewrite or copy every retained legacy object under the approved encryption mode before enabling production traffic; do not weaken response verification to preserve legacy access.
