# -*- coding: utf-8 -*-
"""
AI 实时盯盘模块 —— 从 OKX 拉 K 线 → 算指标 → 喂给 DeepSeek AI → 加仓/减仓/持有 → OKX 模拟盘执行。

用法：
  python ai_monitor.py                          # 默认：15分钟周期，6币种，dry-run
  python ai_monitor.py --live                   # 实盘模拟下单
  python ai_monitor.py --interval 5             # 5分钟分析一次（激进）
  python ai_monitor.py --symbols BTC,ETH        # 只盯 BTC+ETH
  python ai_monitor.py --status                 # 只看当前状态
  python ai_monitor.py --once                   # 只分析一次不循环

设计：
  1. 从 OKX REST 拉最近 100 根 K 线（1h 周期）
  2. 算技术指标：RSI、MACD、SMA(5/10/20/60)、布林带、成交量比
  3. 把 K 线摘要 + 指标 + 当前持仓 + 盈亏 喂给 DeepSeek AI
  4. AI 返回 JSON：action(open/add/reduce/close/hold), direction, size_pct, confidence, reason
  5. 与当前 OKX 持仓做差分，市价单调整
  6. 全程走模拟盘（x-simulated-trading: 1）
"""
import argparse
import json
import os
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone, timedelta

import numpy as np
import pandas as pd

# 复用现有 OKX 执行层
from okx_trader import OKXClient, SYM_MAP, ctval, lotsz, round_to_lot, INST_INFO
from perp_config import SYMBOLS

HERE = os.path.dirname(os.path.abspath(__file__))

# ============================================================
#  微信推送（PushPlus，纯标准库，避免依赖 numpy/pandas）
#  复用 signal_alert.py 的推送逻辑；token 读 PUSHPLUS_TOKEN 或本地 pushplus_token 文件
# ============================================================
def get_pushplus_token():
    t = os.environ.get("PUSHPLUS_TOKEN")
    if t:
        return t.strip()
    p = os.path.join(HERE, "pushplus_token")
    if os.path.exists(p):
        return open(p, encoding="utf-8").read().strip()
    return ""


def push_wechat(title, content, token=None):
    token = token or get_pushplus_token()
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


# ---- AI 配置 ----
SILICONFLOW_KEY = os.environ.get("SILICONFLOW_KEY", "YOUR_SILICONFLOW_KEY_HERE")
SILICONFLOW_URL = "https://api.siliconflow.cn/v1/chat/completions"
# 生产默认：DeepSeek-V3.2（旧 key）。测试/实验可用环境变量覆盖：
#   SILICONFLOW_KEY=<新key>  AI_MODEL=Qwen/Qwen2.5-7B-Instruct  python ai_monitor.py --once --live
AI_MODEL = os.environ.get("AI_MODEL", "deepseek-ai/DeepSeek-V3.2")  # 主模型
AI_MODEL_FALLBACK = os.environ.get("AI_MODEL_FALLBACK", "Qwen/Qwen3-8B")  # 备用模型

# ---- 风控参数 ----
MAX_POSITION_PCT = 0.30       # 单币最大仓位占比（30% 资金）
MIN_CONFIDENCE = 60           # 最低信心分，低于此不操作
COOLDOWN_MINUTES = 10         # 同一币种两次操作间冷却（分钟）
KLINE_BAR = "1H"              # K 线周期
KLINE_LIMIT = 100             # 拉多少根 K 线


# ============================================================
#  K 线获取
# ============================================================
def fetch_klines(client, inst_id, bar=KLINE_BAR, limit=KLINE_LIMIT):
    """从 OKX 拉 K 线数据，返回 DataFrame"""
    path = f"/api/v5/market/candles?instId={inst_id}&bar={bar}&limit={limit}"
    res = client.public(path)
    if res.get("code") != "0" or not res.get("data"):
        return None
    # OKX K 线字段: ts, o, h, l, c, vol, volCcy, volCcyQuote, confirm
    rows = []
    for d in res["data"]:
        rows.append({
            "ts": pd.Timestamp(int(d[0]), unit="ms", tz="UTC"),
            "open": float(d[1]),
            "high": float(d[2]),
            "low": float(d[3]),
            "close": float(d[4]),
            "vol": float(d[5]),
        })
    df = pd.DataFrame(rows).sort_values("ts").reset_index(drop=True)
    return df


