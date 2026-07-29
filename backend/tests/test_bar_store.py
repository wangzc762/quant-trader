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


def _cleanup():
    from backend.db import get_db
    get_db()[bs.COLL].delete_many({"code": CODE})


if __name__ == "__main__":
    try:
        for fn in (test_roundtrip, test_freshness,
                   test_merge_overwrites_latest_bar, test_bad_rows_skipped):
            fn()
            print(f"  PASS  {fn.__name__}")
        print("bar_store 全部通过")
    finally:
        _cleanup()
