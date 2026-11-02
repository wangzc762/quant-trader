<template>
  <div>
    <div class="page-header">
      <div>
        <div class="page-title">配置<span class="page-kicker">SETTINGS</span></div>
        <div class="page-subtitle">系统配置 · 修改后即时生效</div>
      </div>
    </div>

    <div style="display:flex;flex-direction:column;gap:16px">

      <!-- 模式自动化配置 -->
      <div class="grid-2">
        <div class="card" v-for="m in ['sim','real']" :key="m">
          <div class="card-header">
            <div style="display:flex;align-items:center;gap:8px">
              <span class="mode-dot-sm" :class="m"></span>
              {{ m === 'sim' ? '模拟账户自动化' : '实盘账户自动化' }}
            </div>
            <span style="font-size:10px;color:var(--qt-text-3)">独立配置</span>
          </div>
          <div class="card-body">
            <div class="cfg-group">
              <label class="cfg-label"
                :data-tip="m==='sim'?'模拟账户是否在每个交易日盘前自动执行 AI 分析':'实盘账户是否自动执行 AI 分析（实盘建议手动确认后再操作）'">
                自动 AI 分析
              </label>
              <div class="toggle-row">
                <button class="toggle-btn" :class="{ on: modeConfig[m].auto_analyze }"
                  @click="modeConfig[m].auto_analyze = !modeConfig[m].auto_analyze">
                  <span class="toggle-knob"></span>
                </button>
                <span style="font-size:13px;color:var(--qt-text-2)">
                  {{ modeConfig[m].auto_analyze ? '盘前自动执行' : '仅手动触发' }}
                </span>
              </div>
            </div>
            <div class="cfg-group">
              <label class="cfg-label"
                :data-tip="m==='sim'?'模拟账户是否自动扫描全市场并筛选候选股':'实盘账户是否自动选股（可配合实盘分析使用）'">
                自动选股
              </label>
              <div class="toggle-row">
                <button class="toggle-btn" :class="{ on: modeConfig[m].auto_screen }"
                  @click="modeConfig[m].auto_screen = !modeConfig[m].auto_screen">
                  <span class="toggle-knob"></span>
                </button>
                <span style="font-size:13px;color:var(--qt-text-2)">
                  {{ modeConfig[m].auto_screen ? '盘前自动选股' : '仅手动触发' }}
                </span>
              </div>
            </div>
            <button class="btn btn-primary btn-save" style="margin-top:12px"
              :disabled="saving.modeConfig" @click="saveModeConfig(m)">
              {{ saving.modeConfig ? '保存中...' : `保存${m==='sim'?'模拟':'实盘'}配置` }}
            </button>
          </div>
        </div>
      </div>

      <!-- 监控列表 -->
      <div class="card">
        <div class="card-header" data-tip="模拟账户的分析标的池，每日盘前对这些标的执行 AI 分析（实盘模式分析实际持仓，不受此处影响）">
          模拟标的池
          <span class="num" style="color:var(--qt-accent)">{{ watchlist.filter(w=>w.code).length }} 个</span>
        </div>
        <div class="card-body">
          <div class="type-legend">
            <span v-for="t in typeOptions()" :key="t.value" class="type-badge" :style="typeStyleOf(t.value)">{{ t.label }}</span>
          </div>
          <div class="watch-list">
            <div v-for="(item, i) in watchlist" :key="i" class="watch-row">
              <div class="watch-type-dot" :style="{ background: typeColorOf(item.type) }" :title="typeLabelOf(item.type)"></div>
              <input class="cfg-input code-input" v-model="watchlist[i].code"
                placeholder="代码（输入后自动识别）"
                @blur="autoDetect(i)" @keyup.enter="autoDetect(i)" />
              <input class="cfg-input name-input" v-model="watchlist[i].name" placeholder="名称" />
              <select class="cfg-select type-select" v-model="watchlist[i].type">
                <option v-for="t in typeOptions()" :key="t.value" :value="t.value">{{ t.label }}</option>
              </select>
              <button class="btn-del" @click="watchlist.splice(i,1)">✕</button>
            </div>
          </div>
          <div class="quick-add">
            <button v-for="t in typeOptions()" :key="t.value"
              class="btn-add-type" :style="typeStyleOf(t.value)" @click="addItem(t.value)">
              + {{ t.label }}
            </button>
          </div>
          <button class="btn btn-primary btn-save" style="margin-top:14px"
            :disabled="saving.watchlist" @click="saveWatchlist">
            {{ saving.watchlist ? '保存中...' : '保存监控列表' }}
          </button>
        </div>
      </div>

      <!-- 选股配置 -->
      <div class="card">
        <div class="card-header" data-tip="每日盘前自动扫描全市场，按规则筛选候选股进行 AI 深度分析">
          选股配置
          <span class="tag" :class="screening.enabled ? 'tag-pass' : 'tag-hold'">
            {{ screening.enabled ? '已启用' : '已关闭' }}
          </span>
        </div>
        <div class="card-body">
          <div class="screening-grid">
            <div class="cfg-group">
              <label class="cfg-label" data-tip="是否在盘前自动执行选股">启用选股</label>
              <div class="toggle-row">
                <button class="toggle-btn" :class="{ on: screening.enabled }"
                  @click="screening.enabled = !screening.enabled">
                  <span class="toggle-knob"></span>
                </button>
                <span style="font-size:13px;color:var(--qt-text-2)">
                  {{ screening.enabled ? '盘前自动执行' : '仅手动触发' }}
                </span>
              </div>
            </div>
            <div class="cfg-group">
              <label class="cfg-label" data-tip="每日最多选出多少只候选股进行 AI 深度分析（分析耗时与数量成正比）">最大候选数</label>
              <div class="risk-row">
                <input class="cfg-input" type="number" v-model.number="screening.top_n" min="1" max="50" />
                <span class="unit">只</span>
              </div>
              <p v-if="numErrors.top_n" class="num-err">{{ numErrors.top_n }}</p>
            </div>
            <div class="cfg-group">
              <label class="cfg-label" data-tip="点击深度选股时连续执行几轮，轮数越多越稳但耗时越长；中间轮次不落库">深度分析轮数</label>
              <div class="risk-row">
                <input class="cfg-input" type="number" v-model.number="screening.deep_rounds" min="2" max="10" />
                <span class="unit">轮</span>
              </div>
              <p v-if="numErrors.deep_rounds" class="num-err">{{ numErrors.deep_rounds }}</p>
            </div>
            <div class="cfg-group">
              <label class="cfg-label" data-tip="每次盘前分析最多对多少只选股候选做 AI 深度分析（按评分取前 N；持仓标的不受限制、全部分析）">深度分析上限</label>
              <div class="risk-row">
                <input class="cfg-input" type="number" v-model.number="screening.deep_analyze_limit" min="1" max="20" />
                <span class="unit">只</span>
              </div>
              <p v-if="numErrors.deep_analyze_limit" class="num-err">{{ numErrors.deep_analyze_limit }}</p>
            </div>
            <div class="cfg-group">
              <label class="cfg-label" data-tip="同时分析几只标的（1=串行）。单只 ETF 深度分析约 7 分钟，15 只候选 2 路要 50 分钟、会跨过开盘；上限 8 路">分析并行数</label>
              <div class="risk-row">
                <input class="cfg-input" type="number" v-model.number="screening.analyze_parallel" min="1" max="8" />
                <span class="unit">路</span>
              </div>
              <p v-if="numErrors.analyze_parallel" class="num-err">{{ numErrors.analyze_parallel }}</p>
            </div>
            <div class="cfg-group">
              <label class="cfg-label" data-tip="本轮预算 = 可用现金 × 此比例。单标总持仓上限 = 账户总资产 × 「单标最大仓位」（风控页），不再是按可用现金">建议资金占比（本轮预算）</label>
              <div class="risk-row">
                <input class="cfg-input" type="number" v-model.number="screening.deploy_cash_pct_pct" min="5" max="100" step="5" />
                <span class="unit">%</span>
              </div>
              <p v-if="numErrors.deploy_cash_pct_pct" class="num-err">{{ numErrors.deploy_cash_pct_pct }}</p>
            </div>
            <div class="cfg-group">
              <label class="cfg-label" data-tip="成交额门槛（万元），过滤交投不活跃的标的">成交额门槛</label>
              <div class="risk-row">
                <input class="cfg-input" type="number" v-model.number="screening.min_amount_wan" min="100" step="100" />
                <span class="unit">万</span>
              </div>
              <p v-if="numErrors.min_amount_wan" class="num-err">{{ numErrors.min_amount_wan }}</p>
            </div>
            <div class="cfg-group">
              <label class="cfg-label" data-tip="量比 = 当日成交量 / 近5日均量，大于1表示放量">量比门槛</label>
              <input class="cfg-input" type="number" v-model.number="screening.min_volume_ratio" min="0.5" max="10" step="0.1" />
              <p v-if="numErrors.min_volume_ratio" class="num-err">{{ numErrors.min_volume_ratio }}</p>
            </div>
            <div class="cfg-group">
              <label class="cfg-label" data-tip="涨幅上限，过滤涨停板，避免追高">涨幅上限</label>
              <div class="risk-row">
                <input class="cfg-input" type="number" v-model.number="screening.max_pct_chg" min="0" max="10" step="0.5" />
                <span class="unit">%</span>
              </div>
              <p v-if="numErrors.max_pct_chg" class="num-err">{{ numErrors.max_pct_chg }}</p>
            </div>
            <div class="cfg-group">
              <label class="cfg-label" data-tip="跌幅下限，过滤深跌标的">跌幅下限</label>
              <div class="risk-row">
                <input class="cfg-input" type="number" v-model.number="screening.min_pct_chg" min="-20" max="0" step="0.5" />
                <span class="unit">%</span>
              </div>
              <p v-if="numErrors.min_pct_chg" class="num-err">{{ numErrors.min_pct_chg }}</p>
            </div>
          </div>

          <!-- 标的类型多选 -->
          <div class="cfg-group" style="margin-top:4px">
            <label class="cfg-label" data-tip="选择参与选股扫描的标的类型，可多选。A股个股、ETF、可转债等可以组合使用">
              参与选股的标的类型（多选）
            </label>
            <div class="type-checkboxes">
              <div v-for="t in screenTypeOptions()" :key="t.value"
                class="type-checkbox"
                :class="{ active: (screening.instrument_types||[]).includes(t.value) }"
                :style="(screening.instrument_types||[]).includes(t.value) ? typeStyleOf(t.value) : {}"
                @click="toggleType(t.value)">
                <span class="check-mark">{{ (screening.instrument_types||[]).includes(t.value) ? '✓' : '' }}</span>
                <span>{{ t.label }}</span>
                <span class="type-desc">{{ t.desc }}</span>
              </div>
            </div>
            <div style="font-size:11px;color:var(--qt-text-3);margin-top:8px;font-family:var(--font-num)">
              已选：<span style="color:var(--qt-accent)">{{ selectedTypeLabels || '（全部类型）' }}</span>
            </div>
          </div>

          <div class="cfg-group">
            <label class="cfg-label" data-tip="排除 ST、退市风险、新股等高风险标的">排除 ST / 退市风险</label>
            <div class="toggle-row">
              <button class="toggle-btn" :class="{ on: screening.exclude_st }"
                @click="screening.exclude_st = !screening.exclude_st">
                <span class="toggle-knob"></span>
              </button>
              <span style="font-size:13px;color:var(--qt-text-2)">{{ screening.exclude_st ? '已排除' : '不排除' }}</span>
            </div>
          </div>

          <button class="btn btn-primary btn-save" style="margin-top:12px"
            :disabled="saving.screening || Object.keys(numErrors).length > 0" @click="saveScreening">
            {{ saving.screening ? '保存中...' : '保存选股配置' }}
          </button>
        </div>
      </div>

      <!-- LLM + 风控 -->
      <div class="grid-2">
        <div class="card">
          <div class="card-header" data-tip="AI 分析驱动模型，API Key 优先使用此处填写的，留空则使用 .env 配置">LLM 配置</div>
          <div class="card-body">
            <div class="cfg-group">
              <label class="cfg-label" data-tip="大模型服务商">厂商</label>
              <select class="cfg-select" v-model="llm.provider" @change="onProviderChange">
                <option v-for="p in providers" :key="p.value" :value="p.value">{{ p.label }}</option>
              </select>
            </div>
            <div class="cfg-group">
              <label class="cfg-label" data-tip="深度推理模型，用于多智能体分析">深度模型</label>
              <input class="cfg-input" v-model="llm.deep_model" />
            </div>
            <div class="cfg-group">
              <label class="cfg-label" data-tip="快速模型，用于信号结构化提取">快速模型</label>
              <input class="cfg-input" v-model="llm.quick_model" />
            </div>
            <div class="cfg-group" v-if="needBaseUrl">
              <label class="cfg-label">Base URL</label>
              <input class="cfg-input" v-model="llm.base_url" />
            </div>
            <div class="cfg-group">
              <label class="cfg-label" data-tip="API Key 保存至 MongoDB，优先于 .env。留空则继续使用 .env 中的配置">API Key</label>
              <div class="apikey-row">
                <input :type="showKey ? 'text' : 'password'" class="cfg-input"
                  v-model="currentApiKey" :placeholder="currentKeyMasked || '留空使用 .env 配置'" />
                <button class="btn-eye" @click="showKey=!showKey">{{ showKey ? '🙈' : '👁' }}</button>
              </div>
              <div style="font-size:11px;color:var(--qt-text-3);margin-top:4px;font-family:var(--font-num)">
                当前: {{ currentKeyMasked || '使用 .env' }}
              </div>
            </div>
            <div style="display:flex;gap:8px">
              <button class="btn btn-ghost" style="flex:1" :disabled="saving.apikey" @click="saveApiKey">
                {{ saving.apikey ? '保存中...' : '保存 API Key' }}
              </button>
              <button class="btn btn-primary" style="flex:1" :disabled="saving.llm" @click="saveLLM">
                {{ saving.llm ? '...' : '保存 LLM 配置' }}
              </button>
            </div>
          </div>
        </div>

        <div class="card">
          <div class="card-header" data-tip="风控规则实时生效，保护模拟账户资金安全">风控参数</div>
          <div class="card-body">
            <div class="cfg-group">
              <label class="cfg-label" data-tip="单标的持仓总市值上限 = 账户总资产 × 此比例（2026-09 起按总资产口径，不再按可用现金）">单标最大仓位（按总资产）</label>
              <div class="risk-row"><input class="cfg-input" type="number" v-model.number="risk.max_position_pct_pct" min="5" max="100" step="5" /><span class="unit">%</span></div>
              <p v-if="numErrors.max_position_pct_pct" class="num-err">{{ numErrors.max_position_pct_pct }}</p>
            </div>
            <div class="cfg-group">
              <label class="cfg-label" data-tip="同时持有的标的数量上限">最大持仓数</label>
              <input class="cfg-input" type="number" v-model.number="risk.max_stocks" min="1" max="30" />
              <p v-if="numErrors.max_stocks" class="num-err">{{ numErrors.max_stocks }}</p>
            </div>
            <div class="cfg-group">
              <label class="cfg-label" data-tip="AI置信度低于此值的信号被自动过滤">最低置信度</label>
              <div class="risk-row"><input class="cfg-input" type="number" v-model.number="risk.min_confidence_pct" min="50" max="99" step="5" /><span class="unit">%</span></div>
              <p v-if="numErrors.min_confidence_pct" class="num-err">{{ numErrors.min_confidence_pct }}</p>
            </div>
            <div class="cfg-group">
              <label class="cfg-label" data-tip="当日总亏损超过此比例时停止所有新交易">单日亏损熔断</label>
              <div class="risk-row"><input class="cfg-input" type="number" v-model.number="risk.max_daily_loss_pct_pct" min="1" max="20" /><span class="unit">%</span></div>
              <p v-if="numErrors.max_daily_loss_pct_pct" class="num-err">{{ numErrors.max_daily_loss_pct_pct }}</p>
            </div>
            <div class="cfg-group">
              <label class="cfg-label" data-tip="个别标的亏损超过此比例自动止损">个股止损</label>
              <div class="risk-row"><input class="cfg-input" type="number" v-model.number="risk.stop_loss_pct_pct" min="3" max="30" /><span class="unit">%</span></div>
              <p v-if="numErrors.stop_loss_pct_pct" class="num-err">{{ numErrors.stop_loss_pct_pct }}</p>
            </div>
            <div class="cfg-group">
              <label class="cfg-label" data-tip="个别标的盈利超过此比例自动止盈">个股止盈</label>
              <div class="risk-row"><input class="cfg-input" type="number" v-model.number="risk.take_profit_pct_pct" min="5" max="200" /><span class="unit">%</span></div>
              <p v-if="numErrors.take_profit_pct_pct" class="num-err">{{ numErrors.take_profit_pct_pct }}</p>
            </div>

            <div class="cfg-divider"></div>
            <div class="cfg-group">
              <label class="cfg-label" data-tip="pct=固定百分比仓位，atr=根据ATR波动率动态计算仓位">仓位计算模式</label>
              <select class="cfg-input" v-model="risk.position_mode">
                <option value="pct">固定百分比</option>
                <option value="atr">ATR 动态</option>
              </select>
            </div>
            <div class="cfg-group">
              <label class="cfg-label" data-tip="pct=固定百分比止损，atr=根据ATR波动率动态止损线">止损模式</label>
              <select class="cfg-input" v-model="risk.stop_loss_mode">
                <option value="pct">固定百分比</option>
                <option value="atr">ATR 动态</option>
              </select>
            </div>
            <div class="cfg-group" v-show="risk.position_mode==='atr'">
              <label class="cfg-label" data-tip="ATR仓位模式下，每笔交易承担的风险占总资产的比例">ATR 单笔风险</label>
              <div class="risk-row"><input class="cfg-input" type="number" v-model.number="risk.atr_risk_pct_pct" min="0.5" max="5" step="0.5" /><span class="unit">%</span></div>
              <p v-if="numErrors.atr_risk_pct_pct" class="num-err">{{ numErrors.atr_risk_pct_pct }}</p>
            </div>
            <div class="cfg-group" v-show="risk.stop_loss_mode==='atr'">
              <label class="cfg-label" data-tip="ATR止损模式下，止损线 = 成本价 - N × ATR">ATR 止损倍数</label>
              <div class="risk-row"><input class="cfg-input" type="number" v-model.number="risk.atr_stop_multiplier" min="1" max="5" step="0.5" /><span class="unit">×ATR</span></div>
              <p v-if="numErrors.atr_stop_multiplier" class="num-err">{{ numErrors.atr_stop_multiplier }}</p>
            </div>

            <button class="btn btn-primary btn-save" style="margin-top:12px" :disabled="saving.risk || Object.keys(numErrors).length > 0" @click="saveRisk">
              {{ saving.risk ? '保存中...' : '保存风控参数' }}
            </button>
          </div>
        </div>
      </div>

      <!-- 行情源健康 -->
      <div class="card">
        <div class="card-header" data-tip="被行情源限流后如果继续每 0.4 秒重试，只会把封禁拖得更久。熔断后暂停请求，冷却时间指数增长，冷却结束放一个探针试探">
          行情源健康
          <span class="tag" :class="feedHardOpen ? 'tag-veto' : feedOpen.length ? 'tag-hold' : 'tag-pass'">
            {{ feedHardOpen ? `${feedHardOpen} 个接口熔断`
               : feedOpen.length ? `${feedOpen.length} 个接口待试探` : '正常' }}
          </span>
        </div>
        <div class="card-body">
          <div v-if="!feed.available" class="fd-empty">{{ feed.message || '读取中…' }}</div>
          <template v-else>
            <!-- 当前实际生效的源：东财被限流时会自动换到新浪/腾讯/同花顺，
                 不显示的话根本不知道数据来自哪里 -->
            <div class="fd-active" v-if="Object.keys(feed.active_sources || {}).length">
              <span v-for="(v, k) in feed.active_sources" :key="k" class="fa-item"
                :class="{ alt: v.src !== 'em' }"
                :data-tip="v.src === 'em' ? '主源' : '东财不可用，已自动换源'">
                {{ k }}<b>{{ v.label }}</b>
              </span>
            </div>
            <div class="fd-list">
              <div v-for="(b, name) in feed.breakers" :key="name" class="fd-row" :class="b.state">
                <span class="fd-dot" :class="b.state"></span>
                <span class="fd-name">{{ name }}</span>
                <span class="fd-state" :class="b.state"
                  :data-tip="b.state === 'half_open'
                    ? '冷却已过但还没试探成功。下次失败会以更长的冷却重新熔断'
                    : undefined">
                  {{ b.state === 'open' ? `熔断中 · ${b.retry_in}s 后重试`
                     : b.state === 'probing' ? '探针试探中'
                     : b.state === 'half_open' ? '待试探' : '正常' }}
                </span>
                <span class="fd-meta">
                  连续失败 {{ b.consecutive_fails }} · 累计 {{ b.total_fails }}
                  <template v-if="b.blocked_calls"> · 已挡掉 {{ b.blocked_calls }} 次</template>
                </span>
                <span class="fd-err" v-if="b.last_error" :title="b.last_error">
                  {{ shortErr(b.last_error) }}
                </span>
              </div>
              <div v-if="!Object.keys(feed.breakers || {}).length" class="fd-empty">
                还没有请求过上游，暂无状态
              </div>
            </div>
            <div style="background:color-mix(in srgb, var(--qt-ok) 6%, transparent);border:1px solid color-mix(in srgb, var(--qt-ok) 20%, transparent);border-radius:6px;padding:12px 16px;margin:12px 0;font-size:12px;color:var(--qt-text-2);line-height:1.7">
              ↻ <b style="color:var(--qt-ok)">限流时会怎样</b>：<b>不会断数据</b> —— 自动换到独立上游继续取：
              个股K线 东财→新浪→腾讯，ETF K线 东财→新浪，资金流 东财→同花顺，最后才是 BaoStock。分析照常跑完。
              熔断期间不再请求原上游 —— 硬扛着重试只会把封禁拖更久。
              节流 {{ feed.throttle_interval }}s/次，连续失败 {{ feed.fail_threshold }} 次熔断，
              冷却 {{ feed.cooldown_base }}s 起指数增长、上限 {{ Math.round((feed.cooldown_max||0)/60) }} 分钟。
              <br>各家复权基准不同，换源期间的 K 线只在内存里用，<b>不写入本地库</b>，避免价格序列留接缝。
            </div>
            <div style="display:flex;gap:8px">
              <button class="btn btn-ghost" style="flex:1" :disabled="feedBusy" @click="loadFeed">刷新状态</button>
              <button class="btn btn-ghost" style="flex:1" :disabled="feedBusy || !feedOpen.length"
                @click="resetFeed">立即解除熔断</button>
            </div>
          </template>
        </div>
      </div>

      <!-- K线本地库存 -->
      <div class="card">
        <div class="card-header" data-tip="历史日线存在本地 MongoDB，选股/分析/回测优先读库，只有缺的那几天才联网，既快也不会把行情源打限流">
          K线本地库存
          <span class="tag" :class="bars.bars ? 'tag-pass' : 'tag-hold'">
            {{ bars.bars ? '已建库' : '空库' }}
          </span>
        </div>
        <div class="card-body">
          <div class="bar-stats">
            <div class="bar-stat">
              <div class="bar-stat-val">{{ (bars.bars || 0).toLocaleString() }}</div>
              <div class="bar-stat-label">K线条数</div>
            </div>
            <div class="bar-stat">
              <div class="bar-stat-val">{{ bars.codes || 0 }}</div>
              <div class="bar-stat-label">标的数</div>
            </div>
            <div class="bar-stat">
              <div class="bar-stat-val">{{ bars.size_mb || 0 }}<span class="bar-unit">MB</span></div>
              <div class="bar-stat-label">占用空间</div>
            </div>
            <div class="bar-stat">
              <div class="bar-stat-val bar-stat-date">{{ bars.oldest || '—' }}</div>
              <div class="bar-stat-label">最早日期</div>
            </div>
            <div class="bar-stat">
              <div class="bar-stat-val bar-stat-date">{{ bars.newest || '—' }}</div>
              <div class="bar-stat-label">最新日期</div>
            </div>
          </div>
          <div style="background:color-mix(in srgb, var(--qt-accent-2) 6%, transparent);border:1px solid color-mix(in srgb, var(--qt-accent-2) 18%, transparent);border-radius:6px;padding:12px 16px;margin-bottom:12px;font-size:12px;color:var(--qt-text-2);line-height:1.7">
            💾 <b style="color:var(--qt-accent-2)">为什么要建库</b>：历史日线是不变的数据，以前只存在内存里，后端一重启就全量重拉，同一批数据反复请求几百次 —— 这正是被行情源限流的原因。建库后每天最多补一根当日 K 线，实测冷启动取数从 0.88s 降到 0.01s。一只标的 3 年约 0.08 MB，几十只标的十年也就十几 MB。
          </div>
          <div style="display:flex;gap:8px;align-items:center">
            <select class="cfg-input" v-model.number="barYears" style="width:120px">
              <option :value="1">1 年</option>
              <option :value="3">3 年</option>
              <option :value="5">5 年</option>
              <option :value="10">10 年</option>
            </select>
            <button class="btn btn-ghost" style="flex:1" :disabled="warming" @click="loadBars">刷新库存</button>
            <button class="btn btn-primary" style="flex:2" :disabled="warming" @click="warmupBars">
              {{ warming ? '预热中，请稍候…' : '预热 K线库（自选池 + 持仓）' }}
            </button>
          </div>
        </div>
      </div>

      <!-- 邮件推送 -->
      <div class="card">
        <div class="card-header" data-tip="分析完成后自动将 AI 报告发送到指定邮箱，内容由 AI 二次优化，带教学解释">
          邮件推送
          <span class="tag" :class="email.enabled ? 'tag-pass' : 'tag-hold'">
            {{ email.enabled ? '已启用' : '未启用' }}
          </span>
        </div>
        <div class="card-body">
          <div class="cfg-group">
            <label class="cfg-label" data-tip="开启后，每次 AI 分析完成都会自动发送报告邮件">开启邮件推送</label>
            <div class="toggle-row">
              <button class="toggle-btn" :class="{ on: email.enabled }"
                @click="email.enabled = !email.enabled">
                <span class="toggle-knob"></span>
              </button>
              <span style="font-size:13px;color:var(--qt-text-2)">
                {{ email.enabled ? '分析完成后自动发送' : '仅手动触发' }}
              </span>
            </div>
          </div>
          <div class="email-grid">
            <div class="cfg-group">
              <label class="cfg-label" data-tip="用于发送邮件的 QQ 邮箱地址">发件邮箱</label>
              <input class="cfg-input" v-model="email.sender" placeholder="例：123456@qq.com" />
            </div>
            <div class="cfg-group">
              <label class="cfg-label" data-tip="AI 报告的接收邮箱">收件邮箱</label>
              <input class="cfg-input" v-model="email.receiver" placeholder="例：target@gmail.com" />
            </div>
            <div class="cfg-group">
              <label class="cfg-label" data-tip="QQ邮箱授权码：登录 mail.qq.com → 账户 → SMTP → 生成授权码（非登录密码）">
                发件箱授权码
              </label>
              <div class="apikey-row">
                <input :type="showEmailPwd ? 'text' : 'password'" class="cfg-input"
                  v-model="email.password" placeholder="QQ邮箱授权码（非登录密码）" />
                <button class="btn-eye" @click="showEmailPwd=!showEmailPwd">{{ showEmailPwd ? '🙈' : '👁' }}</button>
              </div>
              <div style="font-size:11px;color:var(--qt-text-3);margin-top:4px;font-family:var(--font-num)">
                ⚠ 授权码不是登录密码！在 QQ邮箱设置→账户→开启SMTP→生成授权码
              </div>
            </div>
          </div>
          <div style="background:color-mix(in srgb, var(--qt-accent) 7%, transparent);border:1px solid color-mix(in srgb, var(--qt-accent) 20%, transparent);border-radius:6px;padding:12px 16px;margin-bottom:12px;font-size:12px;color:var(--qt-text-2);line-height:1.7">
            📬 <b style="color:var(--qt-accent)">邮件内容说明</b>：每次分析完成后，AI 会将所有信号汇总，用通俗语言解释每个操作建议的含义、置信度/风险评分的意思，并附上投资小课堂。内容由配置的大模型生成，适合投资小白阅读。
          </div>
          <div style="display:flex;gap:8px">
            <button class="btn btn-ghost" style="flex:1" :disabled="testingEmail" @click="testEmail">
              {{ testingEmail ? '发送中...' : '发送测试邮件' }}
            </button>
            <button class="btn btn-primary" style="flex:1" :disabled="saving.email" @click="saveEmail">
              {{ saving.email ? '保存中...' : '保存邮件配置' }}
            </button>
          </div>
        </div>
      </div>

    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { api } from '../api'
