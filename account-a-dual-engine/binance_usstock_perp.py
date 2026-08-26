#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Binance US-Stock Perpetuals — Key-Free Trading Model
=====================================================
No API key, no LLM. Pure rule-based momentum/mean-reversion/breakout
"agents" trading Binance US-stock perpetuals (AAPLBUSDT / TSLABUSDT / NVDABUSDT).

- Fetches hourly klines from Binance public REST (key-free).
- Runs 3 key-free strategy "agents":
    1) EMA-Momentum   : long when EMA(12) > EMA(26)
    2) RSI-MeanRev    : long when RSI(14) < 40, flat when RSI > 70, carry between
    3) Channel-Breakout: long when close > max(close[-20:])
- Backtests each on a common evaluation window (equal candles for fair compare).
- Fetches live 24h ticker for the "now" panel.
- Writes binance_results.json for the visual panel.

Run:  python binance_usstock_perp.py
"""
import json
import re
import urllib.request
from pathlib import Path
import datetime as dt

SYMBOLS = ["AAPLBUSDT", "TSLABUSDT", "NVDABUSDT"]
BASE = "https://api.binance.com"
INIT_CAPITAL = 10000.0          # paper capital per symbol
EMA_FAST, EMA_SLOW = 12, 26
RSI_PERIOD, RSI_LO, RSI_HI = 14, 40, 70
BREAKOUT_WINDOW = 20
KLINE_LIMIT = 1000


def fetch_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def get_klines(symbol, interval="1h", limit=KLINE_LIMIT):
    raw = fetch_json(f"{BASE}/api/v3/klines?symbol={symbol}&interval={interval}&limit={limit}")
    out = []
    for k in raw:
        out.append({
            "t": int(k[0]),
            "o": float(k[1]), "h": float(k[2]), "l": float(k[3]), "c": float(k[4]),
            "v": float(k[5]),
        })
    return out


def get_ticker(symbols):
    q = "%5B" + "%2C".join(f'%22{s}%22' for s in symbols) + "%5D"
    raw = fetch_json(f"{BASE}/api/v3/ticker/24hr?symbols={q}")
    return {d["symbol"]: d for d in raw}


# ---------- indicators ----------
def ema(values, period):
    if len(values) < period:
        return [None] * len(values)
    k = 2.0 / (period + 1)
    e = [None] * (period - 1)
    e.append(sum(values[:period]) / period)
    for v in values[period:]:
        e.append(v * k + e[-1] * (1 - k))
    return e


def rsi(values, period=RSI_PERIOD):
    out = [None] * len(values)
    gains = []; losses = []
    for i in range(1, len(values)):
        ch = values[i] - values[i - 1]
        gains.append(max(ch, 0.0)); losses.append(max(-ch, 0.0))
        if i >= period:
            if i == period:
                ag = sum(gains[:period]) / period
                al = sum(losses[:period]) / period
            else:
                ag = (ag * (period - 1) + gains[i - 1]) / period
                al = (al * (period - 1) + losses[i - 1]) / period
            out[i] = 100.0 if al == 0 else 100.0 - (100.0 / (1.0 + ag / al))
    return out


# ---------- strategy signal generators (stateful via closure) ----------
def make_ema_signals(closes):
    ef = ema(closes, EMA_FAST)
    es = ema(closes, EMA_SLOW)
    sig = [0] * len(closes)
    for i in range(len(closes)):
        if ef[i] is not None and es[i] is not None:
            sig[i] = 1 if ef[i] > es[i] else 0
    return sig


def make_rsi_signals(closes):
    r = rsi(closes)
    sig = [0] * len(closes)
    prev = 0
    for i in range(len(closes)):
        if r[i] is None:
            sig[i] = prev
        elif r[i] < RSI_LO:
            sig[i] = 1; prev = 1
        elif r[i] > RSI_HI:
            sig[i] = 0; prev = 0
        else:
            sig[i] = prev
    return sig


def make_breakout_signals(closes):
    sig = [0] * len(closes)
    for i in range(len(closes)):
        if i >= BREAKOUT_WINDOW:
            win = closes[i - BREAKOUT_WINDOW:i]
            sig[i] = 1 if closes[i] > max(win) else 0
    return sig


STRATEGIES = {
    "EMA-Momentum": make_ema_signals,
    "RSI-MeanRev": make_rsi_signals,
    "Channel-Breakout": make_breakout_signals,
}


def backtest(closes, signals):
    """Long/flat, full-equity allocation, no leverage. equity[0]=INIT_CAPITAL."""
    n = len(closes)
    equity = [INIT_CAPITAL] * n
    pos = [0] * n
    peak = INIT_CAPITAL
    max_dd = 0.0
    trades = []          # list of (entry_idx, exit_idx)
    in_trade = False
    entry_i = 0
    entry_eq = INIT_CAPITAL
    for i in range(1, n):
        ret = closes[i] / closes[i - 1] - 1.0
        exposure = signals[i - 1]      # decision made at previous close
        equity[i] = equity[i - 1] * (1.0 + exposure * ret)
        pos[i] = signals[i]
        peak = max(peak, equity[i])
        max_dd = max(max_dd, (peak - equity[i]) / peak)
        # trade boundary tracking
        if pos[i] == 1 and not in_trade:
            in_trade = True; entry_i = i; entry_eq = equity[i]
        elif pos[i] == 0 and in_trade:
            in_trade = False
            trades.append((entry_i, i, equity[i] / entry_eq - 1.0))
    if in_trade:
        trades.append((entry_i, n - 1, equity[-1] / entry_eq - 1.0))
    wins = sum(1 for t in trades if t[2] > 0)
    win_rate = (wins / len(trades) * 100.0) if trades else 0.0
    # simple hourly vol + annualised-ish sharpe proxy
    rets = [closes[i] / closes[i - 1] - 1.0 for i in range(1, n)]
    mean_r = sum(rets) / len(rets) if rets else 0.0
    var_r = sum((x - mean_r) ** 2 for x in rets) / len(rets) if rets else 0.0
    std_r = var_r ** 0.5
    sharpe = (mean_r / std_r * (24 * 365) ** 0.5) if std_r > 0 else 0.0
    final = equity[-1]
    total_ret = final / INIT_CAPITAL - 1.0
    return {
        "equity": [round(x, 2) for x in equity],
        "positions": pos,
        "final_equity": round(final, 2),
        "total_return_pct": round(total_ret * 100, 2),
        "max_drawdown_pct": round(max_dd * 100, 2),
        "n_trades": len(trades),
        "win_rate_pct": round(win_rate, 1),
        "sharpe_proxy": round(sharpe, 2),
    }


def inject_panel_html(data):
    """Bake the fresh JSON into binance_panel/index.html so the panel is self-contained."""
    panel = Path("binance_panel/index.html")
    if not panel.exists():
        return
    html = panel.read_text(encoding="utf-8")
    payload = json.dumps(data, ensure_ascii=False)
    # Replace the embedded-data line (const DATA={...};) and keep load() intact.
    html, n = re.subn(
        r"const DATA=.*?;\nconst fmt=",
        f"const DATA={payload};\nconst fmt=",
        html,
        count=1,
        flags=re.DOTALL,
    )
    if n:
        panel.write_text(html, encoding="utf-8")
        print("Injected fresh data into binance_panel/index.html")


def main():
    print("Fetching Binance US-stock perp data (key-free)...")
    klines = {s: get_klines(s) for s in SYMBOLS}
    ticker = get_ticker(SYMBOLS)

    # common evaluation window: align to latest start among symbols
    starts = {s: klines[s][0]["t"] for s in SYMBOLS}
    common_start = max(starts.values())
    closes = {}
    times = {}
    for s in SYMBOLS:
        idx = next(i for i, k in enumerate(klines[s]) if k["t"] >= common_start)
        sub = klines[s][idx:]
        closes[s] = [k["c"] for k in sub]
        times[s] = [k["t"] for k in sub]
    n_common = len(next(iter(closes.values())))
    print(f"Common window: {n_common} hourly candles, "
          f"from {dt.datetime.fromtimestamp(common_start/1000, dt.timezone.utc)} UTC")

    # --- per-symbol backtest under each strategy ---
    # primary "model" for the symbol leaderboard = EMA-Momentum
    symbol_results = {}
    for s in SYMBOLS:
        c = closes[s]
        bt = backtest(c, make_ema_signals(c))
        tk = ticker[s]
        symbol_results[s] = {
            "name": s,
            "underlying": s.replace("BUSDT", ""),
            "equity": bt["equity"],
            "times": times[s],
            "final_equity": bt["final_equity"],
            "total_return_pct": bt["total_return_pct"],
            "max_drawdown_pct": bt["max_drawdown_pct"],
            "n_trades": bt["n_trades"],
            "win_rate_pct": bt["win_rate_pct"],
            "sharpe_proxy": bt["sharpe_proxy"],
            "live": {
                "price": float(tk["lastPrice"]),
                "chg24h_pct": float(tk["priceChangePercent"]),
                "high": float(tk["highPrice"]),
                "low": float(tk["lowPrice"]),
                "vol": float(tk["quoteVolume"]),
            },
        }

    # --- strategy "agents" compete on an equal-weight portfolio of the 3 symbols ---
    strat_results = {}
    for strat_name, fn in STRATEGIES.items():
        # build portfolio equity: average of per-symbol equity curves (each starts at INIT_CAPITAL)
        port = [INIT_CAPITAL] * n_common
        per_sym = {}
        for s in SYMBOLS:
            c = closes[s]
            sig = fn(c)
            bt = backtest(c, sig)
            per_sym[s] = bt["total_return_pct"]
            for i in range(n_common):
                port[i] += (bt["equity"][i] - INIT_CAPITAL) / len(SYMBOLS)
        final = port[-1]
        total_ret = final / INIT_CAPITAL - 1.0
        peak = max(port); dd = max((peak - x) / peak for x in port) * 100
        strat_results[strat_name] = {
            "name": strat_name,
            "equity": [round(x, 2) for x in port],
            "final_equity": round(final, 2),
            "total_return_pct": round(total_ret * 100, 2),
            "max_drawdown_pct": round(dd, 2),
            "per_symbol_return_pct": {s: per_sym[s] for s in SYMBOLS},
        }

    out = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "exchange": "Binance",
        "market": "US-Stock Perpetuals (BUSDT)",
        "interval": "1h",
        "initial_capital": INIT_CAPITAL,
        "common_window": {
            "start_ms": common_start,
            "start_utc": dt.datetime.fromtimestamp(common_start / 1000, dt.timezone.utc).isoformat(),
            "n_candles": n_common,
        },
        "strategy_params": {
            "EMA-Momentum": f"long when EMA({EMA_FAST}) > EMA({EMA_SLOW})",
            "RSI-MeanRev": f"long RSI({RSI_PERIOD})<{RSI_LO}, flat >{RSI_HI}, carry between",
            "Channel-Breakout": f"long when close > max(close[-{BREAKOUT_WINDOW}:])",
        },
        "symbols": symbol_results,
        "strategies": strat_results,
    }
    with open("binance_results.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print("Wrote binance_results.json")
    inject_panel_html(out)
    # console summary
    print("\n=== Symbol leaderboard (EMA-Momentum model) ===")
    for s in sorted(SYMBOLS, key=lambda x: -symbol_results[x]["total_return_pct"]):
        r = symbol_results[s]
        print(f"  {r['underlying']:>5}  ret={r['total_return_pct']:>7.2f}%  "
              f"DD={r['max_drawdown_pct']:>5.2f}%  trades={r['n_trades']:>3}  "
              f"win={r['win_rate_pct']:>5.1f}%  live={r['live']['price']}")
    print("\n=== Strategy agents (equal-weight portfolio) ===")
    for name in sorted(strat_results, key=lambda x: -strat_results[x]["total_return_pct"]):
        r = strat_results[name]
        print(f"  {name:>16}  ret={r['total_return_pct']:>7.2f}%  DD={r['max_drawdown_pct']:>5.2f}%")


if __name__ == "__main__":
    main()
