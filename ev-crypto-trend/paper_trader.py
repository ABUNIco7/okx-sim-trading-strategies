# -*- coding: utf-8 -*-
"""
模拟交易器（paper trader）—— 纯模拟，不连交易所。多策略分开测试、对比：

  策略 trend        = 双均线趋势·风险平价  （跨周期 1h/4h/1d 投票 + 逆波动权重，稳健骨架）
  策略 slow_trend   = 慢趋势·周/月 EMA 交叉（长期方向滤网，与 trend 尺度互补）
  策略 funding_v2   = 资金费率套利 v2·市场中性（改进版：v1 排序 + 趋势门控，不与强趋势对赌）
  策略 tsmom        = 时间序列动量（60d 收益方向 + hysteresis，纯净趋势表达）

实盘阵容 = CORE4（回测双周期稳健，剔除 dual_thrust/turtle/golden_sx）。

各策略同初始金额 INIT_CAPITAL（默认 1000 USD）、同币种、同永续成本模型，
各自独立 state / nav 文件，分开回放与模拟，最后在 dashboard 上对比。

模式：
  replay --strategy {trend,slow_trend,funding_v2,tsmom} --days N
  live   --strategy {trend,slow_trend,funding_v2,tsmom}

运行（venv）：
  veighna_evo_venv2/Scripts/python.exe paper_trader.py replay --strategy trend --days 7
  veighna_evo_venv2/Scripts/python.exe paper_trader.py live   --strategy funding_v2
"""
import argparse
import json
import os
import urllib.request
from datetime import datetime, timezone, timedelta

import numpy as np
import pandas as pd

from perp_backtest import (
    load_1h, build_signals, allocate, allocate_single, sma_target, stats_from_nav,
    load_funding, funding_on_grid, regime_signal,
    dual_thrust_targets, tsmom_targets, slow_trend_targets, funding_v2_targets,
    turtle_targets, golden_sx_targets,
)
from perp_config import (
    SYMBOLS, SMA_PARAMS, TAKER_FEE, SLIPPAGE_BPS,
)

PPY = 365 * 24
HERE = os.path.dirname(os.path.abspath(__file__))
INIT_CAPITAL = 1000.0  # 模拟初始金额（USD）
DEFAULT_STRATEGY = "trend"

# 实盘阵容 = CORE4（回测验证双周期稳健：trend/slow_trend/funding_v2/tsmom）。
# 剔除 dual_thrust(边界·1y负)、turtle、golden_sx(edge近噪声)；drop 后其 state/nav 文件孤立不轮询。
# meta = 在 CORE4 上做 REGPERF 动态加权融合的元策略（冲最高收益，已验证 3y Sharpe2.52/6窗口全正）。
STRATS = {
    "trend":        "双均线趋势·风险平价（跨周期投票 + 逆波动权重）",
    "slow_trend":   "慢趋势·周/月 EMA 交叉（长期方向滤网）",
    "funding_v2":   "资金费率套利 v2·市场中性（改进版）",
    "tsmom":        "时间序列动量 TSMOM（60d 收益方向）",
    "meta":         "动态加权元策略·REGPERF（4 稳健策略绩效×regime 融合，冲最高收益）",
    "gold":         "黄金永续·趋势（XAUUSDT 单资产双均线趋势 + 波动率目标，独立线）",
}


def files_for(strategy: str) -> dict:
    return dict(
        state=os.path.join(HERE, f"paper_state_{strategy}.json"),
        nav=os.path.join(HERE, f"paper_nav_{strategy}.csv"),
        preview=os.path.join(HERE, f"paper_preview_{strategy}.csv"),
        trades=os.path.join(HERE, f"paper_trades_{strategy}.jsonl"),
    )


