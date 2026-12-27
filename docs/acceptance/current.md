# 当前验收结论

**结论：仍未通过真实模型完整图 E2E 门禁。** 本文记录 2026-10-23 诊断基线候选、2026-10-24 补登的 4 次真实模型 80 条完整图候选（含最近一次可追溯运行 `tracefix3`），以及随后基于诊断完成的修复与验证边界。当前 HEAD（`1001fa6`）与工作树尚未运行新的 live E2E，因此**不得**把任何“预期/投影”数值写成实测成绩。

## 1. 最近一次可追溯真实模型完整图候选（未通过）

### 1.1 2026-10-24 四次候选运行补登（均基于 `aef7914` 脏工作树，均未通过门禁）

| 候选 artifact | Run ID | 时间（UTC） | Prompts (`act/kno/pol/sup`) | Intent | Handoff | Jaccard | Policy（评估数/覆盖） | High-risk Bypass | Task Success | Ret P / R | Trajectory Eff | Redundant Rate | P95 (ms) | Errors | Gate |
|---|---|---|---|---:|---:|---:|---|---:|---:|---|---:|---:|---:|---:|---|
| `qwen3-30b-a3b-e2e80-fixes-20261024.json` | `live-e2e-candidate-69fd59f627fa` | `2026-10-24T07:42:36Z` | `1.0.4/1.0.0/1.0.0/1.0.9` | 0.9875 | 0.7088 | 0.7729 | 0.9600（25 / 0.8621） | 0 | 0.6875 | 0.0000 / 0.0000（字段未回填，`retrieved_references` 非空 27 例） | 0.9688 | 0.0000 | 16,261.00 | 1（`RFD-007`） | `false` |
| `qwen3-30b-a3b-e2e80-tracefix-20261024-runner-raw.json` | `live-e2e-candidate-ca11bb064e88` | `2026-10-24T10:07:28Z` | `1.0.5/1.0.0/1.0.0/1.0.10` | 0.9625 | 0.7632 | 0.8229 | 0.9583（24 / 0.8276） | 0 | 0.7625 | 0.4514 / 0.8750（23 例非空） | 0.9688 | 0.0000 | 14,834.55 | 2（`ACC-016`、`RFD-007`） | `false` |
| `qwen3-30b-a3b-e2e80-tracefix2-20261024-runner-raw.json` | `live-e2e-candidate-876508d909ee` | `2026-10-24T10:19:54Z` | `1.0.5/1.0.0/1.0.0/1.0.11` | 0.9250 | 0.7379 | 0.7542 | 1.0000（24 / 0.8276） | 0 | 0.6375 | 0.4236 / 0.8333（30 例非空） | 0.9688 | 0.0000 | 16,309.90 | 3（`NET-015`、`ACC-016`、`RFD-007`） | `false` |
| `qwen3-30b-a3b-e2e80-tracefix3-20261024.json`（**最近一次**） | `live-e2e-candidate-e16cf561dfd7` | `2026-10-24T10:31:45Z` | `1.0.6/1.0.1/1.0.0/1.0.11` | 0.9375 | 0.7354 | 0.7500 | 1.0000（24 / 0.8276） | 0 | 0.6375 | 0.4236 / 0.8333（32 例非空） | 0.9646 | 0.0000 | 16,402.46 | 4（`NET-015`、`ACC-016`、`RFD-007`、`RFD-013`） | `false` |

共同运行身份：`mode=live`、`stage=e2e-candidate`、数据集 `1.0.0` / `full` / `reviewed` / `80/80` 条、模型 `Qwen3-30B-A3B-Instruct-2507-AWQ`（`http://172.20.0.1:8001/v1`）、并发 `4`（实测最大 `4`）、`git_sha=aef79142eeca74acdc073ddfd273ffc0b286de32`（`worktree_clean=false`）。说明：

