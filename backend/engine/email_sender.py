"""邮件推送：AI 分析完成后发送详细教学报告。"""
import json
import logging
import smtplib
import socket
import ssl
import re
import time
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

logger = logging.getLogger(__name__)


# ── 配置 ──────────────────────────────────────────────────────────────────────

def _cfg() -> dict:
    from backend.config import get_config
    return get_config().get("email", {})


def is_enabled() -> bool:
    c = _cfg()
    return bool(c.get("enabled") and c.get("sender","").strip()
                and c.get("password","").strip() and c.get("receiver","").strip())


# ── 对外入口 ──────────────────────────────────────────────────────────────────

def send_stop_alert(signals: list[dict]):
    """盘中止损/止盈触发的即时警报邮件（不走 LLM，模板直出保证时效）。"""
    if not is_enabled() or not signals:
        return
    c = _cfg()
    now = datetime.now().strftime("%H:%M")
    cards = []
    for s in signals:
        is_stop = "止损" in (s.get("reasoning") or "")
        color = "#e74c3c" if is_stop else "#27ae60"
        label = "⚠️ 止损触发" if is_stop else "🎯 止盈触发"
        cards.append(f"""
        <div style="border:1px solid {color}33;border-left:4px solid {color};border-radius:8px;
                    padding:16px 20px;margin-bottom:14px;background:{color}0d">
          <div style="font-size:15px;font-weight:700;color:{color};margin-bottom:6px">
            {label} · {s.get('stock_code')}
          </div>
          <div style="font-size:13px;color:#444;line-height:1.8">{s.get('reasoning', '')}</div>
          <div style="font-size:12px;color:#888;margin-top:8px">
            建议尽快核对行情并考虑是否执行卖出，本提醒不构成投资建议。
          </div>
        </div>""")
    body = f"""
    <div style="padding:8px 0">
      <p style="font-size:14px;color:#333;line-height:1.7">
        盘中价格监控（{now}）发现 <b>{len(signals)}</b> 只持仓触发风控线：
      </p>
      {''.join(cards)}
    </div>"""
    try:
        _smtp_send(
            sender=c["sender"], password=c["password"], receiver=c["receiver"],
            subject=f"【AI量化·盘中警报】{len(signals)} 只持仓触发止损/止盈",
            html=_wrap(body, "实盘", datetime.now().strftime("%Y-%m-%d")),
            host=c.get("smtp_host", "smtp.qq.com"), port=int(c.get("smtp_port", 465)),
        )
        logger.info("盘中止损警报邮件已发送：%s", [s.get("stock_code") for s in signals])
    except Exception as e:
        logger.error("盘中止损警报邮件发送失败: %s", e)


def send_price_alert(alerts: list[dict]):
    """到价条件提醒邮件（模板直出）。"""
    if not is_enabled() or not alerts:
        return
    c = _cfg()
    now = datetime.now().strftime("%H:%M")
    cards = []
    for a in alerts:
        is_above = a.get("condition") == "above"
        color = "#e74c3c" if is_above else "#27ae60"
        arrow = "≥" if is_above else "≤"
        label = "📈 向上突破" if is_above else "📉 向下触及"
        note = f'<div style="font-size:12px;color:#666;margin-top:6px">备注：{a["note"]}</div>' if a.get("note") else ""
        cards.append(f"""
        <div style="border:1px solid {color}33;border-left:4px solid {color};border-radius:8px;
                    padding:16px 20px;margin-bottom:14px;background:{color}0d">
          <div style="font-size:15px;font-weight:700;color:{color};margin-bottom:6px">
            {label} · {a.get('name') or ''} {a.get('stock_code')}
          </div>
          <div style="font-size:13px;color:#444;line-height:1.8">
            现价 <b>¥{a.get('triggered_price')}</b> {arrow} 目标价 ¥{a.get('target_price')}
          </div>{note}
        </div>""")
    body = f"""
    <div style="padding:8px 0">
      <p style="font-size:14px;color:#333;line-height:1.7">
        盘中监控（{now}）：<b>{len(alerts)}</b> 条到价提醒触发，请及时查看行情。
      </p>
      {''.join(cards)}
    </div>"""
    try:
        _smtp_send(
            sender=c["sender"], password=c["password"], receiver=c["receiver"],
            subject=f"【AI量化·到价提醒】{len(alerts)} 条价格条件触发",
            html=_wrap(body, "提醒", datetime.now().strftime("%Y-%m-%d")),
            host=c.get("smtp_host", "smtp.qq.com"), port=int(c.get("smtp_port", 465)),
        )
        logger.info("到价提醒邮件已发送：%s", [a.get("stock_code") for a in alerts])
    except Exception as e:
        logger.error("到价提醒邮件发送失败: %s", e)


