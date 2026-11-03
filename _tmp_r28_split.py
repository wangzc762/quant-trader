# -*- coding: utf-8 -*-
"""第 28 轮诊断：277 只池按 ETF/个股拆分跑近一年（只读）。"""
import csv
import io
import json
import sys

COVERAGE = "/app/data/coverage2.csv"
P = ("50", "51", "52", "56", "57", "15", "16", "18", "58")


def load():
    rows = [r for r in csv.DictReader(io.open(COVERAGE, encoding="utf-8", newline="")) if r["tier"] == "3y"]
    rows.sort(key=lambda r: (-int(r["bars"] or 0), r["code"]))
    etf = [r["code"] for r in rows if r["code"][:2] in P]
    stock = [r["code"] for r in rows if r["code"][:2] not in P]
    return etf, stock


def run(codes, tag):
    from backend.engine.backtest import BacktestEngine

    cfg = {
        "universe": codes,
        "start_date": "2025-11-01",
        "end_date": "2026-10-31",
        "initial_cash": 100000,
        "top_n": 3,
        "risk_overrides": {"max_stocks": 5},
    }
    res = BacktestEngine(cfg).run("r28-%s" % tag)
    m = res.get("metrics") or {}
    rec = {
        "n_codes": len(codes),
        "status": res.get("status"),
        "return": m.get("total_return"),
        "benchmark": m.get("benchmark_return"),
        "excess": m.get("excess_return"),
        "dd": m.get("max_drawdown"),
        "win": m.get("win_rate"),
        "pf": m.get("profit_factor"),
        "trades": m.get("total_trades"),
        "exit": m.get("exit_reasons"),
        "skipped": m.get("skipped_no_data"),
    }
    print(tag, json.dumps(rec, ensure_ascii=False), flush=True)


def main():
    etf, stock = load()
    print("etf", len(etf), "stock", len(stock), flush=True)
    run(stock, "stock")
    run(etf, "etf")
    return 0


if __name__ == "__main__":
    sys.exit(main())