import { useToastStore } from '../stores/toast'
import { typeOptions, screenTypeOptions, typeColorOf, typeLabelOf, typeStyleOf } from '../utils/instrumentType'

const toastStore = useToastStore()

const watchlist = ref([])
const llm       = ref({ provider:'deepseek', deep_model:'', quick_model:'', base_url:'' })
const risk      = ref({ max_position_pct_pct:20, max_stocks:5, min_confidence_pct:65,
                        max_daily_loss_pct_pct:3, stop_loss_pct_pct:8, take_profit_pct_pct:20,
                        position_mode:'pct', stop_loss_mode:'pct', atr_risk_pct_pct:1, atr_stop_multiplier:2.0 })
const screening = ref({ enabled:true, top_n:15, deep_rounds:3, deploy_cash_pct_pct:70,
                         deep_analyze_limit:5, analyze_parallel:2,
                         min_amount_wan:5000, min_volume_ratio:1.2, max_pct_chg:8,
                         min_pct_chg:-8, exclude_st:true, instrument_types:['stock','etf_sector'] })
const modeConfig = ref({
  sim:  { auto_analyze: true,  auto_screen: true  },
  real: { auto_analyze: false, auto_screen: false },
})
const email     = ref({ enabled:false, sender:'', password:'', receiver:'', smtp_host:'smtp.qq.com', smtp_port:465 })
const showEmailPwd = ref(false)
const testingEmail = ref(false)
const bars      = ref({})           // K线本地库存统计
const barYears  = ref(3)
const warming   = ref(false)
const feed      = ref({})           // 行情源熔断状态
const feedBusy  = ref(false)
// half_open 也算「未恢复」：解除按钮要能用，tag 也不该显示成正常
const feedOpen  = computed(() =>
  Object.entries(feed.value.breakers || {})
    .filter(([, b]) => b.state === 'open' || b.state === 'half_open'))
