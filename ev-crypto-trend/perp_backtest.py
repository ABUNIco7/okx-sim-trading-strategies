# -*- coding: utf-8 -*-
"""
永续合约回测器（perp）：主流币种 + 趋势/价差均值回归双策略 + 风险平价/波动率目标组合
                   + 永续原生成本（手续费/滑点/资金费/杠杆）。

数据：DuckDB 中 P{s}USDT.BINANCE（币安 USDT 永续 1h K 线，3 年，由 download_perp.py 下载）；
资金费用真实历史 funding_{s}.csv（币安 /fapi/v1/fundingRate）。价格与资金费均为真·永续，非代理/建模。

运行：
  E:/WorkBuddy/EV/veighna_evo_venv2/Scripts/python.exe E:/WorkBuddy/EV/perp_backtest.py
"""
import os
import numpy as np
import pandas as pd
from datetime import timezone as _tz
# vnpy-novastrategy 仅在 run_backtest / load_1h 中需要（live 盯盘不需要），
# 改为函数内 import 让 ai_monitor.py 单独跑时不必安装 vnpy。
# from vnpy_novastrategy.backtesting import load_bar_data

HERE = os.path.dirname(os.path.abspath(__file__))

from perp_config import (
    SYMBOLS, DB_SYMBOL, EXCHANGE, INTERVAL, START, END, CAPITAL, SUB_CAPITAL,
    TAKER_FEE, SLIPPAGE_BPS, FUNDING_PER_8H, FUNDING_PERIOD_H,
    TARGET_ANNUAL_VOL, LEV_CAP, VOL_WINDOW, ERC_WINDOW_D, FIXED_LEVERAGE,
    TIMEFRAMES, SMA_PARAMS, MR_PARAMS, COMBO_TREND_W, COMBO_MR_W, SYMBOL_THRESH,
)

PPY = 365 * 24  # 1h 根数/年

PREVIEW_CAPITAL = SUB_CAPITAL  # 回测净值/单币名义预览用的子资金线（--capital 可覆盖）


def vt(db_symbol: str) -> str:
    return f"{db_symbol}.{EXCHANGE.value}"


def load_1h(symbol: str) -> pd.Series:
    from vnpy_novastrategy.backtesting import load_bar_data
    bars = load_bar_data(vt(DB_SYMBOL[symbol]), INTERVAL, START, END)
    rows = []
    for b in bars:
        dt = b.datetime
        if dt.tzinfo:
            dt = dt.astimezone(_tz.utc).replace(tzinfo=None)
        rows.append((dt, b.close_price))
    return pd.Series({dt: c for dt, c in rows}).sort_index()


def resample_close(s: pd.Series, rule: str) -> pd.Series:
    return s.resample(rule).last().dropna()


# ---------- 真实资金费（币安历史）----------
def load_funding(symbol: str) -> pd.Series:
    """读取 funding_{symbol}.csv（币安真实资金费率历史），返回 index=naive UTC 资金费时间、value=费率。"""
    p = os.path.join(HERE, f"funding_{symbol}.csv")
    if not os.path.exists(p):
        return pd.Series(dtype=float)
    df = pd.read_csv(p)
    idx = pd.to_datetime(df["t"], unit="ms", utc=True).dt.tz_localize(None)
    return pd.Series(df["rate"].values, index=idx).sort_index()


def funding_on_grid(grid: pd.DatetimeIndex, fser: pd.Series) -> pd.Series:
    """把资金费序列对齐到 1h 网格：资金费时间恰落在某根 bar 上（币安每 8h 在 :00 UTC），
    该 bar 计入对应费率，其余为 0。返回与 grid 等长的 Series。"""
    if fser is None or len(fser) == 0:
        return pd.Series(0.0, index=grid)
    return fser.reindex(grid).fillna(0.0)


# ---------- 信号 ----------
def sma_target(close: pd.Series, fast: int, slow: int) -> pd.Series:
    f = close.rolling(fast).mean()
    sl = close.rolling(slow).mean()
    return pd.Series(np.where(f > sl, 1.0, -1.0), index=close.index)


def zscore(series: pd.Series, window: int) -> pd.Series:
    ma = series.rolling(window).mean()
    sd = series.rolling(window).std()
    return (series - ma) / sd


def hysteresis(raw: pd.Series, thresh: float) -> pd.Series:
    out = pd.Series(0.0, index=raw.index)
    prev = 0.0
    for t in raw.index:
        v = raw.loc[t]
        if v > thresh:
            target = 1.0
        elif v < -thresh:
            target = -1.0
        else:
            target = prev
        out.loc[t] = target
        prev = target
    return out


