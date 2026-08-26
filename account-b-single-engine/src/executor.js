// ⚠️ 执行模块：默认完全禁用，沙箱内绝不实际发送任何交易。
//
// 设计原则（与 scam 仓库彻底划清界限）：
//  1. 必须 DRY_RUN=false 且 CONFIRM_EXECUTE=YES 且 提供 SECRET_KEY 才会进入此函数；
//  2. 真正构建/签名交易需要 @solana/web3.js（npm install @solana/web3.js bs58）；
//  3. 即使进入，也应先 simulation、再校验净收益为正，最后才签名发 Jito bundle；
//  4. SECRET_KEY 只从本地 .env 读取，绝不写死在代码或提交到仓库。
//
// 这里只做“护栏”，不实现链上发送（避免在未经验证的环境里误发）。

import { config, isExecuteMode } from './config.js';

export async function maybeExecute(opp, cycle) {
  // 双保险：任何情况下 DRY_RUN 都不碰链
  if (config.dryRun) return;

  if (!isExecuteMode()) {
    console.warn('⚠️ 检测到 EXECUTE 模式但缺少 CONFIRM_EXECUTE=YES 或 SECRET_KEY，已拒绝执行。');
    return;
  }

  // 净收益必须为正才允许（真实执行前应再做一次实时 re-quote 校验）
  if (opp.netProfit <= 0) {
    console.warn(`⚠️ [${opp.name}] 净收益非正 (${opp.netProfit})，按风控拒绝执行。`);
    return;
  }

  console.warn(
    '🚨 执行路径需要 @solana/web3.js，且应在具备依赖、已本地 simulation 通过的环境中运行。' +
    '本脚手架默认不实现真实发送，请在此处按你的安全流程补全 buildAndSend()。'
  );
  // 真实实现示意（需先 npm install）：
  //   import { Keypair, VersionedTransaction, Connection } from '@solana/web3.js';
  //   const kp = Keypair.fromSecretKey(bs58.decode(process.env.SECRET_KEY));
  //   const swap = await fetch('https://lite-api.jup.ag/swap/v1/swap', {...});
  //   const tx = VersionedTransaction.deserialize(Buffer.from(swap.swapTransaction,'base64'));
  //   tx.sign([kp]);
  //   // 经 Jito / Helius Sender 发送，skipPreflight
}
