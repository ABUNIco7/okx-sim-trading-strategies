# OKX 模拟盘 · 量化策略 + 统一看板（开源 / 已脱敏）

<div align="center">

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://github.com/0x75Nic/okx-sim-trading-strategies/blob/main/LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg?logo=python&logoColor=white)](https://www.python.org/)
[![Stars](https://img.shields.io/github/stars/0x75Nic/okx-sim-trading-strategies?logo=github)](https://github.com/0x75Nic/okx-sim-trading-strategies)
[![Last Commit](https://img.shields.io/github/last-commit/0x75Nic/okx-sim-trading-strategies)](https://github.com/0x75Nic/okx-sim-trading-strategies)
[![Repo Size](https://img.shields.io/github/repo-size/0x75Nic/okx-sim-trading-strategies)](https://github.com/0x75Nic/okx-sim-trading-strategies)
[![策略](https://img.shields.io/badge/策略-3套-blue)](#)
[![OKX 模拟盘](https://img.shields.io/badge/OKX-模拟盘-2ea44f)](#)

</div>

一个跑在 **OKX 模拟盘（Demo Trading）** 的永续合约量化交易系统：**三套策略（A/B 对照 + 加密趋势）** 加上一个 **统一盯盘看板前端**。全部已脱敏开源，不含任何真实账户凭据。


> ⚠️ **安全声明**：本仓库**不含任何明文 API key / secret / passphrase / SiliconFlow key**。所有敏感信息均已替换为占位符（`YOUR_*`）。开源前经过全量反查确认无密钥残留。使用前请填入你自己的 OKX 模拟盘 key（模拟盘即可，切勿用实盘）。


---


## 仓库内容


| 模块 | 路径 | 说明 |
|---|---|---|
| 统一看板（前端） | [`dashboard/`](dashboard/) | 单页盯盘面板 HTML 视觉模板（零依赖，需配套后端） |
| 账户A · 双引擎 | [`account-a-dual-engine/`](account-a-dual-engine/) | EMA 趋势执行 + AI 观察（AI 不下单） |
| 账户B · 单引擎 | [`account-b-single-engine/`](account-b-single-engine/) | DeepSeek 直接决策并下单 |
| EV · 加密策略 | [`ev-crypto-trend/`](ev-crypto-trend/) | 双均线趋势（ERC 风险平价）+ AI 实时盯盘 |


---


## 一、统一看板（前端视觉模板）


`dashboard/index.html` 是一个用于观察 OKX 模拟盘账户的**单页盯盘面板前端 HTML 视觉模板**。


> 本仓库仅含前端 HTML，完整可运行的后端（Python 拉取 OKX 持仓 + 提供 `/api/*` 数据接口）未开源。纯视觉优化可直接改 HTML；要联真实数据需自行实现后端。


核心视觉结构：


- **顶部 Hero 双模块**
  - 左（较宽）：`BTC-USDT-SWAP 1H` 决策蜡烛引擎 —— K 线 + AI 历史决策点叠加（红三角=开多/加多，绿三角=减仓/平仓，hold 不画）
  - 右：市场热力矩阵 —— 多币种按 24h 涨跌染色 + AI 信心条
- **主体三列账户卡**：每列 = 权益摘要 + 持仓表 + AI 决策面板
- 每 5 秒局部刷新（不整页刷新），**涨红跌绿**


设计铁律（二次开发请遵守）：


1. 涨 = 红、跌 = 绿（中国股票配色）。
2. 暗色金融风，零第三方依赖（纯原生 JS + Canvas + CSS）。
3. 数字跳变做闪高亮（涨红闪 / 跌绿闪）。
4. 局部刷新，不整页 reload。


前端期望的后端接口（`dashboard/` 仅模板，供自行实现）：


| 端点 | 作用 |
|---|---|
| `GET /api/state` | 主数据：多账户持仓 + 权益 + AI 决策 |
| `GET /api/candles?inst=&bar=1H&limit=60` | OKX 公共 K 线（蜡烛引擎用） |
| `GET /api/ai_history?inst=&limit=20` | AI 历史决策点（叠加在 K 线上） |
| `GET /api/heat` | 热力矩阵数据 |
| `GET /api/ai_decision?acct=ev&force=1` | 触发/读取实时 AI 决策 |


详见 [`dashboard/README.md`](dashboard/README.md)。


---


## 二、三套量化策略（A/B 对照 + 加密）


| 策略 | 目录 | 引擎结构 | 标的 | 杠杆 | AI 角色 |
|---|---|---|---|---|---|
| **账户A · 双引擎** | `account-a-dual-engine/` | EMA 趋势**执行** + AI **观察**（AI 从不下单） | 美股永续 Top10 | 5x | 观察 / 给建议 |
| **账户B · 单引擎** | `account-b-single-engine/` | DeepSeek **直接决策并下单** | 美股永续 4 只（NVDA / PLTR / HOOD / ADBE） | 3x | 决策 + 执行 |
