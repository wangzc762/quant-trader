// 把「加载失败」的原因压成一句能显示给人看的话。
// 后端 FastAPI 的错误体一般是 {detail: "..."}，axios 把它放在 e.response.data.detail；
// 网络错误则只有 e.message。统一走这里，别每个页面自己判断。

export function errBrief(e, max = 120) {
  if (!e) return ''
  const detail = e?.response?.data?.detail
  let msg = ''
  if (typeof detail === 'string' && detail.trim()) msg = detail.trim()
  else if (detail && typeof detail === 'object') {
    try { msg = JSON.stringify(detail) } catch { msg = '' }
  }
  if (!msg) msg = e?.message || String(e)
  msg = msg.replace(/\s+/g, ' ')
  return msg.length > max ? msg.slice(0, max) + '…' : msg
}
