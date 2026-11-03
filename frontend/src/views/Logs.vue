<template>
  <div>
    <div class="page-header">
      <div>
        <div class="page-title">日志<span class="page-kicker">LOGS</span></div>
        <div class="page-subtitle">分析日志 · 每次分析的完整控制台输出</div>
      </div>
      <div style="display:flex;gap:8px">
        <button class="btn btn-ghost" @click="loadRuns">↻ 刷新</button>
        <button class="btn btn-ghost" @click="clearAll" :disabled="!runs.length">清空历史</button>
      </div>
    </div>

    <div class="logs-grid">
      <!-- 运行列表 -->
      <div class="card runs-card">
        <div class="card-header">分析记录 <span class="num" style="color:var(--qt-text-2)">{{ runs.length }}</span></div>
        <div class="runs-list" v-if="runs.length">
          <div v-for="r in runs" :key="r.run_id" class="run-item"
               :class="{ active: r.run_id === selectedId }" @click="selectRun(r.run_id)">
            <div class="run-top">
              <span style="display:flex;gap:5px;align-items:center">
                <span class="run-mode" :class="r.mode">{{ r.mode === 'real' ? '实盘' : '模拟' }}</span>
                <span class="run-stage">{{ stageLabel(r.stage) }}</span>
              </span>
              <span class="run-status" :class="r.status">
                <span v-if="r.status === 'running'" class="live-dot"></span>
                {{ statusLabel(r.status) }}
              </span>
            </div>
            <div class="run-time num">{{ r.started_at }}</div>
            <div class="run-meta num">
              {{ r.trigger === 'manual' ? '手动触发' : '自动调度' }} · {{ r.total_lines || 0 }} 行
              <span v-if="r.finished_at"> · {{ duration(r) }}</span>
            </div>
          </div>
        </div>
        <div v-else-if="runsErr" class="empty-state state-error" role="alert" style="padding:32px 16px">
          <p class="empty-title">分析记录加载失败</p>
          <p class="empty-hint state-error-msg" :title="runsErr">{{ runsErr }}</p>
          <button class="btn btn-ghost btn-sm" @click="loadRuns">重试</button>
        </div>
        <div v-else class="empty-state" style="padding:32px 16px">
          <div class="empty-icon">≣</div>
          暂无分析记录<br/><small style="letter-spacing:0">触发一次 AI 分析后这里会出现日志</small>
        </div>
      </div>

      <!-- 控制台 -->
      <div class="card console-card">
        <div class="card-header console-toolbar">
          <div class="toolbar-left">
            <span v-for="lv in levels" :key="lv.key" class="level-chip"
                  :class="[lv.key.toLowerCase(), { on: levelFilter === lv.key }]"
                  @click="levelFilter = levelFilter === lv.key ? '' : lv.key">
              {{ lv.label }}<b class="num" v-if="lv.key">{{ levelCounts[lv.key] || 0 }}</b>
            </span>
          </div>
          <div class="toolbar-right">
            <div class="search-wrap">
              <input class="console-search" v-model="search" placeholder="搜索日志..."
                     aria-label="搜索日志"
                     @keydown.enter.prevent="onSearchEnter" />
              <span v-if="search.trim()" class="search-count num">
                <template v-if="hitLines.length">第 {{ hitPos + 1 }} / 共 {{ hitLines.length }} 处</template>
                <template v-else>共 0 处</template>
              </span>
              <button type="button" class="search-nav" aria-label="上一处命中" title="上一处命中"
                      :disabled="!hitLines.length" @click="jumpHit(-1)">↑</button>
              <button type="button" class="search-nav" aria-label="下一处命中" title="下一处命中"
                      :disabled="!hitLines.length" @click="jumpHit(1)">↓</button>
            </div>
            <label class="auto-scroll" data-tip="有新日志时自动滚到底部">
              <input type="checkbox" v-model="autoScroll" /> 自动滚动
            </label>
          </div>
        </div>

        <!-- 搜索有词却 0 命中：先解释「渲染窗口只覆盖最近 N 行」，再区分是不是真的没有。
             整行占满卡片宽度、可换行，窄屏不撑宽布局 -->
        <div v-if="searchMiss" class="search-miss">
          <template v-if="hiddenCount > 0">
            <span class="search-miss-text">
              当前只搜索最近 <span class="num search-miss-n">{{ renderLimit }}</span> 行，更早的
              <span class="num search-miss-n">{{ hiddenCount }}</span> 行还没加载
            </span>
            <button type="button" class="load-earlier"
                    :title="`向上加载更早的 ${nextChunk} 行日志`" @click="loadEarlier">载入更早的行</button>
          </template>
          <span v-else class="search-miss-text">
            当前运行里没有匹配<span class="search-miss-q">「{{ searchQuery }}」</span>
          </span>
        </div>

        <div class="console" ref="consoleEl" @scroll="onScroll">
          <template v-if="selectedId && displayLines.length">
            <div class="console-notice">
              <span class="notice-text">
                已显示最近 {{ displayLines.length }} / 共 {{ filteredLines.length }} 行
              </span>
              <!-- 只在还有更早的行时才出现；每点一次窗口扩大一页 -->
              <button v-if="hiddenCount > 0" type="button" class="load-earlier"
                      :title="`向上加载更早的 ${nextChunk} 行日志`" @click="loadEarlier">
                载入更早 {{ nextChunk }} 行
              </button>
            </div>
            <div v-for="(l, i) in displayLines" :key="i" class="log-line" :data-i="i"
                 :class="[l.level.toLowerCase(), { 'hit-current': hitLines[hitPos] === i }]">
              <template v-if="l.parsed">
                <span class="l-time">{{ l.time }}</span>
                <span class="l-level" :class="l.level.toLowerCase()">{{ l.level }}</span>
                <span class="l-name">{{ l.name }}</span>
                <span class="l-msg"><template v-for="(seg, si) in highlightSegments(l.msg)" :key="si"><mark v-if="seg.hit" class="hl">{{ seg.t }}</mark><template v-else>{{ seg.t }}</template></template></span>
              </template>
              <span v-else class="l-raw"><template v-for="(seg, si) in highlightSegments(l.raw)" :key="si"><mark v-if="seg.hit" class="hl">{{ seg.t }}</mark><template v-else>{{ seg.t }}</template></template></span>
            </div>
            <div v-if="isRunning" class="log-line cursor-line">
              <span class="blink-cursor">▌</span>
              <span class="l-time" style="margin-left:6px">运行中，实时跟踪...</span>
            </div>
          </template>
          <div v-else-if="selectedId && loading" class="console-empty">加载日志中...</div>
          <!-- 搜索把视图筛空时不说「暂无日志输出」，否则会和上方的 0 命中说明互相矛盾 -->
          <div v-else-if="selectedId" class="console-empty">
            {{ searchMiss ? '没有匹配的日志' : '该次运行暂无日志输出' }}
          </div>
          <div v-else class="console-empty">← 选择左侧一次分析记录查看日志</div>
        </div>

        <div class="console-status num">
          <span v-if="selectedRun">
            {{ selectedRun.mode === 'real' ? '实盘' : '模拟' }} · {{ selectedRun.started_at }}
            <span v-if="selectedRun.status === 'running'" class="c-live"> ● LIVE</span>
          </span>
          <span>{{ filteredLines.length }} / {{ allLines.length }} 行</span>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onUnmounted, nextTick, watch } from 'vue'
