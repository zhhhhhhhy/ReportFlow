# ReportFlow 本地开发指南

本文档面向希望运行、调试或验证 ReportFlow 的开发者。生产部署和上线验收不在本文档范围内，请分别阅读 [生产架构](PRODUCTION_ARCHITECTURE.md)、[运维手册](OPERATIONS_RUNBOOK.md) 和 [发布状态](RELEASE_READINESS.md)。

## 环境要求

- Python 3.12
- Docker Engine 与 Docker Compose 插件（运行完整本地依赖时需要）
- LibreOffice（直接在宿主机测试 PDF 转换时需要；容器镜像已包含）

克隆仓库：

```bash
git clone https://github.com/zhhhhhhhy/ReportFlow.git
cd ReportFlow
```

## 使用 Docker Compose 启动完整本地环境

Compose 会启动 PostgreSQL、Redis、MinIO、API 和 Worker。API 构建 `reportflow:dev`，Worker 复用同一镜像。配置中的租户认证、数据库密码和对象存储凭据只用于本地开发，不能复制到生产环境。

```bash
cp .env.example .env
docker compose up --build -d
docker compose ps
curl -fsS http://127.0.0.1:8000/health/live
```

浏览器访问 <http://127.0.0.1:8000/>，可以完成模板上传、字段确认、图片上传、生成任务和产物下载流程。

常用检查：

```bash
docker compose exec -T api alembic current
docker compose exec -T api python scripts/production_preflight.py --require-schema --json
docker compose logs -f api worker
```

停止服务：

```bash
docker compose down
```

## 使用 Python 启动兼容开发 API

无认证的 `reportflow.api:app` 仅允许在 `development` 环境运行，不能作为 staging 或 production 入口。生产可执行入口是 `python -m reportflow.api_server`，任务入口是 `python -m reportflow.worker_server`；`reportflow.production_api:app` 只保留给 ASGI 集成和测试。

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes --only-binary=:all: \
  -r requirements.lock \
  -r requirements-test.lock \
  -r requirements-build.lock
python -m pip install --no-build-isolation -e . --no-deps
REPORTFLOW_ENVIRONMENT=development \
  python -m uvicorn reportflow.api:app --reload
```

本地兼容 API 使用 `.reportflow-data/` 保存数据，可以通过 `REPORTFLOW_DATA_DIR` 修改位置。

## 调用本地兼容 API

上传模板并查看建议：

```bash
curl -F "file=@template.docx" http://127.0.0.1:8000/templates
curl http://127.0.0.1:8000/templates/<template_id>/suggestions
```

确认字段并生成 DOCX：

```bash
curl -X PUT http://127.0.0.1:8000/templates/<template_id>/annotations \
  -H 'Content-Type: application/json' \
  -d '{"annotations":[{"block_id":"p_001","field_key":"company_name","field_label":"公司名称","replace_mode":"after_label"}]}'

curl -X POST http://127.0.0.1:8000/templates/<template_id>/generate \
  -H 'Content-Type: application/json' \
  -d '{"form_data":{"company_name":"示例公司"}}' \
  --output filled.docx
```

## 调用 Compose 中的异步 API

开发认证开启时使用 `X-ReportFlow-Demo-Tenant`。生产环境必须配置 OIDC，并使用 Bearer token。

```bash
curl -H 'X-ReportFlow-Demo-Tenant: demo-tenant' \
  -F 'file=@template.docx' \
  http://127.0.0.1:8000/api/v1/templates

curl -X POST http://127.0.0.1:8000/api/v1/image-assets \
  -H 'X-ReportFlow-Demo-Tenant: demo-tenant' \
  -F 'file=@logo.png'

# 若表单包含图片字段，将上传响应中的 asset_id 放入对应字段
curl -X POST http://127.0.0.1:8000/api/v1/generation-jobs \
  -H 'X-ReportFlow-Demo-Tenant: demo-tenant' \
  -H 'Idempotency-Key: demo-job-001' \
  -H 'Content-Type: application/json' \
  -d '{"template_version_id":"<id>","form_data":{"company_name":"示例公司"}}'
```

取消仍处于活动状态的任务：

```bash
curl -X POST http://127.0.0.1:8000/api/v1/generation-jobs/<job_id>/cancel \
  -H 'X-ReportFlow-Demo-Tenant: demo-tenant'
```

取消接口是幂等操作；重复取消同一活动任务会保留首次写入的 `canceled_at`。

## 可选的语义增强与 Document Agent

规则字段建议默认可用，不需要模型密钥。若要启用 DeepSeek 语义增强，请在未提交的 `.env` 中设置 `DEEPSEEK_API_KEY`。默认 endpoint 是 `https://api.deepseek.com`，模型是 `deepseek-chat`。请求失败、超时或响应不合法时，系统保留规则建议。

使用 `.env` 启动兼容开发 API 时，必须确认 `REPORTFLOW_ENVIRONMENT=development`：

```bash
REPORTFLOW_ENVIRONMENT=development \
  python -m uvicorn reportflow.api:app --reload --env-file .env
```

多步 Document Agent 默认关闭。启用后，模型只能通过只读工具观察文档结构并提交建议；服务端仍会确定性验证锚点，模型不能直接修改 DOCX、数据库、对象存储或任务状态。

```bash
REPORTFLOW_DOCUMENT_AGENT_ENABLED=true
REPORTFLOW_DOCUMENT_AGENT_MAX_STEPS=8
REPORTFLOW_DOCUMENT_AGENT_MAX_RUN_SECONDS=60
REPORTFLOW_DOCUMENT_AGENT_MAX_TOOL_CALLS=6
REPORTFLOW_DOCUMENT_AGENT_MAX_SEARCH_RESULTS=8
```

`DEEPSEEK_SEND_DOCUMENT_TEXT=false` 时，工具不会向模型返回 block 正文。开启正文发送前，应单独完成数据合规评估。

启用 Agent 后，suggestions 响应中的 `agent_run` 会记录运行摘要、工具调用、预算和稳定问题码，便于人工复核和故障回退审计。

## 测试与本地验证

从已激活的虚拟环境运行：

```bash
python -m pytest -q
python -m compileall -q src tests migrations scripts
python scripts/refresh_dependency_hashes.py
python scripts/check_supply_chain.py
```

在完整 Compose 环境启动后，还可以运行：

```bash
python scripts/staging_smoke.py
python scripts/staging_fault_drill.py
```

真实 PostgreSQL 的语句超时、锁超时和连接回收只能在隔离的 staging 数据库中验收：

```bash
python scripts/postgres_timeout_drill.py --json
```

CI 还会检查迁移升级/回滚、Kubernetes YAML、数据库 Secret 隔离、Compose 安全配置、容器内 preflight 和 staging HTTP smoke，具体步骤见 [CI workflow](../.github/workflows/ci.yml)。放量前需要在目标环境运行：

```bash
python scripts/production_preflight.py --require-production --json
```

这些检查仍不能替代真实 OIDC、PostgreSQL、Redis、S3、Ingress 和 Kubernetes 目标环境验收。
