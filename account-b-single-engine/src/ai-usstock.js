// AI 美股永续方向模型 — DeepSeek 判断多空
// 输入：某美股永续标的的 K 线 + 指标 + 当前持仓，输出 open_long/open_short/close/hold
//       以及 direction / confidence / size_pct / tp_pct / sl_pct / reason
//
// 用法（被 usstock-monitor.js import）：
//   import { aiUsStock } from './ai-usstock.js';
//   const d = await aiUsStock('NVDA', candles, ticker, position);

// 默认 key：2026-08-25 切换到新 SiliconFlow 账号（旧账号无积分）。
// 可通过环境变量 SILICONFLOW_KEY 覆盖。
const SILICONFLOW_KEY =
  process.env.SILICONFLOW_KEY ||
  'YOUR_SILICONFLOW_KEY_HERE';
const AI_URL = 'https://api.siliconflow.cn/v1/chat/completions';
const AI_MODEL = 'deepseek-ai/DeepSeek-V3.2';

// ─── 技术指标（纯 JS，零依赖）───
function sma(values, period) {
  if (values.length < period) return values[values.length - 1] || 0;
  const slice = values.slice(-period);
  return slice.reduce((a, b) => a + b, 0) / period;
}
function ema(values, period) {
  if (values.length < period) return values[values.length - 1] || 0;
  const k = 2 / (period + 1);
  let e = values.slice(0, period).reduce((a, b) => a + b, 0) / period;
  for (let i = period; i < values.length; i++) e = values[i] * k + e * (1 - k);
  return e;
}
function rsi(closes, period = 14) {
  if (closes.length < period + 1) return 50;
  let gains = 0, losses = 0;
  for (let i = closes.length - period; i < closes.length; i++) {
    const diff = closes[i] - closes[i - 1];
    if (diff > 0) gains += diff; else losses -= diff;
  }
  const avgGain = gains / period, avgLoss = losses / period;
  if (avgLoss === 0) return 100;
  const rs = avgGain / avgLoss;
  return 100 - 100 / (1 + rs);
}
function macd(closes) {
  const ema12 = ema(closes, 12), ema26 = ema(closes, 26);
  const line = ema12 - ema26;
  // signal = ema9 of macd line（近似：用最近价差序列）
  const macdSeries = [];
  for (let i = 26; i < closes.length; i++) {
    const e12 = ema(closes.slice(0, i + 1), 12);
    const e26 = ema(closes.slice(0, i + 1), 26);
    macdSeries.push(e12 - e26);
  }
  const signal = ema(macdSeries, 9);
  return { line, signal, hist: line - signal };
}
function bollinger(closes, period = 20) {
  if (closes.length < period) {
    const mid = closes[closes.length - 1] || 0;
    return { mid, upper: mid, lower: mid, pct: 0 };
  }
  const slice = closes.slice(-period);
  const mid = slice.reduce((a, b) => a + b, 0) / period;
  const variance = slice.reduce((a, b) => a + (b - mid) ** 2, 0) / period;
  const std = Math.sqrt(variance);
  const last = closes[closes.length - 1];
  return {
    mid, upper: mid + 2 * std, lower: mid - 2 * std,
    pct: ((last - mid) / std) || 0,
  };
}
function atr(candles, period = 14) {
  if (candles.length < period + 1) return 0;
  const trs = [];
  for (let i = 1; i < candles.length; i++) {
    const c = candles[i], p = candles[i - 1];
    const tr = Math.max(c.high - c.low, Math.abs(c.high - p.close), Math.abs(c.low - p.close));
    trs.push(tr);
  }
  return trs.slice(-period).reduce((a, b) => a + b, 0) / period;
}