def build_signals(close_1h: pd.Series, grid: pd.DatetimeIndex, anchor_close: pd.Series = None):
    """返回该币种的趋势/价差MR/组合 三套目标（aligned to grid）。"""
    # --- 趋势（双均线，跨周期均值 + 投票）---
    trend_tf = {}
    mr_tf = {}
    for tf in TIMEFRAMES:
        rule = {"1h": "1h", "4h": "4h", "1d": "D"}[tf]
        c = resample_close(close_1h, rule)
        trend_tf[tf] = sma_target(c, *SMA_PARAMS[tf]).reindex(grid).ffill().fillna(0.0)
        # --- 价差均值回归 ---
        # ① 跨期：1h 价 / 4h MA 的偏离 z-score（均值回归）
        ma4h = resample_close(close_1h, "4h").rolling(MR_PARAMS["inter_period"]["window"]).mean().reindex(grid).ffill()
        spread_ip = (close_1h / ma4h - 1.0)
        zip_ip = zscore(spread_ip, MR_PARAMS["inter_period"]["window"])
        sig_ip = np.where(zip_ip > MR_PARAMS["inter_period"]["entry_z"], -1.0,
                  np.where(zip_ip < -MR_PARAMS["inter_period"]["entry_z"], 1.0, 0.0))
        # ② 跨资产：各币 / BTC 比率 z-score（配对式均值回归）
        if anchor_close is not None:
            ratio = (close_1h / anchor_close).replace([np.inf, -np.inf], np.nan).ffill()
            zca = zscore(ratio, MR_PARAMS["cross_asset"]["window"])
            sig_ca = np.where(zca > MR_PARAMS["cross_asset"]["entry_z"], -1.0,
                      np.where(zca < -MR_PARAMS["cross_asset"]["entry_z"], 1.0, 0.0))
            sig_ca = pd.Series(sig_ca, index=grid).fillna(0.0)
        else:
            sig_ca = pd.Series(0.0, index=grid)
        sig_ip = pd.Series(sig_ip, index=grid).fillna(0.0)
        mr_tf[tf] = (sig_ip + sig_ca) / 2.0  # 合并跨期+跨资产
    # 跨周期投票
    trend_sig = pd.DataFrame(trend_tf, index=grid).mean(axis=1)
    mr_sig = pd.DataFrame(mr_tf, index=grid).mean(axis=1)
    trend_target = hysteresis(trend_sig, SYMBOL_THRESH)
    mr_target = hysteresis(mr_sig, SYMBOL_THRESH)
    combined_raw = COMBO_TREND_W * trend_sig + COMBO_MR_W * mr_sig
    combined_target = hysteresis(combined_raw, SYMBOL_THRESH)
    return dict(trend=trend_target, mr=mr_target, combined=combined_target)


# ---------- 多策略对比用信号（供 paper_trader 接入）----------
def funding_carry_targets(closes_1h: dict, grid: pd.DatetimeIndex, window: int = 21):
    """资金费率套利（市场中性）：各币 trailing-mean 费率，多低/负费率、空高费率。
    仅在 8h 资金费事件上滚动求均（window=21 次≈7天），再 ffill 到 1h，事件间持仓不变→低换手；
    每根 bar 截面排序：费率最低的 long_n 个做多、最高的 long_n 个做空，中间中性；净敞口≈0。"""
    means = {}
    for s in SYMBOLS:
        fser = load_funding(s)                        # 事件序列(每8h)
        m = fser.rolling(window).mean()               # 在事件上 roll，不被 1h 的 0 稀释
        means[s] = m.reindex(grid).ffill()            # 对齐 1h 并向前填充（事件间不变）
    df = pd.DataFrame(means, index=grid)
    ranks = df.rank(axis=1)
    N = len(SYMBOLS)
    long_n = N // 2
    targets = {}
    for s in SYMBOLS:
        t = pd.Series(0.0, index=grid)
        t[ranks[s] <= long_n] = 1.0 / long_n          # 费率最低 → 做多（收/少付资金费）
        t[ranks[s] > N - long_n] = -1.0 / long_n       # 费率最高 → 做空（赚资金费）
        targets[s] = t.ffill().fillna(0.0)
    return targets


def xsmom_targets(closes_1h: dict, grid: pd.DatetimeIndex, lookback: int = 72, k: int = 2,
                  rebal: int = 24):
    """截面动量（市场中性）：各币 lookback 窗口收益，截面排序后多最强 k 个、空最弱 k 个。
    lookback=72(≈3天) 避免与 trend 的双均线过度重叠；每 rebal=24 根(≈每日)才重新调仓，期间维持→低换手。"""
    mom = {}
    for s in SYMBOLS:
        c = closes_1h[s].reindex(grid).ffill()
        mom[s] = c.pct_change(lookback)
    df = pd.DataFrame(mom, index=grid)
    ranks = df.rank(axis=1)
    N = len(SYMBOLS)
    targets = {}
    for s in SYMBOLS:
        t = pd.Series(0.0, index=grid)
        t[ranks[s] > N - k] = 1.0 / k                  # 动量最强 → 做多
        t[ranks[s] <= k] = -1.0 / k                    # 动量最弱 → 做空
        # 仅每 rebal 根重新调仓一次，期间 ffill 维持，降低换手/成本
        t = t.where(grid.isin(grid[::rebal])).ffill().fillna(0.0)
        targets[s] = t
    return targets


def donchian_targets(closes_1h: dict, grid: pd.DatetimeIndex, N: int = 48):
    """通道突破（趋势跟踪）：close 突破 N 根最高/最低则多/空，否则维持前仓位（hysteresis）。
    N=48(≈2天) 作为双均线趋势之外的另一种趋势视角。"""
    targets = {}
    for s in SYMBOLS:
        c = closes_1h[s].reindex(grid).ffill()
        upper = c.rolling(N).max().shift(1)
        lower = c.rolling(N).min().shift(1)
        sig = np.where(c >= upper, 1.0, np.where(c <= lower, -1.0, np.nan))
        targets[s] = pd.Series(sig, index=grid).ffill().fillna(0.0)
    return targets


def meanrev_targets(closes_1h: dict, grid: pd.DatetimeIndex, window: int = 48,
                    entry_z: float = 2.0):
    """均值回归（逆势）：Bollinger z=(close-sma)/std，z<-entry 做多(超卖)、z>entry 做空(超买)。
    用 hysteresis 维持仓位直到 z 回中，避免来回打脸；与 trend 形成天然对冲。"""
    targets = {}
    for s in SYMBOLS:
        c = closes_1h[s].reindex(grid).ffill()
        ma = c.rolling(window).mean()
        sd = c.rolling(window).std()
        z = (c - ma) / sd
        targets[s] = hysteresis(-z, entry_z)           # -z>entry ⇔ z<-entry → 做多(超卖)
    return targets


