# ReportFlow 生产级架构基线

## 1. 目标与边界

ReportFlow 的生产目标是：在多用户、敏感文档、可重试任务和多实例部署下，可靠地完成模板管理、字段标注、报告生成和产物下载。

第一阶段采用“模块化单体 + 异步任务”，保持一个代码仓库和一个领域模型，但将 API、任务执行、存储和外部模型调用解耦。这样可以先获得事务一致性、可观测性和可回滚性，再根据实际吞吐拆分服务。

不把计费、复杂审批、商城和通用 Agent 编排混入文档领域；它们通过事件或 API 接入。

## 2. 目标拓扑

```text
Client / Web UI
      |
  API Gateway / TLS / Rate Limit
      |
  ReportFlow API  -----------  PostgreSQL
      |                              |
      |                              +-- tenants/users/roles
      |                              +-- templates/versions/annotations
      |                              +-- jobs/audit_events/security_events/idempotency
      |
      +-- Object Storage (S3/MinIO): originals, generated artifacts, previews
      |
      +-- Redis: queue, short-lived locks, rate-limit counters
      |
  ReportFlow Worker
      +-- DOCX parser / rule suggestions
      +-- optional DeepSeek/OpenAI-compatible refiner
      +-- DOCX renderer / PDF converter
      +-- retry, dead-letter and terminal-failure handling
```

## 3. 领域边界

- Identity/Tenant：用户、租户、角色和资源访问范围；生产环境要求 OIDC principal 对应的 tenant/user/membership 预先存在，首次访问只做幂等读取和同步，不允许由 token 自动扩大租户或角色边界。
- `Template`：模板版本、原始文件哈希、解析快照和生命周期。 支持 READY 到 ARCHIVED 的软归档，归档只阻断新操作，不删除历史对象。
- `Annotation`：人工确认后的字段定义、目标 block、Schema 版本。
- `GenerationJob`：一次生成请求及其状态、输入快照、输出产物和错误码。
- `Artifact`：不可变的 DOCX/PDF 产物、校验哈希、媒体类型、过期时间和生命周期 tombstone。
- `ImageAsset`：租户范围的图片输入对象，只在数据库保存对象 key、媒体类型、大小和 SHA-256；生成任务用关系表原子引用，表单 JSON 不保存二进制。当前支持 PNG/JPEG/GIF/BMP/TIFF 的正文段落和表格单元格图片。
- `Audit`：身份授予/角色变更/撤销、模板/图片写入、标注/归档、任务接收/取消/终态和保留 tombstone 与对应业务状态在同一 PostgreSQL 事务提交，审计失败即回滚业务变更；容量拒绝、下载等无业务写入事件使用独立追加审计并由失败指标告警。`SecurityEvent` 单独记录认证失败、身份未预置、RBAC 拒绝和身份服务不可用，即使请求尚未解析出 tenant 也能落库。当前没有自助物理删除 API。

模板内容和生成产物属于敏感数据。业务表只保存元数据和对象存储 key，不把大文件或密钥写进数据库。

## 4. 核心状态机

### 模板版本

```text
UPLOAD -> isolated synchronous parse -> READY
                              \-> request rejected (no version committed)
READY -> ARCHIVED
```

当前上传请求在创建版本前完成受限解析；解析失败不会留下可用模板版本。只有 `READY` 版本可以保存标注和创建生成任务。模板版本不可原地修改；重新上传产生新版本，保证历史报告可追溯。

### 生成任务

```text
QUEUED -> RUNNING -> SUCCEEDED
                  \-> FAILED_RETRYABLE -> QUEUED
                  \-> FAILED_FINAL
                  \-> CANCELED
```

任务状态写入数据库，worker 采用至少一次投递；通过 tenant-scoped、域分离的 `idempotency_key_digest` 和输入快照保证重试不会产生不可解释的重复结果，默认不持久化客户端原始键。活动任务可以通过租户范围的幂等取消接口进入 `CANCELED`；取消时间持久化，未发布 outbox 进入独立 `canceled` 状态，运行中的 Worker 在同一事务中被清除 lease 并 fencing，不能提交产物。

