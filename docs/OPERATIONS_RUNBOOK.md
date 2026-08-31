# ReportFlow 运维 Runbook

这份 Runbook 是生产部署基线的操作顺序。真正的数据库、Redis、对象存储、边缘 TLS/Ingress 和 Secret Manager 由目标平台提供；API 另有 Redis 分布式限流；没有完成对应验收，不应把服务标记为生产可用。

## 发布前检查

1. 确认 `python scripts/refresh_dependency_hashes.py`、hash-checking wheel-only 安装、测试、镜像扫描均通过；依赖版本升级与哈希刷新必须分开评审，禁止为修复安装临时移除 `--require-hashes`、启用 sdist 或增加未审索引。随后确认镜像来自已扫描、已签名的 registry，并以 registry 返回的完整 manifest digest 为共同 subject 生成和独立验证 `scripts/release_bundle.py` 签名发布目录。Kubernetes base 的 `reportflow.invalid` 全零 digest 是不可部署门槛，expected image、source revision、Key ID 和公钥指纹必须来自发布审批记录。
2. 确认 API 进程入口是 `python -m reportflow.api_server`；无认证的 `reportflow.api:app` 只能在 development 使用，在 staging/production 能启动即视为发布失败。确认生产环境使用 PostgreSQL asyncpg、Redis、S3 和完整 OIDC 配置，且都来自 Secret Manager。按 `deploy/postgres` 预建 migration/runtime/provisioner/backup 四个互不复用的非超级用户角色；`reportflow-migration` Secret 只能含 schema owner URL，API/Worker/preflight 的 `reportflow-runtime` Secret 必须使用非 owner 的精确 DML 角色，身份预置与备份各用短时独立凭据。数据库 URL 必须带 `ssl=verify-full`，Redis 必须是 `rediss://`。确认运行时语句/锁/空闲事务为 30000/5000/30000 毫秒，迁移语句/锁为 300000/10000 毫秒；只有 staging 证据支持时才调整。生产禁止明文依赖、SQLite、Demo Auth、自动创建租户和本地对象存储回退。
3. 确认 `DEEPSEEK_SEND_DOCUMENT_TEXT=false`，除非完成敏感文档外发审批。
4. 确认数据库备份最近一次成功，且最近一次恢复演练有记录。
5. 确认目标集群有 TLS、入口限流、NetworkPolicy、JSON 日志/指标采集，并分别抓取 API 9091 和 Worker 9090 指标端口；业务入口只能到 API 8000。生产必须保持 `REPORTFLOW_LOG_JSON=true`，采集器应解析 timestamp、level、logger、message 和白名单关联字段，不应期待原始请求体或异常字符串。根据 staging 吞吐确认 credential 上限 `REPORTFLOW_RATE_LIMIT_REQUESTS`、socket peer 上限 `REPORTFLOW_RATE_LIMIT_SOURCE_REQUESTS`、生成容量和 Retry-After；source 上限不得低于 credential 上限。API 不信任任意转发头，如果 socket peer 是 Ingress 地址，source 阈值必须按单个 Ingress peer 的汇聚流量校准。每个容器只运行一个进程，并保持至少两个 API/Worker 副本，同时保留 API 内置 Redis 限流。
6. 如启用产物保留，确认 `REPORTFLOW_ARTIFACT_RETENTION_DAYS` 与 `REPORTFLOW_ARTIFACT_CLEANUP_ENABLED=true` 同时配置；如启用输入图片保留，确认 `REPORTFLOW_IMAGE_ASSET_RETENTION_HOURS`、`REPORTFLOW_IMAGE_ASSET_CLEANUP_ENABLED=true` 与审批记录绑定的 `REPORTFLOW_IMAGE_ASSET_CLEANUP_APPROVED=true` 同时配置。`REPORTFLOW_ARTIFACT_CLEANUP_LEASE_SECONDS` 必须大于 `(S3_CONNECT_TIMEOUT + S3_READ_TIMEOUT) * S3_MAX_ATTEMPTS + 5`。从 0009 或更早版本升级到 0010 时，若清理曾启用，必须先用旧版本发布一次“移除保留期并关闭清理/审批标记”的配置并等待旧 Worker 全部生效；迁移和新 Worker rollout 完成后才能在独立审批发布中恢复清理。未确认历史范围前不要回填 `expires_at`。
7. 模板原始 DOCX 当前只支持软归档，不执行物理删除；启用任何销毁策略前必须完成 docs/DATA_RETENTION_POLICY.md 的确认和恢复演练。
8. 在 migration Job 完成 Alembic 和授权重放后、放量前执行 production preflight；它会用 runtime Secret 校验数据库/schema head/精确权限矩阵，并检查原始幂等键残留、OIDC JWKS、可选 DOCX→PDF、Redis、S3 加密和版本化。最终发布要求 `idempotency_raw_keys`、`database_privileges`、`oidc_jwks`、`object_store_encryption`、`object_store_versioning` 均为 passed；dual 迁移窗口的 skipped 不是最终上线证据。权限失败时先修正角色所有权/授权并重跑 migration Job，禁止把 owner URL 塞入 runtime Secret 绕过门槛。
9. 确认 `REPORTFLOW_ARTIFACT_DOWNLOAD_TEMP_DIR` 指向 API 专用、非符号链接目录，且 `REPORTFLOW_MAX_ARTIFACT_BYTES * REPORTFLOW_MAX_CONCURRENT_ARTIFACT_DOWNLOADS <= REPORTFLOW_ARTIFACT_DOWNLOAD_SPOOL_BUDGET_BYTES`。Kubernetes `emptyDir.sizeLimit` 和容器 `ephemeral-storage` limit 都不得低于该预算；没有 staging 大文件并发证据时不要提高并发数。
10. 确认 `REPORTFLOW_JOB_STALE_SECONDS=300`、`REPORTFLOW_JOB_LEASE_HEARTBEAT_SECONDS=30`，且 Worker `terminationGracePeriodSeconds=180`。heartbeat 的三倍必须不超过 lease；只有真实最长任务和强杀恢复证据支持时才调整。
11. 确认 `REPORTFLOW_DOCUMENT_RENDER_TIMEOUT_SECONDS=120`、`REPORTFLOW_DOCUMENT_RENDER_MEMORY_BYTES=1073741824`、`REPORTFLOW_MAX_GENERATION_IMAGE_BYTES_PER_JOB=104857600`，且 Worker 容器内存上限至少 2 GiB。渲染子进程地址空间上限必须低于容器上限；只有目标镜像中的 DOCX/PDF 压测和 OOM/超时演练支持时才调整。
12. 确认 production 设置 `REPORTFLOW_S3_SERVER_SIDE_ENCRYPTION=AES256`，或使用 `aws:kms` 并通过 Secret Manager 注入 canonical `REPORTFLOW_S3_KMS_KEY_ID`；同时保持 `REPORTFLOW_S3_REQUIRE_VERSIONING=true`。应用 `deploy/s3` 的 bucket policy 前替换示例 bucket，KMS 模式同步限制算法和 key ID。启用前盘点并重加密所有需保留的旧对象，否则读取会 fail-closed。preflight 的 `object_store_encryption` 与 `object_store_versioning` 必须都为 passed，探针返回的 `VersionId` 必须被精确删除。
13. 将所有外部域名以不带 scheme/端口的逗号列表写入 `REPORTFLOW_API_ALLOWED_HOSTS`，同时保留探针使用的 `reportflow-api`；禁止 `*`。保持 `REPORTFLOW_DOCS_ENABLED=false`、`REPORTFLOW_API_LIMIT_CONCURRENCY=200` 和已审计的 Uvicorn timeout/backlog。确认 `2 * (MAX_UPLOAD_BYTES + MAX_MULTIPART_OVERHEAD_BYTES) * MAX_CONCURRENT_TEMPLATE_UPLOADS <= UPLOAD_SPOOL_BUDGET_BYTES`，且该峰值加下载峰值不超过 `REPORTFLOW_API_TEMP_SPOOL_BUDGET_BYTES` 与 Pod `/tmp` sizeLimit；变更文件上限或并发数时必须同步调整这些预算和压力证据。保持 `REPORTFLOW_MAX_MULTIPART_FORM_FIELD_BYTES=65536`；模板请求只接受 1 个 `file` 和可选 `template_id`，图片请求只接受 1 个 `file`，不要提高框架默认的文件/字段数量。

