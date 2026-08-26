# -*- coding: utf-8 -*-
"""
回测共享配置：下载脚本与回测脚本共用，保证 symbol / interval / 时间窗口一致。

VeighNa Evo 纯历史回测（最安全，不连交易所下单）：
  - 历史 K 线来自交易所公开 REST（无需 API Key）
  - 写入 vnpy_evo 默认 DuckDB 数据库（get_database()）
  - BacktestingEngine 从数据库读取回测

数据源说明（重要）：
  本环境（中国大陆）下，币安 api.binance.com / fapi.binance.com 均被 451 拦截；
  OKX 直连可达但 /market/candles 的分页在该网络下行为异常（before 游标被忽略/
  返回 0）；CryptoCompare 已改 401 需密钥。
  因此全部改用 KuCoin 公开行情（api.kucoin.com，现货/交叉盘均可直接访问、可翻页）。
  KuCoin 列顺序为 [time, open, CLOSE, high, low, vol, turnover]（close 在 high/low 前）。
  说明：perp 场景用 BTC-USDT 现货价格 + 永续低费率（0.05%）做费率影响对照
        （本环境无法单独取到币安/OKX 永续逐笔历史，永续≈现货+资金费，演示足够）。

本文件定义：
  INSTRUMENTS  -- 要下载并入库的品种清单
  SCENARIOS    -- 回测场景（单标的 SMA / 永续 / 交叉盘 / 双标的价差）
"""

from datetime import datetime, timezone, timedelta
from vnpy_evo.trader.constant import Exchange, Interval

# ---- 全局回测参数 ----
INTERVAL = Interval.HOUR                # 回测 K 线周期（vnpy 枚举）
END = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
START = END - timedelta(days=365)
CAPITAL = 1_000_000                     # 初始资金（USDT）

# 回测窗口内约有多少根 1h K 线（用于下载幂等跳过判断）
EXPECTED_BARS = int((END - START).total_seconds() // 3600)

# ---- 要下载的品种清单 ----
# db_symbol : 入库后存的符号（避免现货/永续同名冲突，永续加 _PERP 后缀）
# kucoin_symbol : KuCoin 交易对
# endpoint  : "kucoin" -> api.kucoin.com/api/v1/market/candles
# contract  : 回测 add_contract 用的 5 项参数（pricetick/size/min_volume/rate/slippage）
#   注：exchange 标签仍用 OKX 枚举（仅作 DB 存储标签，实际数据来自 KuCoin）
INSTRUMENTS = [
    {
        "name": "spot_btc",
        "kucoin_symbol": "BTC-USDT",
        "endpoint": "kucoin",
        "db_symbol": "BTCUSDT",
        "exchange": Exchange.OKX,
        "contract": dict(pricetick=0.01, size=1, min_volume=0.0001,
                         rate=0.001, slippage=0.0),   # 现货吃单 ~0.1%
    },
    {
        "name": "perp_btc",
        "kucoin_symbol": "BTC-USDT",   # 复用 BTC-USDT 价格，套用永续低费率
        "endpoint": "kucoin",
        "db_symbol": "BTCUSDT_PERP",
        "exchange": Exchange.OKX,
        "contract": dict(pricetick=0.1, size=1, min_volume=0.0001,
                         rate=0.0005, slippage=0.0),  # 永续吃单 ~0.05%
    },
    {
        "name": "cross_ethbtc",
        "kucoin_symbol": "ETH-BTC",
        "endpoint": "kucoin",
        "db_symbol": "ETHBTC",
        "exchange": Exchange.OKX,
        "contract": dict(pricetick=0.000001, size=1, min_volume=0.0001,
                         rate=0.001, slippage=0.0),   # 交叉盘（BTC 计价）
    },
    {
        "name": "spot_eth",
        "kucoin_symbol": "ETH-USDT",
        "endpoint": "kucoin",
        "db_symbol": "ETHUSDT",
        "exchange": Exchange.OKX,
        "contract": dict(pricetick=0.01, size=1, min_volume=0.0001,
                         rate=0.001, slippage=0.0),
    },
]


def vt_symbol(db_symbol: str, exchange: Exchange) -> str:
    """构造 vt_symbol，如 BTCUSDT_PERP.OKX"""
    return f"{db_symbol}.{exchange.value}"


def _contract(name: str) -> dict:
    return next(i["contract"] for i in INSTRUMENTS if i["name"] == name)


# ---- 回测场景 ----
# 每个场景：vt_symbols 列表 + strategy_key + setting + contracts(vt_symbol -> 5 项参数)
SCENARIOS = {
    "spot": dict(
        vt_symbols=[vt_symbol("BTCUSDT", Exchange.OKX)],
        strategy="sma",
        setting=dict(fast_window=5, slow_window=20, trading_size=1),
        contracts={
            vt_symbol("BTCUSDT", Exchange.OKX): _contract("spot_btc"),
        },
    ),
    "perp": dict(
        vt_symbols=[vt_symbol("BTCUSDT_PERP", Exchange.OKX)],
        strategy="sma",
        setting=dict(fast_window=5, slow_window=20, trading_size=1),
        contracts={
            vt_symbol("BTCUSDT_PERP", Exchange.OKX): _contract("perp_btc"),
        },
    ),
    "cross": dict(
        vt_symbols=[vt_symbol("ETHBTC", Exchange.OKX)],
        strategy="sma",
        setting=dict(fast_window=5, slow_window=20, trading_size=1),
        contracts={
            vt_symbol("ETHBTC", Exchange.OKX): _contract("cross_ethbtc"),
        },
    ),
    "spread": dict(
        vt_symbols=[
            vt_symbol("BTCUSDT", Exchange.OKX),
            vt_symbol("ETHUSDT", Exchange.OKX),
        ],
        strategy="spread",
        setting=dict(lookback=30, entry_z=2.0, exit_z=0.5, trading_size=1, tick_add=1),
        contracts={
            vt_symbol("BTCUSDT", Exchange.OKX): _contract("spot_btc"),
            vt_symbol("ETHUSDT", Exchange.OKX): _contract("spot_eth"),
        },
    ),
}