# ============================================================
#  技术指标
# ============================================================
def calc_indicators(df):
    """计算技术指标，返回 dict"""
    c = df["close"]
    h = df["high"]
    l = df["low"]
    v = df["vol"]

    # SMA
    sma5 = c.rolling(5).mean().iloc[-1]
    sma10 = c.rolling(10).mean().iloc[-1]
    sma20 = c.rolling(20).mean().iloc[-1]
    sma60 = c.rolling(60).mean().iloc[-1] if len(c) >= 60 else sma20

    # RSI(14)
    delta = c.diff()
    gain = delta.clip(lower=0).rolling(14).mean()
    loss = (-delta.clip(upper=0)).rolling(14).mean()
    rs = gain / loss.replace(0, 1e-10)
    rsi = (100 - 100 / (1 + rs)).iloc[-1]

    # MACD
    ema12 = c.ewm(span=12, adjust=False).mean()
    ema26 = c.ewm(span=26, adjust=False).mean()
    macd_line = ema12 - ema26
    signal_line = macd_line.ewm(span=9, adjust=False).mean()
    macd_hist = (macd_line - signal_line).iloc[-1]
    macd_val = macd_line.iloc[-1]

    # 布林带
    bb_mid = c.rolling(20).mean().iloc[-1]
    bb_std = c.rolling(20).std().iloc[-1]
    bb_upper = bb_mid + 2 * bb_std
    bb_lower = bb_mid - 2 * bb_std

    # 成交量比
    vol_avg = v.rolling(20).mean().iloc[-1]
    vol_ratio = v.iloc[-1] / vol_avg if vol_avg > 0 else 1.0

    # 最近涨跌幅
    pct_1h = (c.iloc[-1] / c.iloc[-2] - 1) * 100 if len(c) >= 2 else 0
    pct_4h = (c.iloc[-1] / c.iloc[-5] - 1) * 100 if len(c) >= 5 else 0
    pct_24h = (c.iloc[-1] / c.iloc[-25] - 1) * 100 if len(c) >= 25 else 0

    # 近期高低点
    high_20 = h.iloc[-20:].max()
    low_20 = l.iloc[-20:].min()

    return {
        "price": float(c.iloc[-1]),
        "sma5": round(sma5, 4),
        "sma10": round(sma10, 4),
        "sma20": round(sma20, 4),
        "sma60": round(sma60, 4),
        "rsi": round(rsi, 2),
        "macd": round(macd_val, 4),
        "macd_hist": round(macd_hist, 4),
        "bb_upper": round(bb_upper, 4),
        "bb_mid": round(bb_mid, 4),
        "bb_lower": round(bb_lower, 4),
        "vol_ratio": round(vol_ratio, 2),
        "pct_1h": round(pct_1h, 2),
        "pct_4h": round(pct_4h, 2),
        "pct_24h": round(pct_24h, 2),
        "high_20": round(high_20, 4),
        "low_20": round(low_20, 4),
    }


# ============================================================
#  K 线摘要
# ============================================================
def kline_summary(df, n=20):
    """把最近 n 根 K 线压缩成摘要文本"""
    recent = df.tail(n)
    lines = []
    for _, r in recent.iterrows():
        ts = r["ts"].strftime("%m-%d %H:%M")
        lines.append(f"{ts} O={r['open']:.2f} H={r['high']:.2f} L={r['low']:.2f} C={r['close']:.2f} V={r['vol']:.0f}")
    return "\n".join(lines)