14. 新安装保持 `REPORTFLOW_IDEMPOTENCY_KEY_STORAGE_MODE=digest` 与 `REPORTFLOW_IDEMPOTENCY_DUAL_WRITE_APPROVED=false`。已有库从 0010 升级 0011 时，只有绑定发布审批才能临时使用 `dual/true`，并同时设置 `REPORTFLOW_IDEMPOTENCY_DUAL_WRITE_APPROVAL_ID` 与带时区的 UTC `REPORTFLOW_IDEMPOTENCY_DUAL_WRITE_EXPIRES_AT`；截止时间必须至少晚于启动时 5 分钟且最长 24 小时。该窗口仅用于新旧 API 混跑，运行时会在每次新写入前复核截止时间，过期后新请求稳定返回 503，旧幂等请求仍可重放。0011 不自动清除旧列。历史原始键的回填与清除属于不可逆数据操作，必须另行审批、验证备份、停止 generation 写流量并排空旧 API；当前仓库未获该授权，因此不提供可执行清除命令。完成后切回 digest/false，并以 `idempotency_raw_keys=passed` 作为放量条件；清除后禁止无恢复方案降级到 0010。
15. 保持 `REPORTFLOW_READINESS_TIMEOUT_SECONDS=2.5` 与 `REPORTFLOW_S3_HEALTHCHECK_TIMEOUT_SECONDS=1`；必须满足两倍 S3 健康检查 socket 超时小于 readiness 总超时，并确保应用总超时小于 Kubernetes、Ingress 和外部负载均衡器的探针超时。业务 S3 读写的 60 秒 read timeout 不得复用于 readiness。修改这些值后必须验证并发探针只执行一次、2.5 秒内返回 503、依赖恢复后下一次探针返回 200，且 API/Worker 没有累积健康检查线程。

