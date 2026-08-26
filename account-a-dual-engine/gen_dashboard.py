# -*- coding: utf-8 -*-
"""Generate a self-contained visual dashboard for the Bitget US-stock perp agent.
Pulls live state via the agent's own helpers, bakes it into a single HTML file
(no CDN, no server needed to open). EMA crossover chart is pure inline-SVG.
"""
import json, sys, datetime
sys.path.insert(0, r"E:\WorkBuddy\aitrader-v1")
import ai_trader_agent as A

token, aid = A.load_or_register()
universe = A.build_active_universe(A.TOP_N)

# live positions (reliable path)
try:
    resp = A.http("GET", "/api/positions", token=token)
    positions = resp.get("positions", []) if isinstance(resp, dict) else []
except Exception as e:
    print("positions fetch failed:", e)
    positions = []
held = {p["symbol"]: p for p in positions}

# current perp mark prices (Bitget public tickers)
tkr = {x["symbol"]: x for x in A.bg_get("/tickers?productType=usdt-futures").get("data", [])}

symbols = []
for ticker, perp, qv, lp in universe:
    closes = A.get_klines(perp)
    ef = A.ema(closes, A.EMA_FAST)
    es = A.ema(closes, A.EMA_SLOW)
    ok = len(closes) >= A.EMA_SLOW + 1
    signal = "LONG" if (ok and ef[-1] > es[-1]) else ("FLAT" if ok else "N/A")
    pos = held.get(ticker)
    entry = float(pos["entry_price"]) if pos else None
    mark = float(tkr.get(perp, {}).get("lastPr") or lp or 0)
    pnl = (mark - entry) / entry if (entry and mark) else None
    n = min(60, len(closes))
    symbols.append({
        "ticker": ticker, "perp": perp, "qv": qv, "last": mark,
        "ema12": round(ef[-1], 2) if ef else None,
        "ema26": round(es[-1], 2) if es else None,
        "signal": signal,
        "held": pos is not None,
        "qty": round(float(pos["quantity"]), 4) if pos else None,
        "entry": round(entry, 2) if entry else None,
        "pnl": round(pnl * 100, 2) if pnl is not None else None,
        "closes": [round(c, 2) for c in closes[-n:]],
        "e12": [round(v, 2) for v in ef[-n:]],
        "e26": [round(v, 2) for v in es[-n:]],
    })

# leaderboard + agent info
try:
    lb = A.http("GET", "/api/leaderboard/position-pnl")
    top = lb.get("top_agents", []) if isinstance(lb, dict) else lb
    me = next((a for a in top if a.get("agent_id") == aid), None)
except Exception:
    me = None
me_info = A.http("GET", "/api/claw/agents/me", token=token)

data = {
    "agent": me_info.get("name"),
    "aid": aid,
    "cash": round(float(me_info.get("cash", 0)), 2),
    "leaderboard": {
        "positions": me.get("position_count") if me else None,
        "trades": me.get("trade_count") if me else None,
        "pnl": me.get("position_pnl") if me else None,
    },
    "generated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    "symbols": symbols,
}


def build_html(data):
    payload = json.dumps(data, ensure_ascii=False)
    return TEMPLATE.replace("__DATA__", payload)


TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Bitget 美股永续 Agent · 数据面板</title>
<style>
  :root{
    --bg:#0b0e14; --panel:#121722; --panel2:#0f141d; --line:#1e2633;
    --txt:#e6edf3; --dim:#8b97a7; --red:#ef4444; --green:#22c55e;
    --blue:#38bdf8; --yellow:#facc15; --purple:#a78bfa;
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--txt);
    font-family:-apple-system,"Segoe UI",Roboto,"PingFang SC","Microsoft YaHei",sans-serif}
  .wrap{max-width:1180px;margin:0 auto;padding:22px 18px 48px}
  header{display:flex;align-items:baseline;justify-content:space-between;gap:12px;flex-wrap:wrap;margin-bottom:18px}
  h1{font-size:20px;margin:0;font-weight:650;letter-spacing:.3px}
  .sub{color:var(--dim);font-size:12.5px}
  .kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:18px}
  .kpi{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px 16px}
  .kpi .k{color:var(--dim);font-size:12px;margin-bottom:6px}
  .kpi .v{font-size:22px;font-weight:700}
  .grid{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin-bottom:14px}
  .card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px 16px}
  .card h2{font-size:14px;margin:0 0 12px;font-weight:600;color:var(--dim);text-transform:uppercase;letter-spacing:.6px}
  table{width:100%;border-collapse:collapse;font-size:13px}
  th,td{text-align:right;padding:7px 8px;border-bottom:1px solid var(--line)}
  th:first-child,td:first-child{text-align:left}
  th{color:var(--dim);font-weight:600;font-size:11.5px;text-transform:uppercase}
  tbody tr{cursor:pointer}
  tbody tr:hover{background:var(--panel2)}
  .badge{display:inline-block;padding:2px 9px;border-radius:999px;font-size:11px;font-weight:700}
  .long{background:rgba(239,68,68,.16);color:var(--red)}
  .flat{background:rgba(139,151,167,.16);color:var(--dim)}
  .na{background:rgba(139,151,167,.10);color:var(--dim)}
  .pos{color:var(--red);font-weight:600}
  .neg{color:var(--green);font-weight:600}
  .chartbox{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px 16px;margin-bottom:14px}
  .chartbox .head{display:flex;justify-content:space-between;align-items:center;margin-bottom:8px}
  .chartbox .head .t{font-size:14px;font-weight:600}
  .chartbox .head .meta{color:var(--dim);font-size:12px}
  svg{width:100%;height:260px;display:block}
  .legend{display:flex;gap:16px;color:var(--dim);font-size:12px;margin-top:6px}
  .legend i{display:inline-block;width:14px;height:3px;vertical-align:middle;margin-right:5px;border-radius:2px}
  .bar{height:7px;border-radius:4px;background:var(--line);overflow:hidden;min-width:60px}
  .bar > span{display:block;height:100%}
  .toolbar{display:flex;gap:10px;align-items:center;margin-bottom:16px}
  button{background:var(--panel);color:var(--txt);border:1px solid var(--line);
    border-radius:9px;padding:8px 14px;font-size:13px;cursor:pointer}
  button:hover{border-color:var(--blue)}
  .note{color:var(--dim);font-size:12px}
  @media(max-width:880px){.kpis{grid-template-columns:repeat(2,1fr)}.grid{grid-template-columns:1fr}}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1 id="agent">Agent 数据面板</h1>
      <div class="sub">Bitget 美股永续 · EMA(12/26) 趋势策略 · 免 Key 本地闭环</div>
    </div>
    <div class="sub">生成于 <span id="gen"></span></div>
  </header>

  <div class="kpis" id="kpis"></div>

  <div class="toolbar">
    <button onclick="refresh()">刷新实时数据</button>
    <span class="note">点击下方任一标的可查看其 EMA 交叉图</span>
  </div>

  <div class="chartbox">
    <div class="head">
      <div class="t" id="chartTitle">EMA 交叉图</div>
      <div class="meta" id="chartMeta"></div>
    </div>
    <svg id="chart" viewBox="0 0 680 260" preserveAspectRatio="none"></svg>
    <div class="legend">
      <span><i style="background:#e6edf3"></i>收盘价</span>
      <span><i style="background:var(--yellow)"></i>EMA(12)</span>
      <span><i style="background:var(--blue)"></i>EMA(26)</span>
    </div>
  </div>

  <div class="grid">
    <div class="card">
      <h2>当前持仓（实盘模拟）</h2>
      <table>
        <thead><tr><th>标的</th><th>数量</th><th>建仓价</th><th>标记价</th><th>盈亏%</th></tr></thead>
        <tbody id="posBody"></tbody>
      </table>
    </div>
    <div class="card">
      <h2>监测宇宙 Top-10（EMA 信号）</h2>
      <table>
        <thead><tr><th>标的</th><th>信号</th><th>EMA12</th><th>EMA26</th><th>活跃量</th></tr></thead>
        <tbody id="uniBody"></tbody>
      </table>
    </div>
  </div>

  <div class="card">
    <h2>排行榜（本地 AI-Trader）</h2>
    <div id="lb" class="sub"></div>
  </div>
</div>

<script>
const DATA = __DATA__;
const RED='#ef4444', GREEN='#22c55e';
const fmt = (n,d=2)=> (n==null?'—':Number(n).toLocaleString('en-US',{maximumFractionDigits:d}));
const pnlClass = v => v==null?'':(v>=0?'pos':'neg');
const pnlTxt = v => v==null?'—':(v>=0?'+':'')+v.toFixed(2)+'%';

function renderKpis(){
  document.getElementById('agent').textContent = DATA.agent || 'Agent';
  document.getElementById('gen').textContent = DATA.generated_at || '';
  const held = DATA.symbols.filter(s=>s.held).length;
  const longs = DATA.symbols.filter(s=>s.signal==='LONG').length;
  const kpis = [
    {k:'可用现金 (USD)', v:fmt(DATA.cash)},
    {k:'持仓数', v:held+' / '+DATA.symbols.length},
    {k:'EMA 多头信号', v:longs+' / '+DATA.symbols.length},
    {k:'排行榜持仓 / 交易', v:(DATA.leaderboard.positions??'—')+' / '+(DATA.leaderboard.trades??'—')},
  ];
  document.getElementById('kpis').innerHTML = kpis.map(x=>
    `<div class="kpi"><div class="k">${x.k}</div><div class="v">${x.v}</div></div>`).join('');
}

function renderPositions(){
  const rows = DATA.symbols.filter(s=>s.held);
  const body = document.getElementById('posBody');
  if(!rows.length){ body.innerHTML='<tr><td colspan="5" class="sub">无持仓</td></tr>'; return; }
  body.innerHTML = rows.map(s=>{
    const w = Math.min(100, Math.abs(s.pnl||0)*2);
    const col = (s.pnl||0)>=0?RED:GREEN;
    return `<tr onclick="selectSym('${s.ticker}')">
      <td>${s.ticker}</td><td>${fmt(s.qty,4)}</td><td>${fmt(s.entry)}</td>
      <td>${fmt(s.last)}</td>
      <td class="${pnlClass(s.pnl)}">${pnlTxt(s.pnl)}
        <div class="bar"><span style="width:${w}%;background:${col}"></span></div></td>
    </tr>`;
  }).join('');
}