# ============================================================
#  AI 分析
# ============================================================
def build_prompt(sym, inst_id, indicators, kline_text, current_pos, capital, prices):
    """构建 AI 分析 prompt"""
    px = prices.get(inst_id, indicators["price"])
    cv = ctval(sym)
    cur_qty = current_pos.get(sym, 0.0)
    cur_notional = cur_qty * cv * px if cur_qty != 0 else 0
    cur_dir = "多" if cur_qty > 0 else ("空" if cur_qty < 0 else "无持仓")

    prompt = f"""你是一个专业的加密货币交易分析师。请根据以下市场数据做出交易决策。

## 交易标的
{inst_id}（{sym}），合约面值 {cv}，杠杆 10x，全仓模式

## 当前持仓
- 方向: {cur_dir}
- 合约数: {cur_qty:.4f}
- 名义价值: {cur_notional:.2f} USD
- 可用资金: {capital:.2f} USD

## 最新价格
{px:.4f}

## 技术指标（1H周期）
- RSI(14): {indicators['rsi']}
- MACD: {indicators['macd']}, 柱状图: {indicators['macd_hist']}
- SMA5: {indicators['sma5']}, SMA10: {indicators['sma10']}, SMA20: {indicators['sma20']}, SMA60: {indicators['sma60']}
- 布林带: 上轨 {indicators['bb_upper']}, 中轨 {indicators['bb_mid']}, 下轨 {indicators['bb_lower']}
- 成交量比: {indicators['vol_ratio']}（>1.5 放量，<0.5 缩量）
- 1h涨跌: {indicators['pct_1h']}%, 4h涨跌: {indicators['pct_4h']}%, 24h涨跌: {indicators['pct_24h']}%
- 20根最高: {indicators['high_20']}, 20根最低: {indicators['low_20']}

## 最近 K 线
{kline_text}

## 决策规则
1. action 只能是: open(开仓), add(加仓), reduce(减仓), close(平仓), hold(持有)
2. direction 只能是: long(多), short(空) —— hold 时填 long
3. size_pct: 目标仓位占总资金百分比 (0~{MAX_POSITION_PCT*100:.0f}%)，reduce 时表示减仓后保留的仓位
4. confidence: 决策信心分 (0-100)
5. 信心低于 {MIN_CONFIDENCE} 时建议 hold
6. RSI > 70 超买警惕，RSI < 30 超卖关注
7. 价格突破布林带上轨可能回调，跌破下轨可能反弹
8. MACD 柱状图转正看多，转负看空
9. SMA5 上穿 SMA20 看多，下穿看空

请严格按以下 JSON 格式返回（不要 markdown 代码块，直接返回 JSON）：
{{"action": "hold", "direction": "long", "size_pct": 0, "confidence": 50, "reason": "理由", "stop_loss": 0, "take_profit": 0}}"""

    return prompt


def call_ai(prompt, model=AI_MODEL, timeout=60):
    """调用 SiliconFlow AI，返回文本"""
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
    """解析 AI 返回的 JSON（容错处理）"""
    # 去掉可能的 markdown 代码块
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1] if "\n" in text else text[3:]
    if text.endswith("```"):
        text = text[:-3]
    text = text.strip()

    # 尝试提取 JSON
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # 尝试找到第一个 { 和最后一个 }
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            try:
                return json.loads(text[start:end+1])
            except json.JSONDecodeError:
                pass
    return None


