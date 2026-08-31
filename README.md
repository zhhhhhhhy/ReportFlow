# ReportFlow Standalone

一个从大型 Agent 平台中抽离出的、聚焦 DOCX 报告模板自动填写的独立系统。runtime、测试与构建依赖分别固定在三个 lock 文件中；每个精确版本只接受官方 PyPI 元数据中登记的非 yanked wheel SHA-256，安装入口强制 `--require-hashes --only-binary=:all:`。升级版本需单独评审；版本确认后用 `python scripts/refresh_dependency_hashes.py --write` 刷新 wheel 哈希并重新执行完整测试。
它保持文档领域的边界，同时已经补齐生产底座：租户隔离、OIDC/JWT、RBAC、PostgreSQL 元数据、S3/MinIO 对象存储、Redis Streams 异步任务、事务 outbox、审计、指标和 Docker staging 编排。CI 将第三方 GitHub Actions 固定到完整 commit SHA，校验应用 schema head 与唯一 Alembic head 一致，从固定 digest 的 Python 基础镜像构建 API/Worker 共用的 `reportflow:dev`，并在启动 staging 前对这个准确镜像执行可修复 HIGH/CRITICAL 漏洞阻断、生成 CycloneDX SBOM，连同本地 image ID 保留 30 天。Kubernetes base 使用不可拉取的 digest 占位镜像，生产交付必须由 `scripts/release_bundle.py` 把目标 registry digest、SBOM、源码 revision、schema head 和最终 YAML 绑定成 Ed25519 签名发布包。
报告生成主链路：

```text
DOCX 上传
  -> 段落/表格/图片结构化解析
  -> 规则字段候选识别
  -> 可选 OpenAI-Compatible 语义增强
  -> 人工确认字段标注与动态表单
  -> 按 block 定位回填
  -> DOCX / 可选 PDF 导出
```

## 核心能力

- `parser.py`：将 DOCX 解析成可序列化的 `DocumentBlock`，记录段落、表格单元格、图片元数据、页序、章节和邻近上下文；为每个 block 生成稳定 UID。
- `suggestions.py`：基于“标签：值”格式、字段关键词和上下文生成字段建议，推断 `text / textarea / number / date / image` 类型，并生成动态表单 Schema。
- `llm_refiner.py`：可插拔的 OpenAI-Compatible 字段增强器；请求失败或返回非法结果时保留规则结果，不阻断主流程。
- `agent/`：受约束的 Document Agent。它通过只读工具观察 block、搜索结构上下文、验证锚点并生成字段计划；每次运行记录 `agent_run`、工具调用、预算与稳定问题码。Agent 新增字段或改变锚点必须人工复核，规划器失败或预算耗尽时保留规则候选。Agent 无权直接修改 DOCX、数据库、对象存储或任务状态。
- `renderer.py`：按 `block_id / block_uid` 定位段落、表格单元格和已声明图片关系，支持整体替换、标签后替换和追加三种模式；图片使用租户范围 `asset_id`，渲染前复核哈希和媒体类型；PDF 通过 LibreOffice headless 转换并用 PyMuPDF 校验产物。
- `service.py` / `api.py`：保留本地同步兼容接口，便于迁移和开发复现。
- `production_api.py` / `generation_worker.py`：生产 API 与异步 Worker 入口；API 强制 Host 白名单、安全响应头和有界 Uvicorn 参数，multipart 在解析前按真实字节、总时限、并发槽位及共享临时存储预算进入可清理 spool，并把模板/图片请求限制为单文件和最小字段集合。任务采用数据库快照、tenant-scoped 幂等键摘要、至少一次投递、带 fencing 的数据库租约和事务 outbox；API readiness 并发探测三类依赖，以应用总超时和 single-flight 防止探针放大故障，S3 使用独立的单次尝试健康检查客户端；客户端原始 Idempotency-Key 默认不落库；API 只返回固定公开错误目录，Pydantic 原始 input、未知表单字段名/值、内部错误文本和 outbox 异常消息不会穿透到客户端。活动任务支持租户隔离、幂等取消；取消会抑制未发布 outbox 并 fencing 运行中 Worker，阻止旧执行提交产物。DOCX/PDF 回填在有硬超时和内存上限的独立子进程执行；资源缺失和渲染超时使用类型化异常驱动 API 与指标分类，不依赖异常文案。生产 API 同时提供同源静态 UI。
- 生产模板管理支持按租户列出版本、编辑者软归档和归档后审计；归档不物理删除原始 DOCX，确保历史任务可恢复。图片输入也按租户隔离并通过任务关系表引用；自动物理清理默认关闭，只有保留期、清理开关与显式审批标记同时启用后，Worker 才会以数据库 claim token 和 stale-owner fencing 清理已过期且无活动任务引用的对象。
- `db.py` / `repositories.py` / `storage.py` / `queue.py`：PostgreSQL、S3/MinIO、Redis Streams 和租户范围仓储。
- production S3 写入和读取强制验证 AES256 或 AWS KMS 服务端加密，preflight 真实探测加密对象并要求 bucket versioning；平台 bucket policy 基线见 `deploy/s3`。
- `auth.py` / `metrics.py` / `migrations/`：OIDC/JWT fail-closed 认证、JWKS 单飞刷新/限频/故障 503、Prometheus 指标、持久化 security event 和可回滚迁移；独立 provisioner 命令以审批 request ID 完成幂等授予、角色变更和撤销，并将无 PII 审计与 membership 变更同事务提交。
- 生产 PostgreSQL 使用 migration/runtime/provisioner/backup 四角色；迁移 Job 只挂 owner Secret，迁移后自动重放表级最小权限，production preflight 再用 runtime Secret 拒绝 DDL、高权限属性、缺权和越权 DML。角色基线见 `deploy/postgres`。