// 上游报错基本都是 RemoteDisconnected 那一长串，列表里只留类型名
const shortErr = e => String(e).split(':')[0].trim()
// 真正熔断中（挡请求）的个数，和「待试探」区分开
const feedHardOpen = computed(() =>
  Object.values(feed.value.breakers || {}).filter(b => b.state === 'open').length)
const saving    = ref({ watchlist:false, llm:false, risk:false, apikey:false, screening:false, modeConfig:false, email:false })
const apiKeys   = ref({})
const currentApiKey = ref('')
const showKey   = ref(false)

const currentKeyMasked = computed(() => apiKeys.value[llm.value.provider] || '')

// 数字字段就地校验：后端 routes.py 的 settings 模型只有 Optional[int/float]，
// 没有 Field(ge=, le=) 约束，所以范围对齐「页面既有 input min/max」与后端
// 实际夹取（scheduler.py:442 把 analyze_parallel 夹在 1–8）；没有上下限的
// 字段（min_amount_wan）只要求 > 0。返回 {字段: 中文提示}，空对象即全部合法。
const numErrors = computed(() => {
  const err = {}
  const sc = screening.value
  const rk = risk.value
  const isNum = v => typeof v === 'number' && Number.isFinite(v)
  const intRange = (v, min, max) => {
    if (!isNum(v)) return '请填写有效数字'
    if (!Number.isInteger(v)) return `需为 ${min}–${max} 的整数`
    if (v < min || v > max) return `需在 ${min}–${max} 之间`
    return ''
  }
  const range = (v, min, max) => {
    if (!isNum(v)) return '请填写有效数字'
    if (v < min || v > max) return `需在 ${min}–${max} 之间`
    return ''
  }
  const positive = v => {
    if (!isNum(v)) return '请填写有效数字'
    if (v <= 0) return '需大于 0'
    return ''
  }
  const check = (field, msg) => { if (msg) err[field] = msg }

  check('top_n',              intRange(sc.top_n, 1, 50))
  check('deep_rounds',        intRange(sc.deep_rounds, 2, 10))
  check('deep_analyze_limit', intRange(sc.deep_analyze_limit, 1, 20))
  check('analyze_parallel',   intRange(sc.analyze_parallel, 1, 8))
  check('deploy_cash_pct_pct', range(sc.deploy_cash_pct_pct, 5, 100))
  check('min_amount_wan',     positive(sc.min_amount_wan))
  check('min_volume_ratio',   range(sc.min_volume_ratio, 0.5, 10))
  check('max_pct_chg',        range(sc.max_pct_chg, 0, 10))
  check('min_pct_chg',        range(sc.min_pct_chg, -20, 0))

  check('max_position_pct_pct',   range(rk.max_position_pct_pct, 5, 100))
  check('max_stocks',             intRange(rk.max_stocks, 1, 30))
  check('min_confidence_pct',     range(rk.min_confidence_pct, 50, 99))
  check('max_daily_loss_pct_pct', range(rk.max_daily_loss_pct_pct, 1, 20))
  check('stop_loss_pct_pct',      range(rk.stop_loss_pct_pct, 3, 30))
  check('take_profit_pct_pct',    range(rk.take_profit_pct_pct, 5, 200))
  // ATR 字段只在对应模式展开时才校验：隐藏起来的旧值不该拦住保存
  if (rk.position_mode === 'atr')  check('atr_risk_pct_pct', range(rk.atr_risk_pct_pct, 0.5, 5))
  if (rk.stop_loss_mode === 'atr') check('atr_stop_multiplier', range(rk.atr_stop_multiplier, 1, 5))
  return err
})

