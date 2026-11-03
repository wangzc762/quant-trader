// 复盘快照时效：从 views/Stats.vue 原样抽出的纯函数（口径不变，便于单测）。
//
// computed_at 由后端落库时写成「%Y-%m-%d %H:%M:%S」（naive，服务器本地时间）。
// 与 backend/engine/signal_review.py::_snapshot_expired 同一口径：不带时区的一律按 +08:00 解析。
// 这几支只负责把快照时间换算成「多久之前」和「是否该重算」，不参与任何统计 / 折叠逻辑。

export const SNAPSHOT_TZ = '+08:00'
export const REFRESH_AFTER_DAYS = 2   // 对齐 backend/engine/signal_review.py 的 REFRESH_AFTER_DAYS

// 空值 / 解析失败返回 null：宁可整行不显示，也不渲染「快照 NaN 天前」
export const snapshotTs = iso => {
  const s = String(iso || '').trim()
  if (!s) return null
  let norm = s.replace(' ', 'T')
  if (!norm.includes('T')) norm += 'T00:00:00'                              // 只给了日期的兜底
  if (!/(?:z|[+-]\d{2}:?\d{2})$/i.test(norm)) norm += SNAPSHOT_TZ           // 无时区按东八区
  const t = Date.parse(norm)
  return Number.isNaN(t) ? null : t
}

// 相对时间：<1 分钟「刚刚」、<60 分钟「N 分钟前」、<24 小时「N 小时前」，再往上「N 天前」
// now 可注入，便于测试；不传时与原来一样取 Date.now()。
export const agoText = (iso, now = Date.now()) => {
  const t = snapshotTs(iso)
  if (t == null) return ''
  // 时钟偏差导致时间戳在未来时按 0 处理，别显示「-3 分钟前」
  const mins = Math.floor(Math.max(0, now - t) / 60000)
  if (mins < 1) return '刚刚'
  if (mins < 60) return `${mins} 分钟前`
  const hours = Math.floor(mins / 60)
  return hours < 24 ? `${hours} 小时前` : `${Math.floor(hours / 24)} 天前`
}

// 严格「超过 2 天」才算过期，与后端 _snapshot_expired 的 age > timedelta(days=2) 一致：
// 恰好 2 天整不算 stale。now 可注入，便于测试。
export const isStale = (iso, now = Date.now()) => {
  const t = snapshotTs(iso)
  return t != null && now - t > REFRESH_AFTER_DAYS * 86400000
}

// 距今整多少天（向下取整，未来/解析失败按 0）：给「数据已 N 天未更新」这类文案用。
// 与 isStale 共用同一套解析口径，避免各页面自己 new Date() 时区口径不一。
export const daysOld = (iso, now = Date.now()) => {
  const t = snapshotTs(iso)
  if (t == null) return 0
  return Math.max(0, Math.floor((now - t) / 86400000))
}