生产化边界与上线门槛见 [docs/PRODUCTION_ARCHITECTURE.md](docs/PRODUCTION_ARCHITECTURE.md)。不可变镜像和签名发布包流程见 [docs/RELEASE_ARTIFACTS.md](docs/RELEASE_ARTIFACTS.md)；发布、Ed25519 签名备份恢复和告警/故障处置顺序见 [docs/OPERATIONS_RUNBOOK.md](docs/OPERATIONS_RUNBOOK.md)，Prometheus 告警基线见 [deploy/observability/README.md](deploy/observability/README.md)。 数据保留和物理销毁的决策门槛见 [docs/DATA_RETENTION_POLICY.md](docs/DATA_RETENTION_POLICY.md)。 当前发布审计见 [docs/RELEASE_READINESS.md](docs/RELEASE_READINESS.md)。当前代码已完成核心可靠性和生产底座，包括带 heartbeat 和 stale-owner fencing 的异步任务租约，以及隔离的 DOCX/PDF 生成子进程；但真实 OIDC、备份恢复、限流网关、目标容器资源限制、staging 端到端和并发故障演练仍需在目标环境验证后才能宣称正式生产上线。

## 运行

```bash
python -m pip install --require-hashes --only-binary=:all: -r requirements.lock -r requirements-test.lock -r requirements-build.lock
python -m pip install --no-build-isolation -e . --no-deps
REPORTFLOW_ENVIRONMENT=development python -m uvicorn reportflow.api:app --reload
```


## 本地 staging

无认证的 `reportflow.api:app` 只允许 development，staging/production 初始化即失败。生产可执行入口是 `python -m reportflow.api_server`，任务入口是 `python -m reportflow.worker_server`；二者先启用白名单式 JSON 结构化日志，再启动 API/Worker。`reportflow.production_api:app` 保留给 ASGI 集成和测试使用。Compose 只用于本地 staging 验证，API 构建并标记唯一的 `reportflow:dev`，Worker 复用同一镜像；其中的 demo tenant 认证和开发密钥不能用于生产。Kubernetes 基线见 [deploy/kubernetes/README.md](deploy/kubernetes/README.md)，数据库、Redis、对象存储和 Secret Manager 由生产平台提供。真实 PostgreSQL 的语句/锁超时与连接回收可在安全 staging 目标执行 `python scripts/postgres_timeout_drill.py --json` 验收。

```bash
cp .env.example .env
docker compose up --build -d
docker compose exec api alembic current
docker compose exec -T api python scripts/production_preflight.py --require-schema --json
curl http://127.0.0.1:8000/health/live
# 浏览器打开 http://127.0.0.1:8000/ 使用模板、字段、图片和任务闭环
.venv/bin/python scripts/staging_smoke.py
.venv/bin/python scripts/staging_fault_drill.py
```

开发认证开启时，接口可用 `X-ReportFlow-Demo-Tenant`；生产必须配置 OIDC，并使用 Bearer token。生成接口必须携带 `Idempotency-Key`，返回异步 job：

```bash
curl -H 'X-ReportFlow-Demo-Tenant: demo-tenant' \
  -F 'file=@template.docx' \
  http://127.0.0.1:8000/api/v1/templates

curl -X POST http://127.0.0.1:8000/api/v1/image-assets \
  -H 'X-ReportFlow-Demo-Tenant: demo-tenant' \
  -F 'file=@logo.png'

# 将返回的 asset_id 放入图片字段后创建生成任务
curl -X POST http://127.0.0.1:8000/api/v1/generation-jobs \
  -H 'X-ReportFlow-Demo-Tenant: demo-tenant' \
  -H 'Idempotency-Key: demo-job-001' \
  -H 'Content-Type: application/json' \
  -d '{"template_version_id":"<id>","form_data":{"company_name":"示例公司"}}'

# 活动任务取消是幂等操作；重复调用返回同一 canceled_at
curl -X POST http://127.0.0.1:8000/api/v1/generation-jobs/<job_id>/cancel \
  -H 'X-ReportFlow-Demo-Tenant: demo-tenant'
```

