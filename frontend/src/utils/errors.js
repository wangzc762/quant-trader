// 把「加载失败」的原因压成一句能显示给人看的话。
// 后端 FastAPI 的错误体一般是 {detail: "..."}，axios 把它放在 e.response.data.detail；
// 网络错误则只有 e.message。统一走这里，别每个页面自己判断。
//
// 【2026-11-03】补上「方法 + 路径」：axios 错误带 e.config（method/url）时输出
//   GET /api/screening → 500 boom
// 排查时一眼能看出是哪个接口、什么方法。路径只保留 `/api...` 这一段：
// baseURL 的 origin/前缀、query、hash 全部丢掉（不把内网地址和参数带进界面）。
// 没有 config（普通 Error、字符串、undefined、config 里没有 url）时，
// 文案与以前完全一致 —— 不补状态码，调用方无需改动。

const ABS_URL = /^[a-z][a-z0-9+.-]*:\/\//i

// 把 axios 的 config 归一成 `/api/xxx`；拿不到可用路径就返回 ''
function apiPath(url, baseURL) {
  let full = typeof url === 'string' ? url.trim() : ''
  if (!full) return ''
  // axios 的 config.url 通常不含 baseURL（baseURL='/api' + url='/screening'），先拼再统一剥
  const base = typeof baseURL === 'string' ? baseURL.trim() : ''
  if (!ABS_URL.test(full) && base && !full.startsWith(base)) {
    full = base.replace(/\/+$/, '') + (full.startsWith('/') ? full : '/' + full)
  }
  // 绝对 URL 只留 path；解析不了就手工砍掉 scheme://host
  if (ABS_URL.test(full)) {
    try {
      full = new URL(full).pathname
    } catch {
      full = full.replace(ABS_URL, '').replace(/^[^/]*/, '') || '/'
    }
  }
  full = full.split(/[?#]/)[0]            // 丢 query / hash
  if (!full.startsWith('/')) full = '/' + full
  full = full.replace(/\/{2,}/g, '/')     // 拼接处可能出现双斜杠
  const m = /\/api(?:\/|$)/.exec(full)    // 只保留 `/api...` 之后的部分
  if (m) full = full.slice(m.index)
  return full.length > 1 ? full.replace(/\/+$/, '') : full
}

// 组装 `GET /api/screening`；缺 method 或 url 时尽力而为，都没有则返回 ''
function apiLabel(config) {
  if (!config || typeof config !== 'object') return ''
  const method = typeof config.method === 'string' ? config.method.trim().toUpperCase() : ''
  const path = apiPath(config.url, config.baseURL)
  if (!path) return ''                    // 没有路径就不加前缀，保持原文案
  return method ? method + ' ' + path : path
}

export function errBrief(e, max = 120) {
  if (!e) return ''
  const detail = e?.response?.data?.detail
  let msg = ''
  if (typeof detail === 'string' && detail.trim()) msg = detail.trim()
  else if (detail && typeof detail === 'object') {
    // 后端 pydantic 校验错误是对象/数组，转 JSON —— 绝不能落到 '[object Object]'
    try { msg = JSON.stringify(detail) } catch { msg = '' }
  }
  if (!msg) msg = e?.message || String(e)

  const where = apiLabel(e?.config)
  if (where) {
    const status = e?.response?.status
    msg = `${where} → ${status != null ? status + ' ' : ''}${msg}`
  }
  msg = msg.replace(/\s+/g, ' ')
  return msg.length > max ? msg.slice(0, max) + '…' : msg
}
