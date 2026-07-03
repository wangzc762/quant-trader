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


class NavRecord(BaseModel):
    date: str
    nav: float              # 净值（初始=1.0）
    total_assets: float
    daily_return: float
