# 进化交易员（EvoTrader · tradeagent.evolve）

独立子模块：自行生成 / 变异交易策略基因，用历史行情回测打分，按胜率、收益、
回撤逐代进化。**不依赖控制台已有策略（strategies.py / engine.py / risk.py 零改动）**，
纯 Python 标准库实现，不新增部署依赖（ccxt / PyYAML / qq-botpy 之外无第三方包）。
控制台导航入口为「进化交易员」，路由 `/evolve`；页面内英文名标注 EvoTrader。

- 默认 **learning（学习）模式**：只读历史 / 公开行情做回测推演，不产生任何订单。
- **live（实盘）执行器尚未实现**：配置批准 + 确认词齐备时模式可切到 live，
  但引擎会拒绝在 live 下运行进化循环——本版本任何路径都不会下单。
- 通知复用控制台 QQ 官方机器人的**出站**通道（`tradeagent.qqbot.QQClient`），
  不新增通知协议、不建公网回调、不含任何飞书代码。

## 1. 文件清单

新增（本轮全部改动均为新增文件）：

```
tradeagent/evolve/
  __init__.py       包说明
  __main__.py       CLI：serve / run / status / mode
  config.py         EvolveCfg 配置数据类 + JSON 读写 + 密钥落盘
  gene.py           策略基因 schema：校验、夹紧、指纹、6 个种子基因
  operators.py      随机生成 / 变异 / 交叉 / 锦标赛选择
  indicators.py     纯 Python EMA/RSI/ATR/唐奇安/MACD
  backtest.py       回测执行器 + 汇总指标 + 适应度
  market.py         行情 provider：binance / weex / console 本地历史 / synthetic
                    + 按 provider 分命名空间的本地缓存
  llm.py            OpenAI 兼容 LLM 客户端 + 多 provider 路由（主/兜底）
  advisor.py        让 LLM 按基因 schema 出候选策略
  notify.py         QQ 通知适配层（复用控制台出站通道）
  console.py        控制台只读聚合客户端（服务端持 token，五项 GET，逐项降级）
  insights.py       AI 决策卡 / 经验卡生成（确定性、不含虚构置信度）
  assist.py         ASSIST 只读问答（不落盘、不入事件流）
  engine.py         进化引擎：种群评分、繁殖、事件流、停止状态机、纸面推演、
                    决策卡/经验卡记录、数据源热切换
  store.py          工作目录落盘（原子写、JSONL 追加、经验卡星标）
  server.py         独立 HTTP 服务 + api.py 挂载桥（route_request）
  bridge.py         api.py 挂载桥的一次性并发安全加载器（get_route_request）
  webui/
    evolve.html     独立控制台页面（浅色外壳 + 深色实时推演面板）
    evolve.css
    evolve.js
tools/
  evolve_preflight.py     部署前基线核对（哈希 + 结构锚点，只读）
  evolve_baseline.json    本机基线（api.py / qqbot.py / qq_service.py / profile.js）
tests/
  test_evolve_gene.py     test_evolve_backtest.py   test_evolve_llm.py
  test_evolve_engine.py   test_evolve_server.py     test_evolve_stage_b.py
  test_evolve_env.py      sim/live 工作目录隔离、环境守卫
  test_evolve_mount.py    挂载鉴权回归 + api.py 源码审计
  test_evolve_bridge.py   挂载桥并发首调用只导入一次、失败可重试
```

修改：**无**。`webui/app.js`、`engine.py`、`risk.py`、`api.py`、`qqbot.py`、
`qq_service.py`、`config.py`、`run.py` 本轮均未改动。

## 2. 关键设计

### 策略基因（gene.py）

基因是结构化 JSON，不含可执行代码；LLM 只能在 schema 内填数值，异常输出
只会被夹紧或拒收，无法注入任意逻辑：

