import axios from 'axios'

const http = axios.create({ baseURL: '/api', timeout: 30000 })

export const api = {
  // 模拟账户
  getPortfolio:      ()              => http.get('/portfolio'),
  getNav:            (days = 90)     => http.get('/nav', { params: { days } }),
  // 模拟账户统计（SQLite 台账），与 getRealStats 同结构；统计页按模式选
  getPaperStats:     (days = 90)     => http.get('/paper/stats', { params: { days } }),
  getSignals:        (limit = 100, stock_code, mode) => http.get('/signals', { params: { limit, stock_code, mode } }),
  getSignalsReview:  ()              => http.get('/signals/review'),
  getTodayActions:   (mode = 'sim')  => http.get('/today-actions', { params: { mode } }),
  getOrders:         (limit = 200, date)       => http.get('/orders',  { params: { limit, date } }),
  analyzeNow:        (mode = 'sim', fast = false) => http.post(`/analyze?mode=${mode}&fast=${fast}`),
  // 大盘择时：防御档会拦掉所有新开仓，首页必须能看见
  getMarketRegime:   (force = false) => http.get('/market/regime', { params: { force } }),

  // 实盘（MySQL）
  getRealPortfolio:  ()              => http.get('/mysql/real-portfolio'),
  getRealDailyPnl:   (days = 90)    => http.get('/mysql/daily-pnl', { params: { days } }),
  getRealStats:      (days = 90)    => http.get('/mysql/stats', { params: { days } }),
  getCorrelation:    ()              => http.get('/mysql/correlation'),
  getMysqlHoldings:  (module)        => http.get('/mysql/holdings',  { params: module ? { module } : {} }),
  getMysqlModules:   ()              => http.get('/mysql/modules'),
  getMysqlSummary:   ()              => http.get('/mysql/summary'),
  getMysqlTx:        (limit = 200, module) => http.get('/mysql/transactions', { params: { limit, module } }),
  syncPrices:        ()              => http.post('/mysql/sync-prices'),
  fillHistory:       ()              => http.post('/mysql/fill-history'),
  depositCash:       (amount)        => http.post('/mysql/deposit', { amount }),
  withdrawCash:      (amount)        => http.post('/mysql/withdraw', { amount }),

  // 选股
  getScreening:      (mode)          => http.get('/screening', { params: mode ? { mode } : {} }),
  getScreeningHistory: (mode, limit = 50) => http.get('/screening/history', { params: { ...(mode ? { mode } : {}), limit } }),
  getScreeningById:  (id)            => http.get(`/screening/${id}`),
  screenNow:         (mode = 'sim')  => http.post(`/screen?mode=${mode}`),
  screenDeep:        (mode = 'sim')  => http.post('/screen/deep', null, { params: { mode } }),

  // 设置
  getSettings:       ()              => http.get('/settings'),
  updateWatchlist:   (watchlist)     => http.put('/settings/watchlist', { watchlist }),
  updateLLM:         (data)          => http.put('/settings/llm', data),
  updateRisk:        (data)          => http.put('/settings/risk', data),
  updateScreening:   (data)          => http.put('/settings/screening', data),
  updateModeConfig:  (mode, data)    => http.put('/settings/mode-config', { mode, ...data }),

  // 邮件推送
  getEmailConfig:    ()              => http.get('/settings/email'),
  updateEmailConfig: (data)          => http.put('/settings/email', data),
  sendTestEmail:     ()              => http.post('/email/test'),

  // 回测
  startBacktest:     (data)          => http.post('/backtest', data),
  getBacktest:       (taskId)        => http.get(`/backtest/${taskId}`),
  getBacktestHistory:(limit = 20)    => http.get('/backtest', { params: { limit } }),

  // ML 交易裁判
  umpireStatus:      ()              => http.get('/umpire/status'),
  umpireTrain:       (data = {})     => http.post('/umpire/train', data),

  // 策略工坊
  getFactors:        ()              => http.get('/factors'),
  getStrategies:     ()              => http.get('/strategies'),
  saveStrategy:      (data)          => http.post('/strategies', data),
  deleteStrategy:    (id)            => http.delete(`/strategies/${id}`),
  gridSearch:        (data)          => http.post('/strategies/grid-search', data),
  gridSearchStatus:  (taskId)        => http.get(`/strategies/grid-search/${taskId}`),
  applyFactorWeights:(factor_weights) => http.put('/settings/screening/factor-weights', { factor_weights }),

  // 因子有效性（IC）
  startFactorIC:     (data)          => http.post('/factors/ic', data),
  getFactorIC:       (taskId)        => http.get(`/factors/ic/${taskId}`),
  getLatestFactorIC: ()              => http.get('/factors/ic/latest'),

  // 分析日志
  getLogRuns:        (limit = 50)    => http.get('/logs', { params: { limit } }),
  getLogRun:         (runId, after = -1) => http.get(`/logs/${runId}`, { params: { after } }),
  clearLogs:         ()              => http.delete('/logs'),

  // 到价提醒
  getAlerts:         ()              => http.get('/alerts'),
  createAlert:       (data)          => http.post('/alerts', data),
  deleteAlert:       (id)            => http.delete(`/alerts/${id}`),
  toggleAlert:       (id, enabled)   => http.put(`/alerts/${id}/toggle`, null, { params: { enabled } }),

  // 调度任务中心（规格书 §9.1）
  getSchedulerStatus:  ()            => http.get('/scheduler/status'),
  getSchedulerJobs:    ()            => http.get('/scheduler/jobs'),
  getFreshness:        ()            => http.get('/scheduler/freshness'),
  getDataStatus:       ()            => http.get('/scheduler/data-status'),
  getSchedulerRuns:    (params = {}) => http.get('/scheduler/runs', { params }),
  getSchedulerRun:     (runId)       => http.get(`/scheduler/runs/${runId}`),
  getSchedulerMetrics: ()            => http.get('/scheduler/metrics'),
  getSchedulerAlerts:  ()            => http.get('/scheduler/alerts'),
  // 写接口默认被后端关闭（规格书 §7.1）；开启时需要 Bearer 认证。
  // Token 由调用方从**内存**传入，不在此模块持久化。
  triggerSchedulerJob: (jobId, dryRun = true, opts = {}) =>
    http.post(`/scheduler/jobs/${jobId}/run`,
              { dry_run: dryRun, ...(opts.reason ? { reason: opts.reason } : {}) },
              { headers: opts.headers || {} }),
  enableSchedulerJob:  (jobId, opts = {}) =>
    http.post(`/scheduler/jobs/${jobId}/enable`, {},
              { headers: opts.headers || {} }),
  disableSchedulerJob: (jobId, opts = {}) =>
    http.post(`/scheduler/jobs/${jobId}/disable`, {},
              { headers: opts.headers || {} }),
}