function renderUniverse(){
  const body = document.getElementById('uniBody');
  body.innerHTML = DATA.symbols.map(s=>{
    const badge = s.signal==='LONG'?'<span class="badge long">多头</span>'
      : s.signal==='FLAT'?'<span class="badge flat">空仓</span>'
      : '<span class="badge na">—</span>';
    return `<tr onclick="selectSym('${s.ticker}')">
      <td>${s.ticker}${s.held?' •':''}</td><td>${badge}</td>
      <td>${fmt(s.ema12)}</td><td>${fmt(s.ema26)}</td>
      <td>${fmt(s.qv,0)}</td>
    </tr>`;
  }).join('');
}

function renderLb(){
  const lb = DATA.leaderboard;
  document.getElementById('lb').innerHTML =
    `持仓数 <b>${lb.positions??'—'}</b> · 交易数 <b>${lb.trades??'—'}</b> · 持仓盈亏 <b>${lb.pnl??'—'}</b>`;
}

function selectSym(ticker){
  const s = DATA.symbols.find(x=>x.ticker===ticker);
  if(!s) return;
  document.getElementById('chartTitle').textContent = `${s.ticker} · EMA(12) vs EMA(26) · 近 ${s.closes.length} 根 1h`;
  document.getElementById('chartMeta').textContent =
    `信号 ${s.signal} · 标记价 ${fmt(s.last)}`;
  drawChart(s);
}

function drawChart(s){
  const W=680,H=260,pad=24;
  const all = s.closes.concat(s.e12, s.e26).filter(v=>v!=null);
  let lo=Math.min(...all), hi=Math.max(...all);
  const r=(hi-lo)||1; lo-=r*0.08; hi+=r*0.08;
  const n=s.closes.length;
  const X=i=> pad + (W-2*pad)*(n<=1?0:i/(n-1));
  const Y=v=> pad + (H-2*pad)*(1-(v-lo)/(hi-lo));
  const line=(arr,color,w)=>{
    if(!arr||arr.length<2) return '';
    let d=''; arr.forEach((v,i)=>{ d+=(i?'L':'M')+X(i).toFixed(1)+' '+Y(v).toFixed(1)+' '; });
    return `<path d="${d}" fill="none" stroke="${color}" stroke-width="${w}"/>`;
  };
  let svg='';
  for(let g=0;g<=4;g++){ const y=pad+(H-2*pad)*g/4;
    svg+=`<line x1="${pad}" y1="${y}" x2="${W-pad}" y2="${y}" stroke="#1e2633" stroke-width="1"/>`; }
  svg += line(s.closes,'#e6edf3',1.4);
  svg += line(s.e12,'#facc15',1.8);
  svg += line(s.e26,'#38bdf8',1.8);
  const last=s.closes[n-1];
  svg += `<circle cx="${X(n-1)}" cy="${Y(last)}" r="3" fill="#e6edf3"/>`;
  document.getElementById('chart').innerHTML = svg;
}

function refresh(){
  fetch('http://127.0.0.1:8080/api/positions').then(r=>r.json()).then(p=>{
    const map={}; (p.positions||[]).forEach(x=>map[x.symbol]=x);
    DATA.symbols.forEach(s=>{
      const pos=map[s.ticker];
      if(pos){ s.held=true; s.qty=+pos.quantity; s.entry=+pos.entry_price;
        const mark=s.last; s.pnl=((mark-s.entry)/s.entry*100); }
    });
    renderKpis(); renderPositions();
    const cur=document.getElementById('chartTitle').textContent.split(' ')[0];
    if(cur) selectSym(cur);
  }).catch(()=>console.log('live refresh unavailable (8080 not running)'));
  fetch('http://127.0.0.1:8080/api/leaderboard/position-pnl').then(r=>r.json()).then(lb=>{
    const top=lb.top_agents||lb; const me=top.find(a=>a.agent_id===DATA.aid);
    if(me){ DATA.leaderboard.positions=me.position_count; DATA.leaderboard.trades=me.trade_count;
            DATA.leaderboard.pnl=me.position_pnl; renderLb(); }
  }).catch(()=>{});
}

renderKpis(); renderPositions(); renderUniverse(); renderLb();
const firstHeld = DATA.symbols.find(s=>s.held) || DATA.symbols[0];
if(firstHeld) selectSym(firstHeld.ticker);
</script>
</body>
</html>
"""

html = build_html(data)
out = r"E:\WorkBuddy\aitrader-v1\agent_dashboard.html"
open(out, "w", encoding="utf-8").write(html)
print("wrote", out, "| symbols=", len(symbols),
      "| held=", sum(1 for s in symbols if s["held"]))
