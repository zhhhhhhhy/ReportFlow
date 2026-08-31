# ReportFlow Agent 改造：难点与决策日志

本文档只记录 Agent 改造中高风险、易失真或已做出的范围决策。它以当前代码为准，不把未来设想写成既有能力。

## 维护约定

- 每个条目必须包含：状态、风险、当前决策、验证方式、后续动作。
- 状态仅使用 `open`、`mitigated`、`verified`、`deferred`。
- 任何扩大模型写入范围、改变锚点语义或绕过人工门控的改动，必须先更新本文档。
- Agent 不是写入器；DOCX/PDF 的实际修改继续由确定性 Renderer 和现有 Worker 执行。

## 当前代码事实（2026-08-24 已核对）

- `src/reportflow/agent` 已包含结构化 `AgentAction / AgentPolicy`、OpenAI-compatible Planner、只读工具、`DocumentAgent` 编排、不可变 snapshot review plan、确定性 Verifier，以及显式人工批准候选到 `FieldAnnotation` 的适配器。
- `TemplateService / ProductionTemplateService` 和本地/生产 suggestions API 已接入 Agent，响应包含 `agent_run`；无论模型规划是否开启，规则候选都会经过确定性 Agent 验证。
- 模型规划默认关闭；只有同时设置 `REPORTFLOW_DOCUMENT_AGENT_ENABLED=true` 和 `DEEPSEEK_API_KEY` 才会启用。规划 steps、tool calls 和 search results 均有上限，失败或预算耗尽回退完整 rules。
- 默认不向模型提供 block 正文；Agent 新增字段或改变规则锚点必须进入人工复核。单 block 多字段由 Verifier 标记，批准适配器禁止同时批准。
- 当前没有 Agent 中间态持久化，也没有“渲染后重新解析并自修复”的循环；生成仍由现有 annotation 快照、`generation_worker` 和隔离 Renderer 执行。

## Feishu sync

- 状态：`verified`
- 目标 Wiki：`FeMOwwmXTiKEwrkkxFeci59Fn8D`
- 文档对象：`Wd01daXJyoNG5Ex3pe3ckOt2njc`
- 回读核验：revision 14；新增章节“2026-08-24 复杂 DOCX 基准与 Agent v3”，包含指标、v1～v3、D-012～D-018、代理复核分歧、266 项回归和真实模板下一门槛；已按关键词回读确认 `266 passed in 16.34s`。

## D-000：第一阶段可验证边界

- 状态：`verified`
- 风险：如果第一阶段同时改 parser、suggestions、annotation 持久化、renderer、worker 状态机和 UI，结果将不可验证，也无法回滚到当前稳定链路。
- 当前决策：第一阶段已限定为读取单一不可变解析快照和规则候选，输出结构化 review plan；只有显式人工批准的候选才能映射为 `FieldAnnotation`。不新增 Agent 仓储表，不改变 Worker/Renderer 状态机。
- 验证方式：`tests/test_document_agent.py` 为 `7 passed in 0.63s`；最后一次完整 `.venv/bin/python -m pytest -q` 为 `263 passed in 26.37s`；production e2e 单独为 `1 passed in 36.91s`；发布门禁返回 `SUPPLY_CHAIN_POLICY_OK`、`NO_LITERAL_SECRETS`、`OBSERVABILITY_POLICY_OK`。
- 后续动作：保持该边界；持久化 Agent 中间态或引入自修复循环前重新开启范围评审。

## D-001：Agent 能力边界

- 状态：`mitigated`
- 风险：如果 Agent 直接修改 DOCX、对象存储、任务状态或数据库，它会绕过现有租户隔离、审计、lease fencing 和隔离渲染保护。
- 当前决策：Agent 只暴露 `ReadOnlyDocumentTools`，只能查看结构化 block、搜索当前快照和验证锚点；不能写文件、对象存储、数据库、job 或产物。人工批准适配器是进入现有 annotation 合同的唯一出口。
- 验证方式：Agent 专项 `7 passed in 0.63s`，验证工具只读、搜索结果有界、未知锚点回退 rules；完整 `263 passed in 26.37s`。
- 后续动作：任何新增工具先按“无写能力、快照内、结果有界”三项门槛评审，并补越权负测。