// 监控列表 / 选股标的类型：标签与颜色统一来自 utils/instrumentType.js
// （选股列表比监控列表少"港股通"，因为 AkShare A 股接口不含港股）

const selectedTypeLabels = computed(() =>
  (screening.value.instrument_types || [])
    .map(v => screenTypeOptions().find(t=>t.value===v)?.label || v)
    .join('、')
)

function toggleType(val) {
  const types = screening.value.instrument_types || []
  const idx = types.indexOf(val)
  if (idx >= 0) types.splice(idx, 1)
  else types.push(val)
  screening.value.instrument_types = [...types]
}

// 代码自动识别（与 backend/engine/screener.py 的 _BROAD_ETF/_STRATEGY_ETF 保持一致）
const BROAD_ETF = new Set([
  '510300','510330','159300','159919','510500','512500','159922',
  '512100','159633','159845','560010','159552','563300','563220','159361',
  '510050','510180','510210','510760','159915','159949','159952',
  '588000','588080','588030','588220','159673','159901'])
const STRATEGY_ETF = new Set([
  '510880','512890','563020','515450','515100','515300',
  '515080','515180','561580','159307','159207','159201','159221','159263'])
const STRATEGY_NAME_KEYS = ['红利','低波','股息','现金流','价值']
const BROAD_NAME_KEYS = ['沪深300','中证300','中证500','中证1000','中证2000','中证A500',
  'A500','上证50','上证180','上证指数','创业板','科创50','科创100','深证100','中证100','中证800']
