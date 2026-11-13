"""风控引擎：信号过滤、止损止盈、仓位检查。"""
import logging
from typing import Optional

from backend import storage
from backend.config import get_config
from backend.feed import get_batch_prices
from backend.models import Action, Signal

logger = logging.getLogger(__name__)

# 停牌保护「没在工作」这句话每次进程只提示一次（风控每分钟都在跑）
_TRADABILITY_WARNED = False

# `screener_cap_includes_regime_scale` 的告警去重：同一个问题每个进程只 warning
# 一次。`calc_buy_quantity_real` 每轮分析都要调，每次都刷日志会把真问题淹掉。
_CAP_SCALE_WARNED: set[str] = set()


def _warn_cap_scale_once(kind: str, message: str, *args) -> None:
    """按 `kind` 去重地打一条 warning（只影响日志，不影响返回值）。"""
    if kind in _CAP_SCALE_WARNED:
        return
    _CAP_SCALE_WARNED.add(kind)
    logger.warning(message, *args)


def _config_bool(value) -> bool:
    """配置开关的布尔解析，与 `screener._config_bool` 逐条等价。

    YAML 里有人会把开关写成字符串，而 `bool("false")` 是 True。两处解析必须
    **完全一致**：选股按「已折算」发额度、下单却按「未折算」再折一次，就是
    0.5 × 0.5 = 0.25 那个 bug；反过来则是系数一次都没生效。
    """
    if value is None:
        return False
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("false", "0"):
            return False
        if text in ("true", "1"):
            return True
    return bool(value)


def _cap_scale_applied_by_screener() -> bool:
    """选股侧是否已把大盘档位系数折进单标上限（`screener_cap_includes_regime_scale`）。

    读取口径与 `screener._get_cap_scale` 等价：顶层键优先，其次 `screening:`
    段里的同名键；字符串按 "true"/"false"/"1"/"0" 解析，其余退回 Python 真值；
    读配置抛异常按关闭处理（= 下单侧照常乘系数，退回改动前的口径）。

    **不 import screener**：`screener` 顶层 `from backend.engine.risk import
    RiskEngine`，反向 import 会在模块加载期成环。这里只读配置、不取系数 ——
    系数取多少由调用方（`calc_buy_quantity_real`）自己决定。
    """
    try:
        # 与 `screener._get_cap_scale` 同一个入口。函数内 import 有两个原因：
        # 测试可以直接打桩 `backend.config.get_config`，配置热更新也按调用生效。
        from backend.config import get_config
        cfg = get_config() or {}
        raw = cfg.get("screener_cap_includes_regime_scale")
        if raw is None:
            screening_cfg = cfg.get("screening")
            if isinstance(screening_cfg, dict):
                raw = screening_cfg.get("screener_cap_includes_regime_scale", False)
            else:
                raw = False
    except Exception as e:
        _warn_cap_scale_once(
            "read", "读取 screener_cap_includes_regime_scale 失败，"
                    "下单侧按未折算处理（照常乘大盘系数）: %s", e)
        return False
    if isinstance(raw, str) and raw.strip().lower() not in ("true", "1", "false", "0"):
        # 无法按字面解析：值与选股侧同口径走 bool()，但要留一条线索。
        _warn_cap_scale_once(
            "parse", "screener_cap_includes_regime_scale=%r 无法按字面解析，"
                     "按 Python 真值处理（与选股侧同口径）", raw)
    return _config_bool(raw)


#: 大盘档位名（与 `market_regime.get_regime()` 的取值一一对应）。
_REGIME_NAMES = ("进攻", "中性", "防御", "未知")

#: `hold_mode_regimes` 的分隔符：配置里可以写「进攻,中性」，也可以写成列表。
_REGIME_SEPARATORS = ",，、/|;； \t"


def _parse_regime_set(value) -> frozenset:
    """把 `risk.hold_mode_regimes` 解析成档位集合；看不懂就当没配置。

    为什么容错到这种程度：这个键决定「牛市里还要不要砍仓」，配错了要么
    完全不生效（用户以为打开了），要么把防御档也关掉（那是把保险丝拔了）。
    所以：认不出的名字逐个 warning 后丢弃，类型不对整条关闭 —— 绝不让一个
    写错的字符串变成「所有档位都不离场」。
    """
    if value is None:
        return frozenset()
    if isinstance(value, str):
        raw_items = [value]
        for sep in _REGIME_SEPARATORS:
            raw_items = [part for item in raw_items for part in item.split(sep)]
    elif isinstance(value, (list, tuple, set, frozenset)):
        raw_items = [str(item) for item in value]
    else:
        logger.warning("risk.hold_mode_regimes 的取值 %r 不是字符串或列表，"
                       "已按「不启用」处理", value)
        return frozenset()
    picked = set()
    for item in raw_items:
        name = str(item).strip()
        if not name:
            continue
        if name in _REGIME_NAMES:
            picked.add(name)
        else:
            logger.warning("risk.hold_mode_regimes 里有无法识别的档位 %r"
                           "（可选：%s），已忽略", name, "、".join(_REGIME_NAMES))
    return frozenset(picked)


