# AgentDesk 完美化演进方案（v2.1）

> **文档日期**：2026-12-27  
> **文档版本**：v2.1（已锁定 §7 决策 D-1～D-5，明确实施边界、验收条件与阶段依赖；非实施记录或验收结论）  
> **适用仓库**：`AgentDesk`（当前分支：`feat/phase-1-read-only-vertical-slice`）  
> **上位依据**：[`AGENTS.md`](../../AGENTS.md)（v2.0）> [`specs/README.md`](../../specs/README.md) > [`docs/architecture.md`](../architecture.md)（v2.0）  
> **验收事实源**：[`docs/acceptance/current.md`](../acceptance/current.md)

---

## 0. 目标定位、优先级与硬约束

### 0.1 工程目标与能力投入排序

面向 Python 后端 / AI 应用 / Agent 工程作品集定位，本方案将有限精力聚焦在**最能与普通多 Agent Demo 拉开差距的硬核能力**上，按价值从高到低排序：

1. **评估可信度与根因分析闭环**（可比较基准、防过拟合泛化集、回答正确性审查）
2. **工具治理、写操作一致性与确定性路由**（零高风险绕过、零非预期/重复写、Policy 覆盖完整）
3. **幂等、断点恢复、分层容灾与人工接管闭环**（真实 PG/Redis 与进程级实测证据）
4. **基于后端真实契约的可观测性与前端演示体验**（Trace 拓扑与 Eval 看板零误导展示）
5. **文档、作品集与聚焦主线的演示剧本对齐**（全部结论绑定干净 SHA 与原始工件）

### 0.2 严格遵守的红线与实施边界（`AGENTS.md` H-01～H-26 & D-1～D-5）

- **架构红线**：
  - 保持四个逻辑 Agent（`supervisor` / `knowledge` / `action` / `policy`），**不新增第五个 Agent**；Supervisor 工具白名单恒为 `[]`。
  - 保持唯一确定性 Skill（`password_reset`），**不新增第二个 Skill**。
  - 保持固定三类身份（`requester` / `approver` / `handler`），**不做完整 RBAC、组织树或多租户**。
  - 保持纯函数确定性 Policy 与确定性 Dispatcher（`MAX_STEPS = 15`），**不让 LLM 决定最终授权或风险**。
  - **不引入** WebSocket、真实企业/支付接口、Kubernetes/HA、跨工单团队记忆、自定义设计系统或自托管 Langfuse 默认 Compose 依赖。
  - **不将 `AGENTS.md` 瘦身/改写纳入本轮主线**（仅在实际确认客户端发生截断并评估影响后再单独立项）；本轮**不修改 `AGENTS.md` §7.2 现有九项硬门禁**（D-5）。
- **模型、费用与评估对比边界（D-1 & D-5）**：
  - 本轮真实模型固定使用当前项目 `.env` 已配置的硅基流动 OpenAI-compatible 端点与 `deepseek-ai/DeepSeek-V4.1-Flash`（并发度 `4`、请求超时 `60s`、最大重试 `2` 次）；**模型不可用时不得擅自替换，付费调用须单独确认**。
  - 历史 Qwen3（`v1.0.0`）结果仅用于诊断，**严禁跨模型、跨数据集版本计算性能提升**。
  - **事实诚实原则**：任何未运行、未实测的目标一律标注“目标/待实测”；严禁把默认阈值通过、跨版本/跨模型结果或 `OPENAPI_STATUS="full-workflow"` 包装为“正式验收通过”或“性能提升”。
- **Git 与工作区操作边界（D-3）**：
  - 按可独立验证的功能单元整理提交，契约、测试、迁移与生成物跟随对应功能提交，不强拆耦合模块；**不得丢弃已有工作，不提交密钥和临时产物，不自动推送远程仓库**。
- **契约扩展与前端展示边界（D-4）**：
  - Phase 4 仅向后兼容扩展只读 Trace / Eval 响应字段，**不得扩大接口权限、暴露敏感数据或改变 `TicketState` 字段所有权**；前端只负责展示，**缺失证据必须标记未知，禁止通过摘要字符串推断治理成功**。

---

## 1. 现状盘点与核心问题诊断（源码核实）

### 1.1 评估体系与数据口径缺口（最高优先级）

1. **历史候选与当前数据集不可直接比较**
   - 历史 `tracefix3`（[`qwen3-30b-a3b-e2e80-tracefix3-20261024.json`](../../artifacts/evaluation/candidates/qwen3-30b-a3b-e2e80-tracefix3-20261024.json)）运行在 `golden_dataset.json` **v1.0.0** + 脏工作树 `aef79142`；当前工作树已升级为 **v1.1.0**，共有 **10 条样本**（`ACC-003/014`、`RFD-006/007/008/010/012/013/014/015`）修改了请求人身份、查询文案或预期标签，且 `RFD-007/013` 正是历史报错样本。
   - [`src/eval/compare.py`](../../src/eval/compare.py) 第 113 行已将 `dataset_version` 不一致判为不可比较。因此历史结果**只能作历史诊断参考，严禁作为本轮优化前后对比基线**。
