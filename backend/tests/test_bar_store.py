"""bar_store 读写/合并/新鲜度判定。

跑法：docker exec quant-backend-wsl python -m backend.tests.test_bar_store
"""
import pandas as pd

from backend.engine import bar_store as bs

CODE = "999999"          # 测试用占位代码，跑完删除


def _sample():
    return pd.DataFrame([
        {"date": "2026-07-24", "open": 10.0, "high": 10.5, "low": 9.8,
         "close": 10.2, "volume": 1000, "amount": 10200.0},
        {"date": "2026-07-27", "open": 10.2, "high": 10.9, "low": 10.1,
         "close": 10.8, "volume": 1200, "amount": 12960.0},
        {"date": "2026-07-28", "open": 10.8, "high": 11.2, "low": 10.6,
         "close": 11.0, "volume": 900, "amount": 9900.0},
    ])


def test_roundtrip():
    df = _sample()
    assert bs.save_bars(CODE, df) == 3
    bs.save_bars(CODE, df)                      # 重复写不应产生冗余
    first, last, n = bs.coverage(CODE)
    assert (first, last, n) == ("2026-07-24", "2026-07-28", 3), (first, last, n)

    out = bs.load_bars(CODE)
    assert len(out) == 3
    assert float(out.iloc[-1]["close"]) == 11.0
    assert list(out.columns) == ["date", "open", "high", "low", "close", "volume", "amount"]

    # 区间过滤
    assert len(bs.load_bars(CODE, start="2026-07-27")) == 2
    assert len(bs.load_bars(CODE, start="2026-07-01", end="2026-07-24")) == 1


def test_freshness():
    assert bs.is_fresh("2026-07-28", as_of_date="2026-07-25")   # 回测只看历史，够用
    assert not bs.is_fresh("2026-07-20", as_of_date="2026-07-25")
    assert not bs.is_fresh(None)
    assert bs.gap_start("2026-07-28") == "2026-07-23"           # 留 5 天重叠


def test_merge_overwrites_latest_bar():
    """当日 K 线盘中会变，合并时新数据必须覆盖旧的。"""
    old = _sample()
    new = pd.DataFrame([{"date": "2026-07-28", "open": 10.8, "high": 11.9,
                         "low": 10.6, "close": 11.7, "volume": 1, "amount": 1.0}])
    m = bs.merge_bars(old, new)
    assert len(m) == 3, "同一天不应产生两行"
    assert float(m.iloc[-1]["close"]) == 11.7
    assert bs.merge_bars(None, None) is None
    assert len(bs.merge_bars(old, None)) == 3


def test_bad_rows_skipped():
    """缺收盘价的行落库时应丢弃，不能污染库存。"""
    bad = pd.DataFrame([{"date": "2026-07-29", "open": 1.0, "high": 1.0,
                         "low": 1.0, "close": None, "volume": 0, "amount": 0.0}])
    bs.save_bars(CODE, bad)
    assert bs.coverage(CODE)[2] == 3, "坏行不该入库"


def test_src_tracked():
    """来源必须落库：东财/BaoStock 前复权基准不同，混用会让复权校验误判。"""
    bs.save_bars(CODE, _sample(), src="em")
    assert bs.stored_src(CODE) == "em"
    bs.save_bars(CODE, _sample(), src="bs")
    assert bs.stored_src(CODE) == "bs"
    bs.save_bars(CODE, _sample(), src="em")          # 复原
    assert bs.stored_src(CODE) == "em"
    assert bs.stored_src("000000") is None           # 空库


def test_cross_source_does_not_purge():
    """跨源取数不能触发 purge —— 否则东财限流降级时历史会被反复重下。"""
    from backend.engine import qbot_strategies as q

    bs.save_bars(CODE, _sample(), src="em")
    before = bs.coverage(CODE)

    # 模拟：东财挂了 → 走 BaoStock，且 BaoStock 的复权价明显不同
    shifted = _sample()
    for col in ("open", "high", "low", "close"):
        shifted[col] = shifted[col] * 0.85
    assert bs.adjust_changed(bs.load_bars(CODE), shifted), "价格差 15% 应判定为不一致"

    orig_ak = q._fetch_daily_bars_baostock
    q._fetch_daily_bars_baostock = lambda *a, **k: shifted
    q._bars_cache.pop(CODE, None)
    q._ak_consecutive_fails = q._AK_CIRCUIT_THRESHOLD     # 强制熔断走 BaoStock
    try:
        q._fetch_daily_bars(CODE, "stock")
    finally:
        q._fetch_daily_bars_baostock = orig_ak
        q._ak_consecutive_fails = 0
        q._bars_cache.pop(CODE, None)

    after = bs.coverage(CODE)
    assert after == before, f"跨源不该改动库存：{before} -> {after}"
    assert bs.stored_src(CODE) == "em", "库里来源不该被 BaoStock 覆盖"
    assert float(bs.load_bars(CODE).iloc[-1]["close"]) == 11.0, "库里价格不该被跨源数据改写"