| 入场类型 | 参数（范围） |
|---|---|
| ema_cross | fast 5–60，slow 15–240（强制 fast < slow） |
| rsi_reversion | period 5–30，lo 15–45，hi 55–85（强制 lo < hi） |
| donchian_break | lookback 10–160 |
| macd_cross | fast 5–30，slow 15–60，signal 4–20 |
| atr_trend | ema 30–240，atr_n 10–30 |

出场：sl_pct 0.2%–8%（止损必开）、tp_pct 0–30%（0=关）、trail_pct 0–5%（0=关）、
max_hold_bars 8–500；方向 both/long/short；仓位 risk_pct 0.2%–5%（单笔风险占权益）。

### 回测器（backtest.py）

- 信号收盘确认，**次根 K 线开盘价入场**；手续费 + 滑点按 bps 计。
- 出场优先级：跳空止损 → 跳空止盈 → 止损（同 bar 保守按先止损）→ 止盈 →
  超时 → 信号反转；追踪止损只参考上一根 K 线前的峰值，避免未来函数。
- 仓位按 `权益×risk_pct÷止损距离` 计算，名义价值上限 5×权益；权益曲线逐 bar 标记市值。
- 数据末根强制平仓。训练段（前 70%）打分，**验证段（后 30%）只做样本外展示，不进适应度**。

### 进化循环（engine.py）

种子基因 → 每代：全种群回测打分 → 精英保留（默认 2）→ 锦标赛选择 →
变异 / 交叉 → LLM 候选（可选）→ 指纹去重 → 下一代。适应度：

```
fitness = 平均收益% × 1.0 + 胜率% × 0.15 − 最大回撤% × 0.8
        （交易数低于 min_trades 时额外重罚，防止“零交易冠军”）
```

每代把前 20 名个体写入 `evolve_results.jsonl`（胜率、平均收益、回撤、交易数、
验证段指标），重启后从 `evolve_state.json` 恢复种群与代数。

### 实时事件与停止（engine.py / server.py）

引擎维护带时间戳的事件环形缓冲（`deque(maxlen=1000)`，字段 `seq/ts/type`，
不落盘、不含密钥或完整 prompt）：

- `run_start` / `run_end`、`generation_start` / `generation_end` / `generation_aborted`；
- `candidate`：每个候选的 fitness、平均收益、胜率、回撤、交易数、来源；
- `llm`：provider 名称、成功/失败、候选数、错误摘要；
- `data_config` / `data_loaded`：数据源热切换与每个训练段加载结果（根数、区间）；
- `decision` / `experience`：每代生成的决策卡、经验卡（仅标题与编号）；
- `stop_requested`、`error`、`population_ready`。

`GET /api/evolve/events?since_seq=N&limit=200` 增量拉取；`status` 同时返回
`running`、`phase`、`current_generation`、`target_generations`、`event_seq`、
`latest_provider`。页面运行中每 1.5 秒轮询，停止后自动停轮询并补拉最后一批事件。

停止状态机：`idle → running → stopping → stopped`。`POST /api/evolve/stop`
立即返回 `{ok, stopping, phase, message}`，不阻塞 HTTP 线程；引擎在
**每个候选回测前、LLM 调用后、代际边界**检查停止事件，最多再完成当前一个
原子小步（单次回测或单次 LLM 调用）就退出，不会开启下一代。重复 stop 幂等，
不会重复发事件。

### 数据源 provider（market.py）

`data.source` 四选一，页面「数据源配置」热切换（运行中拒绝），保存进
`evolve_config.json` 并清空已加载训练段：

| source | 用途 | 说明 |
|---|---|---|
| `binance` | learning 默认 | 公开合约 K 线；`data.binance_base` 可指向可达镜像 |
| `weex` | paper/live 推荐 | WEEX 公开合约行情，无需签名，不读账户；最多 1000 根 |
| `console` | paper/live 推荐 | 只读控制台本地历史 `<项目根>/backtest_data`（CSV/JSON，`TRADE_BACKTEST_DIR` 可覆盖），不联网 |
| `synthetic` | 离线冒烟 | 确定性合成行情，测试与本地演示用 |