## 5. 关键一致性规则

1. annotation 的 `block_id`、`block_uid` 必须属于指定模板版本，且二者必须匹配；不接受静默忽略的脏标注。
2. 生成任务引用不可变的 `template_version_id`、annotation 快照和 form-data 校验结果，不读取“当前最新模板”。
3. `required`、`select.options`、number/date 类型必须在服务端校验；图片字段只能提交 tenant-scoped `asset_id` 引用，客户端 Schema 只用于交互，不能作为安全边界。
4. 原始文件、输入图片和产物写入对象存储后，必须保存大小、媒体类型、SHA-256 和创建时间；任务创建时锁定并原子建立图片资产引用，Worker 读取时再次校验哈希和媒体类型；下载前检查租户权限。
5. S3/MinIO 客户端必须配置连接超时、读取超时和有限标准重试，不能把外部存储故障转化为无限等待。production 必须显式选择 `AES256` 或 `aws:kms` 服务端加密并要求 bucket versioning；每次写入和读取都验证服务端返回的算法，KMS 模式还验证 canonical key ID 和可选 bucket key。服务端未确认加密时写入立即回滚、读取立即拒绝；因此旧未加密对象必须在启用前迁移。preflight 必须完成短生命周期加密对象的写入→按返回的 `VersionId` HEAD→精确删除该版本，并确认 versioning 为 `Enabled`。
6. PostgreSQL 使用四个相互独立的非超级用户角色：migration 只负责 schema ownership/Alembic/授权重放，runtime 只持业务所需的精确表级 DML，provisioner 只创建或更新 tenant/user、增删改 membership 并追加身份审计，不能删除 tenant/user、读取审计或访问其他业务表；backup 只读。Kubernetes migration Secret 只包含 owner 数据库 URL，API/Worker/preflight 只挂 runtime Secret。每次迁移后自动撤销 `PUBLIC` 环境权限并重放授权；放量前 preflight 用 runtime 连接拒绝 owner/高权限属性、database/schema CREATE/TEMP、缺失 DML 和越权 DML。连接池等待、连接、语句、锁等待和空闲事务均有界；运行时默认 30 秒语句、5 秒锁、30 秒空闲事务，迁移为 300 秒语句和 10 秒锁。数据库错误对客户端脱敏为 `DATABASE_UNAVAILABLE`、503 和 `Retry-After`。
7. 所有 HTTP 异常和请求校验错误都返回稳定 `code/message`；统一处理器不得读取 `exc.detail`，Pydantic 校验错误只返回有界 location/code/message，不包含 input、ctx 或 body。业务表单错误还必须经过错误码与固定文案白名单，只允许回传当前已保存 Schema 的字段 key；未知或超长客户端 key 聚合为 `*`，不回显原始字段名、值或内部诊断。
8. 产物和输入图片的自动保留清理均默认关闭。产物只有同时配置 `REPORTFLOW_ARTIFACT_RETENTION_DAYS` 与 `REPORTFLOW_ARTIFACT_CLEANUP_ENABLED=true` 才获得过期时间；图片只有同时配置 `REPORTFLOW_IMAGE_ASSET_RETENTION_HOURS`、`REPORTFLOW_IMAGE_ASSET_CLEANUP_ENABLED=true` 与经发布审批确认的 `REPORTFLOW_IMAGE_ASSET_CLEANUP_APPROVED=true` 才获得过期时间。迁移不回填历史记录。
9. 清理器由 Worker 运行并用 Redis 租约减少重复扫描；产物与图片资产还必须使用 0010 引入的数据库 claim token、`SKIP LOCKED` 和过期接管。每次删除对象前续租并按 token fencing，旧 owner 不能提交 tombstone；图片 claim 同时排除活动任务引用。对象删除成功后，`deleted_at` 与审计在同一事务提交；对象或元数据失败按 token 释放 claim 供下一轮幂等重试。清理 lease 必须大于 S3 单次删除的最坏有界超时并留出余量。
10. 外部 LLM 只能修改候选字段元数据，不能新增、删除或重排规则候选，不能改变 suggestion ID、field key、block target 或直接写入最终报告；部分、重复或畸形响应必须补回完整规则结果。
11. DeepSeek 默认清空 target 原文，但仍会发送字段 label/key/type 等文档派生元数据；启用 API key 前必须完成对应数据合规评估。只有显式开启 `DEEPSEEK_SEND_DOCUMENT_TEXT=true` 后才外发 target 文本。prompt/响应有字节上限，调用有总硬超时、4 路进程内 bulkhead、0.5 秒槽位等待和 3 次失败/60 秒熔断；任何失败立即返回完整规则建议，不在用户请求内重试。`suggestion_source` 只有实际接受至少一项修饰时才是 `rules+llm`。
12. generation job 的持久化错误属于内部诊断信息；API 必须按状态映射到固定公开目录，只允许返回 `GENERATION_CANCELED`、`GENERATION_INPUT_INVALID`、`GENERATION_OUTPUT_INVALID` 或 `GENERATION_FAILED` 及对应固定文案。未知码降级为通用失败，非失败状态不返回残留错误，禁止把数据库 `error_message`、异常堆栈、连接串或对象 key 返回客户端。Outbox 发布失败只持久化异常类型和固定上下文，运维通过 request/job/outbox ID 关联白名单 JSON 日志。内部控制流不得比较异常文案：模板、模板版本、图片、租户、任务和产物缺失使用明确的 `RecordNotFound` 子类型；隔离渲染硬超时使用 `DocumentRenderTimeout`，API 状态与 Prometheus outcome 只按类型分类。
13. 新生成请求同时受租户 active-job 和系统全局 active-job 上限约束；active 状态仅包括 queued、running、failed_retryable。PostgreSQL 先获取全局事务 advisory lock，再锁定 tenant 行并在同一事务中完成计数和插入，避免并发突破阈值；已有 Idempotency-Key 在加锁前后复核，不因满载而破坏重放。容量拒绝返回稳定 429、`Retry-After`、审计事件和有界原因指标。
14. 产物下载不得把完整对象载入 API 内存。每个下载先占用有超时的进程内信号量，再将对象按上限流式写入专用、非符号链接临时目录；只有实际 size 和 SHA-256 与数据库记录一致后才开始响应。客户端中断、准备失败和完整性失败都必须幂等删除临时文件并释放名额。配置必须满足 `REPORTFLOW_MAX_ARTIFACT_BYTES * REPORTFLOW_MAX_CONCURRENT_ARTIFACT_DOWNLOADS <= REPORTFLOW_ARTIFACT_DOWNLOAD_SPOOL_BUDGET_BYTES`，容器临时存储配额不得低于该预算。
15. 每次 generation attempt 必须持有数据库 lease token 和过期时间，并周期续租；成功或失败终态写入必须同时匹配未过期 token。接管后的旧 Worker 被 fencing，不能提交状态。对象 key 必须包含 attempt token，使失败尝试只能回滚自己的对象。0008 是兼容滚动发布的 expand migration，租约列暂时允许旧 Worker 留下 NULL；不能在同一版本加入破坏旧进程的非空约束。
16. 取消必须锁定 tenant-scoped generation job，只允许 queued、running、failed_retryable 转入 canceled；重复取消返回同一 `canceled_at`，其他终态返回冲突。取消事务同时清除 lease、释放图片引用并阻止尚未发布的 outbox；与 Worker 终态提交竞争时只有持锁顺序中的一方成功。Worker 必须把确认后的取消 fencing 记为 `lease outcome=canceled` 并 ACK，不能误报为非预期 lease lost。已开始的隔离渲染可能运行到下一次 lease 检查或硬超时，但其产物永远不能提交。
17. DOCX 回填和可选 PDF 转换必须在 `spawn` 子进程中执行，父 Worker 设置硬超时并在超时后 terminate/kill，POSIX 子进程设置 CPU 与地址空间上限；资源限制无法建立时任务失败，不能退回主 Worker 内执行。PDF 使用无 shell 的 LibreOffice headless 调用、单次独立 UserInstallation profile 和临时目录，输出在读取前校验大小、读取后校验为至少一页的可解析 PDF；启用 PDF 时 preflight 和 Worker 启动都必须完成一次最小 DOCX→PDF 功能转换。子进程和父进程都校验产物结构与大小。单图片与单任务累计图片字节数分别受限，避免大量合法小图片绕过单对象限制。非 POSIX 运行时及容器 OOM/终止行为必须在目标环境另行验收。
18. HTTP 入口必须只接受显式 `REPORTFLOW_API_ALLOWED_HOSTS`，production 禁止公开 OpenAPI 文档；Uvicorn 固定单进程、关闭代理头信任和 Server header，并设置连接并发、listen backlog、keep-alive、优雅退出和不完整 h11 event 上限。模板/图片 multipart 请求必须在 FastAPI 解析前获取上传槽位，在总时限内流式写入有上限的 `SpooledTemporaryFile`；之后模板只允许 1 个文件和 1 个普通字段，图片只允许 1 个文件且不允许普通字段，字段自身也有字节上限。无 `Content-Length` 也必须按实际字节返回稳定 413，慢体返回 408，满载返回 503/Retry-After，所有路径关闭 spool 并释放槽位；Starlette/FastAPI 框架异常也必须进入统一 `code/message` 模型。配置必须同时约束单类上传双份 spool 峰值，以及上传与下载共享 `/tmp` 的组合峰值。