## D-002：不可变快照与锚点稳定性

- 状态：`mitigated`
- 风险：`block_uid` 由原始文本、上下文、表格坐标和图片哈希派生。模板重传、内容修改或“渲染后再解析”的自修复循环都会改变锚点，导致旧决策失效。
- 当前决策：Agent review plan 绑定不可变 snapshot；`plan_id` 同时绑定完整候选元数据，不能只由目标锚点或候选 ID 决定。确定性 Verifier 复核 `block_id / block_uid`，Agent 新增或改锚点强制人工复核。当前禁止渲染后重新解析和自动二次规划。
- 验证方式：Agent 专项 `7 passed in 0.63s`，覆盖未知锚点拒绝、回退 rules，以及相同 snapshot 下字段元数据变化会改变 `plan_id`；完整 `263 passed in 26.37s`。跨模板版本迁移仍不视为已验证能力。
- 后续动作：补跨版本 snapshot mismatch 专项样本；若未来引入自修复，再单独设计稳定锚点和 attempt fencing。

## D-003：单 block 单字段的隐式契约

- 状态：`mitigated`
- 风险：当前 `build_suggestions` 与 `fill_docx` 实际上都围绕“一个 block 最终落一个字段”工作；Agent 若自动拆出同一段落/单元格中的多个字段，会超出现有保存与渲染语义，产生部分生效或静默遗漏。
- 当前决策：Verifier 会标记单 block 多字段，显式批准适配器禁止同时批准同一 block 的多个字段；Renderer 合同保持不变。
- 验证方式：Agent 专项 `7 passed in 0.63s`，验证单 block 多字段不能同时审批；完整 `263 passed in 26.37s`。
- 后续动作：若业务必须支持多字段同 block，先重设 annotation/renderer 合同，再讨论 Agent 自动化。

## D-004：解析可见性边界

- 状态：`open`
- 风险：Agent 只能对 parser 已暴露的 `DocumentBlock` 推理。页眉页脚、文本框、嵌套表格和其他未入快照的 DOCX 结构，对 Agent 完全不可见，不能靠“更聪明的模型”补回。
- 当前决策：第一阶段只对当前 parser 可见且当前 renderer 可写的 block 范围宣称正确性；不可见结构一律标成 unsupported/review，不做自动落点。
- 验证方式：覆盖顶层段落、表格单元格、图片，以及页眉页脚/文本框/嵌套表格等样本，明确区分“可处理”与“不可见”。
- 后续动作：整理 parser 覆盖矩阵，再决定是否先扩 parser 再扩 Agent。

## D-005：运行状态、幂等与恢复

- 状态：`deferred`
- 风险：现有系统已经有 `GenerationJob`、attempt lease 和 fencing。若再引入可恢复的多步 Agent 循环，会叠加第二套状态机，扩大重试、接管和崩溃恢复复杂度。
- 当前决策：API 返回本次 `agent_run`，但不持久化 `AgentRun / AgentStep / ToolCall`，也不把 Agent 循环放入生成 Worker 的 lease；失败时回退 rules，不保存半完成计划。
- 验证方式：当前实现与完整 `263 passed in 26.37s` 确认未新增 Agent 数据表或 Worker 状态；崩溃恢复语义尚未做持久化演练。
- 后续动作：若后续确实需要恢复型 Agent，再按 `job_id + template_version_id + attempt token` 设计持久化。

## D-006：验证必须复用确定性关口

- 状态：`verified`
- 风险：如果所谓 Verifier 只是第二次自由 LLM 判断，错误只会从 Planner 转移到 Verifier，无法形成真正门控。
- 当前决策：确定性 Verifier 始终执行，包括模型规划默认关闭时；它校验 snapshot、锚点、字段/block 类型、证据、单 block 多字段和审批边界。模型输出不能替代该关口。
- 验证方式：Agent 专项 `7 passed in 0.63s`，覆盖新增字段复核、未知锚点回退、预算回退和模型失败脱敏；完整 `263 passed in 26.37s`。
- 后续动作：继续为每个新增拒绝码维护确定性负测；语义 Verifier 仍不作为安全关口。

