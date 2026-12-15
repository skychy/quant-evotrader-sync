# 自主进化交易 AI（EvoTrader）

基于 Self-Evolving Trader 项目结构改造，叠加基因进化控制台。去除原版作者信息。

## 一局的流程（回测、实盘一致）

1. **开局 plan**：AI 看最近 200 根（`WARMUP_BARS`）+ 已收盘的大周期，给出：市场周期（五类之一）、上方阻力、下方支撑、可选 `skip`（铁丝网，跳过 5-50 根再重判，一局最多 5 次，超了作废）。
2. 程序用上下价 ± `ATR_MULT`（默认 0.75）× ATR 画出两条区间带。
3. 价格碰到区间带后，**每根新 K 线收盘** AI 选一个动作：hold / place_stop / place_limit / cancel / modify / close。每根收盘只调用一次（加重试）。
4. 一局最多走 `MAX_BARS`=80 根。价格离区间超过 2 ATR 且无单无仓 → 让 AI 换区间（最多 3 次）。
5. 结局：止盈 / 止损 / 超时平仓 / 未成交 / 多次换区间未成交 / 多次跳过无机会。记录 R 值。

周期由 M15 判，大周期（H1）只定方向。

## 市场周期（五类）

极速上涨、极速下跌、上涨通道、下跌通道、震荡区间。

## 规则（已定）

- **下单死规则**：买单 tp1>entry 且 sl<entry，卖单反之；必须给 entry/sl/tp1/tp2。
- **TP1 盈亏比锁 1.0-1.5**：只在越界时由程序移**止损**，不改 tp1。
- **半仓出场**：到 tp1 平一半；剩半仓**保持原止损扛到 tp2，不移保本**（回测 96 局最优出场法）。
- **止损止盈按 K 线结构放，AI 判断**，程序只兜底。提示词明确不要剥头皮。
- **TP1 最小点距** `MIN_TP1_ATR` 默认 3：程序先算好点数（3×当前 ATR）写进提示词，不够打回重挑，最多 2 次，仍不够保持 AI 决策。
- **区间宽度** ≥ `MIN_TP1_ATR`×ATR：不够打回重画最多 2 次，仍太窄 → 当铁丝网跳过（skip=5）。
- 同根 K 线同时碰止损止盈，用 tick 判谁先到（`USE_TICK_FOR_SAME_BAR`）。

## 经验卡

- 按周期分文件 `knowledge/cards/{五周期}.jsonl`；每张卡存 100 根 M15 + 80 根 H1（带 EMA20）。
- 发给 AI 时截尾：M15 60 根 + H1 50 根（`CARD_SHOW_M15/H1`）；决策时实时行情仍是 100/80。
- 每次决策发盈利卡最多 30 + 亏损卡最多 30（`CARDS_PER_SIDE`），排除与当前局前后各 3 天重叠的卡。
- 某周期某侧攒到 45 张（`COMPRESS_TRIGGER`）→ 压缩一次，AI 选 30 张留下，被压掉的归档到 `knowledge/cards/compressed_out/`（不删），日志 `_compress_log.jsonl`。
- 卡按周期分文件存。某周期某侧攒够阈值会触发压缩。具体张数等统计不随仓库公开。
- 回测和实盘的卡**都写进同一个卡库** `knowledge/cards/`，AI 发卡时一起发；实盘新卡带 `symbol` 字段。
- 三重障碍标签（`sim/labels.py`）：每局自动打 `tb_label / mfe_R / mae_R / mfe_bar / hold_to_time_R`，留作训练模型的客观标签。

## 提示词结构（顺序重要）

**最新行情放在最底部（AI 注意力最高处），不要动。**

- decide 的 user：硬性要求（TP1 最小点距）→ 经验卡 → 大周期 H1（只给已收盘，防未来函数）→ 持仓/挂单状态 → 辅助数据（开关开才有）→ **当前周期 K 线（最后）**。
- plan 的 user：硬性要求（区间最小点距）→ H1 → 辅助数据 → 当前周期 K 线。
- system = 人设/规则 + 全部 seed 资料（`knowledge/seed/` 8 份，只读手写）。
- 重试纠正文字追加在 user 末尾；同根 K 线的多次重试在面板里并成一段，用"── 第 N 次 ──"分隔。

## 目录