def send_analysis_email(signals: list, mode: str = "sim", scope: dict | None = None,
                        regime: dict | None = None) -> bool:
    """分析完成后发送邮件。signals 是 Signal.model_dump() 列表。

    scope 描述本次分析的覆盖范围（`{"screened": bool, "queued": int}`）：
    模拟任务每天 08:40 只巡检自选股那几只（sim.auto_screen=false，全市场选股
    根本没跑），但邮件正文读起来像「今天全市场没有机会」。实测用户就是据此
    误判的 —— 所以覆盖范围必须写进邮件。

    regime 是大盘择时结果（`market_regime.get_regime()`）。必须写进邮件：
    大盘防御时所有买入都会被风控拦掉，邮件却只说「今日无买卖信号」，读者会
    以为是个股没机会，实际是大盘层面禁止新开仓。

    返回值：True 表示真的发出去了。调用方（`backend.scheduler._send_daily_email`）
    据此决定要不要把「今天没发出去」升级成告警 —— 邮件是唯一外发通道。
    """
    if not is_enabled():
        return False

    c = _cfg()
    today = datetime.now().strftime("%Y年%m月%d日 %H:%M")
    mode_label = "实盘" if mode == "real" else "模拟"
    subject = f"【AI量化日报】{today[:10]} {mode_label}分析报告"

    # 只通知买入/卖出，过滤持有
    actionable = [s for s in signals if s.get("action") in ("买入", "卖出")]
    all_sigs   = signals  # 全部用于统计

    try:
        if any((s.get("reasoning") or "").startswith("分析异常:") for s in all_sigs):
            html = _template_html(actionable, all_sigs, mode, mode_label, today,
                                  scope, regime)
        else:
            html = _llm_html(actionable, all_sigs, mode, mode_label, today,
                             scope, regime)
    except Exception as e:
        logger.warning(f"LLM 生成邮件失败，使用模板: {e}")
        html = _template_html(actionable, all_sigs, mode, mode_label, today,
                              scope, regime)

    try:
        _smtp_send(
            sender   = c["sender"],
            password = c["password"],
            receiver = c["receiver"],
            subject  = subject,
            html     = html,
            host     = c.get("smtp_host", "smtp.qq.com"),
            port     = int(c.get("smtp_port", 465)),
        )
        logger.info(f"邮件已发送 → {c['receiver']}，共 {len(actionable)} 个信号")
        return True
    except Exception as e:
        logger.error(f"邮件发送失败: {e}")
        return False


# ── LLM 生成正文 ──────────────────────────────────────────────────────────────

# provider 真实用量的两种键名：LangChain ``usage_metadata`` 用
# ``input_tokens`` / ``output_tokens``，部分网关只回
# ``prompt_tokens`` / ``completion_tokens``。
_USAGE_PROMPT_KEYS = ("input_tokens", "prompt_tokens")
_USAGE_COMPLETION_KEYS = ("output_tokens", "completion_tokens")


def _provider_usage(response) -> dict | None:
    """取 provider 回传的**完整**用量；拿不到完整一对就返回 ``None``。

    只有「输入 + 输出」两段都在时才交给 ``llm_usage.record``：``record`` 对
    不全的 usage 会把 ``token_source`` 降级成 ``estimate``，这里直接不传更
    直白 —— 部分真值不能贴上 provider 的标签。
    """
    usage = getattr(response, "usage_metadata", None)
    if not isinstance(usage, dict) or not usage:
        return None
    has_prompt = any(key in usage for key in _USAGE_PROMPT_KEYS)
    has_completion = any(key in usage for key in _USAGE_COMPLETION_KEYS)
    return usage if has_prompt and has_completion else None


