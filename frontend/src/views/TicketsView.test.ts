import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import TicketsView from './TicketsView.vue'
import { useAuthStore } from '../stores/auth'
import { useTicketStore } from '../stores/tickets'
import type { ApiClientLike } from '../api/client'
import type { TicketDetailResponse } from '../api/types'

const pushMock = vi.fn()
vi.mock('vue-router', () => ({ useRouter: () => ({ push: pushMock }) }))
const detail: TicketDetailResponse = {
  ticket_id: '11111111-1111-4111-8111-111111111111',
  requester_id: 'alice',
  status: 'resolved',
  intent: 'network',
  risk_level: 'low',
  resolution_mode: 'automated',
  final_response: '先检查 VPN 客户端配置。',
  updated_at: '2026-10-06T03:00:00Z',
  knowledge_refs: [
    {
      document_id: 'vpn-guide',
      chunk_id: 'vpn-guide:1',
      title: 'VPN 排查指南',
      content_excerpt: '检查配置与网络连接。',
      score: 0.91,
    },
  ],
}
function installClient(
  ticket = detail,
  actor: { user_id: string; role: 'requester' | 'approver' | 'handler' } = {
    user_id: 'alice',
    role: 'requester',
  },
): ApiClientLike {
  const client: ApiClientLike = {
    login: vi.fn(),
    getCurrentActor: vi.fn().mockResolvedValue(actor),
    createTicket: vi
      .fn()
      .mockResolvedValue({
        ticket_id: ticket.ticket_id,
        trace_id: 'trace-1',
        status: 'queued',
      }),
    listTickets: vi.fn().mockResolvedValue([ticket]),
    listHandoffQueue: vi.fn().mockResolvedValue([]),
    getTicket: vi.fn().mockResolvedValue(ticket),
    claimHandoff: vi.fn().mockResolvedValue(ticket),
    postHandoffMessage: vi.fn().mockResolvedValue(ticket),
    resolveHandoff: vi.fn().mockResolvedValue(ticket),
    confirmHandoff: vi.fn().mockResolvedValue(ticket),
    getTicketTrace: vi.fn(),
    listApprovals: vi.fn(),
    getApproval: vi.fn(),
    decideApproval: vi.fn(),
    listEvalRuns: vi.fn(),
    getEvalRun: vi.fn(),
    compareEvalRuns: vi.fn(),
  }
  const auth = useAuthStore()
  auth.token = 'fake-token'
  auth.user = actor
  vi.spyOn(auth, 'fetchMe').mockImplementation(async () => {
    auth.user = actor
    return actor
  })
  ;(auth as unknown as { apiClient: ApiClientLike }).apiClient = client
  return client
}
beforeEach(() => {
  setActivePinia(createPinia())
  pushMock.mockClear()
})
afterEach(() => {
  useTicketStore().stopAllPolling()
  vi.restoreAllMocks()
})
describe('TicketsView', () => {
  it('renders typed ticket details and recoverable citation identifiers with keyboard-accessible selection', async () => {
    installClient()
    const wrapper = mount(TicketsView)
    await flushPromises()
    expect(wrapper.find('button.list-row').attributes('aria-pressed')).toBe(
      'true',
    )
    expect(wrapper.text()).toContain(detail.final_response)
    expect(wrapper.text()).toContain('vpn-guide:1')
    expect(wrapper.text()).toContain('检索分数（不代表可信度）')
    expect(wrapper.findAll('.nav-item').map((b) => b.text())).not.toContain(
      '人工审批',
    )
    await wrapper.find('.detail-footer button').trigger('click')
    expect(pushMock).toHaveBeenCalledWith({
      name: 'traces',
      params: { ticketId: detail.ticket_id },
    })
    wrapper.unmount()
  })
  it('fills an example without a write, then submits exactly the user-confirmed text', async () => {
    const client = installClient()
    const wrapper = mount(TicketsView)
    await flushPromises()
    await wrapper.find('.example-queries button').trigger('click')
    expect(client.createTicket).not.toHaveBeenCalled()
    const textarea = wrapper.find('textarea')
    expect((textarea.element as HTMLTextAreaElement).value).toBe(
      'VPN 连接失败，应该如何排查？',
    )
    await wrapper.find('form').trigger('submit')
    await flushPromises()
    expect(client.createTicket).toHaveBeenCalledExactlyOnceWith({
      user_query: 'VPN 连接失败，应该如何排查？',
    })
    expect((textarea.element as HTMLTextAreaElement).value).toBe('')
    wrapper.unmount()
  })
  it('shows paused approval state without inventing a successful response or exposing approver controls', async () => {
    installClient({
      ...detail,
      status: 'waiting_approval',
      final_response: null,
      knowledge_refs: undefined,
      risk_level: 'high',
    })
    const wrapper = mount(TicketsView)
    await flushPromises()
    expect(wrapper.text()).toContain('审批通过前不会执行高风险写操作')
    expect(wrapper.text()).not.toContain('前往审批中心')
    expect(wrapper.find('.response-text').exists()).toBe(false)
    expect(useTicketStore().activePolls.has(detail.ticket_id)).toBe(true)
    wrapper.unmount()
    expect(useTicketStore().activePolls.size).toBe(0)
  })
  it('renders handler queue, handoff card, and claims escalated ticket', async () => {
    const escalatedTicket: TicketDetailResponse = {
      ...detail,
      status: 'escalated',
      final_response: null,
      knowledge_refs: [],
      handoff: {
        handoff_id: 'handoff-1',
        ticket_id: detail.ticket_id,
        status: 'unclaimed',
        assignee_id: null,
        version: 1,
        request_summary: 'Password reset timed out',
        confirmed_facts: [],
        pending_items: ['Unverified write requires reconciliation: reset_password'],
        escalation_reason: 'write_outcome_unknown',
        suggested_next_step: 'Verify downstream state before submitting resolution.',
        has_unverified_writes: true,
        resolution_summary: null,
        resolution_outcome: null,
        evidence_refs: [],
        claimed_at: null,
        resolved_at: null,
        closed_at: null,
        updated_at: '2026-12-14T08:00:00Z',
      },
      handoff_events: [],
    }
    const claimedTicket: TicketDetailResponse = {
      ...escalatedTicket,
      handoff: {
        ...escalatedTicket.handoff!,
        status: 'in_progress',
        assignee_id: 'user-handler-001',
        version: 2,
      },
    }
    const client = installClient(escalatedTicket, {
      user_id: 'user-handler-001',
      role: 'handler',
    })
    client.listHandoffQueue = vi.fn().mockImplementation(async (scope) =>
      scope === 'unclaimed'
        ? [
            {
              ticket_id: detail.ticket_id,
              handoff_id: 'handoff-1',
              ticket_status: 'escalated',
              handoff_status: 'unclaimed',
              assignee_id: null,
              version: 1,
              intent: 'account',
              risk_level: 'low',
              request_summary: 'Password reset timed out',
              escalation_reason: 'write_outcome_unknown',
              updated_at: '2026-12-14T08:00:00Z',
            },
          ]
        : [],
    )
    client.claimHandoff = vi.fn().mockResolvedValue(claimedTicket)

    const wrapper = mount(TicketsView)
    await flushPromises()
    expect(wrapper.text()).toContain('待接管队列')
    expect(wrapper.text()).toContain('人工交接卡')
    expect(wrapper.text()).toContain('存在未核清的写入操作')
    const claimBtn = wrapper
      .findAll('button')
      .find((b) => b.text().includes('认领工单'))
    expect(claimBtn).toBeDefined()
    await claimBtn!.trigger('click')
    await flushPromises()
    expect(client.claimHandoff).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('已成功认领该工单')
    wrapper.unmount()
  })
  it('allows requester to confirm resolution on pending_confirmation handoff', async () => {
    const pendingTicket: TicketDetailResponse = {
      ...detail,
      status: 'escalated',
      final_response: null,
      knowledge_refs: [],
      handoff: {
        handoff_id: 'handoff-2',
        ticket_id: detail.ticket_id,
        status: 'pending_confirmation',
        assignee_id: 'user-handler-001',
        version: 4,
        request_summary: 'VPN issue escalated',
        confirmed_facts: [],
        pending_items: [],
        escalation_reason: 'max_steps',
        suggested_next_step: 'Wait for requester confirmation.',
        has_unverified_writes: false,
        resolution_summary: 'Reset VPN gateway profile.',
        resolution_outcome: 'reconciled',
        evidence_refs: [],
        claimed_at: '2026-12-14T08:01:00Z',
        resolved_at: '2026-12-14T08:05:00Z',
        closed_at: null,
        updated_at: '2026-12-14T08:05:00Z',
      },
      handoff_events: [],
    }
    const closedTicket: TicketDetailResponse = {
      ...pendingTicket,
      handoff: {
        ...pendingTicket.handoff!,
        status: 'closed',
        version: 5,
      },
    }
    const client = installClient(pendingTicket)
    client.confirmHandoff = vi.fn().mockResolvedValue(closedTicket)

    const wrapper = mount(TicketsView)
    await flushPromises()
    const confirmBtn = wrapper
      .findAll('button')
      .find((b) => b.text().includes('确认已解决'))
    expect(confirmBtn).toBeDefined()
    await confirmBtn!.trigger('click')
    await flushPromises()
    expect(client.confirmHandoff).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('人工已关闭')
    wrapper.unmount()
  })
})