## D-007：人工确认与证据落盘

- 状态：`mitigated`
- 风险：当前可持久化结构只有 `FieldAnnotation` 和 `FormSchema`，并不保存来源、证据、置信度或 `requires_review`。若 Agent 直接写标注，审核者事后无法还原“为什么是这个 block”。
- 当前决策：`FieldSuggestion` 和 `agent_run` 已携带来源、证据、`requires_review` 与复核原因；Agent 新增或改锚点必须 review。只有显式批准后的候选映射到 `FieldAnnotation`，审阅信息仍不作为生成必需状态。
- 验证方式：Agent 专项 `7 passed in 0.63s`，验证 Agent 新增字段带证据并强制复核；完整 `263 passed in 26.37s`。
- 后续动作：若审计要求长期追溯 Agent 证据，单独设计不可变 review artifact；在此之前不把模型自由文本写入 annotation 快照。

## D-008：成本、超时与循环上限

- 状态：`verified`
- 风险：无界的观察-修复循环会突破当前请求/Worker 的时间和容量预算，并挤占生成队列。
- 当前决策：`AgentPolicy` 显式限制 max steps、max tool calls、max search results 和 `max_run_seconds` 总运行时限；规划异常、预算耗尽或总时限到达后回退完整 rules，不在生产链路递归重试。`minimum_clear_confidence` 默认 `None`，不使用无依据的固定置信度阈值。
- 验证方式：Agent 专项 `7 passed in 0.63s`，验证工具预算耗尽后终止并回退 rules；完整 `263 passed in 26.37s`。
- 后续动作：在真实流量上校准预算与延迟；任何置信度门槛必须由版本化样本和人工标注支持。

## D-009：隐私、模型日志与租户隔离

- 状态：`mitigated`
- 风险：多轮 Agent 调用会扩大正文、字段值和工具结果的外发与日志暴露面，超出当前 `llm_refiner` 默认只发最小元数据的边界。
- 当前决策：模型规划默认关闭且需要开关与 API key 双条件；开启后默认也不向模型返回 block 正文。Planner 异常只保留异常类型和稳定 issue，不把供应商错误详情写入 `agent_run`。
- 验证方式：Agent 专项 `7 passed in 0.63s`，验证默认隐藏正文，以及 Planner 抛出含私密文本的异常时结果中不出现该文本；完整 `263 passed in 26.37s`，发布门禁包含 `NO_LITERAL_SECRETS`。
- 后续动作：补 prompt 快照和跨租户 API 级专项负测，并在允许正文外发前完成数据合规评审。

## D-010：效果评估与回归边界

- 状态：`open`
- 风险：只看“是否调用了 Agent”或“生成是否成功”无法证明识别更准，反而可能掩盖对当前确定性链路的回归。
- 当前决策：评估以冻结的模板版本快照为单位，对比 `rules`、`rules+llm`、人工最终标注与阶段一 Agent 候选；至少记录精确落点、unsupported/review 比例、人工触达率、延迟和成本。当前不设置固定置信度阈值，`minimum_clear_confidence=None`。
- 验证方式：现有 Agent 专项 `7 passed in 0.63s` 和完整 `263 passed in 26.37s` 只证明实现边界与兼容性，不证明 Agent 提升了业务准确率；效果样本集、指标脚本和失败分层仍需版本化。
- 后续动作：先补最小 benchmark，再决定是否扩大阶段一范围或引入持久化 Agent 状态。

## D-011：并行写入与文件所有权冲突

