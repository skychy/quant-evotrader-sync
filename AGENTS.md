# AGENTS.md — 项目基建与防踩坑规范

> 本文件是 **Codex / AI 助手接手本项目时的强制阅读材料**。
> 面向 192.168.1.101 服务器上的三套常驻服务，以及 WEEX 行情链路的关键约束。
> 任何改动前先读本文件；违反红线会导致不可逆的实盘资金损失。

---

## 最高优先级汇报纪律（GitHub 同步链接）

> 本节优先级高于本文件其余全部内容。每次修改代码并提交后必须执行。

每次修改代码并执行 `git commit` 后：

1. 确认 `.git/hooks/post-commit` 已成功将代码推送到 `origin/main`
   （`https://github.com/skychy/quant-evotrader-sync.git`）；
   若网络波动未推上，**立即手动执行 `git push origin main` 补推**。
2. 每次完成任务向我汇报时，**必须在回复最末尾单独一行附上最新的 GitHub Commit 完整链接**，
   格式固定为：

   最新代码提交：https://github.com/skychy/quant-evotrader-sync/commit/<完整commit_hash>

---

## 1. 三套常驻服务定位（服务器 192.168.1.101）

| 端口 | 服务 | 配置 | 说明 |
|------|------|------|------|
| **8777** | EvoTrader v2 进化控制台 | `/opt/evotrader-v2` + `config-sim.yaml` | 基因进化 / 回测 / 控制台；systemd `evotrader.service`；uvicorn `web.server:app` |
| **8787** | LiveOps 实盘控制台 | `/opt/quant-agent` + `config-live.yaml` | **实盘**（`sandbox: false`）；systemd `trade-agent-live.service` |
| **8788** | LiveOps 模拟控制台 | `/opt/quant-agent-sim` + `config-sim.yaml` | **模拟盘**（`sandbox: true`）；systemd `trade-agent-sim.service` |

- 三个服务都监听 `0.0.0.0`，通过局域网浏览器直接访问 `http://192.168.1.101:<port>/`。
- **服务名（systemd）**：`evotrader.service`、`trade-agent-live.service`、`trade-agent-sim.service`。
- 重启 live/sim **必须用 systemctl**，不要 kill+nohup（会与 `Restart=always` 竞态、丢凭证）。

---

## 2. WEEX 深度接口硬约束：`limit=200`

- WEEX 行情 `depth` 接口 `/capi/v3/market/depth` **只接受 `limit=200`**，传更大值会返回 400 错误。
- 代码实现见 `web/weex_feed.py` 的 `_get()`：深度 limit 被强制 clamp 到 200。
- **改动时不得放开**这个上限；需要更深档位应另做多次请求聚合，而不是改 limit。

---

## 3. dnsfix.py — WEEX 出网 DNS 种子直连机制

- `quant-agent/tradeagent/dnsfix.py` 为 WEEX 域名预置**种子 IP**（`dns_seed` 配置项），
  绕过公共 DNS 污染 / 解析失败，保证出网行情稳定。
- 种子 IP 在配置里通过 `exchange.dns_seed` 声明（见 `config-live.yaml` / `config-sim.yaml`）。
- **改动规则**：WEEX 域名 IP 变更时更新 `dns_seed`，不要依赖公共 DNS 兜底。

---

## 4. 严禁开启默认实盘开关（红线）

- `config-live.yaml` 的 `runtime.dry_run` 与 `runtime.strategy_enabled` 是实盘开关。
- **红线**：
  - 默认保持 `dry_run: true`（纸面模式）、`strategy_enabled: false`。
  - **严禁**在未明确确认风控参数（`risk.max_leverage ≤ 5`、`risk_pct ≤ 2%`、
    `max_margin_pct ≤ 25%`、`max_daily_drawdown ≤ 6%`）的情况下把 `dry_run` 改为 `false`。
  - 把 `dry_run` 改回 `false`（恢复实盘）**必须**先跑 sim（8788）验证通过，
    并经项目负责人明确确认后才允许。
- 模拟盘（`config-sim.yaml`）的 `sandbox: true` 是隔离边界，**不得**改成 `false`。

---

## 5. 进化控制台路由（已迁移，勿回退）

