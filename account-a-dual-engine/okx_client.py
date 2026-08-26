#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OKX V5 API client for demo (simulated) trading of US-stock perpetuals.

Handles:
  - Public market data: instruments, tickers, 1H klines (no auth needed)
  - Private trading: place orders, get positions, get balance, cancel orders (auth needed)
  - Signature: HMAC-SHA256 with OK-ACCESS-* headers
  - Simulated trading: x-simulated-trading: 1 header
  - Cloudflare WAF bypass: browser User-Agent required

Credentials are read from environment variables:
  OKX_API_KEY, OKX_API_SECRET, OKX_PASSPHRASE

Key pitfalls discovered during testing:
  1. Cloudflare WAF 403 on bare urllib -> must send browser User-Agent
  2. aws.okx.com SSL handshake fails -> only use www.okx.com
  3. SWAP trading requires account level >= 2 (single-currency margin)
     -> call set_account_level("2") once, API won't go to 3/4 on demo
  4. SWAP tdMode must be "isolated" (not "cross") on demo account level 2
  5. SPOT buy: must use tgtCcy=quote_ccy + sz=USDT amount (not base qty)
  6. Demo SPOT sell: price-protection floor (~0.5% above last) rejects low sells
  7. Demo SWAP market sell: works (unlike SPOT where it gets canceled)
