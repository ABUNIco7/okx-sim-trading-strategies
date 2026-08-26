#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
美股永续 AI 盯盘 — 拉 OKX 美股永续 1H K 线 → 算指标 → DeepSeek AI 分析 → 加仓/减仓/持有 → OKX 模拟盘执行。

用法：
  python ai_stock_monitor.py                    # 默认：dry-run，top-10 美股
  python ai_stock_monitor.py --live             # 实盘模拟下单
  python ai_stock_monitor.py --once              # 只分析一次
  python ai_stock_monitor.py --interval 30       # 30分钟循环
  python ai_stock_monitor.py --status            # 只看状态

凭据：环境变量 OKX_API_KEY / OKX_API_SECRET / OKX_PASSPHRASE
"""
import argparse
import json
import os
import time
import urllib.request
from datetime import datetime, timezone

import numpy as np
import pandas as pd

import okx_client as okx

HERE = os.path.dirname(os.path.abspath(__file__))

# ---- AI 配置 ----
SILICONFLOW_KEY = os.environ.get(
    "SILICONFLOW_KEY",
    "YOUR_SILICONFLOW_KEY_HERE",
)
SILICONFLOW_URL = "https://api.siliconflow.cn/v1/chat/completions"
AI_MODEL = "deepseek-ai/DeepSeek-V3.2"
AI_MODEL_FALLBACK = "Qwen/Qwen3-8B"

# ---- 风控 ----
MAX_POSITION_PCT = 0.30
MIN_CONFIDENCE = 60
COOLDOWN_MINUTES = 30
KLINE_BAR = "1H"
KLINE_LIMIT = 100
NOTIONAL = 1000.0
LEVERAGE = "5"
MGN_MODE = "isolated"
TOP_N = 10

EQUITY_UNIVERSE = [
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

# ============================================================
#  K 线获取
# ============================================================
def fetch_klines(inst_id, bar=KLINE_BAR, limit=KLINE_LIMIT):
    path = f"/api/v5/market/candles?instId={inst_id}&bar={bar}&limit={limit}"
    resp = okx.request("GET", path, auth=False, retries=2)
    if resp.get("code") != "0" or not resp.get("data"):
        return None
    rows = []
    for d in resp["data"]:
        rows.append({
            "ts": pd.Timestamp(int(d[0]), unit="ms", tz="UTC"),
            "open": float(d[1]), "high": float(d[2]),
            "low": float(d[3]), "close": float(d[4]),
            "vol": float(d[5]),
        })
    return pd.DataFrame(rows).sort_values("ts").reset_index(drop=True)


# ============================================================
#  技术指标
# ============================================================
def calc_indicators(df):
    c, h, l, v = df["close"], df["high"], df["low"], df["vol"]
    sma5 = c.rolling(5).mean().iloc[-1]
    sma10 = c.rolling(10).mean().iloc[-1]
    sma20 = c.rolling(20).mean().iloc[-1]
    sma60 = c.rolling(60).mean().iloc[-1] if len(c) >= 60 else sma20
    delta = c.diff()
    gain = delta.clip(lower=0).rolling(14).mean()
    loss = (-delta.clip(upper=0)).rolling(14).mean()
    rs = gain / loss.replace(0, 1e-10)
    rsi = (100 - 100 / (1 + rs)).iloc[-1]
    ema12 = c.ewm(span=12, adjust=False).mean()
    ema26 = c.ewm(span=26, adjust=False).mean()
    macd_line = ema12 - ema26
    signal_line = macd_line.ewm(span=9, adjust=False).mean()
    macd_hist = (macd_line - signal_line).iloc[-1]
    macd_val = macd_line.iloc[-1]
    bb_mid = c.rolling(20).mean().iloc[-1]
    bb_std = c.rolling(20).std().iloc[-1]
    vol_avg = v.rolling(20).mean().iloc[-1]
    vol_ratio = v.iloc[-1] / vol_avg if vol_avg > 0 else 1.0
    pct_1h = (c.iloc[-1] / c.iloc[-2] - 1) * 100 if len(c) >= 2 else 0
    pct_4h = (c.iloc[-1] / c.iloc[-5] - 1) * 100 if len(c) >= 5 else 0
    pct_24h = (c.iloc[-1] / c.iloc[-25] - 1) * 100 if len(c) >= 25 else 0
    high_20 = h.iloc[-20:].max()
    low_20 = l.iloc[-20:].min()
    return {
        "price": float(c.iloc[-1]),
        "sma5": round(sma5, 4), "sma10": round(sma10, 4),
        "sma20": round(sma20, 4), "sma60": round(sma60, 4),
        "rsi": round(rsi, 2),
        "macd": round(macd_val, 4), "macd_hist": round(macd_hist, 4),
        "bb_upper": round(bb_mid + 2 * bb_std, 4),
        "bb_mid": round(bb_mid, 4),
        "bb_lower": round(bb_mid - 2 * bb_std, 4),
        "vol_ratio": round(vol_ratio, 2),
        "pct_1h": round(pct_1h, 2), "pct_4h": round(pct_4h, 2),
        "pct_24h": round(pct_24h, 2),
        "high_20": round(high_20, 4), "low_20": round(low_20, 4),
    }


def kline_summary(df, n=20):
    lines = []
    for _, r in df.tail(n).iterrows():
        ts = r["ts"].strftime("%m-%d %H:%M")
        lines.append(f"{ts} O={r['open']:.2f} H={r['high']:.2f} "
                      f"L={r['low']:.2f} C={r['close']:.2f} V={r['vol']:.0f}")
    return "\n".join(lines)


# ============================================================
#  AI 分析
# ============================================================
def build_prompt(ticker, inst_id, ind, kline_text, current_pos, capital):
    cur_qty = current_pos.get(ticker, 0.0)
    cur_dir = "多头" if cur_qty > 0 else ("空头" if cur_qty < 0 else "无持仓")
    px = ind["price"]
    prompt = f"""你是一个专业的美股交易分析师。请根据以下市场数据做出交易决策。

