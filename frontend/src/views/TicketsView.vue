<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { useRouter } from 'vue-router'
import { ApiError } from '../api/client'
import type { HandoffResolveRequest } from '../api/types'
import { useAuthStore } from '../stores/auth'
import { useTicketStore } from '../stores/tickets'
import AppShell from '../components/AppShell.vue'
import UiIcon from '../components/UiIcon.vue'
import {
  statusLabels,
  intentLabels,
  riskLabels,
  formatEscalationReason,
  formatDate,
} from './presentation'

const router = useRouter()
const authStore = useAuthStore()
const ticketStore = useTicketStore()
const newQuery = ref('')
const submitting = ref(false)
const submitError = ref<string | null>(null)
const filter = ref<'all' | 'active' | 'resolved'>('all')
const handoffScope = ref<'unclaimed' | 'mine'>('unclaimed')
const handoffBusy = ref(false)
const handoffNotice = ref<string | null>(null)
const handoffError = ref<string | null>(null)
const messageContent = ref('')
const messageVisibility = ref<'public' | 'internal'>('public')
const resolutionSummary = ref('')
const resolutionOutcome = ref<HandoffResolveRequest['outcome']>('reconciled')
const confirmComment = ref('')

const isHandler = computed(() => authStore.user?.role === 'handler')
const currentHandoff = computed(() => ticketStore.currentTicket?.handoff ?? null)
const escalationReasonInfo = computed(() =>
  formatEscalationReason(currentHandoff.value?.escalation_reason),
)
const unverifiedOperationIds = computed(() => {
  const items = currentHandoff.value?.pending_items ?? []
  const ids: string[] = []
  for (const item of items) {
    const match = /operation_id=([A-Za-z0-9_-]+)/.exec(item)
    if (match && match[1]) ids.push(match[1])
  }
  return ids
})
const currentHandoffEvents = computed(
  () => ticketStore.currentTicket?.handoff_events ?? [],
)
const isAssignedHandler = computed(
  () =>
    isHandler.value &&
    Boolean(currentHandoff.value?.assignee_id) &&
    currentHandoff.value?.assignee_id === authStore.user?.user_id,
)
const isRequesterOwner = computed(
  () =>
    authStore.user?.role === 'requester' &&
    ticketStore.currentTicket?.requester_id === authStore.user?.user_id,
)
const visibleHandoffs = computed(() =>
  handoffScope.value === 'unclaimed'
    ? ticketStore.unclaimedHandoffs
    : ticketStore.myHandoffs,
)
const handoffStatusLabels: Record<string, string> = {
  unclaimed: '待认领',
  in_progress: '处理中',
  waiting_user: '等待用户补充',
  pending_confirmation: '待用户确认',
  closed: '人工已关闭',
}
const handoffOutcomeLabels: Record<string, string> = {
  succeeded: '业务已完成',
  reconciled: '已人工核对',
  workaround: '已提供替代方案',
  cannot_complete: '无法完成（已说明）',
}
const handoffEventLabels: Record<string, string> = {
  escalated: '自动升级',
  claimed: '处理人认领',
  message: '消息回复',
  request_info: '请求用户补充',
  resolution_submitted: '提交解决说明',
  confirmed: '用户确认关闭',
  reopened: '用户退回处理',
}
const handoffErrorMessages: Record<string, string> = {
  HANDOFF_CLAIM_CONFLICT:
    '该工单已被其他处理人认领或状态已变更，已为您刷新最新列表。',
  HANDOFF_VERSION_CONFLICT: '工单协作状态已被更新，已为您刷新最新内容。',
  HANDOFF_STATE_CONFLICT: '当前协作状态不支持此操作，已为您刷新最新状态。',
  UNVERIFIED_WRITE_CONFLICT:
    '存在未核清的写入操作，不能标记为“业务已完成”，请核对后选择“已人工核对”或其他结果。',
  FORBIDDEN: '当前账号无权执行此协作操作。',
}
const knowledgeRefs = computed(
  () => ticketStore.currentTicket?.knowledge_refs || [],
)
const examples = [
  { label: '网络咨询', query: 'VPN 连接失败，应该如何排查？' },
  { label: '密码重置', query: '请帮我重置自己的账户密码。' },
  {
    label: '权限申请',
    query: '我需要申请开发环境访问权限，用于排查项目问题。',
  },
]
const counts = computed(() => ({
  total: ticketStore.tickets.length,
  running: ticketStore.tickets.filter(
    (t) => t.status === 'queued' || t.status === 'running',
  ).length,
  waiting: ticketStore.tickets.filter((t) => t.status === 'waiting_approval')
    .length,
  resolved: ticketStore.tickets.filter((t) => t.status === 'resolved').length,
}))
const visibleTickets = computed(() =>
  ticketStore.tickets.filter(
    (t) =>
      filter.value === 'all' ||
      (filter.value === 'resolved'
        ? t.status === 'resolved'
        : ['queued', 'running', 'waiting_approval'].includes(t.status)),
  ),
)
const resolutionLabels: Record<string, string> = {
  automated: '自动处理',
  fallback: '保守处理',
  human_required: '需要人工',
}
const responseNotes = computed(() => {
  const status = ticketStore.currentTicket?.status
  if (status === 'waiting_approval')
    return '操作已暂停，等待审批人作出决定。审批通过前不会执行高风险写操作。'
  if (status === 'escalated')
    return '自动流程已停止，需要人工接管。请查看执行轨迹了解原因。'
  if (status === 'failed' || status === 'rejected' || status === 'expired')
    return '当前流程已结束，请查看执行轨迹中的处理记录。'
  return '处理完成后，答复将显示在这里。'
})