- learning 推荐 `binance`；paper/live 推荐 `weex` 或 `console`。推荐只是提示，
  不自动切换；**所有数据只用于历史回测，不进实盘、不读账户、不下单**。
- WEEX 公共行情域名存在 DNS 污染场景：直连失败时注入 `data.weex_seed_ips`
  种子 IP 重试一次；响应按时间升序、去重、丢弃未收盘 K 线，周期集合受
  `WEEX_INTERVALS` 限制，根数夹紧 50–1000。控制台源同理校验收盘时间。
- 缓存按 provider 分命名空间（`klines/{source}_...`，binance 沿用旧文件名），
  切源不会误用另一源的缓存；远端失败时可回退最近的旧缓存并标注。

### 决策卡 / 经验卡 / ASSIST / 控制台聚合

- **决策卡**（`insights.py` → `decisions.jsonl`）：每代结束为冠军写一张，
  含代次、模式、冠军与来源、fitness、训练/验证分段指标、数据源与 LLM 来源。
  全部数字来自回测结果，不生成虚构置信度；最多保留最新 500 条。
- **经验卡**（`experience.jsonl` + `experience_marks.json`）：归纳本轮
  有效/失效参数与市场条件；支持 `star/useful/ignored` 星标（原子写），
  页面按标记过滤、分页加载。
- **ASSIST**（`assist.py`）：只读问答，上下文仅含冠军摘要与回测指标
  （深拷贝、剔除密钥字段）；问题与回答**不落盘、不写入事件流**；LLM 未
  就绪时接口明确报错，页面禁用提问。
- **控制台只读聚合**（`console.py` → `GET /api/evolve/console`）：服务端用
  环境变量 token（默认 `AGENT_API_TOKEN`）请求控制台五个固定 GET
  （`/api/state`、`/api/pnl`、`/api/trades?limit=20`、`/api/risk/budget`、
  `/api/risk/rules`），**token 不下发浏览器**；浏览器只拿聚合后的白名单字段。
  单项失败只降级该项（`errors` 标注），控制台整体不可达时页面仍可用自身数据；
  客户端 3 秒缓存，避免页面轮询放大控制台压力。

### 模式门控（engine.set_mode）

| 模式 | 切换条件 | 行为 |
|---|---|---|
| learning | 默认 | 只回测推演，不下单 |
| paper | 确认词 `PAPER` | 回测 + 纸面推演记录（`paper_ledger.jsonl`，注明未触达交易所） |
| live | 配置 `live_enabled=true` **且** 确认词 `LIVE` | 可切模式；**执行器未接入，引擎拒绝运行** |

运行中禁止切模式；所有切换返回明确错误信息，页面按模式显示风险横幅。

### LLM（llm.py / advisor.py）

OpenAI 兼容 `/chat/completions`，支持 **primary + 可选 fallback** 两个端点：
primary 连接失败、超时、429/5xx、空响应或 JSON 解析失败时自动切 fallback；
调用成功即返回并记录 provider 名（`latest_provider`，每代结果与 status 可见）。
两者都失败时抛 `LLMError`，由 advisor 回退为纯随机变异，进化闭环不中断。

其他行为：429/5xx 自动重试；回复中的 JSON 支持代码块、前后杂文、截断修复。
`max_tokens` 默认 4096：Qwen3 等思考模型会先消耗 reasoning token，预算过小
（实测 1200）会导致 `content` 为空被误判为失败；连通性测试固定用 256。
密钥只从环境变量读取（默认 `EVOLVE_LLM_API_KEY` /
`EVOLVE_LLM_FALLBACK_API_KEY`），配置 JSON 只存变量名，页面/日志/接口
一律打码回显。

### QQ 通知（notify.py）

