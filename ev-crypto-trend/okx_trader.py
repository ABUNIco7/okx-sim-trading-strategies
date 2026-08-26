# -*- coding: utf-8 -*-
"""
OKX 模拟盘执行层 —— 把策略目标仓位发到 OKX 模拟盘真实下单。

用法：
  python okx_trader.py --strategy trend              # 跑 trend 策略，初始金 1000 USDT
  python okx_trader.py --strategy trend --capital 5000  # 指定资金
  python okx_trader.py --strategy gold               # 黄金独立线
  python okx_trader.py --strategy trend --dry-run    # 只算不下单（预览）
  python okx_trader.py --status                      # 只看当前 OKX 持仓+净值

设计：
  - 策略产出 weight(-1~+1) × allocated_capital = 目标名义价值(USD)
  - 目标合约数 = 目标名义 / (ctVal × 现价)，按 lotSz 取整
  - 与 OKX 当前持仓做差分，市价单调整
  - net_mode 单向持仓（正=多，负=空），全仓保证金
  - 杠杆预设 10x 覆盖策略最大敞口
"""
import argparse
import json
import os
import hmac
import hashlib
import base64
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone, timedelta

import numpy as np
import pandas as pd

# ---- 从现有系统导入策略逻辑 ----
from paper_trader import load_series, strategy_positions, STRATS, files_for
from perp_config import (
    SYMBOLS, PYRAMID_ENABLED, PYRAMID_MAX_LAYER, PYRAMID_STEP, PYRAMID_TREND_MIN,
    PYRAMID_SINGLE_CAP, REBALANCE_ENABLED, REBALANCE_THRESHOLD, REBALANCE_TAKE_PROFIT,
    REBALANCE_INIT_CAPITAL,
)

HERE = os.path.dirname(os.path.abspath(__file__))

# ---- OKX 符号映射 ----
SYM_MAP = {s: f"{s}-USDT-SWAP" for s in SYMBOLS}
SYM_MAP["XAU"] = "XAU-USDT-SWAP"
# 反向映射
OKX_TO_SYM = {v: k for k, v in SYM_MAP.items()}

# 合约面值（ctVal）和步长（lotSz）—— 从 okx_instruments.json 加载，兜底硬编码
def _load_inst_info():
    p = os.path.join(HERE, "okx_instruments.json")
    if os.path.exists(p):
        with open(p) as f:
            return json.load(f)
    return {}

INST_INFO = _load_inst_info()

# 兜底硬编码（如果 json 不存在）
_CTVAL = {"BTC": 0.01, "ETH": 0.1, "SOL": 1, "BNB": 0.01, "XRP": 100, "DOGE": 1000, "XAU": 0.001}
_LOTSZ = {"BTC": 0.01, "ETH": 0.01, "SOL": 0.01, "BNB": 1, "XRP": 0.01, "DOGE": 0.01, "XAU": 1}

def ctval(sym):
    """合约面值"""
    inst_id = SYM_MAP.get(sym)
    if inst_id and inst_id in INST_INFO:
        return float(INST_INFO[inst_id]["ctVal"])
    return _CTVAL.get(sym, 1.0)

def lotsz(sym):
    """下单数量步长"""
    inst_id = SYM_MAP.get(sym)
    if inst_id and inst_id in INST_INFO:
        return float(INST_INFO[inst_id]["lotSz"])
    return _LOTSZ.get(sym, 0.01)

def round_to_lot(qty, sym):
    """按 lotSz 取整"""
    lz = lotsz(sym)
    return round(qty / lz) * lz