function createRequestId(prefix: string): string {
  const webCrypto = globalThis.crypto
  if (webCrypto && typeof webCrypto.randomUUID === 'function') {
    return `${prefix}-${webCrypto.randomUUID()}`
  }
  return `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`
}

function mapHandoffError(err: unknown): string {
  if (err instanceof ApiError) {
    return handoffErrorMessages[err.code] || err.message
  }
  return '协作操作失败，请稍后重试。'
}

onMounted(async () => {
  ticketStore.setApiClient(authStore.apiClient)
  await authStore.fetchMe()
  await refreshTickets()
})
onUnmounted(() => ticketStore.stopAllPolling())
async function refreshTickets(): Promise<void> {
  handoffError.value = null
  try {
    if (isHandler.value) {
      await ticketStore.fetchHandoffQueues()
      const currentId = ticketStore.currentTicket?.ticket_id
      const fallbackId =
        visibleHandoffs.value[0]?.ticket_id ||
        ticketStore.myHandoffs[0]?.ticket_id ||
        ticketStore.unclaimedHandoffs[0]?.ticket_id
      const ticketId = currentId || fallbackId
      if (ticketId) await selectTicket(ticketId)
    } else {
      await ticketStore.fetchTickets()
      const ticketId =
        ticketStore.currentTicket?.ticket_id || ticketStore.tickets[0]?.ticket_id
      if (ticketId) await selectTicket(ticketId)
    }
  } catch {
    /* The store exposes the typed API error. */
  }
}
async function selectTicket(ticketId: string): Promise<void> {
  handoffError.value = null
  handoffNotice.value = null
  try {
    await ticketStore.fetchTicket(ticketId)
    if (
      ticketStore.currentTicket?.handoff?.has_unverified_writes &&
      resolutionOutcome.value === 'succeeded'
    ) {
      resolutionOutcome.value = 'reconciled'
    }
    if (
      !isHandler.value &&
      ticketStore.currentTicket &&
      ['queued', 'running', 'waiting_approval'].includes(
        ticketStore.currentTicket.status,
      )
    )
      ticketStore.startPolling(ticketId)
  } catch {
    /* The store exposes the typed API error. */
  }
}
async function runHandoffAction(
  action: (ticketId: string, version: number) => Promise<void>,
  notice: string,
  options: { refreshAllOnConflict?: boolean } = {},
): Promise<void> {
  const ticketId = ticketStore.currentTicket?.ticket_id
  const version = currentHandoff.value?.version
  if (!ticketId || version === undefined || handoffBusy.value) return
  handoffBusy.value = true
  handoffError.value = null
  handoffNotice.value = null
  try {
    await action(ticketId, version)
    handoffNotice.value = notice
  } catch (err: unknown) {
    handoffError.value = mapHandoffError(err)
    if (err instanceof ApiError && err.status === 409) {
      await (options.refreshAllOnConflict ? refreshTickets() : selectTicket(ticketId))
    }
  } finally {
    handoffBusy.value = false
  }
}

