# -*- coding: utf-8 -*-
"""
EV 反转信号手机提醒 —— 检测 6 个币的明确技术反转信号，命中即推送到微信（PushPlus）。

和 ai_monitor.py 的区别：
  - ai_monitor 用 DeepSeek AI 决策（信心分在 55~68 之间抖，不适合做"警报"）
  - 本脚本用【明确的、可复现的技术指标反转】做触发，确定性高，不依赖 AI 模型波动
  - 只在信号【新出现】时推送，不重复刷屏

反转信号（当前持仓全是多单，所以"看多反转"= 见底可加仓，"看空反转"= 该减仓）：
  强信号（趋势级）：SMA25/60 金叉、SMA25/60 死叉、MACD 柱由负转正、MACD 柱由正转负
  中信号（超跌反弹）：RSI 从超卖区(<30)回升破 35、价格收回布林带下轨

用法：
  python signal_alert.py            # 检测一次，新信号推微信
  python signal_alert.py --test     # 强制推一条测试消息（验证 PushPlus 打通）
  python signal_alert.py --status   # 打印各币当前指标+信号状态，不推送
  python signal_alert.py --dry      # 检测但不推送（打印会推的内容）

依赖：pandas, numpy, 标准库（不依赖 OKX 密钥，纯公开行情）
"""
import argparse
import json
import os
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))

# ---- 监控的币种（与 ai_monitor / okx_trader 一致）----
SYMBOLS = ["BTC", "ETH", "SOL", "BNB", "XRP", "DOGE"]
BAR = "1H"
LIMIT = 100
OKX_CANDLES = "https://www.okx.com/api/v5/market/candles"
STATE_FILE = os.path.join(HERE, "signal_state.json")

# 信号中文名 + 偏多/偏空
SIGNAL_META = {
    "golden_cross":   ("SMA25 上穿 SMA60（金叉·趋势看多）", "偏多"),
    "death_cross":    ("SMA25 下穿 SMA60（死叉·趋势看空）", "偏空"),
    "macd_cross_up":  ("MACD 柱由负转正（动能转多）",       "偏多"),
    "macd_cross_down":("MACD 柱由正转负（动能转空）",       "偏空"),
    "rsi_rebound":    ("RSI 从超卖区回升破 35（超跌反弹）",  "偏多"),
    "boll_rebound":   ("价格收回布林带下轨（超跌反弹）",     "偏多"),
}


# ============================================================
#  拉 K 线（OKX 公开接口，无需鉴权）
# ============================================================
def fetch_klines(symbol, bar=BAR, limit=LIMIT):
    inst_id = f"{symbol}-USDT-SWAP"
    url = f"{OKX_CANDLES}?instId={inst_id}&bar={bar}&limit={limit}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read())
    except Exception as e:
        print(f"  [WARN] {symbol} 拉 K 线失败: {e}")
        return None
    if data.get("code") != "0" or not data.get("data"):
        return None
    rows = []
    for d in data["data"]:
        rows.append({
            "ts": pd.Timestamp(int(d[0]), unit="ms", tz="UTC"),
            "open": float(d[1]), "high": float(d[2]),
            "low": float(d[3]), "close": float(d[4]), "vol": float(d[5]),
        })
    return pd.DataFrame(rows).sort_values("ts").reset_index(drop=True)


