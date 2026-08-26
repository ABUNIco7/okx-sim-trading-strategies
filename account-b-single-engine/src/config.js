// 配置加载：零依赖，包含一个极简 .env 解析器（只读项目根目录的 .env）
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const rootDir = path.resolve(__dirname, '..');

function loadDotEnv() {
  const envPath = path.join(rootDir, '.env');
  if (!fs.existsSync(envPath)) return;
  for (const line of fs.readFileSync(envPath, 'utf8').split('\n')) {
    const m = line.match(/^\s*([\w.-]+)\s*=\s*(.*)\s*$/);
    if (!m) continue;
    const key = m[1];
    const val = m[2].replace(/^["']|["']$/g, '');
    if (!(key in process.env)) process.env[key] = val;
  }
}
loadDotEnv();

function num(v, d) {
  const n = Number(v);
  return Number.isFinite(n) ? n : d;
}

export const config = {
  jupiterQuoteUrl: process.env.JUPITER_QUOTE_URL || 'https://lite-api.jup.ag/swap/v1/quote',
  slippageBps: num(process.env.SLIPPAGE_BPS, 50),
  minNetProfitLamports: num(process.env.MIN_NET_PROFIT_LAMPORTS, 0),
  scanIntervalMs: num(process.env.SCAN_INTERVAL_MS, 5000),
  requestDelayMs: num(process.env.REQUEST_DELAY_MS, 900),
  estimatedTxFeeLamports: num(process.env.ESTIMATED_TX_FEE_LAMPORTS, 5000),
  estimatedJitoTipLamports: num(process.env.ESTIMATED_JITO_TIP_LAMPORTS, 100000),
  maxAccounts: num(process.env.MAX_ACCOUNTS, 25),
  // 默认只读；必须显式 DRY_RUN=false 才可能执行
  dryRun: (process.env.DRY_RUN ?? 'true').toLowerCase() !== 'false',
};

export function isExecuteMode() {
  return !config.dryRun
    && (process.env.CONFIRM_EXECUTE ?? 'NO').toUpperCase() === 'YES'
    && !!process.env.SECRET_KEY;
}