数据默认写入当前目录的 `.reportflow-data/`，可通过 `REPORTFLOW_DATA_DIR` 修改。

DeepSeek 字段语义增强是可选的。将 `.env.example` 复制为 `.env`，填入
`DEEPSEEK_API_KEY`；默认使用 `https://api.deepseek.com` 的
`deepseek-chat`。没有配置 key，或接口请求失败时，系统自动保留规则建议。若使用 `.env` 文件启动，必须确认其中 `REPORTFLOW_ENVIRONMENT=development`，再执行 `python -m uvicorn reportflow.api:app --reload --env-file .env`；该兼容入口禁止用于 staging/production。

多步 Document Agent 默认关闭，避免升级后意外增加模型调用。设置
`REPORTFLOW_DOCUMENT_AGENT_ENABLED=true` 且提供 `DEEPSEEK_API_KEY` 后，模型可以在固定步数和工具预算内调用 `inspect_block / search_blocks / validate_anchor`，最后提交结构化建议；服务端仍会执行确定性锚点验证，并将完整运行摘要放在 suggestions 响应的 `agent_run` 字段中。`DEEPSEEK_SEND_DOCUMENT_TEXT=false` 时工具不会向模型返回 block 正文，因此 Agent 只能利用结构元数据和既有规则候选；需要发现规则未召回的新字段时，必须单独完成数据合规评估后再开启正文发送。

```bash
REPORTFLOW_DOCUMENT_AGENT_ENABLED=true
REPORTFLOW_DOCUMENT_AGENT_MAX_STEPS=8
REPORTFLOW_DOCUMENT_AGENT_MAX_RUN_SECONDS=60
REPORTFLOW_DOCUMENT_AGENT_MAX_TOOL_CALLS=6
REPORTFLOW_DOCUMENT_AGENT_MAX_SEARCH_RESULTS=8
```

```bash
curl -F "file=@template.docx" http://127.0.0.1:8000/templates
curl http://127.0.0.1:8000/templates/<template_id>/suggestions
curl -X PUT http://127.0.0.1:8000/templates/<template_id>/annotations \
  -H 'Content-Type: application/json' \
  -d '{"annotations": [{"block_id": "p_001", "field_key": "company_name", "field_label": "公司名称", "replace_mode": "after_label"}]}'
curl -X POST http://127.0.0.1:8000/templates/<template_id>/generate \
  -H 'Content-Type: application/json' \
  -d '{"form_data": {"company_name": "示例公司"}}' \
  --output filled.docx
```

运行测试：

```bash
python -m pytest -q
```

CI 会执行测试、迁移升级/回滚 SQL、Kubernetes YAML、数据库 Secret 隔离、Compose 安全配置、容器内 preflight 和 staging HTTP smoke；本地还包含 SQLite 仓储 + LocalObjectStore 的生产 API/Worker 闭环，配置见 [.github/workflows/ci.yml](.github/workflows/ci.yml)。放量前执行 `scripts/production_preflight.py --require-production --json`，对生产配置、OIDC JWKS、数据库迁移 head 与 runtime 最小权限、Redis 和对象存储做 fail-closed 检查。

## 简历可用表述

**ReportFlow 独立报告自动化生成系统｜核心开发**

基于 FastAPI 与 python-docx 实现 DOCX 报告模板自动填写，独立完成文档结构解析、字段识别、动态表单和按块回填链路。

- 设计统一 `DocumentBlock / FieldSuggestion / FieldAnnotation / FormSchema` 数据模型，将段落、表格单元格和图片元数据转换为可追踪结构，并通过稳定 UID 支持模板字段定位。
- 采用“规则候选召回 + 可插拔 LLM 语义增强 + 人工确认”机制，自动推断字段 key、类型和替换模式；LLM 受硬超时、并发 bulkhead 和熔断保护，部分/异常响应始终保留完整规则候选，`suggestion_source` 只反映实际接受的增强。
- 实现基于 block 的 DOCX 回填与本地文件存储，支持整体替换、标签后替换、追加三种模式，并通过 API 输出可下载的 DOCX，减少对大型业务平台的耦合。

技术栈：Python、FastAPI、Pydantic、python-docx、LibreOffice headless、OpenAI-Compatible API、PyMuPDF、Pytest

## 边界说明

这是文档领域的独立系统，不把计费、商城或通用 Agent 编排混入核心链路。认证、租户、对象存储、异步任务、审计和基础 Web UI 已经作为生产底座纳入本项目；复杂版式覆盖和 Kubernetes 基线已包含 NetworkPolicy 和集群内 preflight Job，Helm 产品化封装仍属于后续交付项；图片真实回填已覆盖正文段落和表格单元格，输入图片自动物理清理链路已实现但默认关闭，启用前仍需单独保留策略审批；压力/故障演练脚本已纳入 staging/CI，但目标环境执行证据仍是上线门槛。