# ============================================================
#  指标计算（口径与 ai_monitor.calc_indicators 一致）
# ============================================================
def calc_indicators(df):
    c = df["close"]; h = df["high"]; l = df["low"]; v = df["vol"]
    sma25 = c.rolling(25).mean()
    sma60 = c.rolling(60).mean() if len(c) >= 60 else c.rolling(20).mean()
    delta = c.diff()
    gain = delta.clip(lower=0).rolling(14).mean()
    loss = (-delta.clip(upper=0)).rolling(14).mean()
    rs = gain / loss.replace(0, 1e-10)
    rsi = (100 - 100 / (1 + rs)).iloc[-1]
    ema12 = c.ewm(span=12, adjust=False).mean()
    ema26 = c.ewm(span=26, adjust=False).mean()
    macd_line = ema12 - ema26
    signal_line = macd_line.ewm(span=9, adjust=False).mean()
    macd_hist = macd_line - signal_line
    bb_mid = c.rolling(20).mean().iloc[-1]
    bb_std = c.rolling(20).std().iloc[-1]
    return {
        "price": float(c.iloc[-1]),
        "sma25": float(sma25.iloc[-1]), "sma60": float(sma60.iloc[-1]),
        "rsi": float(rsi),
        "macd_hist": float(macd_hist.iloc[-1]),
        "bb_mid": float(bb_mid), "bb_lower": float(bb_mid - 2 * bb_std),
        "vol_ratio": float(v.iloc[-1] / v.rolling(20).mean().iloc[-1]) if v.rolling(20).mean().iloc[-1] > 0 else 1.0,
        # 前一根（用于交叉判定）
        "prev_sma25": float(sma25.iloc[-2]), "prev_sma60": float(sma60.iloc[-2]),
        "prev_macd_hist": float(macd_hist.iloc[-2]),
        "prev_rsi": float(rsi if len(rs) < 2 else (100 - 100 / (1 + (gain / loss.replace(0, 1e-10)))).iloc[-2]),
        "prev_close": float(c.iloc[-2]),
    }


# ============================================================
#  反转信号检测
# ============================================================
def detect_signals(ind):
    s = set()
    # 金叉 / 死叉（SMA25 vs SMA60）
    if ind["prev_sma25"] <= ind["prev_sma60"] and ind["sma25"] > ind["sma60"]:
        s.add("golden_cross")
    if ind["prev_sma25"] >= ind["prev_sma60"] and ind["sma25"] < ind["sma60"]:
        s.add("death_cross")
    # MACD 柱 由负转正 / 由正转负
    if ind["prev_macd_hist"] <= 0 and ind["macd_hist"] > 0:
        s.add("macd_cross_up")
    if ind["prev_macd_hist"] >= 0 and ind["macd_hist"] < 0:
        s.add("macd_cross_down")
    # RSI 超卖回升（前一根<30 且当前>35）
    if ind["prev_rsi"] < 30 and ind["rsi"] > 35:
        s.add("rsi_rebound")
    # 价格收回布林下轨（前一根在下轨下，当前回到下轨上）
    if ind["prev_close"] < ind["bb_lower"] and ind["price"] > ind["bb_lower"]:
        s.add("boll_rebound")
    return s


# ============================================================
#  PushPlus 推送（微信）
# ============================================================
def get_pushplus_token():
    t = os.environ.get("PUSHPLUS_TOKEN")
    if t:
        return t.strip()
    p = os.path.join(HERE, "pushplus_token")
    if os.path.exists(p):
        return open(p, encoding="utf-8").read().strip()
    return ""


def push_wechat(title, content, token):
    if not token:
        print("[PUSH] 未配置 PUSHPLUS_TOKEN，仅打印不推送：")
        print(content)
        return False
    payload = {"token": token, "title": title, "content": content, "template": "html"}
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        "https://www.pushplus.plus/send",
        data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            resp = json.loads(r.read())
        if resp.get("code") == 200:
            print("[PUSH] ✅ 推送成功")
            return True
        print(f"[PUSH] ❌ PushPlus 返回错误: {resp}")
        return False
    except Exception as e:
        print(f"[PUSH] ❌ 推送失败: {e}")
        return False