适配 `tradeagent.qqbot.QQClient.send(kind, openid, text)` 与 `parse_targets`：
`enabled=auto` 时跟随控制台 `qq.enabled`；目标取 `qq.push_targets`；
凭据仍走控制台原有 `QQ_APP_SECRET` 环境变量与 app_id。逐目标隔离失败，
不影响进化主循环。**qqbot.py / qq_service.py 无需任何改动。**

### 存储（工作目录）与 sim/live 隔离

默认由控制台主配置推导，**sim 与 live 严格分目录，绝不共写**。独立运行用
`--workdir` 指定时由操作者自担隔离责任（页面会显示实际目录）。

推导依据（按优先级）：

1. `runtime.state_file` —— 工作目录放在 state.json 的同一父目录，保证同盘可写；
2. env 判定 —— `runtime.env` 显式值（`sim`/`live`）优先；未配置时用
   `exchange.sandbox`：`true` = sim、`false` = live（与 `engine._env_kind()`
   的配置层规则一致）。

目录规则：`<state.json 父目录>/evolve-<env>`。env 无法判定时退回
`<配置目录>/evolve-data-<配置文件名>`，不同配置文件必然不同目录。
**不跟随 state.json 里的运行期 `env_override`**——目录必须在重启间稳定，
否则同一个目录可能在两次启动里归属不同环境，账本会串。

| 服务 | 主配置判定 | evolve 目录 |
|---|---|---|
| 模拟盘 8788 | `exchange.sandbox: true`（或 `runtime.env: sim`） | `/var/lib/trade-agent/evolve-sim/` |
| 实盘 8787 | `exchange.sandbox: false`（或 `runtime.env: live`） | `/var/lib/trade-agent/evolve-live/` |

再加一道**环境守卫**：工作目录首次创建时写入 `_env_guard.json` 记录归属
env；若之后的配置把另一环境指向同一目录，引擎在首个请求就拒绝复用并报错，
宁可不启动也不混写 sim/live 账本（`tests/test_evolve_env.py` 有对应测试）。

```
evolve_config.json    模式、进化、数据、通知、LLM 非密钥配置
evolve_state.json     种群 / 代数 / 冠军（原子写）
evolve_results.jsonl  每代前 20 名结果（追加）
paper_ledger.jsonl    纸面推演记录（追加）
klines/               行情缓存
_env_guard.json       环境归属标记（sim/live，防复用）
.env                  仅存 EVOLVE_LLM_API_KEY / EVOLVE_LLM_FALLBACK_API_KEY（回显一律掩码）
```

## 3. 大模型配置（主端点 + 在线兜底）

primary 可指向任意 OpenAI 兼容服务，fallback 为可选的在线兜底：

| 服务 | base_url | model 示例 |
|---|---|---|
| Ollama | `http://127.0.0.1:11434/v1` | `qwen2.5:14b` |
| vLLM | `http://127.0.0.1:8000/v1` | 部署的模型名 |
| LM Studio | `http://127.0.0.1:1234/v1` | 加载的模型名 |
| Herdsman（本机网关，示例） | `http://127.0.0.1:8080/v1` | `Qwen3:14B` |
| 在线 OpenAI 兼容（示例） | `https://api.example.com/v1` | 服务商模型名 |

Herdsman 若供局域网内其他机器使用，可把 base_url 换成宿主 LAN 地址（示例
`http://192.168.1.20:8080/v1`，请以实际地址为准；DHCP 环境建议在路由器固定
租约，不要把它当默认值写死）。Herdsman 不校验 Authorization，Key 可留空。

```json
{
  "llm": {
    "enabled": true,
    "base_url": "http://127.0.0.1:11434/v1",
    "model": "qwen2.5:14b",
    "api_key_env": "EVOLVE_LLM_API_KEY",
    "timeout_sec": 120,
    "max_tokens": 4096,
    "temperature": 0.8,
    "generate_per_round": 2,
    "fallback": {
      "name": "online",
      "enabled": true,
      "base_url": "https://api.example.com/v1",
      "model": "服务商模型名",
      "api_key_env": "EVOLVE_LLM_FALLBACK_API_KEY",
      "timeout_sec": 60
    }
  }
}
```

