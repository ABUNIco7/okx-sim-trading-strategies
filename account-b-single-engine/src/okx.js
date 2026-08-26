// OKX v5 REST API 客户端 — 模拟盘（Demo Trading）
// 所有请求带 x-simulated-trading: 1 头，走 OKX 模拟盘环境，不碰真钱。
// 认证：HMAC-SHA256 签名，Base64 编码。
// 零运行时依赖：用 Node.js 内置 crypto + fetch。
import crypto from 'node:crypto';
import { config } from './config.js';

const BASE = 'https://www.okx.com';
const SIMULATED = (process.env.OKX_SIMULATED ?? '1') === '1';

const API_KEY = process.env.OKX_API_KEY || '';
const SECRET = process.env.OKX_SECRET_KEY || '';
const PASSPHRASE = process.env.OKX_PASSPHRASE || '';

if (!API_KEY || !SECRET || !PASSPHRASE) {
  console.warn('[OKX] ⚠ 未检测到 API 凭据，请在 .env 中设置 OKX_API_KEY / OKX_SECRET_KEY / OKX_PASSPHRASE');
}

// 生成 ISO 8601 时间戳（OKX 要求 UTC，毫秒精度）
function timestamp() {
  return new Date().toISOString().replace(/\.\d{3}Z$/, '.000Z');
}

// HMAC-SHA256 签名 → Base64
function sign(method, path, body = '') {
  const ts = timestamp();
  const prehash = ts + method.toUpperCase() + path + (typeof body === 'string' ? body : JSON.stringify(body));
  const hmac = crypto.createHmac('sha256', SECRET);
  hmac.update(prehash);
  return {
    sign: hmac.digest('base64'),
    ts,
  };
}

// 统一请求：自动加签 + 模拟盘头
async function request(method, path, { query, body, auth = true } = {}) {
  const fullPath = query ? `${path}?${new URLSearchParams(query).toString()}` : path;
  const url = BASE + fullPath;

  const headers = { 'Content-Type': 'application/json' };
  if (SIMULATED) headers['x-simulated-trading'] = '1';

  if (auth) {
    const { sign: s, ts } = sign(method, fullPath, body || '');
    headers['OK-ACCESS-KEY'] = API_KEY;
    headers['OK-ACCESS-SIGN'] = s;
    headers['OK-ACCESS-TIMESTAMP'] = ts;
    headers['OK-ACCESS-PASSPHRASE'] = PASSPHRASE;
  }

  const opts = { method, headers };
  if (body) opts.body = JSON.stringify(body);

  const r = await fetch(url, opts);
  const data = await r.json();

  if (data.code && data.code !== '0') {
    const sub = Array.isArray(data.data) && data.data[0]?.sMsg ? ` ｜ ${data.data[0].sCode}: ${data.data[0].sMsg}` : '';
    throw new Error(`OKX ${data.code}: ${data.msg || '未知错误'}${sub} ｜ path=${path}`);
  }
  return data.data || [];
}

// ─── 公共行情（无需认证）───

// 获取日 K 线（1D）— 仅返回最近 limit 根
export async function getCandles(instId, bar = '1D', limit = 30) {
  const data = await request('GET', '/api/v5/market/candles', {
    query: { instId, bar, limit: String(limit) },
    auth: false,
  });
  // OKX 返回 [ts, o, h, l, c, vol, volCcy, volCcyQuote, confirm]
  // confirm: 0=未收盘, 1=已收盘
  return data.map((k) => ({
    ts: +k[0], open: +k[1], high: +k[2], low: +k[3], close: +k[4],
    vol: +k[5], quoteVol: +k[7], confirmed: k[8] === '1',
  }));
}

