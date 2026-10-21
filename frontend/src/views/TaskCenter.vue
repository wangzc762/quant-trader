<template>
  <div>
    <div class="page-header">
      <div>
        <div class="page-title">SCHEDULER</div>
        <div class="page-subtitle">任务中心 · 调度状态、下一次执行、运行历史与失败原因</div>
      </div>
      <div style="display:flex;gap:8px">
        <button v-if="canOfferAdmin" class="btn btn-ghost"
                :class="{ 'btn-active': adminMode }" @click="toggleAdminMode">
          {{ adminMode ? '退出管理' : '管理模式' }}
        </button>
        <button class="btn btn-ghost" @click="loadAll" :disabled="loading">
          {{ loading ? '加载中…' : '↻ 刷新' }}
        </button>
      </div>
    </div>

    <!-- 管理认证（规格书 §7.3）：Token 只存内存，刷新即失效 -->
    <div v-if="canOfferAdmin" class="card" style="margin-bottom:14px">
      <div class="card-header">
        管理模式
        <span class="status-chip" :class="adminMode ? 'succeeded' : 'none'">
          {{ adminMode ? '已进入' : '未进入' }}
        </span>
      </div>
      <div class="admin-panel">
        <p class="admin-hint">
          管理操作需要 Bearer Token。Token <b>只保存在本页内存</b>，
          不写入 localStorage / sessionStorage / Cookie / URL，刷新页面后需重新输入。
        </p>
        <div v-if="adminMode" class="admin-row">
          <input class="admin-token" type="password" v-model="adminToken"
                 placeholder="粘贴管理 Token" autocomplete="off"
                 @keyup.enter="loadAll" />
          <button class="btn btn-ghost btn-xs" @click="loadAll"
                  :disabled="!adminToken">应用</button>
          <button class="btn btn-ghost btn-xs" @click="clearToken">清除</button>
        </div>
        <p class="admin-hint" v-if="!httpsOk">
          ⚠️ 当前连接不安全（非 HTTPS）。管理写操作已隐藏，
          请使用服务器本机 CLI：<code>python -m backend.jobs run &lt;job_id&gt; --dry-run</code>
        </p>
      </div>
    </div>

    <!-- 非安全连接提示（无条件显示，不依赖管理开关）-->
    <div v-if="!httpsOk && status.admin_api_enabled" class="card"
         style="margin-bottom:14px">
      <div class="sched-policy">
        🔒 当前通过 HTTP 访问，未配置 HTTPS 前不允许在浏览器使用管理 Token。
        请改用服务器本机 CLI。
      </div>
    </div>

    <!-- 调度器状态 -->
    <div class="card" style="margin-bottom:14px">
      <div class="card-header">
        调度器状态
        <span class="num" style="color:var(--text-dim)">{{ status.server_time || '—' }}</span>
      </div>
      <div class="sched-status-grid">
        <div class="sched-stat">
          <div class="sched-stat-label">领导实例</div>
          <div class="sched-stat-value">
            <span class="dot" :class="leaderActive ? 'ok' : 'bad'"></span>
            {{ leaderActive ? '持有中' : '未持有' }}
          </div>
          <div class="sched-stat-sub num">{{ status.leader?.owner_id || '—' }}</div>
        </div>
        <div class="sched-stat">
          <div class="sched-stat-label">时区</div>
          <div class="sched-stat-value num">{{ status.timezone || '—' }}</div>
          <div class="sched-stat-sub">固定上海时区</div>
        </div>
        <div class="sched-stat">
          <div class="sched-stat-label">代码版本</div>
          <div class="sched-stat-value num">{{ status.code_version || '—' }}</div>
          <div class="sched-stat-sub">台账 v{{ status.ledger_schema_version ?? '—' }}</div>
        </div>
        <div class="sched-stat">
          <div class="sched-stat-label">运行中</div>
          <div class="sched-stat-value num">{{ status.running_runs ?? 0 }}</div>
          <div class="sched-stat-sub">共 {{ status.job_count ?? 0 }} 个任务</div>
        </div>
        <div class="sched-stat">
          <div class="sched-stat-label">依赖健康</div>
          <div class="sched-stat-value">
            <span class="dot" :class="depOk ? 'ok' : 'warn'"></span>
            {{ depLabel }}
          </div>
          <div class="sched-stat-sub num">{{ depSummary }}</div>
        </div>
      </div>
      <div class="sched-policy">⚑ {{ status.execution_policy || '实盘任务只分析，不自动成交' }}</div>
    </div>

    <!-- 告警（规格书 §10.3）-->
    <div class="card" style="margin-bottom:14px" v-if="alerts.length">
      <div class="card-header">
        告警 <span class="num" style="color:var(--text-dim)">{{ alerts.length }}</span>
      </div>
      <div class="alert-list">
        <div v-for="a in alerts" :key="a.key" class="alert-item" :class="a.severity">
          <span class="alert-sev">{{ sevMark(a.severity) }}</span>
          <div class="alert-body">
            <div class="alert-title">{{ a.title }}</div>
            <div class="alert-detail">{{ a.detail }}</div>
            <div class="alert-time num">{{ fmtTime(a.created_at) }}</div>
          </div>
        </div>
      </div>
    </div>

    <!-- 任务清单 -->
    <div class="card" style="margin-bottom:14px">
      <div class="card-header">
        任务计划 <span class="num" style="color:var(--text-dim)">{{ jobs.length }}</span>
      </div>
      <div class="table-wrap">
        <table class="data-table sched-table">
          <thead>
            <tr>
              <th>任务</th>
              <th>模式</th>
              <th>计划</th>
              <th>下一次执行</th>
              <th>最近一次</th>
              <th>启用</th>
              <th v-if="adminEnabled">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="j in jobs" :key="j.job_id">
              <td>
                <div class="job-name">{{ j.description || j.job_id }}</div>
                <div class="job-id num">{{ j.job_id }}</div>
              </td>
              <td>
                <span class="mode-chip" :class="j.mode">{{ modeLabel(j.mode) }}</span>
              </td>
              <td class="num sched-hint">{{ j.schedule_hint || '—' }}</td>
              <td class="num">
                <span v-if="j.paused" class="job-id">已暂停自动排期</span>
                <span v-else>{{ fmtTime(j.next_run_time) }}</span>
              </td>
              <td>
                <span v-if="j.last_run" class="status-chip" :class="j.last_run.status">
                  {{ statusLabel(j.last_run.status) }}
                </span>
                <span v-else class="status-chip none">无记录</span>
                <div v-if="j.last_run" class="job-id num">
                  {{ fmtTime(j.last_run.started_at) }}
                </div>
              </td>
              <td>
                <span class="dot" :class="j.paused ? 'off' : (j.enabled ? 'ok' : 'off')"></span>
                {{ j.paused ? '暂停' : (j.enabled ? '启用' : '停用') }}
              </td>
              <td v-if="adminEnabled">
                <button class="btn btn-ghost btn-xs" :disabled="busy === j.job_id"
                        @click="trigger(j)">
                  {{ busy === j.job_id ? '…' : 'dry-run' }}
                </button>
                <button class="btn btn-ghost btn-xs" :disabled="busy === j.job_id"
                        @click="toggle(j)">
                  {{ j.enabled ? '停用' : '启用' }}
                </button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 运行历史 -->
    <div class="card">
      <div class="card-header">
        运行历史
        <span style="display:flex;gap:6px">
          <button v-for="f in statusFilters" :key="f.key"
                  class="level-chip" :class="{ on: statusFilter === f.key }"
                  @click="setFilter(f.key)">
            {{ f.label }}
            <b class="num" v-if="f.key">{{ counts[f.key] || 0 }}</b>
          </button>
        </span>
      </div>

      <div class="table-wrap">
        <table class="data-table sched-table">
          <thead>
            <tr>
              <th>开始时间</th>
              <th>任务</th>
              <th>触发</th>
              <th>状态</th>
              <th>耗时</th>
              <th>阶段</th>
            </tr>
          </thead>
          <tbody>
            <template v-for="r in runs" :key="r.run_id">
              <tr class="run-row" @click="toggleRun(r.run_id)">
                <td class="num">{{ fmtTime(r.started_at) }}</td>
                <td>
                  <div class="job-name">{{ jobName(r.job_id) }}</div>
                  <div class="job-id num">{{ r.job_id }}</div>
                </td>
                <td class="num">{{ triggerLabel(r.trigger_type) }}</td>
                <td>
                  <span class="status-chip" :class="r.status">{{ statusLabel(r.status) }}</span>
                </td>
                <td class="num">{{ r.duration_ms != null ? r.duration_ms + ' ms' : '—' }}</td>
                <td class="num stage-cell">{{ stageSummary(r) }}</td>
              </tr>
              <tr v-if="expanded === r.run_id" class="detail-row">
                <td colspan="6">
                  <div class="run-detail">
                    <div class="detail-meta num">
                      run_id: {{ r.run_id }} · occurrence: {{ r.occurrence_key }}
                      <span v-if="r.code_version"> · 版本 {{ r.code_version }}</span>
                    </div>
                    <div v-if="r.error_message" class="detail-error">
                      <b>{{ r.error_type }}</b>: {{ r.error_message }}
                    </div>
                    <div v-if="detailStages(r).length" class="stage-list">
                      <div v-for="s in detailStages(r)" :key="s.name" class="stage-item">
                        <span class="status-chip" :class="s.status">{{ statusLabel(s.status) }}</span>
                        <span class="stage-name">{{ s.name }}</span>
                        <span v-if="s.error" class="stage-err">{{ s.error }}</span>
                      </div>
                    </div>
                    <div v-if="detailEvents(r.run_id).length" class="event-list">
                      <div v-for="(e, i) in detailEvents(r.run_id)" :key="i" class="event-item num">
                        <span class="event-time">{{ (e.created_at || '').slice(11, 19) }}</span>
                        <span class="event-stage">{{ e.stage }}</span>
                        <span class="event-msg">{{ e.message }}</span>
                      </div>
                    </div>
                  </div>
                </td>
              </tr>
            </template>
          </tbody>
        </table>
      </div>

      <div v-if="!runs.length" class="empty-state" style="padding:32px 16px">
        <div class="empty-icon">◷</div>
        暂无运行记录<br/>
        <small style="letter-spacing:0">
          任务由 quant-scheduler 定时触发，或在本机执行
          <code>python -m backend.jobs run &lt;job_id&gt; --dry-run</code>
        </small>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { api } from '../api'