# ---------- 新增：6 套经典系统化交易系统（替代 funding/momentum/donchian/reversion）----------
# 数据来源与旧策略一致（币安永续 1h + 真实资金费），统一经 allocate(rp) 做 ERC 风险平价 + 波动率目标。
# 设计目标（据 CSDN《全球十大程序化交易系统》复盘：8/10 顶级系统为趋势/突破类）：
#   补齐趋势家族的「机制多样化」——Bollinger 突破 / 区间突破 / 时间序列动量 / 慢趋势 / ATR 通道止损，
#   并用一套改进版资金费率套利做市场中性对冲（避免与强趋势对赌）。
NEW_STRAT_PARAMS = dict(
    aberration=dict(L=20, k=2.0),                 # Bollinger 通道突破：收破 MA±kσ 入场，回穿 MA 出场
    dual_thrust=dict(N=4, K1=0.5, K2=0.5),        # 日级区间突破（以昨收为锚，K 倍 N 日区间）
    tsmom=dict(L=1440, band=0.02),                # 时间序列动量（60d 收益符号 + hysteresis 带）
    slow_trend=dict(fast=168, slow=720),          # 慢趋势：周/月 EMA 交叉（1h 根数：7d/30d）
    atr_channel=dict(N=48, K=3.0),                # ATR 通道突破 + 跟踪止损（N=2d，止损=K×ATR）
    funding_v2=dict(win=21, spread_thresh=0.6, mom_L=1440, mom_gate=0.15),
    rbreaker=dict(K=0.25),                  # R-Breaker 枢轴反转：前日 H/L/C 算 pivot，±K×range 反转，更靠极值的突破覆盖
    turtle=dict(eN=480, xN=240),            # Turtle 海龟：前 20日(480根1h)通道突破入场，前 10日(240根)反向出场
    golden_sx=dict(fast=72, slow=720, stop_pct=0.05, trail_pct=0.08),  # 回踩介入：3d/30d EMA 定趋势，回踩快EMA介入+双止损
    andromeda=dict(fast=720, slow=1440, hold=1440),                     # 时间退出：30d/60d SMA 定方向，持仓 60d 强制出场
    rsg=dict(slow=720, N=48, K=3.0),        # Ready-Set-Go：30d EMA 趋势 + K×ATR 波动率自适应跟踪止损
)


def aberration_targets(closes_1h: dict, grid: pd.DatetimeIndex, L: int = None, k: float = None):
    """Aberration（Bollinger 通道突破，趋势跟踪家族）：收价突破 MA±kσ 入场，回穿 MA 出场。
    与 donchian(固定高低突破持有) 的区别：出场条件为回穿中轨 MA，而非反向突破，回撤更可控。"""
    p = NEW_STRAT_PARAMS["aberration"]
    L = L or p["L"]; k = k or p["k"]
    targets = {}
    for s in SYMBOLS:
        c = np.asarray(closes_1h[s].reindex(grid).ffill().values, dtype=float)
        n = len(c)
        cs = pd.Series(c)
        ma = cs.rolling(L).mean().values
        sd = cs.rolling(L).std().values
        upper = ma + k * sd
        lower = ma - k * sd
        out = np.zeros(n); pos = 0.0
        for i in range(n):
            if np.isnan(upper[i]) or np.isnan(lower[i]):
                out[i] = pos; continue
            if pos == 0:
                if c[i] >= upper[i]:
                    pos = 1.0
                elif c[i] <= lower[i]:
                    pos = -1.0
            elif pos > 0:
                if c[i] < ma[i]:
                    pos = 0.0
            else:
                if c[i] > ma[i]:
                    pos = 0.0
            out[i] = pos
        targets[s] = pd.Series(out, index=grid).ffill().fillna(0.0)
    return targets


def dual_thrust_targets(closes_1h: dict, grid: pd.DatetimeIndex, N: int = None, K1: float = None, K2: float = None):
    """Dual Thrust（日级开盘区间突破）：以「昨收」为锚，当收价突破 昨收±K×N日区间 时多/空，日内持有。
    与 donchian/aberration 区别：用 N 日振幅(K 倍)做动态突破阈值，而非固定高低点或 Bollinger 带。"""
    p = NEW_STRAT_PARAMS["dual_thrust"]
    N = N or p["N"]; K1 = K1 or p["K1"]; K2 = K2 or p["K2"]
    targets = {}
    for s in SYMBOLS:
        c = closes_1h[s].reindex(grid).ffill()
        d = c.resample("D").last()
        R = (d.rolling(N + 1).max() - d.rolling(N + 1).min())
        prev_c = d.shift(1)
        prev_R = R.shift(1)
        buy = prev_c + K1 * prev_R          # 上破触发（用 t-1 日收盘+区间定义）
        sell = prev_c - K2 * prev_R         # 下破触发
        dsig = np.where(d > buy, 1.0, np.where(d < sell, -1.0, np.nan))
        # 关键：日级决策由当日 23:00 收盘确定，只能从「次日」开盘生效，
        # 否则日内 00–22 点会提前用到当日收盘（前视偏差，会严重高估收益）。shift(1) 修正。
        dsig_d = pd.Series(dsig, index=d.index).shift(1).ffill().fillna(0.0)
        targets[s] = dsig_d.reindex(grid).ffill().fillna(0.0)
    return targets


def tsmom_targets(closes_1h: dict, grid: pd.DatetimeIndex, L: int = None, band: float = None):
    """时间序列动量(TSMOM)：用「过去 L 根收益的符号」定方向（不带截面对冲），是趋势跟踪最纯净的表达。
    用 hysteresis 带（±band）避免小幅震荡反复翻转；与 xsmom(截面动量·中性) 完全区分。"""
    p = NEW_STRAT_PARAMS["tsmom"]
    L = L or p["L"]; band = band if band is not None else p["band"]
    targets = {}
    for s in SYMBOLS:
        c = closes_1h[s].reindex(grid).ffill()
        mom = (c / c.shift(L) - 1.0).values
        out = np.zeros(len(mom)); pos = 0.0
        for i in range(len(mom)):
            if np.isnan(mom[i]):
                out[i] = pos; continue
            if mom[i] > band:
                pos = 1.0
            elif mom[i] < -band:
                pos = -1.0
            # 否则维持前仓位（hysteresis）
            out[i] = pos
        targets[s] = pd.Series(out, index=grid).ffill().fillna(0.0)
    return targets