"""
import base64
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

HOST = "https://www.okx.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")
TIMEOUT = 15


# ── internal helpers ──────────────────────────────────────────────

def _ts():
    """ISO 8601 UTC timestamp with milliseconds, e.g. 2026-08-20T09:00:00.123Z"""
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def _sign(secret, ts, method, path, body=""):
    msg = ts + method + path + body
    return base64.b64encode(
        hmac.new(secret.encode(), msg.encode(), hashlib.sha256).digest()
    ).decode()


def _get_creds():
    key = os.environ.get("OKX_API_KEY")
    secret = os.environ.get("OKX_API_SECRET")
    pp = os.environ.get("OKX_PASSPHRASE")
    if not all([key, secret, pp]):
        raise RuntimeError(
            "OKX credentials not set. Export OKX_API_KEY, OKX_API_SECRET, OKX_PASSPHRASE"
        )
    return key, secret, pp


def _headers(method, path, body="", auth=True):
    """Build request headers. If auth=True, include OK-ACCESS-* signature."""
    headers = {
        "Content-Type": "application/json",
        "x-simulated-trading": "1",
        "User-Agent": UA,
        "Accept": "application/json",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if auth:
        key, secret, pp = _get_creds()
        ts = _ts()
        headers["OK-ACCESS-KEY"] = key
        headers["OK-ACCESS-SIGN"] = _sign(secret, ts, method, path, body)
        headers["OK-ACCESS-TIMESTAMP"] = ts
        headers["OK-ACCESS-PASSPHRASE"] = pp
    return headers


def request(method, path, body=None, auth=True, retries=1):
    """Send an OKX V5 API request. Returns parsed JSON dict.

    For GET requests, path includes query string.
    For POST requests, body is a dict that gets JSON-encoded.
    """
    body_str = json.dumps(body) if body else ""
    url = HOST + path
    for attempt in range(retries + 1):
        try:
            headers = _headers(method, path, body_str, auth=auth)
            req = urllib.request.Request(
                url,
                data=body_str.encode() if body_str else None,
                headers=headers,
                method=method,
            )
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "ignore")[:500]
            if attempt < retries:
                time.sleep(1)
                continue
            return {"code": str(e.code), "msg": detail, "data": []}
        except Exception as e:
            if attempt < retries:
                time.sleep(1)
                continue
            return {"code": "-1", "msg": f"{type(e).__name__}: {e}", "data": []}


# ── public market data (no auth) ──────────────────────────────────

def get_swap_instruments():
    """Return list of all live SWAP instruments (perpetuals)."""
    resp = request("GET", "/api/v5/public/instruments?instType=SWAP", auth=False, retries=1)
    return [i for i in resp.get("data", []) if i.get("state") == "live"]


def get_swap_tickers():
    """Return list of all SWAP tickers with 24h stats."""
    resp = request("GET", "/api/v5/market/tickers?instType=SWAP", auth=False, retries=1)
    return resp.get("data", [])


def get_klines(inst_id, bar="1H", limit=60):
    """Return list of close prices from historical klines (oldest first).

    OKX candle format: [ts, o, h, l, c, vol, volCcy, volCcyQuote, confirm]
    """
    path = f"/api/v5/market/candles?instId={inst_id}&bar={bar}&limit={limit}"
    resp = request("GET", path, auth=False, retries=1)
    rows = resp.get("data", [])
    # OKX returns newest-first; reverse to oldest-first for EMA calc
    rows = list(reversed(rows))
    closes = [float(r[4]) for r in rows if len(r) >= 5]
    return closes


def get_ticker(inst_id):
    """Return single ticker dict."""
    resp = request("GET", f"/api/v5/market/ticker?instId={inst_id}", auth=False, retries=1)
    data = resp.get("data", [])
    return data[0] if data else {}


def get_books(inst_id, sz=5):
    """Return order book {bids: [[px, sz, ...], ...], asks: [[...], ...]}."""
    resp = request("GET", f"/api/v5/market/books?instId={inst_id}&sz={sz}", auth=False, retries=1)
    data = resp.get("data", [])
    return data[0] if data else {"bids": [], "asks": []}


# ── private trading (auth required) ───────────────────────────────

def get_balance():
    """Return account balance details."""
    resp = request("GET", "/api/v5/account/balance")
    return resp


def get_positions(inst_type="SWAP"):
    """Return list of SWAP positions (non-zero only).

    Each position: {instId, pos, posSide, avgPx, upl, uplRatio, margin, ...}
    pos > 0 = long, pos < 0 = short.
    """
    resp = request("GET", f"/api/v5/account/positions?instType={inst_type}")
    return resp.get("data", [])


def get_positions_map():
    """Return {instId: {'qty': float, 'side': str, 'avgPx': float, 'upl': float}}."""
    positions = get_positions("SWAP")
    out = {}
    for p in positions:
        inst_id = p.get("instId", "")
        pos = float(p.get("pos", 0))
        if pos == 0:
            continue
        out[inst_id] = {
            "qty": abs(pos),
            "side": "long" if pos > 0 else "short",
            "avgPx": float(p.get("avgPx", 0)),
            "upl": float(p.get("upl", 0)),
            "uplRatio": float(p.get("uplRatio", 0)),
            "margin": float(p.get("margin", 0)),
        }
    return out


def set_account_level(acct_lv="2"):
    """Set account level. Level 2 = single-currency margin (required for SWAP).
    Level 1 = spot only. Level 3 = multi-currency. Level 4 = portfolio.
    Demo accounts can go 1->2 but not to 3/4 via API.
    """
    return request("POST", "/api/v5/account/set-account-level", body={"acctLv": acct_lv})


def place_order(inst_id, side, sz, td_mode="isolated", ord_type="market",
                px=None, pos_side=None):
    """Place a SWAP order on OKX demo trading.

    Args:
        inst_id: e.g. "TSLA-USDT-SWAP"
        side: "buy" or "sell"
        sz: number of contracts (ctVal=1 for stock perps, so sz=shares)
        td_mode: "cross" (cross margin) or "isolated"
        ord_type: "market" or "limit"
        px: limit price (required for limit orders)
        pos_side: "long" or "short" (for hedge mode); omit for one-way

    Returns:
        OKX response dict with code/data.
    """
    body = {
        "instId": inst_id,
        "tdMode": td_mode,
        "side": side,
        "ordType": ord_type,
        "sz": str(sz),
    }
    if px is not None:
        body["px"] = str(px)
    if pos_side:
        body["posSide"] = pos_side
    return request("POST", "/api/v5/trade/order", body=body)


def place_long_open(inst_id, sz):
    """Open a long position: buy to open (isolated margin, market order)."""
    return place_order(inst_id, "buy", sz, td_mode="isolated", ord_type="market")


def place_long_close(inst_id, sz):
    """Close a long position: sell to close (isolated margin).
    Uses market order for SWAP (demo SWAP market sells work, unlike SPOT).
    Falls back to limit order if market fails.
    """
    # Market sell for SWAP (unlike SPOT, SWAP market sells work on demo)
    resp = place_order(inst_id, "sell", sz, td_mode="isolated", ord_type="market")
    if resp.get("code") == "0" and resp.get("data"):
        s_code = resp["data"][0].get("sCode", "0")
        if s_code == "0":
            return resp
        s_msg = resp["data"][0].get("sMsg", "")
        print(f"  Market sell failed ({s_msg}), trying limit...")
    # Fallback: limit sell at bid+1%
    book = get_books(inst_id, sz=1)
    bids = book.get("bids", [])
    if bids:
        bid1 = float(bids[0][0])
        limit_px = round(bid1 * 1.01, 2)
        resp = place_order(inst_id, "sell", sz, td_mode="isolated", ord_type="limit", px=limit_px)
    return resp


def cancel_order(inst_id, ord_id):
    """Cancel an order by ordId."""
    return request("POST", "/api/v5/trade/cancel-order",
                   body={"instId": inst_id, "ordId": ord_id})


def get_order(inst_id, ord_id):
    """Get order details by ordId."""
    resp = request("GET", f"/api/v5/trade/order?instId={inst_id}&ordId={ord_id}")
    data = resp.get("data", [])
    return data[0] if data else {}


def get_fills(inst_type="SWAP", limit=20):
    """Get recent fill history."""
    resp = request("GET", f"/api/v5/trade/fills?instType={inst_type}&limit={limit}")
    return resp.get("data", [])


def set_position_mode(mode="long_short_mode"):
    """Set position mode. Options: 'long_short_mode' (hedge) or 'net_mode' (one-way)."""
    return request("POST", "/api/v5/account/set-position-mode",
                   body={"posMode": mode})


def set_leverage(inst_id, lever="5", mgnMode="isolated", posSide="long"):
    """Set leverage for a SWAP instrument."""
    body = {
        "instId": inst_id,
        "lever": str(lever),
        "mgnMode": mgnMode,
        "posSide": posSide,
    }
    return request("POST", "/api/v5/account/set-leverage", body=body)


# ── universe builder (stock perp filter) ──────────────────────────

def build_stock_universe(allow_list, top_n=10, min_price=3.0):
    """Return top-N most-active US-stock perps from allow_list.

    Filters out crypto tokens that share ticker names with stocks by
    checking that the last price is >= min_price (stocks are typically >$10,
    while colliding crypto tokens are usually < $1).

    Returns list of (ticker, inst_id, vol24h, last_price, min_sz, lot_sz).
    """
    print("  Fetching OKX SWAP instruments...")
    instruments = get_swap_instruments()
    inst_map = {i["instId"]: i for i in instruments}

    print("  Fetching OKX SWAP tickers...")
    tickers = get_swap_tickers()
    tk_map = {t["instId"]: t for t in tickers}

    rows = []
    seen = set()
    for ticker in allow_list:
        if ticker in seen:
            continue
        seen.add(ticker)
        inst_id = f"{ticker}-USDT-SWAP"
        inst = inst_map.get(inst_id)
        if not inst:
            continue
        tk = tk_map.get(inst_id)
        if not tk:
            continue
        try:
            last = float(tk.get("last", 0))
        except (TypeError, ValueError):
            last = 0.0
        # Filter out crypto tokens masquerading as stocks
        if last < min_price:
            continue
        try:
            vol = float(tk.get("vol24h", 0))
        except (TypeError, ValueError):
            vol = 0.0
        min_sz = inst.get("minSz", "0.01")
        lot_sz = inst.get("lotSz", "0.01")
        rows.append((ticker, inst_id, vol, last, min_sz, lot_sz))

    rows.sort(key=lambda r: r[2], reverse=True)
    chosen = rows[:top_n]
    print(f"Active OKX stock universe (top {top_n} of {len(rows)} eligible):")
    for i, (tk, iid, vol, lp, ms, ls) in enumerate(chosen, 1):
        print(f"  {i:2d}. {tk:6s} {iid:25s} vol24h={vol:>12,.0f}  last={lp:>10.2f}  minSz={ms}  lotSz={ls}")
    return chosen


# ── WeChat push (PushPlus, pure stdlib) ──────────────────────────

def get_pushplus_token():
    """Read PushPlus token from env PUSHPLUS_TOKEN or local file pushplus_token."""
    tok = os.environ.get("PUSHPLUS_TOKEN")
    if tok:
        return tok.strip()
    here = os.path.dirname(os.path.abspath(__file__))
    for cand in (os.path.join(here, "pushplus_token"),
                 os.path.join(here, "..", "solana-arb-scanner", "pushplus_token")):
        try:
            if os.path.exists(cand):
                return open(cand, "r", encoding="utf-8").read().strip()
        except Exception:
            pass
    return ""


def push_wechat(title, content, level="info"):
    """Push a message to WeChat via PushPlus. Returns True/False.

    level: info | success | warning | error (affects emoji prefix only).
    Silently returns True if no token configured (so non-push envs run fine).
    """
    token = get_pushplus_token()
    if not token:
        return False
    icon = {"success": "✅", "warning": "⚠️", "error": "❌"}.get(level, "📊")
    full_title = f"{icon} {title}"
    body = json.dumps({
        "token": token,
        "title": full_title,
        "content": content,
        "template": "html",
    })
    try:
        req = urllib.request.Request(
            "https://www.pushplus.plus/send",
            data=body.encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            resp = json.loads(r.read())
        if resp.get("code") == 200:
            return True
        print(f"  [PUSH] failed: {resp.get('msg')}")
        return False
    except Exception as e:
        print(f"  [PUSH] error: {e}")
        return False


if __name__ == "__main__":
    # Quick self-test
    print("=== OKX Client self-test ===\n")

    # Public: instruments + tickers
    insts = get_swap_instruments()
    print(f"SWAP instruments (live): {len(insts)}")

    tks = get_swap_tickers()
    print(f"SWAP tickers: {len(tks)}")

    # Public: klines
    closes = get_klines("TSLA-USDT-SWAP", "1H", 5)
    print(f"TSLA klines (last 5 closes): {closes}")

    # Universe
    ALLOW = [
        "AAPL","MSFT","NVDA","AMZN","GOOGL","META","TSLA","AVGO","AMD","INTC",
        "QCOM","ORCL","CRM","ADBE","CSCO","IBM","TXN","NOW","PLTR","ARM",
        "ASML","SNOW","PYPL","AMAT","LRCX","KLAC","MRVL","MU","AMGN","ISRG",
        "JPM","BAC","GS","COIN","HOOD","SOFI","UPST","AFRM","BX","FUTU",
        "WMT","COST","DIS","MCD","NKE","KO","PEP","SBUX","BKNG",
        "DKNG","JD","PDD","BABA","MELI",
        "BA","CAT","GE","XOM","CVX","OXY","COP","LIN","ETN","LMT",
        "NOC","ROK","VRT","VST","GEV","HON","UPS","FDX",
        "UNH","LLY","PFE","JNJ","GILD","VRTX","REGN","MRNA","NVAX",
        "NFLX","TMUS","VZ","T","SPOT","PINS","SNAP",
        "TSM","SONY","GLW","COHR","CIEN","LITE","TSEM","SIMO",
        "ALAB","CRDO","WDC","NTAP","TER",
        "SHOP","UBER","ZM","TWLO","TTWO","CRWD","NET",
        "OKTA","WDAY","BILL","RDDT",
        "RKLB","ASTS","IONQ","SMR","KTOS","JOBY","ONDS","PL",
        "GME","CCL","MAR","HPE","FLEX",
        "NIO","XPEV","BIDU","TME","WB","VIPS","YMM",
        "SMCI","MSTR","CRWV","APLD","IREN","APP","RBLX","ROKU","DUOL",
    ]
    universe = build_stock_universe(ALLOW, top_n=10, min_price=3.0)

    # Private: balance (needs env vars)
    if os.environ.get("OKX_API_KEY"):
        print("\n=== Balance (demo) ===")
        bal = get_balance()
        if bal.get("code") == "0":
            for d in bal.get("data", []):
                for det in d.get("details", []):
                    if float(det.get("availBal", 0)) > 0:
                        print(f"  {det.get('ccy')}: avail={det.get('availBal')}  frozen={det.get('frozenBal')}")
        else:
            print(f"  Error: {bal.get('msg', '')[:200]}")
    else:
        print("\n(Skip balance test - no OKX_API_KEY env var)")

    print("\n=== Self-test complete ===")
