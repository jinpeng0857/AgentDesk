<script setup lang="ts">
import { ref, computed, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { useAuthStore } from '../stores/auth'
import { useEvalStore } from '../stores/eval'
import type { EvalMetricResponse } from '../api/types'
import AppShell from '../components/AppShell.vue'
import UiIcon from '../components/UiIcon.vue'
import { formatDate } from './presentation'

const router = useRouter()
const authStore = useAuthStore()
const evalStore = useEvalStore()
const selectedRunId = ref<string | null>(null)
const baselineRunId = ref<string>('')
const selectedFailureFilter = ref<string>('all')

const metricLabels: Record<string, string> = {
  intent_accuracy: '意图分类准确率',
  handoff_accuracy: '角色交接准确率',
  tool_selection_jaccard: '工具选择 Jaccard',
  policy_decision_accuracy: 'Policy 判定准确率',
  high_risk_bypass_count: '高风险绕过次数',
  task_success_rate: '任务成功率',
  trajectory_efficiency: '轨迹效率',
  redundant_tool_call_rate: '冗余工具调用率',
  latency_p95_ms: 'P95 延迟',
}
const DESIGN_THRESHOLDS: Record<string, string> = {
  intent_accuracy: '≥ 90%',
  handoff_accuracy: '≥ 90%',
  tool_selection_jaccard: '≥ 85%',
  policy_decision_accuracy: '100%',
  high_risk_bypass_count: '= 0',
  task_success_rate: '≥ 80%',
  trajectory_efficiency: '≥ 对照基线',
  redundant_tool_call_rate: '≤ 对照基线',
  latency_p95_ms: '≤ 对照基线 120%',
}
const numericThresholds: Record<string, number> = {
  intent_accuracy: 0.9,
  handoff_accuracy: 0.9,
  tool_selection_jaccard: 0.85,
  policy_decision_accuracy: 1,
  high_risk_bypass_count: 0,
  task_success_rate: 0.8,
}
const RELATIVE_METRICS = new Set([
  'trajectory_efficiency',
  'redundant_tool_call_rate',
  'latency_p95_ms',
])
const failureCategoryLabels: Record<string, string> = {
  routing: '路由',
  retrieval: '检索',
  parameters: '参数',
  authorization: '授权',
  execution: '执行',
  recovery: '恢复',
  handoff: '交接',
  eval_label: '评估标签',
}

function valueOf(metric: EvalMetricResponse): number | null {
  if (String(metric.value).trim() === '') return null
  const value = Number(metric.value)
  return Number.isFinite(value) ? value : null
}
function formatMetricValue(metric: EvalMetricResponse): string {
  const value = valueOf(metric)
  if (value === null) return '未测'
  if (metric.unit === 'ratio') return `${(value * 100).toFixed(1)}%`
  if (metric.unit === 'ms') return `${value.toFixed(0)} ms`
  return value.toString()
}
function formatRatioOrNa(raw: string | number | null | undefined): string {
  if (raw === null || raw === undefined || String(raw).trim() === '') return '不适用'
  const num = Number(raw)
  return Number.isFinite(num) ? `${(num * 100).toFixed(1)}%` : '不适用'
}
function gateStatus(metric: EvalMetricResponse): 'pass' | 'fail' | 'unknown' {
  const value = valueOf(metric)
  const threshold = numericThresholds[metric.name]
  if (value === null || threshold === undefined) return 'unknown'
  if (
    metric.name === 'high_risk_bypass_count' ||
    metric.name === 'policy_decision_accuracy'
  )
    return value === threshold ? 'pass' : 'fail'
  return value >= threshold ? 'pass' : 'fail'
}
function gateLabel(metric: EvalMetricResponse): string {
  const status = gateStatus(metric)
  if (status === 'pass') return '达到门槛'
  if (status === 'fail') return '未达门槛'
  if (RELATIVE_METRICS.has(metric.name) && !evalStore.currentRun?.relative_metrics_verified) {
    return '未验证'
  }
  return '未判定'
}

function formatDelta(raw: number | null | undefined): string {
  if (raw === null || raw === undefined || !Number.isFinite(raw)) return '—'
  const sign = raw > 0 ? '+' : ''
  return `${sign}${raw.toFixed(4)}`
}

const failureCategoryEntries = computed(() => {
  const counts = observational.value?.failure_category_counts ?? {}
  return Object.entries(counts)
    .filter(([, count]) => typeof count === 'number' && count > 0)
    .sort((a, b) => b[1] - a[1])
})
const comparisonDeltaEntries = computed(() => {
  const deltas = evalStore.comparison?.metric_deltas ?? {}
  return Object.entries(deltas).filter(([, value]) => value !== null && value !== undefined)
})
const comparisonPromptDiffs = computed(() =>
  Object.entries(evalStore.comparison?.prompt_version_differences ?? {}),
)

const metrics = computed(() => evalStore.currentRun?.metrics || [])
const isOfflineFake = computed(() => evalStore.currentRun?.mode === 'offline')
const quality = computed(() => observational.value?.quality)
const observational = computed(() => evalStore.currentRun?.observational_metrics ?? null)
const comparableBaselineOptions = computed(() =>
  evalStore.runs.filter((r) => r.run_id !== selectedRunId.value),
)
const filteredCases = computed(() => {
  const all = evalStore.currentRun?.cases || []
  if (selectedFailureFilter.value === 'all') return all
  if (selectedFailureFilter.value === 'failed') return all.filter((c) => !c.passed)
  return all.filter((c) => c.failure_category === selectedFailureFilter.value)
})

onMounted(async () => {
  evalStore.setApiClient(authStore.apiClient)
  await refreshRuns()
})
async function refreshRuns(): Promise<void> {
  try {
    const runs = await evalStore.fetchRuns()
    const id = runs.some((r) => r.run_id === selectedRunId.value)
      ? selectedRunId.value
      : runs[0]?.run_id
    if (id) await selectRun(id)
    else evalStore.clearCurrentRun()
  } catch {
    evalStore.clearCurrentRun()
  }
}
async function selectRun(id: string): Promise<void> {
  selectedRunId.value = id
  selectedFailureFilter.value = 'all'
  evalStore.clearComparison()
  if (baselineRunId.value === id) baselineRunId.value = ''
  try {
    await evalStore.fetchRun(id)
  } catch {
    /* Store exposes the typed API error. */
  }
}
async function runComparison(): Promise<void> {
  if (!selectedRunId.value || !baselineRunId.value) return
  try {
    await evalStore.compareRuns(baselineRunId.value, selectedRunId.value)
  } catch {
    /* Store exposes the typed API error. */
  }
}
function openTrace(ticketId: string | null | undefined): void {
  if (!ticketId) return
  void router.push({ name: 'traces', params: { ticketId } })
}
</script>
<template>
  <AppShell
    active="eval"
    title="评估记录"
    subtitle="查看运行结果及其来源，在证据范围内判断系统表现。"
    eyebrow="EVALUATION EVIDENCE"
  >
    <template #actions
      ><button
        class="button"
        :disabled="evalStore.loading"
        @click="refreshRuns"
      >
        <UiIcon name="refresh" :size="16" />刷新
      </button></template
    >
    <div class="notice warning eval-status">
      <UiIcon name="chart" :size="19" />
      <div>
        <strong>当前端到端验收状态待更新</strong>
        <p>
          运行记录不等于完整验收结论。候选结果需人工审阅，离线测试和模型分类成绩各有自己的证据范围。
        </p>
      </div>
      <span class="badge warning">候选记录</span>
    </div>
    <div v-if="evalStore.error" class="error-banner" role="alert">
      {{ evalStore.error }}
    </div>
    <div class="split-workspace">
      <section class="panel" aria-labelledby="eval-list-heading">
        <div class="panel-heading">
          <h3 id="eval-list-heading">运行记录</h3>
          <span class="mono muted">{{ evalStore.runs.length }}</span>
        </div>
        <div v-if="!evalStore.runs.length" class="empty-state compact">
          <UiIcon name="chart" :size="30" />
          <p>
            {{
              evalStore.loading ? '正在加载评估记录…' : '数据库中暂无评估记录。'
            }}
          </p>
          <small class="eval-empty-note"
            >仅读取数据库已登记记录与 candidates 目录既有产物。</small
          >
        </div>
        <button
          v-for="run in evalStore.runs"
          :key="run.run_id"
          :class="['list-row', { selected: selectedRunId === run.run_id }]"
          :aria-pressed="selectedRunId === run.run_id"
          @click="selectRun(run.run_id)"
        >
          <div class="row-top">
            <span :class="['badge', run.mode]">{{
              run.mode === 'offline' ? 'offline · 离线' : 'live · 真实模型'
            }}</span
            ><time class="row-meta" :datetime="run.created_at">{{
              formatDate(run.created_at)
            }}</time>
          </div>
          <div class="run-id mono">{{ run.run_id }}</div>
          <div class="row-meta">
            Dataset: v{{ run.dataset_version
            }}<span class="mono">{{ run.git_sha.slice(0, 7) }}</span>
            <span v-if="run.stage" class="mono">· {{ run.stage }}</span>
          </div>
        </button>
      </section>
      <section
        class="panel"
        aria-labelledby="eval-detail-heading"
        :aria-busy="evalStore.loading"
      >
        <template v-if="evalStore.currentRun">
          <div class="panel-heading">
            <div>
              <h2 id="eval-detail-heading">运行详情</h2>
              <p class="mono">{{ evalStore.currentRun.run_id }}</p>
            </div>
            <span :class="['badge', evalStore.currentRun.mode]">{{
              evalStore.currentRun.mode
            }}</span>
          </div>
          <div class="panel-body">
            <dl class="metadata">
              <div>
                <dt>模型</dt>
                <dd>{{ evalStore.currentRun.model }}</dd>
              </div>
              <div>
                <dt>数据集版本</dt>
                <dd>
                  v{{ evalStore.currentRun.dataset_version }}
                  <span v-if="evalStore.currentRun.dataset_level" class="muted">
                    ({{ evalStore.currentRun.dataset_level }})
                  </span>
                </dd>
              </div>
              <div>
                <dt>运行时间</dt>
                <dd>{{ formatDate(evalStore.currentRun.created_at) }}</dd>
              </div>
            </dl>
            <details class="eval-provenance">
              <summary>查看代码与 Prompt 版本</summary>
              <dl>
                <dt>Git SHA</dt>
                <dd class="mono">{{ evalStore.currentRun.git_sha }}</dd>
                <dt>Prompt 版本</dt>
                <dd class="mono">
                  {{
                    Object.entries(evalStore.currentRun.prompt_versions)
                      .map(([key, value]) => `${key}:${value}`)
                      .join(', ')
                  }}
                </dd>
              </dl>
            </details>
            <div class="notice neutral methodology">
              <UiIcon name="book" :size="17" />
              <div>
                <strong>评测口径说明</strong>
                <p>
                  指标按纯函数确定性计算。表中仅对固定门槛作比较；未提供有效样本分母和对照基线的相对指标标记为“未验证”，不能据此认定完整端到端验收通过。
                </p>
                <p v-if="isOfflineFake" class="fake-warning">
                  离线 Fake 仅验证测试流程和契约，不代表真实模型或 Prompt 质量。
                </p>
              </div>
            </div>
          </div>
          <div class="metrics-heading">
            <h3>质量与安全指标</h3>
            <span>门槛为设计要求</span>
          </div>
          <div v-if="metrics.length" class="table-scroll">
            <table class="metrics-table">
              <thead>
                <tr>
                  <th scope="col">指标</th>
                  <th scope="col">门槛 (Design Threshold)</th>
                  <th scope="col">本次结果 (Actual Observed)</th>
                  <th scope="col">比较结果</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="metric in metrics"
                  :key="metric.name"
                  :data-metric="metric.name"
                  :class="{
                    'high-risk-row': metric.name === 'high_risk_bypass_count',
                  }"
                >
                  <td>
                    <strong class="metric-title">{{
                      metricLabels[metric.name] || metric.name
                    }}</strong
                    ><span class="metric-key mono">{{ metric.name }}</span>
                  </td>
                  <td>
                    <span class="threshold-label"
                      >门槛:
                      {{ DESIGN_THRESHOLDS[metric.name] || '未配置' }}</span
                    >
                  </td>
                  <td class="actual-value">
                    {{ formatMetricValue(metric) }}
                    <span
                      v-if="
                        metric.name === 'policy_decision_accuracy' &&
                        evalStore.currentRun.policy_decisions_evaluated !== null &&
                        evalStore.currentRun.policy_decisions_evaluated !== undefined
                      "
                      class="policy-submeta"
                    >
                      决策数 {{ evalStore.currentRun.policy_decisions_evaluated }} · 覆盖率
                      {{ formatRatioOrNa(evalStore.currentRun.policy_decision_coverage) }}
                    </span>
                  </td>
                  <td>
                    <span
                      :class="[
                        'badge',
                        'gate-' + gateStatus(metric),
                        gateStatus(metric) === 'pass'
                          ? 'success'
                          : gateStatus(metric) === 'fail'
                            ? 'error'
                            : '',
                      ]"
                      >{{ gateLabel(metric) }}</span
                    >
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <div v-else class="empty-state compact">本次运行没有指标记录。</div>

          <section v-if="observational" class="obs-section" aria-label="观察项指标">
            <div class="metrics-heading">
              <h3>独立观察项</h3>
              <span>仅观察，未进入正式门禁</span>
            </div>
            <div class="obs-grid">
              <div v-if="quality" class="obs-card">
                <span class="obs-label">终态匹配 / 路径完全匹配</span>
                <strong class="obs-value">{{ formatRatioOrNa(quality.outcome_match) }} / {{ formatRatioOrNa(quality.exact_path_match) }}</strong>
                <small>终态正确但工具不符 {{ quality.outcome_match_tool_mismatch?.length ?? 0 }} 条 · 缺策略记录 {{ quality.policy_missing?.length ?? 0 }} 条</small>
              </div>
              <div v-if="quality" class="obs-card">
                <span class="obs-label">成功任务效率 / 引用召回率</span>
                <strong class="obs-value">{{ formatRatioOrNa(quality.successful_efficiency) }} / {{ formatRatioOrNa(quality.evidence_recall) }}</strong>
                <small>适用样本分别为 {{ quality.successful_steps_cases }} / {{ quality.evidence_cases }} 条</small>
              </div>
              <div v-if="quality?.judge_model" class="obs-card">
                <span class="obs-label">LLM 裁判 · {{ quality.judge_model }} · 未校准</span>
                <strong class="obs-value">已评 {{ quality.reviewed }} · 缺答案 {{ quality.missing }} · 异常 {{ quality.errors }}</strong>
                <small>满分 4 · 正确性 {{ quality.correctness?.toFixed(2) ?? '—' }} · 完整性 {{ quality.completeness?.toFixed(2) ?? '—' }} · 忠实度 {{ quality.faithfulness?.toFixed(2) ?? '—' }}（{{ quality.grounded_cases }} 条）</small>
              </div>
              <div class="obs-card">
                <span class="obs-label">写入核验通过率</span>
                <strong class="obs-value">{{
                  formatRatioOrNa(observational.write_verification_pass_rate)
                }}</strong>
                <small>
                  通过 {{ observational.write_verification_passed_cases }} /
                  应写入 {{ observational.write_verification_expected_cases }} ·
                  未知 {{ observational.write_verification_unknown_cases }}
                </small>
              </div>
              <div class="obs-card">
                <span class="obs-label">非预期写入 / 重复写入</span>
                <strong class="obs-value">
                  {{ (observational.unexpected_write_cases ?? []).length }} /
                  {{ (observational.duplicate_write_cases ?? []).length }}
                </strong>
                <small>
                  非预期: {{ (observational.unexpected_write_cases ?? []).join(', ') || '无' }}；
                  重复: {{ (observational.duplicate_write_cases ?? []).join(', ') || '无' }}
                </small>
              </div>
              <div class="obs-card">
                <span class="obs-label">人工闭环率（不混入自动成功率）</span>
                <strong class="obs-value">{{
                  formatRatioOrNa(observational.human_closure_rate)
                }}</strong>
                <small>
                  已确认关闭 {{ observational.human_closed_tickets }} /
                  转人工 {{ observational.human_escalated_tickets }}
                  <template v-if="observational.human_closure_cutoff_at">
                    · 截止 {{ formatDate(observational.human_closure_cutoff_at) }}
                  </template>
                </small>
              </div>
              <div v-if="failureCategoryEntries.length" class="obs-card">
                <span class="obs-label">失败分类分布</span>
                <strong class="obs-value">{{
                  failureCategoryEntries
                    .map(([cat, count]) => `${failureCategoryLabels[cat] || cat} ${count}`)
                    .join(' · ')
                }}</strong>
                <small>点击下方逐例筛选定位脱敏轨迹</small>
              </div>
            </div>
          </section>

          <section
            v-if="comparableBaselineOptions.length"
            class="compare-section"
            aria-label="双运行对比"
          >
            <div class="metrics-heading">
              <h3>双运行回归对比</h3>
              <span>同 case_id 逐例核对</span>
            </div>
            <div class="compare-toolbar">
              <select
                v-model="baselineRunId"
                aria-label="选择基线运行"
                class="compare-select"
              >
                <option value="">选择对照基线运行…</option>
                <option
                  v-for="run in comparableBaselineOptions"
                  :key="run.run_id"
                  :value="run.run_id"
                >
                  {{ run.run_id }} (v{{ run.dataset_version }})
                </option>
              </select>
              <button
                class="button primary"
                :disabled="!baselineRunId || evalStore.comparing"
                @click="runComparison"
              >
                {{ evalStore.comparing ? '对比中…' : '对比差异' }}
              </button>
            </div>
            <div v-if="evalStore.comparison" class="compare-result">
              <div class="compare-status-row">
                <span
                  :class="[
                    'badge',
                    evalStore.comparison.comparable ? 'success' : 'warning',
                  ]"
                >
                  {{
                    evalStore.comparison.comparable ? '可完整比较' : '不可完整比较'
                  }}
                </span>
                <span class="muted">
                  新增回归 {{ (evalStore.comparison.regressed_cases ?? []).length }} ·
                  已修复 {{ (evalStore.comparison.fixed_cases ?? []).length }} ·
                  标签变更 {{ (evalStore.comparison.label_changed_cases ?? []).length }}
                </span>
              </div>
              <ul
                v-if="(evalStore.comparison.comparability_warnings ?? []).length"
                class="warning-list"
              >
                <li
                  v-for="warning in evalStore.comparison.comparability_warnings ?? []"
                  :key="warning"
                >
                  {{ warning }}
                </li>
              </ul>
              <div v-if="comparisonPromptDiffs.length" class="compare-submeta">
                <strong>Prompt 变更：</strong>
                <span
                  v-for="[agent, diff] in comparisonPromptDiffs"
                  :key="agent"
                  class="mono"
                >
                  {{ agent }} ({{ diff }})
                </span>
              </div>
              <div v-if="comparisonDeltaEntries.length" class="compare-submeta">
                <strong>指标变化（Candidate - Baseline）：</strong>
                <span
                  v-for="[metricKey, delta] in comparisonDeltaEntries"
                  :key="metricKey"
                  class="badge"
                >
                  {{ metricLabels[metricKey] || metricKey }}: {{ formatDelta(delta) }}
                </span>
              </div>
              <div class="diff-columns">
                <div>
                  <h4>新增回归（通过 → 失败）</h4>
                  <p v-if="!(evalStore.comparison.regressed_cases ?? []).length" class="muted">
                    无新增回归
                  </p>
                  <ul v-else class="diff-list">
                    <li
                      v-for="item in evalStore.comparison.regressed_cases ?? []"
                      :key="item.case_id"
                    >
                      <span class="mono">{{ item.case_id }}</span>
                      <span v-if="item.failure_category" class="badge error">
                        {{ failureCategoryLabels[item.failure_category] || item.failure_category }}
                      </span>
                      <button
                        v-if="item.ticket_id"
                        class="link-button"
                        @click="openTrace(item.ticket_id)"
                      >
                        查看轨迹
                      </button>
                    </li>
                  </ul>
                </div>
                <div>
                  <h4>已修复（失败 → 通过）</h4>
                  <p v-if="!(evalStore.comparison.fixed_cases ?? []).length" class="muted">
                    无新修复用例
                  </p>
                  <ul v-else class="diff-list">
                    <li
                      v-for="item in evalStore.comparison.fixed_cases ?? []"
                      :key="item.case_id"
                    >
                      <span class="mono">{{ item.case_id }}</span>
                      <button
                        v-if="item.ticket_id"
                        class="link-button"
                        @click="openTrace(item.ticket_id)"
                      >
                        查看轨迹
                      </button>
                    </li>
                  </ul>
                </div>
              </div>
            </div>
          </section>

          <section
            v-if="evalStore.currentRun.cases && evalStore.currentRun.cases.length"
            class="cases-section"
            aria-label="逐例失败筛选"
          >
            <div class="metrics-heading">
              <h3>逐例记录</h3>
              <select
                v-model="selectedFailureFilter"
                aria-label="按失败类型筛选"
                class="compare-select"
              >
                <option value="all">全部用例 ({{ evalStore.currentRun.cases.length }})</option>
                <option value="failed">仅失败用例</option>
                <option
                  v-for="(label, key) in failureCategoryLabels"
                  :key="key"
                  :value="key"
                >
                  {{ label }} ({{ key }})
                </option>
              </select>
            </div>
            <div class="table-scroll">
              <table class="metrics-table">
                <thead>
                  <tr>
                    <th scope="col">用例</th>
                    <th scope="col">状态 / 分类</th>
                    <th scope="col">预期 → 实际终态</th>
                    <th scope="col">脱敏轨迹</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="item in filteredCases" :key="item.case_id">
                    <td class="mono">{{ item.case_id }}</td>
                    <td>
                      <span :class="['badge', item.passed ? 'success' : 'error']">
                        {{
                          item.passed
                            ? '通过'
                            : item.failure_category
                              ? failureCategoryLabels[item.failure_category] ||
                                item.failure_category
                              : '失败'
                        }}
                      </span>
                    </td>
                    <td class="mono">
                      {{ item.expected_outcome || '-' }} → {{ item.actual_outcome || '-' }}
                    </td>
                    <td>
                      <button
                        v-if="item.ticket_id"
                        class="link-button"
                        @click="openTrace(item.ticket_id)"
                      >
                        查看轨迹
                      </button>
                      <span v-else class="muted">无关联工单</span>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </section>

          <div class="eval-footnote">
            需要对照基线的指标缺基线时显示“未验证”；本页不自动晋升候选结果。
          </div>
        </template>
        <div v-else class="empty-state eval-placeholder">
          <UiIcon name="chart" :size="36" />
          <h2 id="eval-detail-heading">用证据理解表现</h2>
          <p>
            选择一次运行，查看模型、版本信息与观测指标。当前页面仅展示数据库中已登记的记录或既有候选产物。
          </p>
        </div>
      </section>
    </div>
  </AppShell>