def _record_email_llm_usage(model: str, provider, started: float, prompt: str,
                            response=None, error: str | None = None) -> None:
    """把日报正文这次 LLM 调用写进 ``token_usage``（旁路计量，永不抛异常）。

    背景：``_llm_html`` 里那次 ``ChatOpenAI(...).invoke(prompt)`` 此前完全
    没有记账，邮件正文的 token 成本在报表里是隐形的。计时只覆盖 ``invoke``
    本身（HTML 清洗不算），``completion_chars`` 用模型原始输出 —— 这样即使
    后面的清洗/落库失败，也能看到这次调用花了多少。

    Args:
        model: 实际使用的模型名。
        provider: 网关/供应商；空值落库为 ``"unknown"``，与报表口径一致。
        started: ``time.monotonic()`` 起点，延迟在函数内算，调用方不用重复算。
        prompt: 本次提示词，``prompt_chars=len(prompt)``。
        response: 成功时的响应对象（用它的 ``content`` 与 ``usage_metadata``）；
            失败传 ``None``，``completion_chars=0``。
        error: 失败原因（调用方已截断到 200 字符）；``None`` 表示成功。

    任何异常（``llm_usage`` 导入失败、``record`` 自己抛、字段取值失败）都在
    这里吞成一条 debug 日志：计量是旁路，不能因为台账写不进去就改变发信行为。
    """
    try:
        from backend.engine import llm_usage

        completion = "" if response is None else getattr(response, "content", "")
        if not isinstance(completion, str):
            completion = "" if completion is None else str(completion)
        usage = _provider_usage(response) if response is not None else None
        usage_fields = {}
        if usage is not None:
            # 两段都来自 provider，才能标 provider（否则 record 会降级估算）。
            usage_fields = {"usage": usage, "token_source": "provider"}
        llm_usage.record(
            model=model,
            provider=provider or "unknown",
            scene="email_digest",
            latency_ms=int((time.monotonic() - started) * 1000),
            prompt_chars=len(prompt),
            completion_chars=len(completion),
            ok=error is None,
            error=error,
            **usage_fields,
        )
    except Exception as e:  # pragma: no cover - 计量是旁路
        logger.debug("[email_digest] 用量记录失败（已忽略）: %s: %s",
                     type(e).__name__, e)


def _llm_html(actionable: list, all_sigs: list, mode: str,
               mode_label: str, today: str, scope: dict | None = None,
               regime: dict | None = None) -> str:
    from backend.config import get_config, get_llm_config
    from langchain_openai import ChatOpenAI
    import os

    cfg     = get_config()
    # LLM 配置统一走 get_llm_config()：provider/base_url/api_key 与全站一致，
    # key 优先吃 Mongo api_keys 注入的进程 env（.env 里不存 key）；
    # opencode 自动带 x-opencode-session 头。
    llm_cfg = get_llm_config()
    provider = llm_cfg["provider"]
    model    = llm_cfg["quick_model"]
    base_url = llm_cfg["base_url"]
    api_key  = llm_cfg["api_key"] or "no-key"

    sigs_for_prompt = []
    for s in actionable:
        name = s.get("candidate_name") or s.get("holding_name") or ""
        sigs_for_prompt.append({
            "股票代码": s.get("stock_code"),
            "名称":     name,
            "操作建议": s.get("action"),
            "置信度":   f"{int((s.get('confidence') or 0)*100)}%",
            "风险评分": f"{int((s.get('risk_score') or 0)*100)}/100",
            "目标价":   f"¥{s['target_price']:.2f}" if s.get("target_price") else "未设定",
            "风控状态": "通过" if s.get("passed_risk") else f"拦截（{s.get('reject_reason','')}）",
            "AI分析内容": (s.get("reasoning") or "")[:1200],
        })

    total   = len(all_sigs)
    buy_n   = sum(1 for s in all_sigs if s.get("action") == "买入")
    sell_n  = sum(1 for s in all_sigs if s.get("action") == "卖出")
    hold_n  = sum(1 for s in all_sigs if s.get("action") == "持有")
    pass_n  = sum(1 for s in all_sigs if s.get("passed_risk"))

    prompt = f"""你是一位耐心的量化投资教学老师，正在帮一位完全没有金融基础的小白看懂 AI 量化系统的分析报告。

今天（{today}）的{mode_label}分析已完成：
- 共分析了 {total} 只标的，买入信号 {buy_n} 个，卖出信号 {sell_n} 个，持有 {hold_n} 个，通过风控 {pass_n} 个
{_scope_prompt_line(scope)}{_regime_prompt_line(regime)}
有操作意义的信号（买入/卖出）如下：
{json.dumps(sigs_for_prompt, ensure_ascii=False, indent=2)}

请生成一封 HTML 格式的邮件正文，要求：
1. 开头写一段「今日市场简评」（2-3句话，说明今天 AI 总体判断是偏多/偏空/观望）
2. 对每个信号单独写一个卡片：
   - 用大字显示操作建议（买入/卖出）、名称和股票代码
   - 解释置信度：什么是置信度？这个数值意味着什么？
   - 解释风险评分：什么是风险评分？高低代表什么？
   - 把 AI分析内容 用小白能听懂的话二次解读（避免直接堆术语）
   - 说明目标价是怎么来的，应该怎么参考
   - 风控状态拦截的要解释为什么被拦截，是好事还是坏事
3. 如果没有任何信号（空列表），写一段「今日无信号，观望也是策略」的解读
4. 结尾写「今日投资小课堂」：选一个今天报告中出现的术语（如MACD、量比、均线等），用100字左右通俗解释
5. 最后加免责声明：本报告由 AI 自动生成，仅供学习参考，不构成投资建议

**关于风控**（必须遵守）：
- 风控状态不是「通过」的信号，一律写成「AI 的观点，本次未执行」，不能写成建议你去买/卖。
- 如果**所有**信号都被风控拦截，开头第一句必须明确写「今日没有可执行的操作」，再解释为什么被拦（是保护，不是机会被浪费）。
- 不要在标题或卡片大字里把被拦截的信号渲染成可执行的买入/卖出。

输出纯 HTML 片段（只输出 <body> 的内容，不要 ```html 包裹），使用内联 CSS，字体用系统默认，整体风格简洁专业。"""

    llm = ChatOpenAI(
        model=model, base_url=base_url, api_key=api_key,
        temperature=0.7, max_tokens=4000,
        default_headers=llm_cfg.get("extra_headers"),
    )

    # 计量：日报正文这次调用此前没有进 token_usage（全仓只有分析调用记账），
    # 邮件成本不可见。计时只覆盖 invoke 本身；记录失败不影响发信，
    # 失败仍按原路径抛给 send_analysis_email（那里会降级成模板 HTML）。
    started = time.monotonic()
    try:
        response = llm.invoke(prompt)
    except Exception as e:
        _record_email_llm_usage(model, provider, started, prompt,
                                error=f"{type(e).__name__}: {e}"[:200])
        raise
    _record_email_llm_usage(model, provider, started, prompt, response=response)

    content = _sanitize_llm_html(response.content)

    return _wrap(content, mode_label, today, scope)