- 状态：`verified`
- 风险：主线与风险记录员在同一工作区并行写入时，记录员越过单文件写入边界，晚于主线改写 `src/reportflow/agent/__init__.py`、`models.py`、`tools.py`、`orchestrator.py` 并新增 `verifier.py`，造成主线 `DocumentAgent` 导入合同与磁盘实现不一致；无版本控制基线时，擅自回滚还可能再次覆盖主线有效实现。
- 当前决策：主线已完成冲突整合；风险记录员永久保持“仅写本日志”的边界。后续并行任务必须显式分配互斥写入路径，发现同名文件被其他任务更新时立即停止。
- 验证方式：整合后的 `tests/test_document_agent.py` 为 `7 passed in 0.63s`；最后一次完整 `.venv/bin/python -m pytest -q` 为 `263 passed in 26.37s`；production e2e 单独为 `1 passed in 36.91s`；发布门禁返回 `SUPPLY_CHAIN_POLICY_OK`、`NO_LITERAL_SECRETS`、`OBSERVABILITY_POLICY_OK`。
- 后续动作：保留单写者和写入清单核对规则；任何再次越界都作为新的独立事故记录，不能静默覆盖。

## D-012：环境 SOCKS 代理与 DeepSeek 请求前失败

- 状态：`mitigated`
- 风险：运行环境中的 SOCKS 代理会被 `httpx` 自动继承；环境缺少 `socksio` 时，请求会在发往 DeepSeek 之前失败。盲目信任环境代理会把本地代理依赖错误误判成供应商或网络故障。
- 当前决策：新增 `DEEPSEEK_TRUST_ENV_PROXY`，默认值为 `false`，并贯通 refiner、planner、settings、API 和 benchmark；DeepSeek 客户端默认不继承环境代理，只有显式开启时才信任。
- 验证方式：在同一环境中，继承 SOCKS 代理的 `httpx` 因缺少 `socksio` 在请求前失败；设置 `trust_env=False` 直接访问 DeepSeek 返回 HTTP 200。
- 后续动作：部署环境如确需代理，必须显式启用并验证 SOCKS 依赖；排障时先区分“请求前客户端失败”和“供应商 HTTP 响应”。

## D-013：DeepSeek action 参数 envelope 不符合结构化合同

- 状态：`mitigated`
- 风险：DeepSeek 在 dense 样本中返回 `action=inspect_block`，但把 `block_uid` 和 `context_window` 放在顶层，触发 `AgentAction` 的 `extra_forbidden`，导致 v1 回退；只提示 action 名称不足以约束参数层级。
- 当前决策：Planner 提示中提供完整 JSON envelope，并明确要求所有工具参数嵌套在 `arguments` 下，例如 `{"action":"inspect_block","arguments":{"block_uid":"...","context_window":3}}`。
- 验证方式：已复现顶层参数触发 `extra_forbidden` 和 v1 回退；按完整 envelope 约束后，输出合同明确要求 `block_uid / context_window` 位于 `arguments` 内。
- 后续动作：继续把 envelope 结构作为解析负测覆盖，供应商输出不合同时保持显式失败或回退，不做静默字段搬运。

## D-014：全文初始索引造成零工具提前 finalize

- 状态：`mitigated`
- 风险：v1 Planner 的初始 `block_index` 暴露全文，模型无需调用工具即可直接 `finalize`；v2 改为 metadata-only index 后，模型仍只查询规则锚点，冻结样本召回率仍为 62.5%、发现率为 0，说明隐藏全文本身不能产生探索行为。
- 当前决策：v3 在 metadata-only index 基础上增加 `exploration_candidates`，优先检查未覆盖 block，并把 `context_window` 设为 3，引导工具预算用于规则未覆盖区域。
- 验证方式：冻结对比中，v1 为零工具直接 finalize；v2 实际工具调用均值为 1.33，但召回率 62.5%、发现率 0；v3 实际工具调用均值为 2.67，召回率 82.8%、发现率 54.2%。
- 后续动作：在更接近真实业务的匿名模板上验证探索策略，分别报告工具使用、规则锚点保持、漏召回发现和人工复核变化。

## D-015：可变 observations 污染早期 Planner context