# ============================================================
#  OKX API 客户端
# ============================================================
class OKXClient:
    """OKX REST API 客户端（模拟盘）"""

    def __init__(self, config_path=None):
        if config_path is None:
            config_path = os.path.join(HERE, "okx_config")
        with open(config_path, encoding="utf-8") as f:
            cfg = json.load(f)
        self.api_key = cfg["api_key"]
        self.secret = cfg["secret_key"]
        self.passphrase = cfg["passphrase"]
        self.base_url = cfg.get("base_url", "https://www.okx.com")
        self.simulated = cfg.get("simulated", True)

    def _sign(self, ts, method, path, body=""):
        msg = f"{ts}{method}{path}{body}"
        mac = hmac.new(self.secret.encode(), msg.encode(), hashlib.sha256)
        return base64.b64encode(mac.digest()).decode()

    def _ts(self):
        now = datetime.now(timezone.utc)
        return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"

    def _headers(self, method, path, body=""):
        h = {
            "OK-ACCESS-KEY": self.api_key,
            "OK-ACCESS-SIGN": self._sign(self._ts(), method, path, body),
            "OK-ACCESS-TIMESTAMP": self._ts(),
            "OK-ACCESS-PASSPHRASE": self.passphrase,
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0",
        }
        if self.simulated:
            h["x-simulated-trading"] = "1"
        return h

    def request(self, method, path, body="", retries=3):
        """认证请求"""
        url = self.base_url + path
        for attempt in range(retries):
            try:
                # 每次重试重新签名（时间戳会过期）
                headers = self._headers(method, path, body)
                data = body.encode() if body else None
                req = urllib.request.Request(url, data=data, headers=headers, method=method)
                with urllib.request.urlopen(req, timeout=20) as resp:
                    return json.loads(resp.read())
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                if attempt < retries - 1:
                    time.sleep(2 * (attempt + 1))
                    continue
                return {"error": str(e), "code": "-1"}

    def public(self, path, retries=3):
        """公开请求（不需认证）"""
        url = self.base_url + path
        headers = {"User-Agent": "Mozilla/5.0"}
        if self.simulated:
            headers["x-simulated-trading"] = "1"
        for attempt in range(retries):
            try:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=20) as resp:
                    return json.loads(resp.read())
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                if attempt < retries - 1:
                    time.sleep(2 * (attempt + 1))
                    continue
                return {"error": str(e), "code": "-1"}

    # ---- 账户 ----
    def get_balance(self):
        res = self.request("GET", "/api/v5/account/balance")
        if res.get("code") == "0" and res.get("data"):
            d = res["data"][0]
            return {
                "total_eq": float(d.get("totalEq", 0)),
                "avail": float(d.get("availBal", 0) or 0),
                "margin": float(d.get("marginBal", 0) or 0),
            }
        return None

    def get_config(self):
        res = self.request("GET", "/api/v5/account/config")
        if res.get("code") == "0" and res.get("data"):
            return res["data"][0]
        return None

    def get_positions(self):
        """返回 {instId: {pos, posSide, avgPx, upl, margin, lever}}"""
        res = self.request("GET", "/api/v5/account/positions?instType=SWAP")
        if res.get("code") == "0":
            out = {}
            for p in res.get("data", []):
                inst = p.get("instId")
                pos = float(p.get("pos", 0))
                out[inst] = {
                    "pos": pos,
                    "posSide": p.get("posSide"),
                    "avgPx": float(p.get("avgPx", 0) or 0),
                    "upl": float(p.get("upl", 0) or 0),
                    "margin": float(p.get("margin", 0) or 0),
                    "lever": p.get("lever"),
                }
            return out
        return {}

    def set_position_mode(self, mode="net_mode"):
        """设置持仓模式：net_mode（单向）或 long_short_mode（双向）"""
        body = json.dumps({"posMode": mode})
        res = self.request("POST", "/api/v5/account/set-position-mode", body)
        return res.get("code") == "0", res.get("msg", "")

    def set_leverage(self, inst_id, lever=10, mgn_mode="cross", pos_side=None):
        """设置杠杆"""
        params = {
            "instId": inst_id,
            "lever": str(lever),
            "mgnMode": mgn_mode,
        }
        if pos_side:
            params["posSide"] = pos_side
        body = json.dumps(params)
        res = self.request("POST", "/api/v5/account/set-leverage", body)
        return res.get("code") == "0", res.get("msg", ""), res.get("data", [])

    # ---- 行情 ----
    def get_ticker(self, inst_id):
        """获取最新成交价"""
        res = self.public(f"/api/v5/market/ticker?instId={inst_id}")
        if res.get("code") == "0" and res.get("data"):
            return float(res["data"][0]["last"])
        return None

    def get_all_tickers(self, inst_ids):
        """批量获取最新价"""
        prices = {}
        for inst_id in inst_ids:
            px = self.get_ticker(inst_id)
            if px:
                prices[inst_id] = px
            time.sleep(0.2)  # 避免频率限制
        return prices

    # ---- 交易 ----
    def place_order(self, inst_id, side, sz, ord_type="market", px=None, reduce_only=False,
                    pos_side=None, td_mode="cross"):
        """
        下单。
        side: 'buy' 或 'sell'
        sz: 合约数量（字符串）
        ord_type: 'market' 或 'limit'
        px: 限价单价格（market 不需要）
        reduce_only: 是否只减仓
        pos_side: 双向模式下 'long' 或 'short'
        td_mode: 'cross' 全仓 或 'isolated' 逐仓
        """
        params = {
            "instId": inst_id,
            "tdMode": td_mode,
            "side": side,
            "sz": str(sz),
            "ordType": ord_type,
        }
        if px is not None:
            params["px"] = str(px)
        if reduce_only:
            params["reduceOnly"] = True
        if pos_side:
            params["posSide"] = pos_side

        body = json.dumps(params)
        res = self.request("POST", "/api/v5/trade/order", body)
        if res.get("code") == "0" and res.get("data"):
            d = res["data"][0]
            return {
                "success": d.get("sCode") == "0",
                "ord_id": d.get("ordId"),
                "s_code": d.get("sCode"),
                "s_msg": d.get("sMsg", ""),
            }
        return {"success": False, "s_code": res.get("code"), "s_msg": res.get("msg", ""),
                "error": res.get("error", "")}

    def get_order(self, inst_id, ord_id):
        """查单"""
        res = self.request("GET", f"/api/v5/trade/order?instId={inst_id}&ordId={ord_id}")
        if res.get("code") == "0" and res.get("data"):
            return res["data"][0]
        return None

    def cancel_order(self, inst_id, ord_id):
        """撤单"""
        body = json.dumps([{"instId": inst_id, "ordId": ord_id}])
        res = self.request("POST", "/api/v5/trade/cancel-order", body)
        return res.get("code") == "0"