def _sanitize_llm_html(content: str) -> str:
    """Extract final HTML and reject leaked reasoning or markdown wrappers."""
    html = (content or "").strip()
    if not html:
        raise ValueError("LLM returned empty email body")

    fence_matches = re.findall(r"```(?:html)?\s*([\s\S]*?)```", html, flags=re.IGNORECASE)
    if fence_matches:
        html = fence_matches[-1].strip()
    else:
        lower_full = html.lower()
        start = -1
        for marker in ("<!doctype", "<html", "<body"):
            pos = lower_full.rfind(marker)
            if pos >= 0:
                start = pos
                break
        if start < 0:
            start = max(lower_full.rfind("<div"), lower_full.rfind("<table"))
        if start > 0:
            html = html[start:].strip()

    body_match = re.search(r"<body[^>]*>([\s\S]*?)</body>", html, flags=re.IGNORECASE)
    if body_match:
        html = body_match.group(1).strip()

    leak_markers = (
        "the user wants",
        "let me ",
        "i need to ",
        "i should ",
        "now let me",
        "looking at the data",
        "requirements:",
        "```",
    )
    lower = html.lower()
    for marker in leak_markers:
        if marker in lower:
            raise ValueError(f"LLM email body contains leak marker: '{marker}'")
    if "<" not in html or ">" not in html:
        raise ValueError("LLM email body is not HTML")
    return html


def _base_url(provider: str) -> str:
    return {
        "deepseek":    "https://api.deepseek.com/v1",
        "kimi":        "https://api.moonshot.cn/v1",
        "qwen":        "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "siliconflow": "https://api.siliconflow.cn/v1",
        "openrouter":  "https://openrouter.ai/api/v1",
        "openai":      "https://api.openai.com/v1",
        "opencode":    "https://opencode.ai/zen/go/v1",
    }.get(provider, "https://api.deepseek.com/v1")


def _env_key(provider: str) -> str:
    return {
        "deepseek":    "DEEPSEEK_API_KEY",
        "kimi":        "MOONSHOT_API_KEY",
        "minimax":     "MINIMAX_API_KEY",
        "qwen":        "DASHSCOPE_API_KEY",
        "siliconflow": "SILICONFLOW_API_KEY",
        "openrouter":  "OPENROUTER_API_KEY",
        "openai":      "OPENAI_API_KEY",
        "anthropic":   "ANTHROPIC_API_KEY",
        "opencode":    "OPENCODE_API_KEY",
    }.get(provider, "DEEPSEEK_API_KEY")


# ── 模板降级 ──────────────────────────────────────────────────────────────────

