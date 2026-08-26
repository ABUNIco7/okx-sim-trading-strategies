// 入口：循环扫描所有套利环，simulation 模式只输出机会卡片。
import { config } from './config.js';
import { DEFAULT_CYCLES } from './cycles.js';
import { scanCycle } from './scanner.js';
import { maybeExecute } from './executor.js';

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function banner() {
  const mode = config.dryRun ? 'DRY_RUN（只读，不执行）' : 'EXECUTE（将尝试发交易，需确认）';
  console.log('================================================');
  console.log(' Solana 套利机会扫描器  (透明 / 只读优先)');
  console.log('================================================');
  console.log(` 模式         : ${mode}`);
  console.log(` Jupiter      : ${config.jupiterQuoteUrl}`);
  console.log(` 滑点         : ${config.slippageBps} bps`);
  console.log(` 扫描间隔     : ${config.scanIntervalMs} ms (请求间隔 ${config.requestDelayMs} ms)`);
  console.log(` 预估成本/笔 : ${config.estimatedTxFeeLamports + config.estimatedJitoTipLamports} lamports`);
  console.log(` 监控环数     : ${DEFAULT_CYCLES.length}`);
  console.log('================================================\n');
}

function renderOpp(opp) {
  const ok = opp.netProfit > 0;
  const tag = ok ? '✅ 机会' : '⚪ 基线';
  console.log(
    `${tag} [${opp.name}] 净收益 ${opp.netProfit} (${opp.netProfitPct.toFixed(4)}%)  ` +
    `起点 ${opp.startAmount} → 回收 ${opp.endAmount}`
  );
  for (const l of opp.legs) {
    console.log(
      `     ${l.inputMint.slice(0, 4)}… → ${l.outputMint.slice(0, 4)}…  ` +
      `量 ${l.inAmount} → ${l.outAmount}  价格影响 ${l.priceImpactPct}%`
    );
  }
}

async function main() {
  banner();
  let round = 0;
  while (true) {
    round++;
    for (const cycle of DEFAULT_CYCLES) {
      try {
        const opp = await scanCycle(cycle, sleep);
        if (opp.netProfit > config.minNetProfitLamports) {
          renderOpp(opp);
          if (!config.dryRun) await maybeExecute(opp, cycle);
        } else if (round === 1) {
          // 首轮打印基线，确认逻辑跑通（真实套利里净收益通常为负）
          console.log(
            `· [${opp.name}] 净收益 ${opp.netProfit} (${opp.netProfitPct.toFixed(4)}%)  —— 未达阈值`
          );
        }
      } catch (e) {
        console.error(`! [${cycle.name}] 询价错误: ${e.message}`);
      }
      await sleep(config.requestDelayMs);
    }
    if (round === 1) console.log('\n--- 进入持续监控 (Ctrl+C 退出) ---\n');
    await sleep(config.scanIntervalMs);
  }
}

main();