const OPAQUE_NAME_KEYS = ['债','货币','现金','黄金','白银','上海金','原油','石油','油气',
  '豆粕','期货','能源化工','有色','商品','巴西','美国','纳指','标普','日经','德国','法国',
  '恒生','港股','中概','海外']
function classifyEtf(pure, name) {
  const text = String(name || '')
  if (text) {
    if (OPAQUE_NAME_KEYS.some(k => text.includes(k))) return 'etf_sector'
    if (STRATEGY_NAME_KEYS.some(k => text.includes(k))) return 'etf_strategy'
    if (BROAD_NAME_KEYS.some(k => text.includes(k))) return 'etf_broad'
  }
  if (BROAD_ETF.has(pure)) return 'etf_broad'
  if (STRATEGY_ETF.has(pure)) return 'etf_strategy'
  return 'etf_sector'
}
function detectType(code, name) {
  const c = code.trim().toUpperCase()
  if (c.endsWith('.HK')) return 'hk'
  const pure = c.split('.')[0]
  if (!/^\d{6}$/.test(pure)) return 'stock'
  if (['11','12'].includes(pure.slice(0,2))) return 'bond_convert'
  if (['50','51','52','56','57','15','16','18','58'].includes(pure.slice(0,2)))
    return classifyEtf(pure, name)
  return 'stock'
}
async function autoDetect(i) {
  const item = watchlist.value[i]
  if (!item?.code?.trim()) return
  item.type = detectType(item.code, item.name)
  try {
    const res = await fetch(`/api/detect/${item.code}`)
    const data = await res.json()
    if (data.name) item.name = data.name
    if (data.type) item.type = data.type
  } catch {}
}
function addItem(type) { watchlist.value.push({ code:'', name:'', type }) }

