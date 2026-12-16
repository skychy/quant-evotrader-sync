# EvoTrader v2 · 子项目交接说明（8777）

> 自主进化交易 AI。服务器 `/opt/evotrader-v2`，服务 `evotrader.service`（端口 8777）。
> 详细项目说明见本目录 `README.md`；本文件补充「交接时点」的运行状态与最近改动。

## 定位
基于 Self-Evolving Trader 原版项目结构改造，叠加**基因进化控制台**。AI 逐根 K 线推演：
开局判周期/区间 → 价格碰区间后每根收盘做决策（hold/挂单/撤单/改单）→ 止盈/止损/超时收局，记录 R 值。
回测与实盘同一套引擎，模拟成交（不真下单，与回测规则一致）。

## 核心模块
| 目录 | 作用 |
|---|---|
| `sim/` | 回测引擎（`engine.py` EpisodeRunner、`ai_decider.py`、`rules.py`、`prompt.py`、`llm.py`、`cards.py`、`labels.py`、`data.py`、`config.py`） |
| `evolve/` | 基因进化控制台（`engine/gene/backtest/operators/advisor/llm/market/store/insights/config/broker/notify/server` + `webui`） |
| `web/` | 实战看盘 FastAPI（`server.py`、`live.py` LiveEngine、`binance_feed.py`、`weex_feed.py`、`orderflow.py`、`heat.py` + `static/`） |
| `microstructure/` | 订单流/热力图/回放（`context/orderbook/profile/replay/storage/tradeflow/stream/options/symbols`） |
| `knowledge/` | `seed/`（8 份手写资料）+ `cards/`（经验卡按周期 jsonl） |
| `tests_evolve/` | evolve 相关测试（**106 项全绿**） |
| `deploy/evotrader.service` | 8777 服务（uvicorn，PYTHONPATH 含 `/opt/quant-agent`） |

## 数据源（当前支持）
- **币安现货**（`binance_spot`，默认）、**币安合约**（`binance`）、**WEEX 合约**（`weex`）、**MT5**、**TradingView**。
- WEEX 走公开行情（无 Key），`api-contract.weex.com`，DNS 污染用种子 IP 直连。
- 本地大模型 `192.168.1.20:8080/v1`（Qwen3:14B），当前可能不在线；可在 `/evolve` 配在线 fallback。

## 最近改动（交接时点已部署）
1. **WEEX K 线"已收盘不足"修复**：单页回 50 根、滤掉最新未收盘那根后 49 根 < 50 阈值 → 误报。已改：请求多要 1-2 根余量、阈值放宽到 45。
2. **WEEX 接入辅助数据**（订单流/热力图）：`/capi/v3/market/depth`（挂单墙，**limit 只接受 200**）、`/capi/v3/market/openInterest`（持仓量）。WEEX 支持持仓量+订单簿+成交分布，**无期权/IV/多空比**（币安专属，自动跳过）。
3. **币安/WEEX 都启用辅助**：`web/static/app.js` 新增 `isAssistSource`（含 weex），设置页「AI 辅助数据」「图上叠加」在 WEEX 下可用；`web/live.py` 用 `_ASSIST_SOURCES`，采集循环对 WEEX 降级只取 openInterest。
4. **在线模型兜底**：`sim/llm.py` 支持 fallback（本地慢/失败时切在线，`slow_sec` 阈值）。
5. **`/watch` 路由**：根路径 `/` = 进化控制台页，看盘页迁到 `/watch`（原 `/` 曾误为看盘页）。

## 运行与测试
```bash
# 服务器
sudo systemctl restart evotrader.service   # http://192.168.1.101:8777
# 回测（本地或服务器）
python -m sim.runner 6 1000 --parallel
python -m sim.dummy_decider               # 假 AI 基准，改引擎后应输出固定统计
# 测试（106 项）
PYTHONPATH=. python -m unittest discover -s tests_evolve -t .
```

## 安全状态
- `mode=learning`、`live.order_enabled=false`（真实下单默认关闭，开启需确认词 LIVE + broker）。
- `paper_enabled=true`（最新行情纸面成交推演，不下单）。

## 接手注意
- 依赖：fastapi / uvicorn / httpx / pyyaml / numpy / pandas / pyarrow；复用 `/opt/quant-agent`（`tradeagent.broker.WeexBroker`、`qqbot`、`config`）。
- 数据：K 线 parquet 在本机 `D:\MT5_K线数据\`；币安/WEEX 走公开行情接口。
- 经验卡统计（胜率/盈亏比）不随仓库公开，仅存本地。