def slow_trend_targets(closes_1h: dict, grid: pd.DatetimeIndex, fast: int = None, slow: int = None):
    """慢趋势（周/月 EMA 交叉）：fast≈7d、slow≈30d 的 EMA 金叉/死叉。
    与现有 trend(25/60h≈1d/2.5d 双均线) 区分：更慢、指数加权、跨尺度不重叠，做长期方向滤网。"""
    p = NEW_STRAT_PARAMS["slow_trend"]
    fast = fast or p["fast"]; slow = slow or p["slow"]
    targets = {}
    for s in SYMBOLS:
        c = closes_1h[s].reindex(grid).ffill()
        ef = c.ewm(span=fast, adjust=False).mean()
        es = c.ewm(span=slow, adjust=False).mean()
        diff = (ef - es) / es
        sig = np.where(diff > 0, 1.0, np.where(diff < 0, -1.0, 0.0))
        targets[s] = pd.Series(sig, index=grid).ffill().fillna(0.0)
    return targets


def atr_channel_targets(closes_1h: dict, grid: pd.DatetimeIndex, N: int = None, K: float = None):
    """ATR 通道突破 + 跟踪止损：收价突破 N 日最高/最低入场，之后用 K×ATR 跟踪止损离场。
    与 donchian(突破后持有至反向突破) 区别：波动自适应止损，强势回撤即离场 → 回撤更紧。"""
    p = NEW_STRAT_PARAMS["atr_channel"]
    N = N or p["N"]; K = K or p["K"]
    targets = {}
    for s in SYMBOLS:
        c = np.asarray(closes_1h[s].reindex(grid).ffill().values, dtype=float)
        n = len(c)
        cs = pd.Series(c)
        hi = cs.rolling(N).max().shift(1).values
        lo = cs.rolling(N).min().shift(1).values
        tr = cs.diff().abs().rolling(N).mean().values       # ATR 近似（平均真实波幅）
        out = np.zeros(n); pos = 0.0; stop = 0.0
        for i in range(n):
            if np.isnan(hi[i]) or np.isnan(tr[i]):
                out[i] = pos; continue
            if pos == 0:
                if c[i] >= hi[i]:
                    pos = 1.0; stop = c[i] - K * tr[i]
                elif c[i] <= lo[i]:
                    pos = -1.0; stop = c[i] + K * tr[i]
            elif pos > 0:
                stop = max(stop, c[i] - K * tr[i])
                if c[i] < stop:
                    pos = 0.0
            else:
                stop = min(stop, c[i] + K * tr[i])
                if c[i] > stop:
                    pos = 0.0
            out[i] = pos
        targets[s] = pd.Series(out, index=grid).ffill().fillna(0.0)
    return targets


def funding_v2_targets(closes_1h: dict, grid: pd.DatetimeIndex, win: int = None,
                       mom_L: int = None, mom_gate: float = None):
    """改进版资金费率套利（市场中性）：沿用 v1 的「截面排序多低费率/空高费率」核心，
    新增趋势门控：对某币强上涨(mom>mom_gate)时削弱其做空权重，避免与强趋势对赌（v1 在牛市会被空单碾）。
    净敞口≈0（long_n=short_n）。去掉了 v0 误用的 z-score 极差过滤器（资金费率截面离散度极小，
    原阈值使其全程空仓）。"""
    p = NEW_STRAT_PARAMS["funding_v2"]
    win = win or p["win"]
    mom_L = mom_L or p["mom_L"]; mom_gate = mom_gate or p["mom_gate"]
    means, mom = {}, {}
    for s in SYMBOLS:
        fm = load_funding(s).rolling(win).mean().reindex(grid).ffill().fillna(0.0)
        means[s] = fm
        c = closes_1h[s].reindex(grid).ffill()
        mom[s] = (c / c.shift(mom_L) - 1.0).fillna(0.0)
    df = pd.DataFrame(means, index=grid)
    ranks = df.rank(axis=1)
    N = len(SYMBOLS); long_n = N // 2
    targets = {}
    for s in SYMBOLS:
        t = pd.Series(0.0, index=grid)
        t[ranks[s] <= long_n] = 1.0 / long_n            # 费率最低 → 做多（收/少付资金费）
        t[ranks[s] > N - long_n] = -1.0 / long_n         # 费率最高 → 做空（赚资金费）
        t = t.mask((t < 0) & (mom[s] > mom_gate), t * 0.3)   # 强上涨：削弱做空
        targets[s] = t.ffill().fillna(0.0)
    return targets


def rbreaker_targets(closes_1h: dict, grid: pd.DatetimeIndex, K: float = None):
    """R-Breaker（枢轴反转，源自《全球十大程序化交易系统》）：
    用「前一日」H/L/C 计算枢轴 pivot = (H+L+C)/3 与振幅 range=H-L；次日依价格相对位置定信号：
      - 反转买：当日最低价 < pivot - K×range（跌入下反转区，预期弹回 pivot）→ +1
      - 反转卖：当日最高价 > pivot + K×range（涨入上反转区，预期回落 pivot）→ -1
      - 突破覆盖：若价进一步升破 benter(=前高 - K×range)→ 反手追多(趋势跟随)；
                  跌破 senter(=前低 + K×range)→ 反手追空(趋势跟随)。突破信号覆盖反转。
    日级决策由当日收盘确定、只能从次日生效（shift(1) 防前视），与 dual_thrust 同一规范。"""
    p = NEW_STRAT_PARAMS["rbreaker"]
    K = K if K is not None else p["K"]
    targets = {}
    for s in SYMBOLS:
        c = closes_1h[s].reindex(grid).ffill()
        d = c.resample("D")
        h = d.max(); l = d.min(); cl = d.last()
        ph = h.shift(1); pl = l.shift(1); pc = cl.shift(1)        # 前一日 H/L/C（防前视）
        pv = (ph + pl + pc) / 3
        rng = (ph - pl)
        bsetup = pv - K * rng
        ssetup = pv + K * rng
        benter = bsetup + (ph - pv)   # = 前高 - K×range（突破买，靠近前高）
        senter = ssetup - (pv - pl)   # = 前低 + K×range（突破卖，靠近前低）
        hi = h.values; lo = l.values
        sig = np.zeros(len(h))
        for i in range(len(h)):
            if np.isnan(pv.iloc[i]):
                continue
            pos = 0.0
            if lo[i] < bsetup.iloc[i]:
                pos = 1.0
            elif hi[i] > ssetup.iloc[i]:
                pos = -1.0
            if hi[i] > benter.iloc[i]:
                pos = 1.0
            elif lo[i] < senter.iloc[i]:
                pos = -1.0
            sig[i] = pos
        dsig = pd.Series(sig, index=h.index).shift(1).ffill().fillna(0.0)
        targets[s] = dsig.reindex(grid).ffill().fillna(0.0)
    return targets


