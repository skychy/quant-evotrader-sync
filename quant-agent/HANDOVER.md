# quant-agent 交接说明（LiveOps 控制台）

> 覆盖两个环境实例：**8787 live（实盘环境）** 与 **8788 sim（模拟盘）**。
> 两者共用同一套 `tradeagent` 源码，通过不同配置 + 不同 systemd 单元分开部署。

---

## 1. 项目定位

一个**策略扫描 + 下单执行**的交易控制台。与 8777 EvoTrader（自主进化研究）分工不同：
- 本控制台：**跑策略、按信号下单**（含 WEEX 合约，实盘/模拟盘两种环境）
- EvoTrader v2：逐根 K 线 AI 推演 + 基因进化，**只模拟成交**，不给真实仓位

本控制台提供 8777 所需的 **下单执行能力**（`WeexBroker`）与 **QQ 通知 / 配置文件**，是 EvoTrader 若要接实盘时的复用来源。

---

## 2. 两个环境实例

| 项 | live | sim |
|---|---|---|
| 端口 | **8787** | **8788** |
| systemd 单元 | `trade-agent-live.service` | `trade-agent-sim.service` |
| 部署目录（服务器） | `/opt/quant-agent` | `/opt/quant-agent-sim` |
| 配置 | `/etc/trade-agent/config-live.yaml` | `/etc/trade-agent/config-sim.yaml` |
| sandbox | `false`（实盘环境） | `true`（WEEX `api-sim` 沙盒撮合） |
| 下单开关 | `strategy_enabled: false` / `enabled: false`（**当前关闭**） | 视配置 |
| venv | 各自独立 `.venv` | 各自独立 `.venv` |

> ⚠️ live 是**实盘环境**（`sandbox: false`），但当前 `strategy_enabled: false`、`enabled: false`，**不会自动下单**。开启下单前必须先确认风控与凭证。

---

## 3. 目录结构

```
quant-agent/
├── requirements.txt              # Python 依赖
├── config.yaml                   # 参考配置（凭证走环境变量，无明文）
├── deploy/
│   ├── trade-agent-live.service  # 8787 单元
│   ├── trade-agent-sim.service  # 8788 单元
│   └── watchdog.sh              # 守护脚本
├── tradeagent/
│   ├── run.py                    # 入口（起 api + wsfeed）
│   ├── api.py                    # HTTP API + webui 静态托管（8787 用的 live 版）
│   ├── api.py.sim                # 8788 用的 sim 版（含 /evolve 重定向到 8777）
│   ├── engine.py                 # 策略引擎主循环
│   ├── broker.py                 # WeexBroker：下单/平仓/撤单/杠杆/持仓
│   ├── exchange_broker.py        # 交易所适配层
│   ├── risk.py                   # 风控（仓位/止损/限额）
│   ├── config.py                 # 配置加载（YAML + .env 凭证）
│   ├── strategies.py / scoring.py / allocator.py   # 策略与评分
│   ├── backtest.py / pnl.py      # 回测与盈亏
│   ├── ai.py / card.py / news.py # AI 辅助、经验卡、新闻
│   ├── qqbot.py / qq_service.py  # QQ 通知（EvoTrader 也复用）
│   ├── tradelog.py / wsfeed.py   # 交易日志、行情推送
│   ├── dnsfix.py                 # WEEX 出网 DNS 种子直连（关键）
│   ├── keystore.py               # 凭证存储
│   └── webui/                    # 控制台前端（index/pnl/positions/risk/trades/profile）
├── legacy-evolve/                # 旧版 EvoTrader（历史遗留，api 已重定向到 8777，勿再开发）
└── tests/                        # 单元测试（含 evolve 批次测试、P0 安全测试）
```

`config/`（本包顶层）额外提供了脱敏配置模板：`config-live.yaml`、`config-sim.yaml`、`agent.env.template`（密钥已 `<REDACTED>`）。

---

## 4. 核心模块速览

### `broker.py` —— 下单执行（最重要）
`WeexBroker` 提供：`place_market`、`place_stop`、`close_position`、`cancel_algo`、
`set_leverage`、`open_orders`、`positions`、`equity`、`round_qty`、`symbol_spec`。
- 失败**抛 `BrokerError`**，能正常返回即视为成功
- `sandbox=true` → WEEX 沙盒 `api-sim`；`false` → 实盘 `api-contract`
- **8777 EvoTrader 若要接实盘，直接复用此 broker**（方案已在前期调研中跑通，见顶层 HANDOVER.md）

### `config.py` —— 配置与凭证
- YAML 管结构参数；**凭证从 `.env` / 环境变量读**（`EX_API_KEY` / `EX_API_SECRET` / `EX_PASSPHRASE`）
- `dnsfix.py` 处理 WEEX 出网（服务器 IPv4 常被墙，靠种子 IP 直连）

### `engine.py` / `api.py`
- `engine.py`：策略扫描主循环
- `api.py`：HTTP 路由 + `webui/` 静态托管

---

## 5. 运行 / 部署

### 安装
```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
```

### 配置
1. 复制 `/etc/trade-agent/config-{live,sim}.yaml` 到本目录，填 `exchange` / `strategy` 段
2. 在 `.env`（或 `/etc/trade-agent/agent.env`）填 `EX_API_KEY` / `EX_API_SECRET` / `EX_PASSPHRASE`
3. 选环境：`sandbox: true`（sim，安全）或 `false`（live，实盘）

### 启动（systemd）
```bash
cp deploy/trade-agent-live.service deploy/trade-agent-sim.service /etc/systemd/system/
systemctl daemon-reload
systemctl start trade-agent-live.service     # 8787
systemctl start trade-agent-sim.service      # 8788
```

### 直连测试
```bash
curl http://127.0.0.1:8787/api/state    # live
curl http://127.0.0.1:8788/api/state    # sim
```

---

## 6. 测试

```bash
. .venv/bin/activate
python -m pytest tests -q        # 或 unittest
```
`tests/` 含 evolve 批次测试与 `test_p0_safety.py`（安全底线）。

---

## 7. 待修问题 / 已知风险（接手重点）

1. **live 版 `api.py` 引用不存在的 `tradeagent.evolve` 模块**
   - `/opt/quant-agent/tradeagent/` 下**没有** `evolve` 目录，访问 `/api/evolve/*` 会 500
   - **sim 版 `api.py`（本包 `api.py.sim`）已修好**：把 `/evolve` 重定向到 8777
   - **建议**：用 `api.py.sim` 的逻辑替换 live 版，或直接删掉 live 的 evolve 路由
2. **`legacy-evolve/` 是历史遗留**：旧版 EvoTrader 已独立成 8777，此目录仅留档，**不要再在上面开发**
3. **live 环境为实盘**（`sandbox: false`）：开启 `strategy_enabled` 前务必先确认风控参数与 `WeexBroker` 下单链路，且先跑 sim 验证

---

## 8. 与 EvoTrader v2 的关系

- EvoTrader（8777）会 `import tradeagent` 复用：`WeexBroker`（下单）、`qqbot`（通知）、`config`（凭证/DNS 种子）
- EvoTrader 的进化控制台在 8777 的 `/`，本控制台的 `/evolve` 页面已重定向过去
- 想让 EvoTrader 接实盘下单 → 复用本包的 `WeexBroker`（方案前期已验证可行）

详细背景见 **`../HANDOVER.md`**（顶层交接总览）。