def _template_html(actionable: list, all_sigs: list,
                   mode: str, mode_label: str, today: str,
                   scope: dict | None = None,
                   regime: dict | None = None) -> str:
    total  = len(all_sigs)
    pass_n = sum(1 for s in all_sigs if s.get("passed_risk"))
    regime_html = _regime_banner(regime)

    failed = [s for s in all_sigs if (s.get("reasoning") or "").startswith("分析异常:")]
    if failed:
        from html import escape
        details = "".join(f"<li>{escape(str(s.get('stock_code', '')))}：分析失败</li>"
                          for s in failed)
        body = (f"<h2>分析异常：报告不完整</h2><p>共 {total} 只标的，"
                f"{len(failed)} 只分析失败，{len(actionable)} 个买卖信号。"
                "不能将分析失败理解为市场没有机会。请检查分析日志和模型配置。</p>"
                f"<ul>{details}</ul>")
        # 保留成功标的的建议，并明确说明整体报告不完整。
        if actionable:
            body += "<h3>其余标的的买卖信号</h3><ul>" + "".join(
                f"<li>{escape(str(s.get('stock_code', '')))}：{escape(str(s.get('action', '')))}"
                f"（{'风控通过' if s.get('passed_risk') else '风控拦截'}）</li>"
                for s in actionable) + "</ul>"
        return _wrap(regime_html + body, mode_label, today, scope)

    if not actionable:
        body = """
        <div style="text-align:center;padding:48px 0;color:#666">
          <div style="font-size:56px">📊</div>
          <p style="font-size:20px;color:#333;font-weight:600;margin-top:12px">今日无买卖信号</p>
          <p style="line-height:1.8">AI 分析完成，本次分析范围内没有达标的买入或卖出机会。<br>
          <b>保持观望也是一种策略</b>——不冲动操作，等待更明确的机会，是优秀投资者的习惯。</p>
        </div>"""
        # 「无买卖信号」不等于「什么都没发生」：被自动降级的卖出观点、
        # 以及明确给出持有判断的标的，都应该让用户看见，否则信息被吞掉。
        body = regime_html + body + _quiet_signals_html(all_sigs)
    else:
        body = regime_html
        cards = ""
        for s in actionable:
            action  = s.get("action", "")
            code    = s.get("stock_code", "")
            name    = s.get("candidate_name") or s.get("holding_name") or ""
            conf    = int((s.get("confidence") or 0) * 100)
            risk    = int((s.get("risk_score") or 0) * 100)
            passed  = s.get("passed_risk", False)
            reason  = s.get("reasoning") or ""
            reject  = s.get("reject_reason") or ""
            target  = s.get("target_price")

            # 被风控拦截的观点不能按「可执行信号」的样子渲染：标题用灰色、
            # 动作后面标「未执行」，否则扫一眼就是一串绿色的「买入」。
            if passed:
                acolor = "#00b894" if action == "买入" else "#e17055"
                action_label = action
            else:
                acolor = "#8e8e93"
                action_label = f"{action}（未执行）"
            rstatus  = "#27ae60" if passed else "#e67e22"
            rtext    = "✓ 风控通过" if passed else f"✗ 风控拦截：{reject}"
            # 风控通过 ≠ 成交：撮合阶段还可能因为涨停/资金不足/可卖为 0 被拒。
            # 卡片必须显示这条信号的实际结果，否则「买入 置信度70%」会被读成
            # 「已经买了 70% 仓位的买入」。
            exec_status = s.get("exec_status")
            if passed and exec_status and exec_status != "filled":
                acolor = "#8e8e93"
                action_label = f"{action}（未成交）"
                rstatus = "#e67e22"
                rtext = f"✗ 下单被拒：{s.get('exec_reason') or '原因未记录'}"
            conf_tip = "非常可靠，建议重点关注" if conf >= 80 else "可靠性中等，需结合自身判断" if conf >= 65 else "可靠性偏低，谨慎参考"
            risk_tip = "风险较高，仓位要控制" if risk > 60 else "风险中等，正常参考" if risk > 30 else "风险较低，相对安全"
            target_s = f"¥{target:.2f}" if target else "未设定"

            cards += f"""
            <div style="border:1px solid #e0e0e0;border-radius:10px;margin-bottom:24px;overflow:hidden;box-shadow:0 2px 8px rgba(0,0,0,.06)">
              <div style="background:{acolor};padding:16px 24px;color:#fff;display:flex;justify-content:space-between;align-items:center">
                <div>
                  <span style="font-size:22px;font-weight:700">{action_label}</span>
                  <span style="font-size:18px;margin-left:10px;opacity:.9">{name + ' ' if name else ''}{code}</span>
                </div>
                <span style="background:rgba(255,255,255,.2);padding:4px 14px;border-radius:20px;font-size:13px">{rtext}</span>
              </div>
              <div style="padding:20px 24px">
                <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:12px;margin-bottom:20px">
                  <div style="background:#f8f9fa;border-radius:8px;padding:14px;text-align:center">
                    <div style="font-size:11px;color:#999;letter-spacing:1px;margin-bottom:4px">置信度</div>
                    <div style="font-size:26px;font-weight:700;color:{acolor}">{conf}%</div>
                    <div style="font-size:11px;color:#888;margin-top:4px">{conf_tip}</div>
                  </div>
                  <div style="background:#f8f9fa;border-radius:8px;padding:14px;text-align:center">
                    <div style="font-size:11px;color:#999;letter-spacing:1px;margin-bottom:4px">风险评分</div>
                    <div style="font-size:26px;font-weight:700;color:{'#e74c3c' if risk>60 else '#e67e22' if risk>30 else '#27ae60'}">{risk}</div>
                    <div style="font-size:11px;color:#888;margin-top:4px">{risk_tip}</div>
                  </div>
                  <div style="background:#f8f9fa;border-radius:8px;padding:14px;text-align:center">
                    <div style="font-size:11px;color:#999;letter-spacing:1px;margin-bottom:4px">目标价</div>
                    <div style="font-size:26px;font-weight:700;color:#2d3436">{target_s}</div>
                    <div style="font-size:11px;color:#888;margin-top:4px">AI 预测参考</div>
                  </div>
                </div>
                <div style="background:#f8f9fa;border-radius:8px;padding:16px">
                  <div style="font-size:11px;color:#aaa;letter-spacing:1px;margin-bottom:8px">AI 分析摘要</div>
                  <div style="font-size:14px;color:#444;line-height:1.7">{reason[:600]}</div>
                </div>
              </div>
            </div>"""

        blocked_n = len(actionable) - pass_n
        blocked_note = (f"，被风控拦截 <b>{blocked_n}</b> 个" if blocked_n else "")
        # 全部被拦时，必须先说清楚「今天没有可执行操作」，否则整页绿色的
        # 买入卡片会被读成操作建议（2026-10-23 实盘就是这样：5 个买入全被
        # 大盘防御拦下，邮件却大字写着「买入」）。
        all_blocked_html = ""
        if actionable and pass_n == 0:
            all_blocked_html = f"""
        <div style="margin-bottom:20px;padding:16px 20px;background:#fff4e5;border-radius:8px;border-left:4px solid #e67e22">
          <b style="color:#b35c00">⚠️ 今日没有可执行的操作</b><br>
          <span style="color:#555;font-size:14px;line-height:1.7">下面 {len(actionable)} 个观点是 AI 的分析结论，但<b>全部被风控拦下</b>，不构成买入/卖出建议。拦截原因见每张卡片的标注 —— 拦下是保护，不是机会被浪费。</span>
        </div>"""

        body = regime_html + all_blocked_html + f"""
        <div style="margin-bottom:20px;padding:16px 20px;background:#f0f7ff;border-radius:8px;border-left:4px solid #4a90e2">
          <b style="color:#2c7be5">📈 今日概况</b>&nbsp;&nbsp;
          共分析 <b>{total}</b> 只标的，产生买卖观点 <b>{len(actionable)}</b> 个，其中可执行 <b>{pass_n}</b> 个{blocked_note}
        </div>
        {cards}
        <div style="background:#fffbf0;border-left:4px solid #f0a500;padding:18px 20px;border-radius:0 8px 8px 0;margin-top:8px">
          <div style="font-weight:700;color:#c77d00;margin-bottom:10px">📚 投资小课堂</div>
          <p style="color:#555;font-size:14px;line-height:1.8;margin:0">
            <b>什么是置信度？</b> 可以理解为 AI 对自己判断的"把握程度"。
            就像考试时你对某道题的确信程度：80% 以上代表 AI 认为该信号相当可靠；65%-80% 属于中等把握；低于 65% 的信号系统会自动过滤不推送。<br><br>
            <b>什么是风险评分？</b> 0-100 分，分数越低越安全。30 分以下属于低风险，30-60 中等，60 以上高风险。
            高风险不一定要回避，但操作时仓位要更保守，不宜重仓。
          </p>
        </div>"""

    return _wrap(body, mode_label, today, scope)