# ============================================================
#  AI 盯盘主类
# ============================================================
class AIMonitor:
    def __init__(self, symbols=None, capital=1000.0, interval=15, dry_run=True,
                 bar=KLINE_BAR):
        self.symbols = symbols or list(SYMBOLS)
        self.capital = capital
        self.interval = interval
        self.dry_run = dry_run
        self.bar = bar
        self.client = OKXClient()
        self.log_path = os.path.join(HERE, "ai_monitor_log.jsonl")
        self.last_action_time = {}  # sym -> datetime
        self.pos_mode = "net_mode"

    def _log(self, msg):
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] {msg}"
        print(line)
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def _log_decision(self, sym, decision):
        """记录 AI 决策到 JSONL（方便后续分析）"""
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "symbol": sym,
            "action": decision.get("action"),
            "direction": decision.get("direction"),
            "size_pct": decision.get("size_pct"),
            "confidence": decision.get("confidence"),
            "reason": decision.get("reason"),
            "stop_loss": decision.get("stop_loss"),
            "take_profit": decision.get("take_profit"),
            "dry_run": self.dry_run,
        }
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def get_positions(self):
        """获取当前 OKX 持仓"""
        raw = self.client.get_positions()
        positions = {}
        for sym in self.symbols:
            inst_id = SYM_MAP[sym]
            if inst_id in raw:
                p = raw[inst_id]
                pos = p["pos"]
                if p.get("posSide") == "short":
                    pos = -abs(pos)
                positions[sym] = pos
            else:
                positions[sym] = 0.0
        return positions, raw

    def get_account_info(self):
        """获取账户余额"""
        bal = self.client.get_balance()
        if bal:
            return bal["total_eq"]
        return self.capital

    def detect_pos_mode(self):
        """检测当前持仓模式"""
        cfg = self.client.get_config()
        if cfg:
            self.pos_mode = cfg.get("posMode", "net_mode")

    def analyze_symbol(self, sym, current_pos, capital, prices):
        """分析单个币种，返回决策 dict"""
        inst_id = SYM_MAP[sym]

        # 1. 拉 K 线
        df = fetch_klines(self.client, inst_id, self.bar, KLINE_LIMIT)
        if df is None or len(df) < 30:
            self._log(f"  {sym}: K 线数据不足，跳过")
            return None

        # 2. 算指标
        ind = calc_indicators(df)

        # 3. K 线摘要
        kline_text = kline_summary(df, 20)

        # 4. 构建 prompt
        prompt = build_prompt(sym, inst_id, ind, kline_text, current_pos, capital, prices)

        # 5. 调 AI
        try:
            resp_text = call_ai(prompt, model=AI_MODEL)
        except Exception as e:
            self._log(f"  {sym}: AI 主模型失败 ({e})，尝试备用模型...")
            try:
                resp_text = call_ai(prompt, model=AI_MODEL_FALLBACK)
            except Exception as e2:
                self._log(f"  {sym}: 备用模型也失败: {e2}")
                return None

        # 6. 解析
        decision = parse_ai_response(resp_text)
        if decision is None:
            self._log(f"  {sym}: AI 返回解析失败: {resp_text[:200]}")
            return None

        return decision

    def decision_to_target(self, sym, decision, capital, prices):
        """把 AI 决策转成目标合约数"""
        inst_id = SYM_MAP[sym]
        px = prices.get(inst_id, 0)
        cv = ctval(sym)
        action = decision.get("action", "hold")
        direction = decision.get("direction", "long")
        size_pct = float(decision.get("size_pct", 0)) / 100.0

        # 限制最大仓位
        size_pct = min(size_pct, MAX_POSITION_PCT)

        if action in ("hold", "close"):
            return 0.0

        # size_pct 统一解释为：目标仓位占总资金的百分比
        current, _ = self.get_positions()
        cur = current.get(sym, 0)

        sign = 1 if direction == "long" else -1
        notional = size_pct * capital
        target_qty = round_to_lot(sign * notional / (cv * px), sym)

        # reduce 只能把仓位往 0 收：不允许反向放大或翻方向
        if action == "reduce":
            if cur > 0:
                target_qty = max(0.0, min(target_qty, cur))
            elif cur < 0:
                target_qty = min(0.0, max(target_qty, cur))
            else:
                target_qty = 0.0  # 没仓位，无从减

        return target_qty

    def execute_adjustment(self, sym, target_qty, current_qty):
        """执行仓位调整"""
        inst_id = SYM_MAP[sym]
        delta = target_qty - current_qty

        if abs(delta) < 1e-8:
            self._log(f"  {sym}: 无需调整 (当前={current_qty:.4f}, 目标={target_qty:.4f})")
            return False

        min_sz = float(INST_INFO.get(inst_id, {}).get("minSz", 1))
        if abs(delta) < min_sz:
            self._log(f"  {sym}: 差分 {abs(delta):.4f} < 最小 {min_sz}，跳过")
            return False

        if self.dry_run:
            side = "buy" if delta > 0 else "sell"
            self._log(f"  {sym} [DRY-RUN]: {side} {abs(delta):.4f} 张 "
                      f"(当前={current_qty:.4f} → 目标={target_qty:.4f})")
            return False

        # 实际下单
        if self.pos_mode == "net_mode":
            side = "buy" if delta > 0 else "sell"
            self._log(f"  {sym} 下单: {side} {abs(delta):.4f} 张")
            result = self.client.place_order(
                inst_id=inst_id, side=side, sz=abs(delta),
                ord_type="market", td_mode="cross"
            )
            if result["success"]:
                self._log(f"  {sym} ✓ 成交: ordId={result.get('ord_id')}")
                return True
            else:
                self._log(f"  {sym} ✗ 失败: {result.get('s_msg', '')}")
                return False
        else:
            # 双向模式
            if current_qty > 0 and target_qty < 0:
                # 多→空：先平多再开空
                self.client.place_order(inst_id=inst_id, side="sell", sz=abs(current_qty),
                                        ord_type="market", reduce_only=True, pos_side="long", td_mode="cross")
                time.sleep(0.5)
                self.client.place_order(inst_id=inst_id, side="sell", sz=abs(target_qty),
                                        ord_type="market", pos_side="short", td_mode="cross")
            elif current_qty < 0 and target_qty > 0:
                # 空→多：先平空再开多
                self.client.place_order(inst_id=inst_id, side="buy", sz=abs(current_qty),
                                        ord_type="market", reduce_only=True, pos_side="short", td_mode="cross")
                time.sleep(0.5)
                self.client.place_order(inst_id=inst_id, side="buy", sz=abs(target_qty),
                                        ord_type="market", pos_side="long", td_mode="cross")
            else:
                # 同方向加仓/减仓
                side = "buy" if delta > 0 else "sell"
                pos_side = "long" if (target_qty > 0 or current_qty > 0) else "short"
                reduce = abs(target_qty) < abs(current_qty)
                self._log(f"  {sym} 下单: {side} {abs(delta):.4f} 张 (posSide={pos_side}, reduce={reduce})")
                result = self.client.place_order(
                    inst_id=inst_id, side=side, sz=abs(delta),
                    ord_type="market", reduce_only=reduce,
                    pos_side=pos_side, td_mode="cross"
                )
                if result["success"]:
                    self._log(f"  {sym} ✓ 成交: ordId={result.get('ord_id')}")
                    return True
                else:
                    self._log(f"  {sym} ✗ 失败: {result.get('s_msg', '')}")
                    return False

        return False

    def run_once(self):
        """执行一轮分析+调整"""
        self._log(f"{'='*60}")
        self._log(f"AI 盯盘轮次开始 | 模式={'DRY-RUN' if self.dry_run else 'LIVE'} | "
                  f"币种={self.symbols} | 周期={self.bar}")
        self._log(f"{'='*60}")

        # 本轮决策收集（用于微信汇总推送）
        round_events = []   # (sym, action, direction, confidence, reason, executed)
        round_skipped = 0   # 冷却/信心不足/hold 计数

        # 0. 检测持仓模式
        self.detect_pos_mode()
        self._log(f"持仓模式: {self.pos_mode}")

        # 1. 获取账户+持仓
        # 资金基数：用 --capital 指定的子资金盘子（与策略线一致），不用全账户权益
        capital = self.capital
        account_eq = self.get_account_info()
        current_pos, raw_pos = self.get_positions()
        self._log(f"账户权益: {account_eq:.2f} USDT | AI 盯盘子资金: {capital:.2f} USDT")
        self._log(f"当前持仓: {current_pos}")

        # 2. 获取最新价格
        inst_ids = [SYM_MAP[s] for s in self.symbols]
        prices = self.client.get_all_tickers(inst_ids)
        self._log(f"最新价格: {prices}")

        # 3. 逐个分析
        for sym in self.symbols:
            # 冷却检查
            now = datetime.now(timezone.utc)
            if sym in self.last_action_time:
                elapsed = (now - self.last_action_time[sym]).total_seconds() / 60
                if elapsed < COOLDOWN_MINUTES:
                    self._log(f"\n--- {sym} --- (冷却中，{COOLDOWN_MINUTES - elapsed:.0f}分钟后可操作)")
                    round_skipped += 1
                    round_events.append((sym, "cooldown", "-", 0, "冷却中", False))
                    continue

            self._log(f"\n--- {sym} ({SYM_MAP[sym]}) ---")

            # 4. AI 分析
            decision = self.analyze_symbol(sym, current_pos, capital, prices)
            if decision is None:
                round_skipped += 1
                round_events.append((sym, "error", "-", 0, "AI 解析失败", False))
                continue

            action = decision.get("action", "hold")
            direction = decision.get("direction", "long")
            confidence = decision.get("confidence", 0)
            reason = decision.get("reason", "")

            self._log(f"  AI决策: {action} {direction} | 信心={confidence}/100 | "
                      f"仓位={decision.get('size_pct', 0)}%")
            self._log(f"  理由: {reason}")

            # 5. 记录决策
            self._log_decision(sym, decision)

            # 6. 信心不足跳过
            if confidence < MIN_CONFIDENCE:
                self._log(f"  信心 {confidence} < {MIN_CONFIDENCE}，跳过")
                round_skipped += 1
                round_events.append((sym, "hold", direction, confidence, f"信心不足({confidence})", False))
                continue

            # 7. hold 跳过
            if action == "hold":
                self._log(f"  AI 建议 hold，不操作")
                round_skipped += 1
                round_events.append((sym, "hold", direction, confidence, reason or "AI 建议持有", False))
                continue

            # 8. 转目标仓位
            target_qty = self.decision_to_target(sym, decision, capital, prices)
            cur_qty = current_pos.get(sym, 0.0)

            self._log(f"  目标仓位: {target_qty:.4f} 张 (当前: {cur_qty:.4f} 张)")

            # 9. 执行
            executed = self.execute_adjustment(sym, target_qty, cur_qty)
            round_events.append((sym, action, direction, confidence, reason, executed))
            if executed:
                self.last_action_time[sym] = datetime.now(timezone.utc)
                time.sleep(1)

        # 10. 执行后持仓确认
        final_pos = None
        final_eq = account_eq
        if not self.dry_run:
            time.sleep(2)
            final, _ = self.get_positions()
            final_pos = final
            self._log(f"\n执行后持仓: {final}")
            bal = self.get_account_info()
            final_eq = bal
            self._log(f"执行后权益: {bal:.2f} USDT")

        # 11. 微信汇总推送
        self._push_round_summary(round_events, round_skipped, account_eq, final_eq, final_pos, capital)

        self._log(f"\n轮次结束，下一轮: {self.interval} 分钟后\n")

    def _push_round_summary(self, events, skipped, eq_before, eq_after, final_pos, capital):
        """把本轮 AI 盯盘结果汇总推微信（PushPlus）"""
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        mode = "模拟盘LIVE" if not self.dry_run else "DRY-RUN"
        if not events and skipped == 0:
            return

        # 动作中文 + 图标
        ACT = {
            "open": "🟢 开仓", "add": "🟢 加仓", "reduce": "🟡 减仓",
            "close": "🔴 平仓", "hold": "⚪ 持有", "cooldown": "⏳ 冷却", "error": "⚠️ 异常",
        }
        ACT_CLASS = {"open": "#2ecc71", "add": "#2ecc71", "reduce": "#f39c12",
                     "close": "#e74c3c", "hold": "#95a5a6", "cooldown": "#3498db", "error": "#e67e22"}

        rows = ""
        for sym, action, direction, conf, reason, executed in events:
            label = ACT.get(action, action)
            color = ACT_CLASS.get(action, "#333")
            d = "多" if direction == "long" else ("空" if direction == "short" else "-")
            mark = "✓" if executed else ("—" if action in ("hold", "cooldown") else "✗")
            rows += (f"<tr><td><b>{sym}</b></td>"
                     f"<td style='color:{color};font-weight:bold'>{label}</td>"
                     f"<td>{d}</td><td>{conf}</td>"
                     f"<td>{mark}</td><td style='color:#666;font-size:12px'>{reason[:40]}</td></tr>")

        traded = [e for e in events if e[5]]  # 实际执行成功的
        headline = (f"EV DeepSeek 盯盘 · {mode} · {len(traded)} 笔成交 / {len(events)} 决策"
                    f" / {skipped} 跳过")
        pnl_note = ""
        if final_pos is not None:
            pnl_note = (f"<p>执行后权益: <b>${eq_after:.2f}</b> （轮前 ${eq_before:.2f}）<br>"
                        f"持仓: {final_pos}</p>")
        else:
            pnl_note = f"<p>账户权益: ${eq_after:.2f} USDT · 子资金盘子 ${capital:.0f}</p>"

        content = (f"<p><b>{headline}</b></p>"
                   f"<table border='1' cellspacing='0' cellpadding='6' style='border-collapse:collapse;font-size:13px'>"
                   f"<tr style='background:#f0f0f0'><th>币</th><th>动作</th><th>方向</th>"
                   f"<th>信心</th><th>执行</th><th>理由</th></tr>"
                   f"{rows}</table>"
                   f"{pnl_note}"
                   f"<p style='color:#888;font-size:12px'>时间：{now} · OKX 模拟盘（非真实资金）· 仅供参考</p>")
        title = f"EV盯盘 {mode}｜{len(traded)}成交"
        push_wechat(title, content)

    def run_loop(self):
        """持续循环运行"""
        self._log(f"AI 盯盘启动 | 间隔={self.interval}分钟 | 模式={'DRY-RUN' if self.dry_run else 'LIVE'}")
        while True:
            try:
                self.run_once()
            except Exception as e:
                self._log(f"轮次异常: {e}")
            self._log(f"等待 {self.interval} 分钟...")
            time.sleep(self.interval * 60)


