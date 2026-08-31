# ReportFlow

[![CI](https://github.com/zhhhhhhhy/ReportFlow/actions/workflows/ci.yml/badge.svg)](https://github.com/zhhhhhhhy/ReportFlow/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)

ReportFlow 是一个面向 DOCX 模板的受约束文档生成系统。它解析文档结构、识别可填写字段、让人工确认字段与锚点，再通过确定性渲染器生成 DOCX 和可选 PDF。

规则识别默认可用；语义增强和多步 Document Agent 都是可选能力。模型只负责提出建议，不能直接修改文档、数据库、对象存储或任务状态。

## 工作流程

```text
DOCX 模板
  -> 段落、表格与图片结构化解析
  -> 规则候选 + 可选语义增强
  -> 人工确认字段、类型与锚点
  -> 确定性 DOCX 回填
  -> DOCX / 可选 PDF
```

## 核心能力

- **结构化 DOCX 解析**：统一处理段落、表格单元格和图片关系，并用稳定 block UID 保留定位信息。
- **字段发现与动态表单**：规则优先识别字段、类型和替换模式，可选 OpenAI-Compatible 语义增强。
- **受约束 Document Agent**：只读工具、固定步数和预算、确定性锚点验证；失败时回退到规则候选。
- **人工确认后写入**：字段和锚点由人工确认，渲染器按 block 回填文本或图片。
- **异步生成服务**：FastAPI、PostgreSQL、Redis Streams 和 S3/MinIO 组成租户隔离的 API/Worker 链路。
- **可恢复与可观测**：幂等任务、事务 outbox、租约 fencing、审计事件、Prometheus 指标和结构化日志。
- **隔离的文档处理**：DOCX 解析、回填和 PDF 转换在有时间与内存限制的子进程中执行。
- **可复现供应链**：依赖 wheel 哈希、固定 GitHub Actions、镜像扫描、SBOM 和签名发布包均纳入 CI 契约。

## 快速开始

需要 Docker Engine 和 Docker Compose 插件。模型能力默认关闭，因此不配置 API key 也可以完成规则识别和文档回填。

```bash
git clone https://github.com/zhhhhhhhy/ReportFlow.git
cd ReportFlow
cp .env.example .env
docker compose up --build -d
curl -fsS http://127.0.0.1:8000/health/live
```

浏览器访问 <http://127.0.0.1:8000/>，可以完成模板上传、字段确认、图片上传、生成任务和产物下载。Python 开发环境、API 示例和 Agent 配置见[本地开发指南](docs/LOCAL_DEVELOPMENT.md)。

## 架构

| 组件 | 职责 |
| --- | --- |
| API | OIDC/RBAC、模板与图片上传、字段确认、异步任务和产物下载 |
| Worker | 消费 Redis Streams 任务，执行受限的 DOCX/PDF 生成并提交产物 |
| PostgreSQL | 租户、模板版本、标注、任务、outbox、审计和生命周期元数据 |
| S3 / MinIO | 原始模板、图片资产和生成产物 |
| Rules / LLM / Agent | 召回字段候选；可选模型能力只能修改建议元数据 |
| Deterministic Renderer | 在人工确认后按 `block_id / block_uid` 写入文档 |

本地同步接口 `reportflow.api:app` 仅用于 development。完整 API/Worker 链路分别通过 `python -m reportflow.api_server` 和 `python -m reportflow.worker_server` 启动。设计细节见[生产架构](docs/PRODUCTION_ARCHITECTURE.md)。

## 仓库结构

| 路径 | 内容 |
| --- | --- |
| [`.github/`](.github/) · [`workflows/`](.github/workflows/) | CI 与供应链验证 |
| [`benchmarks/`](benchmarks/) · [`document_agent/`](benchmarks/document_agent/) · [`fixtures/`](benchmarks/document_agent/fixtures/) | 合成 Document Agent 基准和可复现 fixture |
| [`deploy/`](deploy/) · [`kubernetes/`](deploy/kubernetes/) · [`base/`](deploy/kubernetes/base/) | Kubernetes/Kustomize 部署基线 |
| [`observability/`](deploy/observability/) · [`postgres/`](deploy/postgres/) · [`s3/`](deploy/s3/) | 告警、数据库角色和对象存储策略 |
| [`docs/`](docs/) | 架构、开发、运维、发布和数据保留文档 |
| [`migrations/`](migrations/) · [`versions/`](migrations/versions/) | Alembic 迁移与 schema 历史 |
| [`scripts/`](scripts/) | 预检、发布、备份、恢复和故障演练工具 |
| [`src/`](src/) · [`reportflow/`](src/reportflow/) · [`agent/`](src/reportflow/agent/) · [`web/`](src/reportflow/web/) | Python 服务、受约束 Agent 和同源 Web UI |
| [`tests/`](tests/) | 单元、边界、仓储、API/Worker 和发布契约测试 |

## 文档

| 主题 | 文档 |
| --- | --- |
| 本地运行、API 与 Agent 配置 | [本地开发指南](docs/LOCAL_DEVELOPMENT.md) |
| 生产拓扑、状态机与安全边界 | [生产架构](docs/PRODUCTION_ARCHITECTURE.md) |
| 发布、故障处置与恢复 | [运维手册](docs/OPERATIONS_RUNBOOK.md) |
| 镜像、SBOM 与签名发布包 | [发布产物](docs/RELEASE_ARTIFACTS.md) |
| 当前验证证据与上线缺口 | [发布状态](docs/RELEASE_READINESS.md) |
| 数据保留与物理删除门槛 | [数据保留策略](docs/DATA_RETENTION_POLICY.md) |
| Document Agent 设计难点 | [Agent 重构记录](docs/AGENT_REFACTOR_DIFFICULTIES.md) |
| 合成评测协议与运行方法 | [Document Agent Benchmark](benchmarks/document_agent/README.md) |
| Kubernetes、监控与基础设施策略 | [Kubernetes](deploy/kubernetes/README.md) · [Observability](deploy/observability/README.md) · [PostgreSQL](deploy/postgres/README.md) · [S3](deploy/s3/README.md) |

## 开发

安装测试依赖后运行：

```bash
python -m pytest -q
python -m compileall -q src tests migrations scripts
```

依赖使用精确 wheel 哈希锁定。升级依赖前请阅读[贡献指南](CONTRIBUTING.md)，不要手工删除或放宽哈希约束。

## 项目状态与边界

ReportFlow 已包含租户隔离、OIDC/RBAC、异步任务、对象存储、审计、指标、容器和 Kubernetes 基线，但这不等于已经通过目标生产环境验收。

- 真实 OIDC、PostgreSQL/Redis/S3、备份恢复、Ingress、压力与故障演练仍需在目标环境验证。
- 自动物理清理默认关闭，启用前需要明确的数据保留策略和审批。
- 仓库内 Document Agent benchmark 使用合成 DOCX，只适合机制验证和回归测试，不能代表真实业务准确率。

当前可验证证据和未闭合门槛以[发布状态](docs/RELEASE_READINESS.md)为准。

## 贡献

欢迎提交 Issue 和 Pull Request。开始前请阅读[贡献指南](CONTRIBUTING.md)，并确保测试、文档和安全边界与代码变更同步更新。

## 许可证

本仓库目前尚未声明开源许可证。源码公开可见不代表已经授予复制、修改或再分发许可；许可证确定后将在此处更新。