const providers = [
  {label:'DeepSeek（推荐）',   value:'deepseek'},
  {label:'Kimi · 月之暗面',   value:'kimi'},
  {label:'MiniMax',           value:'minimax'},
  {label:'Qwen · 阿里百炼',   value:'qwen'},
  {label:'SiliconFlow',       value:'siliconflow'},
  {label:'OpenRouter',        value:'openrouter'},
  {label:'OpenAI',            value:'openai'},
  {label:'Anthropic · Claude',value:'anthropic'},
  {label:'OpenCode-Go',       value:'opencode'},
  {label:'Ollama · 本地',     value:'ollama'},
]
const needBaseUrl = computed(() => ['kimi','minimax','opencode','ollama'].includes(llm.value.provider))
const defaults = {
  deepseek:   {deep:'deepseek-reasoner',quick:'deepseek-chat',url:''},
  kimi:       {deep:'moonshot-v1-32k',quick:'moonshot-v1-8k',url:'https://api.moonshot.cn/v1'},
  minimax:    {deep:'abab6.5s-chat',quick:'abab5.5s-chat',url:'https://api.minimax.chat/v1'},
  qwen:       {deep:'qwen-max',quick:'qwen-turbo',url:''},
  siliconflow:{deep:'deepseek-ai/DeepSeek-R1',quick:'deepseek-ai/DeepSeek-V3',url:''},
  openrouter: {deep:'openai/o3-mini',quick:'openai/gpt-4o-mini',url:''},
  openai:     {deep:'o4-mini',quick:'gpt-4o-mini',url:''},
  anthropic:  {deep:'claude-opus-4-0',quick:'claude-haiku-3-5-latest',url:''},
  opencode:   {deep:'deepseek-v4-pro',quick:'deepseek-v4-flash',url:'https://opencode.ai/zen/go/v1'},
  ollama:     {deep:'qwen3',quick:'qwen3',url:'http://localhost:11434'},
}
function onProviderChange(val) {
  const d = defaults[val]||{}
  llm.value.deep_model=d.deep||''; llm.value.quick_model=d.quick||''; llm.value.base_url=d.url||''
  currentApiKey.value = ''
}

onMounted(async () => {
  const res = await api.getSettings()
  const cfg = res.data
  watchlist.value = JSON.parse(JSON.stringify(cfg.watchlist||[]))
  llm.value = {...cfg.llm}
  const r = cfg.risk
  risk.value = {
    max_position_pct_pct:   Math.round(r.max_position_pct   *100),
    max_stocks:             r.max_stocks,
    min_confidence_pct:     Math.round(r.min_confidence      *100),
    max_daily_loss_pct_pct: Math.round(r.max_daily_loss_pct  *100),
    stop_loss_pct_pct:      Math.round(r.stop_loss_pct        *100),
    take_profit_pct_pct:    Math.round(r.take_profit_pct      *100),
    position_mode:          r.position_mode || 'pct',
    stop_loss_mode:         r.stop_loss_mode || 'pct',
    atr_risk_pct_pct:       Math.round((r.atr_risk_pct ?? 0.01) * 100),
    atr_stop_multiplier:    r.atr_stop_multiplier ?? 2.0,
  }
  modeConfig.value.sim  = { auto_analyze: cfg.sim?.auto_analyze  ?? true,  auto_screen: cfg.sim?.auto_screen  ?? true  }
  modeConfig.value.real = { auto_analyze: cfg.real?.auto_analyze ?? false, auto_screen: cfg.real?.auto_screen ?? false }

  const sc = cfg.screening || {}
  screening.value = {
    enabled:          sc.enabled ?? true,
    top_n:            sc.top_n ?? 15,
    deep_rounds:      sc.deep_rounds ?? 3,
    deep_analyze_limit: sc.deep_analyze_limit ?? 5,
    analyze_parallel: sc.analyze_parallel ?? 2,
    deploy_cash_pct_pct: Math.round((sc.deploy_cash_pct ?? 0.7) * 100),
    min_amount_wan:   sc.min_amount ? sc.min_amount / 10000 : 5000,
    min_volume_ratio: sc.min_volume_ratio ?? 1.2,
    max_pct_chg:      sc.max_pct_chg ?? 8,
    min_pct_chg:      sc.min_pct_chg ?? -8,
    exclude_st:       sc.exclude_st ?? true,
    instrument_types: sc.instrument_types ?? ['stock','etf_sector'],
  }
  try {
    const kr = await fetch('/api/settings/apikeys')
    apiKeys.value = await kr.json()
  } catch {}
  try {
    const er = await api.getEmailConfig()
    email.value = { ...email.value, ...er.data, password: '' }  // 密码不回填（脱敏）
  } catch {}
  loadBars()
  loadFeed()
})

async function loadFeed() {
  feedBusy.value = true
  try {
    const r = await fetch('/api/feed/status')
    feed.value = await r.json()
  } catch (e) {
    feed.value = { available: false, message: '读取失败：' + e }
  } finally { feedBusy.value = false }
}

async function resetFeed() {
  feedBusy.value = true
  try {
    const r = await fetch('/api/feed/reset', { method: 'POST' })
    const d = await r.json()
    showToast(d.message || '已解除')
  } catch (e) {
    toastStore.error('解除失败：' + e)
  } finally {
    feedBusy.value = false
    loadFeed()
  }
}

async function loadBars() {
  try {
    const r = await fetch('/api/bars/stats')
    bars.value = await r.json()
  } catch {}
}