# ============================================================
#  state 去重：只在信号【新出现】时推送
# ============================================================
def load_state():
    if os.path.exists(STATE_FILE):
        try:
            return json.load(open(STATE_FILE, encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_state(state):
    json.dump(state, open(STATE_FILE, "w", encoding="utf-8"), ensure_ascii=False, indent=2)


# ============================================================
#  主流程
# ============================================================
def run_once(dry=False, push_test=False, demo=False):
    token = get_pushplus_token()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    if push_test:
        title = "EV 信号提醒 · 测试消息"
        content = f"<p>这是一条测试消息，证明 PushPlus 微信推送已打通。</p><p>时间：{now}</p>"
        push_wechat(title, content, token)
        return

    if demo:
        # 用当前真实行情数据演示一条信号（不写 state，不污染去重）
        sym = SYMBOLS[0]
        df = fetch_klines(sym)
        ind = calc_indicators(df) if df is not None else None
        price = ind['price'] if ind else 0.0
        rsi = ind['rsi'] if ind else 0.0
        vr = ind['vol_ratio'] if ind else 0.0
        content = (f"<p>【演示消息】EV 加密策略检测到 <b>1</b> 个明确反转信号：</p>"
                   f"<table border='1' cellspacing='0' cellpadding='6'>"
                   f"<tr><th>币种</th><th>方向</th><th>信号</th><th>现价</th><th>指标</th></tr>"
                   f"<tr><td><b>{sym}</b></td><td>偏多</td><td>价格收回布林带下轨（超跌反弹）</td>"
                   f"<td>{price:.4f}</td><td>RSI {rsi:.1f} / 量比 {vr:.2f}</td></tr>"
                   f"</table>"
                   f"<p style='color:#888;font-size:12px'>时间：{now} · 这是演示格式，真实信号出现时推送同样样式 · 模拟盘信号仅供参考</p>")
        title = "EV 反转信号提醒（演示 1 条）"
        if dry:
            print("[DRY-DEMO] 将推送以下内容（不实际发送）：")
            print(content)
            return
        push_wechat(title, content, token)
        return

    state = load_state()
    new_events = []  # (symbol, signal_key)

    for sym in SYMBOLS:
        df = fetch_klines(sym)
        if df is None or len(df) < 30:
            continue
        ind = calc_indicators(df)
        cur = detect_signals(ind)
        prev = set(state.get(sym, []))
        fresh = cur - prev  # 本次新出现的信号
        if fresh:
            for k in fresh:
                new_events.append((sym, k, ind))
        # 更新 state 为该币当前活跃信号集（合并，去重靠"是否新出现"）
        state[sym] = sorted(cur)

    save_state(state)

    if not new_events:
        print(f"[{now}] 无新反转信号，不推送。")
        return

    # 组装消息
    rows = ""
    for sym, k, ind in new_events:
        name, bias = SIGNAL_META.get(k, (k, ""))
        rows += (f"<tr><td><b>{sym}</b></td><td>{bias}</td>"
                 f"<td>{name}</td><td>{ind['price']:.4f}</td>"
                 f"<td>RSI {ind['rsi']:.1f} / 量比 {ind['vol_ratio']:.2f}</td></tr>")
    content = (f"<p>EV 加密策略检测到 <b>{len(new_events)}</b> 个明确反转信号：</p>"
               f"<table border='1' cellspacing='0' cellpadding='6'>"
               f"<tr><th>币种</th><th>方向</th><th>信号</th><th>现价</th><th>指标</th></tr>"
               f"{rows}</table>"
               f"<p style='color:#888;font-size:12px'>时间：{now} · 模拟盘信号仅供参考，不构成投资建议</p>")
    title = f"EV 反转信号提醒（{len(new_events)} 条）"
    if dry:
        print("[DRY] 将推送以下内容（不实际发送）：")
        print(content)
        return
    push_wechat(title, content, token)


def show_status():
    print("=== 当前各币指标 & 信号状态 ===")
    for sym in SYMBOLS:
        df = fetch_klines(sym)
        if df is None:
            print(f"  {sym}: 拉取失败")
            continue
        ind = calc_indicators(df)
        sigs = detect_signals(ind)
        sig_names = [SIGNAL_META.get(k, (k,))[0] for k in sorted(sigs)]
        print(f"  {sym:5s} 价 {ind['price']:.4f}  RSI {ind['rsi']:5.1f}  "
              f"MACD柱 {ind['macd_hist']:+.4f}  量比 {ind['vol_ratio']:.2f}  "
              f"信号: {', '.join(sig_names) if sig_names else '无'}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true", help="强制推一条测试消息")
    ap.add_argument("--status", action="store_true", help="打印指标+信号状态")
    ap.add_argument("--dry", action="store_true", help="检测但不推送")
    ap.add_argument("--demo", action="store_true", help="推一条演示信号（用真实行情数据，不写 state）")
    args = ap.parse_args()

    if args.status:
        show_status()
    elif args.test:
        run_once(push_test=True)
    elif args.demo:
        run_once(demo=True, dry=args.dry)
    else:
        run_once(dry=args.dry)


if __name__ == "__main__":
    main()