## 交易标的
{inst_id}（{ticker} 美股永续合约），1 合约 = 1 股，杠杆 {LEVERAGE}x，{MGN_MODE} 模式

## 当前持仓
- 方向: {cur_dir}
- 合约数(股): {cur_qty}
- 名义价值: {abs(cur_qty) * px:.2f} USD
- 可用资金: {capital:.2f} USD

## 最新价格
{px:.2f} USD

## 技术指标（1H周期）
- RSI(14): {ind['rsi']}
- MACD: {ind['macd']}, 柱状图: {ind['macd_hist']}
- SMA5: {ind['sma5']}, SMA10: {ind['sma10']}, SMA20: {ind['sma20']}, SMA60: {ind['sma60']}
- 布林带: 上轨 {ind['bb_upper']}, 中轨 {ind['bb_mid']}, 下轨 {ind['bb_lower']}
- 成交量比: {ind['vol_ratio']}（>1.5 放量，<0.5 缩量）
- 1h涨跌: {ind['pct_1h']}%, 4h涨跌: {ind['pct_4h']}%, 24h涨跌: {ind['pct_24h']}%
- 20根最高: {ind['high_20']}, 20根最低: {ind['low_20']}

## 最近 K 线
{kline_text}

## 决策规则
1. action 只能是: open(开仓), add(加仓), reduce(减仓), close(平仓), hold(持有)
2. direction 只能是: long(多), short(空) —— hold 时填 long
3. size_pct: 目标仓位占总资金百分比 (0~{MAX_POSITION_PCT*100:.0f}%)，reduce 时表示减仓后保留量
4. confidence: 决策信心分 (0-100)
5. 信心低于 {MIN_CONFIDENCE} 时建议 hold
6. RSI > 70 超买警惕回调，RSI < 30 超卖关注反弹
7. 价格突破布林带上轨可能回调，跌破下轨可能反弹
8. MACD 柱状图转正看多，转负看空
9. 美股永续跟踪美股 1:1，注意美股开盘时间对波动率影响