async function handleClaim(): Promise<void> {
  await runHandoffAction(
    async (ticketId, version) => {
      await ticketStore.claimHandoff(ticketId, {
        version,
        request_id: createRequestId('claim'),
      })
      handoffScope.value = 'mine'
      await ticketStore.fetchHandoffQueues()
    },
    '已成功认领该工单。',
    { refreshAllOnConflict: true },
  )
}
async function handlePostMessage(requestUserInfo: boolean): Promise<void> {
  const content = messageContent.value.trim()
  if (!content) {
    handoffError.value = '请输入回复内容。'
    return
  }
  await runHandoffAction(
    async (ticketId, version) => {
      await ticketStore.postHandoffMessage(ticketId, {
        version,
        request_id: createRequestId(requestUserInfo ? 'reqinfo' : 'msg'),
        content,
        visibility: isHandler.value
          ? requestUserInfo
            ? 'public'
            : messageVisibility.value
          : 'public',
        request_user_info: isHandler.value ? requestUserInfo : false,
      })
      messageContent.value = ''
      if (isHandler.value) await ticketStore.fetchHandoffQueues()
    },
    requestUserInfo ? '已向用户发起补充请求。' : '消息已发送。',
  )
}
async function handleSubmitResolution(): Promise<void> {
  const summary = resolutionSummary.value.trim()
  if (!summary) {
    handoffError.value = '请填写解决说明。'
    return
  }
  await runHandoffAction(
    async (ticketId, version) => {
      await ticketStore.resolveHandoff(ticketId, {
        version,
        request_id: createRequestId('resolve'),
        summary,
        outcome: resolutionOutcome.value,
        evidence_refs: [],
      })
      resolutionSummary.value = ''
      await ticketStore.fetchHandoffQueues()
    },
    '已提交解决说明，等待用户确认。',
  )
}
async function handleConfirmDecision(decision: 'confirm' | 'reopen'): Promise<void> {
  await runHandoffAction(
    async (ticketId, version) => {
      await ticketStore.confirmHandoff(ticketId, {
        version,
        request_id: createRequestId(decision),
        decision,
        comment: confirmComment.value.trim() || null,
      })
      confirmComment.value = ''
    },
    decision === 'confirm' ? '已确认问题解决，人工协作闭环完成。' : '已退回原处理人继续处理。',
  )
}
async function handleCreateTicket(): Promise<void> {
  submitError.value = null
  const query = newQuery.value.trim()
  if (!query) {
    submitError.value = '请先描述需要处理的问题。'
    return
  }
  if (submitting.value) return
  submitting.value = true
  try {
    const ticketId = await ticketStore.submitTicket(query)
    newQuery.value = ''
    filter.value = 'all'
    await selectTicket(ticketId)
  } catch (err: unknown) {
    submitError.value =
      err instanceof Error ? err.message : '提交失败，请稍后重试。'
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <AppShell
    active="tickets"
    title="工单工作台"
    subtitle="描述问题，跟进处理，查看每一次决策的依据。"
    eyebrow="SERVICE OPERATIONS"
  >
    <template #actions
      ><button
        class="button"
        :disabled="ticketStore.loading"
        @click="refreshTickets"
      >
        <UiIcon name="refresh" :size="16" />刷新
      </button></template
    >
    <div v-if="isHandler" class="ticket-overview" aria-label="人工接管队列统计">
      <div>
        <span>待接管</span><strong>{{ ticketStore.unclaimedHandoffs.length }}</strong>
      </div>
      <div>
        <span>我处理中</span
        ><strong>{{
          ticketStore.myHandoffs.filter((h) => h.handoff_status !== 'closed').length
        }}</strong>
      </div>
      <div>
        <span>待用户确认</span
        ><strong>{{
          ticketStore.myHandoffs.filter(
            (h) => h.handoff_status === 'pending_confirmation',
          ).length
        }}</strong>
      </div>
      <div>
        <span>已关闭</span
        ><strong>{{
          ticketStore.myHandoffs.filter((h) => h.handoff_status === 'closed').length
        }}</strong>
      </div>
      <small>仅展示已升级工单，不含待审批操作</small>
    </div>
    <div v-else class="ticket-overview" aria-label="当前工单列表统计">
      <div>
        <span>我的工单</span><strong>{{ counts.total }}</strong>
      </div>
      <div>
        <span>正在处理</span><strong>{{ counts.running }}</strong>
      </div>
      <div>
        <span>等待审批</span><strong>{{ counts.waiting }}</strong>
      </div>
      <div>
        <span>已解决</span><strong>{{ counts.resolved }}</strong>
      </div>
      <small>基于当前账号可见工单</small>
    </div>
    <section
      v-if="!isHandler"
      class="panel intake-panel"
      aria-labelledby="intake-heading"
    >
      <div class="intake-intro">
        <span class="intake-icon"><UiIcon name="plus" :size="23" /></span>
        <h2 id="intake-heading">有什么需要处理？</h2>
        <p>咨询、查询或发起操作，<br />从一句话开始。</p>
      </div>
      <form class="intake-form" @submit.prevent="handleCreateTicket">
        <label for="ticket-query" class="sr-only">工单描述</label>
        <textarea
          id="ticket-query"
          v-model="newQuery"
          rows="2"
          maxlength="2000"
          placeholder="例如：VPN 连接失败，应该如何排查？"
          aria-describedby="query-hint"
          :aria-invalid="Boolean(submitError)"
          :disabled="submitting"
        ></textarea>
        <div v-if="submitError" class="error-banner" role="alert">
          {{ submitError }}
        </div>
        <div class="intake-bottom">
          <div class="example-queries">
            <span>试试看</span
            ><button
              v-for="example in examples"
              :key="example.label"
              type="button"
              :disabled="submitting"
              @click="newQuery = example.query"
            >
              {{ example.label }}
            </button>
          </div>
          <button class="button primary" type="submit" :disabled="submitting">
            {{ submitting ? '提交中…' : '提交工单'
            }}<UiIcon name="arrow" :size="16" />
          </button>
        </div>
        <p id="query-hint" class="field-hint">
          使用模拟数据；权限申请仅创建请求，高风险写操作需人工审批。
        </p>
      </form>
    </section>
    <div
      v-if="ticketStore.error && !submitError"
      class="error-banner"
      role="alert"
    >
      {{ ticketStore.error }}
    </div>
    <div class="split-workspace">
      <section class="panel" aria-labelledby="ticket-list-heading">
        <template v-if="isHandler">
          <div class="panel-heading">
            <h3 id="ticket-list-heading">
              {{ handoffScope === 'unclaimed' ? '待接管队列' : '我处理中' }}
            </h3>
            <span class="muted mono">{{ visibleHandoffs.length }}</span>
          </div>
          <div class="ticket-filters tabs" aria-label="切换接管队列">
            <button
              v-for="tab in [
                { key: 'unclaimed', label: '待接管' },
                { key: 'mine', label: '我处理中' },
              ] as const"
              :key="tab.key"
              :class="['tab', { active: handoffScope === tab.key }]"
              :aria-pressed="handoffScope === tab.key"
              @click="handoffScope = tab.key"
            >
              {{ tab.label }}
            </button>
          </div>
          <div v-if="!visibleHandoffs.length" class="empty-state compact">
            <UiIcon name="tickets" :size="28" />
            <p>
              {{
                ticketStore.loading
                  ? '正在加载接管队列…'
                  : handoffScope === 'unclaimed'
                    ? '当前没有待认领的升级工单。'
                    : '您名下暂无处理中的工单。'
              }}
            </p>
          </div>
          <button
            v-for="item in visibleHandoffs"
            :key="item.ticket_id"
            :class="[
              'list-row',
              {
                selected: ticketStore.currentTicket?.ticket_id === item.ticket_id,
              },
            ]"
            :aria-pressed="
              ticketStore.currentTicket?.ticket_id === item.ticket_id
            "
            @click="selectTicket(item.ticket_id)"
          >
            <div class="row-top">
              <span class="row-title">{{
                item.intent ? intentLabels[item.intent] : '升级工单'
              }}</span
              ><span class="badge escalated">{{
                handoffStatusLabels[item.handoff_status] || item.handoff_status
              }}</span>
            </div>
            <p class="handoff-row-summary">{{ item.request_summary }}</p>
            <div class="row-meta">
              <span class="mono">#{{ item.ticket_id.slice(0, 8) }}</span
              ><time :datetime="item.updated_at">{{
                formatDate(item.updated_at)
              }}</time>
            </div>
          </button>
        </template>
        <template v-else>
          <div class="panel-heading">
            <h3 id="ticket-list-heading">我的工单</h3>
            <span class="muted mono">{{ visibleTickets.length }}</span>
          </div>
          <div class="ticket-filters tabs" aria-label="筛选工单">
            <button
              v-for="tab in [
                { key: 'all', label: '全部' },
                { key: 'active', label: '进行中' },
                { key: 'resolved', label: '已解决' },
              ] as const"
              :key="tab.key"
              :class="['tab', { active: filter === tab.key }]"
              :aria-pressed="filter === tab.key"
              @click="filter = tab.key"
            >
              {{ tab.label }}
            </button>
          </div>
          <div v-if="!visibleTickets.length" class="empty-state compact">
            <UiIcon name="tickets" :size="28" />
            <p>
              {{
                ticketStore.loading
                  ? '正在加载工单…'
                  : '这里还没有工单。提交请求后即可跟进。'
              }}
            </p>
          </div>
          <button
            v-for="item in visibleTickets"
            :key="item.ticket_id"
            :class="[
              'list-row',
              {
                selected: ticketStore.currentTicket?.ticket_id === item.ticket_id,
              },
            ]"
            :aria-pressed="
              ticketStore.currentTicket?.ticket_id === item.ticket_id
            "
            @click="selectTicket(item.ticket_id)"
          >
            <div class="row-top">
              <span class="row-title">{{
                item.intent ? intentLabels[item.intent] : '等待分类'
              }}</span
              ><span :class="['badge', item.status]">{{
                statusLabels[item.status]
              }}</span>
            </div>
            <div class="row-meta">
              <span class="mono">#{{ item.ticket_id.slice(0, 8) }}</span
              ><time :datetime="item.updated_at">{{
                formatDate(item.updated_at)
              }}</time>
            </div>
          </button>
        </template>
      </section>
      <section
        class="panel ticket-detail"
        aria-labelledby="detail-heading"
        :aria-busy="ticketStore.loading"
      >
        <template v-if="ticketStore.currentTicket">
          <div class="panel-heading">
            <div>
              <h2 id="detail-heading">
                {{
                  ticketStore.currentTicket.intent
                    ? intentLabels[ticketStore.currentTicket.intent]
                    : '请求处理中'
                }}
              </h2>
              <p class="mono">#{{ ticketStore.currentTicket.ticket_id }}</p>
            </div>
            <span :class="['badge', ticketStore.currentTicket.status]">{{
              statusLabels[ticketStore.currentTicket.status]
            }}</span>
          </div>
          <div class="panel-body">
            <dl class="metadata">
              <div>
                <dt>请求分类</dt>
                <dd>
                  {{
                    ticketStore.currentTicket.intent
                      ? intentLabels[ticketStore.currentTicket.intent]
                      : '等待分类'
                  }}
                </dd>
              </div>
              <div>
                <dt>操作风险</dt>
                <dd>
                  <span
                    v-if="ticketStore.currentTicket.risk_level"
                    :class="['badge', ticketStore.currentTicket.risk_level]"
                    >{{
                      riskLabels[ticketStore.currentTicket.risk_level]
                    }}</span
                  ><span v-else>尚未判定</span>
                </dd>
              </div>
              <div>
                <dt>处理方式</dt>
                <dd>
                  {{
                    ticketStore.currentTicket.resolution_mode
                      ? resolutionLabels[
                          ticketStore.currentTicket.resolution_mode
                        ] || ticketStore.currentTicket.resolution_mode
                      : '等待处理'
                  }}
                </dd>
              </div>
            </dl>
            <div
              v-if="
                ['queued', 'running'].includes(ticketStore.currentTicket.status)
              "
              class="notice processing-notice"
              role="status"
            >
              <span class="activity-dot"></span>
              <div>
                <strong>{{
                  ticketStore.currentTicket.status === 'queued'
                    ? '请求已接收，正在排队'
                    : 'Agent 正在处理请求'
                }}</strong>
                <p>状态会自动更新。可以继续提交其他工单。</p>
              </div>
            </div>
            <div
              v-else-if="
                ticketStore.currentTicket.status === 'waiting_approval'
              "
              class="notice warning processing-notice"
            >
              <UiIcon name="shield" :size="18" />
              <div>
                <strong>等待人工审批</strong>
                <p>{{ responseNotes }}</p>
                <button
                  v-if="authStore.user?.role === 'approver'"
                  class="text-button"
                  @click="router.push('/approvals')"
                >
                  前往审批中心<UiIcon name="arrow" :size="14" />
                </button>
              </div>
            </div>
            <hr class="divider" />
            <div class="section-heading">
              <h3>处理答复</h3>
              <UiIcon name="check" :size="17" />
            </div>
            <p
              v-if="ticketStore.currentTicket.final_response"
              class="response-text"
            >
              {{ ticketStore.currentTicket.final_response }}
            </p>
            <p v-else class="response-placeholder">{{ responseNotes }}</p>
            <template v-if="currentHandoff">
              <hr class="divider" />
              <section class="handoff-card" aria-labelledby="handoff-heading">
                <div class="section-heading">
                  <h3 id="handoff-heading">人工交接卡</h3>
                  <span class="badge escalated">{{
                    handoffStatusLabels[currentHandoff.status] ||
                    currentHandoff.status
                  }}</span>
                </div>
                <div v-if="handoffError" class="error-banner" role="alert">
                  {{ handoffError }}
                </div>
                <div v-if="handoffNotice" class="notice" role="status">
                  {{ handoffNotice }}
                </div>
                <div
                  v-if="currentHandoff.has_unverified_writes"
                  class="notice warning"
                  role="alert"
                >
                  <div>
                    <strong>存在未核清的写入操作：</strong>请先核对下游实际状态并保留证据，选择“已人工核对”（提交后将同步更新操作账本状态）或“无法完成”，不能标记为“业务已完成”。
                    <p v-if="unverifiedOperationIds.length" class="mono">
                      待核对操作 ID：{{ unverifiedOperationIds.join('、') }}
                    </p>
                  </div>
                </div>
                <dl class="handoff-grid">
                  <div>
                    <dt>负责人</dt>
                    <dd>{{ currentHandoff.assignee_id || '待认领' }}</dd>
                  </div>
                  <div>
                    <dt>协作版本</dt>
                    <dd class="mono">v{{ currentHandoff.version }}</dd>
                  </div>
                  <div>
                    <dt>脱敏需求摘要</dt>
                    <dd>{{ currentHandoff.request_summary }}</dd>
                  </div>
                  <div>
                    <dt>转人工原因</dt>
                    <dd>
                      <span>{{ escalationReasonInfo.label }}</span>
                      <span
                        v-if="escalationReasonInfo.detail"
                        class="mono muted"
                        style="display: block; margin-top: 2px"
                      >
                        {{ escalationReasonInfo.detail }}
                      </span>
                    </dd>
                  </div>
                  <div>
                    <dt>建议下一步</dt>
                    <dd>{{ currentHandoff.suggested_next_step }}</dd>
                  </div>
                </dl>
                <div v-if="currentHandoff.confirmed_facts?.length" class="handoff-list">
                  <strong>已确认事实</strong>
                  <ul>
                    <li
                      v-for="fact in currentHandoff.confirmed_facts"
                      :key="fact"
                    >
                      {{ fact }}
                    </li>
                  </ul>
                </div>
                <div v-if="currentHandoff.pending_items?.length" class="handoff-list">
                  <strong>未完成 / 待核对项</strong>
                  <ul>
                    <li
                      v-for="item in currentHandoff.pending_items"
                      :key="item"
                    >
                      {{ item }}
                    </li>
                  </ul>
                </div>
                <div
                  v-if="currentHandoff.resolution_summary"
                  class="handoff-resolution"
                >
                  <strong>解决说明（{{
                    currentHandoff.resolution_outcome
                      ? handoffOutcomeLabels[currentHandoff.resolution_outcome] ||
                        currentHandoff.resolution_outcome
                      : '已提交'
                  }}）</strong>
                  <p class="response-text">{{ currentHandoff.resolution_summary }}</p>
                  <ul
                    v-if="currentHandoff.evidence_refs?.length"
                    class="handoff-evidence"
                  >
                    <li
                      v-for="refItem in currentHandoff.evidence_refs"
                      :key="refItem.ref_type + ':' + refItem.ref_id"
                    >
                      <span class="mono">{{ refItem.ref_type }}:{{ refItem.ref_id }}</span>
                      — {{ refItem.summary }}
                    </li>
                  </ul>
                </div>

                <div
                  v-if="isHandler && currentHandoff.status === 'unclaimed'"
                  class="handoff-actions"
                >
                  <button
                    class="button primary"
                    type="button"
                    :disabled="handoffBusy"
                    @click="handleClaim"
                  >
                    {{ handoffBusy ? '认领中…' : '认领工单' }}
                  </button>
                </div>

                <div
                  v-if="
                    isAssignedHandler &&
                    ['in_progress', 'waiting_user'].includes(currentHandoff.status)
                  "
                  class="handoff-form"
                >
                  <label for="handler-message">协作消息 / 内部备注</label>
                  <textarea
                    id="handler-message"
                    v-model="messageContent"
                    rows="2"
                    maxlength="2000"
                    placeholder="输入给用户的公开回复，或仅处理人可见的内部备注…"
                    :disabled="handoffBusy"
                  ></textarea>
                  <div class="handoff-form-row">
                    <select v-model="messageVisibility" :disabled="handoffBusy">
                      <option value="public">公开消息（用户可见）</option>
                      <option value="internal">内部备注（仅处理人可见）</option>
                    </select>
                    <button
                      class="button"
                      type="button"
                      :disabled="handoffBusy"
                      @click="handlePostMessage(false)"
                    >
                      发送消息
                    </button>
                    <button
                      v-if="currentHandoff.status === 'in_progress'"
                      class="button"
                      type="button"
                      :disabled="handoffBusy"
                      @click="handlePostMessage(true)"
                    >
                      请求用户补充
                    </button>
                  </div>
                </div>

                <div
                  v-if="
                    isAssignedHandler && currentHandoff.status === 'in_progress'
                  "
                  class="handoff-form"
                >
                  <label for="resolution-summary">提交解决说明</label>
                  <textarea
                    id="resolution-summary"
                    v-model="resolutionSummary"
                    rows="2"
                    maxlength="4000"
                    placeholder="填写核实结果、处理步骤与用户指引…"
                    :disabled="handoffBusy"
                  ></textarea>
                  <div class="handoff-form-row">
                    <select v-model="resolutionOutcome" :disabled="handoffBusy">
                      <option
                        value="succeeded"
                        :disabled="currentHandoff.has_unverified_writes"
                      >
                        业务已完成
                      </option>
                      <option value="reconciled">已人工核对</option>
                      <option value="workaround">已提供替代方案</option>
                      <option value="cannot_complete">无法完成（已说明）</option>
                    </select>
                    <button
                      class="button primary"
                      type="button"
                      :disabled="handoffBusy"
                      @click="handleSubmitResolution"
                    >
                      提交解决说明
                    </button>
                  </div>
                </div>

                <div
                  v-if="
                    isRequesterOwner &&
                    ['in_progress', 'waiting_user'].includes(currentHandoff.status)
                  "
                  class="handoff-form"
                >
                  <label for="requester-reply">向处理人补充信息</label>
                  <textarea
                    id="requester-reply"
                    v-model="messageContent"
                    rows="2"
                    maxlength="2000"
                    placeholder="补充问题细节（不会重新触发自动写操作）…"
                    :disabled="handoffBusy"
                  ></textarea>
                  <div class="handoff-form-row">
                    <button
                      class="button primary"
                      type="button"
                      :disabled="handoffBusy"
                      @click="handlePostMessage(false)"
                    >
                      发送补充信息
                    </button>
                  </div>
                </div>

                <div
                  v-if="
                    isRequesterOwner &&
                    currentHandoff.status === 'pending_confirmation'
                  "
                  class="handoff-form"
                >
                  <label for="confirm-comment">确认反馈（可选）</label>
                  <textarea
                    id="confirm-comment"
                    v-model="confirmComment"
                    rows="2"
                    maxlength="2000"
                    placeholder="确认已解决，或说明仍未解决的原因…"
                    :disabled="handoffBusy"
                  ></textarea>
                  <div class="handoff-form-row">
                    <button
                      class="button primary"
                      type="button"
                      :disabled="handoffBusy"
                      @click="handleConfirmDecision('confirm')"
                    >
                      确认已解决
                    </button>
                    <button
                      class="button"
                      type="button"
                      :disabled="handoffBusy"
                      @click="handleConfirmDecision('reopen')"
                    >
                      仍未解决，退回处理
                    </button>
                  </div>
                </div>

                <div v-if="currentHandoffEvents.length" class="handoff-events">
                  <strong>协作事件记录</strong>
                  <article
                    v-for="ev in currentHandoffEvents"
                    :key="ev.event_id"
                    :class="[
                      'handoff-event',
                      { internal: ev.visibility === 'internal' },
                    ]"
                  >
                    <div class="handoff-event-meta">
                      <span>{{ handoffEventLabels[ev.event_type] || ev.event_type }}</span>
                      <span class="mono">{{ ev.actor_id }}</span>
                      <span
                        v-if="ev.visibility === 'internal'"
                        class="badge medium"
                        >内部备注</span
                      >
                      <time :datetime="ev.created_at">{{
                        formatDate(ev.created_at)
                      }}</time>
                    </div>
                    <p>{{ ev.content }}</p>
                  </article>
                </div>
              </section>
            </template>
            <template v-if="knowledgeRefs.length"
              ><hr class="divider" />
              <div class="section-heading">
                <h3>参考知识</h3>
                <small>{{ knowledgeRefs.length }} 条可回查引用</small>
              </div>
              <article
                v-for="(reference, index) in knowledgeRefs"
                :key="reference.document_id + ':' + reference.chunk_id"
                class="citation"
              >
                <div class="citation-number">
                  {{ String(index + 1).padStart(2, '0') }}
                </div>
                <div>
                  <h3>{{ reference.title }}</h3>
                  <p>{{ reference.content_excerpt }}</p>
                  <details>
                    <summary>查看引用来源</summary>
                    <dl>
                      <dt>文档</dt>
                      <dd class="mono">{{ reference.document_id }}</dd>
                      <dt>片段</dt>
                      <dd class="mono">{{ reference.chunk_id }}</dd>
                      <dt>检索分数（不代表可信度）</dt>
                      <dd>{{ reference.score }}</dd>
                    </dl>
                  </details>
                </div>
              </article></template
            >
          </div>
          <div class="detail-footer">
            <span
              >更新于
              {{ formatDate(ticketStore.currentTicket.updated_at) }}</span
            ><button
              class="text-button"
              @click="
                router.push({
                  name: 'traces',
                  params: { ticketId: ticketStore.currentTicket.ticket_id },
                })
              "
            >
              查看执行轨迹<UiIcon name="arrow" :size="15" />
            </button>
          </div>
        </template>
        <div v-else class="empty-state ticket-placeholder">
          <UiIcon name="tickets" :size="35" /><span class="eyebrow"
            >ONE REQUEST. EVERY STEP.</span
          >
          <h2 id="detail-heading">从请求到结果，过程清楚可见</h2>
          <p>选择左侧工单，查看处理状态、最终答复和知识依据。</p>
          <div class="workflow-preview">
            <span>分类</span><UiIcon name="arrow" :size="14" /><span
              >检索 / 操作</span
            ><UiIcon name="arrow" :size="14" /><span>答复</span>
          </div>
        </div>
      </section>
    </div>
  </AppShell>
