# -*- coding: utf-8 -*-
"""下载币安 USDT 永续真实数据（1h K 线 + 资金费率历史），写入 DuckDB / CSV。

主力源：Binance fapi（本环境 2026-08 实测可用，K 线含 2023 深度、资金费历史可回溯）。
  - K 线落库 vt_symbol = P{s}USDT.BINANCE（P=perpetual，与现有 K{s}USDT 现货代理价区分）。
  - 资金费落 CSV funding_{s}.csv（列：t=资金费时间 ms, rate=费率）。

幂等 / 增量：
  - K 线按 bar_overview 计数跳过（已足量则不重下）。
  - 资金费按本地 CSV 最后一条时间续拉，不重复。

运行（venv）：
  E:/WorkBuddy/EV/veighna_evo_venv2/Scripts/python.exe E:/WorkBuddy/EV/download_perp.py
"""
import os
import time
import json
import urllib.request
import urllib.parse
import pandas as pd
from datetime import datetime, timezone, timedelta

from vnpy_evo.trader.object import BarData
from vnpy_evo.trader.constant import Exchange, Interval
from vnpy_evo.trader.database import get_database

HERE = os.path.dirname(os.path.abspath(__file__))

# K 线：6 币（参与交易）+ 黄金永续 XAUUSDT（独立线）
SYMBOLS_K = ["BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "XAU"]
# 资金费：6 个交易币 + 黄金（币安黄金资金费恒为 0，仍落 CSV 以统一口径）
SYMBOLS_F = ["BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "XAU"]

EXCHANGE = Exchange.BINANCE
INTERVAL = Interval.HOUR

KLINE_URL = "https://fapi.binance.com/fapi/v1/klines"
FUND_URL = "https://fapi.binance.com/fapi/v1/fundingRate"

START = datetime(2023, 8, 16, tzinfo=timezone.utc)
END = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
LIM_K = 1500          # K 线单请求上限
LIM_F = 1000          # 资金费单请求上限


def get_json(url: str, tries: int = 6):
    last = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=25) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.2 * (attempt + 1))
    raise RuntimeError(f"请求失败 {url}: {last}")


# ---------------- K 线 ----------------
def fetch_klines(sym: str) -> list:
    """从 START 翻页拉到 END，返回升序去重 [(dt_naive_utc, o,h,l,c,v), ...]。"""
    out, seen = [], set()
    cur = START
    end_ms = int(END.timestamp() * 1000)
    while True:
        start_ms = int(cur.timestamp() * 1000)
        if start_ms >= end_ms:
            break
        url = (f"{KLINE_URL}?symbol={sym}&interval=1h"
               f"&startTime={start_ms}&endTime={end_ms}&limit={LIM_K}")
        rows = get_json(url)
        if not rows:
            break
        for r in rows:
            ot = int(r[0])
            if ot in seen:
                continue
            seen.add(ot)
            dt = datetime.fromtimestamp(ot / 1000, tz=timezone.utc).replace(tzinfo=None)
            # Binance kline: [openTime, open, high, low, close, volume, ...]
            out.append((dt, float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])))
        last_ot = int(rows[-1][0])
        span = last_ot - start_ms
        if span < (LIM_K - 2) * 3600 * 1000:      # 没拉满 → 已到末尾
            if last_ot >= end_ms - 3600 * 1000:
                break
        cur = datetime.fromtimestamp((last_ot + 3600 * 1000) / 1000, tz=timezone.utc).replace(tzinfo=None)
        time.sleep(0.25)
    out.sort(key=lambda x: x[0])
    return out


def already_enough(db, db_symbol: str) -> bool:
    try:
        for ov in db.get_bar_overview():
            if (ov.symbol == db_symbol and ov.exchange == EXCHANGE
                    and ov.interval == INTERVAL):
                return ov.count >= (int((END - START).total_seconds() // 3600) - 50)
    except Exception:  # noqa: BLE001
        return False
    return False


def save_klines(sym: str) -> int:
    db_symbol = f"P{sym}USDT"
    if already_enough(get_database(), db_symbol):
        print(f"  [跳过] {db_symbol} 已有足量数据")
        return 0
    print(f"  拉取 Binance {sym}USDT 1h ...")
    rows = fetch_klines(f"{sym}USDT")
    if not rows:
        print(f"  [空] {sym} 未下载到数据")
        return 0
    db = get_database()
    bars = [
        BarData(
            gateway_name="DOWNLOAD", symbol=db_symbol, exchange=EXCHANGE,
            interval=INTERVAL, datetime=dt, volume=v, turnover=0.0,
            open_interest=0.0, open_price=o, high_price=h, low_price=l, close_price=c,
        )
        for (dt, o, h, l, c, v) in rows
    ]
    db.save_bar_data(bars)
    print(f"  已写入 {len(bars)} 根 {db_symbol} {INTERVAL.value} 到 DuckDB")
    return len(bars)


# ---------------- 资金费 ----------------
def save_funding(sym: str) -> None:
    csvp = os.path.join(HERE, f"funding_{sym}.csv")
    start = START
    if os.path.exists(csvp):
        try:
            old = pd.read_csv(csvp)
            mx = int(old["t"].max())
            start = datetime.fromtimestamp(mx / 1000, tz=timezone.utc) + timedelta(hours=8)
        except Exception:  # noqa: BLE001
            pass
    if start >= END:
        print(f"  [fund] {sym} 已最新，跳过")
        return
    end_ms = int(END.timestamp() * 1000)
    rows, cur = [], int(start.timestamp() * 1000)
    while cur < end_ms:
        url = f"{FUND_URL}?symbol={sym}USDT&startTime={cur}&limit={LIM_F}"
        data = get_json(url)
        if not data:
            break
        for d in data:
            ft = int(d["fundingTime"])
            if ft < cur:
                continue
            rows.append((ft, float(d["fundingRate"])))
        last_ft = int(data[-1]["fundingTime"])
        span = last_ft - cur
        if span < (LIM_F - 2) * 8 * 3600 * 1000:     # 没拉满 → 已到末尾
            if last_ft >= end_ms - 8 * 3600 * 1000:
                break
        cur = last_ft + 1
        time.sleep(0.25)
    if not rows:
        print(f"  [fund] {sym} 无新数据 (>= {start.date()})")
        return
    new = pd.DataFrame(rows, columns=["t", "rate"])
    if os.path.exists(csvp):
        combined = pd.concat([pd.read_csv(csvp), new]).drop_duplicates("t").sort_values("t")
    else:
        combined = new.drop_duplicates("t").sort_values("t")
    combined.to_csv(csvp, index=False)
    print(f"  已写资金费 {len(combined)} 条 -> {csvp}")


def main() -> None:
    print(f"开始下载币安永续（窗口 {START.date()} ~ {END.date()}）")
    for sym in SYMBOLS_K:
        print(f"品种 {sym} (K线)")
        save_klines(sym)
    for sym in SYMBOLS_F:
        print(f"品种 {sym} (资金费)")
        save_funding(sym)
    print("全部下载完成。")


if __name__ == "__main__":
    main()