// 获取历史 K 线（支持时间范围筛选，用于 --date 回补）
// after: 返回此时间戳之前的记录（更老的），before: 返回此时间戳之后的记录（更新的）
export async function getHistoryCandles(instId, bar = '1D', { after, before, limit = 100 } = {}) {
  const query = { instId, bar, limit: String(limit) };
  if (after) query.after = String(after);
  if (before) query.before = String(before);
  const data = await request('GET', '/api/v5/market/history-candles', {
    query,
    auth: false,
  });
  return data.map((k) => ({
    ts: +k[0], open: +k[1], high: +k[2], low: +k[3], close: +k[4],
    vol: +k[5], quoteVol: +k[7], confirmed: k[8] === '1',
  }));
}

// 获取最新 ticker
export async function getTicker(instId) {
  const data = await request('GET', '/api/v5/market/ticker', {
    query: { instId },
    auth: false,
  });
  if (!data[0]) throw new Error(`无 ticker: ${instId}`);
  const t = data[0];
  return {
    instId, last: +t.last, bid: +t.bidPx, ask: +t.askPx,
    high24h: +t.high24h, low24h: +t.low24h,
    vol24h: +t.vol24h, volUsd24h: +t.volCcy24h,
    ts: +t.ts,
  };
}

// 获取交易产品信息（精度、最小下单量等）
export async function getInstrument(instId) {
  const data = await request('GET', '/api/v5/public/instruments', {
    query: { instType: 'SPOT', instId },
    auth: false,
  });
  return data[0] || null;
}

// 获取价格限制（最高买价、最低卖价）。instType 默认 SPOT，永续需传 'SWAP'
export async function getPriceLimit(instId, instType = 'SPOT') {
  const data = await request('GET', '/api/v5/public/price-limit', {
    query: { instId, instType },
    auth: false,
  });
  if (!data[0]) return null;
  return { buyLmt: +data[0].buyLmt, sellLmt: +data[0].sellLmt };
}

// ─── 账户（需认证）───

// 获取账户余额
export async function getBalance() {
  const data = await request('GET', '/api/v5/account/balance');
  if (!data[0]) return { totalEq: 0, currencies: [] };
  const acc = data[0];
  const currencies = (acc.details || []).map((d) => ({
    ccy: d.ccy, availBal: +d.availBal, frozenBal: +d.frozenBal, eqUsd: +d.eqUsd,
  }));
  return {
    totalEq: +acc.totalEq,
    currencies,
  };
}

// ─── 交易（需认证）───

// 下单
// side: 'buy' | 'sell', ordType: 'market' | 'limit', tdMode: 'cash'(现货) | 'cross'(全仓)
// tgtCcy: 'quote_ccy' = sz 按 USDT 金额下单（市价买单用）, 'base_ccy' = 按币数
export async function placeOrder({ instId, side, ordType = 'market', sz, px, tdMode = 'cash', tgtCcy, clOrdId }) {
  const body = { instId, tdMode, side, ordType, sz: String(sz) };
  if (ordType === 'limit' && px) body.px = String(px);
  if (tgtCcy) body.tgtCcy = tgtCcy;
  if (clOrdId) body.clOrdId = String(clOrdId);
  const data = await request('POST', '/api/v5/trade/order', { body });
  return data[0]; // { ordId, clOrdId, sCode, sMsg, tag }
}

// 撤单
export async function cancelOrder(instId, ordId) {
  const data = await request('POST', '/api/v5/trade/cancel-order', {
    body: { instId, ordId },
  });
  return data[0];
}

// 查询订单详情
export async function getOrder(instId, ordId) {
  const data = await request('GET', '/api/v5/trade/order', {
    query: { instId, ordId },
  });
  return data[0];
}

// 查询历史成交
export async function getFills(instId, limit = 10) {
  const data = await request('GET', '/api/v5/trade/fills', {
    query: { instId, limit: String(limit) },
  });
  return data;
}

// 查询成交历史（最近3个月）— instId 可选，不传则查全部
export async function getFillsHistory(limit = 100, instId) {
  const query = { instType: 'SPOT', limit: String(limit) };
  if (instId) query.instId = instId;
  const data = await request('GET', '/api/v5/trade/fills-history', {
    query,
  });
  return data;
}

