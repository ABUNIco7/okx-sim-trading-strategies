// OKX 美股永续 · DeepSeek 多空监控循环（替换原 Solana 现货套利）
// 每轮：拉 5 个美股永续 1H K线 + 持仓 → DeepSeek 判方向 → 无仓按信号开多/开空(3x)，
//       有仓按 TP/SL 或反转信号平仓；带总敞口 / 日内亏损风险闸；结尾推微信汇总。
//
// 用法：
//   node src/usstock-monitor.js            # 实跑
//   node src/usstock-monitor.js --dry      # 只分析不下单（打印决策）
//   node src/usstock-monitor.js --once     # 跑一轮即退出（自动化用）
import { config } from './config.js';
import fs from 'node:fs';
import path from 'node:path';
import {
  getCandles, getTicker, getBalance, getPositions, getSwapInstrument,
  toSwapInstId, setSwapLeverage, openSwap, closeSwap, swapSzFromNotional, roundToLot,
  getPendingOrders,
} from './okx.js';
import { aiUsStock } from './ai-usstock.js';
import { push } from './notify.js';

const ROOT = path.resolve('.');
const STATE_FILE = path.join(ROOT, 'usstock-state.json');

// 注意：ADBE 美股永续流动性极薄（市价单不成交、价格带常低于最新价），平仓困难，
// 已于 2026-08-26 从清单移除，仅保留 3 个流动性充足的标的。
const SYMBOLS = ['NVDA', 'PLTR', 'HOOD'];
const LEVER = 3;                 // 交叉保证金杠杆
const BUDGET_PER = 800;          // 每标的名义金额预算（USDT）
const MAX_TOTAL_NOTIONAL = 3200; // 总名义敞口上限（约 $1066 保证金 @3x）
const MIN_CONF = 60;             // 开仓最低信心
const DEFAULT_TP = 5;            // 默认止盈 %
const DEFAULT_SL = 3;            // 默认止损 %
const COOLDOWN_MIN = 30;         // 同标的两次开仓最小间隔（分钟）
const DAILY_LOSS_LIMIT = 0.12;   // 日内亏损 12% 停开新仓

const DRY = process.argv.includes('--dry');

function loadState() {
  try {
    return JSON.parse(fs.readFileSync(STATE_FILE, 'utf8'));
  } catch {
    return { date: '', startEquity: 0, lastOpen: {} };
  }
}
function saveState(s) {
  fs.writeFileSync(STATE_FILE, JSON.stringify(s, null, 2));
}
function todayStr() {
  return new Date().toISOString().slice(0, 10);
}

function findPosition(positions, instId) {
  const entries = positions.filter((p) => p.instId === instId && parseFloat(p.pos) !== 0);
  if (entries.length === 0) return null;
  const e = entries[0];
  return {
    posSide: e.posSide,
    qty: parseFloat(e.pos),
    avgPx: parseFloat(e.avgPx),
    uplPct: parseFloat(e.uplRatio || '0'),
  };
}

async function setLeverageForAll() {
  for (const s of SYMBOLS) {
    try {
      await setSwapLeverage(toSwapInstId(s), LEVER);
      await new Promise((r) => setTimeout(r, 400)); // 避免限流
    } catch (e) {
      console.error(`  [杠杆] ${s} 设置失败: ${e.message}`);
    }
  }
}