def turtle_targets(closes_1h: dict, grid: pd.DatetimeIndex, eN: int = None, xN: int = None):
    """Turtle（海龟交易法则，源自《全球十大程序化交易系统》）：
    价格突破「前 eN 根(默认480=20日)最高」做多、跌破「前 eN 根最低」做空（S1 入场）；
    反向突破「前 xN 根(默认240=10日)」出场。纯日级通道突破趋势跟踪，
    与 trend(双均线)/slow_trend(EMA交叉)/dual_thrust(日级区间) 机制互补。
    用 shift(1) 排除当日，避免前视（入场用前 eN 根极值，而非含当日）。"""
    p = NEW_STRAT_PARAMS["turtle"]
    eN = eN or p["eN"]; xN = xN or p["xN"]
    targets = {}
    for s in SYMBOLS:
        c = np.asarray(closes_1h[s].reindex(grid).ffill().values, dtype=float)
        n = len(c)
        cs = pd.Series(c)
        hi_e = cs.rolling(eN).max().shift(1).values
        lo_e = cs.rolling(eN).min().shift(1).values
        hi_x = cs.rolling(xN).max().shift(1).values
        lo_x = cs.rolling(xN).min().shift(1).values
        out = np.zeros(n); pos = 0.0
        for i in range(n):
            if np.isnan(hi_e[i]) or np.isnan(lo_e[i]):
                out[i] = pos; continue
            if pos == 0:
                if c[i] >= hi_e[i]:
                    pos = 1.0
                elif c[i] <= lo_e[i]:
                    pos = -1.0
            elif pos > 0:
                if c[i] <= lo_x[i]:
                    pos = 0.0
            else:
                if c[i] >= hi_x[i]:
                    pos = 0.0
            out[i] = pos
        targets[s] = pd.Series(out, index=grid).ffill().fillna(0.0)
    return targets


def golden_sx_targets(closes_1h: dict, grid: pd.DatetimeIndex, fast: int = None, slow: int = None,
                      stop_pct: float = None, trail_pct: float = None):
    """Golden SX（回踩介入趋势，源自十大程序化交易系统）：先确认长线趋势(慢 EMA)，
    等价格**回踩**到快 EMA(小幅回调、未破趋势)再介入——与现有突破/交叉「追突破」入场完全不同，
    是「趋势中抄底」入场，降低追高、减少洗盘。配双止损：① 资金保护(-stop_pct 清仓)
    ② 盈利跟踪止损(自峰值回撤 trail_pct 清仓，锁定利润)。"""
    p = NEW_STRAT_PARAMS["golden_sx"]
    fast = fast or p["fast"]; slow = slow or p["slow"]
    stop_pct = stop_pct if stop_pct is not None else p["stop_pct"]
    trail_pct = trail_pct if trail_pct is not None else p["trail_pct"]
    targets = {}
    for s in SYMBOLS:
        c = np.asarray(closes_1h[s].reindex(grid).ffill().values, dtype=float)
        n = len(c)
        ef = pd.Series(c).ewm(span=fast, adjust=False).mean().values
        es = pd.Series(c).ewm(span=slow, adjust=False).mean().values
        out = np.zeros(n); pos = 0.0; entry = 0.0; peak = 0.0; trough = 0.0
        for i in range(n):
            if np.isnan(ef[i]) or np.isnan(es[i]):
                out[i] = pos; continue
            uptrend = c[i] > es[i]; downtrend = c[i] < es[i]
            if pos == 0:
                if uptrend and (c[i] < ef[i]):            # 回踩：仍处多头趋势但价格回到快EMA下(小幅回调)
                    pos = 1.0; entry = c[i]; peak = c[i]
                elif downtrend and (c[i] > ef[i]):         # 反弹：仍处空头趋势但价格回到快EMA上
                    pos = -1.0; entry = c[i]; trough = c[i]
            elif pos > 0:
                peak = max(peak, c[i])
                if c[i] < es[i]:                      pos = 0.0   # 趋势破
                elif (c[i] / entry - 1) < -stop_pct:  pos = 0.0   # 资金保护止损
                elif (peak / c[i] - 1) > trail_pct:   pos = 0.0   # 盈利跟踪止损
            else:
                trough = min(trough, c[i])
                if c[i] > es[i]:                      pos = 0.0
                elif (entry / c[i] - 1) < -stop_pct:  pos = 0.0
                elif (c[i] / trough - 1) > trail_pct: pos = 0.0
            out[i] = pos
        targets[s] = pd.Series(out, index=grid).ffill().fillna(0.0)
    return targets


