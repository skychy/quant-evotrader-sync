# -*- coding: utf-8 -*-
"""进化交易员（EvoTrader）模块。

自有「策略基因」体系：结构化 JSON 描述入场规则与出场管理，
由 LLM（OpenAI 兼容端点）生成/变异，经历史行情回测验证，
按胜率、收益、回撤综合得分逐代淘汰进化。

三种运行模式：
  learning  默认。只做回测与进化，不产生任何订单。
  paper     纸面成交：用最新行情按回测同规则模拟成交并记账，不触达交易所。
  live      实盘下单：切档需确认词 LIVE；下单另需 live.order_enabled，
            且仍受 8787 实盘总开关（dry_run / strategy_enabled / 硬风控）双重保护。
            经控制台 broker（api-sim 模拟盘 / api-contract 实盘，同一把 Key）真实下单，
            下单前过本地风控护栏。部署在控制台同机时自动复用其 exchange 配置与 Key。

数据源：synthetic / weex / binance / console，默认 7200 根，三段切分 train/valid/test。
进化：LLM 生成/变异策略基因 → 历史回测 → fitness 评分 → 逐代淘汰，valid 晋级门槛 + walk-forward。

本模块独立于控制台的 strategies / engine / risk 实现，自带数据获取、
回测器和 HTTP 服务，不修改控制台任何现有文件即可运行。
"""

__version__ = "1.0.0"
