"""任务时刻表（唯一真相）。

放在这里而不是 `scheduler_service.py` 里，是为了让「时刻」这一份数据不依赖
APScheduler —— 测试、文档、巡检脚本想核对时刻时，不必装调度库。

改时刻只改这一个文件；`backend/scheduler_service.py` 与
`backend/job_defs.py` 的 `schedule_hint` 都必须与它一致
（`backend/tests/test_schedule_truth.py` 会钉住）。
"""

# 任务表（§7.1）：默认时间全部可配置
DEFAULT_SCHEDULE = {
    "calendar_refresh":      {"hour": 7,  "minute": 30, "days": "*"},
    # 推荐留痕（07:50）：必须晚于 calendar_refresh。
    #
    # 存在理由：15:25 盘后任务跑的时候，当日收盘价还没进库（实测 T 日
    # 16:25 时 IDX000300/510300 的最后一根仍是 T-1），那时写台账只会写进
    # price=None；而 append 按主键去重、不升级。等到次日 07:30 补完上一
    # 交易日，这里再按主键追加，缺的那天就会被真正测出来（重跑 0 行新增）。
    "recommendation_track":  {"hour": 7,  "minute": 50, "days": "mon-fri"},
    "dependency_preflight":  {"hour": 8,  "minute": 20, "days": "*"},
    "pre_market_sim":        {"hour": 8,  "minute": 40, "days": "mon-fri"},
    # 实盘盘前放在 08:50，不是 09:00。
    #
    # 存在理由（2026-10-12~10-16 实盘选股连续 5 个交易日 0 候选的根因）：
    # 新浪 ETF 行情在 09:00:00~09:00:05 之间做交易日翻转，翻转后当日
    # 「成交额」整列归零、分页还会被限流（实测全量 1706 条 → 翻转瞬间 946 条
    # → 09:00:18 只有 401 条且成交额全 0 → 09:00:40 只剩 5 条）。
    # 流动性门槛是「成交额 >= 5000 万」，于是整个市场被砍光，还被记成
    # 「合法零候选」。10-19 那次侥幸早触发 0.16 秒才躲过，属于巧合。
    # 08:50 拿到的仍是上一个完整交易日的全量行情（口径本来就是盘前该用的），
    # 距翻转点有 10 分钟余量。
    "pre_market_real":       {"hour": 8,  "minute": 50, "days": "mon-fri"},
    "close_price_sync":      {"hour": 15, "minute": 5,  "days": "mon-fri"},
    "post_market_core":      {"hour": 15, "minute": 15, "days": "mon-fri"},
    "post_market_data":      {"hour": 15, "minute": 25, "days": "mon-fri"},
    "signal_review":         {"hour": 16, "minute": 20, "days": "mon-fri"},
    "portfolio_review":      {"hour": 16, "minute": 30, "days": "mon-fri"},
    "daily_report":          {"hour": 17, "minute": 0,  "days": "*"},
    "backup_verify":         {"hour": 2,  "minute": 0,  "days": "*"},
    # ── 第二阶段研究任务（规格书 §9.3 / §9.6）──────────────────────────
    # 夜间回测放在 02:10：备份（02:00）之后，且不在盘后补数窗口内（§9.3）。
    "nightly_backtest":      {"hour": 2,  "minute": 10, "days": "*"},
    # 周报每周六 09:00，汇总上一自然周（§9.6）。
    "weekly_report":         {"hour": 9,  "minute": 0,  "days": "sat"},
    # 推荐留痕重建（周六 09:10）：把 90 天内「当时还没到期」的 None 补成真实
    # 收益（merge_track 按主键覆盖，且不用 None 冲掉已测出的数）。排在周报
    # 之后，避免和它抢 Mongo。
    "recommendation_rebuild": {"hour": 9, "minute": 10, "days": "sat"},
    # 时钟偏移体检（周六 10:00）：把「今天」挪一天，只跑日期敏感、副作用低的
    # 那批用例。排在 09:00 周报与 09:10 留痕重建之后 —— 那两件事都要连 Mongo/
    # 网络，体检又要起子进程跑测试，挤在同一分钟只会互相拖慢；10:00 也让失败
    # 信息落在有人看消息的时段，而不是深夜。
    "clock_shift_check":      {"hour": 10, "minute": 0,  "days": "sat"},
    # 保留清理（§10.1）：放在 03:30，避开备份(02:00)与回测(02:10)。
    "retention_maintenance": {"hour": 3,  "minute": 30, "days": "*"},
}

# 默认**暂停自动排期**的任务。
#
# 用户复核结论：回测质量门当时未补齐（benchmark 未使用、无超额收益、
# 未检测复权混用、missing_rate 只统计"整只股票无数据"而不看日线缺口），
# 不完整数据可能仍被标记为成功或 partial。在质量门补齐之前，
# 不允许它自动产出"正式研究报告"。
#
# 暂停的是**自动排期**，不是能力：任务仍可手动触发
# （`python -m backend.jobs run nightly_backtest`），
# 便于补齐后先手动验证，再恢复自动。
#
# 恢复方式：把任务 ID 从这里删掉，或设环境变量
#   SCHEDULER_ENABLE_PAUSED_JOBS=nightly_backtest   （逗号分隔）
DEFAULT_PAUSED_JOBS = ("nightly_backtest",)
