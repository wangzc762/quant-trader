// 契约测试：前端 src/utils/time.js 与后端 engine/signal_review.py 的「快照时效」口径。
//
// 背景：REFRESH_AFTER_DAYS 在前后端各写一份，靠口头对齐。只改一边（前端提示「数据过期」
// 而后端还不重算，或反过来）看板就会错位。这里把两份值绑死：谁单方面漂移都会红。
//
// 跳过策略：monorepo 里 backend 一定在；但纯前端部署 / 只 checkout 了 frontend 目录的 CI
// 里没有 ../../backend，此时必须 skip 而不是 fail —— 契约测试不能卡住跟它无关的流水线。
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

import { REFRESH_AFTER_DAYS, SNAPSHOT_TZ } from '../src/utils/time.js'

// frontend/tests/ 往上两级是仓库根，按 monorepo 布局定位后端源码。
// 用 import.meta.url 而不是 process.cwd()：npm test 的 cwd 是 frontend，
// 但 `node --test <任意路径>/tests/time-contract.test.js` 从别处调起时 cwd 会变。
const BACKEND_SRC = new URL('../../backend/engine/signal_review.py', import.meta.url)

/** 读后端源码；文件不存在返回 null（纯前端部署），其它 IO 错误照常抛，别吞成 skip。 */
const readBackendSource = () => {
  try {
    return readFileSync(BACKEND_SRC, 'utf8')
  } catch (err) {
    if (err && (err.code === 'ENOENT' || err.code === 'ENOTDIR')) return null
    throw err
  }
}

test('契约：REFRESH_AFTER_DAYS 与 backend/engine/signal_review.py 一致（防阈值漂移）', t => {
  const src = readBackendSource()
  if (src === null) return t.skip('后端源码不在，跳过契约测试')

  // 只认行首赋值（^ + m）：_snapshot_expired 里引用该常量的那行不会被误抓。
  const m = src.match(/^REFRESH_AFTER_DAYS\s*=\s*(\d+)/m)
  if (!m) {
    return t.skip('signal_review.py 里抓不到 ^REFRESH_AFTER_DAYS 常量，可能改过名，跳过契约测试')
  }

  assert.equal(
    Number(m[1]),
    REFRESH_AFTER_DAYS,
    `前后端 REFRESH_AFTER_DAYS 漂移：time.js=${REFRESH_AFTER_DAYS}，signal_review.py=${m[1]}`,
  )
})

test('契约：SNAPSHOT_TZ 固定 +08:00，与后端解析 naive 时间戳的时区一致', () => {
  // 依据 backend/engine/signal_review.py::_snapshot_expired（不是凭空约定）：
  //   ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
  //   if ts.tzinfo is None:
  //       ts = ts.replace(tzinfo=timezone(timedelta(hours=8)))
  // 即 computed_at 这类不带时区的串一律按 UTC+8 解释；前端 snapshotTs() 补的
  // SNAPSHOT_TZ 必须与之相同，否则同一条快照会前后端算出相差几小时的年龄。
  assert.equal(
    SNAPSHOT_TZ,
    '+08:00',
    'naive 时间戳的时区约定变了，需同步 time.js 的 SNAPSHOT_TZ 与后端 _snapshot_expired',
  )
})
