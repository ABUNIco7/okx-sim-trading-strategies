#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OKX 美股永续 Agent · 动态看板服务

和 EV 永续看板 (localhost:8790) 同款风格:
  - 深色主题, 卡片 + 持仓明细表 + Agent 调仓记录 + OKX 成交流水
  - 前端每 5 秒拉 /api/state 局部刷新(带变动高亮动画)

数据来源:
  - OKX V5 API (模拟盘): 账户余额 / SWAP 持仓 / 最近成交
  - 本地 okx_trades.jsonl: Agent 调仓决策日志

启动: python okx_dashboard.py  (默认端口 8791)
凭据: 环境变量 OKX_API_KEY/OKX_API_SECRET/OKX_PASSPHRASE,
      缺省时回退读同目录 okx_creds.json
"""
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import okx_client as okx  # noqa: E402

BASE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("OKX_DASH_PORT", "8791"))
TRADES_FILE = os.path.join(BASE, "okx_trades.jsonl")
CREDS_FILE = os.path.join(BASE, "okx_creds.json")
CACHE_TTL = 3.0  # 秒, 防止前端高频轮询打爆 API

_lock = threading.Lock()
_cache = {"t": 0.0, "state": None}


def _load_creds():
    if os.environ.get("OKX_API_KEY"):
        return
    if os.path.exists(CREDS_FILE):
        try:
            with open(CREDS_FILE, "r", encoding="utf-8") as f:
                c = json.load(f)
            os.environ.setdefault("OKX_API_KEY", c.get("key", ""))
            os.environ.setdefault("OKX_API_SECRET", c.get("secret", ""))
            os.environ.setdefault("OKX_PASSPHRASE", c.get("passphrase", ""))
        except Exception:
            pass


def _fmt_ts(iso):
    return iso.replace("T", " ").split(".")[0]


def _load_trades(limit=80):
    out = []
    if not os.path.exists(TRADES_FILE):
        return out
    try:
        with open(TRADES_FILE, "r", encoding="utf-8") as f:
            lines = f.readlines()
        for line in lines[-limit:]:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            out.append({
                "ts": _fmt_ts(d.get("ts", "")),
                "ticker": d.get("ticker", d.get("inst_id", "")),
                "action": d.get("action", ""),
                "qty": d.get("qty", 0),
                "price": d.get("price", 0),
                "detail": d.get("detail", ""),
            })
    except Exception:
        pass
    out.reverse()  # 最新在前
    return out


def build_state():
    """拉取 OKX 账户/持仓/成交 + 本地调仓日志, 组装前端 state JSON."""
    state = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "equity": 0, "avail": 0, "margin": 0, "total_upl": 0,
        "positions": [], "trades": [], "fills": [], "error": None,
    }
    err = []

    # ── 账户余额 ──
    try:
        bal = okx.get_balance()
        if bal.get("code") == "0" and bal.get("data"):
            d = bal["data"][0]
            state["equity"] = float(d.get("totalEq", 0))
            for det in d.get("details", []):
                if det.get("ccy") == "USDT":
                    try:
                        state["avail"] = float(det.get("availBal", 0) or 0)
                    except (TypeError, ValueError):
                        pass
        else:
            err.append(f"余额接口: {str(bal.get('msg', bal.get('code')))[:120]}")
    except Exception as e:
        err.append(f"余额异常: {e}")

    # ── SWAP 持仓 ──
    try:
        poss = okx.get_positions("SWAP")
        for p in poss:
            try:
                pos = float(p.get("pos", 0))
            except (TypeError, ValueError):
                pos = 0
            if pos == 0:
                continue
            upl = float(p.get("upl", 0) or 0)
            mgn = float(p.get("margin", 0) or 0)
            state["positions"].append({
                "inst": p.get("instId", ""),
                "ticker": p.get("instId", "").replace("-USDT-SWAP", ""),
                "side": "long" if pos > 0 else "short",
                "pos": abs(pos),
                "avgPx": float(p.get("avgPx", 0) or 0),
                "markPx": float(p.get("markPx", 0) or 0),
                "notional": float(p.get("notionalUsd", 0) or 0),
                "margin": mgn,
                "lever": p.get("lever", "-"),
                "upl": upl,
                "uplPct": float(p.get("uplRatio", 0) or 0) * 100,
                "liqPx": p.get("liqPx", "-"),
            })
            state["total_upl"] += upl
            state["margin"] += mgn
        # 按未实现盈亏从高到低排
        state["positions"].sort(key=lambda x: x["upl"], reverse=True)
    except Exception as e:
        err.append(f"持仓异常: {e}")

    # ── 本地调仓日志 ──
    state["trades"] = _load_trades()

    # ── OKX 最近成交 ──
    try:
        fills = okx.get_fills("SWAP", limit=30)
        for f in fills:
            try:
                fee = float(f.get("fee", 0) or 0)
            except (TypeError, ValueError):
                fee = 0
            state["fills"].append({
                "ts": time.strftime(
                    "%m-%d %H:%M:%S",
                    time.localtime(int(f.get("fillTime", 0)) / 1000),
                ) if f.get("fillTime") else "-",
                "inst": f.get("instId", ""),
                "side": f.get("side", ""),
                "qty": float(f.get("sz", 0) or 0),
                "price": float(f.get("fillPx", 0) or 0),
                "fee": fee,
            })
    except Exception as e:
        err.append(f"成交异常: {e}")

    state["error"] = " | ".join(err) if err else None
    return state


def get_state():
    """带缓存的 state 获取(线程安全)."""
    now = time.time()
    with _lock:
        if _cache["state"] is not None and now - _cache["t"] < CACHE_TTL:
            return _cache["state"]
    st = build_state()
    with _lock:
        _cache["t"] = time.time()
        _cache["state"] = st
    return st


HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>OKX 美股永续 Agent · 动态看板</title>
<style>
:root {
  --bg: #0b0e16;
  --card: #141926;
  --border: #232a3d;
  --txt: #e7eaf3;
  --dim: #8b94a8;
  --up: #f6465d;
  --down: #2ebd85;
  --accent: #f0b90b;
}
* { box-sizing: border-box; margin: 0; padding: 0; }
body {
  background: var(--bg); color: var(--txt);
  font-family: 'SF Mono','Consolas','Microsoft YaHei',monospace;
  padding: 18px; font-size: 13px;
}
h1 { font-size: 17px; color: var(--accent); margin-bottom: 14px; }
.cards { display: flex; gap: 12px; margin-bottom: 16px; flex-wrap: wrap; }
.card {
  background: var(--card); border: 1px solid var(--border);
  border-radius: 8px; padding: 12px 16px; min-width: 150px;
}
.card .label { color: var(--dim); font-size: 11px; margin-bottom: 4px; }
.card .val { font-size: 19px; font-weight: 600; }
.up { color: var(--up); }
.down { color: var(--down); }
.panel { background: var(--card); border: 1px solid var(--border);
  border-radius: 8px; margin-bottom: 16px; overflow: hidden; }
.panel h2 { font-size: 13px; padding: 10px 14px; border-bottom: 1px solid var(--border);
  color: var(--accent); background: #0f131d; }
table { width: 100%; border-collapse: collapse; }
th, td { padding: 7px 10px; text-align: right; border-bottom: 1px solid var(--border); }
th { color: var(--dim); font-weight: 500; font-size: 11px; text-transform: uppercase; }
td.l, th.l { text-align: left; }
.badge { padding: 2px 7px; border-radius: 3px; font-size: 11px; font-weight: 600; }
.b-open, .b-add { background: rgba(246,70,93,.15); color: var(--up); }
.b-reduce, .b-close { background: rgba(46,189,133,.15); color: var(--down); }
.b-hold { background: rgba(139,148,168,.15); color: var(--dim); }
.footer { color: var(--dim); font-size: 11px; text-align: center; }
.dim { color: var(--dim); }
.center { text-align: center; }
.flash-up { animation: flashUp 1.1s ease; }
.flash-down { animation: flashDown 1.1s ease; }
@keyframes flashUp { 0%{background:rgba(246,70,93,.28)} 100%{background:transparent} }
@keyframes flashDown { 0%{background:rgba(46,189,133,.28)} 100%{background:transparent} }
.scrollbox { max-height: 240px; overflow: auto; }
</style>
</head>
<body>
<h1>OKX 美股永续 Agent · 实时看板 (模拟盘)</h1>

<div class="cards" id="cards"></div>

<div class="panel">
  <h2>持仓明细 (OKX SWAP · EMA 动量策略)</h2>
  <div style="overflow-x:auto"><table id="posTable">
    <thead><tr>
      <th class="l">合约</th><th class="l">方向</th><th>数量</th><th>均费</th>
      <th>标记价</th><th>名义(USDT)</th><th>保证金</th><th>杠杆</th>
      <th>未实现盈亏</th><th>盈亏%</th><th>强平价</th>
    </tr></thead>
    <tbody></tbody>
  </table></div>
</div>

<div class="panel">
  <h2>Agent 调仓记录 (okx_trades.jsonl)</h2>
  <div class="scrollbox" style="overflow-x:auto"><table id="tradesTable">
    <thead><tr>
      <th class="l">时间</th><th class="l">标的</th><th class="l">动作</th>
      <th>数量</th><th>价格</th><th class="l">说明</th>
    </tr></thead>
    <tbody></tbody>
  </table></div>
</div>

<div class="panel">
  <h2>OKX 最近成交 (模拟盘 fills)</h2>
  <div class="scrollbox" style="overflow-x:auto"><table id="fillsTable">
    <thead><tr>
      <th class="l">时间</th><th class="l">合约</th><th class="l">方向</th>
      <th>数量</th><th>成交价</th><th>手续费</th>
    </tr></thead>
    <tbody></tbody>
  </table></div>
</div>

<div class="footer" id="footer"></div>

<script>
const prev = {};
let lastTs = Date.now();

function fmt(v,d=2){ if(v==null||v==='')return '-';
  return Number(v).toLocaleString('en-US',
  {minimumFractionDigits:d,maximumFractionDigits:d}); }
function esc(s){ if(s==null)return '';return String(s).replace(/[<>&]/g,
  c=>({'<':'&lt;','>':'&gt;','&':'&amp;'}[c])); }
function trunc(s,n){ s=esc(s); return s.length>n?s.slice(0,n)+'…':s; }
function fl(key,val){
  if(prev[key]!==undefined && Math.abs((prev[key]||0)-(val||0))>1e-9){
    return val>prev[key]?'flash-up':'flash-down';
  }
  return '';
}

function render(s){
  lastTs = Date.now();
  // cards
  const uplCls = s.total_upl>=0?'up':'down';
  const eqF = fl('equity', s.equity);
  const uplChanged = prev.total_upl!==undefined &&
    Math.abs((prev.total_upl||0)-(s.total_upl||0))>1e-9;
  document.getElementById('cards').innerHTML =
    `<div class="card ${eqF}"><div class="label">账户权益</div>
       <div class="val">${fmt(s.equity)} <span class="dim" style="font-size:12px">USDT</span></div></div>
     <div class="card"><div class="label">可用保证金</div>
       <div class="val">${fmt(s.avail)}</div></div>
     <div class="card"><div class="label">已用保证金</div>
       <div class="val">${fmt(s.margin)}</div></div>
     <div class="card ${uplChanged?(s.total_upl>=0?'flash-up':'flash-down'):''}"><div class="label">未实现盈亏</div>
       <div class="val ${uplCls}">${(s.total_upl>=0?'+':'')}${fmt(s.total_upl)}</div></div>
     <div class="card"><div class="label">持仓数</div>
       <div class="val">${s.positions.length}</div></div>`;

  // positions
  const pt = document.querySelector('#posTable tbody');
  const seen = new Set();
  s.positions.forEach(p=>{
    seen.add(p.inst);
    let tr = pt.querySelector(`tr[data-inst="${p.inst}"]`);
    const cells = [
      `<b>${esc(p.inst)}</b>`, p.side==='long'?'多':'空', fmt(p.pos,4), fmt(p.avgPx,4),
      fmt(p.markPx,4), fmt(p.notional,0), fmt(p.margin,2), esc(p.lever)+'x',
      (p.upl>=0?'+':'')+fmt(p.upl,4), (p.uplPct>=0?'+':'')+fmt(p.uplPct,2)+'%', esc(p.liqPx),
    ];
    if(!tr){
      tr = document.createElement('tr');
      tr.dataset.inst = p.inst;
      tr.innerHTML = '<td class="l"></td><td class="l"></td>' +
        cells.slice(2).map(()=>'<td></td>').join('');
      pt.appendChild(tr);
    }
    const tds = tr.children;
    cells.forEach((txt,i)=>{
      if(tds[i] && tds[i].innerHTML !== txt){
        tds[i].innerHTML = txt;
        if([4,8,9,5,6].includes(i)){
          const prevVal = prev['pos_'+p.inst+'_'+i];
          if(prevVal!==undefined && prevVal!==txt){
            const cv = parseFloat(txt.replace(/[^\d.\-]/g,''))||0;
            tds[i].className = (tds[i].className||'').replace(/\s*flash-\w+/g,'');
            void tds[i].offsetWidth;
            tds[i].classList.add(cv>=prevVal?'flash-up':'flash-down');
          }
        }
      }
    });
    tds[1].className = 'l '+(p.side==='long'?'up':'down');
    tds[8].className = (tds[8].className||'').replace(/\s*up\s*|\s*down\s*/g,'')+
      (p.upl>=0?' up':' down');
  });
  Array.from(pt.querySelectorAll('tr[data-inst]')).forEach(tr=>{
    if(!seen.has(tr.dataset.inst)) tr.remove();
  });
  if(!s.positions.length && !pt.children.length){
    pt.innerHTML = `<tr><td colspan="11" class="center dim" style="padding:16px">无持仓</td></tr>`;
  }

  // agent trades
  const tt = document.querySelector('#tradesTable tbody');
  const lastTk = s.trades[0] ? s.trades[0].ts+s.trades[0].ticker+s.trades[0].detail : '';
  if(!s.trades.length){
    tt.innerHTML = `<tr><td colspan="6" class="center dim" style="padding:16px">暂无调仓记录</td></tr>`;
  } else if(prev.lastTk !== lastTk){
    tt.innerHTML = s.trades.map(t=>{
      const buy = (t.action||'').toUpperCase().startsWith('BUY');
      const cls = buy?'b-open':'b-reduce';
      const cn = buy?'开多':'平多';
      return `<tr>
        <td class="l dim">${esc(t.ts)}</td>
        <td class="l"><b>${esc(t.ticker)}</b></td>
        <td class="l"><span class="badge ${cls}">${cn}</span></td>
        <td>${fmt(t.qty,4)}</td>
        <td>${fmt(t.price,2)}</td>
        <td class="l dim" style="max-width:420px;overflow:hidden;text-overflow:ellipsis;
             white-space:nowrap">${trunc(t.detail,90)}</td>
      </tr>`;
    }).join('');
  }
  prev.lastTk = lastTk;

  // fills
  const ft = document.querySelector('#fillsTable tbody');
  const lastFk = s.fills[0] ? s.fills[0].ts+s.fills[0].inst : '';
  if(!s.fills.length){
    ft.innerHTML = `<tr><td colspan="6" class="center dim" style="padding:16px">暂无成交</td></tr>`;
  } else if(prev.lastFk !== lastFk){
    ft.innerHTML = s.fills.map(f=>{
      const buy = f.side==='buy';
      return `<tr>
        <td class="l dim">${esc(f.ts)}</td>
        <td class="l"><b>${esc(f.inst)}</b></td>
        <td class="l ${buy?'up':'down'}">${buy?'买入':'卖出'}</td>
        <td>${fmt(f.qty,4)}</td>
        <td>${fmt(f.price,2)}</td>
        <td class="dim">${fmt(f.fee,4)}</td>
      </tr>`;
    }).join('');
  }
  prev.lastFk = lastFk;

  prev.equity = s.equity;
  prev.total_upl = s.total_upl;
  s.positions.forEach(p=>{
    prev['pos_'+p.inst+'_4'] = fmt(p.markPx,4);
    prev['pos_'+p.inst+'_5'] = fmt(p.notional,0);
    prev['pos_'+p.inst+'_6'] = fmt(p.margin,2);
    prev['pos_'+p.inst+'_8'] = (p.upl>=0?'+':'')+fmt(p.upl,4);
    prev['pos_'+p.inst+'_9'] = (p.uplPct>=0?'+':'')+fmt(p.uplPct,2)+'%';
  });

  tickFooter(s);
}

function tickFooter(s){
  const ago = Math.floor((Date.now()-lastTs)/1000);
  document.getElementById('footer').innerHTML =
    `最后更新: <b>${s.ts}</b> · ${ago} 秒前 · `+
    (s.error?`<span style="color:var(--up)">⚠ ${esc(s.error)}</span>`:'<span style="color:var(--down)">数据正常</span>')+
    ` · 每 5 秒拉取（局部更新，不刷整页）`;
}

async function refresh(){
  try{
    const r = await fetch('/api/state?'+Date.now());
    const s = await r.json();
    render(s);
  }catch(e){
    document.getElementById('footer').innerHTML =
      `<span style="color:var(--up)">获取失败: ${esc(String(e))}</span>`;
  }
}
refresh();
setInterval(refresh, 5000);
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # 静默访问日志
        pass

    def _send(self, code, ctype, body):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/" or path == "/index.html":
            self._send(200, "text/html; charset=utf-8", HTML.encode("utf-8"))
        elif path == "/api/state":
            try:
                st = get_state()
                self._send(200, "application/json; charset=utf-8",
                           json.dumps(st, ensure_ascii=False).encode("utf-8"))
            except Exception as e:
                self._send(500, "application/json; charset=utf-8",
                           json.dumps({"error": str(e)}).encode("utf-8"))
        else:
            self._send(404, "text/plain; charset=utf-8", b"not found")


def main():
    _load_creds()
    if not os.environ.get("OKX_API_KEY"):
        print("ERROR: OKX credentials missing (env or okx_creds.json)", flush=True)
        sys.exit(1)
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"OKX Agent dashboard running at http://localhost:{PORT}/", flush=True)
    # 异步预热, 不阻塞端口绑定
    threading.Thread(target=get_state, daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