def _quiet_signals_html(all_sigs: list) -> str:
    """「无买卖信号」时，把持有/被降级的观察也列出来。

    空仓时模型给出的卖出会被自动降级为持有（没有东西可卖）。如果只按
    买卖动作筛选，用户看到的就只有「今日无买卖信号」，而实际上模型对这
    几只标的是有明确观点的 —— 信息被吞掉了，这才会有「为什么没有信号」。
    """
    from html import escape

    items = []
    for s in all_sigs:
        action = str(s.get("action") or "")
        reason = str(s.get("reasoning") or "")
        if action not in ("持有", "卖出"):
            continue
        if "自动降级" in reason:
            note = "模型给出卖出观点，但账户没有该持仓，已自动降级为持有"
        elif action == "卖出":
            note = "卖出观点，风控拦截：%s" % (s.get("reject_reason") or "未通过风控")
        else:
            note = "持有，未到买卖点"
        code = escape(str(s.get("stock_code", "")))
        name = escape(str(s.get("candidate_name") or s.get("holding_name") or ""))
        label = f"{name} {code}".strip() if name else code
        items.append(f"<li><b>{label}</b>：{escape(note)}</li>")

    if not items:
        return ""
    return ('<div style="margin-top:8px;padding:16px 20px;background:#f8f9fa;'
            'border-radius:8px;border-left:4px solid #b2bec3">'
            '<b style="color:#636e72">其余标的的观察记录</b>'
            '<ul style="margin:10px 0 0;color:#555;font-size:14px;line-height:1.9">'
            + "".join(items) + "</ul></div>")


