# Solana 套利机会扫描器（透明 / 只读优先）

一个**零依赖**、**只用 Jupiter 官方公开行情 API** 的 Solana 套利机会扫描器。
默认 `DRY_RUN`（只读 simulation），不构建/签名任何交易，私钥绝不硬编码。

> 为什么不用 WSOL12/Solana-Arbitrage-Bot 那个仓库？
> 那个仓库把本地 quote 服务（8080 端口）删掉了，却要求你从作者 Telegram 另外获取——
> 一个你无法审查的本地服务 + 它返回的指令被你的私钥直接签名 = 典型盗币链路。
> 本脚手架**直接用官方 `lite-api.jup.ag`**，不存在这种未知组件。

## 特性
- ✅ 零运行时依赖：用 Node 18+ 自带的全局 `fetch`，无需 `npm install`
- ✅ 只读优先：默认只扫描、报告机会，绝不碰链
- ✅ 真实滑点：默认 50 bps（不伪造 0 滑点利润）
- ✅ 净收益计算：扣除预估交易费 + Jito tip
- ✅ 私钥隔离：`SECRET_KEY` 仅在 `EXECUTE` 模式从本地 `.env` 读取，且需 `CONFIRM_EXECUTE=YES`
- ✅ 配置化：监控哪些套利环、滑点、阈值、间隔都在 `.env` 改

## 快速开始
```bash
cd solana-arb-scanner
cp .env.example .env        # 默认即可跑，无需任何密钥
node index.js               # 需要 Node 18+
```

首次运行会打印每个环的基线（真实套利里净收益通常为负，这正常），
随后进入持续监控，发现净收益为正的环会打印机会卡片。

## 配置（.env）
| 变量 | 默认 | 说明 |
|------|------|------|
| `JUPITER_QUOTE_URL` | `https://lite-api.jup.ag/swap/v1/quote` | 官方公开行情接口 |
| `SLIPPAGE_BPS` | `50` | 滑点（基点） |
| `SCAN_INTERVAL_MS` | `5000` | 每轮扫描间隔 |
| `REQUEST_DELAY_MS` | `900` | 每次请求间隔（防限频） |
| `ESTIMATED_TX_FEE_LAMPORTS` | `5000` | 净收益估算用交易费 |
| `ESTIMATED_JITO_TIP_LAMPORTS` | `100000` | 净收益估算用 Jito tip |
| `MIN_NET_PROFIT_LAMPORTS` | `0` | 净收益阈值，0=只报告 |
| `DRY_RUN` | `true` | 默认只读；改 `false` 才可能执行 |

## 关于"真实执行"
本脚手架**有意不实现**链上发送逻辑，避免在未经验证的环境里误发交易。
若你要在自有、已隔离、仅放少量测试资金的环境里接入执行：
1. `npm install @solana/web3.js bs58`
2. 在 `src/executor.js` 的 `maybeExecute()` 中按注释补全 `buildAndSend()`
3. 校验净收益为正后，用 Jito / Helius Sender 发送、skipPreflight
4. 设置 `.env`：`DRY_RUN=false`、`CONFIRM_EXECUTE=YES`、`SECRET_KEY=<base58>`