19. `Idempotency-Key` 是不透明身份，不得 trim 或大小写归一化；API 拒绝空值、首尾空白、控制字符和超过 255 字符的值。应用以 `SHA-256(domain UTF-8 || 0x00 || key UTF-8)` 生成单向摘要（客户端仍应使用高熵值，且不得把它当作认证凭据），并以 `(tenant_id, digest)` 唯一索引解决并发竞争。0011 仅扩展摘要列：新行默认 digest-only，查询只在旧行 digest 为空时兼容原始列。旧 API 混跑期间只允许带审批编号和 UTC 截止时间的 dual 写入，窗口最长 24 小时；配置加载和每次新写入都 fail-closed 复核截止时间，窗口剩余一小时及过期均有指标告警。最终 production preflight 必须确认原始列零残留。
20. API readiness 必须并发探测 PostgreSQL、Redis 和对象存储，并在应用内总超时前结束；同一进程的并发探针共享一个 single-flight 任务，避免 Kubelet/负载均衡器同时探测时放大依赖故障。S3 使用与业务读写分离的健康检查客户端，连接和读取各有短超时且总尝试次数为 1；Worker 对同一探针再施加总超时。超时或失败只暴露固定 503，指标仅使用 database、redis、object_store 三个有界组件名，不记录端点或底层异常文本。