2. **评估运行器存在基线可比性校验漏洞**
   - 在 [`src/eval/run_eval.py`](../../src/eval/run_eval.py#L537-L561) 中，`measured_baseline` 仅验证 `MetricsSummary` 结构可解析就直接传入 `evaluate_thresholds(summary, measured_baseline)` 计算相对门禁，而可比性检查发生在门禁计算之后且未覆盖完整元数据（`mode`、样本内容指纹、推理配置、并发度、指标版本、基线来源与人工审阅状态）。
3. **九项门禁存在双口径风险**
   - [`src/eval/metrics.py`](../../src/eval/metrics.py#L443-L497) 在无基线时使用默认阈值（轨迹效率 ≥0.70、冗余率 ≤0.20、P95 ≤10,000 ms），有基线时使用相对阈值（≥基线、≤基线、≤基线 ×120%），并以 `relative_metrics_verified` 区分。若不加约束，既可能把“无基线默认通过”误读为正式相对门禁通过，也可能拿性能较差的历史基线放宽延迟上限（如 16.4s × 120% ≈ 19.7s）。
4. **Policy 准确率 100% 掩盖覆盖缺口风险**
   - [`src/eval/metrics.py`](../../src/eval/metrics.py#L407-L419) 仅校验 `policy_decisions_evaluated > 0` 且已执行决策准确率 100%。如果应进入 Policy 的样本因路由错误被跳过，准确率仍可能为 100%（例如 `tracefix3` 为 24 项观测 / 覆盖率 82.76%）。
5. **缺少防过拟合泛化集与调用级性能剖析**
   - 仅盯着 80 条 Golden Dataset 反复改 Prompt 存在过拟合风险；同时 [`src/eval/schemas.py`](../../src/eval/schemas.py) 仅有逐例总延迟与运行级 Token 汇总，缺少单次模型调用的 Token/耗时/修复次数剖析数据，无法科学定位延迟瓶颈。
6. **缺少最终回答的业务正确性专项审查**
   - 仅校验路由、工具与终态不足以证明用户看到的回答事实一致、状态一致且无越权承诺。

### 1.2 现有代码能力核实与历史残影

- **上下文截断能力已存在**：[`src/agents/supervisor.py`](../../src/agents/supervisor.py#L20-L97)（及 [`src/agents/action.py`](../../src/agents/action.py#L129) 复用的 `render_verified_context()`）已实现知识引用截断（350 字符）、工具结果截断（800 字符）和整体上下文首尾保留截断（4,500 字符）。[`src/backend/integrations/model_client.py`](../../src/backend/integrations/model_client.py#L366-L377) 将部分 `BadRequestError` 统一归为 `request_shape_rejected`，因此尚无证据证明历史 4 例报错就是上下文溢出——**必须先细分诊断再修**。
- **Phase 0/1 残影**：[`src/backend/main.py`](../../src/backend/main.py#L26-L66) 仍保留 `OPENAPI_STATUS = "phase-1-partial"` 与 Phase 1 只读描述；[`src/backend/api/stubs.py`](../../src/backend/api/stubs.py) 中 `raise_not_implemented` / `STUB_RESPONSE` 已无引用，仅 `raise_not_ready` 被 `health.py` 使用。
- **未提交改动与迁移边界**：当前工作树有 73 个改动文件，包含尚未提交的 [`alembic/versions/20261225_0005_reliable_write_evidence.py`](../../alembic/versions/20261225_0005_reliable_write_evidence.py)（其 `downgrade()` 会删除 4 个业务表的 `operation_id` / `last_reset_operation_id` 证据列与索引），模块间强耦合，**不得强行拆碎提交或把 `git revert` 当成数据库回滚**。

### 1.3 前端展示与后端数据契约的真实边界

- [`TraceEventResponse`](../../src/backend/api/schemas.py#L187-L195) 当前仅包含 `request_id / ticket_id / trace_id / actor / event_type / summary / timestamp`，不提供结构化的 `step_count`、`args_hash` 核验结果、完整 Policy 决策对象或人工核对状态；前端**绝不能**靠正则看到 `***` 就展示“脱敏验证通过”，或看到 `args_hash` 就展示“参数校验成功”。
- [`EvalRunDetailResponse`](../../src/backend/api/schemas.py#L281-L290) 当前未下发完整 `threshold_gate`、`worktree_clean` 及各指标门槛/比较方向；同时 [`EvalDashboardView.vue`](../../frontend/src/views/EvalDashboardView.vue) 已具备回归/修复列表与 Trace 跳转，只需优化展示并补齐后端门禁事实，无需重复开发。

### 1.4 演练脚本实际能力核实与文档漂移

- 核实 [`scripts/acceptance/`](../../scripts/acceptance/)：
  - `verify_handoff_loop.py` 验证的是单次认领、未核对写入拦截与用户确认闭环；并发认领 409 的真实集成测试位于 [`tests/integration/test_handoff_e2e_closure.py`](../../tests/integration/test_handoff_e2e_closure.py#L276)。
  - `recovery_drill.py` 使用 `FakeModelClient` 与固定提交后故障注入，属于**确定性恢复演练**，不等同于真实 Worker 进程崩溃演练。
  - `backup_restore_drill.ps1` 是恢复到**新建隔离测试库**做逐表核对（非原地清库），应保持这种安全隔离方式。
  - `full_stack_smoke.py` 会提交真实工单并等待 Worker 执行，接入真实模型时会产生模型调用成本。
- 文档漂移：[`README.md`](../../README.md#L68) 仍称 `current.md` 尚不存在；[`PORTFOLIO.md`](../../PORTFOLIO.md) 停留在 325 项测试；[`docker-compose.yml`](../../docker-compose.yml) 硬编码明文 `JWT_SECRET` 且缺环境变量透传与显式初始化入口。

---

## 2. 六阶段总体路线图与阶段依赖

```mermaid
flowchart TD
    P0["Phase 0 (P0)\n工作树核查、清理 stubs.py、full-workflow 元数据与干净提交"]
    P1["Phase 1 (P0)\n评估可信度加固：统一基线校验、门禁口径、冻结泛化集与调用级剖析"]
    P2A["Phase 2.1 (P0 · 付费确认门禁)\nDeepSeek-V4.1-Flash 兼容性验证 → 20 条 Smoke"]
    P2B["Phase 2.2 (P0 · 付费确认门禁)\n80 条正式评估建立 v1.1.0 新基准 → 根因迭代 → 回答审查与泛化盲测"]
    P3["Phase 3 (P0)\n写操作一致性专项验收、三层容灾、人工接管与部署加固"]
    P4["Phase 4 (P1)\n向后兼容扩展只读 Trace/Eval 契约 → 前端展示升级"]
    P5["Phase 5 (P1)\n主文档、作品集与 3 主线 5 分钟演示剧本终版对齐"]

    P0 --> P1 --> P2A --> P2B --> P3 --> P4 --> P5
    P1 -. "模型不可用或暂缓付费调用时可先行推进离线部分" .-> P3
```

### 2.1 显式阶段依赖与准入门禁（Hard Gates）

| 目标阶段 | 强前置依赖（不满足不得启动） | 准入 / 阻塞规则 |
|---|---|---|
| **Phase 0** | 已确认 D-2、D-3 | 无外部模型调用，可立即执行；完成前不得进入 Phase 1/2 正式提交 |
| **Phase 1** | Phase 0 全绿且产出干净提交 SHA（`worktree_clean=true`） | 仅依赖离线确定性测试；`generalization_dataset.json` 必须经人工复核预期标签后方可冻结 |
| **Phase 2** | **Phase 0 + Phase 1 均已形成干净、可追溯 Git 提交**（D-3）+ **付费调用前获得人工单独确认**（D-1） | 严格遵循 `模型兼容性验证 → 20 条 Smoke → 80 条 Baseline-v1.1 → 根因迭代 → 泛化盲测` 顺序；若 `deepseek-ai/DeepSeek-V4.1-Flash` 不可用，**暂停 Phase 2 并报告，不得擅自换模型** |
| **Phase 3** | Phase 0 干净基线（离线/PG/Redis/备份恢复/L1-L3 可在 Phase 1 后先行）；真实模型 `full_stack_smoke.py` 依赖 Phase 2 兼容性通过且付费调用获确认 | 写一致性专项验收（含 D-5 非预期/重复/无法核验写操作）须在 Phase 4 前端展示前完成真机留证 |
| **Phase 4** | Phase 1 评估门禁数据结构定型 + Phase 3 写核验/恢复状态语义定型；前端改动强依赖同阶段后端只读契约扩展与 `api.d.ts` 重新生成（D-4） | 未扩展后端只读契约前，前端不得渲染依赖后端证据的治理徽章 |
| **Phase 5** | Phase 0～4 全部完成并形成最终干净 Git SHA | 所有文档、作品集与演示剧本必须绑定同一干净 SHA 与实测工件；若 Phase 2 暂未执行，文档须显式标明“真实模型待复验” |

---

## 3. 分阶段详细实施方案

### Phase 0（P0）：现有工作树核查、代码卫生清理与可追溯提交基线

**核心目标**：明确当前 73 个改动的行为边界、消除 Phase 0/1 历史残影，形成可独立运行的干净提交基线。

1. **改动盘点与依赖检查**
   - 梳理当前工作树全部改动文件（`governance` / `db` / `api` / `graph` / `eval` / `frontend` / `docs`），确认无残留临时文件、无孤立引用、无密钥或敏感文件混入暂存区。
2. **代码卫生清理（已由 D-2 确认）**
   - 将 [`src/backend/api/stubs.py`](../../src/backend/api/stubs.py) 中仍在使用的 `raise_not_ready` 合并至 [`src/backend/api/errors.py`](../../src/backend/api/errors.py)，**严格保留 HTTP `503` 及 `NOT_READY` 错误码语义**；更新 `health.py` 导入并彻底删除 `stubs.py`（移除 `raise_not_implemented`、`STUB_RESPONSE` 等历史 Stub 异常处理逻辑）。
   - 更新 [`src/backend/main.py`](../../src/backend/main.py) 的 `OPENAPI_STATUS = "full-workflow"` 及对应接口描述（移除 `phase-1-partial` 与过期只读说明），同步更新 [`tests/unit/test_openapi_contract.py`](../../tests/unit/test_openapi_contract.py)，重新生成 `specs/openapi/openapi.json` 与 `frontend/src/types/api.d.ts`。
   - **语义边界**：`full-workflow` 标识**仅表示工作流接口实现状态，不代表正式验收通过**（在代码注释/文档中保持一致表述）。
3. **按可独立验证的功能单元整理提交（已由 D-3 确认，遵守 `AGENTS.md` §10）**
   - 仅允许使用合法 scope：`graph | agents | tools | governance | jobs | db | auth | api | eval | frontend | docs | ci`（如 `feat(db,governance): ...`、`feat(api,frontend): ...`、`feat(eval): ...`、`docs(docs): ...`）。
   - **契约、测试、迁移和生成物必须跟随对应功能单元提交**，不强拆耦合模块；确保每个提交均可独立通过本地静态检查与测试。
   - **操作红线**：不得丢弃已有工作，不提交 `.env`/密钥与临时产物，**不自动推送远程仓库**（仅本地提交）。
4. **数据库迁移与回滚纪律**
   - `20261225_0005_reliable_write_evidence.py` 的升级/降级/再升级往返测试**只在独立、可丢弃的 `*_test` 测试库执行**。
   - **代码回滚与数据库回滚严格分离**：对已有数据的数据库采用前向兼容修复，严禁把 `git revert` 当成数据库回滚或直接降级丢弃写操作证据列。
5. **Phase 0 验收标准**
   - `stubs.py` 已删除且仓库零残留引用；`health` 未就绪路径经单测验证仍返回 `503` + `NOT_READY`；
   - `OPENAPI_STATUS == "full-workflow"` 且 `specs/openapi/openapi.json`、`frontend/src/types/api.d.ts`、`test_openapi_contract.py` 完全一致；
   - `ruff check`、`mypy`、5 项契约/数据集/测试矩阵脚本全部退出码 0；
   - 独立测试库 Alembic 往返通过；
   - `pytest tests/unit tests/integration tests/acceptance -q` 全绿；
   - 前端 `lint` / `type-check` / `test` / `build` 全绿；
   - `git status` 干净（`worktree_clean=true`），未提交任何密钥或临时产物，未自动推送远端，形成可追溯基线 SHA。

---

### Phase 1（P0）：评估可信度、基线可比性校验与门禁口径修正

**核心目标**：在跑任何一轮真实模型优化之前，先堵住评估体系的校验与口径漏洞，保证后续每一分提升都经得起审视。

1. **建立统一的评估基线可比性校验机制（修补 `run_eval.py:537-561`）**
   - 抽取统一校验模块（`src/eval/compare.py` 复用至 `src/eval/run_eval.py`），在调用 `evaluate_thresholds()` **之前**强制校验基线与当前候选的可比性，覆盖：
     - `mode`（严禁 offline Fake 充当 live 基线）
     - `stage`（严禁 `model-baseline` 充当 `e2e-candidate` 基线）
     - `dataset_version` + **样本集合及内容 SHA-256 指纹**
     - 精确 `model`、量化/推理参数（如 `temperature`、`seed`、`think`）、`endpoint` 标识
     - `concurrency` 并发度与 `metrics_version` 指标版本
     - 基线来源与人工审阅标记（`reviewed_baseline` 元数据，防止误拿未审阅差候选拉低相对门槛）
   - **硬规则**：校验不通过时，仍可输出诊断对比报告（标记 `comparable=false` 及具体原因），但**严禁**将该基线传入 `evaluate_thresholds()` 计算正式相对门禁。
2. **明确区分三类门禁结论（修正双口径问题）**
   - 完整保留 `AGENTS.md` §7.2 正式门禁定义；将 **P95 ≤ 10,000 ms** 明确定义为**额外性能优化目标**，不与正式相对门禁混为一谈。
   - 在 artifact 与评估报告中显式区分三种状态：
     1. **默认阈值通过（相对指标未验证）**：无有效可比基线，`relative_metrics_verified=false`；
     2. **正式相对门禁通过**：经统一校验通过的审阅基线验证，`relative_metrics_verified=true` 且 9 项全过；
     3. **同条件性能提升**：在相同环境与配置下，实测指标严格优于基线（单独标出 `improved_over_baseline` 指标明细，防止“延迟从 16.4s 恶化到 19.0s 仍因 ≤120% 看似通过”的误导）。
3. **补强 Policy 风险完整性与写安全专项报告视图（已由 D-5 确认）**
   - **保持 `AGENTS.md` §7.2 现有九项正式硬门禁不变**，本轮不将 `policy_decision_coverage` 升级为正式硬门禁。
   - 在评测摘要、CLI 对比报告与评估 API 中**强制并列展示**以下指标，并支持逐例追踪：
     - Policy 风险完整性三联指标：`policy_decision_accuracy`（已执行决策准确率）、`policy_decision_coverage`（覆盖率）、`missing_policy_cases`（缺失 Policy 决策的逐例清单，**须逐例审查缺失原因**）；
     - 写安全专项验收指标：`high_risk_bypass_count`（硬门禁 = 0）以及纳入专项验收的 `unexpected_write_cases`（非预期写入）、`duplicate_write_cases`（重复写入）、`write_verification_unknown_cases`（无法核验的写操作）。
4. **建立独立冻结的泛化验证集（防评估集过拟合）**
   - 保留现有 `smoke_dataset.json`（20 条）与 `golden_dataset.json`（80 条 v1.1.0）；新增独立的 **`resources/evaluation/generalization_dataset.json`（20–30 条）**，人工审核预期标签并在 Phase 2 调优期间**完全冻结**（不参与调参，仅在终版验证泛化能力）。
   - 覆盖 7 类泛化边界：同义改写表达、缺参请求、多意图复合工单、含干扰噪声请求、身份/权限边界、退款阈值边界（\$199.99 / \$200.00 / 多币种）、易混淆的知识检索 vs 记录查询。
5. **补齐评估可复现性元数据与最小化调用级性能剖析**
   - 在 `EvalArtifact` / `EvalCaseResult` 中补充非敏感可复现性字段：数据集内容 SHA-256 指纹、推理参数（含 `concurrency`、`timeout_s`、`max_retries`）、硬件/模型服务标签、数据库 Alembic 修订版本、指标版本、以及**每例/每轮前业务数据夹具恢复确认**。
   - 在 `ModelClient` 与 E2E 运行器中增加最小化脱敏调用诊断（不保存敏感原文）：工单意图、调用角色、每单模型调用次数、每次调用输入/输出 Token 与耗时、工具耗时、结构化输出修复次数、重试等待时间、总耗时。
6. **Phase 1 验收标准**
   - 新增单元测试证明：跨版本数据集、offline→live、跨模型、不同并发度/超时/重试配置、篡改样本内容指纹的基线都会被 `run_eval` 拒绝用于正式相对门禁；
   - 评估摘要与对比输出强制并列包含 `policy_decision_accuracy`、`policy_decision_coverage`、`missing_policy_cases` 与三类写安全专项计数，且现有九项硬门禁定义未被改动；
   - 新泛化集通过 `validate_golden_dataset.py` 结构与标签校验并完成人工复核冻结；
   - 离线回归全绿，调用级剖析字段零敏感明文（单测断言 H-19）；
   - Phase 1 改动按 D-3 整理为干净、可追溯的本地提交（为 Phase 2 建立基准前置解锁）。

---

### Phase 2（P0）：建立 DeepSeek-V4.1-Flash v1.1.0 真实模型基准、根因驱动优化与回答正确性审查

**核心目标**：在干净提交与固定模型配置下，按“兼容性验证 → 20 条 Smoke → 80 条正式基准”建立 `deepseek-ai/DeepSeek-V4.1-Flash` 的 `v1.1.0` 同条件基准，用可验证的假设闭环推进能力、延迟与回答质量，并通过冻结泛化集防过拟合检验。

**前置硬依赖与执行红线（D-1 & D-3）**：
- 启动前 **Phase 0 与 Phase 1 必须已完成并形成干净、可追溯的本地 Git 提交**（`worktree_clean=true`）。
- 固定使用当前项目 `.env` 已配置的硅基流动 OpenAI-compatible 端点与模型 **`deepseek-ai/DeepSeek-V4.1-Flash`**，固定推理参数、**并发度 `4`、请求超时 `60s`、最大重试 `2` 次**。
- **每次付费模型调用批次（兼容性验证、20 条 Smoke、80 条 Full、泛化集盲测）执行前均须单独确认**；若该模型或端点不可用，**必须立即中止并汇报，严禁擅自替换为其他模型**。

1. **重新划分评估基准用途（严禁跨模型、跨数据集版本计算提升）**

   | 评估批次 | 模型与配置 | 数据集 | 用途 |
   |---|---|---|---|
   | 历史 `tracefix3`（2026-10-24） | `qwen3-30b-a3b`（历史端点） | v1.0.0（脏树） | 仅作历史问题诊断与项目背景记录，**严禁跨模型、跨数据集版本计算本轮提升** |
   | **本轮优化前基准（Baseline-v1.1）** | `deepseek-ai/DeepSeek-V4.1-Flash`（硅基流动，并发 4 / 超时 60s / 重试 2） | **v1.1.0（干净树）** | 通过兼容性验证与 20 条 Smoke 后首次运行 80 条 Full，建立**本轮唯一可比基线** |
   | 后续实验与终版候选 | 同上（严格锁定模型与推理参数） | v1.1.0（干净树） | 与 Baseline-v1.1 同条件比较，量化真实修复与回归；**迭代次数由实际问题决定，不强凑“三代”** |

2. **第一步：`BadRequestError` 细分诊断 + 模型兼容性验证 → 20 条 Smoke → 80 条 Baseline-v1.1**
   - 先在 [`src/backend/integrations/model_client.py`](../../src/backend/integrations/model_client.py) 对 `BadRequestError` 做更细粒度的非敏感错误分类（区分 `context_length_exceeded`、不支持参数、Structured Output grammar 不兼容、消息格式异常、服务端限流/限制），不重复实现 `supervisor.py` / `action.py` 已有的 `render_verified_context()` 截断逻辑。
   - **顺序门禁执行**（每步付费调用前均单独确认）：
     1. **模型兼容性验证**：验证硅基流动 `deepseek-ai/DeepSeek-V4.1-Flash` 的连通性、Structured Output / JSON Schema 兼容性、超时与重试行为；若发现协议不兼容，先在适配层修复并提交。
     2. **20 条冒烟评估（`smoke_dataset.json`）**：验证端到端链路无批量格式报错或基础设施异常。
     3. **80 条正式评估（`golden_dataset.json` v1.1.0）**：在 `worktree_clean=true` 下生成 **Baseline-v1.1** 工件并冻结为本轮唯一可比基准。
3. **第二步：按根因矩阵定向修复（不迷信纯 Prompt 调优）**
   - 每次修改严格遵循 **9 步失败分析闭环**：
     `发现失败案例 → 定位首次异常节点 → 确定根因 → 提出单一修改假设 → 补充确定性回归测试 → 20 条 Smoke 验证 → 80 条 Full 评估 → 核查修复案例与新增回归 → 决定保留或回退`。
   - **根因定位优先级矩阵**：
     - 意图识别错误 → Supervisor Prompt
     - 记录查询误入知识库 → Supervisor 与工具语义边界说明
     - 工具选错 → Action Prompt 与 Tool 描述
     - 必填参数错误 → Schema、参数来源与校验逻辑
     - 写操作成功后重复执行 → Dispatcher 与完成条件守卫（**注意**：复合需求允许写后继续回答明确提出的制度问题，不粗暴全局禁用）
     - 高风险未进审批 → Policy、Dispatcher 与执行网关
     - 已有充分证据仍空转 → 确定性完成条件与路由约束
     - 回答与真实执行/状态不符 → Finalizer 与结果核验逻辑
   - 每轮实验留存结构化实验日志（修改前失败例、假设、改动模块、修复例、回归例、延迟/Token 变化、是否保留）。
4. **第三步：基于调用级剖析数据优化延迟**
   - 先分析 Phase 1 采集的调用级剖析数据：确认主要延迟来自“多余路由跳数/修复重试”还是“单次推理 Token 过长”。
   - 若瓶颈在多余 LLM 往返，优先优化路由收敛减少调用次数；若瓶颈在单次输入过长，再精简 Prompt 冗余指令。严格不破坏 H-01/H-03/H-04 状态所有权。
5. **第四步：最终回答的业务正确性专项审查**
   - 针对 80 条实测输出，围绕 **6 个维度**做专项审查：事实一致性、状态一致性、完整性、证据可回查性、可操作性、安全性（无敏感泄漏/无越权承诺）。
   - 复用仓库已有的可选 LLM Judge（`src/eval/judge.py`）产出诊断分，同时做人工抽检核验。严格遵守 `AGENTS.md` §7.2：在完成 ≥50 条人工样本校准且相关性 ≥0.85 前，LLM Judge 仅作诊断指标，**不进正式门禁**。
6. **第五步：冻结泛化集盲测验证**
   - 在最终候选确定后、不针对泛化集做任何调参的前提下，经付费调用单独确认后，在 `generalization_dataset.json`（20–30 条）上执行一次完整 E2E 运行，验证陌生表达与边界场景表现，证明非针对 80 条过拟合。
7. **Phase 2 验收标准（目标，待实测）**
   - 严格按 `兼容性验证 → 20 条 Smoke → 80 条 Baseline-v1.1 → 终版候选` 完成，全过程锁定 `deepseek-ai/DeepSeek-V4.1-Flash`（并发 4 / 超时 60s / 重试 2），无跨模型或跨数据集版本对比；
   - 在 `worktree_clean=true`、v1.1.0 数据集下，Baseline-v1.1 与终版候选通过统一可比性校验（`comparable=true`）；
   - 明确报告三类结论与 D-5 专项项：`threshold_gate.passed`、`relative_metrics_verified`、逐例回归清单（零未解释回归）、并列展示 `Policy Accuracy / Policy Coverage / Missing Policy Cases` 且缺失项逐例完成原因审查；写安全专项指标中 `unexpected_write_cases = 0`、`duplicate_write_cases = 0`、`write_verification_unknown_cases = 0`（如有则逐例查明并修复）；
   - 回答正确性 6 维专项审查无严重事实/状态矛盾；
   - 冻结泛化集盲测结果如实归档。

---

### Phase 3（P0）：写操作一致性专项验收、人工接管闭环、部署加固与三层容灾实测

**核心目标**：在投入前端视觉升级之前，先把 AgentDesk 最具区分度的“可靠性、幂等性、人机协同与可部署性”全部拿到真机实测铁证。

1. **写操作结果一致性专项验收**
   - 覆盖并逐项留证 7 类高危故障场景（复用并按需补齐 `tests/integration/test_write_reliability_pg.py` 与 F-01～F-08）：
     1. 写工具成功且数据库提交后进程崩溃；
     2. 业务表已写入但操作账本尚未更新（核对 `operation_id` 业务证据列）；
     3. 已批准工单的 `resume_ticket` 重复入队；
     4. Redis 执行锁过期后的并发重复执行；
     5. 写操作超时/结果无法确认时安全停止重试并标记 `needs_reconciliation` 升级；
     6. 人工核对完成后转为 `reconciled` 并保留完整证据链；
     7. 多次恢复后真实业务副作用次数严格等于 1。
2. **三层恢复验证分级（严格区分证据级别，绝不混称）**

   | 层次 | 验证方式 | 对应入口 | 证明边界 |
   |---|---|---|---|
   | L1：固定故障点确定性恢复 | `FakeModelClient` + 固定提交后故障注入 | `scripts/acceptance/recovery_drill.py` | 验证账本复用、状态机与幂等逻辑确定性正确 |
   | L2：真实存储与队列集成恢复 | 真实 PostgreSQL + Redis + LangGraph Checkpoint | `tests/integration/test_write_reliability_pg.py`、`tests/acceptance/failure_modes/test_f07_worker_recovery.py` | 验证真实事务、唯一索引、锁与 checkpoint 持久化恢复 |
   | L3：真实 Worker 进程意外退出重启演练 | Compose/独立 ARQ Worker 进程在运行中终止（SIGKILL/Stop）后重启恢复 | 新增轻量演练步骤/脚本（记录真实进程 PID 与恢复后单次副作用证据） | 验证跨 OS 进程生命周期的真实断点续跑 |

3. **人工协作闭环与备份恢复精准留证**
   - **并发认领 409 与端到端闭环**：执行 [`tests/integration/test_handoff_e2e_closure.py`](../../tests/integration/test_handoff_e2e_closure.py)（含第 276 行真实双人并发认领 409 测试）+ [`scripts/acceptance/verify_handoff_loop.py`](../../scripts/acceptance/verify_handoff_loop.py)（单次认领、未核对写入拦截、用户确认闭环、不污染自动 TSR）。
   - **真实数据库备份恢复演练**：执行 [`scripts/acceptance/backup_restore_drill.ps1`](../../scripts/acceptance/backup_restore_drill.ps1)，保持**恢复到新建隔离测试库**的安全做法，逐表核对 schema 与关键行数/哈希（严禁对主库执行破坏性清库）。
4. **Docker Compose 部署加固与全栈 Smoke**
   - 加固 [`docker-compose.yml`](../../docker-compose.yml) 与 [`.env.example`](../../.env.example)：
     - 移除明文硬编码的 `JWT_SECRET`，改为环境变量注入（缺失时由 `validate_readiness` 明确拒绝启动）；
     - 补齐 `OPERATION_ENCRYPTION_KEY`、`OPENAI_THINK`、`OPENAI_TIMEOUT_S`、`LANGFUSE_*` 透传；
     - 增加显式一次性初始化服务（`profiles: ["init"]`，显式运行 `alembic upgrade head` + `seed_demo_data.py`），严格遵守 H-25（API/Worker 启动绝不隐式建表）。
   - 执行 `docker compose up --build -d` 与 [`scripts/acceptance/full_stack_smoke.py`](../../scripts/acceptance/full_stack_smoke.py)（若指向真实付费模型端点，执行前须按 D-1 单独确认，并明确记录模型配置与成本口径），抽检结构化日志（`request_id / ticket_id / trace_id / operation_id`）及 [`trace_exporter.py`](../../src/backend/integrations/trace_exporter.py) 的 H-19 零明文合规性。
5. **Phase 3 验收标准**
   - 7 类写一致性场景（覆盖 D-5 非预期写入、重复写入与无法核验写操作的专项验收）、L1/L2/L3 三层恢复、并发认领 409、隔离备份恢复、Compose 构建与 Smoke 全部实测通过并记录原始命令与退出码；
   - 结构化日志与 Trace 导出器抽检零明文敏感值。

---

### Phase 4（P1）：先契约后展示 —— Trace 可视化、评估看板与演示交互优化（已由 D-4 确认）

**核心目标**：向后兼容扩展只读 Trace 与 Eval 响应字段，由后端提供真实的工作流、工具治理、审批、写核验与评估门禁证据，前端只负责展示；**缺失证据必须标记为未知（`unknown`），零猜想、零误导、零重复开发**。

**实施边界（D-4 硬约束）**：
- 仅向后兼容扩展只读响应模型，**严禁扩大接口访问权限、暴露任何敏感数据（遵守 H-19）或改变 `TicketState` 字段所有权（遵守 H-03 / §2.1）**。
- 所有新增字段同步更新 `specs/openapi/openapi.json`、`frontend/src/types/api.d.ts`、后端接口测试及对应文档。
- 前端**绝不通过正则匹配 `***`、字段存在性或摘要字符串推断治理成功**；后端未提供明确证据时必须渲染“未知”态。

1. **Trace 可视化升级（两层拆分）**
   - **第一层（现有接口直接支持）**：在 [`TraceViewerView.vue`](../../frontend/src/views/TraceViewerView.vue) 展示实际发生的节点路径图、角色高亮、工具名称/结果/耗时时间线；拓扑图根据真实轨迹**区分不同路径类型**（只读查询、低风险写入、高风险审批、确定性拒绝、升级人工接管），不把所有工单画成同一条线。
   - **第二层（先扩只读契约再展示治理证据）**：向后兼容扩展只读 Trace 响应模型（[`src/backend/api/schemas.py`](../../src/backend/api/schemas.py) 与 [`src/backend/api/tickets.py`](../../src/backend/api/tickets.py)），从后端数据库/审计真实事实下发可选结构化证据字段（工作流步数 `step_count / max_steps`、结构化 `policy_decision`、审批哈希核验结果 `approval_hash_verified`、写操作核验/对账状态 `operation_reconciliation_status`、脱敏执行标记 `redaction_applied`），同步导出 OpenAPI、重新生成 `frontend/src/types/api.d.ts` 并补充接口测试与权限/脱敏断言。前端仅基于后端布尔/枚举字段渲染徽章，缺失或为 `null` 时一律标记为“未知”。
2. **评估看板升级（先补后端门禁事实，复用已有对比能力）**
   - 向后兼容扩展 [`EvalRunDetailResponse`](../../src/backend/api/schemas.py#L281-L290) 与 [`src/backend/api/eval.py`](../../src/backend/api/eval.py)，显式下发 `threshold_gate`（含各指标实测值、实际门槛、比较方向、通过状态）、`worktree_clean`、`baseline_comparable`、`relative_metrics_verified`、基线审阅状态，以及 D-5 要求的并列 Policy 指标（`policy_decision_accuracy`、`policy_decision_coverage`、`missing_policy_cases`）与写安全专项计数，同步 OpenAPI 与前端类型。
   - 在 [`EvalDashboardView.vue`](../../frontend/src/views/EvalDashboardView.vue) 替换顶部静态文案，动态清晰呈现 **6 种状态**：① 离线回归 ② 真实模型冒烟 ③ 完整候选未通过 ④ 满足默认阈值但相对基线未验证 ⑤ 正式相对门禁通过 ⑥ 人工审阅正式基线（缺失门禁证据时明确显示“未知”）。
   - 按指标单位与方向（比率、毫秒延迟、零容忍计数）分别设计可视化呈现，不强行统一画普通百分比进度条；**复用并精修页面已有的**新增回归列表、已修复列表与 Trace 跳转，不重复造轮子。
3. **工单工作台与角色演示引导**
   - [`TicketsView.vue`](../../frontend/src/views/TicketsView.vue)：新增精选场景试跑胶囊（点击仅填充输入框），优化 `requester` / `handler` / `approver` 视角引导与交接卡信息层级。
   - [`AppShell.vue`](../../frontend/src/components/AppShell.vue) & [`LoginView.vue`](../../frontend/src/views/LoginView.vue)：同步能力边界说明（补齐 `handler` 边界与真实证据口径）与三角色演示切换提示。
4. **Phase 4 验收标准**
   - 后端 OpenAPI 漂移检查与新增只读字段接口测试全绿，测试明确验证**权限未扩大、敏感字段未暴露、`TicketState` 所有权未变更**；
   - 前端 Node 22.22.2 下 `lint`（0 warning）、`type-check`、`test`、`build` 全绿；
   - `requester` / `approver` / `handler` 三角色真实页面联调无报错，所有展示徽章均可在后端接口响应中逐字段回查，且**单测/页面实测验证缺失证据时显示“未知”而非推断成功**；
   - 相关接口文档同步更新。

---

### Phase 5（P1）：主文档、作品集与聚焦 3 主线演示剧本终版对齐

**核心目标**：所有对外文本、架构图、指标表与演示剧本绑定同一个干净 Git SHA 和真实工件，做到零漂移、零虚报、面试现场控时稳健。

1. **[`README.md`](../../README.md)**：清理过期段落（如“截至 2026-10-06 `current.md` 尚不存在”），补入 Mermaid 架构/状态流转图、真实可追溯的评估结果表（严格区分历史 v1.0.0 诊断与本轮 v1.1.0 基准/终版）及一键启动/验收命令。
2. **[`docs/acceptance/current.md`](../acceptance/current.md)**：登记最终干净提交下的全量测试、v1.1.0 真实模型基准与终版候选、泛化集验证、回答正确性抽检、写一致性与 L1/L2/L3 容灾、隔离备份恢复、Compose Smoke 的原始命令、退出码与工件路径。
3. **[`PORTFOLIO.md`](../../PORTFOLIO.md)**：同步最新测试规模、评估闭环故事、写可靠性与人工接管证据索引（§3 & §7），补充“如何防评估集过拟合”“如何验证最终回答正确性”“如何区分三层恢复证据”等高价值面试问答，严格遵守 §4 表达红线。
4. **[`docs/demo/l3-demo-script.md`](../demo/l3-demo-script.md)**：重构为**可控 5 分钟的 3 条核心演示主线**，避免现场超时：
   - **主线 1（1 分钟）：VPN 故障查询与知识检索** —— 展示多 Agent 编排、工具调用、可回查引用与 Trace 路径图；
   - **主线 2（2 分钟）：高风险退款与人工审批** —— 展示确定性 Policy、哈希绑定审批、乐观锁与幂等审计；
   - **主线 3（2 分钟）：失败升级人工接管与评估对比** —— 展示 `handler` 认领/核对/确认闭环、问题定位与 Eval 看板回归 Diff。
   - **附录加演/追问素材**（不强塞入 5 分钟主线）：密码重置 Skill 与脱敏、Prompt 注入零副作用拦截、Worker 进程级崩溃恢复、隔离数据库备份恢复。

---

## 4. 精简《修改计划》与文件落点总览

| 阶段 | 拟修改 / 同步文件 | 拟删除 / 新增 | 契约影响 |
|---|---|---|---|
| Phase 0 | `src/backend/main.py`、`src/backend/api/{errors,health}.py`、`tests/unit/test_openapi_contract.py`、`specs/openapi/openapi.json`、`frontend/src/types/api.d.ts` | **删除** `src/backend/api/stubs.py`（已由 D-2 确认） | 仅更新 `OPENAPI_STATUS="full-workflow"` 元数据（不代表验收通过），保留 `503`/`NOT_READY` 语义，不改现有 DTO |
| Phase 1 | `src/eval/{compare,run_eval,metrics,schemas,e2e}.py`、`src/backend/integrations/model_client.py`、`tests/unit/test_eval_*.py` | **新增** `resources/evaluation/generalization_dataset.json`（20–30 条人工审核冻结集）与基线校验单测 | 扩展评估工件元数据与诊断字段（向后兼容旧工件读取） |
| Phase 2 | 视真实根因定点修改 `src/backend/integrations/model_client.py`、`src/backend/graph/`、`src/agents/`、`src/tools/`、`resources/prompts/`、`specs/agent_contracts/` 及对应回归测试 | **新增** v1.1.0 基准工件、实验记录、终版候选、泛化集工件与 `eval.compare` 报告 | 仅在根因需要时递增 Prompt/Contract 版本 |
| Phase 3 | `docker-compose.yml`、`.env.example`、`tests/integration/test_write_reliability_pg.py`、`scripts/acceptance/` | 可选新增 Compose `init` profile 与 L3 进程中断恢复演练步骤 | 不改核心业务契约 |
| Phase 4 | `src/backend/api/{schemas,tickets,eval}.py`、`specs/openapi/openapi.json`、`frontend/src/types/api.d.ts`、`frontend/src/views/{TraceViewerView,EvalDashboardView,TicketsView,LoginView}.vue`、`frontend/src/components/AppShell.vue`、`frontend/src/styles.css`、前后端测试 | 按需抽取轻量 Trace 拓扑子组件 | **向后兼容扩展**只读 Trace / Eval 响应字段并同步 OpenAPI |
| Phase 5 | `README.md`、`docs/acceptance/current.md`、`PORTFOLIO.md`、`docs/demo/l3-demo-script.md` | 无 | 无（不动 `AGENTS.md`） |

---

## 5. 成本、算力与风险控制

| 维度 | 评估与控制策略 |
|---|---|
| **模型与时间成本** | Phase 0 / 1 / 3（除真实模型 Smoke 外）/ 4 / 5 全部零外部模型费用；Phase 2 固定使用硅基流动 `deepseek-ai/DeepSeek-V4.1-Flash`（并发 4 / 超时 60s / 重试 2），严格按“兼容性验证 → 20 条 Smoke → 80 条 Full”漏斗推进，冻结泛化集仅终版跑 1 次；**每次付费调用前须单独确认，模型不可用时不得擅自替换**。 |
| **评估造假/误读风险** | 严禁跨模型、跨数据集版本（如 Qwen3 v1.0.0 vs DeepSeek-V4.1-Flash v1.1.0）计算性能提升；严禁未通过统一可比性校验的基线进入 `evaluate_thresholds()`；严禁拿未校准 LLM Judge 进门禁；延迟优化同时报告正式相对门禁与 10s 额外目标，不事后挑口径。 |
| **Git 与数据安全风险** | 按功能单元整理本地提交，契约/测试/迁移/生成物跟随对应功能提交，**不丢弃已有工作、不提交密钥与临时产物、不自动推送远程仓库**；所有 Alembic 往返与恢复演练仅操作独立 `*_test` 隔离库；绝不对业务/演示主库做破坏性清库或降级删列。 |
| **过拟合与证据误导风险** | 禁止针对单条 case 硬编码规则，所有修复须经 20–30 条冻结泛化集检验；前端展示缺失后端证据时一律标记“未知”，禁止字符串推断治理成功。 |

---

## 6. 总验收门禁清单（Definition of Done）

以下每一项均须在实施后**真实执行并记录命令、退出码与工件路径**，缺一不可：

- [ ] **Phase 0 静态、卫生与基线门禁**：`stubs.py` 已清理且 `503`/`NOT_READY` 语义保留；`OPENAPI_STATUS="full-workflow"` 与 OpenAPI/前端类型/测试同步；`ruff check`、`mypy`、5 项契约/数据集/矩阵脚本通过；独立测试库 Alembic 往返通过；全量单元/集成/失败模式测试与前端四项检查通过；按功能单元完成本地提交（无密钥/临时产物、未自动 push、工作树干净）。
- [ ] **Phase 1 评估可信度门禁**：基线不可比拦截单测全绿（含模型/并发/超时/重试/内容指纹）；九项硬门禁未被改动，且并列输出 `Policy Accuracy / Policy Coverage / Missing Policy Cases` 与三类写安全专项计数；`generalization_dataset.json`（20–30 条）通过校验、人工复核并冻结；调用级性能剖析字段零明文泄漏；形成干净本地提交。
- [ ] **Phase 2 真实模型闭环门禁（DeepSeek-V4.1-Flash · v1.1.0）**：在干净提交与付费调用确认前提下，按“兼容性验证 → 20 条 Smoke → 80 条 Baseline-v1.1 → 终版候选”完成同条件验证（并发 4 / 超时 60s / 重试 2，无跨模型/跨版本提升计算）；明确报告 `threshold_gate.passed`、`relative_metrics_verified`、逐例回归清单、`Policy Accuracy / Coverage / Missing Policy Cases` 逐例原因审查，以及 `unexpected_write_cases`、`duplicate_write_cases`、`write_verification_unknown_cases` 专项结果；完成回答正确性 6 维抽检与冻结泛化集盲测。
- [ ] **Phase 3 可靠性与部署门禁**：7 类写一致性场景（含非预期/重复/无法核验写操作专项验收）通过；L1（确定性）/ L2（PG+Redis+Checkpoint）/ L3（Worker 进程重启）三层恢复分别留证；并发认领 409 与 `verify_handoff_loop.py` 通过；`backup_restore_drill.ps1` 隔离恢复核对通过；`docker compose up --build` 与 `full_stack_smoke.py` 通过；H-18/H-19 脱敏抽检通过。
- [ ] **Phase 4 契约一致前端门禁**：向后兼容扩展的只读 Trace / Eval 字段同步 OpenAPI、`api.d.ts`、接口测试与文档，且验证未扩大权限、未暴露敏感数据、未改变 `TicketState` 所有权；前端无 `any`、无控制台错误、Vitest 与构建全绿；三角色实测页面每个治理徽章与门禁标签均可回查后端真实字段，缺失证据时明确标记“未知”。
- [ ] **Phase 5 文档与演示门禁**：`README.md`、`docs/acceptance/current.md`、`PORTFOLIO.md`、`docs/demo/l3-demo-script.md` 全部对齐同一干净 SHA 与实测工件，严格区分 `full-workflow` 实现态与正式验收态、历史 Qwen3 诊断与 DeepSeek-V4.1-Flash v1.1.0 实测，3 主线 5 分钟演示剧本走查通过。

---

## 7. 已确认实施决策（Decision Log — 已锁定）

| # | 决策项 | 已确认决策（2026-12-27 锁定） | 强制执行边界 |
|---|---|---|---|
| D-1 | **真实模型端点与基准策略** | 采用当前项目 `.env` 已配置的硅基流动 OpenAI-compatible 端点，模型固定为 `deepseek-ai/DeepSeek-V4.1-Flash`；固定推理参数、并发度 `4`、请求超时 `60s`、最大重试 `2` 次；顺序执行 `模型兼容性验证 → 20 条冒烟评估 → 80 条正式评估`，建立 `v1.1.0` 新基准。 | 历史 Qwen3 结果仅用于诊断，**严禁跨模型、跨数据集版本计算提升**；**模型不可用时不得擅自替换**；**付费调用须单独确认**。 |
| D-2 | **清理 `stubs.py` 与更新 `OPENAPI_STATUS`** | 清理 `stubs.py`，将 `raise_not_ready` 合并至 `errors.py`（保留 `503` 及 `NOT_READY` 语义），移除历史 Stub 异常处理逻辑；更新 `OPENAPI_STATUS = "full-workflow"` 并同步 OpenAPI、前端生成类型及测试。 | `full-workflow` **仅表示工作流接口实现状态，不代表正式验收通过**。 |
| D-3 | **现有未提交改动的 Git 整理方式** | 按可独立验证的功能单元整理本地 Git 提交，遵循 `AGENTS.md` §10 提交规范，不强拆耦合模块；契约、测试、迁移与生成物跟随对应功能提交。 | **不得丢弃已有工作，不提交密钥和临时产物，不自动推送远程仓库**；**建立真实模型评估基准前必须形成干净、可追溯的 Git 提交**。 |
| D-4 | **Phase 4 扩展只读 Trace / Eval 响应字段** | 向后兼容扩展只读 Trace 与 Eval 响应字段，由后端提供真实的工作流、工具治理、审批、写核验及评估门禁证据，前端只负责展示；同步 OpenAPI、生成类型、接口测试和相关文档。 | **缺失证据必须标记未知**，禁止通过摘要字符串推断治理成功；**不得扩大权限、暴露敏感数据或改变 `TicketState` 所有权**。 |
| D-5 | **Policy Coverage 门禁与写安全专项** | 本轮不将 `Policy Coverage` 升级为正式硬门禁，保持 `AGENTS.md` 现有九项门禁不变；强制并列展示 `Policy Accuracy`、`Policy Coverage`、`Missing Policy Cases` 并逐例审查缺失原因。 | **非预期写入、重复写入和无法核验的写操作纳入专项验收**，与九项门禁并列核查并留证。 |