async function warmupBars() {
  warming.value = true
  try {
    const r = await fetch('/api/bars/warmup', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ years: barYears.value }),
    })
    const d = await r.json()
    showToast(d.message || '预热完成')
    await loadBars()
  } catch (e) {
    toastStore.error('预热失败：' + e)
  } finally { warming.value = false }
}

function showToast(msg) {
  if (/失败|错误|无效|不能|请/.test(msg)) toastStore.error(msg)
  else toastStore.success(msg)
}

async function saveModeConfig(mode) {
  saving.value.modeConfig = true
  try {
    await api.updateModeConfig(mode, modeConfig.value[mode])
    showToast(`${mode === 'sim' ? '模拟' : '实盘'}账户配置已保存`)
  } finally { saving.value.modeConfig = false }
}

async function saveWatchlist() {
  saving.value.watchlist=true
  try { await api.updateWatchlist(watchlist.value.filter(w=>w.code?.trim())); showToast('监控列表已保存') }
  finally { saving.value.watchlist=false }
}
async function saveScreening() {
  saving.value.screening=true
  const sc = screening.value
  try {
    await api.updateScreening({
      enabled:          sc.enabled,
      top_n:            sc.top_n,
      deep_rounds:      Math.max(2, Math.min(sc.deep_rounds || 3, 10)),
      deep_analyze_limit: Math.max(1, Math.min(sc.deep_analyze_limit || 5, 20)),
      analyze_parallel: Math.max(1, Math.min(sc.analyze_parallel || 2, 8)),
      deploy_cash_pct:  Math.max(5, Math.min(sc.deploy_cash_pct_pct || 70, 100)) / 100,
      min_amount:       (sc.min_amount_wan || 5000) * 10000,
      min_volume_ratio: sc.min_volume_ratio,
      max_pct_chg:      sc.max_pct_chg,
      min_pct_chg:      sc.min_pct_chg,
      exclude_st:       sc.exclude_st,
      instrument_types: sc.instrument_types,
    })
    showToast('选股配置已保存')
  } finally { saving.value.screening=false }
}
async function saveLLM() {
  saving.value.llm=true
  try { await api.updateLLM(llm.value); showToast('LLM 配置已保存') }
  finally { saving.value.llm=false }
}
async function saveApiKey() {
  if (!currentApiKey.value.trim()) return
  saving.value.apikey=true
  try {
    await fetch('/api/settings/apikeys',{method:'PUT',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({provider:llm.value.provider,api_key:currentApiKey.value.trim()})})
    const kr = await fetch('/api/settings/apikeys')
    apiKeys.value = await kr.json()
    currentApiKey.value=''
    showToast(`${llm.value.provider} API Key 已保存`)
  } finally { saving.value.apikey=false }
}
async function saveEmail() {
  saving.value.email = true
  try {
    await api.updateEmailConfig(email.value)
    showToast('邮件配置已保存')
  } catch(e) {
    showToast('保存失败: ' + (e.response?.data?.detail || e.message))
  } finally { saving.value.email = false }
}
async function testEmail() {
  testingEmail.value = true
  try {
    const r = await api.sendTestEmail()
    showToast(r.data.message)
  } catch(e) {
    showToast('发送失败: ' + (e.response?.data?.detail || e.message))
  } finally { testingEmail.value = false }
}
async function saveRisk() {
  saving.value.risk=true
  const r=risk.value
  try {
    await api.updateRisk({
      max_position_pct:   r.max_position_pct_pct   /100,
      max_stocks:         r.max_stocks,
      min_confidence:     r.min_confidence_pct      /100,
      max_daily_loss_pct: r.max_daily_loss_pct_pct  /100,
      stop_loss_pct:      r.stop_loss_pct_pct        /100,
      take_profit_pct:    r.take_profit_pct_pct      /100,
      position_mode:      r.position_mode,
      stop_loss_mode:     r.stop_loss_mode,
      atr_risk_pct:       r.atr_risk_pct_pct         /100,
      atr_stop_multiplier:r.atr_stop_multiplier,
    })
    showToast('风控参数已保存')
  } finally { saving.value.risk=false }
}
</script>

