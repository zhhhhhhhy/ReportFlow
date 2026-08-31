# Release Readiness

本文件记录当前 checkout 的可验证证据和正式上线前的未闭合门槛。它不是生产批准单；目标环境验收完成后应由发布责任人更新。

## 已验证

| 门槛 | 当前证据 | 结论 |
| --- | --- | --- |
| Python runtime/test/build 依赖可复现安装 | 三个 lock 文件精确固定版本并白名单化官方 PyPI 非 yanked wheel SHA-256；CI/Docker 强制 `--require-hashes --only-binary=:all:`，本地源码再以 `--no-build-isolation --no-deps` 安装；离线结构门禁拒绝无哈希、重复/乱序哈希、URL、索引指令和 sdist 回退 | PASS |
| 单元、仓储、API/Worker 本地闭环 | `256 passed`，包含上传、租户隔离、幂等、outbox、consumer-group lag/ACK+XDEL、租户/全局容量背压、重试、产物哈希、下载流式落盘/限并发/异常清理、PostgreSQL/Redis TLS fail-closed、S3 SSE/版本控制 fail-closed、PostgreSQL 查询/锁/空闲事务超时、数据库最小权限、wheel 哈希锁及 unsafe lock 负测、超时演练环境防误用、任务 lease heartbeat/stale-owner fencing、API/Worker readiness、全 API 错误目录/表单反射防护/outbox 异常脱敏、类型化失败分类、11 条业务路由显式 RBAC 门禁、数据库角色覆盖 token 角色、撤销 membership 后只读接口稳定 403 与 security event、OIDC 租户声明冲突/空白和 subject 控制字符拒绝、Bearer header 限制、任务取消幂等/outbox 抑制/运行中 fencing、隔离 DOCX 解析与渲染、图片上传/累计预算/回填、产物/图片过期 claim-token fencing、关键业务写入与审计同事务故障注入、恢复清单、签名发布包、security event、指标服务器生命周期、依赖故障恢复、结构化日志脱敏与入口顺序、告警契约、Worker schema gate、生产 preflight 和敏感文本脱敏 | PASS |
| 身份生命周期可运维 | scripts/provision_identity.py 支持幂等 provision、角色变更与 revoke；按 tenant advisory lock 串行，要求审批 `request_id`，变更与无 PII 的追加审计同事务提交，审计失败回滚。PostgreSQL 执行前验证 provisioner 精确权限：tenant/user 只可 SELECT/INSERT/UPDATE，membership 可 DELETE，audit 只可 INSERT，其余业务表无权访问；失败输出不含数据库 URL | PASS（目标 PostgreSQL/IAM 短时凭据和审批系统关联仍需 staging 验收） |
| API 错误披露边界 | HTTPException 使用固定状态目录且不读取 `exc.detail`；Pydantic 校验不返回 input/ctx/body；表单问题按已知 code、固定文案和已保存 Schema key 二次净化，未知/超长 key 聚合为 `*`。generation job 未知持久化码降级为通用失败，内部 `error_message` 不进入响应；Outbox 只持久化异常类型与固定上下文。运行时故障注入与 AST 发布门禁共同拒绝原始字段、值、连接串、对象 key、`exc.issues` 或 `str(exc)` 穿透 | PASS |
| Idempotency-Key 数据最小化 | API 不再 trim 后改变键身份，拒绝首尾空白、控制字符和超长值；应用以域分离 SHA-256 摘要做 tenant-scoped 唯一键，默认新行只写摘要，兼容查询仅在 digest 为空时读取旧列。0011 以 expand migration 增加约束和并发唯一索引；dual 写入必须绑定审批编号和最长 24 小时的 UTC 截止时间，配置加载与每次新写入均 fail-closed 复核，过期后新请求返回稳定 503，旧请求仍可重放，并有到期指标与告警。production preflight 在 digest 模式拒绝任何原始键残留，wheel 和静态门禁固定上述契约 | PASS（新库与清除完成后的库；历史升级行见未闭合门槛） |
| 类型化失败控制流 | 六类租户范围资源缺失均使用 `RecordNotFound` 子类型，generation API 直接捕获 `ImageAssetNotFound` 返回稳定 422；隔离渲染超时使用 `DocumentRenderTimeout` 驱动 timeout 指标。源码中内部异常文案比较已清零，仅保留 Redis `BUSYGROUP` 外部协议错误码例外；运行时子类型断言和三类 AST 负测防止回退 | PASS |
| 恢复对象可验证 | recovery_manifest.py 生成并校验对象大小、SHA-256 和 schema revision，含篡改/版本错配测试 | PASS |
| 联合备份真实性与完整性 | `scripts/backup_bundle.py` 生成 Ed25519 签名 v2 bundle，将 PostgreSQL dump 哈希与对象恢复清单绑定；恢复端要求受信公钥与预期 Key ID，并拒绝签名/数据篡改、错误密钥、旧无签名格式、额外对象、schema revision 错配、私钥权限过宽、符号链接和输出覆盖 | PASS（真实 Secret Manager 密钥注入、轮换和恢复演练仍未完成） |
| 备份命令凭证边界 | `scripts/backup_database.py` 将 asyncpg URL 转为 libpq 参数，密码只进入子进程环境，禁止覆盖已有文件、符号链接和交互式密码提示 | PASS（目标环境仍需执行 pg_dump） |
| 源码和迁移可编译 | `python -m compileall -q src tests migrations scripts` | PASS |
| 数据库迁移可升级/回滚 | Alembic offline upgrade 与 downgrade 0011_idempotency_digest:base，包含既有状态迁移及 0011 幂等摘要列、校验约束、事务外并发唯一索引的创建/删除 | PASS |
| 数据库执行故障边界 | API、Worker、身份预置和 Alembic 均使用有界 PostgreSQL 连接参数；运行时与迁移分别配置语句和锁等待上限，空闲事务有上限，非法组合 fail-closed；API 数据库异常返回脱敏 503、`DATABASE_UNAVAILABLE` 和 `Retry-After`；`scripts/postgres_timeout_drill.py` 提供 staging-only、无业务表写入、脱敏的真实取消与连接回收验收 | PASS（脚本仍需在真实 staging PostgreSQL 执行） |
| 数据库凭据与最小权限边界 | migration/runtime/provisioner/backup 四角色分离；Alembic 只加载最小迁移配置，migration Job 独占 owner Secret，升级后撤销 ambient `PUBLIC` 权限并重放精确表级授权；API/Worker/preflight 只挂 runtime Secret。只读父表锁改为事务 advisory lock，审计/安全事件保持 INSERT-only；preflight 拒绝高权限属性、DDL/TEMP、缺权和越权 DML；静态门禁与签名发布包双向拒绝 Secret 串用 | PASS（目标 PostgreSQL 角色、所有权、实际 GRANT/REVOKE 与权限负测仍需 staging 验证） |
| DOCX 解析资源隔离 | `REPORTFLOW_DOCX_PARSE_MEMORY_BYTES` 通过 POSIX 子进程 `RLIMIT_AS` 限制地址空间，结合父进程硬超时、CPU 配额和 ZIP 解压上限；有资源限制回归测试 | PASS（Windows/目标容器仍需验收） |
| DOCX/PDF 生成资源隔离 | 回填与 PDF 转换在 `spawn` 子进程运行；父进程硬超时并 terminate/kill，POSIX 子进程设置 CPU/1 GiB 地址空间上限，限制建立失败即拒绝；PDF 使用无 shell LibreOffice、独立 profile/临时目录，并在读取前限大小、读取后用 PyMuPDF 校验至少一页；启用时 preflight 与 Worker 启动都执行最小 DOCX→PDF 功能探针，API/Worker 在禁用时 fail-closed；超时有独立指标与告警 | PASS（目标镜像 OOM、真实 LibreOffice 中文字体/复杂版式/并发和非 POSIX 行为仍需验收） |
| 图片资产输入链路 | `POST /api/v1/image-assets`、PNG/JPEG 等安全探测、租户隔离、任务原子引用、哈希复核、单任务累计 100 MiB 图片预算和正文/表格图片关系回填有正负测试；经审批后必须用保留小时数、清理开关和显式审批标记共同启用，Worker 以 Redis 租约、数据库 claim token、删除前续租和 stale-owner fencing 只清理过期无引用对象，tombstone 与审计同事务提交；默认仍 fail-closed | PASS（自动物理清理未启用，真实 versioned S3 删除与恢复仍需 staging 验收） |
| 本地兼容 API 隔离 | 无认证的 `reportflow.api:app` 仅允许 development；staging、production 和未知环境在创建本地服务或目录前即拒绝启动，Docker/Compose/Kubernetes 只使用 `reportflow.api_server`，源码静态门禁与 wheel 内容检查共同防止保护丢失 | PASS |
| 基础 Web UI | 生产 API 同源提供模板上传、建议确认、表单填写、图片上传、生成轮询、任务取消和产物下载；静态资源有 CSP/no-store，凭证不写 localStorage | PASS（浏览器兼容性仍需目标环境验收） |
| 模板版本生命周期 | TemplateVersion 已实现租户范围列表、READY 到 ARCHIVED 软归档、归档后阻止新生成、已入队任务继续处理和审计事件；归档与标注写入有行锁状态保护，状态与审计事件同事务提交 | PASS |
| 关键业务审计一致性 | 模板/图片创建、标注/归档、generation request/取消/成功/失败、产物和图片 tombstone 均由仓储在业务事务内 staging `audit_events`；SQLite FK 故障注入证明非法 actor 会同时回滚模板、任务、outbox、artifact 和 tombstone；静态门禁拒绝关键 action 回退到 post-commit best-effort | PASS（真实 PostgreSQL 故障注入仍需 staging 验收） |
| 部署文件结构 | Docker Compose 和 Kubernetes/Kustomize YAML 解析通过；API/Worker PDB、滚动更新、跨可用区分散、资源限制、只读根文件系统、Worker 独立 liveness/dependency-readiness 探针、NetworkPolicy、独立 migration/runtime Secret 引用和集群内 preflight Job 已纳入基线 | PASS |
| 不可变发布身份 | 四个 Kubernetes workload 的 base image 固定为不可拉取的 `reportflow.invalid` 全零 digest，不能把 base 误当生产清单；`scripts/release_bundle.py` 只接受显式 registry 的完整 sha256 digest，以 Ed25519 签名绑定目标 image、CycloneDX SBOM、完整 source revision、应用 schema head 和全部渲染 YAML，为 Job 生成 revision 唯一名称并给 workload/Pod 写入发布注解；验证端要求外部 expected image/source/Key ID，拒绝可变 tag、错误密钥、签名或文件篡改、额外文件、符号链接和输出覆盖 | PASS（真实 registry digest 扫描、registry 签名、Secret Manager 密钥注入、admission 和部署后 Pod imageID 仍需目标平台验收） |
| Redis 死信、源流保留与重放 | 正常确认执行原子 XACK+XDEL，depth 使用 consumer-group lag；DLQ 事务同时 XADD/XACK/XDEL，含投递阈值、指标、审核后单条重放和 fail-closed 测试 | PASS |
| generation job 租约与 fencing | 0008 expand migration 增加 nullable token/expiry 和索引以兼容滚动升级；新 Worker 每 30 秒续租 300 秒，终态写入要求未过期 owner token；接管后旧 token 被拒绝，每个 attempt 使用独立对象 key，含续租、过期接管、错误 token、旧 owner 提交和对象隔离负测 | PASS（真实 PostgreSQL 多 Worker 强杀/接管仍需 staging 验收） |
| generation job 取消生命周期 | `POST /api/v1/generation-jobs/{id}/cancel` 按 tenant 加行锁，只允许活动状态进入 canceled，重复取消保留同一 `canceled_at`，其他终态冲突；事务同时清 lease、释放图片引用并将未发布 outbox 标记 canceled。运行中旧 owner 的 heartbeat/终态写入被 fencing，Worker 将确认后的取消分类为 lease `canceled` 并 ACK，不误触发 lost 告警 | PASS（真实 PostgreSQL Worker 停止/运行中取消竞态仍需 staging 故障演练） |
| 任务容量背压 | 租户与全局 active-job 上限在创建事务中校验；PostgreSQL 使用全局与 tenant-scoped 事务 advisory lock，幂等请求前后复核；429、Retry-After、审计、拒绝原因指标和告警均有测试 | PASS（真实 PostgreSQL 并发阈值仍需 staging 压测） |
| 分布式限流防绕过 | Redis 事务同时计 socket-source 与 credential 桶；未认证请求使用较低上限，随机 Bearer token 无法绕过 source 上限；source/credential 拒绝原因有界并提供 source 饱和告警 | PASS（Ingress peer 汇聚阈值仍需 staging 校准） |
| OIDC JWKS 运行时边界 | token 联网前拒绝异常算法/`kid`，JWK 算法必须精确匹配；`tenant_id` 与兼容声明同时存在时必须完全一致，租户首尾空白、异常 `sub` 和未知角色 fail-closed；JWKS 使用显式 TTL、单飞锁、未知 `kid` 强刷限频和故障退避；IdP 网络故障返回 503/Retry-After 并写独立 security event/指标，preflight 强制拉取兼容签名密钥 | PASS（目标 IdP、私有 CA、真实轮换与故障恢复仍需 staging 验收） |
| DeepSeek 可选依赖隔离 | LLM 只允许修改元数据；部分/重复响应保持全部规则候选、顺序、ID/key/targets 不变；真实 source 只在接受修饰时标记 `rules+llm`；prompt/response 上限、总硬超时、并发 bulkhead、槽位等待和熔断均有界，失败无内联重试并立即回退完整规则结果 | PASS（目标 DeepSeek 配额、故障、延迟和合规审批仍需 staging 验收） |
| HTTP 入口与上传资源边界 | production 禁止 OpenAPI 文档并仅接受精确 Host 白名单；Uvicorn 单进程关闭代理头信任和 Server header，配置连接并发、backlog、keep-alive、优雅退出及 h11 不完整事件上限。multipart 在 FastAPI 解析前获取槽位并按实际字节/总时限写入可滚盘 spool，无 Content-Length 超限稳定 413、慢体 408、满载 503/Retry-After；超限/超时关闭 spool 并释放槽位，模板限定 1 文件+1 字段、图片限定 1 文件+0 字段并限制字段字节，框架解析异常进入统一错误模型；上传双份 spool 与上传+下载共享 `/tmp` 峰值均 fail-closed，Kubernetes 探针使用受信 Host；有 Host 非法端口、chunked 超限/超时、多文件/字段、容量和预算负测及边界告警 | PASS（真实 Ingress 慢体、并发大文件、ephemeral-storage 驱逐和阈值仍需 staging 验收） |
| 大产物下载资源边界 | 对象存储 `copy_to` 按上限写入专用临时目录，响应前复核 size/SHA-256；进程内信号量超时返回稳定 503/Retry-After，完成、中断、篡改和准备失败路径幂等清理文件并释放名额；配置校验并发乘积不超过 1 GiB spool 预算，Compose/Kubernetes 临时存储契约纳入供应链检查 | PASS（真实 S3 大文件、慢客户端与 Pod 驱逐仍需 staging 验收） |
| S3 静态加密与版本保护 | production 强制 `AES256` 或 `aws:kms` 且要求 bucket versioning；PUT/GET 校验响应算法，KMS 模式校验 canonical key ID 和 bucket key，未确认写入按精确版本回滚、读取拒绝；preflight 执行加密 Put/指定 `VersionId` 的 Head/Delete 并检查 versioning；仓库包含 TLS/SSE bucket policy 基线 | PASS（真实目标 bucket、KMS 权限、审计日志、旧对象迁移与无残留探针仍需 staging 验收） |
| Worker 生命周期与滚动发布语义 | 指标服务器在 runtime/schema 启动失败和正常退出时显式关闭；SIGTERM/SIGINT 后停止接收新任务，180 秒 Pod grace 支持在途任务排空；活跃任务周期续租，强杀后最多等待 300 秒可重领，旧 owner 不能提交；非开发环境启动校验 schema head | PASS（目标集群强杀时序仍需验收） |
| 跨进程 Worker 指标 | Worker 独立 metrics 端口、dependency-ready、队列 depth/pending/dead-letter、活动任务年龄、终态失败和 outbox pending Gauge、产物与图片资产清理 outcome、job lease renewed/lost/renewal_error/canceled，以及 Prometheus Pod scrape 标注 | PASS |
| 告警规则与指标隔离 | production API 指标独立监听 9091，业务端口不注册 `/metrics`；API/Worker Pod 均声明 scrape，NetworkPolicy 仅允许 metrics namespace；规则覆盖 process-missing、source 限流饱和、Identity Provider unavailable、DeepSeek circuit fallback、Worker dependencies unavailable、可用性、积压、死信、outbox、lease lost、document render timeout、图片资产清理失败和完整性，`check_observability.py` 已接入 CI | PASS（PromQL admission、阈值与告警路由仍需目标环境校准） |
| 认证与授权拒绝观测 | API 指标区分无效凭证与 Identity Provider 不可用，并记录身份未配置和 RBAC 拒绝；所有 11 条 `/api/v1` 业务路由先认证再执行显式最低角色门槛，静态白名单拒绝漏门槛或未经安全评审的新路由；`security_events` 持久化拒绝/依赖失败结果，即使 tenant 未解析也可记录；日志不记录 token、JWKS 端点或文档内容 | PASS |
| 结构化日志边界 | API/Worker 专用入口在业务启动前配置 JSON 日志；固定白名单输出关联 ID，拒绝任意 extra、表单、Authorization 和 API key，异常只输出类型与调用帧；production 禁止关闭 JSON 日志 | PASS（日志采集器与保留策略仍需目标平台验收） |
| 静态供应链与 CI 镜像门槛 | scripts/check_supply_chain.py 检查三类依赖的精确版本、wheel SHA-256 与 hash-only 安装入口、业务路由 RBAC 白名单，Dockerfile 基础镜像 digest、第三方 Action SHA、迁移回滚、wheel 行为、数据库 Secret 隔离、Kubernetes fail-closed digest、签名发布包、容器硬化和 S3 策略；当前平台已成功按锁下载全部 wheel 并从隔离 wheelhouse 完全离线安装。CI 对精确镜像阻断可修复 HIGH/CRITICAL 漏洞并生成 CycloneDX SBOM | PASS（本机仍不能执行容器镜像扫描或生成镜像 SBOM） |
| 仓库密钥边界 | `scripts/check_no_secrets.py` 输出 `NO_LITERAL_SECRETS`；DeepSeek key 不写入源码 | PASS |
| 生产配置 fail-closed | production 拒绝未知环境、Demo Auth、SQLite、明文 PostgreSQL/Redis、非 `ssl=verify-full` 数据库连接、缺失 S3/OIDC、非 HTTPS OIDC/S3/DeepSeek、未配置 S3 SSE 或未要求 bucket versioning；rediss 客户端强制证书和主机名校验 | PASS（目标 CA、真实握手、KMS 授权与旧对象迁移仍需 staging 验收） |
| Readiness 迁移门槛 | production `/health/ready` 额外要求 `alembic_version=0011_idempotency_digest`，迁移未完成时不接流量，并有旧版本负测 | PASS |
| Readiness 故障隔离 | API 并发探测 PostgreSQL、Redis、对象存储，使用 2.5 秒应用总超时和进程内 single-flight 合并并发调用；S3 另建连接/读取各 1 秒、总尝试次数 1 的健康检查客户端，Worker 再施加同一总超时。超时稳定返回 503/Retry-After，恢复后下一次检查成功；按三个固定组件输出 gauge，并在所有 API 副本持续失败时告警 | PASS（目标网络、DNS、S3 SDK 线程退出时序仍需 staging 故障演练） |
| 生产 preflight | `scripts/production_preflight.py --require-production --json` 校验配置、OIDC JWKS、数据库/schema head、runtime 精确权限矩阵、原始幂等键零残留、Redis、对象存储加密写入/读取/精确版本清理和 bucket versioning；dual 模式额外复核限时审批窗口仍有效，但原始键检查仍只返回 skipped，不能作为最终上线证据；异常只输出有界状态或类型 | PASS（真实依赖与角色仍需 staging 执行） |