// 查询当前挂单（未成交/部分成交）
export async function getPendingOrders(instType = 'SPOT') {
  const data = await request('GET', '/api/v5/trade/orders-pending', {
    query: { instType },
  });
  return data.map((o) => ({
    ordId: o.ordId, instId: o.instId, side: o.side, ordType: o.ordType,
    sz: +o.sz, px: +o.px, state: o.state, accFillSz: +o.accFillSz,
    avgPx: +o.avgPx || 0, cTime: +o.cTime, tdMode: o.tdMode,
    clOrdId: o.clOrdId,
  }));
}

// ─── 永续合约（SWAP）只读探针 ───

// 币种代号 → OKX 永续 instId（SOL → SOL-USDT-SWAP）
export function toSwapInstId(coin) {
  return toInstId(coin) + '-SWAP';
}

// 账户配置（acctLv、合约/杠杆开关等）
export async function getAccountConfig() {
  const data = await request('GET', '/api/v5/account/config');
  return data[0] || {};
}

// 查询永续合约产品信息（精度、合约乘数、最小下单量等）
export async function getSwapInstrument(coin) {
  const data = await request('GET', '/api/v5/public/instruments', {
    query: { instType: 'SWAP', instId: toSwapInstId(coin) },
    auth: false,
  });
  return data[0] || null;
}

// 查询当前永续持仓（默认 SWAP）
export async function getPositions(instType = 'SWAP') {
  const data = await request('GET', '/api/v5/account/positions', {
    query: { instType },
  });
  return data;
}

// ─── 永续交易（SWAP，long_short_mode 下必须带 posSide）───

// 设置杠杆（cross 全仓）。long_short_mode 下杠杆按 posSide 分别设置。
// 返回是否成功（51403=已设置，视为成功）。限流(50011)自动重试。
export async function setLeverage(instId, lever, { mgnMode = 'cross', posSide } = {}) {
  const body = { instId, lever: String(lever), mgnMode };
  if (posSide) body.posSide = posSide;
  for (let attempt = 0; attempt < 3; attempt++) {
    try {
      const data = await request('POST', '/api/v5/account/set-leverage', { body });
      return data[0] || { sCode: '0' };
    } catch (e) {
      if (/51403/.test(e.message)) return { sCode: '51403', ignored: true }; // 已设置
      if (/50011/.test(e.message) && attempt < 2) { // 限流，退避重试
        await new Promise((r) => setTimeout(r, 500 * (attempt + 1)));
        continue;
      }
      throw e;
    }
  }
}

// 一次性为某合约设置 cross 模式下 long + short 双向杠杆
export async function setSwapLeverage(instId, lever) {
  const r1 = await setLeverage(instId, lever, { mgnMode: 'cross', posSide: 'long' });
  const r2 = await setLeverage(instId, lever, { mgnMode: 'cross', posSide: 'short' });
  return { long: r1, short: r2 };
}

// 开仓（开多/开空）。posSide: 'long' | 'short'
// sz 为合约张数（字符串）。市价单（对流动性充足的标的可靠成交）。
export async function openSwap(instId, posSide, sz, { ordType = 'market', px } = {}) {
  const side = posSide === 'long' ? 'buy' : 'sell';
  const body = {
    instId, instType: 'SWAP', tdMode: 'cross',
    side, posSide, ordType, sz: String(sz),
  };
  if (ordType === 'limit' && px) body.px = String(px);
  const data = await request('POST', '/api/v5/trade/order', { body });
  return data[0];
}

// 平仓（平多/平空）。posSide 为要平掉的仓位方向。sz 为合约张数。
export async function closeSwap(instId, posSide, sz) {
  const side = posSide === 'long' ? 'sell' : 'buy';
  const body = {
    instId, instType: 'SWAP', tdMode: 'cross',
    side, posSide, ordType: 'market', sz: String(sz),
  };
  const data = await request('POST', '/api/v5/trade/order', { body });
  return data[0];
}