- `/evolve` 与 `/api/evolve/*` 在 `api.py`（8787/8788）已改为：
  - `/evolve` → 302 重定向到 `api.evolve_base_url`（默认 `http://192.168.1.101:8777`）；
  - `/api/evolve/*`（GET/POST）→ 410 Gone，JSON 带 `{"error":"moved_to_evotrader","url":...}`。
- **不要**再改回 `from .evolve.bridge import get_route_request`——`tradeagent/evolve/` 子包已不存在，
  那样会重新引入 500 错误。
- `evolve_base_url` 默认值**不能写 `127.0.0.1`**（局域网浏览器访问 192.168.1.101:8787 时，
  302 跳到 127.0.0.1 会跳到用户本地电脑）；默认用 `http://192.168.1.101:8777`。

---

## 6. 归档目录

- `quant-agent/_archive/legacy-evolve/` 是历史遗留，**不参与开发 / 检索 / 测试**。
- 新逻辑写到活跃包（`quant-agent/tradeagent/`、`evotrader-v2/`），不要在 `_archive/` 里继续开发。

---

## 6b. 执行适配器双锁（EvoTrader v2 → WeexBroker）

- 入口：`evotrader-v2/web/executor.py`；工厂 `build_executor(backend, order_enabled, sandbox, live_confirm, broker)`。
- 后端：`PaperExecutor`（默认，永不触达交易所）/ `WeexBrokerExecutor`（桥接控制台 `WeexBroker`）。
- **双锁红线**：
  - `order_enabled=False` → 无论 backend 填什么，一律静默降级 `PaperExecutor`；
  - `sandbox=True` → 放行（WEEX api-sim 模拟环境）；
  - `sandbox=False` → **必须** `live_confirm == "LIVE_WEEX_CONFIRMED"`，否则抛 `LiveSafetyError` 拒绝初始化。
- **精度硬约束**：数量必须过 `round_qty`（开仓向下、平仓向上），止损/止盈价格必须过 `round_price`；
  取整后为 0 的数量**本地拒绝、不发请求**（避免 -1054 被当瞬时故障重试 4 次）。
- **对账循环**：`LiveEngine._reconcile_before_decision()` 在每根 K 线收盘、AI 决策前执行；
  交易所已无本地仓 → 判定外部止损/手动平仓 → 清本地 position/pending、结束本局、写
  `data/exec_trades.jsonl`、QQ 通知。拉取交易所持仓失败时**跳过**（绝不误清本地仓位）。
- 配置来源：控制台主配置的 `live` 段，或 evolve 工作目录 `evolve_config.json` 的 `live` 段
  （`order_enabled` / `sandbox` / `live_confirm` / `notional_usdt` / `leverage`）。

---

## 7. Git 基线与自动同步

- 本仓库在 `work/handover/`，主分支 `main`，远程 `origin` = `https://github.com/skychy/quant-evotrader-sync.git`。
- `.gitignore` 已排除 `__pycache__/`、`.env*`（保留 `.env.template`）、`*.parquet`、
  `*.db`、`*.log`、`*.jsonl`、`*.pkl`、`data/`、`*.bak`、`*.png` 等运行产物与大数据。
- **提交后自动推送**：`.git/hooks/post-commit` 会在每次 `git commit` 后自动执行
  `git push origin main`。若推送失败仅打印提示，不阻断本地提交。

### 推送纪律（强制）

**每次完成代码修改并提交后，必须确认已自动推送至 `origin/main`**，并在汇报末尾附上最新的
GitHub commit 链接，格式：

```
https://github.com/skychy/quant-evotrader-sync/commit/<commit_hash>
```

推送前自检：`git status` 干净、`git rev-parse HEAD` 与 `git rev-parse origin/main` 一致。
若钩子未生效，手动执行 `git push origin main` 后再汇报。

### 敏感信息红线（已执行一次历史重写）

- 源码**不得内嵌任何真实凭据**：凭据只走环境变量或本机文件（如
  `PA_RESERVE_CREDENTIAL` / `~/.pa_agent/reserve.key`）。
- 文档与配置中的内网地址一律使用示例段（`192.168.1.10` / `192.168.1.20` / `192.168.1.30`），
  不得写入真实主机 IP。
- 新增文件提交前，务必确认未被 `.gitignore` 应排除却误纳入（尤其 `.env`、`*.db`、`data/`）。