import { useToastStore } from '../stores/toast'

const toast = useToastStore()

const status    = ref({})
const jobs      = ref([])
const runs      = ref([])
const counts    = ref({})
const alerts    = ref([])

// ── 管理模式（规格书 §7.3）────────────────────────────────────────────────
// Token 只存内存（ref），不写 localStorage / sessionStorage / Cookie / URL。
const adminMode  = ref(false)
const adminToken = ref('')

/** 当前是否通过安全入口访问。HTTP 下禁止在浏览器使用 Token。 */
const httpsOk = computed(() =>
  location.protocol === 'https:' || ['localhost', '127.0.0.1'].includes(location.hostname))

/** 是否展示管理入口：后端声明启用 + 安全连接。 */
const canOfferAdmin = computed(() => !!status.value.admin_api_enabled && httpsOk.value)

/** 真正显示写操作按钮：还需用户主动进入管理模式且 Token 在内存中。 */
const adminEnabled = computed(() =>
  canOfferAdmin.value && adminMode.value && !!adminToken.value.trim())

function toggleAdminMode () {
  adminMode.value = !adminMode.value
  if (!adminMode.value) adminToken.value = ''   // 退出即清空内存中的 Token
}

function clearToken () {
  adminToken.value = ''
}

function authHeaders () {
  const t = adminToken.value.trim()
  return t ? { Authorization: `Bearer ${t}` } : {}
}
const loading   = ref(false)
const busy      = ref('')
const statusFilter = ref('')
const expanded  = ref('')
const details   = ref({})

