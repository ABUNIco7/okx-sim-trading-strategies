# -*- coding: utf-8 -*-
"""
永续合约回测专用配置（perp = perpetual）。
目标：主流币种 + 趋势(双均线) / 价差均值回归(跨资产·跨期) 双策略
      + 风险平价/波动率目标组合 + 永续原生成本(手续费/滑点/资金费/杠杆)。

数据：真·永续。价格用 DuckDB 中 P{s}USDT.BINANCE（币安 USDT 永续 1h K 线，由 download_perp.py 下载）；
资金费用真实历史 funding_{s}.csv（币安 /fapi/v1/fundingRate，由 download_perp.py 下载）。
注意 DOGE 现已纳入交易集（6 币），看板 6/6 币与实际交易一致。
"""
from datetime import datetime, timezone, timedelta
from vnpy_evo.trader.constant import Exchange, Interval

# ---- 全局 ----
INTERVAL = Interval.HOUR
END = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
START = END - timedelta(days=365 * 3)          # 3 年窗口
CAPITAL = 1_000_000                              # 历史回测默认本金（大资金稳健验证用）
# 实盘/预览用子资金线：回测想按 500U 预览名义规模时，把下行 SUB_CAPITAL 传进 replay 即可


# ---- 主流币种（永续最活跃，参与交易）----
SYMBOLS = ["BTC", "ETH", "SOL", "BNB", "XRP", "DOGE"]
DB_SYMBOL = {s: f"P{s}USDT" for s in SYMBOLS}   # 币安永续（6 币篮，参与交易 + regime + ERC 风险平价）
# 黄金永续 XAUUSDT：独立线（不进 6 币篮 / regime / ERC，避免污染现有 5 策略权重）；
# 仅作为单独策略与看板卡片。资金费在币安恒为 0.00000000（无持仓成本）。
DB_SYMBOL["XAU"] = "PXAUUSDT"
EXCHANGE = Exchange.BINANCE                    # DB 存储标签

# ---- 永续成本模型 ----
TAKER_FEE = 0.0005                             # 吃单 5bps
MAKER_FEE = 0.0002                             # 挂单 2bps（本回测按吃单计，留作扩展）
SLIPPAGE_BPS = 0.0005                          # 滑点 5bps（成交额）
# 资金费现为真实历史（funding_{s}.csv），不再用以下建模均值；保留仅作兜底/参考。
FUNDING_PER_8H = {                             # 每 8h 资金费率（典型均值，兜底用）
    "BTC": 0.0001, "ETH": 0.0001, "SOL": 0.0003,
    "BNB": 0.0001, "XRP": 0.0002, "DOGE": 0.0003,
}
FUNDING_PERIOD_H = 8

# ---- 组合分配（风险平价 + 波动率目标）----
# 2026-08-23 调整：原 TARGET_ANNUAL_VOL=0.45 / LEV_CAP=3.0 是为 100 万回测本金调的稳健值
# （回撤目标 4-11%）。用户计划 500U 实盘、抗风险强（可接受 50% 回撤）、想看明显盈亏，
# 故整体上调到 A 档：波动目标 0.80 / 杠杆上限 5.0（回撤预期 ~15-20%，仍远低于 50% 上限）。
TARGET_ANNUAL_VOL = 3.00                       # 组合目标年化波动（C档·最终：用户500U实盘/扛50%回撤/想明显盈亏 → 3y回撤-49.96%卡线内、名义2.12x、收益+204%）
LEV_CAP = 8.0                                  # 总杠杆上限（多空合计毛敞口，FIXED 模式也会 clip 到这里）
SUB_CAPITAL = 500.0                            # 实盘子资金线（USDT）：回测/下单按此规模换算名义，便于预览真实盈亏额

