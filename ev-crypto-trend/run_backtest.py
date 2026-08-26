# -*- coding: utf-8 -*-
"""
VeighNa Evo 纯历史回测运行器（无头 / 不画图）。

遍历 bt_config.SCENARIOS，对每个场景：
  BacktestingEngine
    .set_parameters(interval, start, end, capital)
    .add_contract(vt_symbol, pricetick, size, min_volume, rate, slippage)  # 每个标的都加
    .add_strategy(StrategyClass, setting)
    .load_data()              # 从 DuckDB 读历史 K 线
    .run_backtesting()        # 回放
    .calculate_result()       # 逐日盯市
    .calculate_statistics()   # 收益/回撤/Sharpe

不调用 show_chart（避免 plotly/浏览器依赖），结果打印并导出 CSV（每个场景一个文件）。

运行（需先跑 download_klines.py 灌数据）：
  E:/WorkBuddy/EV/veighna_evo_venv2/Scripts/python.exe E:/WorkBuddy/EV/download_klines.py
  E:/WorkBuddy/EV/veighna_evo_venv2/Scripts/python.exe E:/WorkBuddy/EV/run_backtest.py
"""

from vnpy_novastrategy.backtesting import BacktestingEngine

from bt_strategy import BtcSmaStrategy, SpreadStrategy
from bt_config import (
    SCENARIOS, INTERVAL, START, END, CAPITAL,
)

# 场景 key -> 策略类
STRATEGY_MAP = {
    "sma": BtcSmaStrategy,
    "spread": SpreadStrategy,
}

# 要打印的关键指标
KEYS = [
    "total_return", "annual_return", "max_ddpercent", "sharpe_ratio",
    "total_trade_count", "total_net_pnl", "total_commission",
    "return_drawdown_ratio",
]


def run_scenario(name: str) -> None:
    cfg = SCENARIOS[name]
    strategy_key = cfg["strategy"]
    strategy_cls = STRATEGY_MAP[strategy_key]
    setting = cfg["setting"]
    contracts = cfg["contracts"]

    engine = BacktestingEngine()
    engine.set_parameters(interval=INTERVAL, start=START, end=END, capital=CAPITAL)

    for vt_symbol, c in contracts.items():
        engine.add_contract(
            vt_symbol=vt_symbol,
            pricetick=c["pricetick"],
            size=c["size"],
            min_volume=c["min_volume"],
            rate=c["rate"],
            slippage=c["slippage"],
        )

    engine.add_strategy(strategy_cls, setting)
    engine.load_data()
    engine.run_backtesting(disable_tqdm=True)

    if not engine.trades:
        print(f"[{name}] 回测未产生任何成交，请检查数据是否已下载、时间窗口是否正确。")
        return

    engine.calculate_result()
    stats = engine.calculate_statistics(output=True)

    # 导出逐日明细（按场景命名）
    try:
        out = f"E:/WorkBuddy/EV/backtest_{name}.csv"
        engine.daily_df.to_csv(out)
        print(f"[{name}] 逐日明细已导出: {out}")
    except Exception as e:  # noqa: BLE001
        print(f"[{name}] 导出 CSV 失败（不影响统计）: {e}")

    print(f"\n==== [{name}] 关键指标 ====")
    for key in KEYS:
        v = stats.get(key)
        if v is None:
            continue
        if isinstance(v, float):
            print(f"  {key}: {v:,.4f}")
        else:
            print(f"  {key}: {v}")
    print()


def main() -> None:
    for name in SCENARIOS:
        run_scenario(name)


if __name__ == "__main__":
    main()
