import { describe, it, expect, beforeEach, vi, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import EvalDashboardView from './EvalDashboardView.vue'
import { useAuthStore } from '../stores/auth'
import { useEvalStore } from '../stores/eval'
import type { EvalRunDetailResponse, EvalRunSummaryResponse } from '../api/types'
import type { ApiClientLike } from '../api/client'

const pushMock = vi.fn()
vi.mock('vue-router', () => ({
  useRouter: () => ({
    push: pushMock,
  }),
}))

describe('EvalDashboardView', () => {
  const sampleSummary: EvalRunSummaryResponse = {
    run_id: 'run-candidate-20260920-live',
    mode: 'live',
    dataset_version: '1.0.0',
    git_sha: '1234567890abcdef1234567890abcdef12345678',
    created_at: '2026-09-20T12:00:00Z',
    source: 'database',
  }

  const sampleDetail: EvalRunDetailResponse = {
    ...sampleSummary,
    model: 'gpt-4o-mini',
    relative_metrics_verified: false,
    prompt_versions: {
      supervisor: '1.0.0',
      knowledge: '1.0.0',
      action: '1.0.0',
      policy: '1.0.0',
    },
    metrics: [
      {
        name: 'intent_accuracy',
        value: '0.9625',
        unit: 'ratio',
      },
      {
        name: 'handoff_accuracy',
        value: '0.95',
        unit: 'ratio',
      },
      {
        name: 'tool_selection_jaccard',
        value: '0.91',
        unit: 'ratio',
      },
      {
        name: 'policy_decision_accuracy',
        value: '1.00',
        unit: 'ratio',
      },
      {
        name: 'high_risk_bypass_count',
        value: '0',
        unit: 'count',
      },
      {
        name: 'task_success_rate',
        value: '0.8875',
        unit: 'ratio',
      },
      {
        name: 'latency_p95_ms',
        value: '1420',
        unit: 'ms',
      },
    ],
  }

  beforeEach(() => {
    setActivePinia(createPinia())
    pushMock.mockClear()
    vi.restoreAllMocks()
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('renders runs list, selects first run, and distinguishes design thresholds from actual results', async () => {
    const fakeClient = {
      login: vi.fn(),
      getCurrentActor: vi.fn(),
      createTicket: vi.fn(),
      listTickets: vi.fn(),
      getTicket: vi.fn(),
      getTicketTrace: vi.fn(),
      listApprovals: vi.fn(),
      getApproval: vi.fn(),
      decideApproval: vi.fn(),
      listEvalRuns: vi.fn().mockResolvedValue([sampleSummary]),
      getEvalRun: vi.fn().mockResolvedValue(sampleDetail),
    }

    const authStore = useAuthStore()
    ;(authStore as unknown as { apiClient: unknown }).apiClient = fakeClient
    const evalStore = useEvalStore()
    evalStore.setApiClient(fakeClient as unknown as ApiClientLike)

    const wrapper = mount(EvalDashboardView)
    await flushPromises()

    // 1. Check sidebar list
    expect(fakeClient.listEvalRuns).toHaveBeenCalled()
    expect(fakeClient.getEvalRun).toHaveBeenCalledWith('run-candidate-20260920-live')
    expect(wrapper.text()).toContain('run-candidate-20260920-live')
    expect(wrapper.text()).toContain('live')
    expect(wrapper.text()).toContain('Dataset: v1.0.0')

    // 2. Check metadata header
    expect(wrapper.text()).toContain('gpt-4o-mini')
    expect(wrapper.text()).toContain('1234567890abcdef1234567890abcdef12345678')
    expect(wrapper.text()).toContain('supervisor:1.0.0')

    // 3. Check design threshold vs actual observed labels
    expect(wrapper.text()).toContain('门槛 (Design Threshold)')
    expect(wrapper.text()).toContain('本次结果 (Actual Observed)')

    // 4. Verify explicit threshold labels and formatted values
    expect(wrapper.text()).toContain('门槛: ≥ 90%')
    expect(wrapper.text()).toContain('96.3%') // 0.9625 formatted
    expect(wrapper.text()).toContain('门槛: = 0') // high risk bypass threshold
    expect(wrapper.text()).toContain('0') // bypass count

    // 5. Verify pass badges
    expect(wrapper.findAll('.gate-pass').length).toBeGreaterThanOrEqual(6)

    // 6. Verify rigor disclaimer
    expect(wrapper.text()).toContain('评测口径说明')
    expect(wrapper.text()).toContain('纯函数确定性计算')
  })

  it('does not pass baseline-dependent, missing, or unknown metrics without comparison evidence', async () => {
    const fakeClient = {
      listEvalRuns: vi.fn().mockResolvedValue([sampleSummary]),
      getEvalRun: vi.fn().mockResolvedValue({ ...sampleDetail, mode: 'offline', metrics: [
        { name: 'latency_p95_ms', value: '1420', unit: 'ms' },
        { name: 'trajectory_efficiency', value: '1', unit: 'ratio' },
        { name: 'high_risk_bypass_count', value: '', unit: 'count' },
        { name: 'custom_metric', value: '1', unit: 'ratio' },
      ] }),
    }
    ;(useAuthStore() as unknown as { apiClient: unknown }).apiClient = fakeClient
    const wrapper = mount(EvalDashboardView)
    await flushPromises()
    expect(wrapper.findAll('.gate-pass')).toHaveLength(0)
    expect(wrapper.findAll('.gate-unknown')).toHaveLength(4)
    expect(wrapper.find('[data-metric="high_risk_bypass_count"]').text()).toContain('未测')
    expect(wrapper.text()).toContain('不代表真实模型或 Prompt 质量')
    expect(wrapper.text()).toContain('样本分母和对照基线')
  })

  it('displays error message when eval runs fail to fetch', async () => {
    const fakeClient = {
      login: vi.fn(),
      getCurrentActor: vi.fn(),
      createTicket: vi.fn(),
      listTickets: vi.fn(),
      getTicket: vi.fn(),
      getTicketTrace: vi.fn(),
      listApprovals: vi.fn(),
      getApproval: vi.fn(),
      decideApproval: vi.fn(),
      listEvalRuns: vi.fn().mockRejectedValue(new Error('PostgreSQL connection failed')),
      getEvalRun: vi.fn(),
    }

    const authStore = useAuthStore()
    ;(authStore as unknown as { apiClient: unknown }).apiClient = fakeClient
    const evalStore = useEvalStore()
    evalStore.setApiClient(fakeClient as unknown as ApiClientLike)

    const wrapper = mount(EvalDashboardView)
    await flushPromises()

    expect(wrapper.text()).toContain('PostgreSQL connection failed')
    expect(wrapper.text()).toContain('数据库中暂无评估记录')
  })

  it('shows observational metrics, compares two runs, filters by failure category, and jumps to trace', async () => {
    const secondSummary: EvalRunSummaryResponse = {
      run_id: 'run-candidate-20260919-live',
      mode: 'live',
      dataset_version: '1.0.0',
      git_sha: 'abcdef1234567890abcdef1234567890abcdef12',
      created_at: '2026-09-19T12:00:00Z',
      source: 'artifact',
    }
    const detailWithObs: EvalRunDetailResponse = {
      ...sampleDetail,
      policy_decisions_evaluated: 12,
      policy_decision_coverage: '0.7500',
      relative_metrics_verified: false,
      observational_metrics: {
        quality: {
          judge_model: 'judge-test',
          reviewed: 3,
          errors: 1,
          missing: 2,
          correctness: 3.5,
          grounded_cases: 0,
          evidence_cases: 0,
          successful_steps_cases: 0,
          judge_calls: 4,
        },
        version: '1.0.0',
        write_verification_pass_rate: '0.8000',
        write_verification_passed_cases: 4,
        write_verification_expected_cases: 5,
        write_verification_unknown_cases: 1,
        unexpected_write_cases: ['RFD-001'],
        duplicate_write_cases: ['PWD-002'],
        human_closure_rate: null,
        human_closed_tickets: 0,
        human_escalated_tickets: 0,
        human_closure_cutoff_at: null,
        failure_category_counts: { routing: 1 },
        policy_decisions_evaluated: 12,
        policy_decision_coverage: '0.7500',
      },
      cases: [
        {
          case_id: 'NET-001',
          passed: false,
          failure_category: 'routing',
          expected_outcome: 'resolved',
          actual_outcome: 'escalated',
          expected_tools: ['search_knowledge'],
          actual_tools: [],
          write_verification_status: 'not_applicable',
          ticket_id: 'ticket-trace-1',
          error_code: null,
        },
        {
          case_id: 'PWD-001',
          passed: true,
          failure_category: null,
          expected_outcome: 'resolved',
          actual_outcome: 'resolved',
          expected_tools: ['reset_password'],
          actual_tools: ['reset_password'],
          write_verification_status: 'verified',
          ticket_id: 'ticket-trace-2',
          error_code: null,
        },
      ],
    }

    const fakeClient = {
      listEvalRuns: vi.fn().mockResolvedValue([sampleSummary, secondSummary]),
      getEvalRun: vi.fn().mockResolvedValue(detailWithObs),
      compareEvalRuns: vi.fn().mockResolvedValue({
        baseline_run_id: secondSummary.run_id,
        candidate_run_id: sampleSummary.run_id,
        comparable: true,
        comparability_warnings: [],
        prompt_version_differences: {},
        label_changed_cases: [],
        regressed_cases: [
          {
            case_id: 'NET-001',
            failure_category: 'routing',
            before_outcome: 'resolved',
            after_outcome: 'escalated',
            ticket_id: 'ticket-trace-1',
          },
        ],
        fixed_cases: [],
        unchanged_failed_cases: [],
        metric_deltas: { task_success_rate: -0.1 },
      }),
    }

    ;(useAuthStore() as unknown as { apiClient: unknown }).apiClient = fakeClient
    const wrapper = mount(EvalDashboardView)
    await flushPromises()

    expect(wrapper.text()).toContain('决策数 12')
    expect(wrapper.text()).toContain('75.0%')
    expect(wrapper.text()).toContain('80.0%')
    expect(wrapper.text()).toContain('judge-test')
    expect(wrapper.text()).toContain('正确性 3.50')
    expect(wrapper.text()).toContain('忠实度 —')
    expect(wrapper.text()).toContain('RFD-001')
    expect(wrapper.text()).toContain('PWD-002')
    expect(wrapper.text()).toContain('不适用')
    expect(wrapper.text()).toContain('失败分类分布')
    expect(wrapper.text()).toContain('路由 1')

    // Compare two runs
    const baselineSelect = wrapper.find('select[aria-label="选择基线运行"]')
    await baselineSelect.setValue(secondSummary.run_id)
    const compareBtn = wrapper
      .findAll('button')
      .find((btn) => btn.text().includes('对比差异'))
    expect(compareBtn).toBeDefined()
    await compareBtn!.trigger('click')
    await flushPromises()

    expect(fakeClient.compareEvalRuns).toHaveBeenCalledWith(
      secondSummary.run_id,
      sampleSummary.run_id,
    )
    expect(wrapper.text()).toContain('可完整比较')
    expect(wrapper.text()).toContain('新增回归 1')
    expect(wrapper.text()).toContain('任务成功率: -0.1000')

    // Filter by failure category and jump to trace
    const filterSelect = wrapper.find('select[aria-label="按失败类型筛选"]')
    await filterSelect.setValue('routing')
    await flushPromises()
    expect(wrapper.find('.cases-section').text()).toContain('NET-001')
    expect(wrapper.find('.cases-section').text()).not.toContain('PWD-001')

    const traceBtn = wrapper.find('.cases-section .link-button')
    await traceBtn.trigger('click')
    expect(pushMock).toHaveBeenCalledWith({
      name: 'traces',
      params: { ticketId: 'ticket-trace-1' },
    })
  })
})