# ============================================================
#  滚仓配置（2026-08-23 新增 · B档进攻滚仓）
#  用户：500U本金、判断牛市、抗风险强(可接受50%回撤)、想明显盈亏+滚仓放大
#  机制：① 趋势金字塔加仓（盈利中币种按高周期趋势强度追加，递减不摊平）
#        ② 净值再平衡（净值涨超阈值，把新增利润按ERC重新分配，利润滚雪球）
# ============================================================
PYRAMID_ENABLED = True                        # 是否启用趋势金字塔加仓
PYRAMID_MAX_LAYER = 3                         # 最大加仓层数（第1层=基础ERC权重，2/3层递减追加）
PYRAMID_STEP = 0.5                            # 每层递减系数（第N层追加 = 基础 × step^(N-1)）
PYRAMID_TREND_MIN = 0.6                       # 高周期趋势强度阈值（4h+1d同向且强度≥此才加仓）
PYRAMID_SINGLE_CAP = 0.40                     # 单币仓位上限（加仓后，含基础；牛市可集中到40%）
REBALANCE_ENABLED = True                      # 是否启用净值再平衡滚仓（实战建议手动触发，勿自动高频跑）
REBALANCE_THRESHOLD = 1.25                    # 净值/初始本金 ≥ 此值触发再平衡（涨25%滚一次）
REBALANCE_TAKE_PROFIT = 0.0                   # 再平衡时锁利润比例（0=全滚；设0.3=每轮锁30%利润出金）
REBALANCE_INIT_CAPITAL = 500.0                # 再平衡基准本金（=SUB_CAPITAL，净值对比锚点）
# 2026-08-23 回测结论：自动再平衡在回撤期会维持虚高仓位→回撤炸到-70%，故实战改为手动触发。
# 推荐实战路径：金字塔加仓(自动)为主引擎 + 账户翻倍后手动跑一次 --rebalance 锁利润滚仓。

# 2026-08-23：用户选 X 方案——放弃波动率逆缩放，直接钉死组合名义杠杆。
# 设此值后 allocate() 的 k 直接 = FIXED_LEVERAGE（ERC 权重仍保证各币风险贡献相等），
# 不再因市场波动高而自动降杠杆。None 则用旧波动率目标模式（TARGET_ANNUAL_VOL）。
FIXED_LEVERAGE = None                         # None=走旧波动率目标模式（逆缩放，自带风控）；设数值=钉死名义杠杆（X方案，易爆仓）
VOL_WINDOW = 720                               # 滚动波动窗口（1h 根，=30 天）
CORR_ASSUMED = 0.5                             # 旧版组合波动估算用的平均相关系数（保守）；ERC 已改用真实协方差
ERC_WINDOW_D = 60                              # ERC 等风险贡献的协方差滚动窗口（交易日）

# ---- 周期（回测内 resample）----
TIMEFRAMES = ["1h", "4h", "1d"]

# ---- 策略参数 ----
# 趋势双均线：(25,60) 稳健基线。
# 曾试 walk-forward 优选 (15,40)（60d 窗口毛收益口径），但净口径含成本后非稳健：
#   (15,40) 换手更高（3y 成本 22.45% vs 14.15%）、1y 净 -0.28%/Sharpe-0.00/DD-10.80%，
#   而 (25,60) 同期 +7.74%/1.16/-4.20%；3y (15,40) 仅微胜 26.11% vs 22.20%。
#   故回退 (25,60)：低摩擦、两周期均正 Sharpe、更适合实盘小时级监控。
SMA_PARAMS = {                                 # 趋势：双均线交叉（稳健基线）
    "1h": (25, 60), "4h": (25, 60), "1d": (25, 60),
}
MR_PARAMS = {                                  # 价差均值回归
    "inter_period": dict(window=48, entry_z=2.0, exit_z=0.5),   # 1h 价 vs 4h MA 价差
    "cross_asset":  dict(window=96, entry_z=2.0, exit_z=0.5),   # 各币 / BTC 比率
}
COMBO_TREND_W = 0.6                            # 组合内趋势权重（>=0.5 让趋势主导）
COMBO_MR_W = 0.4
SYMBOL_THRESH = 0.33                           # 跨周期投票 hysteresis 阈值