## 6. API 方向

统一使用 `/api/v1` 前缀，并保留当前接口作为迁移兼容层：

- `POST /api/v1/templates`：创建模板版本，返回 `template_version_id`。
- `POST /api/v1/image-assets`：上传并校验图片，返回租户范围的 `asset_id`；生成表单用 `{ "asset_id": "..." }` 引用它。
- GET /api/v1/templates：按租户列出当前模板版本，可显式包含归档版本。
- POST /api/v1/templates/{id}/archive：编辑者归档模板版本，操作可审计且幂等。
- `GET /api/v1/templates/{id}`：读取模板和当前解析快照。上传接口在创建版本前完成一次受限、同步解析；当前没有单独的异步 parse 路由。
- `GET /api/v1/templates/{id}/suggestions`：读取规则/LLM 候选及来源。
- `PUT /api/v1/templates/{id}/annotations`：幂等保存人工确认结果。
- `POST /api/v1/generation-jobs`：创建生成任务，必须支持 `Idempotency-Key`；新任务超过租户或全局 active-job 上限时返回 `GENERATION_CAPACITY_EXCEEDED`，已有幂等请求仍返回原任务。
- `GET /api/v1/generation-jobs/{id}`：查询状态、公开错误码、`canceled_at` 和产物信息；错误文案来自固定公开目录，不读取数据库内部诊断文本。
- `POST /api/v1/generation-jobs/{id}/cancel`：租户范围、角色保护且幂等地取消活动任务；其他终态返回 409。
- `GET /api/v1/artifacts/{id}/download`：短时效授权下载。
- `GET /health/live`、`GET /health/ready`：运行状态；production readiness 还必须确认数据库迁移版本等于当前 schema head。开发环境保留 `GET /metrics`，staging/production 则只在独立的 `REPORTFLOW_API_METRICS_PORT`（默认 9091）暴露指标，不在业务端口注册该路由。