async function runOnce() {
  const events = [];
  const state = loadState();
  const today = todayStr();

  // 刷新当日起始净值（用于日内亏损闸）
  const bal = await getBalance();
  const equity = +bal.totalEq;
  if (state.date !== today) {
    state.date = today;
    state.startEquity = equity;
    state.lastOpen = {};
    saveState(state);
  }
  const dailyLoss = state.startEquity > 0 ? (equity / state.startEquity - 1) : 0;
  const lossGuardTripped = dailyLoss <= -DAILY_LOSS_LIMIT;

  const positions = await getPositions('SWAP');

  // 计算当前总名义敞口
  let totalNotional = 0;
  for (const p of positions) {
    if (parseFloat(p.pos) === 0) continue;
    const inst = await getSwapInstrument(p.instId.replace('-USDT-SWAP', ''));
    const ctVal = inst ? parseFloat(inst.ctVal) : 1;
    totalNotional += Math.abs(parseFloat(p.pos)) * parseFloat(p.avgPx || '0') * ctVal;
  }

  for (const symbol of SYMBOLS) {
    const instId = toSwapInstId(symbol);
    try {
      const candles = await getCandles(instId, '1H', 100);
      const ticker = await getTicker(instId);
      const pos = findPosition(positions, instId);
      const decision = await aiUsStock(symbol, candles, ticker, pos);

      const last = ticker.last;
      const action = decision.action;
      const conf = decision.confidence || 0;
      const dir = decision.direction;
      const tp = decision.tp_pct ?? DEFAULT_TP;
      const sl = decision.sl_pct ?? DEFAULT_SL;

      // —— 持久化决策到 JSONL（供统一看板展示，不依赖后台进程常驻）——
      try {
        const normAction = action && action.startsWith('open') ? 'open'
          : action === 'close' ? 'close'
          : (action === 'hold' || action === 'none' || !action) ? 'hold' : String(action);
        const rec = {
          symbol,
          action: normAction,
          direction: dir || (action && action.includes('short') ? 'short' : 'long'),
          confidence: conf,
          reason: decision.reason || '',
          ts: new Date().toISOString(),
        };
        fs.appendFileSync(path.join(ROOT, 'usstock-decision-log.jsonl'), JSON.stringify(rec) + '\n');
      } catch (_logErr) { /* 日志写入失败不影响主流程 */ }

      console.log(`\n--- ${symbol} ---`);
      console.log(`  决策: ${action} ${dir || ''} | 信心=${conf} | TP=${tp}% SL=${sl}%`);
      console.log(`  理由: ${decision.reason}`);
      if (pos) console.log(`  持仓: ${pos.posSide} ${pos.qty}@$${pos.avgPx} 浮${pos.uplPct >= 0 ? '+' : ''}${pos.uplPct.toFixed(2)}%`);

      // 已持仓：检查 TP/SL 或反转平仓
      if (pos) {
        const hitTp = pos.posSide === 'long' ? last >= pos.avgPx * (1 + tp / 100) : last <= pos.avgPx * (1 - tp / 100);
        const hitSl = pos.posSide === 'long' ? last <= pos.avgPx * (1 - sl / 100) : last >= pos.avgPx * (1 + sl / 100);
        const reverse = (pos.posSide === 'long' && action === 'open_short') || (pos.posSide === 'short' && action === 'open_long');

        if (hitTp || hitSl) {
          const kind = hitTp ? '止盈' : '止损';
          if (DRY) {
            console.log(`  [DRY] ${kind}平仓 ${pos.posSide} ${pos.qty}`);
            events.push(`⚠️ ${symbol} ${kind}（模拟）${pos.posSide} 浮${pos.uplPct >= 0 ? '+' : ''}${pos.uplPct.toFixed(2)}%`);
          } else {
            const inst = await getSwapInstrument(symbol);
            const sz = roundToLot(pos.qty, inst.lotSz);
            const ord = await closeSwap(instId, pos.posSide, sz);
            console.log(`  ✓ ${kind}平仓 ${pos.posSide} ${sz} ordId=${ord?.ordId || ord?.sMsg}`);
            events.push(`💰 ${symbol} ${kind}平仓 ${pos.posSide} 浮${pos.uplPct >= 0 ? '+' : ''}${pos.uplPct.toFixed(2)}%`);
          }
        } else if (reverse && conf >= MIN_CONF) {
          if (DRY) {
            console.log(`  [DRY] 反转平仓 ${pos.posSide} 并开 ${dir}`);
            events.push(`🔄 ${symbol} 反转（模拟）平${pos.posSide}→开${dir}`);
          } else {
            const inst = await getSwapInstrument(symbol);
            const sz = roundToLot(pos.qty, inst.lotSz);
            await closeSwap(instId, pos.posSide, sz);
            await new Promise((r) => setTimeout(r, 800));
            const newSz = await swapSzFromNotional(symbol, BUDGET_PER * ((decision.size_pct || 80) / 100));
            const ord = await openSwap(instId, dir, newSz);
            console.log(`  ✓ 反转: 平${pos.posSide} → 开${dir} ${newSz} ordId=${ord?.ordId || ord?.sMsg}`);
            events.push(`🔄 ${symbol} 反转: 平${pos.posSide}→开${dir} (信心${conf})`);
            state.lastOpen[symbol] = Date.now();
            saveState(state);
          }
        } else if (action === 'close') {
          if (DRY) {
            console.log(`  [DRY] 信号平仓 ${pos.posSide}`);
            events.push(`⚠️ ${symbol} 信号平仓（模拟）${pos.posSide}`);
          } else {
            const inst = await getSwapInstrument(symbol);
            const sz = roundToLot(pos.qty, inst.lotSz);
            const ord = await closeSwap(instId, pos.posSide, sz);
            console.log(`  ✓ 信号平仓 ${pos.posSide} ${sz} ordId=${ord?.ordId || ord?.sMsg}`);
            events.push(`⚠️ ${symbol} 信号平仓 ${pos.posSide} 浮${pos.uplPct >= 0 ? '+' : ''}${pos.uplPct.toFixed(2)}%`);
          }
        } else {
          console.log(`  持仓持有中（未触 TP/SL，信号未反转）`);
        }
        continue;
      }

      // 无持仓：按信号开仓
      if ((action === 'open_long' || action === 'open_short') && dir && conf >= MIN_CONF) {
        // 防重：已有该标的 live 挂单则跳过，避免市价单偶发挂起导致重复开仓
        const pend = await getPendingOrders('SWAP');
        if (pend.some((o) => o.instId === instId && (o.state === 'live' || o.state === 'partially_filled'))) {
          console.log(`  已有 ${symbol} 挂单在途，跳过本次开仓`);
          events.push(`⏳ ${symbol} 已有挂单在途，跳过`);
          continue;
        }
        // 风险闸：日内亏损 / 总敞口 / 冷却
        const last = state.lastOpen[symbol] || 0;
        const cooled = (Date.now() - last) / 60000 >= COOLDOWN_MIN;
        if (lossGuardTripped) {
          console.log(`  ✗ 日内亏损闸已触发（${(dailyLoss * 100).toFixed(1)}%），暂停开仓`);
          events.push(`🛑 ${symbol} 跳过：日内亏损闸 (${(dailyLoss * 100).toFixed(1)}%)`);
        } else if (totalNotional + BUDGET_PER > MAX_TOTAL_NOTIONAL) {
          console.log(`  ✗ 总敞口 ${totalNotional.toFixed(0)} 接近上限 ${MAX_TOTAL_NOTIONAL}，暂停`);
          events.push(`🛑 ${symbol} 跳过：总敞口上限`);
        } else if (!cooled) {
          console.log(`  ✗ 冷却中（${(COOLDOWN_MIN - (Date.now() - last) / 60000).toFixed(0)}分钟后可开）`);
        } else {
          const sizePct = decision.size_pct || 80;
          if (DRY) {
            const sz = await swapSzFromNotional(symbol, BUDGET_PER * (sizePct / 100));
            console.log(`  [DRY] 开${dir} ${sz} 张（预算 $${BUDGET_PER * sizePct / 100}）`);
            events.push(`📈 ${symbol} 开${dir}（模拟）信心${conf}`);
          } else {
            const sz = await swapSzFromNotional(symbol, BUDGET_PER * (sizePct / 100));
            const ord = await openSwap(instId, dir, sz);
            console.log(`  ✓ 开${dir} ${sz} 张 ordId=${ord?.ordId || ord?.sMsg}`);
            events.push(`📈 ${symbol} 开${dir} 信心${conf} (TP${tp}/SL${sl})`);
            totalNotional += BUDGET_PER * (sizePct / 100);
            state.lastOpen[symbol] = Date.now();
            saveState(state);
          }
        }
      } else {
        console.log(`  无信号，观望`);
      }
    } catch (e) {
      console.error(`  [${symbol}] 处理失败: ${e.message}`);
      events.push(`❌ ${symbol} 错误: ${e.message}`);
    }
  }

  // 汇总推送
  const lines = events.length ? events.join('<br>') : '本轮无操作（全部观望/持仓持有）';
  const summary = `
<b>美股永续 · DeepSeek 多空（${today}）</b><br>
净值: $${equity.toFixed(0)} ｜ 日内: ${(dailyLoss * 100).toFixed(2)}% ｜ 名义敞口: $${totalNotional.toFixed(0)}<br>
${lines}<br>
<span style="color:#888">OKX 模拟盘 · 非真实资金</span>`;

  console.log(`\n══════════════════════════════════════════`);
  console.log(`净值 $${equity.toFixed(0)} | 日内 ${(dailyLoss * 100).toFixed(2)}% | 敞口 $${totalNotional.toFixed(0)}`);
  console.log(`事件 ${events.length} 条`);
  if (!DRY) {
    await push('美股永续·盯盘', summary, { level: events.length ? 'info' : 'none' });
  }
  return { equity, dailyLoss, totalNotional, events };
}

async function main() {
  console.log(`\n╔══════════════════════════════════════════`);
  console.log(`║ 美股永续 DeepSeek 多空调仓 ${DRY ? '(DRY-RUN)' : '(LIVE 模拟盘)'}`);
  console.log(`║ 标的: ${SYMBOLS.join('/')} | 杠杆 ${LEVER}x | 每标预算 $${BUDGET_PER}`);
  console.log(`╚══════════════════════════════════════════\n`);

  await setLeverageForAll();
  await runOnce();
}

main().catch((e) => {
  console.error('FATAL', e);
  process.exit(1);
});
