# -*- coding: utf-8 -*-
"""
OKX 模拟盘动态看板（本地 web 服务）
浏览器打开 http://localhost:8790 自动刷新：
- 账户权益 / 持仓盈亏实时表
- AI 盯盘决策记录
- 策略下单记录
"""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timezone

from okx_trader import OKXClient, SYM_MAP, SYMBOLS

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = 8790
client = OKXClient()


def load_jsonl_tail(path, n):
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                out.append(json.loads(line))
            except Exception:
                pass
    return out[-n:][::-1]


def load_text_tail(path, n):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        lines = [l.rstrip() for l in f if l.strip()]
    return lines[-n:][::-1]


def get_state():
    """实时状态：账户 + 持仓 + AI 决策 + 成交"""
    state = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "error": None,
    }
    try:
        bal = client.get_balance() or {}
        state["equity"] = bal.get("total_eq", 0)
        state["margin"] = bal.get("margin", 0)
        state["avail"] = bal.get("avail", 0)
    except Exception as e:
        state["error"] = f"账户查询失败: {e}"

    # 持仓明细
    positions = []
    try:
        res = client.request("GET", "/api/v5/account/positions?instType=SWAP")
        if res.get("code") == "0":
            for p in res.get("data", []):
                pos = float(p.get("pos", 0) or 0)
                if pos == 0:
                    continue
                positions.append({
                    "inst": p.get("instId", ""),
                    "side": p.get("posSide", "long"),
                    "pos": pos,
                    "avgPx": float(p.get("avgPx", 0) or 0),
                    "markPx": float(p.get("markPx", 0) or 0),
                    "upl": float(p.get("upl", 0) or 0),
                    "uplPct": float(p.get("uplRatio", 0) or 0) * 100,
                    "notional": abs(float(p.get("notionalUsd", 0) or 0)),
                    "lever": p.get("lever", "-"),
                    "margin": float(p.get("margin", 0) or 0),
                    "liqPx": p.get("liqPx") or "-",
                })
    except Exception as e:
        state["error"] = f"持仓查询失败: {e}"
    positions.sort(key=lambda x: -x["notional"])
    state["positions"] = positions
    state["total_upl"] = round(sum(p["upl"] for p in positions), 4)

    # AI 决策记录
    state["decisions"] = load_jsonl_tail(
        os.path.join(HERE, "ai_monitor_log.jsonl"), 40
    )

    # 策略成交记录
    state["trades"] = load_text_tail(
        os.path.join(HERE, "okx_trades_trend.jsonl"), 25
    )
    return state


HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>EV 永续模拟盘 · 动态看板</title>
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
.bar { width: 60px; height: 6px; background: var(--border); border-radius: 3px;
  display: inline-block; vertical-align: middle; overflow: hidden; }
.bar > i { display: block; height: 100%; background: var(--accent); }
.footer { color: var(--dim); font-size: 11px; text-align: center; }
.dim { color: var(--dim); }
.center { text-align: center; }
.flash { animation: flash 1.1s ease; }
@keyframes flash {
  0% { background: rgba(240,185,11,.22); }
  100% { background: transparent; }
}
.flash-up { animation: flashUp 1.1s ease; }
.flash-down { animation: flashDown 1.1s ease; }
@keyframes flashUp { 0%{background:rgba(246,70,93,.28)} 100%{background:transparent} }
@keyframes flashDown { 0%{background:rgba(46,189,133,.28)} 100%{background:transparent} }
</style>
</head>
<body>
<h1>EV 永续模拟盘 · OKX 实时看板</h1>

<div class="cards" id="cards"></div>

<div class="panel">
  <h2>持仓明细 (OKX SWAP)</h2>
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
  <h2>AI 盯盘决策记录</h2>
  <div style="overflow-x:auto"><table id="aiTable">
    <thead><tr>
      <th class="l">时间</th><th class="l">币种</th><th class="l">动作</th>
      <th class="l">方向</th><th>仓位%</th><th>信心</th><th class="l">理由</th>
    </tr></thead>
    <tbody></tbody>
  </table></div>
</div>

<div class="panel">
  <h2>策略下单记录 (trend)</h2>
  <div id="trades" style="padding:8px 14px;max-height:220px;overflow:auto;
       font-size:12px;line-height:1.7;color:var(--dim)"></div>
</div>

<div class="footer" id="footer"></div>

<script>
const UP='#f6465d', DOWN='#2ebd85';
const prev = {};   // 记录上次值，用于变动高亮
let lastTs = Date.now();
let lastState = null;

function fmt(v,d=2){ if(v==null||v==='')return '-';return Number(v).toLocaleString('en-US',
  {minimumFractionDigits:d,maximumFractionDigits:d}); }
function esc(s){ if(s==null)return '';return String(s).replace(/[<>&]/g,
  c=>({'<':'&lt;','>':'&gt;','&':'&amp;'}[c])); }
function trunc(s,n){ s=esc(s); return s.length>n?s.slice(0,n)+'…':s; }
// 值变化时返回对应 flash 类，否则空
function fl(key, val){
  if(prev[key]!==undefined && Math.abs((prev[key]||0)-(val||0))>1e-9){
    return val>prev[key]?'flash-up':'flash-down';
  }
  return '';
}