def andromeda_targets(closes_1h: dict, grid: pd.DatetimeIndex, fast: int = None, slow: int = None, hold: int = None):
    """Andromeda（时间退出趋势，源自十大程序化交易系统）：长线趋势(SMA 快慢交叉)定方向，
    按信号入场后**持仓固定 hold 根强制出场**(与价格信号无关，时间衰减退出)，若持仓期间趋势反向则提前出场。
    全市场同参数、少优化、长期一致性强——出场维度与现有「价格信号出场」完全不同。"""
    p = NEW_STRAT_PARAMS["andromeda"]
    fast = fast or p["fast"]; slow = slow or p["slow"]; hold = hold or p["hold"]
    targets = {}
    for s in SYMBOLS:
        c = np.asarray(closes_1h[s].reindex(grid).ffill().values, dtype=float)
        n = len(c)
        ef = pd.Series(c).rolling(fast).mean().values
        es = pd.Series(c).rolling(slow).mean().values
        out = np.zeros(n); pos = 0.0; held = 0
        for i in range(n):
            if np.isnan(ef[i]) or np.isnan(es[i]):
                out[i] = pos; continue
            bull = ef[i] > es[i]; bear = ef[i] < es[i]
            if pos == 0:
                if bull:    pos = 1.0;  held = 0
                elif bear:  pos = -1.0; held = 0
            else:
                held += 1
                if pos > 0 and (bear or held >= hold):   pos = 0.0
                elif pos < 0 and (bull or held >= hold): pos = 0.0
            out[i] = pos
        targets[s] = pd.Series(out, index=grid).ffill().fillna(0.0)
    return targets


def rsg_targets(closes_1h: dict, grid: pd.DatetimeIndex, slow: int = None, N: int = None, K: float = None):
    """Ready-Set-Go（波动率自适应跟踪止损趋势，源自十大程序化交易系统）：先确认长线趋势(慢 EMA)再入场，
    之后用 K×ATR 做波动率自适应跟踪止损(ratchet 随峰值/谷值移动)。与 atr_channel(裸突破失败) 的区别：
    先趋势门控再入场(非裸突破)，波动自适应止损更平滑；参数随趋势强弱隐性调整。"""
    p = NEW_STRAT_PARAMS["rsg"]
    slow = slow or p["slow"]; N = N or p["N"]; K = K if K is not None else p["K"]
    targets = {}
    for s in SYMBOLS:
        c = np.asarray(closes_1h[s].reindex(grid).ffill().values, dtype=float)
        n = len(c)
        es = pd.Series(c).ewm(span=slow, adjust=False).mean().values
        tr = pd.Series(c).diff().abs().rolling(N).mean().values      # ATR 近似
        out = np.zeros(n); pos = 0.0; stop = 0.0
        for i in range(n):
            if np.isnan(es[i]) or np.isnan(tr[i]):
                out[i] = pos; continue
            uptrend = c[i] > es[i]; downtrend = c[i] < es[i]
            if pos == 0:
                if uptrend:   pos = 1.0; stop = c[i] - K * tr[i]
                elif downtrend: pos = -1.0; stop = c[i] + K * tr[i]
            elif pos > 0:
                stop = max(stop, c[i] - K * tr[i])
                if c[i] < stop: pos = 0.0
            else:
                stop = min(stop, c[i] + K * tr[i])
                if c[i] > stop: pos = 0.0
            out[i] = pos
        targets[s] = pd.Series(out, index=grid).ffill().fillna(0.0)
    return targets


# ---------- 组合分配：风险平价 + 波动率目标 ----------
def erc_weights(returns: pd.DataFrame, window: int, max_iter: int = 200, tol: float = 1e-9):
    """等风险贡献(ERC)权重：在每 rolling window 的协方差矩阵上做 fixed-point 迭代
    w_i ∝ 1/(Σw)_i 并归一，使各资产风险贡献相等（真·风险平价，无需假设相关系数）。
    返回与 returns 同索引的权重 DataFrame。窗口不足时沿用上一期权重（首期等权）。"""
    cols = list(returns.columns)
    N = len(cols)
    idx = returns.index
    w = pd.DataFrame(np.nan, index=idx, columns=cols)
    vals = returns.values
    n = len(idx)
    prev_w = np.ones(N) / N
    for t in range(n):
        seg = vals[t - window:t] if t >= window else None
        if seg is None or np.any(np.isnan(seg)):
            w.iloc[t] = prev_w
            continue
        cov = np.cov(seg.T)
        if cov.ndim == 0:
            cov = np.array([[cov]])
        wi = prev_w.copy()
        for _ in range(max_iter):
            sw = cov @ wi
            wi_new = 1.0 / sw
            wi_new = wi_new / wi_new.sum()
            if np.max(np.abs(wi_new - wi)) < tol:
                wi = wi_new
                break
            wi = wi_new
        prev_w = wi
        w.iloc[t] = wi
    return w.ffill().bfill()


def allocate(symbol_targets: dict, closes_1h: dict, method: str):
    grid = list(symbol_targets.values())[0].index
    N = len(SYMBOLS)
    if method == "equal":
        return {s: symbol_targets[s] / N for s in SYMBOLS}
    # 收益矩阵（全历史，对齐 grid）；ERC 用日频协方差（日收益=日内1h收益之和，协方差正确）
    ret = pd.DataFrame({s: closes_1h[s].reindex(grid).ffill().pct_change() for s in SYMBOLS})
    ret_d = ret.resample("D").sum()
    w_d = erc_weights(ret_d, ERC_WINDOW_D)                 # 日频 ERC 等风险贡献权重
    rp = w_d.reindex(grid).ffill().bfill()                 # 对齐 1h
    # 真实组合波动：用 ERC 权重算组合日收益，再滚动 std 年化（无需假设相关系数）
    port_ret_d = (ret_d * w_d).sum(axis=1)
    port_vol_d = port_ret_d.rolling(ERC_WINDOW_D).std() * np.sqrt(PPY)
    if FIXED_LEVERAGE is not None:
        # X 方案：直接钉死名义杠杆，不走逆波动率缩放（ERC 权重仍保证各币风险贡献相等）
        k = pd.Series(FIXED_LEVERAGE, index=grid, dtype=float)
    else:
        k = (TARGET_ANNUAL_VOL / port_vol_d).clip(upper=LEV_CAP * 2.0)
        k = k.reindex(grid).ffill().bfill()
    pos = {}
    for s in SYMBOLS:
        p = (k * rp[s] * symbol_targets[s]).reindex(grid).clip(-LEV_CAP, LEV_CAP).ffill().fillna(0.0)
        pos[s] = p
    return pos