// 限价平仓（平多/平空）。当市价单在薄流动性标的上不成交时，用限价单落在价格带内平仓。
// posSide 为要平掉的仓位方向；px 为限价（买平空需 ≤ buyLmt，卖平多需 ≥ sellLmt）。
export async function closeSwapLimit(instId, posSide, sz, px) {
  const side = posSide === 'long' ? 'sell' : 'buy';
  const body = {
    instId, instType: 'SWAP', tdMode: 'cross',
    side, posSide, ordType: 'limit', sz: String(sz), px: String(px),
  };
  const data = await request('POST', '/api/v5/trade/order', { body });
  return data[0];
}

// 按 lotSz 向下取整合约张数（避免精度被拒）
export function roundToLot(sz, lotSz) {
  const lot = parseFloat(lotSz);
  const decimals = (String(lotSz).split('.')[1] || '').length;
  const rounded = Math.floor(sz / lot) * lot;
  return rounded.toFixed(decimals);
}

// 按名义金额（USDT）换算合约张数：sz = notionalUsd / (markPx * ctVal)
export async function swapSzFromNotional(coin, notionalUsd) {
  const inst = await getSwapInstrument(coin);
  if (!inst) return null;
  const t = await getTicker(toSwapInstId(coin));
  const ctVal = parseFloat(inst.ctVal);
  const lotSz = inst.lotSz;
  const rawSz = notionalUsd / (t.last * ctVal);
  return roundToLot(rawSz, lotSz);
}

// ─── 辅助 ───

// 币种代号 → OKX instId（SOL → SOL-USDT）
const INST_MAP = {
  sol: 'SOL-USDT', btc: 'BTC-USDT', eth: 'ETH-USDT',
  bonk: 'BONK-USDT', wif: 'WIF-USDT', pepe: 'PEPE-USDT',
  near: 'NEAR-USDT', inj: 'INJ-USDT', bome: 'BOME-USDT',
  uni: 'UNI-USDT', op: 'OP-USDT', hype: 'HYPE-USDT',
  arb: 'ARB-USDT', apt: 'APT-USDT', avax: 'AVAX-USDT',
  link: 'LINK-USDT', dot: 'DOT-USDT', sui: 'SUI-USDT',
  ada: 'ADA-USDT', doge: 'DOGE-USDT', xrp: 'XRP-USDT',
  bnb: 'BNB-USDT', tia: 'TIA-USDT', jup: 'JUP-USDT',
  memecoin: 'MEME-USDT', floki: 'FLOKI-USDT', ton: 'TON-USDT',
  aave: 'AAVE-USDT', pol: 'POL-USDT', render: 'RENDER-USDT',
  trx: 'TRX-USDT',
};

export function toInstId(coin) {
  return INST_MAP[coin.toLowerCase()] || `${coin.toUpperCase()}-USDT`;
}

// 自检
export async function selfTest() {
  console.log('[OKX] 模拟盘自检开始...');
  console.log(`[OKX] 模式: ${SIMULATED ? '模拟盘 (x-simulated-trading=1)' : '实盘 ⚠'}`);

  // 1. 公共行情
  try {
    const t = await getTicker('BTC-USDT');
    console.log(`[OKX] BTC-USDT 最新价: $${t.last} ｜ 24h高低: $${t.high24h}/$${t.low24h}`);
  } catch (e) {
    console.error(`[OKX] ❌ 行情获取失败: ${e.message}`);
    return false;
  }

  // 2. 账户余额
  try {
    const bal = await getBalance();
    console.log(`[OKX] 账户总净值: $${bal.totalEq}`);
    for (const c of bal.currencies) {
      if (c.availBal > 0 || c.eqUsd > 0.01) {
        console.log(`       ${c.ccy}: 可用 ${c.availBal} (≈$${c.eqUsd})`);
      }
    }
    if (bal.totalEq === 0) console.log('[OKX] ⚠ 账户余额为零 — 模拟盘可能需要先在 OKX 网站充值模拟资金');
  } catch (e) {
    console.error(`[OKX] ❌ 账户查询失败: ${e.message}`);
    return false;
  }

  console.log('[OKX] ✓ 自检通过');
  return true;
}
