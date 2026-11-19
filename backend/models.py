from datetime import datetime
from enum import Enum
from typing import Optional
from pydantic import BaseModel, Field


class Action(str, Enum):
    BUY = "买入"
    SELL = "卖出"
    HOLD = "持有"


class OrderStatus(str, Enum):
    PENDING = "pending"
    FILLED = "filled"
    REJECTED = "rejected"
    CANCELLED = "cancelled"


class Signal(BaseModel):
    id: Optional[int] = None
    stock_code: str
    action: Action
    target_price: Optional[float] = None
    confidence: float
    risk_score: float
    reasoning: str
    created_at: datetime = Field(default_factory=datetime.now)
    passed_risk: bool = False
    reject_reason: Optional[str] = None
    # 标的类型（stock / etf_broad / etf_strategy / etf_sector / bond_convert ...）。
    # 风控判断「防御档能不能开仓」要用它，但这个字段此前不存在 —— getattr(signal,
    # "instrument_type") 永远拿到 None，于是「防御档放行宽基 ETF」的例外从未生效。
    instrument_type: Optional[str] = None
    # 「这条结论归谁」：model / rule_upgrade / rule_floor（None = 未知/历史行）。
    # 实测 45 条买入里 28 条不是模型给的 —— `signal_history.enforce_ceiling` 按
    # 「评分≥0.6 + 新闻≥0.45」把模型的「持有」改写成「买入」，置信度还会被
    # `buy_confidence_guard` 抬到 0.7。此前只能靠 reasoning 前缀猜来源。
    decision_source: Optional[str] = None
    # 模型**原始**判断与原始置信度（规则改写之前）。`decision_source` 只说
    # 「谁改了动作」，说不出「改之前是什么」；而生产实测 490 条 real 信号里
    # 115 条（23.5%）被规则改写（88 条降级、27 条升级），模型原判只留在
    # reasoning 的散文里 —— 任何「模型判得准不准」的统计都得先解析文本。
    # 这两个字段是旁路记录：`action` / `confidence` 的最终值不受影响。
    raw_action: Optional[str] = None
    raw_confidence: Optional[float] = None
    # 这次分析有没有把「今天的大盘档位」摆到模型面前（True 给了 / False 没给 /
    # None 分析失败或历史行）。生产里 15 只候选只有 1 只走深度分析，其余走快速
    # 路径；档位原本只注入深度路径，于是 93% 的信号在看不到「本档暂停新开仓」
    # 的情况下给出建议 —— 45 条买入里 35 条被风控以「大盘防御」拦掉。
    # `analysis.fast_market_context` 打开后本列为 True；`split` 模式下按代码
    # 分两臂，本列就是那一臂的标签。没有它就无法把「模型知道了才谨慎」与
    # 「行情本来就变了」分开。
    market_context: Optional[bool] = None


class Order(BaseModel):
    id: Optional[int] = None
    signal_id: Optional[int] = None
    stock_code: str
    action: Action
    price: float
    quantity: int
    amount: float           # price * quantity
    commission: float
    stamp_duty: float
    status: OrderStatus = OrderStatus.PENDING
    created_at: datetime = Field(default_factory=datetime.now)
    filled_at: Optional[datetime] = None
    reject_reason: Optional[str] = None


class Position(BaseModel):
    stock_code: str
    stock_name: str = ""
    quantity: int
    available: int          # 可卖数量（T+1）
    cost_price: float
    current_price: float = 0.0
    market_value: float = 0.0
    profit: float = 0.0
    profit_pct: float = 0.0
    buy_date: Optional[str] = None
    # 现价取不到时用的估算价：quote_missing=实时行情没给、stale_close=用上一交易日
    # 定稿收盘价、cost=连收盘价都没有只能按成本价。后者会让浮盈恒为 0，必须让
    # 调用方看得出这是估算值而不是「刚好不赚不亏」。
    price_source: str = "quote"


class Portfolio(BaseModel):
    initial_cash: float
    cash: float
    market_value: float
    total_assets: float
    total_profit: float
    total_profit_pct: float
    daily_profit: float
    daily_profit_pct: float
    positions: list[Position] = []
    updated_at: datetime = Field(default_factory=datetime.now)
    # 估算价涉及的标的（空 = 全部实时）
    stale_prices: list[str] = []
    # 完全取不到价格、只能拿成本价顶着的标的（净值不可信）
    unpriced: list[str] = []


class NavRecord(BaseModel):
    date: str
    nav: float              # 净值（初始=1.0）
    total_assets: float
    daily_return: float