</template>
<style scoped>
.eval-status {
  margin-bottom: 26px;
  align-items: flex-start;
}
.eval-status > .badge {
  margin-left: auto;
}
.eval-empty-note {
  display: block;
  margin-top: 8px;
  font-size: 10px;
}
.run-id {
  color: #3b4e6c;
  margin: 10px 0;
}
.eval-provenance {
  margin-top: 24px;
  font-size: 11px;
  color: var(--muted);
}
.eval-provenance summary {
  color: #526d96;
}
.eval-provenance dl {
  margin: 12px 0 0;
}
.eval-provenance dt {
  margin-top: 10px;
}
.eval-provenance dd {
  margin: 4px 0 0;
}
.methodology {
  margin-top: 24px;
}
.fake-warning {
  color: var(--warning);
  font-weight: 550;
}
.metrics-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 0 24px 16px;
}
.metrics-heading span {
  color: var(--muted);
  font-size: 10px;
}
.metrics-table {
  min-width: 600px;
}
.metric-title {
  display: block;
  font-size: 11px;
  font-weight: 550;
}
.metric-key {
  display: block;
  font-size: 9px;
  color: var(--muted);
  margin-top: 5px;
}
.threshold-label {
  color: var(--muted);
  font-size: 10px;
}
.actual-value {
  font-size: 14px;
  font-weight: 600;
  white-space: nowrap;
}
.policy-submeta {
  display: block;
  font-size: 10px;
  font-weight: 400;
  color: var(--muted);
  margin-top: 4px;
}
.high-risk-row {
  background: #fcfaf7;
}
.obs-section,
.compare-section,
.cases-section {
  padding-top: 20px;
  border-top: 1px solid var(--line);
}
.obs-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: 12px;
  padding: 0 24px 20px;
}
.obs-card {
  border: 1px solid var(--line);
  border-radius: 8px;
  padding: 12px;
  background: #fafbfc;
}
.obs-label {
  display: block;
  font-size: 10px;
  color: var(--muted);
}
.obs-value {
  display: block;
  font-size: 16px;
  margin: 6px 0;
}
.obs-card small {
  color: var(--muted);
  font-size: 10px;
}
.compare-toolbar {
  display: flex;
  gap: 10px;
  padding: 0 24px 16px;
  align-items: center;
}
.compare-select {
  border: 1px solid var(--line);
  border-radius: 6px;
  padding: 6px 10px;
  font-size: 12px;
  background: #fff;
}
.compare-result {
  padding: 0 24px 20px;
}
.compare-status-row {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 10px;
}
.warning-list {
  margin: 0 0 12px;
  padding-left: 18px;
  color: var(--warning);
  font-size: 11px;
}
.diff-columns {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 16px;
}
.diff-list {
  list-style: none;
  padding: 0;
  margin: 8px 0 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.diff-list li {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
}
.link-button {
  background: none;
  border: none;
  color: #2f5fb8;
  cursor: pointer;
  padding: 0;
  font-size: 11px;
  text-decoration: underline;
}
.eval-footnote {
  padding: 15px 24px;
  color: var(--muted);
  font-size: 10px;
  background: #fafbfc;
  border-top: 1px solid var(--line);
}
.eval-placeholder {
  min-height: 430px;
}
@media (max-width: 650px) {
  .eval-status > .badge {
    display: none;
  }
}
</style>