def test_preferred_source_rebuild():
    """东财恢复后，限流期间用 BaoStock 建的库存应重建为首选源。

    否则那只标的会永久停在 BaoStock（ETF 历史更短，也和其它标的不一致）。
    """
    import pandas as pd
    from datetime import datetime, timedelta
    from backend.engine import qbot_strategies as q
    import backend.engine.akshare_client as ac
    from backend.db import get_db

    coll = get_db()[bs.COLL]
    coll.delete_many({"code": CODE})
    # 库里是 BaoStock 基准的旧数据
    old = pd.DataFrame([{"date": (datetime.now() - timedelta(days=d)).strftime("%Y-%m-%d"),
                         "open": 9.0, "high": 9.2, "low": 8.8, "close": 9.0,
                         "volume": 10, "amount": 90.0} for d in range(40, 8, -1)])
    bs.save_bars(CODE, old, src="bs")
    assert bs.stored_src(CODE) == "bs"

    # 东财恢复，返回明显不同的价位（不同复权基准）
    fresh = pd.DataFrame([{"日期": (datetime.now() - timedelta(days=d)).strftime("%Y-%m-%d"),
                           "开盘": 20.0, "最高": 20.5, "最低": 19.5, "收盘": 20.0,
                           "成交量": 10, "成交额": 200.0} for d in range(40, 0, -1)])
    orig = ac.stock_zh_a_hist
    ac.stock_zh_a_hist = lambda **k: fresh
    q._bars_cache.pop(CODE, None)
    q._ak_consecutive_fails = 0
    try:
        q._fetch_daily_bars(CODE, "stock")
    finally:
        ac.stock_zh_a_hist = orig
        q._bars_cache.pop(CODE, None)

    assert bs.stored_src(CODE) == "em", "东财恢复后来源应切回 em"
    df = bs.load_bars(CODE)
    assert float(df.iloc[-1]["close"]) == 20.0, "库里应是东财的价格，不能残留旧基准"
    assert not (df["close"] == 9.0).any(), "旧 BaoStock 数据必须被清掉，不能留接缝"
    coll.delete_many({"code": CODE})


def test_warmup_counts_honestly():
    """预热计数必须反映真实结果，不能一律报成功。

    三种情况：真补到新数据 / 已是最新但历史不够深（上市晚）/ 该更新却没更新。
    """
    import backend.config as cfg
    import backend.mysql_db as mdb
    from backend.engine import qbot_strategies as q
    from datetime import datetime, timedelta

    import pandas as pd
    from backend.db import get_db

    # 日期都相对今天生成，避免测试随系统日期腐坏
    def bar(days_ago, close=10.0):
        d = (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d")
        return {"date": d, "open": close, "high": close + .3, "low": close - .3,
                "close": close, "volume": 100, "amount": 1000.0}

    coll = get_db()[bs.COLL]
    orig_wl, orig_hold = cfg.get_watchlist, mdb.get_holdings
    orig_ext = q._fetch_daily_bars_extended
    cfg.get_watchlist = lambda: [{"code": CODE, "name": "测试", "type": "stock"}]
    mdb.get_holdings = lambda *a, **k: []
    try:
        # ① 已是最新，但历史只有几天（上市晚，拉不到 3 年）→ 算成功，不是失败
        coll.delete_many({"code": CODE})
        bs.save_bars(CODE, pd.DataFrame([bar(3), bar(2), bar(1)]), src="em")
        q._fetch_daily_bars_extended = lambda *a, **k: None      # 拉不到更早的历史
        r = bs.warmup(years=3, refresh_stored=False)
        assert (r["warmed"], r["failed"]) == (1, 0), f"上市晚不该记为失败: {r}"

        # ② 库里确实过期（超出 FRESH_DAYS），且这次也没更新 → 记为失败
        coll.delete_many({"code": CODE})
        stale_days = bs.FRESH_DAYS + 5
        bs.save_bars(CODE, pd.DataFrame([bar(stale_days + 1), bar(stale_days)]), src="em")
        assert not bs.is_fresh(bs.coverage(CODE)[1]), "前提：这份数据必须是过期的"
        r = bs.warmup(years=3, refresh_stored=False)
        assert (r["warmed"], r["failed"]) == (0, 1), f"该更新没更新应记失败: {r}"

        # ③ 这次真的补到了新数据 → 记为成功
        q._fetch_daily_bars_extended = lambda *a, **k: bs.save_bars(
            CODE, pd.DataFrame([bar(1)]), src="em")
        r = bs.warmup(years=3, refresh_stored=False)
        assert (r["warmed"], r["failed"]) == (1, 0), f"补到数据应记成功: {r}"
    finally:
        cfg.get_watchlist, mdb.get_holdings = orig_wl, orig_hold
        q._fetch_daily_bars_extended = orig_ext
        coll.delete_many({"code": CODE})


def _cleanup():
    from backend.db import get_db
    get_db()[bs.COLL].delete_many({"code": CODE})


if __name__ == "__main__":
    try:
        for fn in (test_roundtrip, test_freshness,
                   test_merge_overwrites_latest_bar, test_bad_rows_skipped,
                   test_src_tracked, test_cross_source_does_not_purge,
                   test_preferred_source_rebuild, test_warmup_counts_honestly):
            fn()
            print(f"  PASS  {fn.__name__}")
        print("bar_store 全部通过")
    finally:
        _cleanup()
