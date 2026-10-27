import { createRouter, createWebHistory } from 'vue-router'
import Dashboard  from '../views/Dashboard.vue'
import Positions  from '../views/Positions.vue'
import Quote      from '../views/Quote.vue'
import Signals    from '../views/Signals.vue'
import Orders     from '../views/Orders.vue'
import Screening  from '../views/Screening.vue'
import Trade      from '../views/Trade.vue'
import Stats      from '../views/Stats.vue'
import Backtest   from '../views/Backtest.vue'
import StrategyBuilder from '../views/StrategyBuilder.vue'
import Logs       from '../views/Logs.vue'
import Settings   from '../views/Settings.vue'
import TaskCenter from '../views/TaskCenter.vue'
import NotFound   from '../views/NotFound.vue'

export default createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/',           component: Dashboard, meta: { title: '总览' } },
    { path: '/positions',  component: Positions, meta: { title: '持仓' } },
    { path: '/quote',      component: Quote,     meta: { title: '行情' } },
    { path: '/signals',    component: Signals,   meta: { title: '信号' } },
    { path: '/orders',     component: Orders,    meta: { title: '订单' } },
    { path: '/screening',  component: Screening, meta: { title: '选股' } },
    { path: '/trade',      component: Trade,     meta: { title: '交易' } },
    { path: '/stats',      component: Stats,     meta: { title: '统计' } },
    { path: '/backtest',   component: Backtest,  meta: { title: '回测' } },
    { path: '/strategy',   component: StrategyBuilder, meta: { title: '策略' } },
    { path: '/logs',       component: Logs,      meta: { title: '日志' } },
    { path: '/scheduler',  component: TaskCenter, meta: { title: '任务中心' } },
    { path: '/settings',   component: Settings,  meta: { title: '配置' } },
    // 兜底：以前打错的地址会渲染成整页空白（router-view 输出空注释），
    // 用户只看到侧栏、不知道是地址错了。给一个明确的 404。
    { path: '/:pathMatch(.*)*', component: NotFound, meta: { title: '页面不存在' } },
  ]
})
