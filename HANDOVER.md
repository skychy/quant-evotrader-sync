# 量化交易系统 · 项目交接总览

> 面向 Codex 接手审核 / 后续开发。本包把 LXC 服务器 `192.168.1.10` 上的**全部量化交易项目**整合为一个交接单元。

## 一、项目全景（三服务）

| 服务 | 端口 | 部署目录（服务器） | 子项目 | 定位 | 状态 |
|---|---|---|---|---|---|
| **EvoTrader v2** | 8777 | `/opt/evotrader-v2` | `evotrader-v2/` | 自主进化交易 AI（原版项目结构 + 基因进化控制台） | `evotrader.service` active |
| **LiveOps 控制台·实盘** | 8787 | `/opt/quant-agent` | `quant-agent/` | Trade Agent 实盘环境（`config-live.yaml`，`sandbox:false`） | `trade-agent-live.service` active |
| **LiveOps 控制台·模拟** | 8788 | `/opt/quant-agent-sim` | `quant-agent/`（同套代码双环境） | Trade Agent 模拟盘环境（`config-sim.yaml`，`sandbox:true`） | `trade-agent-sim.service` active |

**三者同机**（`192.168.1.10`，root/trader 用户），共用一个 `.venv` 体系与 `/etc/trade-agent/` 配置目录，`EvoTrader v2` 复用 LiveOps 控制台的 broker / QQ 机器人 / 大模型配置。

## 二、项目间关系

```
                    ┌────────────────────────────────────┐
                    │  /etc/trade-agent/ (共享配置)       │
                    │  agent.env   WEEX/Gate/AI 密钥(env) │
                    │  config-live.yaml (8787)            │
                    │  config-sim.yaml  (8788)            │
                    └───────────────┬────────────────────┘
                                    │
        ┌───────────────────────────┼───────────────────────────┐
        │                           │                           │
        ▼                           ▼                           ▼
  EvoTrader v2 (8777)        LiveOps live (8787)         LiveOps sim (8788)
  /opt/evotrader-v2          /opt/quant-agent           /opt/quant-agent-sim
  evolve/ + sim/ + web/      tradeagent/ (live config)  tradeagent/ (sim config)
  复用: broker/qqbot/config  独立 venv + config-live    独立 venv + config-sim
```

- `EvoTrader v2` 的 `PYTHONPATH` 含 `/opt/quant-agent`（复用 `tradeagent.broker.WeexBroker`、`tradeagent.qqbot`、`tradeagent.config`）。
- LiveOps live/sim **同源**：`engine.py`、`broker.py`、`run.py` 完全一致；仅 `api.py` 有差异（sim 把 `/api/evolve/*` 重定向到 8777）。
- `EvoTrader v2` 的进化控制台 `/evolve` 是**权威**实现；LiveOps 控制台导航里的"进化交易员"入口已指向 8777。

## 三、代码来源与完整性

交接包内代码以**服务器实测版本为准**（本地工作区为旧快照，已弃用）。已逐文件 sha256 校验一致：

| 子项目 | 文件数 | Python 编译 | 校验 |
|---|---|---|---|
| `evotrader-v2/` | 116 | ✅ 全过 | 关键 8 文件与服务器 SAME |
| `quant-agent/` | 169 | ✅ 全过 | live 版源码一致；sim 版 `api.py` 单独保留 `.sim` |

## 四、安全状态（交接时）

| 项 | 状态 |
|---|---|
| EvoTrader v2 | `mode=learning`、`live.order_enabled=false`（真实下单默认关闭） |
| LiveOps live (8787) | `dry_run:true`、`strategy_enabled:false`、`enabled:false`（安全，不会自动下单） |
| LiveOps sim (8788) | `dry_run:false`（模拟盘真实撮合）、`sandbox:true` |
| 交易所凭证 | 全部走环境变量 `EX_API_KEY/SECRET/PASSPHRASE`，**交接包不含真实值** |

## 五、目录结构