def _scope_deep_line(scope: dict | None) -> str:
    """「选股出了 N 只、只深度分析前 M 只」这一句（做全市场选股时才用）。

    不写出来，读者会把「邮件里 5 只」理解成「全市场只有 5 只可买」。
    """
    if not scope or not scope.get("screened"):
        return ""
    cand = int(scope.get("candidates") or 0)
    deep = int(scope.get("deep_limit") or 0)
    if cand <= 0 or deep <= 0 or deep >= cand:
        return ""
    return (f"今日选出 <b>{cand}</b> 只候选，按综合分只深度分析了前 <b>{deep}</b> 只"
            f"（其余 {cand - deep} 只仅入池未分析）。")


def _scope_prompt_line(scope: dict | None) -> str:
    """给 LLM 正文的覆盖范围提示（没做全市场选股时必须说清楚）。"""
    if not scope:
        return ""
    if not scope.get("screened"):
        return (f"\n⚠️ 重要：本次**没有做全市场选股**，只巡检了自选股里固定的 "
                f"{int(scope.get('queued') or 0)} 只标的。所以「没有信号」只代表这"
                f"几只标的，**不能**写成「今天全市场没有机会」，也不要做全市场涨跌判断。\n")
    cand = int(scope.get("candidates") or 0)
    deep = int(scope.get("deep_limit") or 0)
    if cand > 0 and 0 < deep < cand:
        return (f"\n⚠️ 重要：今天选出 {cand} 只候选，但只深度分析了前 {deep} 只，"
                f"其余 {cand - deep} 只未分析。**不能**把「没有信号」写成全市场没有机会。\n")
    return ""


def _scope_banner(scope: dict | None) -> str:
    """邮件里显式声明本次分析的覆盖范围（写在正文最上方）。"""
    if not scope:
        return ""
    if not scope.get("screened"):
        queued = int(scope.get("queued") or 0)
        return (f'<div style="margin-bottom:20px;padding:12px 16px;background:#f5f5f5;'
                f'border-radius:8px;font-size:13px;color:#666;line-height:1.7">'
                f'本次仅巡检自选股里的 <b>{queued}</b> 只标的，'
                f'<b>未做全市场选股</b>。「无买卖信号」只说明这几只标的没有机会，'
                f'不代表全市场没有机会。</div>')
    deep_line = _scope_deep_line(scope)
    if not deep_line:
        return ""
    return (f'<div style="margin-bottom:20px;padding:12px 16px;background:#f5f5f5;'
            f'border-radius:8px;font-size:13px;color:#666;line-height:1.7">'
            f'{deep_line}</div>')


def _regime_banner(regime: dict | None) -> str:
    """大盘状态条。防御时买入会被整体拦掉，正文必须说明原因。"""
    if not regime:
        return ""
    name = str(regime.get("regime") or "未知")
    reason = escape_text(regime.get("reason") or "")
    color = {"进攻": "#00b894", "中性": "#f0a500", "防御": "#e17055"}.get(name, "#636e72")
    hint = ""
    if name == "防御":
        hint = ("<div style='margin-top:6px;color:#c0392b'>"
                "当前大盘处于防御档：<b>所有新开仓都会被风控拦下</b>，"
                "所以「没有买入信号」是大盘层面的决定，不是个股没机会。</div>")
    elif name == "未知":
        hint = ("<div style='margin-top:6px;color:#c0392b'>"
                "指数数据不足，本次<b>没有做大盘过滤</b>（防御信号不会生效）。</div>")
    return (f'<div style="margin-bottom:18px;padding:14px 18px;background:#fbfbfb;'
            f'border-left:4px solid {color};border-radius:0 8px 8px 0">'
            f'<b style="color:{color}">大盘状态：{name}</b>'
            f'<span style="color:#666;font-size:13px">　{reason}</span>{hint}</div>')