同步生成只作为小文件、本地开发和兼容接口；生产默认返回 `202 Accepted` 和 job ID。

## 7. 安全基线

- 无认证、单机文件存储的 `reportflow.api:app` 只用于本地 development；staging、production 或未知环境必须在初始化前拒绝该入口。所有部署清单只能启动 `reportflow.api_server`，并由源码门禁与 wheel 内容检查防止兼容入口变成认证旁路。
- 外部流量必须经过 TLS、请求体大小限制、速率限制和超时控制；API 只接受显式 Host 白名单，production 禁止公开 OpenAPI 文档。JSON 同时检查 Content-Length 和实际 ASGI body；multipart 在解析前按路径限制实际字节、总传输时间和并发 spool，限制 Bearer header 长度。生产响应包含 HSTS、nosniff、DENY frame、no-referrer 和受限 Permissions-Policy；Ingress 必须保留目标外部 Host，Kubernetes 探针显式使用内部受信 Host。
- API 内置基于 Redis bucket 的双层分布式限流：所有业务请求先进入服务端 socket peer 的 source 桶，携带有界凭证时再进入 credential 桶；随机 Bearer token 只能更换 credential 桶，不能绕过 source 上限。source 身份不读取未经信任的 `X-Forwarded-For`。生产 Redis 不可用时请求 fail-closed，健康检查不消耗额度。
- API 使用 OIDC/JWT；token 在联网前校验允许算法和有界 `kid`，JWK 算法必须与 token 完全一致。`tenant_id` 与 `reportflow_tenant_id` 同时出现时必须完全一致，租户标识不做空白归一化，`sub` 拒绝控制字符。JWKS 获取使用有界 TTL、单飞锁、未知 `kid` 强刷限频和故障退避；IdP 网络故障返回 503/Retry-After，不能伪装成 401。每条 `/api/v1` 业务路由必须先认证再执行显式 `member` 或 `editor` 门槛，路由与最低角色由发布静态白名单约束；每个查询和下载还必须带租户范围过滤，不能只依赖 URL 中的 ID。生产环境禁止由 token 自动创建 tenant/user/membership，token 角色不能提升数据库权限，membership 数据库记录是最终角色权威；授予、角色变更和撤销必须通过携带审批 request ID 的短时 provisioner 命令完成，并与不含 subject/email 的审计同事务提交；数据库外键不能被绕过。
- API key 只来自 Secret Manager/环境注入，禁止进入源码、日志、异常和数据库；生产 DeepSeek 与显式 S3 endpoint 必须使用 HTTPS。PostgreSQL 必须使用 asyncpg 兼容的 `ssl=verify-full` 并校验证书/主机名，Redis 必须使用 `rediss://`，客户端强制证书和主机名校验；私有 CA 只能通过只读 Secret 挂载，不能降级为不验证证书。
- Python runtime/test/build 依赖除精确版本外还固定官方 PyPI 非 yanked wheel 的 SHA-256；CI 和镜像构建强制 hash-checking mode 与 wheel-only，禁止 sdist、URL、额外索引指令或无哈希回退。刷新哈希不自动升级版本，版本变更必须独立评审。
- 数据库运行时角色不能是数据库/schema/table owner、超级用户或 migration 角色成员，不能持有 CREATE、TEMPORARY、TRUNCATE、REFERENCES、TRIGGER 等非业务权限。审计/安全事件对运行时只授予 INSERT；身份表只授予 SELECT。角色 bootstrap、所有权要求和迁移后授权重放见 `deploy/postgres`。
- 对象存储除应用层 SSE/版本检查外，还必须在平台侧启用 bucket policy，拒绝明文传输、缺失加密头和错误算法；仓库提供 `deploy/s3` 的 AES256 基线。KMS key ID 只通过 Secret Manager 注入，真实 bucket policy、KMS 授权、版本生命周期和复制策略由目标平台验收。
- DOCX 解析在受限子进程中执行：父进程有硬超时，POSIX 子进程有 CPU 配额和可配置地址空间上限；生产 Worker/API 容器还必须通过非特权用户、只读根文件系统、资源限制和 NetworkPolicy 完成网络、内存和临时目录隔离。
- 对上传文件校验扩展名、ZIP/DOCX 结构、媒体类型、压缩炸弹风险和大小；生成文件再次校验。对象存储读取在适配器内部按上限流式处理；下载链路先落专用临时盘并完成大小与哈希校验，再以流式响应发送，避免完整对象常驻 API 内存或未校验内容提前发给客户端。
- DOCX 还限制条目数、解压后总大小、单条目压缩比和重复 ZIP 条目；产物限制总大小并复核 DOCX ZIP 结构。
- 审计事件只追加不覆盖，记录 actor、tenant、resource、action、request_id、结果和时间；关键业务状态与审计行必须同事务提交，禁止先提交业务状态再尽力补写审计。
- 备份恢复必须同时覆盖 PostgreSQL 和对象存储，并用备份阶段生成的 Ed25519 签名 v2 bundle 严格校验数据库 dump、对象集合、大小、SHA-256 和 schema revision；恢复目录中的额外对象或符号链接必须失败。备份任务独占私钥，恢复端只信任经发布审批固定的公钥与 Key ID；无签名 v1 bundle 不构成生产恢复凭证。
- Worker 收到 SIGTERM/SIGINT 后停止接收新消息并关闭资源；被回收但仍由其他 Worker 持有租约的 running 任务不 ACK，避免进程崩溃后任务永久丢失。

