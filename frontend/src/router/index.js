import { createRouter, createWebHistory } from 'vue-router'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/',           component: () => import('../views/Dashboard.vue'), meta: { title: '总览' } },
    { path: '/positions',  component: () => import('../views/Positions.vue'), meta: { title: '持仓' } },
    { path: '/quote',      component: () => import('../views/Quote.vue'),     meta: { title: '行情' } },
    { path: '/signals',    component: () => import('../views/Signals.vue'),   meta: { title: '信号' } },
    { path: '/orders',     component: () => import('../views/Orders.vue'),    meta: { title: '订单' } },
    { path: '/screening',  component: () => import('../views/Screening.vue'), meta: { title: '选股' } },
    { path: '/trade',      component: () => import('../views/Trade.vue'),     meta: { title: '交易' } },
    { path: '/stats',      component: () => import('../views/Stats.vue'),     meta: { title: '统计' } },
    { path: '/backtest',   component: () => import('../views/Backtest.vue'),  meta: { title: '回测' } },
    { path: '/strategy',   component: () => import('../views/StrategyBuilder.vue'), meta: { title: '策略' } },
    { path: '/logs',       component: () => import('../views/Logs.vue'),      meta: { title: '日志' } },
    { path: '/scheduler',  component: () => import('../views/TaskCenter.vue'), meta: { title: '任务中心' } },
    { path: '/settings',   component: () => import('../views/Settings.vue'),  meta: { title: '配置' } },
    // 兜底：以前打错的地址会渲染成整页空白（router-view 输出空注释），
    // 用户只看到侧栏、不知道是地址错了。给一个明确的 404。
    { path: '/:pathMatch(.*)*', component: () => import('../views/NotFound.vue'), meta: { title: '页面不存在' } },
  ]
})

// 发版后旧 index.html 可能指向已删除的 assets：动态 import 会 404，页面就停在白屏。
// 这里只处理「chunk 拉不到」，自动刷新一次（20 秒内不重复刷，避免死循环）。
router.onError((err, to) => {
  const msg = String(err && err.message ? err.message : err)
  if (!/dynamically imported module|Importing a module script failed|Loading chunk/i.test(msg)) return
  let last = 0
  try { last = Number(sessionStorage.getItem('qt.reloadAt') || 0) } catch (e) {}
  if (Date.now() - last < 20000) return
  try { sessionStorage.setItem('qt.reloadAt', String(Date.now())) } catch (e) {}
  const target = (to && to.fullPath) || (location.pathname + location.search)
  console.warn('[router] 资源已更新，自动刷新一次：', target)
  location.replace(target)
})

export default router