```
handover/
├── HANDOVER.md                    ← 本文件（总览）
├── config/                        配置模板（密钥已脱敏）
│   ├── config-live.yaml           (8787 实盘)
│   ├── config-sim.yaml            (8788 模拟)
│   └── agent.env.template         (环境变量模板，值 <REDACTED>)
├── evotrader-v2/                  自主进化交易 AI（8777，核心）
│   ├── README.md                  项目说明（含目录/运行/规则）
│   ├── DELIVERY-EVO-V2.md         v2 交付记录
│   ├── evolve/                    基因进化控制台（engine/gene/backtest/…）
│   ├── sim/                       回测引擎（实盘共用）
│   ├── web/                       实战看盘 FastAPI（server.py + live.py + static）
│   ├── microstructure/            订单流/热力图/回放
│   ├── knowledge/                 seed 资料 / 经验卡
│   ├── tests_evolve/              evolve 测试（106 项）
│   ├── tests/                     原版测试
│   └── deploy/evotrader.service   8777 服务
└── quant-agent/                   LiveOps 控制台（8787 live + 8788 sim）
    ├── tradeagent/                主包（engine/broker/risk/api/qqbot/webui/…）
    │   ├── api.py                 live 版（含 /api/evolve 路由引用）
    │   ├── api.py.sim             sim 版（evolve 重定向到 8777）
    │   └── webui/                 控制台前端（app.js/index.html/pnl/positions/…）
    ├── legacy-evolve/             旧版进化引擎（batch1-4，历史遗留，已被 8777 取代）
    ├── tests/                     sim 控制台测试
    ├── deploy/                    trade-agent-live.service / trade-agent-sim.service
    └── requirements.txt
```

## 六、启动 / 停止（服务器 192.168.1.10）

```bash
# EvoTrader v2 (8777)
sudo systemctl restart evotrader.service
sudo systemctl status evotrader.service

# LiveOps 实盘 (8787)
sudo systemctl restart trade-agent-live.service
# LiveOps 模拟 (8788)
sudo systemctl restart trade-agent-sim.service

# 全部状态
systemctl list-units --type=service --state=running | grep -E 'evotrader|trade-agent'
```

健康检查：
```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8777/   # 期望 200
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8787/   # 期望 200
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8788/   # 期望 200
```

## 七、接手后优先事项

1. **补全配置**：按 `config/agent.env.template` 填 `EX_API_KEY/SECRET/PASSPHRASE`、`AI_API_KEY`、`QQ_APP_SECRET`（真实值不入交接包）。
2. **本地大模型**：`192.168.1.20:8080/v1`（Qwen3:14B）当前不在线；在线 fallback 在 8777 `/evolve` 页面配置。
3. **WEEX 实盘下单**：EvoTrader v2 与 LiveOps live 均默认关闭真实下单（`order_enabled:false` / `strategy_enabled:false`），需人工确认后开启。
4. **测试**：`evotrader-v2/tests_evolve/`（106 项）与 `quant-agent/tests/` 可作为回归基线。
5. **历史产物**：服务器上 `/opt/quant-agent*` 下的 `rollback-*`、`DEPLOY-BACKUP-*`、`data-backup-*` 为历史回滚点，未并入交接包（避免误导接手），仅记录存在。

## 八、已知风险 / 限制

- 服务器 `/opt/quant-agent` 与 `/opt/quant-agent-sim` 各含大量 rollback/备份目录（占 150M+），接手时可清理。
- `quant-agent/tradeagent/api.py`（live 版）引用了 `tradeagent.evolve.bridge`，但 live 未安装 evolve 模块——若访问 `/api/evolve/*` 会 500；sim 版已改为 404 重定向到 8777。**建议**：live 版 `api.py` 同样改重定向到 8777。
- 交易所 DNS 污染（WEEX/Gate），配置里 `dns_seed` 已内建种子 IP；服务器直连出网不稳，EvoTrader 用种子 IP 重试。