## 关于限频（重要）
公开 `lite-api.jup.ag` 是**按 IP 限频**的（约 10 RPS，共享 IP 更容易被限）。
客户端已内置串行间隔 + 429 退避重试，但高并发仍可能收到 429。
稳定使用请二选一：
- 申请 Jupiter API Key（[api.jup.ag](https://api.jup.ag)），把 `JUPITER_QUOTE_URL` 换成带 key 的域名；
- 调大 `.env` 里的 `REQUEST_DELAY_MS`（如 1500~2000）。

## 历史回测模拟（模拟从某天到今天）
`src/simulate.js` 用真实每日 OHLC 重放套利逻辑，生成资金曲线 + HTML 图表。
数据源：Binance 公开 klines（每日 OHLC，无需 key）为主，CoinGecko 为回退。

```bash
node src/simulate.js                 # 默认 WSOL(SOLUSDT)，X=30%，胜率60%
node src/simulate.js --coin bonk     # 单币（BONKUSDT）
node src/simulate.js --coin all       # 多币对比（SOL/BONK/JUP/WIF/PEPE/BTC），生成对比图
node src/simulate.js --coin sol,bonk,jup,wif   # 自选列表
node src/simulate.js --capture 0.5 --winrate 0.6 --fee 0.001 # 只吃区间50%、胜率60%
node src/simulate.js --winrate 0.45  # 胜率低于50% → 方向无优势，长期稳定亏
node src/simulate.js --screen --start 200   # 市场筛选(30币按日均区间+流动性排名)，前10名以$200模拟
```
生成 `backtest-<coin>.html`（单币：期望套利曲线 + p10~p90 蒙特卡洛现实带 + 买入持有 + 收盘价）或 `backtest-compare.html`（多币归一化对比 + 汇总表，含期望/MC中位/p10~p90）。

> 📊 **`--screen` 市场筛选**：扫描 30 币宇宙（主流+大盘alt+高波动 meme/DeFi），按"日均区间% + 日均成交额(流动性) + 每轮净 edge"排名，标出适合跑该策略的币（条件：日均区间≥4% 且 日均成交额≥$50万 且 净 edge>0）。`--start 200` 把起始资金设为 $200（小额账户下固定成本占本金比例更高，模型已体现）。筛选自动取前 10 名跑模拟并出对比图。当前区间(2026-06-01~今天)下 24/30 币达标，BTC/BNB/XRP/TRX 因日区间太小(<4%)被排除。

> ⚠️ 模拟口径：每日只吃到当日区间的 X%（`--capture`，默认 30%）；方向判断有胜率（`--winrate`，默认 60%）——赢的方向天吃 +X% 区间、输的方向天吃 -X% 区间（押反了）。主曲线用确定性期望值 edge=2·WR−1；另跑固定种子蒙特卡洛（`--mc`，默认 200 路径）给出 p10/p50/p90 现实区间。每个币统一从 $1000 起算。这是“现实折中估计”，不是可实盘收益——胜率<50% 时方向无优势、长期必亏；即便期望为正，单次实盘仍可能落在 p10 亏损区。真正套利需跨不同流动性源/三角跨池价差，且单聚合器闭环通常为负。

## 胜率敏感性分析（方向判断到底有多关键）
```bash
node src/sensitivity.js                              # 默认篮子(同 paper)，START=200，胜率45%~70% 扫描
node src/sensitivity.js --coins sol,bonk,wif,pepe    # 自选币种
node src/sensitivity.js --capture 0.5 --wrmin 0.4 --wrmax 0.75 --wrstep 0.05
```
生成 `sensitivity.html`：每条曲线 = 某币在「不同方向胜率」下的期望累计收益%（数学与回测完全一致），并求解每个币的**盈亏平衡胜率**（收益=0 的临界点，胜率高于它才赚钱）。规律：**日均区间越大，盈亏平衡胜率越低**——BOME/BONK 类高波动币只需略高于 50% 即可盈利，BTC 这类低波动币需要 ~61% 才盖得住费用；胜率<50% 时所有币稳定亏。胜率是模型里**唯一未被真实数据校准**的变量，也是决定盈亏的真正命门。

## 前向纸面测试（观察几天，不执行）
```bash
node src/paper.js --start 200          # 首次用默认篮子播种活跃名单，之后按 roster 自动轮换
node src/paper.js --coins sol,bonk,btc --start 200   # 自定义初始篮子（仅首次播种用）
node src/paper.js --rebalance-now      # 强制立即评估轮换（忽略7天周期）
node src/paper.js --no-rotate          # 只记录、不淘汰
```
- **淘汰轮换机制**：每 7 天（且各币已观测≥5天）按"近期真实日均波动区间"评估——近窗口日均区间 <4% 的标的被淘汰，并从候选宇宙（30币）补入波动达标、流动性够的币；被淘汰币 30 天内不回补；活跃数不低于 3 防清空。状态存 `roster.json`，面板"活跃篮子/淘汰轮换"区块可见活跃名单、各币均区间/累计、以及淘汰补位历史。判定用**真实市场波动**（非模型假设），是"这个币还值不值得跑"最诚实的信号。
每天跑一次即可（已配每日 23:55 UTC 自动化）。它只抓取当日 Binance 真实日线、按回测同口径推算“若交易”的纸面余额，**无网络下单、无私钥、零链上操作**。用途：用真实前向数据观察近期波动是否如回测窗口充足。记录累积在 `paper-log.json`，并**自动刷新可视化面板 `dashboard.html`**（内嵌数据，双击即可打开，含**全部币种累计收益%一图多线对比图**/单币累计曲线/每日盈亏/每日区间/活跃篮子与淘汰轮换/明细，可按标的切换）。

## 重要提醒
- 通过 Jupiter 同一聚合器做闭环（如 WSOL→USDC→WSOL）几乎必然为负——
  聚合器本身已是最优路由。真正的套利需要跨**不同**流动性源或三角跨池价差，
  本脚手架的"环"结构已为这种扩展留好接口（`src/cycles.js`）。
- 把扫描器当成**研究与学习工具**，不要指望它能稳定盈利。
- **本项目不实现任何真实下单/链上发送**。回测(`simulate.js`)是历史重放、纸面(`paper.js`)是假设推算，两者都**不能**作为上实盘的依据——它们的 capture%/winrate 是输入假设而非实测，且无滑点/延迟/MEV/最小下单额建模。真要实盘，需独立构建带明确买卖规则的策略、更长周期的纸面验证与风控（小仓位、可全亏），并经你本人审慎决策。
- 永远不要把真实大额钱包的私钥放进 `.env`。