## 8. 可观测性

每个请求和任务都带 `request_id`，任务额外带 `job_id`。至少记录：
- staging/production API 在独立的 `REPORTFLOW_API_METRICS_PORT`（默认 9091）暴露请求指标，业务端口不注册 `/metrics`；Worker 在独立的 `REPORTFLOW_WORKER_METRICS_PORT`（默认 9090）暴露任务、LLM、Outbox 和队列指标。每个容器只运行一个 API/Worker 进程，通过 Pod 副本扩容，避免 Prometheus registry 和端口绑定冲突。

- API 请求量、延迟、状态码和限流数；Host、请求体过大、慢体和上传容量拒绝通过 `reportflow_http_boundary_rejections_total` 的固定 reason 观测；无效凭证与 IdP/JWKS 不可用使用 `reportflow_authentication_failures_total` 的不同有界 reason，身份未配置和 RBAC 拒绝通过 `reportflow_authorization_denials_total` 观测；
- 审计写入失败数；审计失败不应静默，必须通过 `reportflow_audit_write_failures_total`、`reportflow_security_event_write_failures_total`、`reportflow_artifact_cleanup_total`、`reportflow_image_asset_cleanup_total` 和 `reportflow_artifact_write_rollback_total` 告警。
- 解析/LLM/PDF/回填各阶段耗时、重试数和失败错误码；LLM outcome 区分 accepted、prompt limit、capacity、circuit、timeout、invalid 和 remote fallback，并提供 latency；当前实现还暴露 HTTP、生成阶段、outbox publish outcome 和终态任务指标。
- consumer-group lag、pending/dead-letter 深度、任务年龄、终态失败任务数、容量拒绝和未确认消息回收情况；成功确认和死信转移均以 Redis 事务执行 ACK + XDEL，防止源 stream 无界增长；API 以 `reportflow_api_dependency_ready{component}`、readiness outcome 和 duration 观测并发限时探针，Worker 另以 `reportflow_worker_dependency_ready` 和独立 readiness marker 表示 PostgreSQL、Redis、对象存储是否可用，不能用进程存活替代依赖就绪；
- 上传大小、产物大小、LLM token/cost（若供应商提供）；
- 活跃模板、成功生成数、下载 active 数，以及 completed、interrupted、capacity_rejected、integrity_failed 等有界下载 outcome。

