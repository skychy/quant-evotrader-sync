# -*- coding: utf-8 -*-
"""配置加载：所有可调参数集中在 config.yaml，代码里不出现魔法数字。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


# 资产类别（P0 crypto-first）：
#   - "crypto" 是默认、当前唯一可交易类别；行为与改动前完全一致。
#   - "stock" 只做「可区分、可隔离、可扩展」，P0 执行层强制停用/拒绝，不下单。
VALID_ASSET_CLASSES = ("crypto", "stock")
DEFAULT_ASSET_CLASS = "crypto"


@dataclass
class ExchangeCfg:
    id: str = "weex"                 # weex | binance | okx | bybit | gate
    market_type: str = "swap"        # spot | swap
    symbol: str = "BTC/USDT:USDT"    # ccxt 统一符号；WEEX 原生用 BTCUSDT
    # 交易所级资产类别默认值。旧配置没有该字段时自动得到 crypto。
    asset_class: str = DEFAULT_ASSET_CLASS   # crypto | stock（stock 默认不可交易）
    sandbox: bool = True             # 模拟盘开关，实盘前必须为 True 跑通
    api_key_env: str = "EX_API_KEY"
    api_secret_env: str = "EX_API_SECRET"
    passphrase_env: str = "EX_PASSPHRASE"
    base_url: str = "https://api-contract.weex.com"
    # 模拟盘（合约仿真）域名。官方 2026-10-15 上线：
    #   "Replace the production domain with https://api-sim.weex.com;
    #    paths, request parameters, and signing rules remain the same."
    # 同一个 API Key 在两套域名上都能用，账户也各自独立 —— 实盘 0 不代表
    # 模拟盘 0，反之亦然。sandbox=True 时 broker 自动切到 sim_base_url。
    # 留空 = 从 base_url 派生（api-contract.* → api-sim.*）。
    # 不直接写死 api-sim，是为了让 base_url 指到本地假服务端时不被覆盖：
    # 测试里的 mock 必须真的打本地端口，不能偷偷跳去生产模拟盘。
    sim_base_url: str = ""
    # 现货域名。留空则自动从 base_url 派生（api-contract.* → api-spot.*）。
    # 测试要指到本地假服务端时必须显式填，因为派生规则认的是 api-contract 字样。
    spot_base_url: str = ""
    default_leverage: int = 5
    default_leverage_sim: int = 400    # 模拟盘默认杠杆（独立于实盘）
    # 出网代理。WEEX 的域名在国内被 DNS 污染，本机直连会超时。
    # 留空 = 自动探测（Windows 系统代理 → 环境变量，且逐个探活）；
    # 填 "direct" = 强制直连（配合 dns_seed 用，见下）。
    proxy: str = ""
    # DNS 种子：域名 → 真实 IP。WEEX 的 API 域名只是 DNS 被污染，IP 层没封，
    # 拿到真实 IP 就能直连，不需要代理。留空则只靠系统解析。
    # 例：{api-contract.weex.com: ["52.85.132.108"]}
    dns_seed: dict[str, list[str]] = field(default_factory=dict)
    # taker 手续费，单位 bps（万分之一）。用于成交明细拿不到时估算成本：
    # 交易流水里的 fee 是「按这个费率估的」，不是真实扣款。WEEX 合约 taker 约 5bps。
    taker_fee_bps: float = 5.0

    @property
    def api_key(self) -> str:
        return _env(self.api_key_env)

    @property
    def api_secret(self) -> str:
        return _env(self.api_secret_env)

    @property
    def passphrase(self) -> str:
        return _env(self.passphrase_env)


@dataclass
class RiskCfg:
    max_leverage: int = 10                # 最大杠杆上限（1~400，WEEX 支持到 400x），可在风控页调整
    max_risk_per_trade: float = 0.02      # 单笔最大亏损 / 总权益
    max_margin_pct: float = 0.25          # 单仓占用保证金 / 总权益
    max_daily_drawdown: float = 0.06      # 日回撤熔断线
    # 底层硬风控（HardRiskGuard）阈值。0 = 不启用该项限制。
    #   max_notional_usdt      单笔最大名义本金（USDT），超过直接拒绝下单
    #   max_daily_drawdown_usdt 日内最大亏损金额（USDT），与 max_daily_drawdown 取先到者
    max_notional_usdt: float = 0.0
    max_daily_drawdown_usdt: float = 0.0
    # 底层硬风控总开关（挂载护栏）。False 时 broker 不做发单前硬校验。
    hard_risk_enabled: bool = True
    max_open_positions: int = 2
    min_stop_pct: float = 0.004
    max_stop_pct: float = 0.05
    maintenance_margin_rate: float = 0.005
    liq_buffer_pct: float = 0.002         # 止损必须离强平价至少这么远
    protection_stop_pct: float = 0.02     # 兜底止损：持仓无保护单时自动补挂
    signal_cooldown_sec: int = 300        # 同方向信号冷却，防止止损后立刻反手再进

    # ── 执行保护（对标 Freqtrade / Hummingbot）──
    # 同币种反向冲突：已有持仓的币种禁止再开反向单（避免对冲白交两份手续费）
    block_opposite_side: bool = True
    # 盘口点差保护：买一卖一价差 / 中间价 超过该比例时跳过市价开仓（防滑点穿仓）
    spread_guard_pct: float = 0.0015
    # 单策略失效熔断：连续止损 N 笔 → 暂停该槽位
    strategy_loss_streak_limit: int = 4
    # 单策略累计净亏损（USDT）达到该值 → 暂停该槽位；0 = 不启用
    strategy_loss_usdt_limit: float = 15.0

    # ── 「亏大赢小」专项风控 ──
    # 以损定仓：单笔最大亏损占权益比例（名义额 = equity * risk_pct / stop_pct）
    risk_based_sizing_enabled: bool = True
    risk_per_trade_pct: float = 0.025
    # 以损定仓的名义额上限（阶梯作战上限注入；None=不额外钳位）
    risk_based_notional_cap: float | None = None
    # 时间衰减止损：开仓 N 根 K 线未进入保本 → 提前小亏平仓（0 = 关闭）
    max_unprofitable_bars: int = 12
    # 大周期顺势过滤（HTF Trend Lock）：EMA 排列 + ADX 强度
    htf_filter_enabled: bool = True
    htf_timeframe: str = "4h"
    htf_ema_fast: int = 50
    htf_ema_slow: int = 200
    htf_adx_threshold: float = 20.0
    # 单币种止损冷却期：某交易对刚触发止损平仓后，冷却期内拦截同币种同方向新开仓
    # （防剧烈插针行情连续二次扫损）。0 = 关闭。
    cooldown_minutes_after_sl: float = 45.0

    # 利润锁定：赚够目标利润就把本金划回现货/理财，只用盈利部分继续跑
    profit_lock_enabled: bool = False      # 默认关闭，避免影响现有用户
    profit_lock_principal: float = 50.0    # 初始本金（USDT）
    profit_lock_target: float = 50.0       # 目标利润（USDT），赚够就把本金划走
    profit_lock_to_account: str = "SPOT"   # 划到 SPOT（现货）或 FUNDING（理财）
    # 每日亏损限额（USDT，0=不限，默认关闭）：当日已实现净亏损达到该值后
    # 停止开新仓（不砍已有持仓，止损仍生效）。对标 Freqtrade 的日亏损保护。
    daily_loss_limit: float = 0.0
    # 分档动态止盈（对标 Freqtrade minimal_roi），默认空=关闭。
    # 每档 {"pct": 浮盈百分比阈值, "close": 到达该档时累计应平掉的比例(0~1)}。
    # 示例：[{"pct":1.0,"close":0.3},{"pct":2.0,"close":0.6},{"pct":3.0,"close":1.0}]
    #   → +1% 减30%、+2% 再减30%（累计60%）、+3% 清剩余40%。
    # sim/live 同一条代码路径，只由 _env_kind() 决定告警文案与记账标记。
    take_profit_roi: list[dict] = field(default_factory=list)
    # 总开关：False 时停用策略自动市价平仓（动态止盈/追踪止损）。
    # 关闭后引擎不再主动下市价减仓/平仓单，已有止损/保护单仍挂在交易所。
    # 手动平仓（网页/QQ 的 close_slot、close_all）不受此开关影响。
    auto_close_enabled: bool = True
    # 追踪止损（对标 Freqtrade trailing_stop_loss，默认关闭）：
    #   浮盈达到 trail_activate_pct 后启动追踪，价格从最高点回撤 trail_stop_pct
    #   时自动把止损上移到该回撤位。解决"盈利后止损不跟，回吐利润"的问题。
    trailing_stop_enabled: bool = False
    trailing_stop_pct: float = 0.01        # 启动后允许的回撤幅度（1%）
    trail_activate_pct: float = 0.008
    # R 倍数退出体系（默认关闭，保证 live 不因升级代码改变行为）：
    # True 时止盈/保本/追踪全部按「该槽位初始止损的 R 倍数」执行，
    # 槽位按策略类别选择 exit_profiles 中的档案；False 时走原来的
    # 固定百分比止盈 + 固定百分比追踪（trailing_stop_enabled）。
    r_exit_enabled: bool = False
    # 退出档案覆盖：{ "trend": {"tp_r":[...], "be_at_r":1.0, "trail":{...}} }
    # 与内置档案（engine.EXIT_PROFILES_BUILTIN）深合并，只覆盖给出的字段。
    # 只有显式开启 r_exit_enabled 的环境会读取本项。
    exit_profiles: dict = field(default_factory=dict)
    # 模拟盘绕过风控（仅 sim 生效，实盘恒 False）：
    # True 时模拟盘跳过熔断/日亏/持仓上限/杠杆/风险/保证金校验，自由跑策略测试。
    sim_risk_bypass: bool = False      # 浮盈达到 0.8% 才启动追踪（避免噪声）

    # ---- 费用感知退出（默认关闭，保证 live 行为不变）------------------------
    # 背景：WEEX 账户实际 taker 费率可能是 8bps（commissionRate 接口口径），
    # 而配置默认按 5bps 估算；「浮盈 +3U、扣完手续费实际 -67U」的根因之一
    # 就是费率估低了 + 出场价用了滞后的 mark。
    # 打开后：
    #   1) 止盈触发改按「扣开+平双边手续费及滑点缓冲后的净盈利」判断，
    #      净利低于 exit_min_net_profit_usdt 时暂缓，不推进档位；
    #   2) 平仓归档优先拉交易所成交明细（realizedPnl/commission）+ 资金费，
    #      拿不到才回退估算并在账本标 is_estimate；
    #   3) 页面浮盈展示用净额。
    # 只应在确认过的模拟盘环境打开；实盘保持 False。
    fee_aware_exit_enabled: bool = False
    exit_min_net_profit_usdt: float = 0.0   # 单次止盈要求的最低净利（USDT）
    exit_slippage_bps: float = 1.0          # 滑点缓冲（bps，按平仓名义计）
    exit_fee_refresh_sec: float = 3600.0    # 实际费率缓存有效期（秒）

    # ---- 四级持仓状态机（默认关闭，保证 live 行为不变）------------------------
    # 打开后每根收盘 K 线对持仓评估一次：valid 维持 / warning 仅标记 /
    # weakening 收紧止损到结构极值 / invalid reduceOnly 平仓并撤保护单。
    position_state_enabled: bool = False
    position_state_lookback: int = 8        # 结构极值回看根数
    position_state_ma_n: int = 10           # 动能均线根数
    position_state_warn_score: float = 0.35
    position_state_weaken_score: float = 0.60
    position_state_invalid_score: float = 0.85

    # ---- TP1 成交后"含手续费净保本" + 保护单核对（默认关闭，保证 live 行为不变）----
    # 打开后：TP1 部分止盈成交后，用实际费率把剩余仓位止损移到净保本价
    #   （多 entry*(1+fee_open)/(1-fee_close)，空 entry*(1-fee_open)/(1+fee_close)），
    #   按 tickSize 向上(多)/向下(空)取整；改单后 all_algos 核对保护单生效，
    #   记录 weex_sl_verified；核对完成后发一条精简 QQ 汇总卡片。
    tp1_net_breakeven_enabled: bool = False



@dataclass
class RuntimeCfg:
    poll_interval_sec: int = 3
    bar_timeframe: str = "1m"             # 兼容旧配置；策略周期以 strategy.timeframe 为准
    bar_limit: int = 200
    heartbeat_file: str = "/run/trade-agent/heartbeat"
    state_file: str = "/var/lib/trade-agent/state.json"
    dry_run: bool = True                  # True：只算不下单，只推告警
    log_level: str = "INFO"
    strategy_enabled: bool = True
    # 进程日志。留空 = 只打到 stdout 不落盘（原行为）。填了路径就落文件，
    # 超 size 自动轮转 —— 常驻进程不轮转的日志早晚把磁盘写满，
    # 而磁盘满之后 state.json 也写不进去，等于引擎失忆。
    log_file: str = ""
    log_max_mb: float = 8.0
    log_backups: int = 5
    # 交易流水。和进程日志分开放：进程日志是给排障看的（会被轮转覆盖），
    # 交易流水是给复盘/对账看的（只追加永不删）。合成一个文件的后果是
    # 三个月后想看「我一共赚了多少」，发现关键那几行被轮转掉了。
    trade_log: str = "data/trades.log"       # 人读：一行一笔，grep 亏损
    trade_jsonl: str = "data/trades.jsonl"   # 机读：一行一 JSON，jq 汇总


@dataclass
class ApiCfg:
    host: str = "0.0.0.0"
    port: int = 8787
    token_env: str = "AGENT_API_TOKEN"
    # 进化交易控制台已迁移到独立服务 EvoTrader v2（8777）。
    # 注意：默认值不能写 127.0.0.1 —— 用户从局域网浏览器访问 192.168.1.101:8787，
    # 若 302 跳到 127.0.0.1:8777 会跳到用户本地电脑。因此默认指向局域网可达地址。
    evolve_base_url: str = "http://192.168.1.101:8777"

    @property
    def token(self) -> str:
        return _env(self.token_env, "")


@dataclass
class StrategyCfg:
    """策略配置：name 指向策略库条目，params 由策略自带的 schema 校验。

    不再写死 fast/slow 字段 —— 策略库里有 18 个策略，每个参数集都不一样，
    硬编码字段等于把策略库锁死在双均线上。
    """
    name: str = "ema_cross"
    timeframe: str = ""     # 空则沿用 runtime.bar_timeframe
    stop_pct: float = 0.012
    params: dict[str, Any] = field(default_factory=dict)
    # 槽位级分档动态止盈（对标 Freqtrade minimal_roi）。
    # None=未设置 → 回落全局 risk.take_profit_roi；[]=该槽位显式关闭自动止盈；
    # 非空=[{"pct":浮盈%, "close":累计平仓比例(0~1)}]，逐档触发减仓落袋。
    # 模拟盘与实盘同一条代码路径（都用 reduce_position 减仓），不再只对实盘有效。
    tp_roi: list[dict] | None = None
    # R 倍数退出体系（只有 risk.r_exit_enabled=True 时生效）：
    #   exit_profile: 退出档案名（trend/momentum/mean_reversion），空=按策略类别自动选
    #   tp_r: 槽位级 R 分档 [{"r":1.0,"close":0.3}]；None=用档案；[]=关闭 R 止盈
    #   be_at_r: 到多少 R 把止损移到保本价上方（None=用档案；0=关闭）
    #   trail_atr_mult / trail_activate_r: 槽位级覆盖 ATR 追踪参数
    exit_profile: str = ""
    tp_r: list[dict] | None = None
    be_at_r: float | None = None
    trail_atr_mult: float | None = None
    trail_activate_r: float | None = None
    # 自适应下单校准：只改「执行参数」，不动策略原始信号逻辑。
    #   True 时，若按策略止损反推的名义额超过「作战上限 × 杠杆 × 95%」，
    #   自动向下缩放到 95% 上限成交（预留 5% 手续费缓冲），避免被硬风控拒单；
    #   若算出数量低于交易所 min_qty，则校验按 min_qty 开仓的理论止损额是否
    #   落在单笔风险上限内：安全则对齐 min_qty 放行，超风险则优雅跳过
    #   （ADAPTIVE_SKIP_RISK），不触发无效重试。
    adaptive_sizing: bool = True


@dataclass
class SlotCfg:
    """策略槽位：一个账户里并行运行的一条独立策略链路。

    槽位之间互不共享状态（各自的策略实例、周期、止损、冷却、仓位归属），
    只共享同一个账户权益和同一个风控预算池。
    """
    id: str = "slot1"
    symbol: str = ""             # 空则用 exchange.symbol；同一账户内不允许两个槽位同标的
    # 槽位级资产类别覆盖；空字符串=继承 exchange.asset_class。只显式填写才覆盖。
    asset_class: str = ""        # crypto | stock | ""(继承)
    enabled: bool = True
    risk_pct: float = 0.0        # 0 表示用 portfolio.default_slot_risk
    strategy: StrategyCfg = field(default_factory=StrategyCfg)


@dataclass
class PortfolioCfg:
    """组合层风控：所有槽位加起来的敞口上限。"""
    default_slot_risk: float = 0.01      # 单槽位默认单笔风险 / 总权益
    max_total_risk: float = 0.04         # 全部槽位同时在险金额上限 / 总权益
    max_gross_margin_pct: float = 0.60   # 全部仓位保证金合计上限 / 总权益
    max_slots: int = 4                   # 同时运行的槽位数量硬上限


@dataclass
class LadderCfg:
    """棘轮滚雪球阶梯：50U 初始作战本金 + 隔轮划转/扩容。

    规则（仅实盘生效，模拟盘完全跳过）：
      * 作战上限 cap 从 base_cap_usdt 起步，每「完成一轮」+step_usdt；
      * 触发条件：空仓 且 权益 >= 当前 cap + step_usdt；
      * 奇数轮（第 1、3、5… 次）：把 step_usdt 划转到 to_account（保本抽水），
        合约账户作战上限不变；
      * 偶数轮（第 2、4、6… 次）：不划转，cap += step_usdt（扩容），
        并联动放大底层硬风控的单笔名义额上限为 cap × 杠杆。

    与 profit_lock 的关系：ladder.enabled=True 时自动跳过旧 profit_lock，
    避免同一次盈利被重复划转。
    """
    enabled: bool = False                # 默认关闭；显式打开才启用
    base_cap_usdt: float = 50.0          # 初始作战本金上限（USDT）
    step_usdt: float = 50.0              # 每轮利润步长（USDT）
    to_account: str = "FUNDING"          # 划转目标：FUNDING（资金账户）/ SPOT（现货）
    # 触发轮次的奇偶约定：奇数轮划转保本、偶数轮扩容（写死为规则，不开放配置）
    # 手续费缓冲：名义额上限 = cap × 杠杆 × (1 - fee_buffer_pct)
    fee_buffer_pct: float = 0.05

    @property
    def step(self) -> float:
        return max(1.0, float(self.step_usdt or 50.0))

    @property
    def base(self) -> float:
        return max(1.0, float(self.base_cap_usdt or 50.0))


@dataclass
class UICfg:
    """个人中心展示用：昵称、等级、汇率。纯展示，不参与任何交易判断。"""
    operator: str = "Skychy"          # 昵称
    level: str = "普通用户"            # 等级标签
    avatar: str = ""                  # 头像 URL，空则用昵称首字
    fx_usdt_cny: float = 7.13         # 1 USDT ≈ ? CNY（离线环境不联网取，手填）
    show_raw_balance: bool = True     # 页面上是否展开原始字段（排查 0.00 用）


@dataclass
class AICfg:
    """AI 复核配置（策略打分的旁路意见，不影响任何交易判断）。

    默认关闭：没配 key 就发请求只会得到一堆 401 告警，不如显式开着才跑。
    开关和字段都能在个人中心的弹窗里改，改完落 state.json 热生效。
    """
    enabled: bool = False
    provider: str = "deepseek"        # deepseek | qwen | kimi | zhipu | openai | custom
    base_url: str = ""                # 空 = 用 provider 预设
    model: str = ""                   # 空 = 用 provider 预设
    api_key: str = ""                 # 明文兜底，正常走 .env 的 api_key_env
    api_key_env: str = "AI_API_KEY"
    timeout_sec: int = 30
    max_tokens: int = 1200
    temperature: float = 0.2
    # 快慢模型分级 + 本地推理节点（收口自 evotrader-v2，个人中心统一管理）
    fast_model: str = ""
    reasoning_model: str = ""
    local_base_url: str = ""
    local_model: str = ""
    # 成本估算单价（每百万 token，USD）。本地模型填 0；只用于展示累计金额。
    price_prompt_per_mtok: float = 0.27
    price_completion_per_mtok: float = 1.10
    # 每根收盘 K 线自动 AI 复核（默认保持 False，需用户确认后再开：
    # 打开后每个周期收盘都会触发一次 review，会计入 token 成本）。
    # 去重按 K 线收盘时间戳，同分 30 分钟内 ai.review 自带缓存不会再烧 Token。
    bar_review_enabled: bool = False

    @property
    def key(self) -> str:
        """密钥：环境变量优先，其次明文。和 ai.api_key() 保持一致。"""
        return _env(self.api_key_env) or self.api_key


@dataclass
class QQCfg:
    """QQ 官方机器人配置。密钥只走 .env，非敏感字段落 state.json。"""
    enabled: bool = False
    app_id: str = ""
    app_secret: str = ""
    app_secret_env: str = "QQ_APP_SECRET"
    admin_openids: str = ""
    # 白名单：未配置时自动记录首个私聊用户 OpenID 便于绑定
    owner_openids: str = ""
    push_targets: str = ""          # user:OPENID,group:OPENID
    push_alerts: bool = True
    push_gate_news: bool = True
    news_interval_sec: int = 300
    agent_url: str = "http://127.0.0.1:8787"
    token_env: str = "AGENT_API_TOKEN"
    # 互动按钮卡片（Keyboard / INTERACTION_CREATE）
    enable_buttons: bool = True
    button_template_id: str = ""     # 可选：QQ 开放平台的卡片模板 ID；空则降级纯文本
    # 全量卡片化：所有消息（推送/回复/确认/告警）统一走免模板 Markdown 卡片
    all_messages_card: bool = True
    # 分级通知路由（防模拟盘刷屏）：
    # 实盘全量推送；模拟盘默认只推 protection 告警与每日 digest 战报
    notify_live: str = "all"          # all | protection,digest | none
    notify_sim: str = "protection,digest"
    # 每日战报推送时刻（24 小时制，0~23）；0 = 关闭每日战报
    daily_report_hour: int = 8
    # 高危动作二次确认有效期（秒）
    confirm_ttl_sec: float = 15.0
    # ── QQ 机器人终极交互升级 v2 ──
    # 数字快捷接力：卡片底部提示「回复 1/2/3」，管理员 60 秒内直接回复数字路由
    numeric_relay_sec: float = 60.0
    # 高危操作 4 位随机数字确认码有效期（秒）：一键清仓/解锁/晋升实盘/单币平仓
    pin_ttl_sec: float = 30.0
    # 55 分钟被动窗口配额保护：管理员最近一次有效 (last_msg_id,last_msg_ts,msg_seq)
    # 55 分钟内优先走被动回复不扣月度主动配额；超出则模拟盘非紧急通知汇总至每日战报
    passive_window_min: float = 55.0
    # 跨进程心跳看门狗：轮询 8777/8787/8788 的间隔与断流阈值
    watchdog_interval_sec: int = 60
    watchdog_stale_sec: int = 120
    watchdog_cooldown_sec: int = 900
    # 富媒体上传开关（qqbot-media:// 图文合一；失败自动降级纯文本卡片）
    rich_media: bool = True
    # 底部持久化中文菜单（权限受限静默降级）
    bot_menus: bool = True

    @property
    def secret(self) -> str:
        return _env(self.app_secret_env) or self.app_secret

    @property
    def token(self) -> str:
        return _env(self.token_env, "")


@dataclass
class Config:
    exchange: ExchangeCfg
    risk: RiskCfg
    runtime: RuntimeCfg
    api: ApiCfg
    strategy: StrategyCfg
    portfolio: PortfolioCfg
    slots: list[SlotCfg]
    ui: UICfg = field(default_factory=UICfg)
    ai: AICfg = field(default_factory=AICfg)
    qq: QQCfg = field(default_factory=QQCfg)
    ladder: LadderCfg = field(default_factory=LadderCfg)


def _build(cls: Any, data: dict[str, Any] | None) -> Any:
    """按 dataclass 字段过滤未知键，避免配置漂移直接 crash。

    注意：dict 值必须保留（strategy.params 本身就是 dict），只跳过真正的嵌套 dataclass 实例。
    """
    data = data or {}
    kwargs: dict[str, Any] = {}
    for f in fields(cls):
        if f.name not in data:
            continue
        if is_dataclass(data[f.name]) and not isinstance(data[f.name], type):
            continue
        kwargs[f.name] = data[f.name]
    return cls(**kwargs)


def _parse_tp_r(raw: Any) -> list[dict] | None:
    """解析 R 分档：[{"r":1.0,"close":0.3}]。None=未配置；[]=显式关闭。"""
    if not isinstance(raw, list):
        return None
    out: list[dict] = []
    for s in raw:
        if not isinstance(s, dict):
            continue
        try:
            r = float(s.get("r") or 0)
            close = float(s.get("close") or 0)
        except (TypeError, ValueError):
            continue
        if r > 0 and 0 < close <= 1.0:
            out.append({"r": r, "close": close})
    out.sort(key=lambda x: x["r"])
    return out


def _opt_float(raw: Any) -> float | None:
    if raw in (None, ""):
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _build_strategy(data: dict[str, Any] | None) -> StrategyCfg:
    data = data or {}
    params = data.get("params")
    tp_raw = data.get("tp_roi")
    tp_roi = None
    if isinstance(tp_raw, list):
        tp_roi = [
            {"pct": float(s.get("pct") or 0), "close": float(s.get("close") or 0)}
            for s in tp_raw
            if isinstance(s, dict) and s.get("pct") is not None and s.get("close") is not None
        ]
    elif isinstance(tp_raw, dict):
        tp_roi = tp_raw
    return StrategyCfg(
        name=str(data.get("name") or "ema_cross"),
        timeframe=str(data.get("timeframe") or ""),
        stop_pct=float(data.get("stop_pct") or 0.012),
        params=dict(params) if isinstance(params, dict) else {},
        tp_roi=tp_roi,
        exit_profile=str(data.get("exit_profile") or ""),
        tp_r=_parse_tp_r(data.get("tp_r")),
        be_at_r=_opt_float(data.get("be_at_r")),
        trail_atr_mult=_opt_float(data.get("trail_atr_mult")),
        trail_activate_r=_opt_float(data.get("trail_activate_r")),
    )


_QUOTE_SUFFIXES = ("USDT", "USDC", "BUSD", "USD", "BTC", "ETH", "PERP")


def sym_key(symbol: str) -> str:
    """把 BTC/USDT:USDT、BTCUSDT、btc_usdt 归一到同一个比较键（都是 BTC）。

    反复剥掉计价货币后缀，所以 ccxt 的 "BTC/USDT:USDT" 和 WEEX 原生的 "BTCUSDT"
    会得到同一个键 —— 这是"同标的槽位互斥"能生效的前提。
    """
    s = "".join(ch for ch in str(symbol).upper() if ch.isalnum())
    changed = True
    while changed:
        changed = False
        for q in _QUOTE_SUFFIXES:
            if s.endswith(q) and len(s) > len(q):
                s = s[: -len(q)]
                changed = True
                break
    return s or str(symbol).upper()


def _build_slots(raw: dict[str, Any], base: StrategyCfg, exchange: ExchangeCfg) -> list[SlotCfg]:
    """解析 slots 列表；空则把旧的单策略配置升级成一个槽位（向后兼容）。

    资产类别（P0 crypto-first）：
      - 缺省单槽位继承 exchange.asset_class；
      - 槽位显式填 asset_class 时覆盖，空字符串=继承；
      - 非空非法值抛错（不静默回退 crypto，只有"字段缺失"才回退）。
      - 重复检测键改为 (asset_class, sym_key(symbol))，Slot.key 本身不变。
    """
    items = raw.get("slots")
    if not isinstance(items, list) or not items:
        ac = str(exchange.asset_class or DEFAULT_ASSET_CLASS).strip().lower()
        return [
            SlotCfg(
                id="slot1",
                symbol=exchange.symbol,
                enabled=True,
                risk_pct=0.0,
                strategy=base,
                asset_class=ac,
            )
        ]

    slots: list[SlotCfg] = []
    seen: dict[tuple[str, str], str] = {}
    for i, item in enumerate(items, 1):
        if not isinstance(item, dict):
            continue
        sid = str(item.get("id") or f"slot{i}").strip()
        symbol = str(item.get("symbol") or exchange.symbol).strip()
        # 解析优先级：slot.asset_class > exchange.asset_class > "crypto"
        ac = str(item.get("asset_class") or exchange.asset_class or DEFAULT_ASSET_CLASS)
        ac = ac.strip().lower()
        if ac not in VALID_ASSET_CLASSES:
            raise ValueError(
                f"槽位 {sid} 的 asset_class 非法值：{ac!r}"
                f"（只接受 {'/'.join(VALID_ASSET_CLASSES)}）"
            )
        key = sym_key(symbol)
        # 复合键：同标的不同资产类别不冲突；Slot.key 本身保持不变。
        ckey = (ac, key)
        if ckey in seen:
            # 同标的两个槽位在单向持仓模式下会互相打架，直接关掉后出现的那个
            item = {**item, "enabled": False}
        seen.setdefault(ckey, sid)
        slots.append(
            SlotCfg(
                id=sid,
                symbol=symbol,
                enabled=bool(item.get("enabled", True)),
                risk_pct=float(item.get("risk_pct") or 0.0),
                strategy=_build_strategy(item.get("strategy") or base.__dict__),
                asset_class=ac,
            )
        )
    return slots or [SlotCfg(id="slot1", symbol=exchange.symbol, strategy=base)]


def load(path: str | Path) -> Config:
    import yaml  # 延迟导入：单测与 Web 预览不需要 PyYAML 也能跑

    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    exchange = _build(ExchangeCfg, raw.get("exchange"))
    # Gate 与 WEEX 的凭据从配置加载层就分开。用户把 exchange.id 改成 gate
    # 时，常会沿用示例里的 EX_API_*；若不在这一刻纠正，当前 Gate broker
    # 会直接拿 WEEX 的 Key 去签 Gate 请求，页面修得再对也救不回来。
    if str(exchange.id or "").strip().lower() == "gate":
        exchange.api_key_env = "GATE_API_KEY"
        exchange.api_secret_env = "GATE_API_SECRET"
        exchange.passphrase_env = "GATE_PASSPHRASE"
        exchange.base_url = ""
    strategy = _build_strategy(raw.get("strategy"))
    return Config(
        exchange=exchange,
        risk=_build(RiskCfg, raw.get("risk")),
        runtime=_build(RuntimeCfg, raw.get("runtime")),
        api=_build(ApiCfg, raw.get("api")),
        strategy=strategy,
        portfolio=_build(PortfolioCfg, raw.get("portfolio")),
        slots=_build_slots(raw, strategy, exchange),
        ui=_build(UICfg, raw.get("ui")),
        ai=_build(AICfg, raw.get("ai")),
        qq=_build(QQCfg, raw.get("qq")),
        ladder=_build(LadderCfg, raw.get("ladder")),
    )
