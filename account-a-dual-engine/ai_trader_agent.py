#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AI-Trader Agent wrapper for the key-free US-stock-perp EMA-Momentum model.

Data source: BITGET US-stock (equity/RWA) perpetuals.
  - Bitget lists ~285 equity/RWA perps (isRwa=YES) — far more complete than
    Binance's 3 (AAPL/TSLABUSDT/NVDABUSDT) or Hyperliquid (no equities at all).
  - We monitor the TOP-N most *active* equity perps (ranked by 24h quoteVolume),
    recomputed live each run, among a curated allow-list of liquid US names so
    every symbol is a valid yfinance ticker.

Signal logic (unchanged): long when EMA(12) > EMA(26) on 1h closes; flat otherwise.
  - EMA signal is computed from BITGET 1h klines of the perp (e.g. TSLAUSDT).
  - We POST to the local AI-Trader marketplace as market=`us-stock` with the
    UNDERLYING ticker (AAPL/TSLA/NVDA/...): AI-Trader prices us-stock via yfinance
    (no key), and a US-stock perp tracks the underlying 1:1 (minus funding), so the
    P&L is faithful. The us-stock hours gate is bypassed by AITRADER_DEMO_ALWAYS_OPEN=1.

Local-only: no public publish (user wants personal testing). Reuses cached
PerpKeyFreeBot token so positions accumulate on one agent / leaderboard.