class RiskEngine:
    def __init__(self):
        cfg = get_config()["risk"]
        # 上一次实盘止损扫描的账本（holdings/priced/unpriced/cost_missing），
        # 由 `generate_stop_signals_real` 填写，调用方写进阶段明细。
        self.stop_scan: dict = {"holdings": 0, "priced": 0,
                                "unpriced": [], "cost_missing": [],
                                "atr_fallback": []}
        self.max_position_pct: float = cfg["max_position_pct"]
        self.max_stocks: int = cfg["max_stocks"]
        self.min_confidence: float = cfg["min_confidence"]
        # 卖出门槛单独设，比买入低：拦住卖出会把人锁在下跌里（和
        # enforce_floor「卖出绝不降级」是同一个原则）。止盈止损信号
        # confidence=1.0，不受任何门槛影响。
        self.sell_min_confidence: float = float(
            cfg.get("sell_min_confidence", 0.5))
        self.max_daily_loss_pct: float = cfg["max_daily_loss_pct"]
        self.stop_loss_pct: float = cfg["stop_loss_pct"]
        self.take_profit_pct: float = cfg["take_profit_pct"]
        self.position_mode: str = cfg.get("position_mode", "pct")
        self.stop_loss_mode: str = cfg.get("stop_loss_mode", "pct")
        self.atr_risk_pct: float = cfg.get("atr_risk_pct", 0.01)
        self.atr_stop_multiplier: float = cfg.get("atr_stop_multiplier", 2.0)
        # 大盘档位系数是否参与下单金额（默认开 = 现行行为）。
        # 关掉后 `market_position_scale()` 恒为 1.0，所有下单按
        # `总资产 × max_position_pct` 全额计算。
        #
        # 为什么做成开关（2026-11-09，第 37 轮）：5600 元本金的账户上，
        # 5 个名额 × 20% × 0.5 = 每笔 558 元 —— 一手 100 股只要股价 >5.58 元
        # 就买不起，回测 15 段里丢了 472 个名额，收益从 +4.94%/段掉到 −3.08%/段。
        # 而选股阶段的预算分配（screener._allocate_deploy_budget）用的是
        # **不含系数**的 `总资产 × max_position_pct`，两处口径本来就不一致。
        # 小账户应该关掉这个系数、同时把 max_stocks 调小（3 个名额 × 20%
        # 的 15 段读数是收益 +5.28%、回撤 5.66%，优于满配的 +4.94%/9.29%）。
        self.regime_position_scale: bool = bool(
            cfg.get("regime_position_scale", True))
        # 进攻/中性档暂停个股离场（止损/止盈）——默认关闭 = 现行行为。
        #
        # 为什么加这个键（2026-11-13，第 5 轮）：离线快照 + 5600 元口径下，
        # 同一批买入只因为多了「−8% 止损 / +20% 止盈」，15 段收益从 +6.71%/段
        # 掉到 −0.92%/段；把「进攻/中性档不生成离场信号、防御档照旧」打开后
        # 是 +8.06%/段、12/15 段更好，代价是回撤 12.60% vs 10.46%。
        # 空集（默认）时两条扫描路径逐字节不变。
        self.hold_mode_regimes: frozenset = _parse_regime_set(
            cfg.get("hold_mode_regimes"))
        # 手续费也吃现金：算「最多能买多少股」时必须把它算进去，否则最后一笔
        # 会算出一个「金额刚好等于现金」的数量，下单时再被资金不足拒掉。
        mcfg = get_config().get("matching", {}) or {}
        self.commission_rate: float = float(mcfg.get("commission_rate", 0.0003))
        self.commission_min: float = float(mcfg.get("commission_min", 5.0))

    def check_signal(self, signal: Signal, mode: str = "sim") -> tuple[bool, Optional[str]]:
        """返回 (通过, 拒绝原因)。mode='real' 时用 MySQL 实盘持仓校验。"""

        # 1. 持有信号：合法的分析结论，通过风控但不触发交易
        if signal.action == Action.HOLD:
            return True, None

        # 2. 置信度检查（买/卖分开设门槛）
        gate = (self.sell_min_confidence if signal.action == Action.SELL
                else self.min_confidence)
        if signal.confidence < gate:
            return False, (f"置信度 {signal.confidence:.2f} 低于"
                           f"{'卖出' if signal.action == Action.SELL else '买入'}阈值 {gate}")

        # 3. 单日亏损熔断（仅模拟盘检查账户亏损）
        if mode == "sim" and self._daily_loss_triggered():
            return False, "单日亏损超限，今日停止交易"

        # 4. 停牌：买卖都挡。和大盘择时不同 —— 那个只挡新开仓，停牌是
        #    根本挂不进单。止损信号尤其要早知道，否则人会以为已经跑掉了。
        ok, why = self._check_tradable(signal)
        if not ok:
            return False, why

        # 5. 大盘择时：市场整体转弱时不开新仓（卖出/止损不受影响）
        if signal.action == Action.BUY:
            ok, why = self._check_market_regime(
                getattr(signal, "instrument_type", None))
            if not ok:
                return False, why

        if signal.action == Action.BUY:
            return self._check_buy(signal, mode)
        else:
            return self._check_sell(signal, mode)

    def _check_tradable(self, signal: Signal) -> tuple[bool, str | None]:
        """停牌的标的买卖都做不成。取不到数据时放行 —— 数据缺失不该变成禁令。"""
        global _TRADABILITY_WARNED
        try:
            from backend.engine.tradability import check_tradable, status
            if not _TRADABILITY_WARNED:
                _TRADABILITY_WARNED = True
                st = status()
                if not st.get("active"):
                    # 放行是设计，但「保护没在工作」必须有人说一声：
                    # 以前这条保护从 10-22 起就是空转，日志里一句都没有。
                    logger.warning("停牌保护未生效：%s", st.get("reason") or "未知原因")
            return check_tradable(_norm_code(signal.stock_code))
        except Exception as e:
            logger.info("停牌检查不可用，本次放行: %s", str(e)[:80])
            return True, None

    def _check_market_regime(self,
                             instrument_type: str | None = None) -> tuple[bool, str | None]:
        """大盘转弱时不开新仓。

        八个技术因子都是个股维度的，看不到「整个市场在跌」。A股个股与大盘
        相关性高，大盘转熊时再好的个股信号胜率也会塌。取不到指数数据时放行
        —— 数据缺失不该变成交易禁令。

        防御档例外（2026-10-26 用户决定）：防御时**允许买宽基指数 ETF 与分散型
        策略 ETF（红利/低波/股息/价值/现金流）**，仓位按 position_scale（防御档
        0.5）打折；行业/主题 ETF、债券/商品/跨境 ETF 与个股仍然禁新开仓。理由是
        一刀切会让组合在下跌年里彻底空转（10-12~10-23 实盘连续「选出 15 只、可买
        15 只、零成交」），而宽基与红利/低波本身就是对市场整体的分散暴露，挡它等于
        挡掉「半仓跟随指数」这条最低限度的配置路径。

        2026-10-26 复核：原实现只放行白名单里的 etf_broad，而白名单混进了 512010
        医药、512880 证券、510810 上海国企，真正的红利 ETF（510880）又被标成宽基。
        现在 etf_broad / etf_strategy 由 screener._classify_etf 按名称+白名单区分。
        """
        try:
            from backend.engine.market_regime import get_regime
            r = get_regime()
        except Exception as e:
            logger.info("大盘择时不可用，本次不做市场过滤: %s", str(e)[:80])
            return True, None
        if not r.get("allow_buy", True):
            broad_only = bool(r.get("allow_buy_broad"))
            if broad_only and (instrument_type or "") in ("etf_broad", "etf_strategy"):
                return True, None
            return False, f"大盘{r['regime']}：{r['reason']}"
        return True, None

    def market_position_scale(self) -> float:
        """大盘状态对应的仓位系数 —— 中性/未知档减半。

        取不到时**不能按 1.0**：判断不了大盘就按中性档下手，否则「指数数据坏了」
        会以「满仓」的方式影响每一笔买入（与 market_regime 的未知档同口径）。
        `risk.regime_position_scale: false` 时恒为 1.0（小账户口径，见 __init__）。
        """
        if not getattr(self, "regime_position_scale", True):
            return 1.0
        try:
            from backend.engine.market_regime import get_regime
            return float(get_regime().get("position_scale", 0.5))
        except Exception:
            return 0.5

    def hold_mode_active(self) -> bool:
        """当前大盘档位是否处于「暂停离场」模式（`risk.hold_mode_regimes`）。

        只影响**个股价格触发**的卖出（止损/止盈）：仍然扫描、仍然记账，
        只是不生成卖出信号。时间型/风控型离场不受影响。

        取不到档位时必须返回 False —— 判断不了大盘就按现行规则砍仓，宁可
        多卖一次，也不要因为指数接口挂了而把止损长期关掉。
        """
        if not self.hold_mode_regimes:
            return False
        try:
            from backend.engine.market_regime import get_regime
            regime = (get_regime() or {}).get("regime")
        except Exception as e:
            logger.debug("hold_mode: 读取大盘档位失败，按不启用处理: %s", e)
            return False
        return regime in self.hold_mode_regimes

    def calc_buy_quantity(self, stock_code: str, price: float,
                          instrument_type: str | None = None) -> int:
        """计算在仓位限制内最多可买多少股（取整到手）。"""
        if not price or float(price) <= 0:
            # 没有价格就没有数量。以前这里会直接除，价格 0 抛 ZeroDivisionError
            # 把整轮分析打成「分析异常」；价格缺失时更要命的是没人发现。
            logger.warning("calc_buy_quantity: %s 没有有效价格（%s），按 0 股处理",
                           stock_code, price)
            return 0

        if self.position_mode == "atr":
            qty = self._calc_buy_qty_atr(stock_code, price, instrument_type)
            if qty is not None:
                return qty

        account = storage.get_account()
        total_assets = self._calc_total_assets(account["cash"])
        # 大盘中性档只用一半仓位 —— 方向不明时别把子弹一次打光。
        # 但选股侧已经折过系数时这里取 1.0：同一个系数只折一次（口径同
        # `calc_buy_quantity_real`，开关关闭时与改动前逐字节一致）。
        scale = (1.0 if _cap_scale_applied_by_screener()
                 else self.market_position_scale())
        max_amount = total_assets * self.max_position_pct * scale

        pos = self._get_position(stock_code)
        if pos:
            # 上限是「市值占总资产多少」，所以已经持有的部分也要按市价（就用
            # 这次要买的 price）折成金额再扣，而不是用成本价 —— 盈利的持仓按
            # 成本扣会低估占用、把仓位买超。
            already = float(pos["quantity"] or 0) * float(price)
            max_amount = max(max_amount - already, 0)

        # 仓位上限是「占总资产多少」，不是「能拿多少钱买」：满仓时总资产还很大，
        # 但现金已经不够了。实盘 `calc_buy_quantity_real` 有 min(max_amount,
        # available_cash) 这一步，模拟盘原来漏了 —— 于是会下一笔必被资金不足
        # 拒掉的大单，信号上却显示「买入」。
        max_amount = min(max_amount, float(account.get("cash") or 0))

        cash = float(account.get("cash") or 0)
        quantity = int(max_amount / price / 100) * 100
        # 扣掉手续费再确认一次：amount + commission 必须放得进现金。满仓最后一笔
        # 最容易踩这个，台账上写着「可执行」，下单却因资金不足被拒。
        while quantity > 0:
            amount = quantity * price
            commission = max(amount * self.commission_rate, self.commission_min)
            if amount + commission <= cash + 1e-6:
                break
            quantity -= 100
        return max(quantity, 0)

    def _calc_buy_qty_atr(self, stock_code: str, price: float,
                           instrument_type: str | None = None) -> int | None:
        """ATR 模式仓位：每笔风险 = capital × atr_risk_pct，quantity = risk / ATR。"""
        from backend.engine.qbot_strategies import calc_atr
        if not price or float(price) <= 0:
            return None                     # 交给调用方按 0 股处理
        code = stock_code.split(".")[0].zfill(6)
        atr = calc_atr(code, instrument_type)
        if not atr or atr <= 0:
            return None
        account = storage.get_account()
        total_assets = self._calc_total_assets(account["cash"])
        scale = (1.0 if _cap_scale_applied_by_screener()
                 else self.market_position_scale())      # 四条仓位路径里原来只有一条有
        risk_amount = total_assets * self.atr_risk_pct * scale
        qty = int(risk_amount / atr / 100) * 100
        # 单标的上限要扣掉已经持有的市值（否则 19% 的仓位还能再加 20%），
        # 并且要扣掉现金与手续费 —— ATR 路径原来既不看持仓也不看现金，
        # 只在 position_mode=atr 时才暴露，换配置就会下出必被拒的单。
        #
        # 注意这里是「股数」减法，两边必须同单位。原写法
        # `held_lots = int(qty * price / 100) * 100` 算出来是金额（元），
        # 却拿去减股数：1000 股 × ¥10 会被当成 10000 股，上限直接归零。
        max_by_pct = int(total_assets * self.max_position_pct * scale
                         / price / 100) * 100
        pos = self._get_position(stock_code)
        if pos:
            held_qty = int(float(pos["quantity"] or 0))
            max_by_pct = max(max_by_pct - held_qty, 0)
        qty = min(qty, max_by_pct)
        cash = float(account.get("cash") or 0)
        while qty > 0:
            amount = qty * price
            commission = max(amount * self.commission_rate, self.commission_min)
            if amount + commission <= cash + 1e-6:
                break
            qty -= 100
        return max(qty, 0)

    # ── 实盘风控（使用 MySQL 数据）──────────────────────────────────────────

    def check_signal_real(self, signal: Signal, holdings: list[dict],
                          summary: dict | None) -> tuple[bool, str | None]:
        """实盘风控：用 MySQL holdings + account_summary 做完整校验。

        Args:
            signal: AI 生成的交易信号
            holdings: MySQL holdings 列表
            summary: MySQL account_summary（含 available_cash、total_investment 等）

        Returns:
            (通过, 拒绝原因)
        """
        # 1. 持有信号：合法结论，通过
        if signal.action == Action.HOLD:
            return True, None

        # 2. 置信度检查（买/卖分开设门槛；卖出放宽 —— 拦住卖出会把人锁在下跌里）
        gate = (self.sell_min_confidence if signal.action == Action.SELL
                else self.min_confidence)
        if signal.confidence < gate:
            return False, (f"置信度 {signal.confidence:.2f} 低于"
                           f"{'卖出' if signal.action == Action.SELL else '买入'}阈值 {gate}")

        # 3. 卖出：先问「有没有东西可卖」，再查停牌，然后放行。
        #    这个顺序很要紧。单日亏损熔断原来排在「未持有」检查之前，于是
        #    空仓卖出被记成「实盘单日亏损超限」—— 原因和事实不符（2026-10-20
        #    511130/511090 两笔就是这样被误记的）。而熔断本身也只该拦新开仓：
        #    拦住卖出会把人锁在下跌里（与 enforce_floor「卖出绝不降级」、
        #    大盘择时只拦买入同一个原则）。
        if signal.action == Action.SELL:
            ok, why = self._check_sell_real(signal, holdings)
            if not ok:
                return False, why
            ok, why = self._check_tradable(signal)
            if not ok:
                return False, why
            return True, None

        # 4. 单日亏损熔断（实盘版）：只拦新开仓
        if self._daily_loss_triggered_real(summary or {}):
            return False, "实盘单日亏损超限，建议今日停止买入"

        # 5. 停牌：买入也要挡。实盘这条路更要紧 —— 止损被生成、被通知、被记进
        #    待办，人以为已经跑掉了，实际根本挂不进单。
        ok, why = self._check_tradable(signal)
        if not ok:
            return False, why

        # 6. 大盘择时：市场转弱时不开新仓。
        #    这条原来只在模拟盘那边有，实盘漏了 —— 而实盘才是真金白银。
        #    与模拟盘同口径：防御档仍允许宽基指数 ETF 半仓（2026-10-26）。
        ok, why = self._check_market_regime(
            getattr(signal, "instrument_type", None))
        if not ok:
            return False, why

        return self._check_buy_real(signal, holdings, summary or {})

    def calc_buy_quantity_real(self, code: str, price: float,
                                holdings: list[dict],
                                summary: dict | None,
                                instrument_type: str | None = None) -> int:
        """实盘买入量计算：基于 MySQL 可用资金和仓位上限。

        Returns:
            可买股数（取整到手），0 表示无法形成一手。
        """
        code_norm = _norm_code(code)
        available_cash = float((summary or {}).get("available_cash") or 0)
        # 总资产口径：现金 + 持仓市值。`total_investment` 是净投入，用它当总资产
        # 会让仓位上限随盈亏漂移（亏损时算大、盈利时算小）—— 见 mysql_db.account_equity。
        from backend.mysql_db import account_equity
        total_assets = account_equity(summary, holdings) or available_cash

        # ATR 模式：先用 ATR 计算理想仓位
        if self.position_mode == "atr":
            from backend.engine.qbot_strategies import calc_atr
            atr = calc_atr(code_norm, instrument_type)
            if atr and atr > 0:
                # 选股侧折过系数时这里取 1.0：同一个系数只折一次（见百分比分支）。
                scale = (1.0 if _cap_scale_applied_by_screener()
                         else self.market_position_scale())
                risk_amount = total_assets * self.atr_risk_pct * scale
                atr_qty = int(risk_amount / atr / 100) * 100
                max_by_pct = int(total_assets * self.max_position_pct * scale
                                 / price / 100) * 100
                qty = min(atr_qty, max_by_pct)
                holding = _find_holding(holdings, code_norm)
                if holding:
                    already_qty = holding.get("count") or 0
                    qty = max(qty - already_qty, 0)
                    qty = int(qty / 100) * 100
                return min(qty, int(available_cash / price / 100) * 100) if price > 0 else 0

        # 百分比模式（默认）
        # 大盘中性档只用一半仓位 —— 方向不明时别把子弹一次打光。
        # 这个系数原来只在模拟盘的百分比模式里生效，实盘两个模式都漏了。
        #
        # 但选股侧的 `_allocate_deploy_budget` 在 `screener_cap_includes_regime_scale`
        # 打开时已经把同一个系数折进单标上限（cap = 总资产 × max_position_pct × 系数）。
        # 这里再乘一次就成了 0.5 × 0.5 = 0.25：选股按 800 元发名额，下单只给 400 元，
        # 一半的额度凭空消失。两处只折一次 —— 开关打开时下单侧取 1.0，额度交给
        # 选股侧的 cap 负责；开关关闭时与改动前逐字节一致。
        scale = (1.0 if _cap_scale_applied_by_screener()
                 else self.market_position_scale())
        max_amount = total_assets * self.max_position_pct * scale

        holding = _find_holding(holdings, code_norm)
        if holding:
            already = (holding.get("count") or 0) * (holding.get("avg_cost") or price)
            max_amount = max(max_amount - already, 0)

        max_amount = min(max_amount, available_cash)

        if max_amount <= 0 or price <= 0:
            return 0
        return int(max_amount / price / 100) * 100

    def generate_stop_signals_real(self, holdings: list[dict]) -> list[Signal]:
        """扫描 MySQL 持仓，生成止损/止盈信号。

        取不到现价的持仓**不能静默跳过**：那等于「这只不监控了」，而盘中任务
        照样报 ok。扫描账本记在 `self.stop_scan` 里，由调用方写进阶段明细。

        实时行情取不到时会退到持仓表里的 `current_price`（盘中同步任务写入）。
        这个回退值可能是几分钟前、也可能停在上一个交易日 —— 决策照做（总比不
        监控好），但要在账本和理由里标明「非实时价」，不能让陈旧价冒充实时价。
        """
        self.stop_scan = {"holdings": len(holdings or []), "priced": 0,
                          "unpriced": [], "cost_missing": [], "stale": [],
                          "atr_fallback": []}
        if not holdings:
            return []
        hold_mode = self.hold_mode_active()
        if hold_mode:
            self.stop_scan["hold_mode"] = True
            logger.info("[REAL STOP] 大盘档位在 %s，本次暂停止损/止盈判断"
                        "（hold_mode_regimes）",
                        "、".join(sorted(self.hold_mode_regimes)))

        codes = [str(h["stock_code"]).zfill(6) for h in holdings if h.get("stock_code")]
        prices_live = get_batch_prices(codes) if codes else {}
        signals = []

        for h in holdings:
            code = str(h.get("stock_code", "")).zfill(6)
            if not code:
                continue
            cost = float(h.get("avg_cost") or 0)
            if cost <= 0:
                self.stop_scan["cost_missing"].append(code)
                continue
            cnt = h.get("count") or 0
            price = prices_live.get(code)
            stale = False
            if not price or price <= 0:
                price = h.get("current_price")
                stale = bool(price and price > 0)
            if not price or price <= 0:
                self.stop_scan["unpriced"].append(code)
                continue
            if stale:
                self.stop_scan["stale"].append(code)
            self.stop_scan["priced"] += 1

            if hold_mode:
                # 档位保持：只记录，不判止损/止盈（与回测 `hold_mode_regimes`
                # 同口径 —— 那边也是「保留计数器、跳过三条价格触发分支」）。
                continue

            pnl_pct = (price - cost) / cost
            itype = h.get("instrument_type") or self._infer_instrument_type(code)
            stop_line = self._get_stop_line(code, cost, itype)
            price_label = "现价（非实时，持仓表回退）" if stale else "现价"

            if price <= stop_line:
                reason = (
                    f"止损触发（{self.stop_loss_mode}）：成本 ¥{cost:.2f}，"
                    f"{price_label} ¥{price:.2f}，止损线 ¥{stop_line:.2f}，"
                    f"亏损 {pnl_pct:.1%}，持仓 {cnt} 股"
                )
                logger.warning(f"[REAL STOP LOSS] {code} {reason}")
                signals.append(Signal(
                    stock_code=code, action=Action.SELL,
                    target_price=price,
                    confidence=1.0, risk_score=1.0,
                    reasoning=reason, passed_risk=True,
                    instrument_type=itype,
                ))
            elif pnl_pct >= self.take_profit_pct:
                reason = (
                    f"止盈触发：成本 ¥{cost:.2f}，{price_label} ¥{price:.2f}，"
                    f"盈利 {pnl_pct:.1%}（线 +{self.take_profit_pct:.1%}），"
                    f"持仓 {cnt} 股"
                )
                logger.info(f"[REAL TAKE PROFIT] {code} {reason}")
                signals.append(Signal(
                    stock_code=code, action=Action.SELL,
                    target_price=price,
                    confidence=1.0, risk_score=0.2,
                    reasoning=reason, passed_risk=True,
                    instrument_type=itype,
                ))
        if self.stop_scan["stale"]:
            logger.warning(
                "[REAL STOP] %d/%d 只持仓没有实时行情，用持仓表里的非实时价判断"
                "止损/止盈：%s",
                len(self.stop_scan["stale"]), self.stop_scan["holdings"],
                "、".join(self.stop_scan["stale"][:6]))
        if self.stop_scan["unpriced"]:
            logger.warning("[REAL STOP] %d/%d 只持仓取不到现价，本次无法判断止损/止盈：%s",
                           len(self.stop_scan["unpriced"]),
                           self.stop_scan["holdings"],
                           "、".join(self.stop_scan["unpriced"][:6]))
        if self.stop_scan.get("atr_fallback"):
            logger.warning(
                "[REAL STOP] %d 只持仓的 ATR 取不到，止损线退回固定 %.1f%%：%s",
                len(self.stop_scan["atr_fallback"]), self.stop_loss_pct * 100,
                "、".join(self.stop_scan["atr_fallback"][:6]))
        return signals

    # ── 实盘内部 ────────────────────────────────────────────────────────────

    def _check_buy_real(self, signal: Signal, holdings: list[dict],
                        summary: dict) -> tuple[bool, str | None]:
        code_norm = _norm_code(signal.stock_code)
        held_codes = {_norm_code(str(h.get("stock_code", ""))) for h in holdings if h.get("stock_code")}
        holding = _find_holding(holdings, code_norm)

        # 定位：新开仓 vs 加仓
        is_new = code_norm not in held_codes

        # 持仓数量上限（仅新开仓检查）
        if is_new and len(held_codes) >= self.max_stocks:
            return False, f"实盘持仓数已达上限 {self.max_stocks}，无法开新仓"

        # 单股仓位上限（分母用「现金+持仓市值」，不是净投入）
        from backend.mysql_db import account_equity
        total_assets = account_equity(summary, holdings)
        if holding and total_assets > 0:
            current_val = (holding.get("count") or 0) * (holding.get("avg_cost") or signal.target_price or 0)
            if current_val / total_assets >= self.max_position_pct:
                return False, f"该股仓位已达上限 {self.max_position_pct:.0%}，不建议继续加仓"

        # 可用资金检查
        available = float(summary.get("available_cash") or 0)
        min_trade = (signal.target_price or 10) * 100  # 至少一手的金额
        if available < min_trade:
            return False, f"可用资金 ¥{available:.2f} 不足一手（约需 ¥{min_trade:.2f}）"

        return True, None

    def _check_sell_real(self, signal: Signal,
                         holdings: list[dict]) -> tuple[bool, str | None]:
        code_norm = _norm_code(signal.stock_code)
        holding = _find_holding(holdings, code_norm)
        if not holding or (holding.get("count") or 0) <= 0:
            return False, f"实盘未持有 {signal.stock_code}，无法卖出"
        return True, None

    def _daily_loss_triggered_real(self, summary: dict) -> bool:
        """用「最近一个已收盘交易日」的账户权益判断是否触发单日亏损熔断。

        语义是「昨天亏超阈值 → 今天不新开仓」。为什么不用「今天 vs 昨天」：
        盘前 08:50 出买入建议时，今天还没有任何市值/权益数据；要求「今天
        有记录」等于让这道闸在盘前永远失效（fail-open）。

        基准按优先级取两个来源：
        1. `account_equity_history`：现金 + 市值，空仓也有值，2026-10-20 起
           盘后写入；
        2. `daily_profit_loss`：只覆盖当前持仓，实盘空仓后一行都没有 ——
           这正是 2026-10-20 那次假熔断的来源（最后两条停在 07-17 与
           08-28，算出 -43.5%），所以只作回退，且必须校验数据新鲜度。

        最后一条记录必须够新（≤4 个自然日，跨周末/小长假），并与上一条
        相邻；否则视为没有基准，宁可不熔断也不误杀。
        """
        try:
            from datetime import date as _date

            from backend.mysql_db import get_daily_equity, get_daily_pnl

            today = _date.today()
            for label, loader in (("账户权益", get_daily_equity),
                                  ("持仓市值", get_daily_pnl)):
                try:
                    records = loader(days=2)
                except Exception:
                    continue
                if len(records) < 2:
                    continue
                last_row, prev_row = records[-1], records[-2]
                try:
                    last_date = _date.fromisoformat(
                        str(last_row.get("record_date"))[:10])
                    prev_date = _date.fromisoformat(
                        str(prev_row.get("record_date"))[:10])
                except (TypeError, ValueError):
                    logger.warning("实盘单日亏损熔断：%s 的日期无法解析，跳过", label)
                    continue
                age = (today - last_date).days
                if age < 0 or age > 4:
                    logger.warning(
                        "实盘单日亏损熔断：%s 最新一条是 %s（距今 %d 天），"
                        "数据太旧，本次不判定", label, last_date, age)
                    continue
                if (last_date - prev_date).days > 4:
                    logger.warning(
                        "实盘单日亏损熔断：%s 上一条是 %s，与 %s 不相邻，"
                        "本次不判定", label, prev_date, last_date)
                    continue
                last_val = float(last_row.get("total_assets")
                                 or last_row.get("total_value") or 0)
                prev_val = float(prev_row.get("total_assets")
                                 or prev_row.get("total_value") or 0)
                if prev_val <= 0:
                    continue
                daily_return = (last_val - prev_val) / prev_val
                if daily_return <= -self.max_daily_loss_pct:
                    logger.warning(
                        "实盘单日亏损熔断触发：%s %s 由 %.2f 变为 %.2f"
                        "（%.2f%% ≤ -%.2f%%），今日不新开仓",
                        label, last_date, prev_val, last_val,
                        daily_return * 100, self.max_daily_loss_pct * 100)
                    return True
                return False
            logger.debug("实盘单日亏损熔断：今日无可用权益基准，本次不触发")
            return False
        except Exception:
            return False

    # ── 模拟盘：止损止盈 ─────────────────────────────────────────────────────

    def generate_stop_signals(self) -> list[Signal]:
        """检查所有持仓，生成止损/止盈信号（模拟盘）。

        与实盘 `generate_stop_signals_real` 同口径：取不到现价或成本异常不静默
        跳过（那意味着「这只不监控了」，而盘中任务照样报 ok），扫描账本记在
        `self.stop_scan` 里，由调用方写进阶段明细。
        """
        positions = storage.list_positions()
        self.stop_scan = {"holdings": len(positions or []), "priced": 0,
                          "unpriced": [], "cost_missing": [], "atr_fallback": []}
        if not positions:
            return []
        hold_mode = self.hold_mode_active()
        if hold_mode:
            self.stop_scan["hold_mode"] = True
            logger.info("[STOP] 大盘档位在 %s，本次暂停止损/止盈判断"
                        "（hold_mode_regimes）",
                        "、".join(sorted(self.hold_mode_regimes)))

        codes = [str(p.get("stock_code", "")) for p in positions if p.get("stock_code")]
        prices = get_batch_prices(codes) if codes else {}
        signals = []

        for pos in positions:
            code = str(pos.get("stock_code", ""))
            if not code:
                continue
            try:
                cost = float(pos.get("cost_price") or 0)
            except (TypeError, ValueError):
                cost = 0.0
            if cost <= 0:
                self.stop_scan["cost_missing"].append(code)
                continue
            price = prices.get(code.split(".")[0])
            if not price or price <= 0:
                self.stop_scan["unpriced"].append(code)
                continue
            self.stop_scan["priced"] += 1

            if hold_mode:
                # 档位保持：只记录，不判止损/止盈（与实盘、回测同口径）。
                continue

            pnl_pct = (price - cost) / cost

            itype = (pos or {}).get("instrument_type") or self._infer_instrument_type(code)
            stop_line = self._get_stop_line(code, cost, itype)
            if price <= stop_line:
                loss_pct = (price - cost) / cost
                reason = (f"止损触发（{self.stop_loss_mode}）："
                          f"现价 ¥{price:.2f}，止损线 ¥{stop_line:.2f}，"
                          f"亏损 {loss_pct:.1%}")
                logger.warning(f"[STOP LOSS] {code} {reason}")
                signals.append(Signal(
                    stock_code=code, action=Action.SELL,
                    confidence=1.0, risk_score=1.0,
                    reasoning=reason, passed_risk=True,
                    instrument_type=itype,
                ))
            elif pnl_pct >= self.take_profit_pct:
                reason = f"止盈触发：盈利 {pnl_pct:.1%}（线 +{self.take_profit_pct:.1%}）"
                logger.info(f"[TAKE PROFIT] {code} {reason}")
                signals.append(Signal(
                    stock_code=code, action=Action.SELL,
                    confidence=1.0, risk_score=0.2,
                    reasoning=reason, passed_risk=True,
                    instrument_type=itype,
                ))
        if self.stop_scan["unpriced"]:
            logger.warning("[STOP] %d/%d 只持仓取不到现价，本次无法判断止损/止盈：%s",
                           len(self.stop_scan["unpriced"]),
                           self.stop_scan["holdings"],
                           "、".join(self.stop_scan["unpriced"][:6]))
        if self.stop_scan["cost_missing"]:
            logger.warning("[STOP] %d 只持仓成本价异常，已跳过止损/止盈判断：%s",
                           len(self.stop_scan["cost_missing"]),
                           "、".join(self.stop_scan["cost_missing"][:6]))
        if self.stop_scan.get("atr_fallback"):
            logger.warning("[STOP] %d 只持仓的 ATR 取不到，止损线退回固定 %.1f%%：%s",
                           len(self.stop_scan["atr_fallback"]),
                           self.stop_loss_pct * 100,
                           "、".join(self.stop_scan["atr_fallback"][:6]))
        return signals

    def _get_stop_line(self, code: str, cost_price: float,
                       instrument_type: str | None = None) -> float:
        """计算止损线：pct 模式用固定百分比，atr 模式用 N×ATR。

        ATR 模式取不到 ATR 时退回固定百分比 —— 决策上有兜底，但**不能悄悄换
        口径**：`stop_loss_mode=atr` 的人以为自己拿到的是波动自适应止损，实际
        可能是 8% 固定线（或反过来）。退回时记进扫描账本并打 warning。

        `instrument_type` 必须往下传：`calc_atr` 靠它选行情接口，传 None 时
        ETF 会走个股接口（取不到就用备源），止损线就悄悄换了一条来源。
        """
        if self.stop_loss_mode == "atr":
            atr = None
            itype = instrument_type or self._infer_instrument_type(code)
            try:
                from backend.engine.qbot_strategies import calc_atr
                atr = calc_atr(code.split(".")[0].zfill(6), itype)
            except Exception as e:
                logger.warning("[STOP] %s 取 ATR 失败: %s", code, e)
            if atr and atr > 0:
                return round(cost_price - self.atr_stop_multiplier * atr, 4)
            scan = getattr(self, "stop_scan", None)
            if isinstance(scan, dict):
                scan.setdefault("atr_fallback", []).append(code)
            logger.warning(
                "[STOP] %s 配置的是 ATR 止损（%.1f×ATR），但取不到 ATR，"
                "本次按固定止损 %.1f%% 计算（成本 ¥%.2f）",
                code, self.atr_stop_multiplier, self.stop_loss_pct * 100, cost_price)
        return round(cost_price * (1 - self.stop_loss_pct), 4)

    @staticmethod
    def _infer_instrument_type(code: str) -> str | None:
        """持仓表不一定存标的类型，取 ATR 时按代码前缀补一下（ETF/个股）。"""
        try:
            from backend.engine.screener import _code_to_type
            return _code_to_type(str(code).split(".")[0].zfill(6))
        except Exception:
            return None

    # ── 内部 ──────────────────────────────────────────────────────────────────

    def _check_buy(self, signal: Signal, mode: str = "sim") -> tuple[bool, Optional[str]]:
        if mode == "real":
            # 实盘买入：仅做建议，不检查模拟账户余额/仓位上限
            return True, None

        positions = storage.list_positions()

        # 持仓数量上限
        held_codes = {p["stock_code"] for p in positions}
        if signal.stock_code not in held_codes and len(held_codes) >= self.max_stocks:
            return False, f"持仓股票数已达上限 {self.max_stocks}"

        # 单股仓位上限
        account = storage.get_account()
        total = self._calc_total_assets(account["cash"])
        pos = self._get_position(signal.stock_code)
        if pos and signal.target_price:
            current_val = pos["quantity"] * (signal.target_price or pos["cost_price"])
            if current_val / total >= self.max_position_pct:
                return False, f"单股仓位已达上限 {self.max_position_pct:.0%}"

        return True, None

    def _check_sell(self, signal: Signal, mode: str = "sim") -> tuple[bool, Optional[str]]:
        if mode == "real":
            # 实盘卖出：检查 MySQL 持仓
            try:
                from backend.mysql_db import get_holdings
                code = str(signal.stock_code).zfill(6)
                holdings = get_holdings(strict=True)
                for h in holdings:
                    if str(h.get("stock_code", "")).zfill(6) == code and (h.get("count") or 0) > 0:
                        return True, None
                return False, "无实盘可卖持仓（MySQL 未持有该股）"
            except Exception as e:
                # 查不到持仓时不能放行：放行等于把「不知道有没有」当成「有」。
                # 卖出建议仍然会出现在邮件里（action 保留），只是不标记为可执行。
                logger.warning(f"实盘持仓查询失败，本次不放行卖出: {e}")
                return False, "实盘持仓查询失败，无法确认可卖数量（本次不放行）"

        # 模拟盘：检查 SQLite 仓位
        pos = self._get_position(signal.stock_code)
        if not pos or pos["available"] <= 0:
            return False, "无可卖持仓（T+1 限制或未持有）"
        return True, None

    def _daily_loss_triggered(self) -> bool:
        account = storage.get_account()
        # 空库/新路径时 account 可能还没有行：以前这里直接 KeyError，会把每个
        # 信号都变成「分析异常」，比风控失效更糟。取不到基准就当「无法判断」放行。
        initial = account.get("initial_cash") or 0
        cash = account.get("cash") or 0
        if initial <= 0:
            logger.debug("风控：账户无初始资金基准，跳过单日亏损熔断")
            return False
        # 总资产走 `_calc_total_assets`：三级取值（现价 → 定稿收盘 → 成本价）
        # 并留下口径账本。原来这里自己拼了一遍「取不到现价就用成本价」，
        # 与仓位上限那条路径分叉，一处修了另一处没修。
        total = self._calc_total_assets(cash)
        from backend.engine.portfolio import prior_nav_total
        baseline = prior_nav_total(initial)
        if baseline <= 0:
            return False
        daily_loss = (total - baseline) / baseline
        return daily_loss <= -self.max_daily_loss_pct

    def _calc_total_assets(self, cash: float) -> float:
        """总资产 = 现金 + 持仓市值。市值三级取值，并且把「用的是哪一级」记下来。

        原来只有一级：取不到现价就用 `cost_price` —— 成本价冒充市价，仓位上限
        会因此偏大或偏小，而且一声不响（和 portfolio.get_portfolio 修过的是
        同一类错误，那条路径修了，这条没修）。

        另外原来看批价时传的是 `510050.SH` 这种带后缀的代码，而批量接口按 6 位
        数字取键。一旦对不上，所有持仓都会退到成本价 —— 账面看起来完全正常。
        """
        positions = storage.list_positions()
        if not positions:
            self.total_assets_basis = {"quote": [], "close": [], "cost": []}
            return cash

        codes = [_norm_code(p.get("stock_code")) for p in positions]
        try:
            prices = get_batch_prices(codes) or {}
        except Exception as e:
            logger.warning("总资产计算：批量行情失败（%s），改用历史收盘价", str(e)[:80])
            prices = {}

        basis = {"quote": [], "close": [], "cost": []}
        market_val = 0.0
        for p in positions:
            code = _norm_code(p.get("stock_code"))
            qty = float(p.get("quantity") or 0)
            px = float(prices.get(code) or 0)
            if px > 0:
                market_val += qty * px
                basis["quote"].append(code)
                continue
            close = _last_settled_close(code)
            if close:
                market_val += qty * close
                basis["close"].append(code)
                continue
            market_val += qty * float(p.get("cost_price") or 0)
            basis["cost"].append(code)
        self.total_assets_basis = basis
        if basis["close"] or basis["cost"]:
            logger.warning(
                "总资产计算：%d 只按最新定稿收盘计（%s），%d 只只能按成本价计（%s）"
                " —— 仓位上限会因此偏差",
                len(basis["close"]), basis["close"][:6],
                len(basis["cost"]), basis["cost"][:6])
        return cash + market_val

    def _get_position(self, stock_code: str) -> Optional[dict]:
        for p in storage.list_positions():
            if p["stock_code"] == stock_code:
                return p
        return None


# ── 模块级辅助 ────────────────────────────────────────────────────────────────

def _norm_code(code) -> str:
    return str(code or "").split(".")[0].zfill(6)


def _last_settled_close(code: str) -> float | None:
    """最近一个已定稿交易日的收盘价（现价取不到时的次优估值）。"""
    try:
        from backend.engine import bar_store
        bars = bar_store.load_bars(code)
        if bars is not None and len(bars):
            return float(bars["close"].iloc[-1])
    except Exception as e:
        logger.debug("读 %s 的定稿收盘价失败: %s", code, e)
    return None


def _find_holding(holdings: list[dict], code_norm: str) -> dict | None:
    for h in holdings:
        if _norm_code(str(h.get("stock_code", ""))) == code_norm:
            return h
    return None