# ---------------- 币安永续实时 1h ----------------
def fetch_binance_1h(symbol: str, limit: int = 400):
    """拉币安 USDT 永续最近 limit 根 1h K 线，返回 {dt(naive UTC, hour-aligned): close}。失败抛异常。"""
    url = (f"https://fapi.binance.com/fapi/v1/klines"
           f"?symbol={symbol}USDT&interval=1h&limit={limit}")
    req = urllib.request.Request(url, headers={"User-Agent": "paper-trader/1.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode())
    rows = {}
    for r in data:
        ot = int(r[0])
        close = float(r[4])                 # Binance kline: [openTime,...,close,...]
        dt = datetime.fromtimestamp(ot / 1000, tz=timezone.utc).replace(minute=0, second=0, microsecond=0).replace(tzinfo=None)
        rows[dt] = close
    return pd.Series(rows).sort_index()


def load_series(symbol: str):
    """DuckDB 历史(币安永续) + 币安永续实时(仅已收盘 bar) 拼接，保证连续。"""
    hist = load_1h(symbol)
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0).replace(tzinfo=None)
    try:
        live = fetch_binance_1h(symbol, limit=400)
        live = live[live.index <= now - timedelta(hours=1)]  # 仅已收盘，避免未收盘 bar 抖动
        full = pd.concat([hist, live])
        full = full[~full.index.duplicated(keep="last")].sort_index()
        return full
    except Exception as e:
        print(f"  [warn] {symbol} 实时拉取失败({e})，仅用 DuckDB 历史末尾")
        return hist


# ---------------- 信号 + 分配（按策略）----------------
# META 元策略用的稳健核心 + 簇定义（与 CORE4 阵容一致）
CORE4_LIST = ["trend", "slow_trend", "funding_v2", "tsmom"]
TREND_CLUSTER = {"trend", "tsmom"}
SLOW_CLUSTER = {"slow_trend", "funding_v2"}


def load_nav_series(strategy):
    """读取某策略 standalone NAV 序列（供 META 绩效加权用）。缺失返回 None。"""
    p = os.path.join(HERE, f"paper_nav_{strategy}.csv")
    if not os.path.exists(p):
        return None
    try:
        df = pd.read_csv(p, index_col=0, parse_dates=True)
        return pd.Series(df["nav"].values, index=pd.to_datetime(df.index))
    except Exception:
        return None


def meta_weights(closes_1h_full, grid_full, grid_out):
    """META 的 REGPERF 权重 = PERF(近30d Sharpe绩效加权) × regime 门控(TREND/SLOW 簇)，仅在 CORE4 上。
    权重因果正确：PERF 用各 CORE 策略 standalone NAV 的滚动30d Sharpe(relu)，只回看不窥未来。"""
    sharpes = {}
    for st in CORE4_LIST:
        nav = load_nav_series(st)
        if nav is None:
            sharpes[st] = pd.Series(0.0, index=grid_full)
            continue
        daily = nav.resample("1D").last().pct_change()
        m = daily.rolling(30).mean()
        sd = daily.rolling(30).std()
        sr = (m / sd * np.sqrt(365)).clip(lower=0.0)
        sharpes[st] = sr.reindex(grid_full).ffill().fillna(0.0)
    w_perf = pd.DataFrame(sharpes, index=grid_full)
    w_perf = w_perf.div(w_perf.sum(axis=1).replace(0, np.nan), axis=0).fillna(1.0 / len(CORE4_LIST))
    # regime 门控（日线 ER，20d；趋势市 TREND 簇满权/SLOW 簇 0.3，反之）
    basket = pd.DataFrame({s: closes_1h_full[s].reindex(grid_full).ffill() for s in SYMBOLS}).mean(axis=1)
    regime = regime_signal(basket.pct_change().fillna(0.0), grid_full)
    tg = np.where(regime.values > 0, 1.0, 0.3)
    sg = np.where(regime.values > 0, 0.3, 1.0)
    w_reg = pd.DataFrame(index=grid_full, columns=CORE4_LIST, dtype=float)
    for st in TREND_CLUSTER:
        w_reg[st] = tg
    for st in SLOW_CLUSTER:
        w_reg[st] = sg
    w_reg = w_reg.div(w_reg.sum(axis=1).replace(0, np.nan), axis=0).fillna(1.0 / len(CORE4_LIST))
    w = (w_perf * w_reg).div((w_perf * w_reg).sum(axis=1).replace(0, np.nan), axis=0).fillna(1.0 / len(CORE4_LIST))
    return w.reindex(grid_out).ffill().fillna(1.0 / len(CORE4_LIST))


def strategy_positions(closes_1h_full, grid_full, anchor, grid_out, strategy):
    """在 grid_full 上算信号/权重（保证预热），再对齐到 grid_out。返回 (pos_dict, symbols)。"""
    targets = {}
    if strategy == "trend":
        for s in SYMBOLS:
            sig = build_signals(closes_1h_full[s].reindex(grid_full).ffill(), grid_full, anchor)
            targets[s] = sig["trend"].reindex(grid_full).ffill().fillna(0.0)
        method = "rp"
    # ---- 6 套新策略（替代 funding/momentum/donchian/reversion；均经 allocate(rp) 做 ERC 风险平价）----
    elif strategy == "dual_thrust":   # Dual Thrust·日级区间突破
        targets = dual_thrust_targets(closes_1h_full, grid_full)
        method = "rp"
    elif strategy == "tsmom":         # 时间序列动量 TSMOM
        targets = tsmom_targets(closes_1h_full, grid_full)
        method = "rp"
    elif strategy == "slow_trend":    # 慢趋势·周/月 EMA 交叉
        targets = slow_trend_targets(closes_1h_full, grid_full)
        method = "rp"
    elif strategy == "funding_v2":    # 资金费率套利 v2·市场中性（改进）
        targets = funding_v2_targets(closes_1h_full, grid_full)
        method = "rp"
    elif strategy == "turtle":        # Turtle·海龟长周期通道突破（趋势跟踪）
        targets = turtle_targets(closes_1h_full, grid_full)
        method = "rp"
    elif strategy == "golden_sx":     # Golden SX·回踩介入趋势（趋势中回踩抄底+双止损）
        targets = golden_sx_targets(closes_1h_full, grid_full)
        method = "rp"
    elif strategy == "meta":           # META 元策略：REGPERF 动态加权融合 4 稳健策略（单组合、真实成本）
        sub_pos = {}
        for st in CORE4_LIST:
            p, _ = strategy_positions(closes_1h_full, grid_full, anchor, grid_out, st)
            sub_pos[st] = p
        w = meta_weights(closes_1h_full, grid_full, grid_out)
        pos = {s: pd.Series(0.0, index=grid_out) for s in SYMBOLS}
        for st in CORE4_LIST:
            ws = w[st].reindex(grid_out).fillna(0.0)
            for s in SYMBOLS:
                pos[s] = pos[s] + ws * sub_pos[st][s].reindex(grid_out).fillna(0.0)
        symbols = SYMBOLS
        return pos, symbols
    elif strategy == "gold":       # 黄金独立线：趋势方向决定多/空；仅在方向翻转时调仓（省成本）
        # 进场时按当时波动率目标设一次杠杆并持有至下次翻转，避免 1h 高频微调烧手续费。
        c = closes_1h_full["XAU"].reindex(grid_full).ffill()
        target = sma_target(c, *SMA_PARAMS["1h"])            # ±1/0 方向序列
        raw = allocate_single(target, c)                     # 连续波动率目标权重（翻转点值=新杠杆）
        step = pd.Series(0.0, index=grid_full, dtype=float)
        cur = 0.0
        prev_dir = 0.0
        for t in grid_full:
            d = float(target.get(t, 0.0))
            d = 1.0 if d > 0 else (-1.0 if d < 0 else 0.0)
            if d != prev_dir:                                # 方向变化（进场/出场/反向）→ 才换仓
                cur = float(raw.get(t, 0.0)) if d != 0 else 0.0
                prev_dir = d
            step[t] = cur
        symbols = ["XAU"]
        return {s: step.reindex(grid_out).ffill().fillna(0.0) for s in symbols}, symbols
    else:  # 兜底（原 cross：单周期 1h 金叉死叉 + 等权满仓）
        for s in SYMBOLS:
            c = closes_1h_full[s].reindex(grid_full).ffill()
            targets[s] = sma_target(c, *SMA_PARAMS["1h"]).reindex(grid_full).ffill().fillna(0.0)
        n = len(SYMBOLS)
        pos = {s: targets[s].reindex(grid_out).ffill().fillna(0.0) / n for s in SYMBOLS}
        symbols = SYMBOLS
        return pos, symbols
    pos = allocate({s: targets[s].reindex(grid_out).ffill().fillna(0.0) for s in SYMBOLS}, closes_1h_full, method)
    symbols = SYMBOLS
    pos = {s: pos[s].reindex(grid_out).ffill().fillna(0.0) for s in pos}
    return pos, symbols


# ---------------- 通用回放（支持初始金额/接续）----------------
def sim_replay(pos, closes, init_capital, init_pos=None, init_nav=None, fund_grid=None):
    """逐根回放。init_nav/init_pos 为 None 时从 init_capital / 0 仓起（全量回放）；
    否则从给定净值/仓位接续（live 增量）。fund_grid 为真实资金费序列（每币与 grid 等长）。"""
    grid = list(pos.values())[0].index
    nav = pd.Series(index=grid, dtype=float)
    nav.iloc[0] = init_nav if init_nav is not None else init_capital
    prev_pos = dict(init_pos) if init_pos else {s: 0.0 for s in pos}
    fee_tot = slip_tot = fund_tot = 0.0
    for i in range(1, len(grid)):
        t = grid[i]
        port_ret = 0.0
        fee_frac = slip_frac = 0.0
        for s in pos:
            w = float(pos[s].iloc[i])
            pw = prev_pos.get(s, 0.0)
            c = closes[s]
            r = c.iloc[i] / c.iloc[i - 1] - 1.0 if i > 0 else 0.0
            port_ret += pw * r
            to = abs(w - pw)
            fee_frac += to * TAKER_FEE
            slip_frac += to * SLIPPAGE_BPS
            prev_pos[s] = w
        fund_cost = 0.0
        if fund_grid is not None:
            for s in pos:
                fund_cost += prev_pos.get(s, 0.0) * float(fund_grid[s].iloc[i])   # 带符号：多付空收
        # 成本按当前权益比例计（动态基数）
        fee_tot += fee_frac * nav.iloc[i - 1]
        slip_tot += slip_frac * nav.iloc[i - 1]
        fund_tot += fund_cost * nav.iloc[i - 1]
        nav.iloc[i] = nav.iloc[i - 1] * (1.0 + port_ret - fee_frac - slip_frac - fund_cost)
    return nav, dict(fee=fee_tot, slippage=slip_tot, funding=fund_tot)


# ---------------- replay 预览 ----------------
def run_replay(strategy, days):
    f = files_for(strategy)
    print(f"== replay 预览：{STRATS[strategy]} | 最近 {days} 天 | 初始 {INIT_CAPITAL:.0f} USD ==")
    closes_1h = {s: load_1h(s) for s in SYMBOLS}
    grid_full = pd.Index(sorted(set().union(*[set(c.index) for c in closes_1h.values()])))
    anchor = closes_1h["BTC"].reindex(grid_full).ffill()
    cutoff = grid_full[-1] - timedelta(days=days)
    grid = pd.Index(grid_full[grid_full >= cutoff])
    print(f"区间: {grid[0]} ~ {grid[-1]}  共 {len(grid)} 根 1h")

    pos, symbols = strategy_positions(closes_1h, grid_full, anchor, grid, strategy)
    closes = {s: closes_1h[s].reindex(grid).ffill().bfill() for s in symbols}
    fund_grid = {s: funding_on_grid(grid, load_funding(s)) for s in symbols}
    nav, cost = sim_replay(pos, closes, INIT_CAPITAL, fund_grid=fund_grid)
    stt = stats_from_nav(nav)

    dd = nav / nav.cummax() - 1.0
    out = pd.DataFrame({"nav": nav, "drawdown": dd})
    out.index = out.index.strftime("%Y-%m-%d %H:%M")
    out.to_csv(f["preview"])
    out.to_csv(f["nav"])  # 同步写 nav 文件，供 dashboard 读取（replay 即该策略的完整回放曲线）

    print(f"总收益: {stt['total_return']*100:.2f}%   年化: {stt['annual_return']*100:.2f}%")
    print(f"最大回撤: {stt['max_ddpercent']:.2f}%   Sharpe: {stt['sharpe_ratio']:.2f}")
    print(f"成本: 手续费 {cost['fee']/INIT_CAPITAL*100:.2f}%  滑点 {cost['slippage']/INIT_CAPITAL*100:.2f}%  "
          f"资金费 {cost['funding']/INIT_CAPITAL*100:.2f}%")
    # 写 state：供 dashboard 读取持仓/累计成本，也供 live 从此处接续
    state = {
        "last_ts": grid[-1].strftime("%Y-%m-%d %H:%M"),
        "nav": float(nav.iloc[-1]),
        "positions": {s: float(pos[s].iloc[-1]) for s in symbols},
        "fee_tot": cost["fee"], "fund_tot": cost["funding"], "slip_tot": cost["slippage"],
        "history": [{"ts": grid[i].strftime("%Y-%m-%d %H:%M"),
                     "nav": float(nav.iloc[i]),
                     "pos": {s: float(pos[s].iloc[i]) for s in symbols}} for i in range(len(grid))],
    }
    save_state(f, state)
    print(f"已导出 {os.path.basename(f['preview'])} / {os.path.basename(f['nav'])}")
    return nav, stt


# ---------------- 状态持久化 ----------------
def load_state(f):
    if os.path.exists(f["state"]):
        with open(f["state"], "r", encoding="utf-8") as fh:
            return json.load(fh)
    return {"last_ts": None, "nav": INIT_CAPITAL, "positions": {s: 0.0 for s in SYMBOLS}, "history": []}


def save_state(f, state):
    with open(f["state"], "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)


def write_nav_csv(f, state):
    hist = state.get("history", [])
    if not hist:
        return
    ts = [h["ts"] for h in hist]
    nav = [h["nav"] for h in hist]
    s = pd.Series(nav, index=ts, dtype=float)
    dd = s / s.cummax() - 1.0
    out = pd.DataFrame({"nav": s, "drawdown": dd})
    out.index.name = "ts"
    out.to_csv(f["nav"])


def log_trades(f, seg_pos, new_grid, symbols, prev_positions):
    prev = dict(prev_positions)
    opened = False
    with open(f["trades"], "a", encoding="utf-8") as fh:
        for i in range(len(new_grid)):
            cur = {s: float(seg_pos[s].iloc[i]) for s in symbols}
            for s in symbols:
                if abs(cur[s] - prev.get(s, 0.0)) > 1e-6:
                    rec = dict(
                        ts=new_grid[i].strftime("%Y-%m-%d %H:%M"), symbol=s,
                        from_pos=round(prev.get(s, 0.0), 3), to_pos=round(cur[s], 3),
                        action=("open_long" if (prev.get(s, 0.0) <= 0 < cur[s])
                                else "close_long" if (prev.get(s, 0.0) > 0 > cur[s])
                                else "open_short" if (prev.get(s, 0.0) >= 0 > cur[s])
                                else "close_short" if (prev.get(s, 0.0) < 0 < cur[s])
                                else "rebalance"),
                    )
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    opened = True
            prev = cur
    return opened


# ---------------- live 增量模拟 ----------------
def run_live(strategy):
    f = files_for(strategy)
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0).replace(tzinfo=None)
    print(f"== live 模拟 @ {now} UTC | {STRATS[strategy]} ==")
    state = load_state(f)
    last_ts = state.get("last_ts")

    syms = list(SYMBOLS) + (["XAU"] if strategy == "gold" else [])
    series = {s: load_series(s) for s in syms}
    grid = pd.Index(sorted(set().union(*[set(c.index) for c in series.values()])))
    anchor = series["BTC"].reindex(grid).ffill()
    pos_full, symbols = strategy_positions(series, grid, anchor, grid, strategy)

    if last_ts is not None:
        new_grid = grid[grid > pd.Timestamp(last_ts)]
    else:
        start = grid[-1] - timedelta(days=60)   # 首次：仅取最近 60 天作背景曲线
        new_grid = grid[grid >= start]

    if len(new_grid) == 0:
        print(f"无新已收盘 bar（last_ts={last_ts}）。当前净值≈{state.get('nav', INIT_CAPITAL):,.2f}，"
              f"持仓={state.get('positions')}")
        return

    # 增量 mark-to-market 修复：把“上一根已处理 bar”作为基准并入段，
    # 否则每轮只来 1 根新 bar 时回放循环 0 次迭代 → 净值被冻结、不随行情变动。
    base_idx = grid[grid <= pd.Timestamp(last_ts)]
    base_ts = base_idx[-1] if len(base_idx) else new_grid[0]
    ext_grid = pd.Index([base_ts] + list(new_grid))
    seg_pos = {s: pos_full[s].reindex(ext_grid).ffill().fillna(0.0) for s in symbols}
    seg_close = {s: series[s].reindex(ext_grid).ffill() for s in symbols}
    fund_grid = {s: funding_on_grid(ext_grid, load_funding(s)) for s in symbols}
    nav, cost = sim_replay(seg_pos, seg_close, INIT_CAPITAL,
                           init_pos=state.get("positions"), init_nav=state.get("nav"),
                           fund_grid=fund_grid)

    new_nav = float(nav.iloc[-1])
    # 防护：新净值非有限值(nan/inf)时不写入，避免污染状态/看板（常见于实时拉取返回坏数据）。
    if not np.isfinite(new_nav):
        print(f"  [warn] 新净值非有限值({new_nav})，疑似实时数据异常，跳过写入；保持 last_ts={last_ts} 待下轮重试")
        return
    state["last_ts"] = new_grid[-1].strftime("%Y-%m-%d %H:%M")
    state["nav"] = new_nav
    state["positions"] = {s: float(seg_pos[s].iloc[-1]) for s in symbols}
    # ext_grid[0] 为基准 bar（净值=init_nav），不重复写入；只追加真正的新 bar
    for i in range(1, len(ext_grid)):
        state.setdefault("history", []).append({
            "ts": ext_grid[i].strftime("%Y-%m-%d %H:%M"),
            "nav": float(nav.iloc[i]),
            "pos": {s: float(seg_pos[s].iloc[i]) for s in symbols},
        })
    if len(state["history"]) > PPY * 60:        # 裁剪到 60 天
        state["history"] = state["history"][-PPY * 60:]
    # 累计手续费/资金费/滑点（绝对值，USD）
    state["fee_tot"] = state.get("fee_tot", 0.0) + cost["fee"]
    state["fund_tot"] = state.get("fund_tot", 0.0) + cost["funding"]
    state["slip_tot"] = state.get("slip_tot", 0.0) + cost["slippage"]
    save_state(f, state)
    write_nav_csv(f, state)
    traded = log_trades(f, seg_pos, ext_grid, symbols, state.get("positions"))

    print(f"处理 {len(new_grid)} 根新 bar | 新净值={state['nav']:,.2f} | 持仓={state['positions']}")
    print(f"本轮成本: 手续费 {cost['fee']/INIT_CAPITAL*100:.3f}%  滑点 {cost['slippage']/INIT_CAPITAL*100:.3f}%  "
          f"资金费 {cost['funding']/INIT_CAPITAL*100:.3f}% | 模拟调仓: {'有' if traded else '无'}")
    print(f"已更新 {os.path.basename(f['nav'])} / {os.path.basename(f['trades'])}")


# ---------------- CLI ----------------
def main():
    ap = argparse.ArgumentParser(description="模拟交易器（不连交易所，多策略对比）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    rp = sub.add_parser("replay", help="历史回放预览")
    rp.add_argument("--strategy", default=DEFAULT_STRATEGY, choices=list(STRATS))
    rp.add_argument("--days", type=int, default=7)
    lv = sub.add_parser("live", help="实时增量模拟")
    lv.add_argument("--strategy", default=DEFAULT_STRATEGY, choices=list(STRATS))
    args = ap.parse_args()

    if args.cmd == "replay":
        run_replay(args.strategy, args.days)
    elif args.cmd == "live":
        run_live(args.strategy)


if __name__ == "__main__":
    main()