const statusFilters = [
  { key: '',          label: '全部' },
  { key: 'succeeded', label: '成功' },
  { key: 'partial',   label: '部分成功' },
  { key: 'failed',    label: '失败' },
  { key: 'skipped',   label: '跳过' },
]

const leaderActive = computed(() => !!status.value.leader?.active)
const depOk        = computed(() => status.value.dependency_status === 'ok')
const depLabel     = computed(() => ({
  ok: '正常', degraded: '降级', unavailable: '不可用', unknown: '未知',
}[status.value.dependency_status] || '未知'))
const depSummary = computed(() => {
  const d = status.value.dependencies || {}
  const names = Object.keys(d)
  if (!names.length) return '—'
  return names.map(n => `${n}:${d[n].ok ? '✓' : '✗'}`).join(' ')
})

const STATUS_LABEL = {
  succeeded: '成功', partial: '部分成功', failed: '失败',
  skipped: '跳过', running: '运行中', pending: '等待',
  dry_run: '试运行',
}
const statusLabel = s => STATUS_LABEL[s] || s || '—'
const modeLabel = m => ({ sim: '模拟', real: '实盘', system: '系统' }[m] || m)
const triggerLabel = t => ({ schedule: '计划', manual: '手动', recovery: '恢复' }[t] || t || '—')
const sevMark = s => ({ critical: '🔴', warning: '🟠', info: '🔵' }[s] || '•')