## 发布顺序

只允许从已经独立验证的签名发布目录部署；仓库 `deploy/kubernetes/base` 包含不可拉取的占位镜像，禁止直接 apply。`<source-prefix>` 是发布包写入 Job 名称的源码 revision 前缀：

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

迁移 Job 成功前不要把 Service 暴露给外部流量。不得删除旧的不可变 migration/preflight Job 来覆盖证据；新发布使用新的 revision 名称。从 0009 升级 0010 且保留清理曾启用时，先按发布前检查第 6 项完成旧 Worker 清理停机，再迁移和 rollout，最后单独恢复清理。从 0010 升级 0011 的已有库必须按第 14 项分成 dual 兼容发布与经单独批准的数据最小化维护；最终发布不得接受 `idempotency_raw_keys=skipped/failed`。迁移降级只允许在已验证的兼容窗口且新进程已全部停止后执行；原始键清除后不要把生产降级当作常规应用回滚手段。

## 发布后验收

先执行 bounded API 探针，再执行完整业务 smoke：

```bash
python scripts/pressure_probe.py --base-url https://staging.example.com --path /health/live --requests 200 --concurrency 20 --max-p95-ms 500
python scripts/staging_smoke.py --base-url https://staging.example.com --poll-timeout 120
python scripts/staging_fault_drill.py --base-url https://staging.example.com --recovery-timeout 120
python scripts/postgres_timeout_drill.py --json
```