import { api } from '../api'
import { errBrief } from '../utils/errors.js'

const PAGE_SIZE = 1500   // 每页行数：首屏只渲染最近一页，「载入更早」每次再加一页

const runs       = ref([])
const runsErr    = ref('')      // 列表请求失败的原因；非空时左侧显示错误态而不是空态
const selectedId = ref(null)
const allLines   = ref([])      // 解析后的行对象
const lastSeq    = ref(-1)
const pendingLen = ref(0)       // 上次轮询返回的缓冲行数（增量替换用）
const loading    = ref(false)
const search     = ref('')
const levelFilter = ref('')
const autoScroll = ref(true)
const consoleEl  = ref(null)
const renderLimit = ref(PAGE_SIZE)  // 渲染窗口的行数上限 = 已载入页数 × PAGE_SIZE
const hitIndex   = ref(0)       // 当前命中在 hitLines 中的下标（displayLines 的行号）

let tailTimer = null
let listTimer = null

const levels = [
  { key: '',        label: '全部' },
  { key: 'INFO',    label: 'INFO' },
  { key: 'WARNING', label: 'WARN' },
  { key: 'ERROR',   label: 'ERROR' },
]

const selectedRun = computed(() => runs.value.find(r => r.run_id === selectedId.value))
const isRunning   = computed(() => selectedRun.value?.status === 'running')