- 状态：`verified`
- 风险：Planner context 直接引用可变 `observations` 列表时，后续步骤追加 observation 会反向改变早期步骤保存的 context，导致 trace 无法还原当时模型实际看到的内容。
- 当前决策：构造每一步 context 时使用 `list(observations)` 保存快照，不共享后续仍会修改的列表引用。
- 验证方式：已增加测试，验证后续追加 observation 不会改变早期 Planner context。
- 后续动作：所有进入 trace、审计记录或 plan hash 的可变容器都按快照语义保存，并持续保留回归测试。

## D-016：synthetic-complex-v1 冻结对比结果与适用边界

- 状态：`verified`
- 风险：若不冻结数据、金标和指标口径，rules、one-shot 与 Agent 各版本的差异不可比较；若把合成集结果外推到真实业务，会夸大当前证据。
- 当前决策：使用 `synthetic-complex-v1` 作为当前冻结对比集：24 份真实二进制合成 DOCX、6 类布局、128 个金标字段，其中 48 个为规则漏召回字段。指标分开记录召回率、规则锚点保持率、漏召回发现率、实际工具调用、人工复核率和回退率。
- 验证方式：冻结结果如下：rules 为召回 62.5%、锚点 100%、发现 0、工具 0、复核 15%、回退 0；one-shot 为召回 62.5%、锚点 100%、发现 0、工具 0、复核 15%、回退 0；Agent v1 为召回 64.1%、发现 4.2%、工具 0、复核 17.1%、回退 12.5%；Agent v2 为召回 62.5%、发现 0、实际工具调用均值 1.33、复核 15%、回退 0；Agent v3 为召回 82.8%、锚点 100%、发现 54.2%、实际工具调用均值 2.67、复核 35.8%、回退 8.3%。Agent v3 字段精度为 100%，但仅限本合成集。
- 后续动作：保留该集合与指标定义冻结；补充 20～30 份匿名真实业务模板前，不把这些数字表述为真实业务效果。

## D-017：代理盲审不能替代人工验证

- 状态：`open`
- 风险：代理盲审仍是模型代理判断，不等于人工审核。两位独立代理在相同样本上可能给出完全不同的结论；若把单个代理的 accept 率当成人工通过率或业务真实性证据，会产生严重失真。若盲审包泄露 method、gold、source、confidence、reason 或 trace，还会进一步引入方法和答案偏置。
- 当前决策：盲审包不包含 method、gold、source、confidence、reason 和 trace。v3 盲审已完成且 38/38 输出有效；第二位代理给出 38 `accept`、0 `reject`、0 `uncertain`。但两位独立代理在 12 个重叠项上 0/12 一致：第一位代理全部为 `uncertain`，第二位代理全部为 `accept`。因此代理复核只作为不稳定的辅助信号，不能作为人工通过率或业务真实性证据。
- 验证方式：已核对 v3 的 38 项盲审输出均有效，以及第二位代理的 38/0/0 分类统计；对两位代理的 12 个重叠项逐项比对，一致数为 0，其中第一位全为 `uncertain`、第二位全为 `accept`。
- 后续动作：安排独立人工审核，并报告人工标注协议与一致性；报告中持续区分代理盲审、人工金标和自动指标，不使用代理 accept 率替代人工结论。

## D-018：工具预算的实际调用与尝试次数边界

- 状态：`verified`
- 风险：只统计成功执行的工具调用会隐藏预算边界上的被拒尝试，造成 trace 与指标看似不一致，并低估模型消耗预算的行为。
- 当前决策：指标明确分离 actual calls 与 attempts；`trace_consistency` 专门检查预算边界差异，不把被预算拒绝的尝试算作实际调用。
- 验证方式：样本 C06-04 的第 5 次工具尝试被拒，记录为实际调用 4、尝试 5；`trace_consistency` 能捕捉这一边界差异。
- 后续动作：后续 benchmark 和报告同时输出 actual calls、attempts 与拒绝原因，并保留边界样本回归。

## 当前评估局限