- `GET /health/live` 返回 200。
- `GET /health/ready` 并发访问数据库、Redis 和对象存储，正常请求在 2.5 秒应用总超时内返回 200；并发探针共享同一检查。依赖故障时在上游 5 秒 probe timeout 前返回固定 503 和 `Retry-After: 5`，恢复后的下一次检查返回 200。
- 使用测试租户执行 `scripts/staging_smoke.py` 等价的上传→建议→标注→DOCX/PDF 两类异步生成→下载哈希/长度/媒体类型/可解析性校验闭环。
- 核对 preflight 输出包含 `idempotency_raw_keys=passed`、`database_privileges=passed`、`oidc_jwks=passed`、`object_store_encryption=passed` 和 `object_store_versioning=passed`；用目标 PostgreSQL 审计确认 API/Worker 会话为 runtime 角色且 DDL、身份写入、审计读取等权限负测均被拒绝。在 IdP/S3 审计中确认 JWKS 与加密版本探针成功且无残留。
- 对测试产物核对 `Content-Length`、`X-Artifact-SHA256` 和本地下载哈希，并确认完成或中断下载后专用临时目录没有残留 `reportflow-artifact-*` 文件；用超过下载并发名额的请求验证稳定 503、`Retry-After` 和名额恢复。
- 从监控命名空间验证 API 9091 和 Worker 9090 均可抓取 `reportflow_process_info`；从业务入口确认 `/metrics` 不可访问。确认 `reportflow_api_dependency_ready{component=~"database|redis|object_store"}=1` 的三个序列和 `reportflow_worker_dependency_ready=1`，再检查 API readiness outcome/duration、HTTP、模板解析、生成阶段、outbox、LLM accepted/fallback、限流、审计、清理和死信指标，以及 reportflow_generation_queue_depth、reportflow_generation_queue_pending、reportflow_generation_dead_letter_depth、reportflow_generation_oldest_active_age_seconds、reportflow_generation_failed_final 和 reportflow_outbox_pending。
- 检查 Worker liveness 心跳和 dependency-readiness 探针、队列 depth/pending 数、任务年龄、失败重试和最终失败数量。
- 在隔离 staging 租户提交受控的超时渲染样本，确认任务以稳定错误结束、`reportflow_document_render_total{outcome="timeout"}` 增长、告警可路由，且 Worker 继续处理后续正常任务、容器内没有残留渲染子进程；同时用累计超过 100 MiB 的图片引用验证任务在继续读取对象前被拒绝。
- 使用 `scripts/postgres_timeout_drill.py` 在 staging 验证配置的默认服务端超时、短时语句取消、advisory-lock 等待取消和连接回收；脚本拒绝非 staging、非 asyncpg 或非 `ssl=verify-full` 目标，且不写业务表、不输出连接串/SQL 错误文本。再通过 API 测试工作负载确认数据库故障返回脱敏 503、`DATABASE_UNAVAILABLE`、`Retry-After: 5`，日志只通过 request ID 关联而不包含连接串或 SQL 参数。额外提交含未知、超长和嵌套字段的 generation 请求，确认 422 只返回固定表单错误目录，未知位置为 `*`，响应中没有原始字段名、字段值、exception detail 或 Pydantic input。

## 故障处置

### Worker 不再处理任务

1. 分别查看 Worker liveness 与 readiness 探针、`reportflow_worker_dependency_ready` 和日志中的 `job_id`；进程存活但 readiness 失败时优先检查依赖，不要先重启。
2. 检查 Redis consumer group 的 pending/idle 消息。
3. 检查数据库中 `generation_jobs` 与 `job_outbox` 的状态。
4. 优先恢复 Worker；不要手工删除 pending 消息。优雅退出会停止接收新消息；若进程异常退出，消息保持 pending；最后一次 heartbeat 后最多 300 秒由新 Worker 用新 token 接管。旧 Worker 即使恢复也会被终态 fencing，且其 attempt-scoped 对象只能回滚自身。Outbox 和任务状态支持至少一次重试。
5. 对确认已删除的孤儿任务消息，Worker 会记录并确认，避免毒消息无限回收。
6. 检查 reportflow_generation_dead_letter_depth 和 reportflow_generation_dead_letter_total。
7. 只有完成 job 状态、原始输入和失败原因审核后，才允许执行 python scripts/replay_dead_letter.py --message-id MESSAGE_ID；重放后重新观察 job 状态和 pending 数。
8. 用户取消通过 `POST /api/v1/generation-jobs/{id}/cancel` 执行。重复请求应返回相同 `canceled_at`；queued/failed_retryable 的未发布 outbox 被抑制，running 任务被清除 lease 并 fencing。隔离渲染可能继续到下一次 lease 检查或 120 秒硬超时，但不能提交产物。正常取消应增加 `reportflow_generation_lease_events_total{outcome="canceled"}`（仅运行中取消）或 `reportflow_generation_jobs_total{outcome="canceled"}`，不应触发 lease-lost 告警；禁止手工 UPDATE job/outbox 状态。
9. 客户端只会看到固定公开目录中的 `GENERATION_CANCELED`、`GENERATION_INPUT_INVALID`、`GENERATION_OUTPUT_INVALID` 或 `GENERATION_FAILED`；未知内部码统一显示通用失败。排障必须以 job/request/outbox ID 关联数据库和白名单 JSON 日志；不得把 `generation_jobs.error_message`、`job_outbox.last_error`、连接串、对象 key 或供应商响应复制给用户。Outbox 的 `last_error` 正常只包含异常类型和 `publish failed`。

### 产物校验失败或对象存储异常

暂停外部下载入口，保留任务、审计和对象存储日志；核对数据库记录的 SHA-256、size 和对象 key。`integrity_failed` 表示响应开始前发现对象与元数据不一致，应按完整性事件处理。禁止直接修改数据库哈希来“修复”校验错误。