日志禁止记录原始文档正文、表单值、Authorization header 和 API key。生产入口强制 `REPORTFLOW_LOG_JSON=true`；JSON formatter 只允许 request/job/resource/artifact/outbox ID、error code 和 lifecycle context 等固定字段，不自动展开任意 `extra`。异常只记录异常类型和文件/行号/函数调用帧，不记录可能包含文档、连接串或供应商响应的异常字符串。

`deploy/observability/prometheus-rules.yaml` 提供 API/Worker process-missing、API/Worker dependency-readiness、API 5xx/p95、生成/下载容量拒绝、下载完整性失败、lag/pending、任务年龄、死信、outbox、审计/安全、图片保留清理和对象完整性告警；API 与 Worker Pod 都声明 Prometheus scrape，API 指标流量由 NetworkPolicy 限制到 metrics namespace。阈值必须在目标环境校准，并由 Runbook 和 on-call 路由承接。

## 9. 分阶段交付与门槛

### P0：核心可靠性

- 模板 ID 路径安全、上传大小限制、原始文件哈希、原子元数据写入；
- annotation 目标校验、服务端 Schema 校验、稳定错误模型；
- 生成输入快照、幂等键摘要、结构化日志和 live/ready health check；
- API/服务/渲染负向测试。

### P1：生产运行底座

- PostgreSQL repository、S3/MinIO storage adapter、Redis queue 和事务 outbox；
- API/worker 分离、任务状态机、重试和终态失败记录；
- JWT/OIDC、租户隔离、RBAC、审计；
- Docker Compose 本地环境和 Kubernetes/Kustomize 部署基线；API/Worker 默认非 root、只读根文件系统、禁用提权并丢弃 Linux capabilities。
- Kubernetes 基线包含非 root、只读根文件系统、资源限制、PDB、Worker 独立 liveness/readiness 探针、NetworkPolicy 和集群内生产 preflight Job；readiness 只在 PostgreSQL、Redis、对象存储探测成功后更新，依赖故障时 Pod 保持存活但退出 Ready；TLS、边缘限流、CNI 实际执行和备份仍需平台验收。
- scripts/staging_fault_drill.py 将 Redis/MinIO 故障和 Worker 暂停恢复固化为可重复 staging 验收；它不能替代目标集群的数据库、对象存储、OIDC 和网络故障演练。

### P2：文档能力与体验

- 图片真实回填已覆盖正文段落和表格单元格中的图片关系；页眉页脚、文本框、嵌套表格和复杂版式仍需单独验收；
- PDF 转换已纳入受限渲染子进程，使用 LibreOffice headless 和 PyMuPDF 产物校验；目标镜像仍需做中文字体、复杂版式和并发转换验收；
- 基础 Web UI 已覆盖模板上传、字段确认、表单填写、图片上传、任务进度和产物下载；复杂版式编辑和多租户管理控制台仍需后续交付；
- 大文档性能、并发、故障恢复和数据保留策略验证。

### 上线门槛

未完成以下项目，不宣称生产可用：真实依赖安装与启动、迁移回滚、API 集成测试、worker 重试测试、权限负测、上传安全测试、产物哈希校验、备份恢复演练和至少一次真实 PostgreSQL/Redis/S3 staging 端到端运行。