def allocate_single(symbol_target: pd.Series, close_1h: pd.Series):
    grid = symbol_target.index
    if FIXED_LEVERAGE is not None:
        k = pd.Series(FIXED_LEVERAGE, index=grid, dtype=float)
    else:
        r = close_1h.pct_change()
        vol = (r.rolling(VOL_WINDOW).std() * np.sqrt(PPY)).replace([np.inf, np.nan], np.nan).ffill().bfill()
        k = (TARGET_ANNUAL_VOL / vol).clip(upper=LEV_CAP * 2.0)
    return (k * symbol_target).reindex(grid).clip(-LEV_CAP, LEV_CAP).ffill().fillna(0.0)


# ---------- 回测回放 ----------
def replay(positions: dict, closes: dict, fund_grid: dict = None, capital: float = None):
    if capital is None:
        capital = CAPITAL
    grid = list(positions.values())[0].index
    n = len(grid)
    nav = pd.Series(index=grid, dtype=float)
    nav.iloc[0] = capital
    fee_tot = slip_tot = fund_tot = 0.0
    prev_pos = {s: 0.0 for s in positions}
    for i in range(1, n):
        t = grid[i]
        port_ret = 0.0
        fee_frac = slip_frac = 0.0
        for s in positions:
            w = float(positions[s].iloc[i])
            pw = prev_pos[s]
            c = closes[s]
            r = c.iloc[i] / c.iloc[i - 1] - 1.0 if (i > 0 and t in c.index and grid[i - 1] in c.index) else 0.0
            port_ret += pw * r
            to = abs(w - pw)
            fee_frac += to * TAKER_FEE
            slip_frac += to * SLIPPAGE_BPS
            prev_pos[s] = w
        fund_cost = 0.0
        if fund_grid is not None:
            for s in positions:
                fund_cost += prev_pos[s] * float(fund_grid[s].iloc[i])   # 带符号：多付空收
        fee_tot += fee_frac * capital
        slip_tot += slip_frac * capital
        fund_tot += fund_cost * capital
        nav.iloc[i] = nav.iloc[i - 1] * (1.0 + port_ret - fee_frac - slip_frac - fund_cost)
    return nav, dict(fee=fee_tot, slippage=slip_tot, funding=fund_tot)


def stats_from_nav(nav: pd.Series):
    nav = nav.dropna()
    ret = nav.iloc[-1] / nav.iloc[0] - 1.0
    n = len(nav)
    annual = (nav.iloc[-1] / nav.iloc[0]) ** (PPY / n) - 1.0 if n > 1 else 0.0
    runmax = nav.cummax()
    max_dd = (nav / runmax - 1.0).min()
    daily = (1.0 + nav.pct_change().dropna()).resample("1D").prod() - 1.0
    daily = daily.dropna()
    sharpe = daily.mean() / daily.std() * np.sqrt(365) if daily.std() > 0 else 0.0
    return dict(total_return=ret, annual_return=annual, max_ddpercent=max_dd * 100, sharpe_ratio=sharpe)


# ---------- 市场级 regime（趋势/震荡）检测 ----------
def regime_signal(ret: pd.Series, grid: pd.DatetimeIndex, freq: str = "1D", win: int = 20,
                  H: float = 0.30, L: float = 0.15):
    """市场级 趋势/震荡 regime：基于「效率比」eff=|Σr|/Σ|r|（∈[0,1]，1=强趋势 0=纯震荡）。

    关键坑（已标定）：eff 在 1h 分辨率下系统性≈0.07（小时级噪声淹没趋势，降 H/换代理/加窗口都无效），
    必须用**日线分辨率**算——把 1h 收益按日求和得到日收益，再在 win 根日线(默认20d)滚动窗口估计 eff，
    趋势才在噪声之上显现（20d 日线 eff 中位≈0.20、90分位≈0.54，@H=0.30 给出≈33% 趋势市占比）。
    hysteresis(H 上穿=趋势市 +1, L 下穿=震荡市 -1, 之间维持)防频繁翻转→降换手；日线判定 ffill 回 1h grid。

    返回对齐 1h grid 的 +1(趋势市)/-1(震荡市) 序列。ret 用等权篮子或 BTC 的 1h 收益。"""
    daily_ret = ret.resample(freq).sum().dropna()          # 每日收益(1h 收益求和)
    rs = daily_ret.rolling(win).sum().abs()
    ra = daily_ret.abs().rolling(win).sum()
    eff = (rs / ra.replace(0, np.nan)).clip(0.0, 1.0)
    out_d = pd.Series(0.0, index=daily_ret.index)
    prev = 0.0
    for t in daily_ret.index:
        v = eff.get(t, np.nan)
        if pd.isna(v):
            out_d.loc[t] = prev
            continue
        if v > H:
            target = 1.0
        elif v < L:
            target = -1.0
        else:
            target = prev
        out_d.loc[t] = target
        prev = target
    out_d = out_d.ffill().fillna(0.0)
    return out_d.reindex(grid, method="ffill").fillna(0.0)