### 产物或图片保留清理异常

1. 分别检查 `reportflow_artifact_cleanup_total{outcome=...}`、`reportflow_image_asset_cleanup_total{outcome=...}` 和 Worker 日志。
2. `claim_renewal_failed` 表示删除前无法确认 owner；不得继续删除。`claim_lost` 表示 token 已被新 owner 接管，应检查 Redis 锁过期、数据库延迟或重复清理器。
3. `object_delete_failed` 时不要手工写数据库 tombstone；先恢复对象存储访问，清理器会按 token 释放 claim。`metadata_update_failed` 表示对象可能已删除但 tombstone 与审计事务未提交；恢复数据库后让下一轮幂等删除并完成事务。`claim_release_failed` 需等待 claim lease 过期，禁止手工抢占。
4. 不要通过修改 `expires_at`、`cleanup_claimed_at`、`cleanup_claim_token` 或 `deleted_at` 绕过租户、任务引用和审计边界。

### 身份授予、变更与撤销

身份操作只允许使用短时 `reportflow_provisioner` Secret 和已批准的变更单 ID；命令会先验证 provisioner 不是 owner/高权限角色，且精确拥有 tenant/user/membership 所需权限、`memberships DELETE` 与 `audit_events INSERT`，同时确认不能读取或修改审计。生产数据库 URL 必须是 asyncpg 且 `ssl=verify-full`。

```bash
REPORTFLOW_ENVIRONMENT=production REPORTFLOW_DATABASE_URL="$REPORTFLOW_PROVISIONER_DATABASE_URL" python scripts/provision_identity.py --action provision --tenant-id tenant-a --tenant-name "Tenant A" --subject "oidc-subject" --role editor --request-id CHG-20260811-001
REPORTFLOW_ENVIRONMENT=production REPORTFLOW_DATABASE_URL="$REPORTFLOW_PROVISIONER_DATABASE_URL" python scripts/provision_identity.py --action revoke --tenant-id tenant-a --subject "oidc-subject" --request-id CHG-20260811-002
```

授予、角色变更与撤销按 tenant advisory lock 串行，并与 `identity.membership.provisioned`、`identity.membership.role_changed` 或 `identity.membership.revoked` 审计行在同一事务提交；审计失败必须回滚身份变化。重复 revoke 返回 `changed=false` 但仍追加审批关联审计。撤销后用受保护 API 验证 403 和 `security.authorization_denied`。禁止手工 DELETE/UPDATE membership、删除 user 行、复用 runtime/migration Secret，或在输出中记录数据库 URL、OIDC subject 和 email。

### OIDC 或数据库故障

OIDC/JWKS 网络故障、TLS 错误或无兼容签名密钥时，受保护请求返回 `DEPENDENCY_UNAVAILABLE`、503 和 `Retry-After: 5`，同时记录 `security.authentication_unavailable`；无效 token、冲突 tenant claim 和异常 subject 仍返回 401。API 保持 live/ready，避免 IdP 故障触发全部 Pod 反复摘流；观察 `ReportFlowIdentityProviderUnavailable`，检查 JWKS HTTPS、CA、DNS、Key rotation 和缓存/刷新配置。权限撤销应修改数据库 membership；token 内旧角色或更高角色不能覆盖数据库记录，撤销后所有读写接口都应返回 403 并记录 `security.authorization_denied`。不要开启 Demo Auth，也不要放宽算法、接受缺失 `kid`、删除路由角色门槛或把 503 改成 401。新发布的 `oidc_jwks` preflight 和 `scripts/check_supply_chain.py` 未通过时禁止放量。

数据库不可访问时 readiness 应失败并摘流。`database_privileges` 失败表示 runtime 角色过宽、缺权或角色/所有权漂移：保留失败 Job 和数据库审计，核对四角色及 Secret 引用，使用 migration owner 重跑 `scripts/migrate_database.py`，再重新执行 preflight；禁止临时改用 owner、超级用户或手工给全表权限。其他数据库故障再检查 `pg_stat_activity`、锁等待、慢查询和连接池，并重做 timeout/smoke 验收。

## 告警处置

可选的 Prometheus Operator 规则位于 `deploy/observability/prometheus-rules.yaml`，应用前先执行 `python scripts/check_observability.py`，并在目标平台用 `promtool` 或 Operator admission 校验表达式。当前阈值是上线基线，不是已经由生产流量证明的 SLO。

