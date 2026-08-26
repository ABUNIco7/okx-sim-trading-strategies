# -*- coding: utf-8 -*-
"""
本地加密回测策略示例。

1) BtcSmaStrategy —— 双均线（单标的）
   修复了 vnpy_novastrategy 自带 sma_strategy.py 的 on_bars `if>0 ... else short()`
   缺陷：当 trading_volume == 0（无需调仓）时，原写法仍走 else 发出 volume=0 的
   short 单，被回测引擎记成“零成交量成交”，污染 total_trade_count。这里改用
   `elif < 0`，仅在真正需要减仓时才 short。

2) SpreadStrategy —— BTC/ETH 价差均值回归（双标的）
   计算 ratio = BTC收盘价 / ETH收盘价 的滚动 z-score：
     z >  entry_z : BTC 相对偏贵 -> 做空价差（空 BTC + 多 ETH）
     z < -entry_z : BTC 相对偏便宜 -> 做多价差（多 BTC + 空 ETH）
     |z| < exit_z : 平仓（双标的都回 0）
   通过框架的 set_target / execute_trading 做双标的再平衡，验证 NovaStrategy
   多 vt_symbol 数据链路。

框架接口（NovaStrategy）：
  - StrategyTemplate 基类；Parameter/Variisable 声明参数与变量
  - on_init 里 load_bars(days, Interval) 设预热窗口（引擎据此设 init 窗口 self.days）
  - on_bars 收到该根 K 线（多标的时 bars 是 {vt_symbol: BarData} 字典）
  - set_target(vt_symbol, target) + execute_trading(bars, tick_add) 按目标仓位再平衡
  - on_trade 里用 get_pos 同步净仓位（execute_trading 内部已处理，这里仅留钩子）
"""

import math
from collections import deque

from vnpy_novastrategy import (
    StrategyTemplate,
    ArrayManager,
    Interval,
    Parameter,
    Variable,
)


class BtcSmaStrategy(StrategyTemplate):
    """Double SMA strategy (corrected)"""

    author: str = "backtest demo"

    fast_window: int = Parameter(5)
    slow_window: int = Parameter(20)
    trading_size: int = Parameter(1)

    trading_symbol: str = Variable("")
    fast_ma: float = Variable(0.0)
    slow_ma: float = Variable(0.0)
    trading_target: int = Variable(0)
    trading_pos: int = Variable(0)

    def on_init(self) -> None:
        """Callback when strategy is inited"""
        self.trading_symbol = self.vt_symbols[0]
        self.am = ArrayManager()
        self.load_bars(10, Interval.HOUR)   # 预热 10 天（引擎只取 days 参数）
        self.write_log("Strategy is inited.")

    def on_start(self) -> None:
        self.write_log("Strategy is started.")

    def on_stop(self) -> None:
        self.write_log("Strategy is stopped.")

    def on_bars(self, bars: dict) -> None:
        """Callback of candle bar update"""
        self.cancel_all()

        bar = bars[self.trading_symbol]
        self.am.update_bar(bar)
        if not self.am.inited:
            return

        self.fast_ma = self.am.sma(self.fast_window)
        self.slow_ma = self.am.sma(self.slow_window)

        if self.fast_ma > self.slow_ma:
            self.trading_target = self.trading_size
        else:
            self.trading_target = -self.trading_size

        trading_volume: int = self.trading_target - self.trading_pos

        if trading_volume > 0:
            self.buy(self.trading_symbol, bar.close_price * 1.01, abs(trading_volume))
        elif trading_volume < 0:
            self.short(self.trading_symbol, bar.close_price * 0.99, abs(trading_volume))

        self.put_event()

    def on_trade(self, trade) -> None:
        """Callback of trade update"""
        self.trading_pos = self.get_pos(self.trading_symbol)
        self.put_event()

    def on_order(self, order) -> None:
        pass


class SpreadStrategy(StrategyTemplate):
    """
    BTC/ETH 价差均值回归（比率 z-score）。

    双标的：vt_symbols = [btc, eth]
    ratio = btc.close / eth.close；滚动 lookback 个样本的均值/标准差 -> z
    每次 on_bars 计算信号后，用 set_target + execute_trading 做双标的再平衡。
    """

    author: str = "backtest demo"

    lookback: int = Parameter(30)        # 滚动窗口（根）
    entry_z: float = Parameter(2.0)     # 触发开仓的 z 阈值
    exit_z: float = Parameter(0.5)       # 触发平仓的 z 阈值
    trading_size: int = Parameter(1)     # 每标的目标仓位（绝对量）
    tick_add: int = Parameter(1)         # 下单相对收盘价的 tick 偏移

    spread_z: float = Variable(0.0)
    target_state: int = Variable(0)      # 1=多价差, -1=空价差, 0=空仓

    def on_init(self) -> None:
        self.btc_symbol = self.vt_symbols[0]
        self.eth_symbol = self.vt_symbols[1]
        # 预热窗口：给足 lookback 根，保证进入交易时 deque 已满
        self.load_bars(5, Interval.HOUR)
        self.write_log("SpreadStrategy is inited.")

    def on_start(self) -> None:
        self.write_log("SpreadStrategy is started.")

    def on_stop(self) -> None:
        self.write_log("SpreadStrategy is stopped.")

    def on_bars(self, bars: dict) -> None:
        btc_bar = bars.get(self.btc_symbol)
        eth_bar = bars.get(self.eth_symbol)
        if btc_bar is None or eth_bar is None:
            return

        # 维护滚动 ratio 序列（用 deque 自动丢弃最旧）
        if not hasattr(self, "ratios"):
            self.ratios = deque(maxlen=int(self.lookback))
        ratio = btc_bar.close_price / eth_bar.close_price
        self.ratios.append(ratio)

        if len(self.ratios) < int(self.lookback):
            return

        n = len(self.ratios)
        mean = sum(self.ratios) / n
        var = sum((r - mean) ** 2 for r in self.ratios) / n
        std = math.sqrt(var)
        if std == 0:
            return
        z = (ratio - mean) / std
        self.spread_z = z

        # 状态机：仅在跨越阈值时切换目标
        if z > self.entry_z:
            new_state = -1        # BTC 偏贵 -> 空价差（空 BTC / 多 ETH）
        elif z < -self.entry_z:
            new_state = 1         # BTC 偏便宜 -> 多价差（多 BTC / 空 ETH）
        elif abs(z) < self.exit_z:
            new_state = 0         # 回归 -> 平仓
        else:
            new_state = self.target_state   # 区间内持有

        if new_state != self.target_state:
            self.target_state = new_state
            if new_state == 1:
                self.set_target(self.btc_symbol, self.trading_size)
                self.set_target(self.eth_symbol, -self.trading_size)
            elif new_state == -1:
                self.set_target(self.btc_symbol, -self.trading_size)
                self.set_target(self.eth_symbol, self.trading_size)
            else:
                self.set_target(self.btc_symbol, 0)
                self.set_target(self.eth_symbol, 0)

        # 按 target 与当前仓位差再平衡（内部会 cancel_all + 发单）
        self.execute_trading(bars, self.tick_add)
        self.put_event()

    def on_trade(self, trade) -> None:
        pass

    def on_order(self, order) -> None:
        pass