function render(s){
  lastTs = Date.now();
  // cards —— 只在值变化时高亮
  const uplCls = s.total_upl>=0?'up':'down';
  const eqF = fl('equity', s.equity);
  const uplF = s.total_upl>=0?'flash-up':'flash-down';
  const uplChanged = prev.total_upl!==undefined && Math.abs((prev.total_upl||0)-(s.total_upl||0))>1e-9;
  document.getElementById('cards').innerHTML =
    `<div class="card ${eqF}"><div class="label">账户权益</div>
       <div class="val">${fmt(s.equity)} <span class="dim" style="font-size:12px">USDT</span></div></div>
     <div class="card"><div class="label">可用保证金</div>
       <div class="val">${fmt(s.avail)}</div></div>
     <div class="card"><div class="label">已用保证金</div>
       <div class="val">${fmt(s.margin)}</div></div>
     <div class="card ${uplChanged?uplF:''}"><div class="label">未实现盈亏</div>
       <div class="val ${uplCls}">${(s.total_upl>=0?'+':'')}${fmt(s.total_upl)}</div></div>
     <div class="card"><div class="label">持仓数</div>
       <div class="val">${s.positions.length}</div></div>`;

  // positions —— 逐行更新，保留滚动位置与文本选择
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
      // 首列左对齐，其余右对齐
      tr.innerHTML = '<td class="l"></td><td class="l"></td>' +
        cells.slice(2).map(()=>'<td></td>').join('');
      pt.appendChild(tr);
    }
    const tds = tr.children;
    cells.forEach((txt,i)=>{
      if(tds[i] && tds[i].innerHTML !== txt){
        tds[i].innerHTML = txt;
        // 盯盘数据变化才高亮：标记价/盈亏/盈亏%/名义/保证金
        if([4,8,9,5,6].includes(i)){
          const prevVal = prev['pos_'+p.inst+'_'+i];
          if(prevVal!==undefined && prevVal!==txt){
            const cv = parseFloat(txt.replace(/[^\d.\-]/g,''))||0;
            tds[i].className = (tds[i].className||'').replace(/\s*flash-\w+/g,'');
            void tds[i].offsetWidth; // 重启动画
            tds[i].classList.add(cv>=prevVal?'flash-up':'flash-down');
          }
        }
      }
    });
    // 方向颜色
    tds[1].className = 'l '+(p.side==='long'?'up':'down');
    // 盈亏列颜色
    tds[8].className = (tds[8].className||'').replace(/\s*up\s*|\s*down\s*/g,'')+
      (p.upl>=0?' up':' down');
  });
  // 删除已平仓的行
  Array.from(pt.querySelectorAll('tr[data-inst]')).forEach(tr=>{
    if(!seen.has(tr.dataset.inst)) tr.remove();
  });
  if(!s.positions.length && !pt.children.length){
    pt.innerHTML = `<tr><td colspan="11" class="center dim" style="padding:16px">无持仓</td></tr>`;
  }

  // AI decisions
  const at = document.querySelector('#aiTable tbody');
  const lastAiKey = s.decisions[0] ? s.decisions[0].ts : '';
  if(!s.decisions.length){
    at.innerHTML = `<tr><td colspan="7" class="center dim" style="padding:16px">暂无 AI 决策</td></tr>`;
  } else if(prev.lastAi !== lastAiKey){
    at.innerHTML = s.decisions.map(d=>{
      const a=(d.action||'hold').toLowerCase();
      const cls = (a==='open'||a==='add')?'b-open':(a==='reduce'||a==='close')?'b-reduce':'b-hold';
      const cn = {open:'开仓',add:'加仓',reduce:'减仓',close:'平仓',hold:'持有'}[a]||a;
      const dirCls = d.direction==='short'?'down':'up';
      const dir = d.direction==='long'?'多':'空';
      const conf = d.confidence||0;
      const t = (d.ts||'').replace('T',' ').slice(5,19);
      return `<tr>
        <td class="l dim">${t}</td>
        <td class="l"><b>${esc(d.symbol)}</b></td>
        <td class="l"><span class="badge ${cls}">${cn}</span></td>
        <td class="l"><span class="${dirCls}">${dir}</span></td>
        <td>${fmt(d.size_pct,1)}%</td>
        <td><span class="bar"><i style="width:${conf}%"></i></span> ${conf}</td>
        <td class="l dim" style="max-width:420px;overflow:hidden;text-overflow:ellipsis;
             white-space:nowrap">${trunc(d.reason,90)}</td>
      </tr>`;
    }).join('');
  }
  prev.lastAi = lastAiKey;

  // trades —— 保留滚动位置
  const trEl = document.getElementById('trades');
  const scTop = trEl.scrollTop;
  if(!s.trades.length){
    trEl.innerHTML = '<span class="dim">无成交记录</span>';
  } else {
    trEl.innerHTML = s.trades.map(t=>{
      let color = 'var(--dim)';
      if(t.includes('✓')||t.includes('成交')) color = UP;
      else if(t.includes('✗')||t.includes('失败')) color = DOWN;
      return `<div style="color:${color}">${esc(t)}</div>`;
    }).join('');
    trEl.scrollTop = scTop;
  }

  // 存值供下次对比
  prev.equity = s.equity;
  prev.total_upl = s.total_upl;
  lastState = s;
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
    document.getElementById('footer').innerHTML = `<span style="color:var(--up)">获取失败: ${esc(String(e))}</span>`;
  }
}
refresh();
setInterval(refresh, 5000);       // 每 5 秒拉数据
setInterval(()=>{                // 每秒更新「N 秒前」计时
  if(lastState) tickFooter(lastState);
}, 1000);
</script>
</body>
</html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a, **k):
        pass

    def do_GET(self):
        if self.path.startswith("/api/state"):
            try:
                state = get_state()
                body = json.dumps(state, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            except Exception as e:
                self.send_response(500)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(str(e).encode("utf-8"))
        else:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(HTML.encode("utf-8"))


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"看板服务已启动: http://localhost:{PORT}")
    print("浏览器打开上面的地址即可查看。按 Ctrl+C 停止。")
    srv.serve_forever()


if __name__ == "__main__":
    main()