- API metrics missing、5xx 或 p95 延迟告警：先检查 9091 抓取目标、metrics namespace 标签、NetworkPolicy、`/health/ready`、依赖延迟、限流和最近发布，再按 request ID 关联日志；依赖未恢复前不要反复滚动实例。
- API dependencies unavailable 告警：按 `reportflow_api_dependency_ready{component=...}` 定位 database、redis 或 object_store；该告警只在所有 API 副本对同一组件持续 5 分钟为 0 时触发。核对 readiness timeout 与对应依赖服务，不要提高 Kubelet probe timeout 来掩盖慢探针，也不要把业务 S3 重试客户端重新用于健康检查。恢复后确认组件 gauge 回到 1、readiness 200 且没有持续增长的 timeout outcome。
- Idempotency dual-write window expiring/expired 告警：即将过期时完成旧 API 排空并切回 digest；确需续期只能通过新的审批编号和受审发布设置新的 UTC 截止时间，禁止原地静默延长。窗口过期后新 generation 请求会返回 `IDEMPOTENCY_MIGRATION_WINDOW_EXPIRED`、503 和 `Retry-After: 60`，旧键重放仍可读取；立即停止继续放量、确认无旧 API 后切回 digest，并重跑 preflight。
- Identity Provider unavailable 告警：核对 `reportflow_authentication_failures_total{reason="identity_provider_unavailable"}`、JWKS HTTPS/TLS/CA、DNS 和 IdP key rotation。确认是依赖故障后保留 503/Retry-After；禁止临时启用 Demo Auth、接受任意算法或关闭证书校验。
- DeepSeek circuit fallback 告警：核对 `reportflow_llm_refiner_requests_total` 中 timeout、remote、invalid、capacity 与 circuit outcome，检查供应商状态、TLS、配额、API key 和响应格式。核心规则建议仍可用，禁止为了恢复语义增强而提高无界并发、取消硬超时或在请求内叠加重试；熔断窗口结束后由单个探针请求恢复。
- Rate-limit source saturation 告警：检查入口攻击流量、Ingress peer 数、`reason=source|credential` 拒绝分布和最近阈值变更。随机 token 攻击应被 source 桶封顶；若合法流量被同一 Ingress peer 聚合，先在 staging 校准 source 上限或增加可信入口分片，禁止改为信任任意 `X-Forwarded-For` 或关闭内置限流。
- HTTP boundary saturation 告警：按 `reason=upload_capacity|body_timeout` 区分上传槽位耗尽和慢体，检查 Ingress 请求超时、客户端速率、API `/tmp`/内存、上传并发与文件上限；先限制异常来源并保留 408/503/Retry-After，不能移除解析前 spool 边界。Invalid Host flood 告警则核对 Ingress 保留的 Host 与 `REPORTFLOW_API_ALLOWED_HOSTS`，合法域名缺失时通过受审 overlay 增加精确值，禁止改为 `*`。
- Worker metrics missing、dependencies unavailable、lag、pending 或 oldest-job 告警：先检查 9090 抓取目标和 Pod readiness，再分别检查 PostgreSQL、Redis、对象存储、Worker liveness、Redis group 和数据库 active job；确认依赖健康后再扩容，避免把故障放大。`queue_depth` 表示 consumer-group lag，`queue_pending` 表示已投递但未确认。
- Generation lease lost 告警：立即按 job ID 核对 Worker 重启/驱逐、数据库延迟和 heartbeat `renewal_error`，确认新 owner 已接管且对象 key 位于不同 attempt 目录。正常 API 取消会被分类为 `outcome="canceled"`，不应进入该告警；若取消仍产生 lost，检查应用与迁移版本是否一致。不要手工延长过期 token、把旧 owner 改回 running，或删除当前 winner 的对象。
- Document render timeout 告警：按 job ID 检查模板/图片规模、Worker Pod 内存和 CPU throttling、子进程退出与 PDF 转换日志，并确认后续任务仍可运行且无残留子进程。先隔离异常输入；没有 staging 压测证据时，不要直接提高超时、地址空间或 Pod 内存，也不要绕过隔离回到主 Worker 渲染。该 outcome 由 `DocumentRenderTimeout` 类型产生；若普通产物校验失败被计为 timeout，或修改中文文案后指标分类变化，应视为发布回退并检查类型化控制流门禁。
- Generation capacity rejection 告警：按 `reason=tenant_active_jobs|global_active_jobs` 区分单租户热点和系统饱和，联合检查 active job 状态、完成速率、Worker readiness、lag 和数据库锁等待。先恢复处理能力或限制上游；只有 staging 容量证据支持时才调整上限，禁止直接清除 queued/running 记录来消除告警。
- Artifact download capacity rejection 告警：联合检查 `reportflow_artifact_download_active`、API Pod 的 ephemeral-storage 使用量、对象存储读取延迟和慢速/中断客户端。先限制入口或恢复存储性能；提高并发数时必须同步验证临时盘预算和内存/网络容量。
- Artifact download integrity failure 告警：视为高优先级完整性事件，暂停下载，保全数据库元数据、对象版本和审计证据，排查错误覆盖、备份恢复或对象存储异常；禁止绕过 SHA-256 校验。
- Dead-letter 告警：保留消息和对应 job，完成输入、任务状态和失败原因审核后才使用 `replay_dead_letter.py`，禁止批量盲目重放。
- Outbox stuck 告警：同时检查数据库 outbox lease、Redis 和 dispatcher 日志；不要手工把事件改成 published。
- Audit/security-event/artifact rollback/image asset cleanup 告警：视为完整性事件，暂停相关写入、下载或清理操作，保存数据库和对象存储证据；关键业务审计失败会回滚同一事务。禁止修改哈希、claim 或 tombstone 来消除告警。

