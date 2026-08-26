"""Generate faithful demo data for the AI-Trader v1 docs dashboard.

Replicates the article's "Alpha Arena" scenario: 6 AI models trade Nasdaq-100
names with $10,000 starting capital over ~21 trading days (2025-10-01..10-29).
DeepSeek leads, GPT-5 lags (matching the blog's narrative).

Outputs (under docs/data/):
  agent_data/<folder>/position/position.jsonl   (one snapshot per trading day)
  daily_prices_<SYMBOL>.json                      (AlphaVantage-style daily closes)
  Adaily_prices_QQQ.json                          (benchmark, per config.yaml)
"""
import json
import os
import random
import datetime

BASE = r"E:\WorkBuddy\aitrader-v1\docs"
DATA = os.path.join(BASE, "data")

# ---- trading days: weekdays 2025-10-01 .. 2025-10-29 ----
start = datetime.date(2025, 10, 1)
end = datetime.date(2025, 10, 29)
days = []
d = start
while d <= end:
    if d.weekday() < 5:
        days.append(d)
    d += datetime.timedelta(days=1)
day_strs = [d.isoformat() for d in days]
N = len(day_strs)

# ---- Nasdaq-100 names with plausible Oct-2025 prices ----
STOCKS = {
    "AAPL": 230.0, "NVDA": 140.0, "TSLA": 250.0, "MSFT": 420.0,
    "AMZN": 185.0, "GOOGL": 165.0, "META": 580.0, "AVGO": 175.0,
}
QQQ0 = 500.0

# folder names MUST match config.yaml (us.agents[].folder)
AGENTS = [
    {"folder": "deepseek-chat-v3.1", "target": 11850, "basket": {"NVDA": 0.4, "AAPL": 0.3, "MSFT": 0.3}},
    {"folder": "qwen3-max",          "target": 11200, "basket": {"AVGO": 0.35, "GOOGL": 0.35, "AMZN": 0.3}},
    {"folder": "gemini-2.5-flash",   "target": 10650, "basket": {"MSFT": 0.4, "META": 0.3, "AAPL": 0.3}},
    {"folder": "claude-3.7-sonnet",  "target": 10250, "basket": {"GOOGL": 0.4, "AMZN": 0.3, "TSLA": 0.3}},
    {"folder": "MiniMax-M2",         "target": 9650,  "basket": {"TSLA": 0.4, "META": 0.3, "NVDA": 0.3}},
    {"folder": "gpt-5",              "target": 9050,  "basket": {"TSLA": 0.5, "AVGO": 0.25, "AAPL": 0.25}},
]

rng = random.Random(42)


def gen_prices(p0, mu, sigma):
    prices = {}
    p = p0
    for ds in day_strs:
        r = rng.gauss(mu, sigma)
        p = max(1.0, p * (1 + r))
        prices[ds] = round(p, 2)
    return prices


price_paths = {s: gen_prices(p0, 0.0008, 0.022) for s, p0 in STOCKS.items()}
qqq_prices = gen_prices(QQQ0, 0.0005, 0.014)


def agent_trajectory(target):
    vals = []
    for i in range(N):
        t = i / (N - 1)
        base = 10000.0 + (target - 10000.0) * t
        if i == 0 or i == N - 1:
            vals.append(base)
        else:
            noise = rng.gauss(0, abs(target - 10000.0) * 0.004 + 30.0)
            vals.append(max(1000.0, base + noise))
    vals[0] = 10000.0
    vals[-1] = float(target)
    return vals


# ---- per-agent position.jsonl ----
for ag in AGENTS:
    folder = ag["folder"]
    traj = agent_trajectory(ag["target"])
    adir = os.path.join(DATA, "agent_data", folder, "position")
    os.makedirs(adir, exist_ok=True)
    basket = ag["basket"]
    primary = max(basket, key=basket.get)
    secondary = sorted(basket, key=basket.get)[1]
    lines = []
    for i, ds in enumerate(day_strs):
        cur = traj[i]
        positions = {"CASH": 0.0}
        for sym, w in basket.items():
            alloc = cur * w
            price = price_paths[sym][ds]
            sh = int(alloc / price)
            if sh > 0:
                positions[sym] = sh
        invested = sum(positions[s] * price_paths[s][ds] for s in positions if s != "CASH")
        positions["CASH"] = round(cur - invested, 2)

        action = None
        if i == 0:
            action = {"action": "buy", "symbol": primary, "amount": positions.get(primary, 0)}
        elif i == N // 3:
            action = {"action": "buy", "symbol": secondary, "amount": positions.get(secondary, 0)}
        elif i == 2 * N // 3:
            action = {"action": "sell", "symbol": primary, "amount": max(1, int(positions.get(primary, 0) * 0.3))}

        rec = {"id": i + 1, "date": ds, "positions": positions}
        if action:
            rec["this_action"] = action
        lines.append(json.dumps(rec, ensure_ascii=False))
    with open(os.path.join(adir, "position.jsonl"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


# ---- price files (AlphaVantage-style) ----
def write_price_file(fname, symbol, prices):
    obj = {
        "Meta Data": {"2. Symbol": symbol, "3. Last Refreshed": day_strs[-1]},
        "Time Series (Daily)": {ds: {"4. close": str(prices[ds])} for ds in day_strs},
    }
    with open(os.path.join(DATA, fname), "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2)


for s, p in price_paths.items():
    write_price_file(f"daily_prices_{s}.json", s, p)
write_price_file("Adaily_prices_QQQ.json", "QQQ", qqq_prices)

print(f"OK: {N} trading days, {len(AGENTS)} agents")
print("data dir:", DATA)
for ag in AGENTS:
    ret = (ag['target'] - 10000) / 10000 * 100
    print(f"  {ag['folder']:22s} target=${ag['target']:>7.0f}  return={ret:+.1f}%")