// WS 生命周期由本函数**单点持有**：重连逻辑不能被调用方覆盖。
// 【2026-09-29 P1 修复】App.vue 原先直接 `ws.onclose = () => {...}` 把这里
// 的重连闭包整体覆盖，断线后永不重连（页面 OFF 直到手动刷新）。
// 现改为：重连在本闭包内实现（指数退避 3s→30s 封顶），调用方通过
// onStatus 回调观察连接状态、通过 close() 显式停止（组件卸载防幽灵重连）。
export function createWS(onMessage, onStatus) {
  let ws = null
  let disposed = false
  let retry = 0
  const connect = () => {
    const proto = location.protocol === 'https:' ? 'wss' : 'ws'
    ws = new WebSocket(`${proto}://${location.host}/ws`)
    ws.onopen    = () => { retry = 0; onStatus && onStatus(true) }
    ws.onmessage = e => { try { onMessage(JSON.parse(e.data)) } catch {} }
    ws.onclose   = () => {
      onStatus && onStatus(false)
      if (disposed) return
      retry += 1
      // 3s、6s、12s、24s、之后封顶 30s；连接恢复后 retry 归零立即回到 3s
      setTimeout(connect, Math.min(3000 * 2 ** Math.min(retry - 1, 4), 30000))
    }
  }
  connect()
  return { close: () => { disposed = true; ws && ws.close() } }
}
