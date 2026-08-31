# 为 ReportFlow 贡献代码

感谢你参与 ReportFlow。提交 Issue 或 Pull Request 前，请先了解项目的核心边界：模型负责提出受约束的字段计划，确定性代码负责验证和写入，人工负责最终确认。

## 开始开发

1. Fork 并克隆仓库。
2. 创建独立分支，例如 `feat/table-field-support` 或 `fix/upload-limit`。
3. 按照[本地开发指南](docs/LOCAL_DEVELOPMENT.md)安装依赖并运行服务。
4. 修改代码并补充与变更范围匹配的测试。
5. 在提交 Pull Request 前运行验证命令。

```bash
python -m pytest -q
python -m compileall -q src tests migrations scripts
python scripts/refresh_dependency_hashes.py
python scripts/check_supply_chain.py
```

## 贡献边界

- 不要提交 `.env`、API key、token、私钥、真实客户文档或其他敏感数据。
- 新增 DOCX fixture 时优先使用合成数据，并明确标记数据来源和适用边界。
- 不要让 LLM 或 Document Agent 直接写入 DOCX、数据库、对象存储或任务状态。
- 修改依赖版本时，使用 `python scripts/refresh_dependency_hashes.py --write` 更新 wheel 哈希，并在 Pull Request 中说明升级原因。
- 不要把合成 benchmark、代理评审或本地 smoke test 描述为真实业务准确率或生产验收。
- 涉及迁移、身份、对象存储、队列或部署配置的改动，需要同时说明升级、回滚和故障恢复影响。

## Pull Request 检查清单

- [ ] 变更范围单一，提交信息能够说明原因。
- [ ] 新行为有测试，现有测试全部通过。
- [ ] 文档、示例配置和迁移文件已同步更新。
- [ ] 没有提交凭据、客户数据或本地生成文件。
- [ ] 已说明兼容性、安全性和部署影响。

项目当前尚未声明开源许可证。公开可见不等于已经授予复制、修改或再分发许可；许可证确定后，本指南会同步更新贡献条款。