// ─── 主函数 ───
export async function aiUsStock(symbol, candles, ticker, position = null) {
  const closes = candles.map((c) => c.close);
  const lastPx = ticker.last;

  const rsiVal = rsi(closes, 14);
  const sma20 = sma(closes, 20);
  const sma50 = sma(closes, 50);
  const bb = bollinger(closes, 20);
  const m = macd(closes);
  const a = atr(candles, 14);
  const atrPct = lastPx > 0 ? (a / lastPx) * 100 : 0;
  const pct24h = closes.length >= 25
    ? ((closes[closes.length - 1] / closes[closes.length - 25] - 1) * 100)
    : 0;
  const trend = lastPx > sma20 && sma20 > sma50 ? 'uptrend'
    : lastPx < sma20 && sma20 < sma50 ? 'downtrend' : 'sideways';

  const posInfo = position
    ? `当前持仓: ${position.posSide} @ 入场价 $${position.avgPx}, 浮亏浮盈 ${position.uplPct >= 0 ? '+' : ''}${position.uplPct.toFixed(2)}%`
    : '当前无持仓';

  const prompt = `你是一个美股永续合约（OKX SWAP）量化交易信号模型。基于技术指标判断该标的应该开多、开空、平仓还是观望。

## 标的
- 代码: ${symbol}（美股永续，结算币 USDT，3x 交叉保证金）
- 周期: 1H K线

## 当前行情
- 最新价: $${lastPx}
- 24h涨跌: ${pct24h.toFixed(2)}%
- ATR(14): ${atrPct.toFixed(2)}%（波动率参考）

## 技术指标（1H）
- RSI(14): ${rsiVal.toFixed(1)}
- SMA20: ${sma20.toFixed(3)}, SMA50: ${sma50.toFixed(3)}
- 均线趋势: ${trend}
- MACD线: ${m.line.toFixed(4)}, 信号线: ${m.signal.toFixed(4)}, 柱: ${m.hist.toFixed(4)} (柱>0 多头动能, <0 空头动能)
- 布林带: 上轨 ${bb.upper.toFixed(3)}, 中轨 ${bb.mid.toFixed(3)}, 下轨 ${bb.lower.toFixed(3)}, 当前偏离中轨 ${bb.pct.toFixed(2)}σ

## ${posInfo}

## 决策规则（趋势 + 动量 + 均值回归 混合模型）
1. action 必须是以下之一：open_long / open_short / close / hold
2. 开多(open_long)满足任一即成立：
   - [趋势] 价格 > SMA20 且 MACD柱 > 0 且 RSI 在 45-78（多头动能）
   - [回归] RSI < 30 且价格 ≤ 布林下轨(偏离≤-1.5σ)（超卖反弹）
3. 开空(open_short)满足任一即成立：
   - [趋势] 价格 < SMA20 且 MACD柱 < 0 且 RSI 在 22-55（空头动能）
   - [回归] RSI > 72 且价格 < SMA20（超买拒接/弱反弹做空）
4. confidence: 0-100。趋势+动量共振给高(75-90)；单一条件给中(60-74)；模糊给低(<60)。RSI 越极端(超买/超卖)回归信号信心越高
5. size_pct: 占该标的预算比例(40-100)，随 confidence 提高
6. tp_pct: 止盈 3-6%（HOOD 等高波动可 8）；sl_pct: 止损 2-4%（不超过 tp 的 2/3）
7. 严禁在 RSI>88 时开多、RSI<12 时开空（极端追单易被反抽打脸）
8. 若已持仓且 action=hold，不要给 direction

请返回 JSON（不要 markdown 代码块）：
{"action":"open_short","direction":"short","confidence":72,"size_pct":70,"tp_pct":4,"sl_pct":3,"reason":"RSI 74 超买且价格低于SMA20，弱反弹做空"}`;

  try {
    const resp = await fetch(AI_URL, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${SILICONFLOW_KEY}`,
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({
        model: AI_MODEL,
        messages: [{ role: 'user', content: prompt }],
        temperature: 0.3,
        max_tokens: 350,
      }),
    });
    if (!resp.ok) {
      const errText = await resp.text();
      console.error(`  [AI] SiliconFlow ${resp.status}: ${errText.slice(0, 150)}`);
      return { action: 'hold', confidence: 0, reason: `AI error ${resp.status}` };
    }
    const data = await resp.json();
    const text = data.choices?.[0]?.message?.content || '';
    let cleaned = text.trim();
    if (cleaned.startsWith('```')) cleaned = cleaned.split('\n').slice(1).join('\n');
    if (cleaned.endsWith('```')) cleaned = cleaned.slice(0, -3);
    cleaned = cleaned.trim();
    try {
      return JSON.parse(cleaned);
    } catch {
      const start = cleaned.indexOf('{');
      const end = cleaned.lastIndexOf('}');
      if (start >= 0 && end > start) {
        try { return JSON.parse(cleaned.slice(start, end + 1)); } catch { /* */ }
      }
    }
    console.error(`  [AI] JSON parse fail: ${text.slice(0, 150)}`);
    return { action: 'hold', confidence: 0, reason: 'AI parse fail' };
  } catch (e) {
    console.error(`  [AI] 请求失败: ${e.message}`);
    return { action: 'hold', confidence: 0, reason: `AI error: ${e.message}` };
  }
}