- `synthetic-complex-v1` 是真实二进制格式的合成 DOCX 集，不是 20～30 份匿名真实业务模板；当前结果不能声称真实业务效果。
- v3 代理盲审虽已完成且 38/38 输出有效，但两位独立代理在 12 个重叠项上 0/12 一致，显示代理复核不稳定；第二位代理的 38/38 `accept` 不能解释为人工通过率，也不能证明业务真实性。

## 变更记录

- 2026-08-24：最终再次完整回归为 `266 passed in 16.34s`，作为本轮最终验证数字；Feishu 同步最终校正至 revision 14，并已按关键词回读确认 `266 passed in 16.34s`。
- 2026-08-24：Feishu sync 已完成并回读核验，状态更新为 `verified`；目标 Wiki 为 `FeMOwwmXTiKEwrkkxFeci59Fn8D`，文档对象为 `Wd01daXJyoNG5Ex3pe3ckOt2njc`，revision 14。新增章节“2026-08-24 复杂 DOCX 基准与 Agent v3”已包含指标、v1～v3、D-012～D-018、代理复核分歧、266 项回归和真实模板下一门槛，并已完成最终数字校正。
- 2026-08-24：完成 v3 代理盲审复核：38/38 输出有效，第二位代理为 38 `accept`、0 `reject`、0 `uncertain`；两位独立代理在 12 个重叠项上 0/12 一致，第一位全 `uncertain`、第二位全 `accept`，因此明确代理复核不能作为人工通过率或业务真实性证据。完整回归最终校正为 `266 passed in 16.34s`，基准专项为 `2 passed`，定向测试为 `64 passed`；Feishu sync 仍为 `pending`。
- 2026-08-24：新增 D-012～D-018，记录环境 SOCKS 代理失败与 `DEEPSEEK_TRUST_ENV_PROXY=false` 默认策略、DeepSeek action envelope、v1/v2/v3 探索差异、observations 快照修复、`synthetic-complex-v1` 冻结结果、代理盲审边界及 actual calls/attempts 预算口径；Feishu sync 标记为 `pending`。本轮未声称完成新的完整回归。
- 2026-08-24：最终数字校正：Agent 专项 `7 passed in 0.63s`；加入 production suggestions 的 `agent_run` 断言后，最后一次完整回归为 `263 passed in 26.37s`；production e2e 单独为 `1 passed in 36.91s`；发布门禁 `SUPPLY_CHAIN_POLICY_OK / NO_LITERAL_SECRETS / OBSERVABILITY_POLICY_OK`。
- 2026-08-24：记录最终验证证据：Agent 专项 `7 passed in 0.63s`，完整回归 `263 passed in 26.37s`，发布门禁 `SUPPLY_CHAIN_POLICY_OK / NO_LITERAL_SECRETS / OBSERVABILITY_POLICY_OK`；`AgentPolicy` 新增 `max_run_seconds` 总时限，`plan_id` 绑定完整候选元数据，专项测试证明相同 snapshot 下字段元数据变化会改变 `plan_id`。
- 2026-08-24：主线完成并行冲突整合。复核事实：结构化 action/policy、受限 Planner、只读工具、DocumentAgent、不可变 review plan、确定性 Verifier、人工批准适配器均已接入；模型规划默认关闭，失败、预算耗尽或总时限到达后回退 rules，默认隐藏正文且模型错误详情不进入结果。最终证据更新为 Agent 专项 `7 passed in 0.63s`、完整回归 `263 passed in 26.37s`；无 Agent 中间态持久化和渲染后自修复循环，继续列为后续事项。
- 2026-08-24：记录并行写入事故；风险记录员实际改写 `src/reportflow/agent/__init__.py`、`models.py`、`tools.py`、`orchestrator.py`，新增 `verifier.py`，导致主线 Agent 导入冲突。按用户指令停止所有代码变更，不回滚、不删除，等待后续处置。
- 2026-08-24：按当前 `parser / suggestions / production_service / generation_worker / renderer` 实现重写日志，补充第一阶段边界、单 block 单字段契约、解析可见性和 Agent 状态持久化延后等高风险点。