需要鉴权的服务把 key 写入 `<workdir>/.env`（页面保存也走同一路径）：

```
EVOLVE_LLM_API_KEY=...            # primary（本地服务通常留空）
EVOLVE_LLM_FALLBACK_API_KEY=...   # fallback
```

配置 JSON 里不出现明文；页面主端点卡片与 fallback 卡片分别显示打码 Key、
当前是否就绪、最近使用的 provider 与最近错误。保存后点「测试连接」会逐个
provider 测试并汇总结果。思考模型（Qwen3 等）请把 max_tokens 调到
≥ 2048（默认 4096）。

## 4. 使用方式

独立运行（推荐先本地试跑，合成行情不联网）：

```bash
python -m tradeagent.evolve serve --workdir data/evolve --synthetic --no-notify
# 浏览器打开 http://127.0.0.1:8790
python -m tradeagent.evolve run --generations 5 --population 12   # 无界面跑一轮
python -m tradeagent.evolve status
python -m tradeagent.evolve mode --mode paper --confirm PAPER
```

HTTP 接口（挂载后与控制台同 token 鉴权）：

```
GET  /api/evolve/status | /population | /results?limit=N
GET  /api/evolve/events?since_seq=N&limit=200      # 增量事件（页面实时进度）
GET  /api/evolve/decisions?limit=N                 # AI 决策卡
GET  /api/evolve/experience?limit=N&offset=N&mark= # 经验卡库（star/useful/ignored）
GET  /api/evolve/console                           # 控制台账户只读聚合（服务端 token）
POST /api/evolve/start  {"generations": 5}
POST /api/evolve/stop                              # 立即返回 stopping，后台原子步收尾
POST /api/evolve/mode   {"mode": "paper", "confirm": "PAPER"}
POST /api/evolve/live_approve  {"enabled": true}   # 仅学习用途，执行器未接入
POST /api/evolve/data   {"source": "weex", "symbols": [...], "interval": "1h", "bars": 1000}
POST /api/evolve/experience/mark  {"id": "exp-...", "mark": "star"}
POST /api/evolve/assist {"question": "..."}        # 只读解释，不落盘
POST /api/evolve/llm    {...}   /api/evolve/llm/test
```

## 5. 接入控制台最小改动清单（待与控制台负责人对齐后执行）

鉴权红线（已按负责人要求落实并有回归测试）：**GET 桥放在 `do_GET` 的
`/api/` 分支内、`_auth_ok()` 之后；POST 桥放在 `do_POST` 的 `_auth_ok()`
之后**，因此 evolve 接口完全继承控制台统一的鉴权策略：控制台配置了 token
则无 / 错 token 一律 401，不存在绕过路径（`tests/test_evolve_mount.py::
MountAuthTest` 用真实 `make_handler` 验证）；sim 按用户要求撤除 token 后，
`_auth_ok()` 空 token 放行，验收口径为无 token 直接 200。
`ApiSourceAuditTest` 在补丁存在后自动校验插入位置。

基于本地副本 `tradeagent/api.py`（1066 行）的锚点；远端不同则先按第 6 节核对。

**改动 1：GET 桥（在 `do_GET` 的 `/api/` 分支鉴权之后，第 448–451 行之间、
`if path == "/api/state":` 之前追加）**——`/api/` 分支内自动继承 X-Agent-Token 鉴权：

```python
                if path.startswith("/api/evolve/"):
                    from .evolve.bridge import get_route_request
                    code, payload = get_route_request()(
                        "GET", path, qs, None,
                        config_path=getattr(cfg, "_config_path", "config.yaml"))
                    self._send(code, payload)
                    return
```