</template>
<style scoped>
.ticket-overview {
  display: flex;
  gap: 44px;
  align-items: center;
  padding: 0 0 24px;
  border-bottom: 1px solid var(--line);
  margin-bottom: 24px;
}
.ticket-overview > div {
  display: flex;
  align-items: baseline;
  gap: 14px;
}
.ticket-overview span {
  font-size: 11px;
  color: var(--muted);
}
.ticket-overview strong {
  font-size: 24px;
  font-weight: 600;
  letter-spacing: -1px;
}
.ticket-overview small {
  font-size: 10px;
  color: var(--muted);
  margin-left: auto;
}
.intake-panel {
  display: grid;
  grid-template-columns: 220px minmax(0, 1fr);
  margin-bottom: 24px;
  padding: 24px;
  gap: 30px;
}
.intake-icon {
  display: inline-grid;
  place-items: center;
  width: 34px;
  height: 34px;
  background: var(--accent-soft);
  color: var(--accent);
  border-radius: 8px;
  margin-bottom: 10px;
}
.intake-intro h2 {
  font-size: 17px;
}
.intake-intro p {
  font-size: 11px;
  color: var(--muted);
  line-height: 1.9;
  margin-top: 7px;
}
.intake-form textarea {
  min-height: 76px;
  background: #fbfcfe;
}
.intake-form .error-banner {
  margin-block: 10px;
}
.intake-bottom {
  display: flex;
  justify-content: space-between;
  gap: 14px;
  align-items: center;
  margin-top: 12px;
}
.example-queries {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  font-size: 10px;
}
.example-queries > span {
  color: var(--muted);
}
.example-queries button {
  padding: 4px 8px;
  color: #4d627e;
  background: #f1f4f8;
  border: 0;
  border-radius: 4px;
  font-size: 10px;
}
.example-queries button:hover {
  background: #e4edff;
  color: var(--accent);
}
.ticket-filters {
  padding: 12px 15px;
  border-bottom: 1px solid var(--line);
}
.processing-notice {
  margin-top: 24px;
}
.activity-dot {
  height: 7px;
  width: 7px;
  border-radius: 50%;
  background: var(--accent);
  margin-top: 7px;
  flex-shrink: 0;
  box-shadow: 0 0 0 4px #245ee811;
}
.response-text {
  white-space: pre-wrap;
  font-size: 13px;
  line-height: 1.9;
}
.response-placeholder {
  color: var(--muted);
  font-size: 12px;
}
.citation {
  display: flex;
  align-items: flex-start;
  gap: 15px;
  padding: 16px 0;
  border-bottom: 1px solid var(--line);
}
.citation:last-child {
  border-bottom: 0;
  padding-bottom: 0;
}
.citation-number {
  font-size: 11px;
  color: var(--accent);
  background: var(--accent-soft);
  width: 26px;
  height: 26px;
  display: grid;
  place-items: center;
  flex-shrink: 0;
  border-radius: 4px;
}
.citation h3 {
  font-size: 12px;
}
.citation p {
  font-size: 12px;
  color: var(--muted);
  line-height: 1.9;
  margin-top: 6px;
}
.citation summary {
  font-size: 10px;
  color: var(--accent);
  margin-top: 9px;
}
.citation dl {
  margin: 10px 0 0;
  font-size: 11px;
}
.citation dt {
  color: var(--muted);
  margin-top: 6px;
}
.citation dd {
  margin: 0;
}
.detail-footer {
  padding: 14px 24px;
  border-top: 1px solid var(--line);
  display: flex;
  justify-content: space-between;
  gap: 12px;
  align-items: center;
  font-size: 10px;
  color: var(--muted);
}
.ticket-placeholder {
  min-height: 365px;
}
.workflow-preview {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-top: 28px;
  font-size: 11px;
  color: #5a7193;
}
.sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip-path: inset(50%);
  white-space: nowrap;
  border: 0;
}
.handoff-row-summary {
  margin: 6px 0 4px;
  font-size: 11px;
  color: var(--muted);
  text-align: left;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.handoff-card {
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.handoff-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px 18px;
  margin: 0;
  font-size: 12px;
}
.handoff-grid dt {
  font-size: 11px;
  color: var(--muted);
}
.handoff-grid dd {
  margin: 3px 0 0;
}
.handoff-list ul,
.handoff-evidence {
  margin: 6px 0 0;
  padding-left: 18px;
  font-size: 12px;
  line-height: 1.7;
}
.handoff-resolution {
  padding: 12px;
  background: #f8fafc;
  border: 1px solid var(--line);
  border-radius: 6px;
}
.handoff-form {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.handoff-form label {
  font-size: 12px;
  font-weight: 600;
}
.handoff-form-row {
  display: flex;
  gap: 10px;
  align-items: center;
  flex-wrap: wrap;
}
.handoff-events {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.handoff-event {
  padding: 10px 12px;
  border: 1px solid var(--line);
  border-radius: 6px;
  font-size: 12px;
}
.handoff-event.internal {
  background: #fffbeb;
  border-color: #f5d08a;
}
.handoff-event-meta {
  display: flex;
  gap: 8px;
  align-items: center;
  font-size: 11px;
  color: var(--muted);
  margin-bottom: 4px;
  flex-wrap: wrap;
}
.handoff-event p {
  margin: 0;
  white-space: pre-wrap;
}
@media (max-width: 1150px) {
  .ticket-overview {
    gap: 25px;
  }
  .ticket-overview small {
    display: none;
  }
  .intake-panel {
    grid-template-columns: 175px minmax(0, 1fr);
    gap: 22px;
  }
}
@media (max-width: 650px) {
  .ticket-overview {
    gap: 10px;
    justify-content: space-between;
  }
  .ticket-overview > div {
    display: block;
  }
  .ticket-overview strong {
    display: block;
    margin-top: 6px;
  }
  .intake-panel {
    grid-template-columns: 1fr;
    gap: 16px;
    padding: 20px;
  }
  .intake-intro {
    display: grid;
    grid-template-columns: 34px 1fr;
    column-gap: 12px;
    align-items: center;
  }
  .intake-icon {
    grid-row: span 2;
    margin: 0;
  }
  .intake-intro p {
    margin: 0;
  }
  .intake-intro br {
    display: none;
  }
  .intake-bottom {
    align-items: flex-start;
  }
  .example-queries {
    gap: 6px;
  }
  .example-queries > span {
    display: none;
  }
}
</style>