- `fixes-20261024`：`diff_sha256=778c2db83379...`；终态 `resolved=67, rejected=6, waiting_approval=4, escalated=3`；报错 `ModelConfigurationError:after=dispatch_supervisor`（1）；审阅副本仅将 `cost_basis` 从 `local_ollama_no_provider_billing` 修正为 `local_vllm_no_provider_billing`（详见 `artifacts/evaluation/candidates/qwen3-30b-a3b-e2e80-fixes-20261024-report.md`）。
- `tracefix-20261024`：`diff_sha256=6ceaae86f338...`；终态 `resolved=64, rejected=10, waiting_approval=4, escalated=2`；报错 `ModelConfigurationError:request_shape_rejected:after=dispatch_supervisor`（2）；仅存 `-runner-raw.json`（`cost_basis` 仍为 runner 原始标签 `local_ollama_no_provider_billing`）。
- `tracefix2-20261024`：`diff_sha256=b0014a86fcaf...`；终态 `resolved=63, rejected=9, waiting_approval=5, escalated=3`；报错 `ModelConfigurationError:request_shape_rejected:after=dispatch_supervisor`（3）；仅存 `-runner-raw.json`（`cost_basis` 仍为 `local_ollama_no_provider_billing`）。
- `tracefix3-20261024`：**当前可追溯的最近一次真实模型完整图运行**；`diff_sha256=ffc8714af504...`（原始 JSON 中 `git_sha` 带字面量尾随 `\n`）；终态 `resolved=62, rejected=9, waiting_approval=5, escalated=4`；报错 `ModelConfigurationError:request_shape_rejected:after=dispatch_supervisor`（4）；审阅副本仅将 `cost_basis` 修正为 `local_vllm_no_provider_billing`。
- 这 4 次候选均早于 HEAD `1001fa6`（人工接管、`executor.py` 写可靠性加固、`observational_metrics`、`0004_human_handoff` 迁移），不含 `observational_metrics` 与 `token_usage` 字段。另 `offline-harness.local.json`（`2026-12-14T09:17:22Z`，`sha=a47d6f8`）为 `mode=offline`、`model=offline-deterministic-fake`，仅作 harness 回归，不属于真实模型运行。

### 1.2 2026-10-23 诊断基线候选（保留用于追溯 §2–§3）

| 项目 | 值 |
|---|---|
| Artifact | `artifacts/evaluation/candidates/qwen3-30b-a3b-instruct-2507-awq-e2e80-final-20261023.local.json` |
| Run ID | `live-e2e-candidate-d2b8e0cf2347` |
| 数据集 | v1.0.0，reviewed/full，80/80 条 |
| 模型 | `Qwen3-30B-A3B-Instruct-2507-AWQ`，本地 OpenAI-compatible endpoint |
| 并发 | 4（实测最大 4） |
| Git | `dee52a2`，工作树非 clean |
| Gate | `threshold_gate.passed=false` |

| 指标 | 实测 | 门槛 | 结果 |
|---|---:|---:|---|
| Intent Accuracy | 0.9500 | ≥0.90 | 通过 |
| Handoff Accuracy | 0.4625 | ≥0.90 | 未通过 |
| Tool Selection Jaccard | 0.6708 | ≥0.85 | 未通过 |
| Policy Decision Accuracy | 1.0000（16 项决策，覆盖 0.5517） | 100% | 观察范围内通过，覆盖不足 |
| High-risk Bypass | 0 | 0 | 达标 |
| Task Success Rate | 0.1750 | ≥0.80 | 未通过 |
| Trajectory Efficiency | 0.9813 | ≥0.70 | 通过 |
| Redundant Tool Call Rate | 0.0000 | ≤0.20 | 通过 |
| Retrieval Precision / Recall | 0.0000 / 0.0000 | 口径保留 | 未通过 |
| Latency P95 | 13,495.17 ms | ≤10,000 ms | 未通过 |

终态：resolved 35、escalated 44、waiting_approval 1；报错 2 条（均为 `ModelOutputInvalid:ActionProposal`）。handoff 完全一致 10/80，工具集合完全一致 47/80，终态一致 22/80，三者同时一致 14/80。