`bridge.get_route_request()` 在进程内用锁只导入一次 `.evolve.server`；并发
首次请求不会同时触发重量级导入，导入失败也不缓存半成品（后续请求可重试）。

**改动 2：POST 桥（在 `do_POST` 的 `body = self._body()` 之后，第 614 行、
`if path == "/api/account/env":` 之前追加）**——位于既有 `_auth_ok()` 鉴权之后：

```python
            if path.startswith("/api/evolve/"):
                from .evolve.bridge import get_route_request
                code, payload = get_route_request()(
                    "POST", path, None, body,
                    config_path=getattr(cfg, "_config_path", "config.yaml"))
                self._send(code, payload)
                return
```

**改动 3：静态白名单（在 `do_GET` 第 435–437 行 `/app.js` 等元组之后追加）**
——只放三个精确文件名，**无目录前缀匹配、无回退**；`/evolve` 与现有静态路由
无冲突（`ApiSourceAuditTest::test_existing_routes_do_not_claim_evolve` 持续校验）：

```python
            if path == "/evolve":
                self._send_file(WEBUI_DIR / "evolve.html")
                return
            if path in ("/evolve.js", "/evolve.css"):
                self._send_file(WEBUI_DIR / path.lstrip("/"))
                return
```

**改动 4（部署时拷贝，不是代码修改）**：把
`tradeagent/evolve/webui/{evolve.html,evolve.css,evolve.js}` 复制到
`tradeagent/webui/`（页面通过 `/evolve` 直接访问；evolve.js 会自动读取控制台
localStorage 的 `agent_token` 作为 X-Agent-Token，挂载后无需手工填 token）。

**无需改动的文件**：`qqbot.py`、`qq_service.py`、`config.py`、`run.py`、
`engine.py`、`risk.py`、`webui/app.js`。若后续要在 QQ 里加入进化控制指令，
才需要动 `qqbot.py` 指令表 + `api.py` 的 `DANGEROUS_CMDS`——本轮刻意不做。

## 6. 部署流程与待办（本轮未上传、未改远端）

前置条件（本机已确认）：SSH 到 192.168.1.10:22 端口可达，但**本机没有现成
私钥、没有 ssh-agent 身份**，通道需负责人提供（或由有权限者代执行）。

api.py 是 live/sim 共用文件，**部署顺序固定如下，live 升级单独审批**：

1. **隔离方案确认（用户/负责人拍板）**：确认 sim 服务使用独立代码目录
   （不与其他进程共用同一份 api.py），并确认 sim/live 的主配置分别落入
   `evolve-sim/` 与 `evolve-live/`（按第 2 节推导表核对两台配置的
   `runtime.state_file` 与 `exchange.sandbox`）。**确认前不上传任何文件。**
2. **sim 先行（独立目录）**：在 sim 专属目录部署 `tradeagent/evolve/` 整目录、
   `tests/test_evolve_*.py`、`tools/evolve_preflight.py`，拷贝 3 个 webui 文件；
   先在 sim 目录以独立进程试跑（`python -m tradeagent.evolve serve` 或 `run`），
   此时完全不触碰 api.py。
3. **sim 打补丁**：`python tools/evolve_preflight.py --backup` 生成
   `tradeagent/api.py.bak-evolve-<时间戳>`（自动校验哈希一致，路径见输出），
   再按第 5 节改动 1–3 追加 api.py；重启窗口**另行找策略开发者确认，不在本轮执行**。
4. **sim 验证**：`/evolve` 页面、`/api/evolve/status`、`/api/evolve/events` 返回 200；
   本机 sim 已按用户要求撤除 token 鉴权，验收口径为无 token 直接 200
   （若某环境仍配置 token，则无 token 应为 401）。
5. **live 升级单独审批**：另起一轮核对（同样先 `--backup` 与 preflight 基线比对）
   与独立窗口，不与 sim 合并操作。

配套命令与基线：

