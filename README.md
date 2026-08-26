# OKX 模拟盘 · 量化策略 + 统一看板（开源 / 已脱敏）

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
| **EV · 加密策略** | `ev-crypto-trend/` | 双均线趋势（ERC 风险平价）+ AI 实时盯盘 | 加密永续 7 币（BTC/ETH/SOL/BNB/XRP/DOGE/XAU） | 动态 | 决策 + 执行 |

### 为什么是 A/B 对照？

账户 A 与账户 B **同源美股永续**，但采用两种不同的人机协作范式，用于对比效果：

- **A（双引擎）**：规则引擎（EMA 趋势）负责实际下单，AI 只做观察、输出建议，**从不自动下单** → 验证「AI 辅助、规则执行」是否更稳。
- **B（单引擎）**：DeepSeek 直接读取行情 + 持仓，输出多空决策并自动下单（TP 5% / SL 3% + 日内亏损闸 12%）→ 验证「AI 全权自主交易」的效果与风险。

> 截至开源日，账户 A 已实跑 5 天、有真实账本；账户 B 为新接管的对照账户，样本较短。两者数据**不可互相套用**（独立模拟盘账户、权益规模不同）。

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