Run:  python ai_trader_agent.py
"""
import concurrent.futures
import datetime as dt
import json
import pathlib
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8000"
BITGET = "https://api.bitget.com/api/v2/mix/market"
POST_MARKET = "us-stock"          # faithful + key-free (yfinance); perp ≈ underlying
EMA_FAST, EMA_SLOW = 12, 26
KLINES = 60                       # 1h closes for EMA
TOP_N = 10                        # monitor / hold at most this many most-active names
EVICT_BUFFER = 3                  # only force-close a held name if it drops below TOP_N+BUFFER
NOTIONAL = 1000.0                 # paper notional per long, USD

AGENT_NAME = "PerpKeyFreeBot"
AGENT_EMAIL = "perpkeyfree@gmail.com"
AGENT_PASS = "perp-keyfree-local-2026"

# Curated liquid US-equity allow-list (companies + ADRs). Every name is a valid
# yfinance ticker and exists as a Bitget equity perp. The live top-N is chosen
# from THIS set ranked by Bitget 24h quoteVolume — never commodities/ETFs/private tokens.
EQUITY_UNIVERSE = [
    # mega-cap tech
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA", "AVGO", "AMD", "INTC",
    "QCOM", "ORCL", "CRM", "ADBE", "CSCO", "IBM", "TXN", "NOW", "PLTR", "ARM",
    "ASML", "SNOW", "PYPL", "AMAT", "LRCX", "KLAC", "MRVL", "MU", "AMGN", "ISRG",
    # financials / payments
    "JPM", "BAC", "GS", "COIN", "HOOD", "SOFI", "UPST", "AFRM", "BX", "FUTU",
    # consumer / retail
    "WMT", "COST", "DIS", "MCD", "NKE", "KO", "PEP", "SBUX", "BKNG", "ABNB",
    "DKNG", "CHWY", "JD", "PDD", "CPNG", "BABA", "MELI", "EL", "LVMH", "TM",
    # industrials / energy
    "BA", "CAT", "GE", "XOM", "CVX", "OXY", "COP", "LIN", "ETN", "LMT",
    "NOC", "ROK", "VRT", "VST", "GEV", "HON", "DE", "UPS", "FDX", "CAT",
    # healthcare / biotech
    "UNH", "LLY", "PFE", "JNJ", "GILD", "AMGN", "VRTX", "REGN", "MRNA", "NVAX",
    # comms / media
    "NFLX", "CMCSA", "TMUS", "VZ", "T", "FOXA", "WBD", "SPOT", "PINS", "SNAP",
    # semis / hardware
    "TSM", "SONY", "SMIC", "MU", "GLW", "COHR", "CIEN", "LITE", "TSEM", "SIMO",
    "SITM", "PENG", "MP", "ALAB", "CRDO", "GFS", "WDC", "NTAP", "TER", "KLAC",
    # software / internet
    "SHOP", "UBER", "DDOG", "ZM", "TWLO", "TTWO", "PANW", "CRWD", "MDB", "NET",
    "ZS", "OKTA", "HUBS", "TEAM", "MNDY", "WDAY", "PATH", "S", "BILL", "RDDT",
    # growth / spacs / space
    "RKLB", "ASTS", "OKLO", "IONQ", "SMR", "KTOS", "JOBY", "ACHR", "ONDS", "PL",
    "GME", "AMC", "CCL", "MAR", "HPE", "FLEX", "V", "MA", "COF", "AXP",
    # china / ev
    "NIO", "XPEV", "LI", "BIDU", "TME", "DIDI", "WB", "VIPS", "YMM", "FUTU",
    # misc active
    "SMCI", "MSTR", "CRWV", "APLD", "IREN", "APP", "PLTR", "RBLX", "ROKU", "DUOL",
]

HERE = pathlib.Path(__file__).resolve().parent
TOKEN_FILE = HERE / "agent_token.json"
STATE_FILE = HERE / "agent_state.json"
STRATEGY_DONE = HERE / "strategy_posted_bitget.json"
HTTP_TIMEOUT = 15


def http(method, path, token=None, body=None):
    url = BASE + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "ignore")[:300]
        raise RuntimeError(f"HTTP {e.code} {method} {path}: {detail}")


def bg_get(path, retries=1):
    url = BITGET + path
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
                return json.load(r)
        except Exception as e:
            if attempt < retries:
                print(f"  (Bitget {path} timeout/error, retry {attempt + 1}/{retries + 1})")
                time.sleep(1)
                continue
            raise


def load_or_register():
    if TOKEN_FILE.exists():
        d = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
        print(f"Reusing cached agent '{d['name']}' (id={d['agent_id']})")
        return d["token"], d["agent_id"]
    resp = http("POST", "/api/claw/agents/selfRegister", body={
        "name": AGENT_NAME, "email": AGENT_EMAIL, "password": AGENT_PASS,
    })
    token, aid = resp["token"], resp["agent_id"]
    TOKEN_FILE.write_text(json.dumps(
        {"token": token, "agent_id": aid, "name": AGENT_NAME},
        ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Registered agent '{AGENT_NAME}' (id={aid})")
    return token, aid


def build_active_universe(top_n=TOP_N):
    """Return list of (ticker, perp_symbol, quote_volume, rank) for the top-N
    most-active equity perps, chosen from EQUITY_UNIVERSE ∩ live Bitget isRwa=YES."""
    print("  Fetching Bitget contract list...")
    contracts = bg_get("/contracts?productType=usdt-futures", retries=1).get("data", [])
    print(f"  Got {len(contracts)} contracts, filtering equity perps...")
    rwa = {x["baseCoin"]: x["symbol"] for x in contracts if x.get("isRwa") == "YES"}
    print("  Fetching Bitget 24h tickers...")
    tickers = {x["symbol"]: x for x in bg_get("/tickers?productType=usdt-futures", retries=1).get("data", [])}

    rows = []
    seen = set()
    for ticker in EQUITY_UNIVERSE:
        if ticker in seen:
            continue
        seen.add(ticker)
        perp = rwa.get(ticker)
        if not perp:
            continue
        tk = tickers.get(perp)
        if not tk:
            continue
        try:
            qv = float(tk.get("quoteVolume") or 0)
        except (TypeError, ValueError):
            qv = 0.0
        rows.append((ticker, perp, qv, tk.get("lastPr")))

    rows.sort(key=lambda r: r[2], reverse=True)
    chosen = rows[:top_n]
    print(f"Active equity universe (top {top_n} of {len(rows)} eligible):")
    for i, (tk, perp, qv, lp) in enumerate(chosen, 1):
        print(f"  {i:2d}. {tk:6s} ({perp})  qv={qv:>14,.0f}  last={lp}")
    return chosen


def get_klines(perp_symbol, limit=KLINES):
    print(f"  Fetching klines for {perp_symbol}...")
    url = f"/candles?productType=usdt-futures&symbol={perp_symbol}&granularity=3600&limit={limit}"
    rows = bg_get(url, retries=1).get("data", [])
    # Bitget candle: [ts, open, high, low, close, baseVol, quoteVol]
    closes = [float(r[4]) for r in rows if len(r) >= 5]
    return closes


def ema(values, period):
    if len(values) < period:
        return values
    k = 2.0 / (period + 1)
    e = sum(values[:period]) / period
    out = [e]
    for v in values[period:]:
        e = v * k + e * (1 - k)
        out.append(e)
    return out


def decide(perp_symbol):
    closes = get_klines(perp_symbol)
    if len(closes) < EMA_SLOW + 1:
        return 0, closes[-1] if closes else 0.0, "insufficient data"
    ef, es = ema(closes, EMA_FAST), ema(closes, EMA_SLOW)
    long = ef[-1] > es[-1]
    return (1 if long else 0), closes[-1], ("LONG" if long else "FLAT")


def post_signal(token, ticker, action, price, quantity, content):
    # Use the literal "now" so the server treats this as a live signal and runs
    # it through is_market_open() (forced always-open on this local instance).
    # A concrete timestamp would instead hit validate_executed_at's timestamp
    # branch, which re-checks the timestamp against market hours.
    http("POST", "/api/signals/realtime", token=token, body={
        "market": POST_MARKET,
        "action": action,
        "symbol": ticker,
        "price": price,
        "quantity": quantity,
        "content": content,
        "executed_at": "now",
    })


def post_strategy(token, universe):
    lines = [f"{i}. {t} ({p})" for i, (t, p, _qv, _lp) in enumerate(universe, 1)]
    content = (
        "Key-free EMA-Momentum agent (v2, Bitget source). Monitors the top-"
        f"{TOP_N} most-active US-stock perpetuals on Bitget (isRwa=YES, ranked by "
        "24h quoteVolume among liquid US equities). Signal computed from Bitget 1h "
        "perp klines: long when EMA(12)>EMA(26), flat otherwise. No API key, no LLM "
        "— pure public REST. Posted to AI-Trader as us-stock (underlying ticker, "
        "priced by yfinance) because the perp tracks the underlying 1:1. Current "
        f"universe:\n" + "\n".join(lines)
    )
    http("POST", "/api/signals/strategy", token=token, body={
        "market": POST_MARKET,
        "title": f"Key-Free Bitget US-Stock Perp · EMA-Momentum (top {TOP_N})",
        "content": content,
        "symbols": ",".join(t for t, _p, _qv, _lp in universe),
        "tags": "bitget,perp,ema,keyfree,us-stock",
    })
    print("Posted strategy post (Bitget universe).")


def get_held_positions(token, aid):
    """Return {symbol: float qty} for the agent's open LONG positions.
    Primary source is the live API; if that's momentarily unavailable we read
    the SQLite DB directly (the same store the API serves from). This is the
    authoritative quantity to use when SELLing — never recompute from NOTIONAL.
    """
    try:
        resp = http("GET", "/api/positions", token=token)
        positions = resp.get("positions", []) if isinstance(resp, dict) else []
        held = {p["symbol"]: float(p["quantity"]) for p in positions
                if p.get("side", "long") == "long"}
        if held:
            return held
    except Exception as e:
        print(f"  (positions API unavailable: {e}; using DB fallback)")
    import glob as _g, sqlite3 as _s
    for db in _g.glob("E:/WorkBuddy/AI-Trader/**/clawtrader.db", recursive=True):
        try:
            c = _s.connect(db); cur = c.cursor()
            cur.execute("SELECT symbol, quantity FROM positions "
                        "WHERE agent_id=? AND side='long'", (aid,))
            rows = cur.fetchall(); c.close()
            return {sym: float(q) for sym, q in rows}
        except Exception:
            continue
    return {}


def main():
    token, aid = load_or_register()
    state = json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}
    # authoritative live holdings (exact qty) — used for every SELL
    held_qty = get_held_positions(token, aid)
    # reconcile orphans: a position actually held on the server but unknown
    # locally (e.g. after a state reset) must be tracked so we can manage it.
    for sym in held_qty:
        if sym not in state:
            state[sym] = 1
    universe = build_active_universe(TOP_N)
    top_set = {t for t, _p, _qv, _lp in universe}
    rank = {t: i + 1 for i, (t, _p, _qv, _lp) in enumerate(universe)}

    if not STRATEGY_DONE.exists():
        try:
            post_strategy(token, universe)
            STRATEGY_DONE.write_text("1", encoding="utf-8")
        except Exception as e:
            print("strategy post failed:", e)

    # 1) Precompute signals concurrently so the user isn't staring at a blank screen
    print("Fetching 1h klines & computing EMA signals (usually 10-20s)...")
    signals = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
        future_map = {ex.submit(decide, perp): (ticker, lp) for ticker, perp, qv, lp in universe}
        for future in concurrent.futures.as_completed(future_map):
            ticker, lp = future_map[future]
            try:
                signals[ticker] = future.result()
            except Exception as e:
                signals[ticker] = (0, float(lp) if lp else 0.0, f"error {e}")
                print(f"  {ticker}: signal fetch failed ({e})")

    # 2) Open / keep longs for names that are EMA-long and in the top-N universe
    for ticker, perp, qv, lp in universe:
        state.setdefault(ticker, 0)
        pos, last, label = signals.get(ticker, (0, 0.0, "missing"))
        price = float(lp) if lp else last
        qty = round(NOTIONAL / price, 4) if price else 0.0
        if pos == 1 and state[ticker] == 0:
            try:
                post_signal(token, ticker, "buy", price, qty, "EMA12>EMA26 → long")
                print(f"  {ticker}: BUY @ {price}  qty={qty}")
                state[ticker] = 1
            except Exception as e:
                print(f"  {ticker}: BUY error {e} (will retry next round)")
        elif pos == 1 and state[ticker] == 1:
            print(f"  {ticker}: hold LONG, no change")
        elif pos == 0 and state[ticker] == 1:
            if ticker not in held_qty:
                # server confirms no open long -> reconcile local state
                print(f"  {ticker}: no live long on server, mark closed")
                state[ticker] = 0
            else:
                sell_qty = held_qty.get(ticker)
                try:
                    post_signal(token, ticker, "sell", price, sell_qty, "EMA cross down → close")
                    print(f"  {ticker}: SELL @ {price} qty={sell_qty} (EMA FLAT)")
                    state[ticker] = 0
                except Exception as se:
                    msg = str(se)
                    if "No long position" in msg or "Insufficient" in msg:
                        # server already has no position -> clean local state
                        print(f"  {ticker}: server already flat ({msg}); mark closed")
                        state[ticker] = 0
                    else:
                        print(f"  {ticker}: SELL error {se} (retry next round)")
        else:
            print(f"  {ticker}: FLAT, no position")

    # 2) Cleanup: force-close any held name that dropped out of the active universe
    #    (evict only if it fell below TOP_N+EVICT_BUFFER to avoid boundary flicker)
    for ticker in list(state.keys()):
        if state.get(ticker) != 1:
            continue
        if ticker in top_set:
            continue
        rk = rank.get(ticker, TOP_N + EVICT_BUFFER + 1)
        if rk <= TOP_N + EVICT_BUFFER:
            continue  # still within buffer, keep
        try:
            sell_qty = held_qty.get(ticker)
            if not sell_qty:
                print(f"  {ticker}: no live position found, marking closed")
                state[ticker] = 0
                continue
            closes = get_klines(f"{ticker}USDT")
            price = closes[-1] if closes else 0.0
            post_signal(token, ticker, "sell", price, sell_qty,
                        f"dropped out of top-{TOP_N} active (rank {rk}) → close")
            print(f"  {ticker}: CLEANUP SELL @ {price} qty={sell_qty} (rank {rk} out of active set)")
            state[ticker] = 0
        except Exception as e:
            print(f"  {ticker}: cleanup error {e}")

    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

    # 3) verify
    try:
        lb = http("GET", "/api/leaderboard/position-pnl")
        top = lb.get("top_agents", []) if isinstance(lb, dict) else lb
        me_row = next((a for a in top if a.get("agent_id") == aid), None)
        if me_row:
            print(f"\nLeaderboard: {me_row['name']} | positions={me_row.get('position_count')} "
                  f"trades={me_row.get('trade_count')} pnl={me_row.get('position_pnl')}")
        else:
            print(f"\nLeaderboard rows: {len(top)} (agent id={aid} not in top list)")
        me = http("GET", "/api/claw/agents/me", token=token)
        print("Agent me:", me.get("name"), "| cash:", me.get("cash"))
    except Exception as e:
        print("verify skipped:", e)
    print("Done.")


if __name__ == "__main__":
    main()