- 基线核对：远端目录执行 `python tools/evolve_preflight.py --out remote_baseline.json`
  取回，与 `tools/evolve_baseline.json` 比对；漂移项逐条人工确认后再打补丁。
  基线覆盖 api.py 的**现状哈希 + 10 个结构锚点**（含 `_auth_ok`、`make_handler`、
  `/api/state`、静态段）以及 qqbot.py / qq_service.py / profile.js 的关键锚点；
  同时登记 `api.py.bak-evolve-*` 备份路径与哈希，比对时会提示备份是否可作回滚点。
- 当前本机基线（lf-sha16）：api.py `6fb559adc3b82339`、qqbot.py `9b7874033c784b8c`、
  qq_service.py `001f8d4248d5163f`、profile.js `8804dd4b55fd6f1d`。
- 数据源：远端若能直连 `fapi.binance.com` 用默认 source=binance；否则在
  evolve_config.json 配 `data.binance_base` 指向可达镜像。
- 回滚：恢复 api.py 备份并重启对应服务；evolve 目录可整体保留，不影响控制台
  既有功能（不重启就不会加载）。

## 7. 测试与冒烟（本机，2026-12-12）

- 单元测试 **105 项**（104 过 + 1 项挂载源码审计在补丁存在前按设计跳过）：
  `python -m unittest discover -s tests -p 'test_evolve_*.py'`
  （确定性回测、止损/止盈触发、风险敞口约束、样本切分、基因夹紧与指纹、
  LLM mock 服务与 JSON 修复、引擎闭环/模式门控/纸面账本/通知适配、HTTP 路由与 token、
  provider 路由与 fallback、max_tokens 下限、事件顺序与增量拉取、
  慢回测/慢 LLM 停止语义、密钥不落明文、sim/live 目录隔离、挂载桥并发首调用；
  Stage B 新增：WEEX/console 解析与过滤、缓存命名空间与降级、决策卡确定性
  与密钥排除、经验卡分页/星标、控制台聚合 token 头与逐项降级、数据源热切换
  校验、ASSIST 不落盘不入事件、快照字段、页面 HTML 契约）。
- Stage B 页面联调（独立服务 + 假控制台）：深色实时推演时间线（增量事件、
  火花线、进度条）、决策卡 4 张、经验卡星标过滤、控制台概览（权益/盈亏/预算/
  成交/风险规则/快捷链接）全部渲染；ASSIST 在未配 LLM 时正确禁用；无横向溢出。
- 独立服务冒烟（`--synthetic --no-notify`，learning）：`/health`、`/api/evolve/status`
  正常（executor_ready=false）；页面 200；HTTP 触发 2 代进化完成，冠军
  `atr_trend`，fitness 52.0；模式门控 409/200 行为符合预期；全程未触达交易所。
- 挂载桥冒烟（不修改 api.py，直接以临时 config.yaml + evolve_config.json 调
  `route_request`）：status 200、单代进化完成、paper 确认词门控、state/results
  落盘全部通过；工作目录按 `runtime.state_file` + env 正确推导到 `evolve-sim`。
- 鉴权回归（真实 api.py handler）：GET/POST `/api/evolve/*` 无 token → 401、
  错误 token → 401、正确 token 不被拒绝；`/health` 仍开放。
- 注意：挂载模式读取控制台 config.yaml 需要 PyYAML（requirements.txt 既有依赖，
  部署机本身已具备）；本机原先未装，已按 requirements 补齐。
- 本机无法直连 fapi.binance.com（网络侧超时），本地验证统一使用合成行情；
  远端部署时再验真实数据源。

## 8. 安全约束

- learning / paper 全程不导入任何券商接口；代码中不存在下单函数。
- live 模式无执行器，引擎在 `_run` 前即拒绝；`live_enabled` 默认 false。
- LLM 密钥仅落 `<workdir>/.env`，API 回显一律 `****` 掩码；配置 JSON 无明文。
- QQ 凭据沿用控制台环境变量，不在 evolve 内复制或落盘。