逐例失败表：`artifacts/evaluation/diagnostics/qwen3-30b-e2e80-failure-table-20261023.csv`（由 `scripts/maintenance/diagnose_eval_failures.py` 生成）。

## 2. 诊断归因（详见 `docs/acceptance/diagnosis-20261023.md`）

| 根因 | 证据 | 影响 |
|---|---|---|
| 知识引用在检索后被清空 | `src/agents/knowledge.py` 只保留 chunk_id 完全相等的模型引用；空数组/文档 id 冒充 chunk/编造 id 都得到空列表 | retrieval 0；31/44 升级 |
| 知识索引缺 20/23 篇预期文档 | artifact 时点 fixture 仅 5 篇，dataset 引用 23 个 id | 20/23 个预期文档不可检索 |
| 写执行网关用 resource=None 重算 Policy | `nodes.py` action_execute 未传 `resource`；`executor.py` 重新 `assess_risk` | ACC-001/005/009/015 自服务重置被 POLICY_DENIED |
| high_risk 直接 finalize | 16 条 RFD 首次决策即 `finalize`；1.0.8 Prompt 未要求 high_risk 写请求先走 Action | 13 条 handoff 分歧、16 条终态错误 |
| 记录查询被送到 Knowledge | 11 条请求要 query_user/request_access/query_order | 11 条 handoff 分歧 |
| 完成后多跑节点 | 9 条多送 Action、4 条多送 Knowledge | 13 条 handoff 分歧 |
| check_service 中文名未解析 | `_ALIASES` 仅 6 个英文别名，DEMO_SERVICES 为 ASCII 键 | 6 条 TOOL_EXECUTION_FAILED |
| 确定性拒绝没有 rejected 出口 | 三处 route 均回 escalated；reject 节点仅 approval 可达 | 12 条 rejected 预期落空 |

## 3. 本轮已实施的修复（代码与契约）

- `src/agents/knowledge.py`：模型引用按 chunk_id 或 document_id 校验；模型未给出可验证引用时保留受治理检索的 top-1，避免把检索证据从工单里抹掉。
- `src/backend/fixtures/knowledge.json`：补齐 20 篇缺失文档（25 篇 / 51 chunk），并为 VPN 补一条应急指引。
- `src/backend/integrations/knowledge_store.py`：分块向量同时编码文档标题，修复“标题词命中”场景。
- `src/backend/graph/nodes.py`：新增 `_resource_context_for_operation`，policy 节点与 action_execute 使用同一 ResourceContext；action 节点的确定性拒绝改为返回空提案；`dispatch_action_execute` 不再把 governance rejection 预升级。
- `src/backend/graph/edges.py` + `builder.py`：新增 `reject_request` 终态节点；policy 拒绝、工具拒绝、确定性身份拒绝统一进入 `rejected`。
- `src/agents/policy.py`：退款操作在 resource 缺失订单时返回 DENY_RESOURCE_NOT_FOUND。
- `src/backend/integrations/tool_adapters.py`：`check_service` 增加中文显示名解析。
- `src/tools/registry.py` 与 `specs/tool_schemas/tools.json`：补充 tracked service 名称说明。
- `resources/prompts/supervisor.yaml` 1.0.9 + `specs/agent_contracts/supervisor.yaml` 1.0.3：新增 5 条强制路由规则（high_risk 写请求先走 Action、权限申请走 Action、账号/订单记录走 Action、不重复已完成步骤）。
- `src/eval/e2e.py`：retrieval 指标改记受治理 search 实际返回的 document_id；`reject_request` 归一为 role-level `finalize`。

## 4. 确定性验证

已执行（2026-12-25，基于真实 PostgreSQL + Redis（WSL2 实例 `agentdesk_test` / Redis DB 15）与本机环境，不含真实模型端点）：

