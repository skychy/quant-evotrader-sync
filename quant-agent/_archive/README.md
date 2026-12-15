# _archive/ — 归档目录

本目录存放已被移除出活跃代码路径、但保留留档价值的代码。

> **规则**：归档目录里的代码不参与后续开发、检索与测试。
> 新逻辑一律写到活跃包（`quant-agent/tradeagent/`、`evotrader-v2/`）下，
> 不要在本目录里继续开发。

## 内容

### legacy-evolve/ — 旧版 EvoTrader（历史遗留）

- **来源**：`quant-agent/legacy-evolve/`（原位置）。
- **状态**：已被 EvoTrader v2（8777）取代。api.py 已把 `/evolve` 与 `/api/evolve/*`
  重定向到 `http://192.168.1.10:8777`，此目录不再有任何活跃引用。
- **归档原因**：旧版进化引擎（batch1-4），全库无任何 Python 引用；
  保留留档价值，同时避免后续检索与测试误扫到它造成干扰。
- **勿再开发**：不要在上面新增功能，参考请直接用 `evotrader-v2/evolve/`。