function fmtTime (t) {
  if (!t) return '—'
  try {
    const d = new Date(t)
    if (isNaN(d.getTime())) return String(t).slice(0, 19).replace('T', ' ')
    const p = n => String(n).padStart(2, '0')
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} `
         + `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`
  } catch { return String(t) }
}

function jobName (id) {
  return jobs.value.find(j => j.job_id === id)?.description || id
}

function detailStages (r) {
  const summary = details.value[r.run_id]?.summary || r.summary || {}
  const stages = summary.stages || {}
  const list = Object.entries(stages).map(([name, info]) => ({
    name, status: info?.status, error: info?.error,
  }))
  if (list.length) return list
  // daily_report 这类任务没有 stages，只有「每个子任务的结果」——
  // 展开时同样要能看出是哪一个环节出问题。
  const jobs = summary.jobs
  if (jobs && typeof jobs === 'object') {
    return Object.entries(jobs).map(([name, info]) => ({
      name,
      status: typeof info === 'string' ? info : info?.status,
      error: typeof info === 'object' ? info?.detail || info?.error : undefined,
    }))
  }
  return []
}

function stageSummary (r) {
  if (r.summary?.brief) return r.summary.brief
  const stages = r.summary?.stages
  if (!stages) return '—'
  const list = Object.values(stages)
  const bad = list.filter(s => s?.status === 'failed').length
  return bad ? `${list.length} 阶段 / ${bad} 失败` : `${list.length} 阶段`
}

const detailEvents = runId => details.value[runId]?.events || []

async function loadAll () {
  loading.value = true
  try {
    const [st, jb, rn, al] = await Promise.all([
      api.getSchedulerStatus(),
      api.getSchedulerJobs(),
      api.getSchedulerRuns({ limit: 30, ...(statusFilter.value ? { status: statusFilter.value } : {}) }),
      api.getSchedulerAlerts(),
    ])
    status.value = st.data
    jobs.value   = jb.data.jobs || []
    runs.value   = rn.data.runs || []
    counts.value = rn.data.counts_by_status || {}
    alerts.value = al.data.active || []
  } catch (e) {
    toast?.error?.('加载调度信息失败：' + (e?.response?.data?.detail || e.message))
  } finally {
    loading.value = false
  }
}

async function setFilter (key) {
  statusFilter.value = key
  const rn = await api.getSchedulerRuns({
    limit: 30, ...(key ? { status: key } : {}),
  })
  runs.value   = rn.data.runs || []
  counts.value = rn.data.counts_by_status || {}
}

async function toggleRun (runId) {
  if (expanded.value === runId) { expanded.value = ''; return }
  expanded.value = runId
  if (!details.value[runId]) {
    try {
      const r = await api.getSchedulerRun(runId)
      details.value = { ...details.value, [runId]: r.data }
    } catch { /* 详情拉不到不影响列表展示 */ }
  }
}

async function trigger (job) {
  if (!adminEnabled.value) {
    toast?.error?.('请先进入管理模式并填入 Token')
    return
  }
  busy.value = job.job_id
  try {
    const r = await api.triggerSchedulerJob(job.job_id, true,
                                            { headers: authHeaders() })
    toast?.success?.(`${job.job_id} 试运行完成：${statusLabel(r.data.status)}`)
    await loadAll()
  } catch (e) {
    toast?.error?.(e?.response?.data?.detail || '触发失败')
  } finally {
    busy.value = ''
  }
}

async function toggle (job) {
  if (!adminEnabled.value) {
    toast?.error?.('请先进入管理模式并填入 Token')
    return
  }
  busy.value = job.job_id
  try {
    const opts = { headers: authHeaders() }
    if (job.enabled) await api.disableSchedulerJob(job.job_id, opts)
    else             await api.enableSchedulerJob(job.job_id, opts)
    await loadAll()
  } catch (e) {
    toast?.error?.(e?.response?.data?.detail || '操作失败')
  } finally {
    busy.value = ''
  }
}

let timer = null
onMounted(() => {
  loadAll()
  timer = setInterval(loadAll, 30000)
})
onUnmounted(() => { if (timer) clearInterval(timer) })
</script>

<style scoped>
.sched-status-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 12px;
  padding: 12px 14px;
}
.sched-stat-label { font-size: 11px; color: var(--text-dim); letter-spacing: .06em; }
.sched-stat-value { font-size: 15px; margin-top: 3px; display: flex; align-items: center; gap: 6px; }
.sched-stat-sub { font-size: 11px; color: var(--text-dim); margin-top: 2px; }

.sched-policy {
  margin: 0 14px 12px;
  padding: 7px 10px;
  font-size: 12px;
  border-radius: 4px;
  background: rgba(255, 176, 32, .10);
  border: 1px solid rgba(255, 176, 32, .28);
  color: var(--text, inherit);
}

.dot {
  width: 8px; height: 8px; border-radius: 50%; display: inline-block;
  background: var(--text-dim);
}
.dot.ok   { background: #22c55e; }
.dot.bad  { background: #ef4444; }
.dot.warn { background: #f59e0b; }
.dot.off  { background: #6b7280; }

.table-wrap { overflow-x: auto; }
.sched-table { width: 100%; }
.sched-hint { white-space: nowrap; }
.job-name { font-size: 13px; }
.job-id { font-size: 11px; color: var(--text-dim); }

.mode-chip, .status-chip {
  display: inline-block; padding: 1px 7px; border-radius: 3px;
  font-size: 11px; white-space: nowrap;
}
.mode-chip.sim    { background: rgba(59,130,246,.16); }
.mode-chip.real   { background: rgba(239,68,68,.16); }
.mode-chip.system { background: rgba(148,163,184,.16); }

/* 四种终态必须视觉可区分 —— 不能用单一绿色掩盖部分失败（§9.2） */
.status-chip.succeeded { background: rgba(34,197,94,.18);  color: #22c55e; }
.status-chip.partial   { background: rgba(245,158,11,.20); color: #f59e0b; }
.status-chip.failed    { background: rgba(239,68,68,.20);  color: #ef4444; }
.status-chip.skipped   { background: rgba(148,163,184,.16); color: #94a3b8; }
.status-chip.running   { background: rgba(59,130,246,.20); color: #3b82f6; }
.status-chip.dry_run   { background: rgba(168,85,247,.18); color: #a855f7; }
.status-chip.none      { background: rgba(148,163,184,.10); color: var(--text-dim); }

.run-row { cursor: pointer; }
.run-row:hover { background: rgba(148,163,184,.06); }
.stage-cell { font-size: 11px; color: var(--text-dim); }

.detail-row td { background: rgba(148,163,184,.05); }
.run-detail { padding: 8px 4px; font-size: 12px; }
.detail-meta { color: var(--text-dim); font-size: 11px; margin-bottom: 6px; }
.detail-error {
  color: #ef4444; background: rgba(239,68,68,.08);
  padding: 6px 8px; border-radius: 4px; margin-bottom: 6px;
  word-break: break-all;
}
.stage-list { display: flex; flex-direction: column; gap: 4px; margin-bottom: 6px; }
.stage-item { display: flex; align-items: center; gap: 8px; }
.stage-name { min-width: 110px; }
.stage-err { color: #ef4444; font-size: 11px; }

.event-list {
  border-top: 1px dashed rgba(148,163,184,.25);
  padding-top: 6px; display: flex; flex-direction: column; gap: 2px;
}
.event-item { display: flex; gap: 10px; font-size: 11px; }
.event-time { color: var(--text-dim); }
.event-stage { min-width: 70px; color: var(--text-dim); }
.event-msg { flex: 1; word-break: break-all; }

.btn-xs { padding: 2px 8px; font-size: 11px; }

/* 管理模式（规格书 §7.3）：Token 只存内存 */
.admin-panel { padding: 10px 14px; }
.admin-hint { font-size: 12px; color: var(--text-dim); margin: 0 0 8px; line-height: 1.6; }
.admin-row { display: flex; gap: 8px; align-items: center; }
.admin-token {
  flex: 1; max-width: 420px; padding: 5px 10px; font-size: 12px;
  border-radius: 4px; border: 1px solid rgba(148,163,184,.35);
  background: transparent; color: var(--text, inherit);
}
.btn-active { border-color: #f59e0b !important; color: #f59e0b !important; }

/* 告警（§10.3）：按严重度着色，避免与任务状态混淆 */
.alert-list { display: flex; flex-direction: column; gap: 8px; padding: 12px 14px; }
.alert-item {
  display: flex; gap: 10px; padding: 10px 12px; border-radius: 6px;
  border-left: 4px solid #888; background: rgba(148,163,184,.08);
}
.alert-item.critical { border-left-color: #ef4444; background: rgba(239,68,68,.08); }
.alert-item.warning  { border-left-color: #f59e0b; background: rgba(245,158,11,.08); }
.alert-item.info     { border-left-color: #3b82f6; background: rgba(59,130,246,.08); }
.alert-sev { font-size: 15px; line-height: 1.2; }
.alert-body { flex: 1; }
.alert-title { font-size: 13px; font-weight: 600; }
.alert-detail { font-size: 12px; color: var(--text-dim); margin-top: 3px; word-break: break-all; }
.alert-time { font-size: 11px; color: var(--text-dim); margin-top: 3px; }

.empty-state { text-align: center; color: var(--text-dim); }
.empty-icon { font-size: 26px; margin-bottom: 6px; }
</style>