```
sim/            回测引擎（实盘共用）
  engine.py       EpisodeRunner（begin/feed）；skip / 换区间 / 出场
  rules.py        TP1 盈亏比锁定
  ai_decider.py   plan/decide 两阶段 + 重试打回 + 流式钩子 + extra_context
  prompt.py       提示词拼装（build_plan_prompt / build_decide_prompt）
  llm.py          模型调用、chat_stream、extract_json、base/model/key 覆盖
  cards.py        经验卡抽取 / 发卡 / AI 压缩 / 归档
  labels.py       三重障碍标签；runner.py 批量并行；targeted.py 按周期定向跑
  data.py         读 parquet、ATR/EMA20（无未来函数）、H1_PROVIDER 钩子
  config.py       全部默认参数（改规则先看这里）
  dummy_decider.py 假 AI 回测基准；backtest_exit.py 出场法回测；report.py / labels_report.py / cards_stat.py 汇总
web/            实战看盘
  server.py       FastAPI，只绑 127.0.0.1:8777
  live.py         LiveEngine：行情轮询线程 + AI 决策线程 + SSE 流式 + 配置读写 + 落盘（_finalize / _check_labels）
  binance_feed.py K 线 / 价格；orderflow.py 订单流 + 期权；heat.py 挂单热力图 + 成交量分布
  static/         index.html、app.js、style.css、bg.js、vendor/lightweight-charts 4.2.3
viz/            回测回放器（serve.py + replay.html）
knowledge/      seed/ cards/ cards_live/
episodes/       回测局 97 个；episodes_live/ 实盘局（目前 0 个，端到端路径尚未验证）
```

## 数据（本机）

- K 线：`D:\MT5_K线数据\XAUUSD_M15.parquet`、`..._H1.parquet`（到 2026-09；`time` 秒级 Unix）
- tick：`D:\MT5_tick数据\tickmonths\XAUUSD_YYYYMM.parquet`（`ms` 毫秒级；`bid_p`/`ask_p` 为价格×100）

默认使用内置默认接口。API Key 可在设置页填写，或通过环境变量提供；切换 API URL 时请填写对应接口的 Key。**不要提交密钥。**

## 实战看盘

- 币安 USDⓈ-M 公开接口，无需 key。预设 XAUUSDT/XAGUSDT/BTCUSDT/ETHUSDT/SOLUSDT，也可手填（程序核对合约存在）。周期 5m/15m/30m/1h/4h，大周期自动配。
- 页面：顶栏品种+周期+价格+AI 状态+收盘倒计时；M15 主图 + H1 小图 + 右栏（决策/持仓/时间线/设置）。切换品种/周期只在设置页做。不显示战绩、今日 R、MT5 灯。
- 两个 AI 辅助开关（独立）：**订单流/期权辅助**（持仓量变化、主动买卖量、多空占比、期权墙、Max Pain、Put/Call、IV；期权接口用 `underlyingAsset=XAU`）；**热力图/成交量辅助**（挂单墙、现价±1ATR 挂单量比、成交量分布 POC/价值区）。原则：只给数字和中性描述、不下结论，取不到的部分自动跳过。
- 图上两层（可单独关）：挂单热力图（每 10 秒快照，青=买、红=卖）；成交量分布（近 72 小时 1 分钟 K 线估算，POC 金线）。
- 存盘（重启不丢，均在 .gitignore）：设置值 `web/.live_settings.json`；热力图分钟桶 `web/.heat_cache.jsonl`（保留 48 小时）；模型自定义 `web/.model_cfg.json`。

接口：`/api/state`（1s 轮询）、`/api/bars`、`/api/heat?since=`、`/api/trace`（最近一次发给 AI 的全文）、`/api/stream`（SSE）、`/api/config`（GET/POST）、`/api/toggle`、`/api/switch`、`/replay/`。

## 运行

```powershell
cd D:\cl\Self-Evolving_Trader

# 实战看盘（长期运行建议自己在终端起）
python -m web.server          # http://127.0.0.1:8777/

# 改了 .py 必须重启；只改 static 前端不用重启，但把 index.html 里 ?v= 加 1

# 回测
python -m sim.runner 6 1000 --parallel      # 并行跑 6 局，种子从 1000 起
python -m sim.runner 3 2000                 # 串行跑 3 局
python -m sim.targeted smart 6 2            # 按缺口最大的周期定向跑（每批 6 局，共 2 批）
python -m sim.dummy_decider                 # 假 AI 回测基准
python viz\serve.py                         # 回放器（先停掉实战服务，端口相同）
```

**回测基准**：改引擎/规则后 `python -m sim.dummy_decider`（假 AI，不走提示词）应仍输出固定的一组统计；数字没变说明引擎行为没变。基准数值记录在本地，不随仓库公开。

## 已知问题

- 出场法：三重障碍体检发现早期不少局平太早（浮盈没拿住）→ 改成"tp1 平一半、剩半仓扛原止损到 tp2"。该出场法以回测数据验证选优。
- 辅助数据（订单流/期权/挂单墙/成交量分布）是否有帮助**未评估**（勾上就用，不对比）。
- 币安限制：挂单深度每次最多 1000 档（黄金约覆盖现价上下 16 点，BTC 约 ±100 点）；不给历史挂单（热力图只能从服务启动起攒）；不提供清算热力图；成交量分布是 K 线估算，非逐笔。
- 具体回测胜率、盈亏比、每局记录等数据不随仓库公开，仅存本地。

## 先不做

- GRPO 先不做（等有显卡）。学习只靠经验库。