# ---------- 主流程 ----------
def main():
    print("加载 1h 数据（币安永续）...")
    closes_1h = {s: load_1h(s) for s in SYMBOLS}
    grid = pd.Index(sorted(set().union(*[set(c.index) for c in closes_1h.values()])))
    anchor = closes_1h["BTC"].reindex(grid).ffill()   # 跨资产锚（BTC）
    closes = {s: closes_1h[s].reindex(grid).ffill().bfill() for s in SYMBOLS}
    print(f"公共 1h 网格: {len(grid)} 根, {grid[0]} ~ {grid[-1]}")

    targets = {}
    for s in SYMBOLS:
        targets[s] = build_signals(closes_1h[s].reindex(grid).ffill(), grid, anchor)
        print(f"  {s}: 信号序列长度 {len(targets[s]['combined'])}")

    # 真实资金费对齐到公共网格（每币一个等长序列，无事件则为 0）
    fund_grid = {s: funding_on_grid(grid, load_funding(s)) for s in SYMBOLS}

    def run(target_map, symbols, method, fg, capital=None):
        if method == "single":
            s = symbols[0]
            pos = {s: allocate_single(target_map[s], closes_1h[s])}
        else:
            pos = allocate({s: target_map[s] for s in symbols}, closes_1h, method)
        nav, cost = replay(pos, closes, fg, capital=capital)
        stt = stats_from_nav(nav)
        return stt, cost, pos

    results = []
    # 1) 主：组合(趋势+价差MR) 风险平价
    tm = {s: targets[s]["combined"] for s in SYMBOLS}
    stt, cost, main_pos = run(tm, SYMBOLS, "rp", fund_grid, capital=PREVIEW_CAPITAL)
    results.append(dict(case="组合(趋势+价差MR)/风险平价", **stt,
                        fee=round(cost["fee"]/PREVIEW_CAPITAL*100,2),
                        slippage=round(cost["slippage"]/PREVIEW_CAPITAL*100,2),
                        funding=round(cost["funding"]/PREVIEW_CAPITAL*100,2)))
    # 2) 对照：组合 等权
    stt, cost, _ = run(tm, SYMBOLS, "equal", fund_grid, capital=PREVIEW_CAPITAL)
    results.append(dict(case="组合(趋势+价差MR)/等权", **stt,
                        fee=round(cost["fee"]/PREVIEW_CAPITAL*100,2),
                        slippage=round(cost["slippage"]/PREVIEW_CAPITAL*100,2),
                        funding=round(cost["funding"]/PREVIEW_CAPITAL*100,2)))
    # 3) 趋势-only 风险平价
    stt, cost, _ = run({s: targets[s]["trend"] for s in SYMBOLS}, SYMBOLS, "rp", fund_grid, capital=PREVIEW_CAPITAL)
    results.append(dict(case="趋势-only/风险平价", **stt,
                        fee=round(cost["fee"]/PREVIEW_CAPITAL*100,2),
                        slippage=round(cost["slippage"]/PREVIEW_CAPITAL*100,2),
                        funding=round(cost["funding"]/PREVIEW_CAPITAL*100,2)))
    # 4) 价差MR-only 风险平价
    stt, cost, _ = run({s: targets[s]["mr"] for s in SYMBOLS}, SYMBOLS, "rp", fund_grid, capital=PREVIEW_CAPITAL)
    results.append(dict(case="价差MR-only/风险平价", **stt,
                        fee=round(cost["fee"]/PREVIEW_CAPITAL*100,2),
                        slippage=round(cost["slippage"]/PREVIEW_CAPITAL*100,2),
                        funding=round(cost["funding"]/PREVIEW_CAPITAL*100,2)))
    # 5) 单币种（组合信号 + 波动率目标）
    for s in SYMBOLS:
        stt, cost, _ = run({s: targets[s]["combined"]}, [s], "single", fund_grid, capital=PREVIEW_CAPITAL)
        results.append(dict(case=f"单币种/{s}", **stt,
                            fee=round(cost["fee"]/PREVIEW_CAPITAL*100,2),
                            slippage=round(cost["slippage"]/PREVIEW_CAPITAL*100,2),
                            funding=round(cost["funding"]/PREVIEW_CAPITAL*100,2)))

    df = pd.DataFrame(results)
    df = df[["case", "total_return", "annual_return", "max_ddpercent", "sharpe_ratio", "fee", "slippage", "funding"]]
    df["total_return"] = (df["total_return"] * 100).round(2)
    df["annual_return"] = (df["annual_return"] * 100).round(2)
    df["sharpe_ratio"] = df["sharpe_ratio"].round(2)
    print("\n==== 永续回测结果（3 年，5 主流币，严格成本含手续费+滑点+资金费）====")
    print(df.to_string(index=False))
    df.to_csv("perp_results.csv", index=False)
    print("\n已导出 perp_results.csv")

    # ---- 单币名义预览（按 PREVIEW_CAPITAL 规模，展示实盘下单时的真实仓位大小）----
    if PREVIEW_CAPITAL and main_pos:
        print(f"\n==== 单币名义金额预览（子资金 {PREVIEW_CAPITAL:g} USDT，取最新时点仓位）====")
        last_t = main_pos["BTC"].index[-1]
        prev_w = {s: 0.0 for s in SYMBOLS}
        # 找最近一次有非零仓位变化的时点作为"当前持仓"
        for i in range(len(main_pos["BTC"].index) - 1, 0, -1):
            t = main_pos["BTC"].index[i]
            if any(abs(main_pos[s].iloc[i]) > 1e-6 for s in SYMBOLS):
                last_t = t
                break
        total_notional = 0.0
        for s in SYMBOLS:
            w = float(main_pos[s].reindex([last_t]).ffill().fillna(0.0).iloc[0])
            px = float(closes[s].reindex([last_t]).ffill().fillna(1.0).iloc[0])
            notional = abs(w) * PREVIEW_CAPITAL          # w 为权益占比（杠杆已含在 k 里）
            total_notional += notional
            print(f"  {s:5s} 权重={w:+.3f}  现价≈{px:.4g}  名义≈{notional:.1f} USDT")
        print(f"  合计名义≈{total_notional:.1f} USDT（杠杆倍数≈{total_notional/PREVIEW_CAPITAL:.2f}x）")


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--capital", type=float, default=None,
                    help="回测净值起点 + 单币名义预览用的子资金线（USDT）。默认用 perp_config.SUB_CAPITAL")
    args = ap.parse_args()
    if args.capital is not None:
        PREVIEW_CAPITAL = args.capital
    main()