## 尚未闭合

| 门槛 | 原因 | 上线前动作 |
| --- | --- | --- |
| 历史原始 Idempotency-Key 清除 | 0011 是可回滚 expand migration，故不在 schema 事务内做不可逆数据清除；当前会话也未获得删除历史原始键的单独授权，仓库因此不含可执行清除命令。已有数据库升级后可以处于经审批的 dual 兼容窗口，但这不是最终生产状态 | 取得单独变更审批并验证备份；停止 generation 写流量、排空旧 API，使用受审维护程序按与应用相同的域分离 UTF-8 摘要规则分批回填并清空旧列，业务变更与无键值审计同事务提交。切回 digest/关闭 dual 审批，要求 `idempotency_raw_keys=passed`；清除后没有受验恢复方案不得降级到 0010 |
| 真实 Docker staging | 当前主机 /var/run/docker.sock 对当前用户 permission denied；本机也没有 PostgreSQL/Redis/MinIO 二进制 | 在 CI runner 或目标 staging 集群依次构建 `reportflow:dev`、完成镜像扫描、`docker compose up -d`，再执行 scripts/staging_smoke.py 和 scripts/staging_fault_drill.py |
| 真实依赖兼容性 | 当前本地 E2E 使用 SQLite、Fake Redis 和 LocalObjectStore；不能替代 PostgreSQL/Redis/S3 证据 | 至少完成一次真实三依赖上传→异步生成→下载哈希闭环；对目标 S3 验证 SSE 响应、KMS 权限（如适用）、versioning、精确 `VersionId` 探针清理，并完成需保留旧对象的加密迁移清单 |
| 真实 PostgreSQL 角色隔离 | 本地已验证策略生成、精确矩阵、Secret 引用和失败脱敏，但当前没有目标 PostgreSQL/DBA 权限，无法证明真实角色继承、ownership、默认权限和 advisory lock 行为 | 在专用 staging DB 以平台管理员应用 `deploy/postgres` bootstrap，分别注入四类凭据；运行 migration/preflight，确认 `database_privileges=passed`，再证明 runtime 的 DDL、TEMP、identity 写入、audit/security 读取和禁用 DML 全部失败；provisioner 的非身份表访问、audit 读取/修改、tenant/user 删除也全部失败，而 provision/role-change/revoke 原子审计和正常上传/生成/清理成功 |
| OIDC/RBAC 真实验收 | 当前已验证 JWT 签名、算法/`kid` 绑定、audience、过期、冲突 tenant claim 拒绝、租户隔离、11 条路由最低角色、数据库 membership 权威、JWKS 缓存/限频/退避和 503 分类，但未接入目标 IdP | 用目标 issuer 做成员/editor/admin、membership 实时撤销、无权限、跨租户、真实 key rotation、JWKS TLS/超时/恢复和 preflight 负测 |
| 备份恢复与数据保留 | 已有新产物/图片保留配置、过期访问拒绝、模板软归档、Redis 清理租约、产物/图片 claim-token fencing 和 deleted_at tombstone；当前默认关闭，尚未确定正式保留天数和历史数据范围 | 先按 docs/DATA_RETENTION_POLICY.md 确认各类数据期限；再配置新产物与图片保留并设计原始模板销毁；联合恢复 PostgreSQL 和对象存储并记录 RPO/RTO，不对历史数据自动回填 |
| TLS、Ingress、CNI 实际执行、目标 registry 扫描与镜像签名 | API 已有 Redis 分布式限流，仓库已提供 NetworkPolicy baseline、CI 本地镜像漏洞门槛、不可部署的 base 占位镜像和 Ed25519 签名发布包，但边缘 TLS/Ingress、CNI 实际执行、目标 registry digest 扫描/签名及 admission 仍由平台提供 | 在目标 registry 扫描并签名精确 digest，用 Secret Manager 发布密钥生成并由独立公钥验证 release bundle，部署后核对 Pod imageID 与批准 digest，再验证限流阈值和 CNI |
| 资源隔离与压力/故障演练 | 已有压力探针和 scripts/staging_fault_drill.py，可演练 Redis/MinIO readiness 故障与 Worker 暂停恢复；本机尚未实测 Docker staging，DB/S3/OIDC/集群级演练仍未完成 | 在 CI/目标 staging 执行压力探针、容量 429/恢复、PostgreSQL advisory-lock 并发压测、`statement_timeout` 取消、`lock_timeout` 释放和故障脚本，并补充 PostgreSQL/S3/OIDC/Worker 崩溃、lease heartbeat 中断与 stale-owner fencing、DOCX/PDF 渲染超时与容器 OOM、子进程残留检查、毒消息、并发大产物下载、慢客户端中断和 ephemeral-storage 压力证据 |

## Go/No-Go

只有“已验证”全部保持 PASS，并且“尚未闭合”全部有目标环境证据后，才能把版本标记为生产发布。当前结论是：**生产化基础完成，正式生产上线未批准**。
