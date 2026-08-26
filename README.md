# OKX 模拟盘 · 三套量化交易策略（开源 / 已脱敏）

三套跑在 **OKX 模拟盘（Demo Trading）** 的永续合约量化策略，作为 **A/B 对照实验 + 加密趋势策略** 开源。

> ⚠️ **安全声明**：本仓库**不含任何真实账户凭据**。所有 API key / secret / passphrase / SiliconFlow key 均已脱敏为占位符（`YOUR_*`）。开源前经过全量反查，确认无任何明文密钥残留。使用前请填入你自己的 OKX 模拟盘 key（模拟盘即可，切勿用实盘）。

---

## 三策略一览（A/B 对照 + 加密）

| 策略 | 目录 | 引擎结构 | 标的 | 杠杆 | AI 角色 |
|---|---|---|---|---|---|
| **账户A · 双引擎** | `account-a-dual-engine/` | EMA 趋势**执行** + AI **观察**（AI 从不下单） | 美股永续 Top10 | 5x | 观察 / 给建议 |
| **账户B · 单引擎** | `account-b-single-engine/` | DeepSeek **直接决策并下单** | 美股永续 4 只（NVDA / PLTR / HOOD / ADBE） | 3x | 决策 + 执行 |
| **EV · 加密策略** | `ev-crypto-trend/` | 双均线趋势（ERC 风险平价）+ AI 实时盯盘 | 加密永续 7 币（BTC/ETH/SOL/BNB/XRP/DOGE/XAU） | 动态 | 决策 + 执行 |

### 为什么是 A/B 对照？
账户 A 与账户 B **同源美股永续**，但采用两种不同的人机协作范式，用于对比效果：
- **A（双引擎）**：规则引擎（EMA 趋势）负责实际下单，AI 只做观察、输出建议，**从不自动下单** → 验证「AI 辅助、规则执行」是否更稳。
- **B（单引擎）**：DeepSeek 直接读取行情 + 持仓，输出多空决策并自动下单（TP 5% / SL 3% + 日内亏损闸 12%）→ 验证「AI 全权自主交易」的效果与风险。

> 截至开源日，账户 A 已实跑 5 天、有真实账本；账户 B 为新接管的对照账户，样本较短。两者数据**不可互相套用**（独立模拟盘账户、权益规模不同）。

---

## 目录结构

```
okx-sim-trading-strategies/
├── account-a-dual-engine/     # 策略 A：双引擎（规则执行 + AI 观察）
│   ├── ai_trader_agent.py      # EMA 趋势执行引擎（主）
│   ├── ai_stock_monitor.py     # AI 观察引擎（输出建议，不下单）⚠️含脱敏占位符
│   ├── okx_client.py           # OKX v5 客户端（HMAC 签名，读环境变量）
│   ├── main.py / okx_dashboard.py / gen_dashboard.py
│   ├── binance_usstock_perp.py # 信号 / 回测
│   ├── configs/                # 各环境配置模板
│   ├── okx_creds.example.json  # 凭据占位符模板
│   └── README.md / README_CN.md
├── account-b-single-engine/   # 策略 B：单引擎（DeepSeek 直接决策）
│   ├── src/
│   │   ├── usstock-monitor.js  # 主程序（轮询 + 下单）
│   │   ├── ai-usstock.js       # DeepSeek 多空决策 ⚠️含脱敏占位符
│   │   ├── okx.js              # OKX v5 客户端（零依赖，读 .env）
│   │   ├── config.js / notify.js / executor.js / cycles.js / index.js
│   ├── .env.example            # 环境变量占位符模板
│   ├── roster.json             # 标的清单
│   └── README.md
└── ev-crypto-trend/            # 策略 C：加密趋势 + AI 盯盘
    ├── ai_monitor.py           # AI 实时盯盘（K线→指标→DeepSeek→加减仓）⚠️含脱敏占位符
    ├── okx_trader.py           # OKX 执行层（目标仓位→合约数→市价下单）
    ├── paper_trader.py         # 策略逻辑库（趋势 / ERC 风险平价）
    ├── perp_backtest.py / perp_config.py / bt_strategy.py / bt_config.py
    ├── live_dashboard.py / signal_alert.py
    ├── okx_instruments.json     # 合约信息（无密钥）
    └── okx_config.example       # 凭据占位符模板
```

> ⚠️ 标记「含脱敏占位符」的文件：原硬编码的 SiliconFlow key 已替换为 `YOUR_SILICONFLOW_KEY_HERE`，运行时通过环境变量 `SILICONFLOW_KEY` 注入。

---

## 如何运行（通用步骤）

1. **填凭据**（每个子目录用自己的方式）：
   - 策略 A：复制 `okx_creds.example.json` → `okx_creds.json`，填入你的 OKX 模拟盘 key/secret/passphrase。
   - 策略 B：复制 `.env.example` → `.env`，填入 `OKX_API_KEY` / `OKX_SECRET_KEY` / `OKX_PASSPHRASE` / `SILICONFLOW_KEY`。
   - 策略 C：复制 `okx_config.example` → `okx_config`，填入 OKX 模拟盘三件套；`SILICONFLOW_KEY` 走环境变量。
2. **装依赖**：策略 A/B 用 `pip install` / `npm install`（见各目录 README）；策略 C 用 `veighna_evo_venv2` 或相应 Python 环境。
3. **跑**：各子目录 README 有具体命令（如 `python ai_monitor.py --once --live`、`node src/usstock-monitor.js`）。

所有请求都带 `x-simulated-trading: 1` 头，走 OKX 模拟盘环境，**不碰真钱**。

---

## 风控要点（各策略内置）

- 信心分低于阈值（如 60）不操作。
- 单币仓位上限（如 30% 资金）。
- 同标的冷却时间，防频繁交易。
- 减仓不会翻方向（reduce 防反向）。

---

## 免责声明

本仓库仅用于**量化策略研究 / 教育 / 模拟盘验证**，不构成任何投资建议。永续合约杠杆交易风险极高，一切实盘后果自负。请在 OKX 模拟盘充分验证后再考虑任何实盘操作。