const levelCounts = computed(() => {
  const c = {}
  for (const l of allLines.value) c[l.level] = (c[l.level] || 0) + 1
  return c
})

const filteredLines = computed(() => {
  let lines = allLines.value
  if (levelFilter.value) lines = lines.filter(l => l.level === levelFilter.value)
  if (search.value.trim()) {
    const q = search.value.trim().toLowerCase()
    lines = lines.filter(l => l.raw.toLowerCase().includes(q))
  }
  return lines
})

/* 渲染窗口：默认最近一页，点「载入更早」后窗口变大（旧行插在顶部） */
const displayLines = computed(() => filteredLines.value.slice(-renderLimit.value))
const hiddenCount  = computed(() => Math.max(filteredLines.value.length - renderLimit.value, 0))
/** 下一次「载入更早」实际会补进来的行数（不足一页时给真实数量，避免按钮文案虚标） */
const nextChunk    = computed(() => Math.min(PAGE_SIZE, hiddenCount.value))

/* ---------- 搜索高亮 / 命中计数 / 跳转 ---------- */
const searchQuery = computed(() => search.value.trim())

/** 按字面量匹配：转义正则元字符（搜索 "("、"[0]" 等不会抛错或误匹配） */
function escapeRegExp(s) {
  return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

const searchRe = computed(() => {
  const q = searchQuery.value
  // gi：既忽略大小写又便于逐段切分；每次使用前重置 lastIndex
  return q ? new RegExp(escapeRegExp(q), 'gi') : null
})

/** 参与高亮的正文：解析行只高亮 msg（保持时间/级别/模块分列不动），原始行高亮 raw */
function lineBody(l) {
  return l.parsed ? (l.msg || '') : (l.raw || '')
}

/** 命中行下标（相对 displayLines）——计数与跳转都以它为准，保证“第 n / 共 m 处”和跳转一致 */
const hitLines = computed(() => {
  const needle = searchQuery.value.toLowerCase()
  if (!needle) return []
  const lines = displayLines.value
  const out = []
  for (let i = 0; i < lines.length; i++) {
    // 与 filteredLines 同一口径：时间/级别/正文都算匹配。
    // 否则搜「ERROR」会先筛出级别为 ERROR 的行、这里却算 0 处，两边自相矛盾。
    const l = lines[i]
    const text = (l.parsed ? '' : '') + (l.raw || '') + ' ' + lineBody(l)
    if (text.toLowerCase().includes(needle)) out.push(i)
  }
  return out
})

/** 当前聚焦命中位置：日志滚动导致命中集合变化时收敛到有效范围，避免越界/跑飞 */
const hitPos = computed(() => {
  const n = hitLines.value.length
  if (!n) return 0
  return Math.min(Math.max(hitIndex.value, 0), n - 1)
})

/**
 * 搜索有词却 0 命中：不能只显示「共 0 处」，否则分不清是窗口没覆盖到还是真的没有。
 * 命中扫描只覆盖 displayLines（= filteredLines 的最近 renderLimit 行），
 * 因此用 hiddenCount（= filteredLines.length - renderLimit）判断窗口是否被截断。
 * 未选中运行 / 还没有日志时不提示，避免把「还没加载」误报成「没有匹配」。
 */
const searchMiss = computed(() => (
  !!selectedId.value && allLines.value.length > 0 &&
  !!searchQuery.value && hitLines.value.length === 0
))

/**
 * 把一行文本按命中切成 [{ t, hit }]，模板用 v-for 渲染纯文本与 <mark>。
 * 不走 v-html，日志内容里的 <script>/<img onerror> 只会作为文本渲染（防 XSS）。
 */
function highlightSegments(text) {
  const re = searchRe.value
  if (!re || !text) return [{ t: text || '', hit: false }]
  const segs = []
  let last = 0
  let m
  re.lastIndex = 0
  while ((m = re.exec(text)) !== null) {
    if (m[0].length === 0) { re.lastIndex++; continue }   // 空匹配兜底，避免死循环
    if (m.index > last) segs.push({ t: text.slice(last, m.index), hit: false })
    segs.push({ t: m[0], hit: true })
    last = m.index + m[0].length
  }
  if (last < text.length) segs.push({ t: text.slice(last), hit: false })
  return segs.length ? segs : [{ t: text, hit: false }]
}

/** 回车 = 下一处，Shift+回车 = 上一处 */
function onSearchEnter(e) {
  if (e.isComposing) return          // 中文输入法选词时的回车不跳转
  jumpHit(e.shiftKey ? -1 : 1)
}

function jumpHit(dir) {
  const hits = hitLines.value
  if (!hits.length) return
  const n = hits.length
  hitIndex.value = ((hitPos.value + dir) % n + n) % n   // 循环跳转
  scrollToHit(hits[hitIndex.value])
}

function scrollToHit(idx) {
  nextTick(() => {
    const box = consoleEl.value
    if (!box) return
    const el = box.querySelector(`.log-line[data-i="${idx}"]`)
    // 即时定位：smooth 在长列表里要跑 1 秒以上，翻找命中时体感像卡住
    if (el) el.scrollIntoView({ block: 'center', behavior: 'auto' })
  })
}

/**
 * 载入更早：窗口放大一页，新增的都是当前位置上方的旧行。
 * keep-scroll：点之前记下 scrollHeight / scrollTop，DOM 更新后把 scrollTop 补上高度差，
 * 视口里的内容原地不动（既不跳底部，也不因为顶部插入而行跳动）。
 * 前提是 .console 上设了 overflow-anchor:none，免得浏览器自带的滚动锚定再补一次。
 */
function loadEarlier() {
  if (hiddenCount.value <= 0) return
  const box = consoleEl.value
  const prevHeight = box ? box.scrollHeight : 0
  const prevTop = box ? box.scrollTop : 0
  // 搜索聚焦中的命中行：记下它在 filteredLines 中的绝对下标，窗口变大后仍指向同一行
  const absHit = (searchQuery.value && hitLines.value.length)
    ? filteredLines.value.length - displayLines.value.length + hitLines.value[hitPos.value]
    : null
  renderLimit.value += PAGE_SIZE
  nextTick(() => {
    const el = consoleEl.value
    if (el) {
      const target = prevTop + (el.scrollHeight - prevHeight)
      const maxTop = Math.max(el.scrollHeight - el.clientHeight, 0)
      el.scrollTop = Math.min(Math.max(target, 0), maxTop)
    }
    if (absHit !== null) {
      // 旧行插在顶部，原有命中整体后移；命中总数会变，但高亮不该换到别处
      const offset = filteredLines.value.length - displayLines.value.length
      const idx = hitLines.value.indexOf(absHit - offset)
      if (idx >= 0) hitIndex.value = idx
    }
  })
}


onMounted(async () => {
  await loadRuns()
  // 优先选中运行中的任务，否则选最新一条
  const running = runs.value.find(r => r.status === 'running')
  if (running) selectRun(running.run_id)
  else if (runs.value.length) selectRun(runs.value[0].run_id)
  listTimer = setInterval(refreshList, 8000)
})

onUnmounted(() => {
  clearInterval(tailTimer)
  clearInterval(listTimer)
})

async function loadRuns() {
  try {
    runs.value = (await api.getLogRuns(50)).data || []
    runsErr.value = ''            // 成功必须清掉上次的失败态，否则重试成功后仍停在错误页
  } catch (e) {
    runsErr.value = errBrief(e)
    runs.value = []               // 列表清空，交给模板的错误态说明原因（避免旧的「0 条」误导）
  }
}

async function refreshList() {
  const prevIds = new Set(runs.value.map(r => r.run_id))
  await loadRuns()
  // 出现新的运行中任务且用户停留在旧记录 → 自动切换跟踪
  const fresh = runs.value.find(r => r.status === 'running' && !prevIds.has(r.run_id))
  if (fresh) selectRun(fresh.run_id)
}

function selectRun(runId) {
  if (selectedId.value === runId) return
  clearInterval(tailTimer)
  selectedId.value = runId
  renderLimit.value = PAGE_SIZE   // 切换/新选中运行：回到「默认只看最近一页」
  allLines.value = []
  lastSeq.value = -1
  pendingLen.value = 0
  loading.value = true
  fetchLogs(true).then(() => {
    loading.value = false
    if (isRunning.value) tailTimer = setInterval(fetchLogs, 2000)
  })
}

async function fetchLogs(initial = false) {
  const runId = selectedId.value
  if (!runId) return
  try {
    const res = await api.getLogRun(runId, lastSeq.value)
    if (selectedId.value !== runId) return   // 期间切换了选择
    const d = res.data
    // 移除上一轮的缓冲行（它们可能已被固化进新块）
    if (pendingLen.value > 0) {
      allLines.value = allLines.value.slice(0, allLines.value.length - pendingLen.value)
      pendingLen.value = 0
    }
    for (const c of d.chunks || []) appendLines(c.lines)
    lastSeq.value = d.last_seq
    if (d.pending?.length) {
      appendLines(d.pending)
      pendingLen.value = countParsed(d.pending)
    }
    // 更新列表中该运行的状态
    const idx = runs.value.findIndex(r => r.run_id === runId)
    if (idx >= 0 && d.run) runs.value[idx] = d.run
    if (d.run?.status !== 'running') clearInterval(tailTimer)
    if (autoScroll.value) nextTick(scrollToBottom)
  } catch {
    clearInterval(tailTimer)
  }
}

function countParsed(rawEntries) {
  let n = 0
  for (const e of rawEntries) n += e.split('\n').length
  return n
}

function appendLines(rawEntries) {
  for (const entry of rawEntries) {
    const sub = entry.split('\n')
    for (let i = 0; i < sub.length; i++) {
      allLines.value.push(parseLine(sub[i], i > 0))
    }
  }
}

let lastLevel = 'INFO'
function parseLine(raw, isContinuation) {
  if (isContinuation) {
    return { parsed: false, raw, level: lastLevel }
  }
  const parts = raw.split(' | ')
  if (parts.length >= 4) {
    const level = parts[1].trim()
    lastLevel = level
    return {
      parsed: true, raw,
      time: parts[0], level,
      name: parts[2].trim(),
      msg: parts.slice(3).join(' | '),
    }
  }
  return { parsed: false, raw, level: lastLevel }
}

function scrollToBottom() {
  const el = consoleEl.value
  if (el) el.scrollTop = el.scrollHeight
}

function onScroll() {
  const el = consoleEl.value
  if (!el) return
  // 用户往上翻时暂停自动滚动，翻回底部自动恢复
  const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 60
  if (!nearBottom && autoScroll.value && isRunning.value) autoScroll.value = false
  else if (nearBottom && !autoScroll.value && isRunning.value) autoScroll.value = true
}

async function clearAll() {
  if (!confirm('清空全部历史日志？（运行中的任务除外）')) return
  try {
    await api.clearLogs()
    selectedId.value = null
    allLines.value = []
    await loadRuns()
  } catch {}
}

const statusLabel = s => ({ running: '运行中', done: '完成', error: '出错', interrupted: '已中断' }[s] || s)
const stageLabel = s => ({ analysis: 'AI分析', analysis_fast: '快速巡检',
                           screen: '选股', screen_deep: '深度选股' }[s] || 'AI分析')

function duration(r) {
  if (!r.started_at || !r.finished_at) return ''
  const sec = (new Date(r.finished_at) - new Date(r.started_at)) / 1000
  if (isNaN(sec) || sec < 0) return ''
  if (sec < 60) return `${Math.round(sec)}s`
  return `${Math.floor(sec / 60)}m${Math.round(sec % 60)}s`
}

// 搜索变化只重置跳转游标：renderLimit 刻意不动——用户可能刚「载入更早」在翻旧行，
// 搜索时把窗口收回一页会让他正在看的内容凭空消失（命中变多反而更需要大窗口）
watch(searchQuery, () => { hitIndex.value = 0 })
watch(search, () => { if (autoScroll.value) nextTick(scrollToBottom) })
</script>

<style scoped>
.logs-grid { display:grid;grid-template-columns:280px minmax(0,1fr);gap:16px;align-items:start; }
@media (max-width:1000px) { .logs-grid { grid-template-columns:1fr; } }

/* 运行列表 */
.runs-card { position:sticky;top:16px; }
.runs-list { max-height:calc(100vh - 220px);overflow-y:auto;padding:8px; }
.run-item { border:1px solid var(--qt-line);border-radius:8px;padding:10px 12px;margin-bottom:8px;cursor:pointer;transition:all .15s;background:rgba(255,255,255,0.015); }
.run-item:hover { border-color:color-mix(in srgb, var(--qt-accent) 40%, transparent); }
.run-item.active { border-color:var(--qt-accent);background:color-mix(in srgb, var(--qt-accent) 6%, transparent); }
.run-top { display:flex;justify-content:space-between;align-items:center;margin-bottom:6px; }
.run-mode { font-size:10px;padding:2px 8px;border-radius:4px;letter-spacing:1px;font-family:var(--font-num); }
.run-mode.sim  { color:var(--qt-info);border:1px solid color-mix(in srgb, var(--qt-info) 35%, transparent);background:color-mix(in srgb, var(--qt-info) 8%, transparent); }
.run-mode.real { color:var(--qt-down);border:1px solid color-mix(in srgb, var(--qt-down) 35%, transparent);background:color-mix(in srgb, var(--qt-down) 8%, transparent); }
.run-stage { font-size:10px;padding:2px 8px;border-radius:4px;letter-spacing:1px;font-family:var(--font-num);color:var(--qt-accent);border:1px solid color-mix(in srgb, var(--qt-accent) 35%, transparent);background:color-mix(in srgb, var(--qt-accent) 7%, transparent); }
.run-status { font-size:11px;font-family:var(--font-num);display:flex;align-items:center;gap:5px; }
.run-status.running { color:var(--qt-accent); }
.run-status.done    { color:var(--qt-down); }
.run-status.error   { color:var(--qt-up); }
.run-status.interrupted { color:var(--qt-text-2); }
.live-dot { width:6px;height:6px;border-radius:50%;background:var(--qt-accent);animation:pulse 1s infinite; }
.run-time { font-size:12px;color:var(--qt-text-1);margin-bottom:3px; }
.run-meta { font-size:10px;color:var(--qt-text-2); }
/* 列表加载失败态：结构复用全局 .empty-state / .empty-title / .empty-hint（App.vue 只补了
   .state-error .btn-sm 的手机端高度），错误分支自己补标题配色与错误摘要的换行约束 */
.state-error .empty-title { color:var(--qt-up); }
.state-error-msg { max-width:52ch;word-break:break-all; }

/* 控制台 */
.console-card { display:flex;flex-direction:column;overflow:hidden; }
.console-toolbar { display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap; }
.toolbar-left { display:flex;gap:6px; }
.level-chip { display:inline-flex;align-items:center;gap:5px;padding:3px 10px;border-radius:5px;border:1px solid var(--qt-line);font-size:11px;font-family:var(--font-num);cursor:pointer;color:var(--qt-text-2);letter-spacing:.5px;transition:all .15s;text-transform:none; }
.level-chip b { font-weight:400;opacity:.7; }
.level-chip:hover { border-color:var(--qt-accent); }
.level-chip.on { color:var(--qt-text-1);border-color:var(--qt-accent);background:color-mix(in srgb, var(--qt-accent) 8%, transparent); }
.level-chip.on.info    { color:var(--qt-info);border-color:var(--qt-info-border);background:var(--qt-info-bg); }
.level-chip.on.warning { color:var(--qt-accent); }
.level-chip.on.error   { color:var(--qt-up);border-color:color-mix(in srgb, var(--qt-up) 50%, transparent);background:color-mix(in srgb, var(--qt-up) 8%, transparent); }
.toolbar-right { display:flex;align-items:center;gap:12px; }
.console-search { background:var(--qt-bg-page);border:1px solid var(--qt-line);border-radius:5px;padding:5px 10px;color:var(--qt-text-1);font-family:var(--font-num);font-size:12px;outline:none;width:180px;transition:border-color .2s; }
.console-search:focus { border-color:var(--qt-accent); }
.search-wrap { display:flex;align-items:center;gap:6px; }
.search-count { font-size:11px;color:var(--qt-text-2);letter-spacing:.5px;white-space:nowrap; }
.search-nav { display:inline-flex;align-items:center;justify-content:center;width:24px;height:24px;padding:0;line-height:1;font-size:11px;border:1px solid var(--qt-line);border-radius:5px;background:transparent;color:var(--qt-text-2);cursor:pointer;transition:all .15s;font-family:var(--font-num); }
.search-nav:hover:not(:disabled) { border-color:var(--qt-accent);color:var(--qt-accent);background:color-mix(in srgb, var(--qt-accent) 8%, transparent); }
.search-nav:disabled { opacity:.35;cursor:not-allowed; }
.auto-scroll { display:flex;align-items:center;gap:5px;font-size:11px;color:var(--qt-text-2);cursor:pointer;font-family:var(--font-num);letter-spacing:.5px;text-transform:none; }
.auto-scroll input { accent-color:var(--qt-accent);cursor:pointer; }

.console {
  height:calc(100vh - 320px);min-height:360px;overflow-y:auto;overflow-x:hidden;
  background:var(--qt-console-bg);color:var(--qt-console-text);padding:12px 0;
  font-family:var(--font-num),'Cascadia Mono',Consolas,monospace;
  font-size:12px;line-height:1.65;
  overflow-anchor:none; /* 载入更早时由 loadEarlier 手动补 scrollTop，关掉浏览器滚动锚定避免补两次 */
}
.log-line { padding:0 16px;white-space:pre-wrap;word-break:break-all;content-visibility:auto;contain-intrinsic-size:auto 20px; }
.log-line:hover { background:var(--qt-hover); }
.log-line.error   { background:var(--qt-danger-bg); }
.log-line.warning { background:var(--qt-warn-bg); }
/* 当前聚焦的命中行：描边 + 淡底（放在 .error/.warning 之后，优先级相同则后者生效） */
.log-line.hit-current { background:color-mix(in srgb, var(--qt-warn) 12%, transparent); outline:1px solid var(--qt-warn); outline-offset:-1px; border-radius:2px; }
.l-time  { color:var(--qt-console-dim);margin-right:10px; }
.l-level { display:inline-block;min-width:52px;margin-right:10px;font-weight:600; }
.l-level.info    { color:var(--qt-console-info); }
.l-level.warning { color:var(--qt-warn); }
.l-level.error,.l-level.critical { color:var(--qt-danger); }
.l-level.debug   { color:var(--qt-console-dim); }
.l-name  { color:var(--qt-console-module);margin-right:10px; }
.l-msg   { color:var(--qt-console-text);overflow-wrap:anywhere;word-break:break-all; }
.l-raw   { color:#8b96a8; }
/* 搜索命中片段（文本由模板插值渲染，非 v-html） */
.hl { background:color-mix(in srgb, var(--qt-warn) 32%, transparent); color:inherit; border-radius:2px; padding:0 1px; }
/* 顶部计数条：左边「已显示最近 x / 共 y 行」，右边「载入更早」；窄屏自动换行 */
.console-notice { display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;padding:4px 16px;color:var(--qt-text-2);font-size:11px;border-bottom:1px dashed var(--qt-line);margin-bottom:6px; }
.notice-text { flex:1 1 auto;min-width:0;letter-spacing:.3px; }
.load-earlier { flex:0 0 auto;display:inline-flex;align-items:center;justify-content:center;padding:2px 9px;border:1px solid var(--qt-line);border-radius:5px;background:transparent;color:var(--qt-text-2);font-family:var(--font-num);font-size:11px;letter-spacing:.5px;line-height:1.6;cursor:pointer;transition:all .15s; }
.load-earlier:hover { color:var(--qt-accent);border-color:var(--qt-accent);background:color-mix(in srgb, var(--qt-accent) 8%, transparent); }
.load-earlier:active { transform:translateY(1px); }
/* 搜索 0 命中说明：整行铺满、flex-wrap，390 下按钮独占一行，不会横向滚动 */
.search-miss { display:flex;align-items:center;flex-wrap:wrap;gap:4px 10px;padding:7px 16px;border-bottom:1px dashed var(--qt-line);color:var(--qt-text-3);font-size:11px;line-height:1.6;letter-spacing:.3px; }
.search-miss-text { flex:1 1 200px;min-width:0;overflow-wrap:anywhere; }
.search-miss-q, .search-miss-n { color:var(--qt-warn); }
.search-miss .load-earlier { flex:0 0 auto; }
.console-empty { display:flex;align-items:center;justify-content:center;height:100%;color:var(--qt-text-2);font-size:13px;letter-spacing:1px; }
.cursor-line { color:var(--qt-accent); }
.blink-cursor { animation:blink 1s step-start infinite;color:var(--qt-accent);margin-left:16px; }
@keyframes blink { 50% { opacity:0; } }

.console-status {
  display:flex;justify-content:space-between;padding:8px 16px;
  border-top:1px solid var(--qt-line);font-size:11px;color:var(--qt-text-2);letter-spacing:.5px;
}
.c-live { color:var(--qt-accent);animation:pulse 1.2s infinite; }

@media (max-width:640px) {
  .console-toolbar { gap:8px; }
  .toolbar-right { flex-wrap:wrap; gap:8px; }
  .console-search { width:120px; }
  .search-wrap { flex-wrap:wrap; gap:4px; }
  .console-notice { padding:4px 10px; gap:6px; } /* 窄屏自动换行，按钮不会和计数文案挤在一起 */
  .search-miss { padding:7px 10px; } /* 说明与工具栏同一内缩，窄屏靠换行而不是横向挤 */
  .console { height:calc(100vh - 300px); font-size:11px; overflow-x:auto; }
  .log-line { padding:0 10px; content-visibility:auto; contain-intrinsic-size:auto 19px; }
  .l-level { min-width:44px; margin-right:6px; }
  .l-time { margin-right:6px; }
}
/* 手机（~390px）：计数条与搜索框同排放不下，按钮单独占一行，方便点按 */
@media (max-width:420px) {
  .load-earlier { width:100%; }
}
</style>