# ============================================================
#  CLI
# ============================================================
def show_status():
    """显示当前 OKX 状态"""
    client = OKXClient()
    bal = client.get_balance()
    cfg = client.get_config()
    raw = client.get_positions()

    print(f"\n{'='*50}")
    print(f"OKX 模拟盘状态")
    print(f"{'='*50}")
    if cfg:
        print(f"UID: {cfg.get('uid', 'N/A')}")
        print(f"持仓模式: {cfg.get('posMode', 'N/A')}")
    if bal:
        print(f"总权益: {bal['total_eq']:.2f} USDT")
        print(f"可用余额: {bal['avail']:.2f} USDT")
        print(f"保证金: {bal['margin']:.2f} USDT")

    if raw:
        print(f"\n持仓 ({len(raw)} 个):")
        print(f"{'品种':<20} {'方向':<6} {'数量':<12} {'均价':<12} {'盈亏':<12} {'杠杆':<6}")
        print("-" * 70)
        for inst_id, p in raw.items():
            direction = "多" if p.get("posSide") == "long" else "空"
            print(f"{inst_id:<20} {direction:<6} {p['pos']:<12.4f} "
                  f"{p['avgPx']:<12.4f} {p['upl']:<12.2f} {p.get('lever', 'N/A'):<6}")
    else:
        print("\n无持仓")
    print()


def main():
    ap = argparse.ArgumentParser(description="AI 实时盯盘模块")
    ap.add_argument("--live", action="store_true", help="实盘模式（默认 dry-run）")
    ap.add_argument("--interval", type=int, default=15, help="分析间隔（分钟，默认15）")
    ap.add_argument("--symbols", type=str, default=None, help="币种列表，逗号分隔（默认全部6个）")
    ap.add_argument("--capital", type=float, default=1000.0, help="参考资金（USDT）")
    ap.add_argument("--bar", type=str, default=KLINE_BAR, help="K线周期（默认1H）")
    ap.add_argument("--status", action="store_true", help="只看当前状态")
    ap.add_argument("--once", action="store_true", help="只分析一次")
    args = ap.parse_args()

    if args.status:
        show_status()
        return

    symbols = args.symbols.split(",") if args.symbols else None

    monitor = AIMonitor(
        symbols=symbols,
        capital=args.capital,
        interval=args.interval,
        dry_run=not args.live,
        bar=args.bar,
    )

    if args.once:
        monitor.run_once()
    else:
        monitor.run_loop()


if __name__ == "__main__":
    main()