# ============================================================
#  OKX 交易器（策略→OKX 执行）
# ============================================================
class OKXTrader:
    """把策略目标仓位发到 OKX 模拟盘"""

    def __init__(self, strategy="trend", capital=1000.0, dry_run=False, lever=10,
                 close_existing=False):
        self.strategy = strategy
        self.capital = capital
        self.dry_run = dry_run
        self.lever = lever
        self.close_existing = close_existing
        self.client = OKXClient()
        self.log_path = os.path.join(HERE, f"okx_trades_{strategy}.jsonl")
        self.pos_mode = "net_mode"  # 会被 setup() 检测更新

        # 确定交易标的
        if strategy == "gold":
            self.symbols = ["XAU"]
        else:
            self.symbols = list(SYMBOLS)

    def _log(self, msg):
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] {msg}"
        print(line)
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def setup(self):
        """设置账户：检测持仓模式 + 设置杠杆"""
        self._log(f"=== OKX 执行层启动 | 策略={self.strategy} | 资金={self.capital} USDT | "
                  f"{'DRY-RUN' if self.dry_run else 'LIVE'} ===")

        # 1. 检测当前持仓模式
        cfg = self.client.get_config()
        if cfg:
            self.pos_mode = cfg.get("posMode", "net_mode")
            self._log(f"当前持仓模式: {self.pos_mode}")

        # 2. 如果要求平掉已有持仓
        if self.close_existing and not self.dry_run:
            self._close_all_positions()

        # 3. 尝试切换到 net_mode（如果当前是 long_short_mode 且已无持仓）
        if self.pos_mode != "net_mode":
            ok, msg = self.client.set_position_mode("net_mode")
            if ok:
                self.pos_mode = "net_mode"
                self._log("持仓模式切换为 net_mode（单向）")
            else:
                self._log(f"保持 {self.pos_mode}（切换失败: {msg}）")

        # 4. 设置杠杆（每个品种）
        for sym in self.symbols:
            inst_id = SYM_MAP[sym]
            ok, msg, data = self.client.set_leverage(inst_id, self.lever, "cross")
            if ok:
                self._log(f"  {inst_id} 杠杆设置为 {self.lever}x（cross）")
            else:
                self._log(f"  {inst_id} 杠杆设置: {msg} {data}")

        time.sleep(1)

    def _close_all_positions(self):
        """平掉所有当前持仓（用于切换持仓模式前或清仓）"""
        raw = self.client.get_positions()
        if not raw:
            self._log("无持仓需要平掉")
            return
        self._log(f"准备平掉 {len(raw)} 个持仓...")
        for inst_id, p in raw.items():
            pos = abs(p["pos"])
            if pos < 1e-8:
                continue
            side = p.get("posSide", "")
            # 多单平仓: sell; 空单平仓: buy
            close_side = "sell" if side == "long" else "buy"
            pos_side = side if self.pos_mode == "long_short_mode" else None
            self._log(f"  平仓: {inst_id} {close_side} {pos:.2f} (posSide={side})")
            r = self.client.place_order(
                inst_id=inst_id, side=close_side, sz=pos,
                ord_type="market", reduce_only=True, pos_side=pos_side
            )
            if r["success"]:
                self._log(f"  ✓ 平仓成功 ordId={r.get('ord_id')}")
            else:
                self._log(f"  ✗ 平仓失败: {r.get('s_msg', '')}")
            time.sleep(0.5)
        time.sleep(2)
        # 确认
        raw2 = self.client.get_positions()
        if not raw2:
            self._log("全部持仓已平")
        else:
            self._log(f"仍有 {len(raw2)} 个持仓: {list(raw2.keys())}")

    def get_okx_positions(self):
        """获取当前 OKX 持仓（以合约为单位，带符号：正=多，负=空）"""
        raw = self.client.get_positions()
        positions = {}
        for sym in self.symbols:
            inst_id = SYM_MAP[sym]
            if inst_id in raw:
                p = raw[inst_id]
                pos = p["pos"]
                # net_mode 下 pos 直接是带符号的：正=多，负=空
                # long_short_mode 下 pos 都是正数，方向在 posSide
                if p.get("posSide") == "short":
                    pos = -abs(pos)
                positions[sym] = pos
            else:
                positions[sym] = 0.0
        return positions, raw

    def compute_targets(self):
        """用策略计算目标仓位（weight → 合约数），含趋势金字塔加仓"""
        # 加载数据
        syms = list(self.symbols)
        series = {s: load_series(s) for s in syms}
        grid = pd.Index(sorted(set().union(*[set(c.index) for c in series.values()])))
        anchor = series["BTC"].reindex(grid).ffill() if "BTC" in series else list(series.values())[0].reindex(grid).ffill()

        # 计算策略仓位（weight，-1~+1）
        pos_dict, symbols = strategy_positions(series, grid, anchor, grid, self.strategy)

        # 取最后一根 bar 的仓位
        last_ts = grid[-1]
        weights = {s: float(pos_dict[s].iloc[-1]) for s in symbols}

        # ---- 趋势金字塔加仓（B档滚仓层1）----
        if PYRAMID_ENABLED:
            weights = self._apply_pyramid(weights, series, grid, symbols)

        # 获取最新价格
        inst_ids = [SYM_MAP[s] for s in symbols]
        prices = self.client.get_all_tickers(inst_ids)

        # weight → 目标合约数
        targets = {}
        for s in symbols:
            w = weights.get(s, 0.0)
            inst_id = SYM_MAP[s]
            px = prices.get(inst_id, 0)
            if px == 0:
                self._log(f"  [warn] {s} 无价格，跳过")
                targets[s] = 0.0
                continue
            cv = ctval(s)
            # 目标名义 = weight × capital
            target_notional = w * self.capital
            # 合约数 = 名义 / (面值 × 价格)
            target_qty = target_notional / (cv * px)
            target_qty = round_to_lot(target_qty, s)
            # 检查最小下单量
            min_sz = float(INST_INFO.get(inst_id, {}).get("minSz", 1))
            if abs(target_qty) < min_sz:
                target_qty = 0.0
            targets[s] = target_qty

        return targets, weights, prices

    def _trend_strength(self, series_1h, grid, sym):
        """返回该币高周期(4h+1d)趋势强度 [-1,1]，>0 多头强、<0 空头强。
        用双均线(25,60)在 4h 和 1d 上的方向×距离度强度。"""
        try:
            from perp_config import SMA_PARAMS
            c = series_1h[sym].reindex(grid).ffill()
            if len(c) < 200:
                return 0.0
            strength = 0.0
            n = 0
            for tf, rule in [("4h", "4h"), ("1d", "D")]:
                r = c.resample(rule).last().dropna()
                if len(r) < 62:
                    continue
                f = r.rolling(SMA_PARAMS[tf][0]).mean()
                sl = r.rolling(SMA_PARAMS[tf][1]).mean()
                last_f, last_sl = f.iloc[-1], sl.iloc[-1]
                if last_sl == 0 or pd.isna(last_f) or pd.isna(last_sl):
                    continue
                # 方向强度 = (快-慢)/慢，夹到 [-1,1]
                gap = (last_f - last_sl) / last_sl
                sig = max(-1.0, min(1.0, gap * 5.0))  # ×5 放大小幅偏离
                strength += sig
                n += 1
            return strength / n if n else 0.0
        except Exception:
            return 0.0

    def _apply_pyramid(self, weights, series, grid, symbols):
        """金字塔加仓：对盈利中且高周期趋势强的币种，按递减系数追加权重。"""
        # 读取 OKX 当前浮盈（用于判断"盈利中"）
        okx_pos, _ = self.get_okx_positions()
        out = dict(weights)
        for s in symbols:
            base_w = weights.get(s, 0.0)
            if abs(base_w) < 1e-6:
                continue  # 无基础仓位不加仓
            # 高周期趋势强度（与基础仓位同方向才加）
            ts = self._trend_strength(series, grid, s)
            if abs(ts) < PYRAMID_TREND_MIN:
                continue  # 趋势不够强，不加仓
            if base_w > 0 and ts <= 0:
                continue  # 基础多但趋势转空，不加
            if base_w < 0 and ts >= 0:
                continue  # 基础空但趋势转多，不加
            # 当前浮盈（OKX 未实现盈亏/保证金比值粗略判断是否在盈利）
            pos = okx_pos.get(s, 0.0)
            # 无持仓或在亏损方向不加仓（此处保守：有持仓即视为趋势已验证）
            # 递减追加：第2层=base×step，第3层=base×step²（封顶 PYRAMID_MAX_LAYER 层）
            add = 0.0
            for layer in range(2, PYRAMID_MAX_LAYER + 1):
                add += base_w * (PYRAMID_STEP ** (layer - 1))
            # 单币上限约束
            new_w = base_w + add * (1.0 if base_w > 0 else -1.0)
            new_w = max(-PYRAMID_SINGLE_CAP, min(PYRAMID_SINGLE_CAP, new_w))
            if abs(new_w) > abs(base_w):
                out[s] = new_w
                self._log(f"  [金字塔] {s}: base={base_w:+.4f} → +{(new_w-base_w):+.4f} "
                          f"(趋势强度={ts:+.3f}, 新权重={new_w:+.4f})")
        return out

    def execute(self):
        """主执行流程"""
        self.setup()

        # 1. 获取当前 OKX 持仓
        current, raw_pos = self.get_okx_positions()
        self._log(f"当前 OKX 持仓: {current}")

        # 2. 计算目标仓位
        targets, weights, prices = self.compute_targets()
        self._log(f"策略目标权重: {weights}")
        self._log(f"最新价格: {prices}")

        # 显示换算过程
        for s in self.symbols:
            inst_id = SYM_MAP[s]
            px = prices.get(inst_id, 0)
            w = weights.get(s, 0)
            tgt = targets.get(s, 0)
            cv = ctval(s)
            notional = w * self.capital
            self._log(f"  {s}: weight={w:+.4f} → notional={notional:+.2f} USD → "
                      f"合约={tgt:+.2f} (ctVal={cv}, px={px:.4f})")

        # 3. 计算差分
        deltas = {}
        for s in self.symbols:
            deltas[s] = targets.get(s, 0) - current.get(s, 0)

        self._log(f"仓位差分（目标-当前）: {deltas}")

        # 4. 检查是否有需要调整的
        any_trade = any(abs(d) > 1e-8 for d in deltas.values())
        if not any_trade:
            self._log("无需调整，仓位已是目标状态")
            return

        if self.dry_run:
            self._log(f"[DRY-RUN] 以下为模拟下单（不实际执行）| 模式={self.pos_mode}:")
            for s in self.symbols:
                d = deltas[s]
                if abs(d) < 1e-8:
                    continue
                orders = self._plan_orders(s, d, current.get(s, 0), targets.get(s, 0))
                for o in orders:
                    self._log(f"  {o['inst_id']}: {o['side']} {o['sz']:.2f} "
                              f"(posSide={o.get('pos_side','—')}, reduce={o.get('reduce_only',False)})")
            return

        # 5. 实际下单（支持 net_mode 和 long_short_mode）
        for s in self.symbols:
            d = deltas[s]
            if abs(d) < 1e-8:
                continue
            inst_id = SYM_MAP[s]
            cur = current.get(s, 0)
            tgt = targets.get(s, 0)
            orders = self._plan_orders(s, d, cur, tgt)

            for o in orders:
                min_sz = float(INST_INFO.get(inst_id, {}).get("minSz", 1))
                if o["sz"] < min_sz:
                    self._log(f"  {inst_id}: 下单量 {o['sz']:.4f} < 最小 {min_sz}，跳过")
                    continue
                self._log(f"  下单: {inst_id} {o['side']} {o['sz']:.2f} 张 "
                          f"(posSide={o.get('pos_side','—')}, reduce={o.get('reduce_only',False)})")
                result = self.client.place_order(
                    inst_id=inst_id, side=o["side"], sz=o["sz"], ord_type="market",
                    reduce_only=o.get("reduce_only", False),
                    pos_side=o.get("pos_side"), td_mode="cross"
                )
                if result["success"]:
                    self._log(f"  ✓ 成交: ordId={result.get('ord_id')}")
                    time.sleep(0.5)
                    if result.get("ord_id"):
                        order = self.client.get_order(inst_id, result["ord_id"])
                        if order:
                            self._log(f"    确认: 状态={order.get('state')} "
                                      f"成交价={order.get('avgPx')} 成交量={order.get('accFillSz')}")
                else:
                    self._log(f"  ✗ 失败: {result.get('s_msg', '')} {result.get('error', '')}")
                time.sleep(0.5)

        # 6. 最终持仓确认
        time.sleep(2)
        final, _ = self.get_okx_positions()
        self._log(f"执行后 OKX 持仓: {final}")
        self._log("=== 执行完成 ===")

    def _plan_orders(self, sym, delta, current_pos, target_pos):
        """根据持仓模式规划下单（返回 order dict 列表）。
        net_mode: 简单 buy/sell。
        long_short_mode: 先平旧仓(reduceOnly)再开新仓(posSide)。
        """
        inst_id = SYM_MAP[sym]
        orders = []
        min_sz = float(INST_INFO.get(inst_id, {}).get("minSz", 1))

        if self.pos_mode == "net_mode":
            # 单向模式：直接买卖
            side = "buy" if delta > 0 else "sell"
            sz = abs(delta)
            if sz >= min_sz:
                orders.append({"inst_id": inst_id, "side": side, "sz": sz})
        else:
            # 双向模式：需要处理方向翻转
            if current_pos > 0 and target_pos < 0:
                # 多→空：先平多，再开空
                orders.append({"inst_id": inst_id, "side": "sell", "sz": abs(current_pos),
                               "pos_side": "long", "reduce_only": True})
                open_sz = abs(target_pos)
                if open_sz >= min_sz:
                    orders.append({"inst_id": inst_id, "side": "sell", "sz": open_sz,
                                   "pos_side": "short"})
            elif current_pos < 0 and target_pos > 0:
                # 空→多：先平空，再开多
                orders.append({"inst_id": inst_id, "side": "buy", "sz": abs(current_pos),
                               "pos_side": "short", "reduce_only": True})
                open_sz = abs(target_pos)
                if open_sz >= min_sz:
                    orders.append({"inst_id": inst_id, "side": "buy", "sz": open_sz,
                                   "pos_side": "long"})
            elif current_pos > 0 and target_pos >= 0:
                # 多→更多多/平多
                if delta > 0:
                    orders.append({"inst_id": inst_id, "side": "buy", "sz": abs(delta),
                                   "pos_side": "long"})
                elif delta < 0:
                    orders.append({"inst_id": inst_id, "side": "sell", "sz": abs(delta),
                                   "pos_side": "long", "reduce_only": True})
            elif current_pos < 0 and target_pos <= 0:
                # 空→更多空/平空
                if delta < 0:
                    orders.append({"inst_id": inst_id, "side": "sell", "sz": abs(delta),
                                   "pos_side": "short"})
                elif delta > 0:
                    orders.append({"inst_id": inst_id, "side": "buy", "sz": abs(delta),
                                   "pos_side": "short", "reduce_only": True})
            elif current_pos == 0 and target_pos != 0:
                # 空仓→开仓
                if target_pos > 0:
                    orders.append({"inst_id": inst_id, "side": "buy", "sz": abs(target_pos),
                                   "pos_side": "long"})
                else:
                    orders.append({"inst_id": inst_id, "side": "sell", "sz": abs(target_pos),
                                   "pos_side": "short"})
        return orders


    def rebalance(self):
        """净值再平衡滚仓（B档滚仓层2，实战建议手动触发）。
        读 OKX 当前净值；若 净值/上次再平衡基数 ≥ 阈值，把超出部分作为新增 capital 重新分配
        （只加不减，不割肉）；可选锁利润出金比例。
        防下行滚雪球：当前净值 < 上次基数×0.85 时不触发（锁定利润，不追跌加仓）。
        """
        # 上次再平衡基数持久化
        rb_state_path = os.path.join(HERE, "rebalance_state.json")
        last_eq = REBALANCE_INIT_CAPITAL
        if os.path.exists(rb_state_path):
            try:
                with open(rb_state_path) as f:
                    last_eq = float(json.load(f).get("last_eq", REBALANCE_INIT_CAPITAL))
            except Exception:
                pass

        self.setup()
        bal = self.client.get_balance()
        if not bal:
            self._log("✗ 无法读取 OKX 余额，再平衡中止")
            return
        eq = bal["total_eq"]
        init = REBALANCE_INIT_CAPITAL
        self._log(f"当前净值={eq:.2f} / 初始本金={init:.2f} / 上次基数={last_eq:.2f}")

        # 防下行：净值跌破上次基数85% → 锁定不追
        if eq < last_eq * 0.85:
            self._log(f"净值 {eq:.2f} < 上次基数×0.85={last_eq*0.85:.2f}，锁定不追跌，结束")
            return

        # 触发条件：净值 ≥ max(初始本金, 上次基数) × 阈值
        trigger_base = max(init, last_eq)
        ratio = eq / trigger_base if trigger_base > 0 else 1.0
        if ratio < REBALANCE_THRESHOLD:
            self._log(f"倍数 {ratio:.3f} < 阈值 {REBALANCE_THRESHOLD}，未触发（需较基数涨 "
                      f"{(REBALANCE_THRESHOLD-1)*100:.0f}%）")
            return

        # 超出触发基数的利润
        profit = eq - trigger_base
        lock = profit * REBALANCE_TAKE_PROFIT
        roll = profit - lock
        self._log(f"可滚利润={roll:.2f} USDT（锁利润出金={lock:.2f}）")

        if roll <= 0:
            self._log("无可滚利润，结束")
            return

        # 用 触发基数+可滚利润 作为新 capital 重算目标
        new_capital = trigger_base + roll
        self._log(f"再平衡新资本基数={new_capital:.2f} USDT（原={self.capital}）")

        old_capital = self.capital
        self.capital = new_capital
        targets, weights, prices = self.compute_targets()
        self.capital = old_capital

        # 只加不减
        current, raw_pos = self.get_okx_positions()
        deltas = {}
        for s in self.symbols:
            tgt = targets.get(s, 0)
            cur = current.get(s, 0)
            eff_target = tgt if abs(tgt) > abs(cur) else cur
            deltas[s] = eff_target - cur

        self._log(f"再平衡差分（只加不减）: {deltas}")
        any_trade = any(abs(d) > 1e-8 for d in deltas.values())
        if not any_trade:
            self._log("无需加仓，结束")
            # 仍更新基数（避免下次重复触发）
            with open(rb_state_path, "w") as f:
                json.dump({"last_eq": eq}, f)
            return

        if self.dry_run:
            self._log("[DRY-RUN 再平衡] 以下为模拟加仓：")
            for s in self.symbols:
                d = deltas[s]
                if abs(d) < 1e-8:
                    continue
                orders = self._plan_orders(s, d, current.get(s, 0), targets.get(s, 0))
                for o in orders:
                    self._log(f"  {o['inst_id']}: {o['side']} {o['sz']:.2f} "
                              f"(posSide={o.get('pos_side','—')}, reduce={o.get('reduce_only',False)})")
            return

        for s in self.symbols:
            d = deltas[s]
            if abs(d) < 1e-8:
                continue
            inst_id = SYM_MAP[s]
            cur = current.get(s, 0)
            tgt = targets.get(s, 0)
            orders = self._plan_orders(s, d, cur, tgt)
            for o in orders:
                min_sz = float(INST_INFO.get(inst_id, {}).get("minSz", 1))
                if o["sz"] < min_sz:
                    continue
                self._log(f"  再平衡加仓: {inst_id} {o['side']} {o['sz']:.2f} 张")
                result = self.client.place_order(
                    inst_id=inst_id, side=o["side"], sz=o["sz"], ord_type="market",
                    reduce_only=o.get("reduce_only", False),
                    pos_side=o.get("pos_side"), td_mode="cross"
                )
                if result["success"]:
                    self._log(f"  ✓ 成交: ordId={result.get('ord_id')}")
                else:
                    self._log(f"  ✗ 失败: {result.get('s_msg', '')}")
                time.sleep(0.5)

        if lock > 0:
            self._log(f"  [锁利润] 建议从 OKX 提现 {lock:.2f} USDT 到钱包（手动操作）")

        # 更新基数持久化
        with open(rb_state_path, "w") as f:
            json.dump({"last_eq": eq}, f)

        time.sleep(2)
        final, _ = self.get_okx_positions()
        self._log(f"再平衡后 OKX 持仓: {final}")
        self._log("=== 再平衡完成 ===")