请严格按以下 JSON 格式返回（直接返回 JSON，不要 markdown 代码块）：
{{"action": "hold", "direction": "long", "size_pct": 0, "confidence": 50, "reason": "理由"}}"""
    return prompt


def call_ai(prompt, model=AI_MODEL, timeout=60):
    headers = {
        "Authorization": f"Bearer {SILICONFLOW_KEY}",
        "Content-Type": "application/json",
    }
    data = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.3,
        "max_tokens": 500,
    }
    body = json.dumps(data).encode()
    for attempt in range(3):
        try:
            req = urllib.request.Request(
                SILICONFLOW_URL, data=body, headers=headers, method="POST"
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                result = json.loads(resp.read())
                return result["choices"][0]["message"]["content"]
        except Exception as e:
            if attempt < 2:
                time.sleep(3 * (attempt + 1))
                continue
            raise


def parse_ai_response(text):
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1] if "\n" in text else text[3:]
    if text.endswith("```"):
        text = text[:-3]
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except json.JSONDecodeError:
                pass
    return None


# ============================================================
#  AI 盯盘主类
# ============================================================
class AIStockMonitor:
    def __init__(self, capital=NOTIONAL, interval=30, dry_run=True, top_n=TOP_N):
        self.capital = capital
        self.interval = interval
        self.dry_run = dry_run
        self.top_n = top_n
        self.log_path = os.path.join(HERE, "ai_stock_log.jsonl")
        self.last_action_time = {}

    def _log(self, msg):
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] {msg}"
        print(line)
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def _log_decision(self, ticker, decision):
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "ticker": ticker,
            "action": decision.get("action"),
            "direction": decision.get("direction"),
            "size_pct": decision.get("size_pct"),
            "confidence": decision.get("confidence"),
            "reason": decision.get("reason"),
            "dry_run": self.dry_run,
        }
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def get_positions(self):
        pos_map = okx.get_positions_map()
        result = {}
        for inst_id, info in pos_map.items():
            ticker = inst_id.split("-")[0]
            qty = info["qty"] if info["side"] == "long" else -info["qty"]
            result[ticker] = qty
        return result

    def get_account_info(self):
        bal = okx.get_balance()
        if bal.get("code") == "0" and bal.get("data"):
            return float(bal["data"][0].get("totalEq", 0))
        return self.capital

    def analyze_ticker(self, ticker, inst_id, current_pos, capital):
        df = fetch_klines(inst_id)
        if df is None or len(df) < 30:
            self._log(f"  {ticker}: K 线数据不足，跳过")
            return None
        ind = calc_indicators(df)
        kline_text = kline_summary(df, 20)
        prompt = build_prompt(ticker, inst_id, ind, kline_text, current_pos, capital)
        try:
            resp_text = call_ai(prompt, model=AI_MODEL)
        except Exception as e:
            self._log(f"  {ticker}: AI 主模型失败 ({e})，尝试备用...")
            try:
                resp_text = call_ai(prompt, model=AI_MODEL_FALLBACK)
            except Exception as e2:
                self._log(f"  {ticker}: 备用也失败: {e2}")
                return None
        decision = parse_ai_response(resp_text)
        if decision is None:
            self._log(f"  {ticker}: AI 返回解析失败: {resp_text[:200]}")
            return None
        return decision

    def decision_to_qty(self, ticker, decision, capital, price, lot_sz):
        action = decision.get("action", "hold")
        direction = decision.get("direction", "long")
        size_pct = min(float(decision.get("size_pct", 0)) / 100.0, MAX_POSITION_PCT)
        if action in ("hold", "close"):
            return 0.0
        current = self.get_positions()
        cur = current.get(ticker, 0)
        sign = 1 if direction == "long" else -1
        notional = size_pct * capital
        target_qty = sign * notional / price
        lot = float(lot_sz) if lot_sz else 1
        if lot >= 1:
            target_qty = int(target_qty / lot) * lot
        else:
            decimals = len(str(lot_sz).split(".")[1]) if "." in str(lot_sz) else 0
            target_qty = round(target_qty, decimals)
        if action == "reduce":
            if cur > 0:
                target_qty = max(0.0, min(target_qty, cur))
            elif cur < 0:
                target_qty = min(0.0, max(target_qty, cur))
            else:
                target_qty = 0.0
        return target_qty

    def execute_adjustment(self, ticker, inst_id, target_qty, current_qty, lot_sz):
        delta = target_qty - current_qty
        if abs(delta) < 1e-8:
            self._log(f"  {ticker}: 无需调整 (当前={current_qty}, 目标={target_qty})")
            return False
        lot = float(lot_sz) if lot_sz else 1
        if lot >= 1:
            delta = int(delta / lot) * lot
        else:
            decimals = len(str(lot_sz).split(".")[1]) if "." in str(lot_sz) else 0
            delta = round(delta, decimals)
        if abs(delta) < lot:
            self._log(f"  {ticker}: 差分 {abs(delta)} < lot {lot}，跳过")
            return False
        if self.dry_run:
            side = "buy" if delta > 0 else "sell"
            self._log(f"  {ticker} [DRY-RUN]: {side} {abs(delta)} 股 "
                      f"(当前={current_qty} -> 目标={target_qty})")
            return False
        side = "buy" if delta > 0 else "sell"
        self._log(f"  {ticker} 下单: {side} {abs(delta)} 股 (market)")
        resp = okx.place_order(inst_id, side, abs(delta),
                               td_mode=MGN_MODE, ord_type="market")
        if resp.get("code") == "0" and resp.get("data"):
            s_code = resp["data"][0].get("sCode", "0")
            ord_id = resp["data"][0].get("ordId", "")
            if s_code == "0":
                self._log(f"  {ticker} ✓ 成交: ordId={ord_id}")
                return True
            self._log(f"  {ticker} ✗ 失败: {resp['data'][0].get('sMsg', '')}")
        else:
            self._log(f"  {ticker} ✗ 失败: {resp.get('msg', '')[:200]}")
        return False

    def run_once(self):
        self._log(f"=== AI 美股盯盘 | {'DRY-RUN' if self.dry_run else 'LIVE'} | "
                  f"资金={self.capital} ===")
        capital = self.get_account_info()
        current_pos = self.get_positions()
        self._log(f"账户权益: {capital:.2f} USD")
        self._log(f"当前持仓: {current_pos or '无'}")
        self._log("构建美股活跃 universe...")
        pool = okx.build_stock_universe(EQUITY_UNIVERSE,
                                        top_n=self.top_n + 5, min_price=3.0)
        if not pool:
            self._log("无可用标的，退出")
            return
        universe = pool[:self.top_n]
        for ticker, inst_id, vol, last, min_sz, lot_sz in universe:
            self._log(f"\n--- {ticker} ({inst_id}) last={last:.2f} ---")
            now = datetime.now(timezone.utc)
            if ticker in self.last_action_time:
                elapsed = (now - self.last_action_time[ticker]).total_seconds() / 60
                if elapsed < COOLDOWN_MINUTES:
                    self._log(f"  冷却中（{COOLDOWN_MINUTES - elapsed:.0f}min），跳过")
                    continue
            decision = self.analyze_ticker(ticker, inst_id, current_pos, self.capital)
            if decision is None:
                continue
            action = decision.get("action", "hold")
            confidence = decision.get("confidence", 0)
            reason = decision.get("reason", "")
            self._log(f"  AI: {action} | conf={confidence} | {reason[:80]}")
            self._log_decision(ticker, decision)
            if confidence < MIN_CONFIDENCE:
                self._log(f"  信心 {confidence} < {MIN_CONFIDENCE}，跳过")
                continue
            if action == "hold":
                continue
            target_qty = self.decision_to_qty(
                ticker, decision, self.capital, last, lot_sz)
            current_qty = current_pos.get(ticker, 0)
            changed = self.execute_adjustment(
                ticker, inst_id, target_qty, current_qty, lot_sz)
            if changed:
                self.last_action_time[ticker] = now
                current_pos[ticker] = target_qty
            time.sleep(1)
        self._log("\n=== 本轮完成 ===")


def show_status():
    print("=== 美股永续 OKX 模拟盘状态 ===\n")
    bal = okx.get_balance()
    if bal.get("code") == "0" and bal.get("data"):
        eq = float(bal["data"][0].get("totalEq", 0))
        print(f"账户权益: {eq:.2f} USD")
    pos = okx.get_positions_map()
    if pos:
        print("\n持仓:")
        for inst_id, info in pos.items():
            ticker = inst_id.split("-")[0]
            print(f"  {ticker:6s} {info['side']:5s} qty={info['qty']:>8.4f} "
                  f"avgPx={info['avgPx']:>10.2f} upl={info['upl']:>+8.2f} "
                  f"({info['uplRatio']*100:>+.2f}%)")
    else:
        print("\n无持仓")
    log_path = os.path.join(HERE, "ai_stock_log.jsonl")
    if os.path.exists(log_path):
        lines = open(log_path, encoding="utf-8").readlines()
        recent = lines[-10:]
        print(f"\n最近 {len(recent)} 条 AI 决策:")
        for line in recent:
            try:
                d = json.loads(line)
                ts = d.get("ts", "")[:19]
                print(f"  {ts} {d.get('ticker',''):6s} {d.get('action',''):6s} "
                      f"conf={d.get('confidence',0):3} {d.get('reason','')[:60]}")
            except json.JSONDecodeError:
                continue


def main():
    ap = argparse.ArgumentParser(description="美股永续 AI 盯盘")
    ap.add_argument("--live", action="store_true", help="实盘下单（默认 dry-run）")
    ap.add_argument("--once", action="store_true", help="只跑一次")
    ap.add_argument("--interval", type=int, default=30, help="循环间隔(分钟)")
    ap.add_argument("--capital", type=float, default=NOTIONAL, help="每仓位资金(USD)")
    ap.add_argument("--top", type=int, default=TOP_N, help="监控前N只活跃美股")
    ap.add_argument("--status", action="store_true", help="只看状态")
    args = ap.parse_args()
    if args.status:
        show_status()
        return
    monitor = AIStockMonitor(
        capital=args.capital, interval=args.interval,
        dry_run=not args.live, top_n=args.top,
    )
    if args.once:
        monitor.run_once()
    else:
        while True:
            monitor.run_once()
            monitor._log(f"等待 {args.interval} 分钟后下一轮...")
            time.sleep(args.interval * 60)


if __name__ == "__main__":
    main()