<style scoped>
.mode-dot-sm { width:8px;height:8px;border-radius:50%;flex-shrink:0;display:inline-block; }
.mode-dot-sm.sim  { background:#5b8def;box-shadow:0 0 5px #5b8def; }
.mode-dot-sm.real { background:var(--qt-ok);box-shadow:0 0 5px var(--qt-ok); }

.type-legend  { display:flex;gap:8px;flex-wrap:wrap;margin-bottom:16px; }
.type-badge   { padding:3px 10px;border-radius:4px;font-size:11px;font-family:var(--font-num);letter-spacing:.5px;border:1px solid; }
.watch-list   { display:flex;flex-direction:column;gap:8px;margin-bottom:12px;max-width:860px; }
.watch-row    { display:flex;align-items:center;gap:8px; }
.watch-type-dot { width:10px;height:10px;border-radius:50%;flex-shrink:0; }
.code-input   { width:160px!important;flex-shrink:0; }
.name-input   { flex:1; }
.type-select  { width:100px!important;flex-shrink:0;font-size:12px;padding:8px 6px; }
.quick-add    { display:flex;gap:8px;flex-wrap:wrap;padding-top:4px; }
.btn-add-type { padding:5px 12px;border-radius:5px;font-size:12px;font-family:var(--font-num);cursor:pointer;border:1px solid;background:transparent;transition:opacity .2s;min-height:30px;display:inline-flex;align-items:center; }
.btn-add-type:hover { opacity:.7; }

.cfg-divider { border-top:1px solid var(--qt-line);margin:8px 0;opacity:.5; }

/* 数字字段的非法提示：红=涨色，项目里错误态一贯用 --qt-up */
.num-err { color:var(--qt-up); font-size:11px; margin:2px 0 0; }

/* 选股配置 */
/* 3 列必须写 minmax(0,1fr)：`1fr` 的隐含最小值是 min-content，而一列内容的下限
   被 `.risk-row`（112px 数字框 + 8px gap + 单位）和 `.toggle-row`（44px 开关 + 文案）
   顶到 ~135px，三列 ≈430px；390px 手机上卡片内容区只有 ~330px，多出来的就顶到卡片外。 */
.screening-grid { display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;margin-bottom:4px; }

.type-checkboxes { display:flex;flex-wrap:wrap;gap:10px; }
.type-checkbox {
  display:flex; align-items:center; gap:6px;
  padding:8px 14px; border-radius:6px;
  border:1px solid var(--qt-line);
  cursor:pointer; font-size:13px;
  color:var(--qt-text-2);
  background:var(--qt-bg-page);
  transition:all .18s;
  user-select:none;
}
.type-checkbox:hover { border-color:var(--qt-accent); color:var(--qt-text-1); }
.type-checkbox.active { font-weight:500; }
.check-mark { width:16px;text-align:center;font-size:11px; }
.type-desc  { font-size:10px;color:var(--qt-text-3);font-family:var(--font-num);margin-left:2px; }

/* 开关 */
.toggle-row { display:flex;align-items:center;gap:10px; }
.toggle-btn {
  width:44px; min-width:44px; min-height:34px; border-radius:17px;
  background:var(--qt-surface-2); border:1px solid var(--qt-line);
  position:relative; cursor:pointer;
  transition:background .2s,border-color .2s;
}
.toggle-btn.on { background:var(--qt-accent); border-color:var(--qt-accent); }
/* 轨道 34px 高（border-box，1px 边框 → 内高 32）；圆点沿用原设计的 3px 内缩：
   26 = 32 - 3*2，top 仍是 3，垂直居中。横向 on 位移 = 42 - 26 - 3 = 13。 */
.toggle-knob {
  position:absolute; top:3px; left:3px;
  width:26px; height:26px; border-radius:50%;
  background:#fff; transition:left .2s;
  display:block;
}
.toggle-btn.on .toggle-knob { left:13px; }

.cfg-group { margin-bottom:12px;min-width:0; }
.cfg-label { display:block;font-size:11px;font-family:var(--font-num);letter-spacing:1.5px;color:var(--qt-text-3);text-transform:uppercase;margin-bottom:6px;cursor:default;
  white-space:normal;overflow-wrap:anywhere; }  /* 长标签在窄列里换行，而不是把列顶宽 */
.cfg-input { width:100%;max-width:100%;min-width:0;background:var(--qt-bg-page);border:1px solid var(--qt-line);border-radius:6px;padding:9px 12px;color:var(--qt-text-1);font-family:var(--font-num);font-size:13px;outline:none;transition:border-color .2s; }
.cfg-input:focus { border-color:var(--qt-accent); }
.cfg-select { width:100%;background:var(--qt-bg-page);border:1px solid var(--qt-line);border-radius:6px;padding:9px 12px;color:var(--qt-text-1);font-family:var(--font-ui);font-size:13px;outline:none;cursor:pointer; }
.apikey-row { display:flex;gap:6px;min-width:0; }
.apikey-row .cfg-input { flex:1 1 0;min-width:0; }
.btn-eye { background:var(--qt-bg-page);border:1px solid var(--qt-line);border-radius:6px;padding:0 10px;cursor:pointer;font-size:14px;color:var(--qt-text-2);transition:border-color .2s;flex-shrink:0; }
.btn-eye:hover { border-color:var(--qt-accent); }
.risk-row { display:flex;align-items:center;gap:8px;flex-wrap:wrap;min-width:0; }
/* 能缩到 112px 以下：写死 112 + 单位在窄列里会顶出列（390px 下就是这一条在撑卡片） */
.risk-row .cfg-input { flex:0 1 112px; width:112px; min-width:0; }
/* 数字字段不该铺满整列：输入框和单位贴在一起才好读 */
.screening-grid .cfg-group > .cfg-input { width:112px; }
.btn-save { min-width:140px; align-self:flex-start; }
.unit { font-family:var(--font-num);font-size:13px;color:var(--qt-accent);flex-shrink:0; }
.btn-del { background:transparent;border:1px solid color-mix(in srgb, var(--qt-up) 30%, transparent);color:var(--qt-up);border-radius:5px;width:32px;height:32px;cursor:pointer;font-size:12px;flex-shrink:0;transition:background .2s; }
.btn-del:hover { background:color-mix(in srgb, var(--qt-up) 10%, transparent); }
/* 邮件三列同理：`.cfg-input` 是 width:100%，但 input 的 min-content 是浏览器默认尺寸
   （size 属性 ~20 字符），三列同样会把卡片顶破。 */
.email-grid { display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;margin:12px 0; }
.fd-active { display:flex;flex-wrap:wrap;gap:8px;margin-bottom:10px; }
.fa-item { font-size:11px;color:var(--qt-text-2);background:var(--qt-bg-page);
  border:1px solid var(--qt-line);border-radius:5px;padding:4px 9px; }
.fa-item b { color:var(--qt-ok);margin-left:6px;font-family:var(--font-num); }
/* 换过源的标琥珀色 —— 数据还在，但不是主源，值得看一眼 */
.fa-item.alt { border-color:color-mix(in srgb, var(--qt-accent) 35%, transparent);cursor:help; }
.fa-item.alt b { color:var(--qt-warn); }
.fd-empty { color:var(--qt-text-3);font-size:12px;text-align:center;padding:16px 0; }
.fd-list { display:flex;flex-direction:column;gap:1px; }
.fd-row { display:flex;align-items:center;gap:10px;padding:9px 12px;background:var(--qt-bg-page);
  border:1px solid var(--qt-line);border-radius:6px;font-size:12px;flex-wrap:wrap; }
.fd-row.open { background:color-mix(in srgb, var(--qt-up) 6%, transparent);border-color:color-mix(in srgb, var(--qt-up) 22%, transparent); }
.fd-dot { width:7px;height:7px;border-radius:50%;background:var(--qt-ok);flex-shrink:0; }
.fd-dot.open { background:var(--qt-up); }
.fd-dot.probing, .fd-dot.half_open { background:var(--qt-warn); }
.fd-name { font-family:var(--font-num);color:var(--qt-text-1);min-width:170px; }
.fd-state { font-size:11px;color:var(--qt-ok); }
.fd-state.open { color:var(--qt-up);font-weight:600; }
.fd-state.probing, .fd-state.half_open { color:var(--qt-warn);cursor:help; }
.fd-meta { font-size:10px;color:var(--qt-text-3);font-family:var(--font-num);margin-left:auto; }
.fd-err { font-size:10px;color:var(--qt-text-3);font-family:var(--font-num);
  border:1px solid var(--qt-line);border-radius:3px;padding:0 5px;cursor:help; }
.bar-stats { display:grid;grid-template-columns:repeat(5,1fr);gap:10px;margin-bottom:14px; }
.bar-stat { background:var(--qt-bg-page);border:1px solid var(--qt-line);border-radius:6px;padding:12px 10px;text-align:center; }
.bar-stat-val { font-family:var(--font-num);font-size:20px;font-weight:600;color:var(--qt-accent);line-height:1.2; }
.bar-stat-date { font-size:13px;color:var(--qt-text-1); }
.bar-unit { font-size:12px;color:var(--qt-text-3);margin-left:2px; }
.bar-stat-label { font-size:11px;color:var(--qt-text-3);margin-top:5px; }
@media (max-width:900px) { .bar-stats { grid-template-columns:repeat(2,1fr); } }
/* 手机端：标的行四个控件排不下，改成两列网格 */
@media (max-width:640px) {
  .watch-row { display:grid; grid-template-columns:1fr auto; gap:8px; }
  .watch-type-dot { display:none; }
  .code-input, .name-input { grid-column:1 / -1; width:100% !important; }
  .type-select { grid-column:1; width:100% !important; }
  .btn-del { grid-column:2; align-self:center; }

  /* 390px 下内容区 ~330px，三列分下来每列只剩 ~100px，而一列内容的下限 ~135px：
     收成单列，标签也不用再挤成两行 */
  .screening-grid, .email-grid { grid-template-columns:minmax(0,1fr); gap:10px; }
  /* 单列后一行的宽度是够的，数字框回到固定 112px，不要被拉满整列 */
  .risk-row .cfg-input { flex:0 0 112px; }
  .cfg-label { letter-spacing:1px; }
}
@keyframes fadeIn { from{opacity:0;transform:translateY(8px)} to{opacity:1;transform:none} }
</style>