def _regime_prompt_line(regime: dict | None) -> str:
    if not regime:
        return ""
    name = regime.get("regime") or "未知"
    reason = regime.get("reason") or ""
    if name == "防御":
        return (f"\n- 大盘状态：**防御**（{reason}）。今天所有买入都会被风控拦下，"
                f"必须在正文里说明「不新开仓是大盘层面决定的」，不要归因于个股没机会。\n")
    if name == "未知":
        return (f"\n- 大盘状态：**未知**（{reason}）。必须在正文里说明本次没有做大盘过滤。\n")
    return f"\n- 大盘状态：{name}（{reason}）。\n"


def escape_text(value) -> str:
    from html import escape
    return escape(str(value))


def _wrap(body: str, mode_label: str, today: str, scope: dict | None = None) -> str:
    return f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:20px;background:#f0f2f5;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif">
<div style="max-width:720px;margin:0 auto;background:#fff;border-radius:14px;overflow:hidden;box-shadow:0 4px 20px rgba(0,0,0,.1)">
  <div style="background:linear-gradient(135deg,#1a1a2e 0%,#16213e 60%,#0f3460 100%);padding:36px 40px;color:#fff">
    <div style="font-size:26px;font-weight:700;letter-spacing:3px">AI 量化日报</div>
    <div style="font-size:13px;color:rgba(255,255,255,.55);margin-top:6px;letter-spacing:1px">{today} · {mode_label}账户</div>
  </div>
  <div style="padding:32px 40px">
    {_scope_banner(scope)}
    {body}
  </div>
  <div style="background:#f8f9fa;padding:18px 40px;border-top:1px solid #eee;text-align:center;font-size:12px;color:#aaa;line-height:1.6">
    本报告由 AI 量化系统自动生成 · 仅供学习参考，不构成任何投资建议 · 投资有风险，入市须谨慎
  </div>
</div>
</body>
</html>"""


# ── SMTP ──────────────────────────────────────────────────────────────────────

def _smtp_send(sender: str, password: str, receiver: str,
               subject: str, html: str,
               host: str = "smtp.qq.com", port: int = 465):
    msg = MIMEMultipart("alternative")
    from email.header import Header
    from email.utils import formataddr
    msg["Subject"] = subject
    msg["From"] = formataddr((str(Header("AI量化系统", "utf-8")), sender))
    msg["To"] = receiver
    msg.attach(MIMEText(html, "html", "utf-8"))

    try:
        with smtplib.SMTP_SSL(host, port, timeout=20) as s:
            s.login(sender, password)
            s.sendmail(sender, receiver, msg.as_string())
            return
    except OSError as e:
        logger.warning("SMTP direct connect failed: host=%s port=%s error=%s", host, port, e)
        _smtp_send_ipv4_fallback(sender, password, receiver, msg, host, port)


class _SMTPSSLWithSNI(smtplib.SMTP_SSL):
    def __init__(self, connect_host: str, server_hostname: str, port: int, timeout: int = 20):
        self._server_hostname = server_hostname
        context = ssl.create_default_context()
        super().__init__(connect_host, port, timeout=timeout, context=context)

    def _get_socket(self, host, port, timeout):
        if self.debuglevel > 0:
            self._print_debug("connect:", (host, port))
        sock = socket.create_connection((host, port), timeout, self.source_address)
        return self.context.wrap_socket(sock, server_hostname=self._server_hostname)


def _smtp_send_ipv4_fallback(sender: str, password: str, receiver: str,
                            msg: MIMEMultipart, host: str, port: int):
    ip_candidates = _smtp_ipv4_candidates(host)
    last_error = None
    for ip in ip_candidates:
        try:
            logger.info("Trying SMTP IPv4 fallback: %s -> %s:%s", host, ip, port)
            with _SMTPSSLWithSNI(ip, host, port, timeout=20) as s:
                s.login(sender, password)
                s.sendmail(sender, receiver, msg.as_string())
                return
        except Exception as e:
            last_error = e
            logger.warning("SMTP IPv4 fallback failed: host=%s ip=%s error=%s", host, ip, e)
    if last_error:
        raise last_error
    raise RuntimeError(f"No SMTP IPv4 fallback configured for {host}")


def _smtp_ipv4_candidates(host: str) -> list[str]:
    host = (host or "").lower().strip()
    defaults = {
        "smtp.qq.com": ["183.47.101.192", "183.47.120.204"],
    }
    return defaults.get(host, [])