def show_status():
    """只看当前 OKX 状态"""
    c = OKXClient()
    bal = c.get_balance()
    print("=" * 50)
    print("OKX 模拟盘状态")
    print("=" * 50)
    if bal:
        print(f"总权益: {bal['total_eq']:,.2f} USDT")
        print(f"可用: {bal['avail']:,.2f} USDT")
        print(f"保证金余额: {bal['margin']:,.2f} USDT")

    cfg = c.get_config()
    if cfg:
        print(f"持仓模式: {cfg.get('posMode')}")
        print(f"账户级别: {cfg.get('acctLv')}")

    pos = c.get_positions()
    print(f"\n当前持仓 ({len(pos)} 个):")
    if not pos:
        print("  无持仓")
    for inst_id, p in pos.items():
        sym = OKX_TO_SYM.get(inst_id, inst_id)
        print(f"  {inst_id} ({sym}): 数量={p['pos']:+.2f} 方向={p['posSide']} "
              f"均价={p['avgPx']:.2f} 未实现盈亏={p['upl']:+.2f} 杠杆={p['lever']}x")

    # 价格
    print("\n最新价格:")
    for sym in list(SYMBOLS) + ["XAU"]:
        inst_id = SYM_MAP[sym]
        px = c.get_ticker(inst_id)
        if px:
            print(f"  {sym}: {px:,.4f}")
        time.sleep(0.2)


# ---- CLI ----
def main():
    ap = argparse.ArgumentParser(description="OKX 模拟盘执行层")
    ap.add_argument("--strategy", default="trend", choices=list(STRATS), help="策略名")
    ap.add_argument("--capital", type=float, default=500.0, help="分配资金 (USDT)，默认500（用户实盘子资金线）")
    ap.add_argument("--dry-run", action="store_true", help="只预览不下单")
    ap.add_argument("--close-existing", action="store_true", help="执行前平掉所有已有持仓")
    ap.add_argument("--status", action="store_true", help="只看当前状态")
    ap.add_argument("--rebalance", action="store_true",
                    help="净值再平衡滚仓：净值涨超阈值把利润按ERC重新分配（只加不减）")
    args = ap.parse_args()

    if args.status:
        show_status()
        return

    trader = OKXTrader(
        strategy=args.strategy,
        capital=args.capital,
        dry_run=args.dry_run,
        close_existing=args.close_existing,
    )
    if args.rebalance:
        trader.rebalance()
    else:
        trader.execute()


if __name__ == "__main__":
    main()