## 备份恢复演练最低记录

备份对象导出后必须生成 Ed25519 签名 v2 bundle；恢复到隔离目录或恢复桶后，先用受控公钥和预期 Key ID 验证 bundle 签名，再验证数据库 dump、对象集合、大小和 SHA-256。校验会拒绝错误签名、旧无签名格式、额外对象、符号链接、路径越界和已存在的输出文件。

密钥要求：

- 私钥只挂载到备份任务，来自 Secret Manager，只读且权限为 `0400` 或 `0600`；不得进入镜像、仓库、命令行内容或恢复环境。
- 恢复环境只使用经发布审批固定的公钥和 Key ID。公钥不是秘密，但必须防替换，并记录其 SHA-256 指纹。
- 轮换时使用新的唯一 Key ID；旧公钥必须保留到其签名备份全部超过保留期。无签名 v1 bundle 不得用于生产恢复。

命令顺序：

1. 在受控环境准备 Ed25519 密钥。演练可使用 `openssl genpkey -algorithm Ed25519 -out /run/secrets/reportflow-backup-private.pem` 和 `openssl pkey -in /run/secrets/reportflow-backup-private.pem -pubout -out ./reportflow-backup-public.pem`，随后把私钥权限收紧为 `0600`；生产密钥由 Secret Manager 生命周期管理。
2. 执行 `python scripts/backup_database.py --output ./reportflow.dump`，并把同一恢复点的对象存储导出到 `./backup-objects`；该包装器从 `REPORTFLOW_DATABASE_URL` 读取 Secret，把密码放入 `PGPASSWORD` 而不是命令行参数。
3. 用同一个 schema head 生成不可覆盖的签名 bundle：`python scripts/backup_bundle.py create --database-dump ./reportflow.dump --objects-root ./backup-objects --schema-revision 0011_idempotency_digest --output ./reportflow-backup.bundle.json --private-key-file /run/secrets/reportflow-backup-private.pem --key-id backup-2026-q3`。
4. 在恢复环境完成 `pg_restore` 和对象恢复后执行：`python scripts/backup_bundle.py verify --database-dump ./restored-reportflow.dump --objects-root ./restored-objects --bundle ./reportflow-backup.bundle.json --expected-revision 0011_idempotency_digest --public-key-file ./reportflow-backup-public.pem --expected-key-id backup-2026-q3`。
5. 执行 `alembic current`，并记录恢复后的 revision。

恢复验证必须使用备份阶段生成且签名有效的 bundle，不能在恢复后重新生成 bundle、替换公钥或修改 Key ID 再自证；bundle 同时验证数据库 dump 和对象集合、大小、SHA-256。每次演练记录：签名 Key ID、公钥指纹、备份时间点、数据库和对象存储版本/快照、恢复耗时、恢复后的 migration revision、抽样模板 SHA-256、抽样产物下载校验和、RPO/RTO 结果。数据库恢复不能替代对象存储恢复，二者必须联合验证。


