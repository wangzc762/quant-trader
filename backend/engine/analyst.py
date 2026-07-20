"""调用 TradingAgents-CN，生成结构化交易信号。"""
import logging
import os
import sys
from datetime import date
from typing import Optional

from backend.config import get_config, get_llm_config, get_ta_path
from backend.models import Action, Signal

logger = logging.getLogger(__name__)

# OpenAI 兼容厂商列表（用 custom_openai 路由）
_OPENAI_COMPAT = {"kimi", "minimax", "siliconflow", "openrouter",
                  "aihubmix", "qianfan", "oneapi"}


def analyze_stock(stock_code: str, analysis_date: Optional[str] = None,
                  instrument_type: Optional[str] = None) -> Signal:
    """
    分析单只股票，返回 Signal。
    analysis_date 格式 'YYYY-MM-DD'，默认今日。
    instrument_type 未传时按代码规则推断；ETF/可转债等无财报标的
    只跑市场+新闻分析师（基本面/社媒对其无数据可查，纯属空转）。
    """
    if analysis_date is None:
        analysis_date = date.today().isoformat()

    llm_cfg = get_llm_config()
    ta_path = get_ta_path()

    # 设置环境变量供 TradingAgents-CN 读取
    _set_env(llm_cfg)

    # 按标的类型裁剪分析师阵容
    if instrument_type is None:
        from backend.engine.screener import _code_to_type
        instrument_type = _code_to_type(stock_code)
    from backend.config import get_instrument_meta
    if get_instrument_meta(instrument_type).get("has_fundamental", True):
        selected_analysts = ["market", "social", "news", "fundamentals"]
    else:
        selected_analysts = ["market", "news"]

    try:
        from tradingagents.graph.trading_graph import TradingAgentsGraph
        from tradingagents.graph.signal_processing import SignalProcessor

        provider = llm_cfg["provider"]
        # kimi/minimax 等通过 custom_openai 接入
        ta_provider = "custom_openai" if provider in _OPENAI_COMPAT else provider

        # 先加载 TA 默认配置（含 project_dir、data_cache_dir 等路径字段）
        from tradingagents.default_config import DEFAULT_CONFIG
        config = dict(DEFAULT_CONFIG)
        config.update({
            "llm_provider": ta_provider,
            "deep_think_llm": llm_cfg["deep_model"],
            "quick_think_llm": llm_cfg["quick_model"],
            "backend_url": llm_cfg["base_url"],
            "custom_openai_base_url": llm_cfg["base_url"],   # TA custom_openai 模式读这个 key
            "max_debate_rounds": llm_cfg["max_debate_rounds"],
            "max_risk_discuss_rounds": llm_cfg["max_risk_discuss_rounds"],
            "online_tools": False,
            "online_news": True,
        })

        logger.info(f"开始分析 {stock_code} @ {analysis_date}，类型={instrument_type}，"
                    f"分析师={selected_analysts}，LLM={provider}/{llm_cfg['deep_model']}")
        ta = TradingAgentsGraph(selected_analysts=selected_analysts, debug=False, config=config)
        result, _ = ta.propagate(stock_code, analysis_date)

        trader_report = result.get("trader_investment_plan", "")
        if not trader_report:
            raise ValueError("TradingAgents-CN 未返回交易建议")

        from langchain_openai import ChatOpenAI
        quick_llm = ChatOpenAI(
            model=llm_cfg["quick_model"],
            base_url=llm_cfg["base_url"],
            api_key=llm_cfg["api_key"],
        )
        processor = SignalProcessor(quick_llm)
        decision = processor.process_signal(trader_report, stock_code)

        action_map = {"买入": Action.BUY, "卖出": Action.SELL, "持有": Action.HOLD}
        action = action_map.get(decision.get("action", "持有"), Action.HOLD)

        signal = Signal(
            stock_code=stock_code,
            action=action,
            target_price=decision.get("target_price"),
            confidence=float(decision.get("confidence", 0.5)),
            risk_score=float(decision.get("risk_score", 0.5)),
            reasoning=decision.get("reasoning", ""),
        )
        logger.info(f"分析完成 {stock_code}: {action} 置信度={signal.confidence:.2f}")
        return signal

    except Exception as e:
        logger.error(f"分析 {stock_code} 失败: {e}", exc_info=True)
        return Signal(
            stock_code=stock_code,
            action=Action.HOLD,
            confidence=0.0,
            risk_score=1.0,
            reasoning=f"分析异常: {e}",
        )


def _set_env(llm_cfg: dict):
    provider = llm_cfg["provider"]
    key = llm_cfg["api_key"]
    url = llm_cfg["base_url"] or ""

    env_map = {
        "deepseek":    ("DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL"),
        "qwen":        ("DASHSCOPE_API_KEY", None),
        "kimi":        ("CUSTOM_OPENAI_API_KEY", "CUSTOM_OPENAI_BASE_URL"),
        "minimax":     ("CUSTOM_OPENAI_API_KEY", "CUSTOM_OPENAI_BASE_URL"),
        "siliconflow": ("SILICONFLOW_API_KEY", None),
        "openrouter":  ("OPENROUTER_API_KEY", None),
        "openai":      ("OPENAI_API_KEY", None),
        "anthropic":   ("ANTHROPIC_API_KEY", None),
    }
    key_env, url_env = env_map.get(provider, ("OPENAI_API_KEY", None))
    os.environ[key_env] = key
    if url_env and url:
        os.environ[url_env] = url
