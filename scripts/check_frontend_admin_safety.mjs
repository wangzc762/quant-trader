#!/usr/bin/env node
/**
 * 前端安全管理模式静态校验（规格书 §7.3 / §7.6）。
 *
 * 规格书要求「前端不把 Token 写入任何持久化 Web Storage」。
 * 项目没有前端测试框架，且不应为此引入新依赖，因此这里做**静态校验**：
 * 直接分析源码，断言安全不变量成立。CI 里跑一次即可，成本为零。
 *
 * 用法：
 *   node scripts/check_frontend_admin_safety.mjs
 *   node scripts/check_frontend_admin_safety.mjs --json
 *
 * 退出码：0 = 全部通过；1 = 存在违规。
 */
import { readFileSync, existsSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'

const HERE = dirname(fileURLToPath(import.meta.url))
const REPO = join(HERE, '..')
const SRC = join(REPO, 'frontend', 'src')

const TASK_CENTER = join(SRC, 'views', 'TaskCenter.vue')
const API_CLIENT = join(SRC, 'api', 'index.js')

const results = []
function check(name, ok, detail) {
  results.push({ name, ok, detail })
}

function read(path) {
  return existsSync(path) ? readFileSync(path, 'utf8') : ''
}

const taskCenter = read(TASK_CENTER)
const apiClient = read(API_CLIENT)

// 去掉注释后再检查，避免注释里提到 localStorage 被误判为违规
function stripComments(src) {
  return src
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .replace(/(^|[^:])\/\/.*$/gm, '$1')
    .replace(/<!--[\s\S]*?-->/g, '')
}

const tcCode = stripComments(taskCenter)
const apiCode = stripComments(apiClient)

// ── 1. 不得使用任何持久化 Web Storage ──────────────────────────────────────
// 注意：必须匹配**真实调用**（成员访问 / 赋值），不能只看到标识符就报错 ——
// 源码里存在「不写入 localStorage」这类说明文案与注释，误判会造成假阳性。
const STORAGE_APIS = [
  ['localStorage', /\blocalStorage\s*[.\[=]|\bwindow\s*\.\s*localStorage/],
  ['sessionStorage', /\bsessionStorage\s*[.\[=]|\bwindow\s*\.\s*sessionStorage/],
  ['document.cookie', /document\s*\.\s*cookie\s*[=;]/],
  ['indexedDB', /\bindexedDB\s*[.(]/],
  ['window.name', /\bwindow\s*\.\s*name\s*=/],
]

for (const [label, re] of STORAGE_APIS) {
  const hitTc = re.test(tcCode)
  const hitApi = re.test(apiCode)
  check(`Token 不写入 ${label}（TaskCenter）`,
        !hitTc,
        hitTc ? `检测到真实调用` : '无真实调用')
  check(`Token 不写入 ${label}（API 客户端）`,
        !hitApi,
        hitApi ? `检测到真实调用` : '无真实调用')
}

// ── 2. Token 只存内存（ref），且退出管理模式时清空 ──────────────────────────
check('Token 以内存 ref 保存',
      /const\s+adminToken\s*=\s*ref\(/.test(tcCode),
      'adminToken = ref(...)')

check('退出管理模式时清空 Token',
      /adminMode\.value\s*=\s*!adminMode\.value[\s\S]{0,200}adminToken\.value\s*=\s*''/.test(tcCode) ||
      /if\s*\(!adminMode\.value\)\s*adminToken\.value\s*=\s*''/.test(tcCode),
      'toggleAdminMode 中清空')

check('提供显式清除 Token 的入口',
      /function\s+clearToken[\s\S]{0,120}adminToken\.value\s*=\s*''/.test(tcCode),
      'clearToken()')

// ── 3. 管理控件的显示条件（§7.3）──────────────────────────────────────────
check('管理入口要求后端声明已启用',
      /canOfferAdmin[\s\S]{0,200}admin_api_enabled/.test(tcCode),
      'canOfferAdmin 依赖 status.admin_api_enabled')

check('管理入口要求安全连接（HTTPS/本机）',
      /httpsOk[\s\S]{0,220}(https:|localhost|127\.0\.0\.1)/.test(tcCode),
      'httpsOk 判定')

check('写操作还要求已进入管理模式且 Token 非空',
      /adminEnabled[\s\S]{0,260}adminMode\.value[\s\S]{0,120}adminToken\.value\.trim\(\)/.test(tcCode),
      'adminEnabled 三重条件')

// ── 4. HTTP 下必须提示并隐藏 Token 输入 ───────────────────────────────────
check('非安全连接时给出提示',
      /httpsOk[\s\S]{0,400}(不安全|HTTP|CLI)/.test(tcCode),
      '提示文案存在')

check('Token 输入框受 canOfferAdmin 约束',
      /v-if="canOfferAdmin"[\s\S]{0,600}admin-token/.test(tcCode) ||
      /admin-token[\s\S]{0,600}v-if="canOfferAdmin"/.test(tcCode),
      'v-if="canOfferAdmin"')

// ── 5. 写操作必须带 Authorization 头 ──────────────────────────────────────
check('写操作发送 Bearer 头',
      /Authorization[\s\S]{0,40}Bearer/.test(tcCode),
      'authHeaders() 构造 Bearer')

check('写操作调用前校验 adminEnabled',
      /async function trigger[\s\S]{0,300}!adminEnabled\.value/.test(tcCode) &&
      /async function toggle[\s\S]{0,300}!adminEnabled\.value/.test(tcCode),
      'trigger/toggle 前置校验')

// ── 6. Token 不得出现在 URL / query ───────────────────────────────────────
check('Token 不进 URL/query',
      !/[?&](token|access_token|api_key)=/.test(tcCode) &&
      !/[?&](token|access_token|api_key)=/.test(apiCode),
      '未在 URL 拼接 token')

// ── 7. 默认只读 ───────────────────────────────────────────────────────────
check('默认不显示管理控件（需主动进入管理模式）',
      /const\s+adminMode\s*=\s*ref\(false\)/.test(tcCode),
      'adminMode 默认 false')

// ── 输出 ──────────────────────────────────────────────────────────────────
const jsonMode = process.argv.includes('--json')
const failed = results.filter(r => !r.ok)

if (jsonMode) {
  console.log(JSON.stringify({ passed: results.length - failed.length,
                               failed: failed.length, results }, null, 2))
} else {
  for (const r of results) {
    console.log(`${r.ok ? 'OK  ' : 'FAIL'} ${r.name}: ${r.detail}`)
  }
  console.log()
  console.log(`通过 ${results.length - failed.length} / ${results.length}`)
}

process.exit(failed.length ? 1 : 0)