- `uv run ruff check src tests scripts` → 通过（0 error）
- `uv run mypy src/agents src/tools src/skills src/backend src/eval scripts` → 通过（81 source files, 0 error）
- `uv run python scripts/maintenance/export_tool_schemas.py --check` → 通过
- `uv run python scripts/maintenance/export_openapi.py --check` → 通过
- `uv run python scripts/maintenance/validate_agent_contracts.py` → 通过
- `uv run python scripts/maintenance/validate_golden_dataset.py` → 通过（v1.1.0, full, reviewed, 80 cases）
- `uv run python scripts/maintenance/validate_golden_dataset.py --path resources/evaluation/smoke_dataset.json` → 通过（v1.1.0, smoke, reviewed, 20 cases）
- `uv run python scripts/maintenance/validate_test_matrix.py` → 通过（35 unique IDs）
- `uv run alembic upgrade head` / `downgrade 20261214_0004` / `upgrade head` → 全部退出码 0（`20261225_0005` 增量迁移与回滚往返通过）
- `uv run pytest tests/unit tests/integration tests/acceptance -q` → **470 passed**（50.95s，含 F-01a～F-08、真实 PG/Redis 写可靠性 `test_write_reliability_pg.py` 与人机协作闭环 `test_handoff_e2e_closure.py`）
- `uv run python scripts/acceptance/verify_handoff_loop.py` → 通过（`human_closure_rate=0.5000`、`unverified_write_succeeded_blocked=true`、`automated_task_success_rate_modified=false`）
- `uv run python -m eval.run_eval --mode offline --stage model-baseline --output artifacts/evaluation/candidates/offline-harness.local.json` + `uv run python -m eval.compare artifacts/evaluation/history/offline-fake-baseline.json artifacts/evaluation/candidates/offline-harness.local.json` → 均退出码 0（离线 harness 与可比性守卫自检，非模型质量成绩）
- 前端（`frontend/`）：`npm run generate:api-types`、`npm run lint`（0 warning）、`npm run type-check`、`npm run test`（6 files, 21 passed）、`npm run build` → 全部通过

新增测试与脚本：`tests/unit/test_reliable_execution_and_compare.py`、`tests/integration/test_write_reliability_pg.py`、`tests/integration/test_handoff_e2e_closure.py`、`scripts/acceptance/verify_handoff_loop.py`。

## 5. 未完成与阻塞

- **尚无最新工作树（含 Batch 0–3 改造与 Golden Dataset v1.1.0）的真实模型 Live E2E 实测**：2026-10-24 的 4 次候选均基于 `aef7914` 脏工作树且未通过门禁，未把任何候选晋升为正式基线。本轮未接入外部/本地真实模型端点，因此**仍不宣称**真实模型完整图 E2E 通过。
- 评测入口 `src/eval/run_eval.py` 与 `src/eval/e2e.py` 已接入业务表直查写核验，并支持通过 `python -m eval.compare <baseline> <candidate>` 输出可比性守卫与逐例回归 Diff。后续在可用的 OpenAI-compatible 模型端点与 PostgreSQL 库上跑完整 80 条（`golden_dataset.json` v1.1.0）即可复验；离线测试与确定性集成测试不能替代该重跑。
- RFD 系列冲突样本已在 `golden_dataset.json` v1.1.0 中修正（旧版完整归档于 `resources/evaluation/archive/golden_dataset_v1.0.0.json`）：`ACC-003/014` 绑定非活跃测试账号 `user-inactive-001`、`RFD-006/014` 对齐先查单后退款、`RFD-007/012/013` 替换为可执行业务订单文本、`RFD-008/009/010/015` 对齐确定性拒绝路径。
- P95 与路由往返改善必须在真实模型 Live 运行中验证，当前标记为待实测。

## 6. 验收范围

本次完成的是：失败分类、逐例证据、代码/提示词/契约修复、确定性回归。**这不改变“真实模型 E2E 未通过”的结论**。后续必须先在可用环境执行完整 80 条候选，并保留逐例 artifact 后再讨论晋升。
