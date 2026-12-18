# -*- coding: utf-8 -*-
"""进化模块配置。

独立于控制台主 config.yaml 的 evolve 段：所有开关、LLM 端点、
数据源、通知与运行目录集中在这里，落盘为 workdir/evolve_config.json，可热更新。

LLM 密钥不写进 JSON：设置时写入 workdir/.env 的 EVOLVE_LLM_API_KEY，
读取时环境变量优先、其次 .env 文件。接口只回显打码值。
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

VALID_MODES = ("learning", "paper", "live")
# R2：旧版本曾把 console.timeout_sec 落成 4，会覆盖 10s 新默认；加载时做下限夹紧。
MIN_CONSOLE_TIMEOUT_SEC = 10
# 本机 llama.cpp 统一网关（OpenAI 兼容）。真值源仍是个人中心 / /watch 保存的
# 模型配置（见 evolve/llm_sync.py），这里只作为「没配过」时的默认值，
# 避免新工作目录回退到已失效的旧地址 192.168.1.12。
DEFAULT_LLM_BASE_URL = "http://192.168.1.11:8080/v1"
DEFAULT_LLM_MODEL = "Qwen3:14B"

log = logging.getLogger(__name__)


class ConfigError(ValueError):
    pass


@dataclass
class LLMProviderCfg:
    """OpenAI 兼容端点（fallback 通用）。

    密钥只记环境变量名，值放在 workdir/.env，配置 JSON 不出现明文。
    """
    name: str = "fallback"
    enabled: bool = True
    base_url: str = ""
    model: str = ""
    api_key_env: str = "EVOLVE_LLM_FALLBACK_API_KEY"
    timeout_sec: int = 60


@dataclass
class LLMCfg:
    """OpenAI 兼容端点。可指向 Ollama / vLLM / LM Studio / llama.cpp server 等。

    primary 继续使用顶层字段（兼容旧配置）；fallback 为可选的在线兜底。
    调用顺序：primary 成功即返回；连接失败/超时/5xx/空响应/JSON 解析失败
    自动切 fallback；两者都失败时由 advisor 回退到纯随机变异。
    """
    enabled: bool = False
    base_url: str = DEFAULT_LLM_BASE_URL   # 例：http://127.0.0.1:11434/v1
    model: str = DEFAULT_LLM_MODEL         # 例：qwen2.5:14b（兼容旧单模型配置）
    # 快慢模型分级：fast=高频逐棒实时推演（低延迟）；reasoning=盘后复盘/基因变异（深推理）。
    # 未单独指定时回退到 model（向后兼容旧配置）。
    fast_model: str = ""          # 例：deepseek-v4.1-flash
    reasoning_model: str = ""     # 例：deepseek-v4.1
    api_key_env: str = "EVOLVE_LLM_API_KEY"
    timeout_sec: int = 60
    # Qwen3 等思考模型会先消耗 reasoning token；1200 时实测会只输出思考、
    # content 为空。默认放宽到 4096，页面可调。
    max_tokens: int = 1600
    temperature: float = 0.8
    generate_per_round: int = 2   # 每代最多让 LLM 贡献几个候选基因
    fallback: LLMProviderCfg | None = None

    def resolve_model(self, tier: str) -> str:
        """按任务级别解析模型名：fast/reasoning；未单独指定则回退到 model。"""
        t = str(tier or "").lower()
        if t == "fast" and self.fast_model:
            return self.fast_model
        if t == "reasoning" and self.reasoning_model:
            return self.reasoning_model
        return self.model

    def primary_provider(self) -> LLMProviderCfg:
        """把旧版顶层字段投影成统一的 provider 结构。"""
        return LLMProviderCfg(
            name="primary", enabled=True, base_url=self.base_url,
            model=self.model, api_key_env=self.api_key_env,
            timeout_sec=self.timeout_sec)


@dataclass
class EvolutionCfg:
    population_size: int = 12
    generations: int = 5
    # 持续挂机进化：每轮跑满 generations 代后的轮间冷却（秒）。
    # 避免无行情/无成交时高速空转；冷却可被 stop 立即打断。
    continuous_cooldown_sec: float = 3.0
    elite: int = 2
    mutation_rate: float = 0.55
    llm_rate: float = 0.2          # 每代新生个体中由 LLM 建议所占比例上限
    # 省 Token：低频唤醒大模型。日常微调交给本地遗传算法，
    # 只在每 llm_wake_every 代或连续回撤瓶颈时唤醒 reasoning_model。
    llm_wake_every: int = 5        # 每 N 代唤醒一次 LLM
    llm_plateau_window: int = 3    # 连续 N 代 best_fitness 无改善 → 判为瓶颈
    llm_night_prefer: bool = True  # 夜间半价时段优先窗口（00:00-06:00）
    seed: int = 20261212
    train_frac: float = 0.7
    # E7：三段切分 train/valid/test（valid 与 test 之和 <= 1-train_frac）
    valid_frac: float = 0.15       # 验证段占比（按全量数据计）
    test_frac: float = 0.15        # 测试段占比；只在最终报告打开一次
    # E7：冠军 valid 晋级门槛（gate）。不参与 fitness 排序、不改 train fitness。
    valid_min_trades: int = 0      # 0 = 跟随 min_trades
    valid_return_tolerance: float = 0.05   # 允许 train_return - 5%（百分点）
    # E6：多折 walk-forward（依赖扩历史）；0 = 关闭
    walk_forward_folds: int = 0
    # 淘汰评分
    min_trades: int = 6
    # 训练段最低交易笔数硬门槛：不足直接 0 分，淘汰「半年不开一单」极小样本过拟合。
    # 1h 周期训练段约 6000+ 根 K 线，20 笔是避免偶然高收益霸榜的下限。
    min_trades_floor: int = 20
    dd_penalty: float = 0.8
    win_weight: float = 0.15


@dataclass
class DataCfg:
    source: str = "binance"        # binance | weex | console | synthetic
    symbols: list[str] = field(default_factory=lambda: ["BTCUSDT", "ETHUSDT", "SOLUSDT"])
    interval: str = "15m"
    # E7：扩历史。1200 根 15m ≈ 12.5 天，单段切分容易被某段行情喂出来。
    # 7200 根 15m ≈ 75 天，落在 60-90 天目标区间，可支撑三段切分 + 多折。
    # Binance 单次上限 1500 根，>1500 时由 fetch_binance_klines() 自动分页拉取。
    bars: int = 7200
    freshness_sec: int = 1800      # 缓存新鲜期
    fee_bps: float = 5.0
    slippage_bps: float = 1.0
    initial_equity: float = 1000.0
    cache_dir: str = ""            # 空 = workdir/klines
    binance_base: str = "https://data-api.binance.vision"   # 公开行情根地址（现货镜像，支持分页回溯；可换回 fapi）
    # WEEX 公开合约行情（无需 Key；DNS 污染时用种子 IP 直连）
    weex_base: str = "https://api-contract.weex.com"
    weex_seed_ips: list[str] = field(default_factory=lambda: [
        "52.85.132.108", "52.85.132.125"])
    # console = 控制台本地历史数据目录（backtest_data/*.csv|json，只读）
    console_data_dir: str = ""


@dataclass
class NotifyCfg:
    """QQ 通知：复用控制台 qqbot 的配置与发送客户端。"""
    enabled: str = "auto"          # auto（跟随主配置 qq.enabled）| on | off
    main_config: str = ""          # 控制台 config.yaml 路径；空 = 自动探测（cwd 与包上级）
    on_generation: bool = True
    on_champion: bool = True


@dataclass
class ServerCfg:
    host: str = "127.0.0.1"
    port: int = 8790
    token_env: str = "EVOLVE_API_TOKEN"


@dataclass
class ConsoleCfg:
    """控制台只读聚合：服务端调用，令牌只在环境变量，不下发浏览器。"""
    base_url: str = ""              # 空 = 由主配置 api.host/port 推导，缺省 127.0.0.1:8788
    token_env: str = "AGENT_API_TOKEN"
    timeout_sec: int = 10          # 控制台慢接口留足时间，避免客户端提前断开
    cache_sec: int = 3


@dataclass
class ExperienceCfg:
    auto_record: bool = True        # 每代自动写决策卡 + 经验卡
    max_cards: int = 500            # 单文件上限，超出裁掉最旧


@dataclass
class AssistCfg:
    enabled: bool = True            # 仍需 LLM 已配置；无 LLM 时接口返回明确错误
    max_question_chars: int = 800


@dataclass
class LiveCfg:
    """下单相关配置（paper 纸面成交 / live 真实下单共用）。

    paper：纸面成交，按收盘 K 线模拟挂单/成交/止盈止损，规则与回测一致，不下单。
    live ：真实下单，走控制台 broker（api-contract 实盘 / api-sim 模拟盘由 sandbox 决定）。
    """
    # paper 纸面成交
    paper_enabled: bool = True         # paper 模式是否做纸面成交推演
    paper_initial_equity: float = 1000.0
    # live 真实下单
    order_enabled: bool = False        # 真实下单总开关（默认关闭，必须显式打开）
    sandbox: bool = True               # True=api-sim 模拟盘撮合；False=api-contract 实盘
    # 真金白银实盘的二次确认魔法串。sandbox=False 时必须等于 "LIVE_WEEX_CONFIRMED"，
    # 否则执行适配器拒绝初始化实盘后端（见 web/executor.py 双锁）。
    live_confirm: str = ""
    symbol: str = "BTC/USDT:USDT"
    leverage: int = 5
    notional_usdt: float = 50.0        # 单笔名义额（实盘默认 50U；模拟盘按权益比例计算）
    # 风控护栏
    max_notional_pct: float = 0.20     # 单笔名义额占权益上限
    max_positions: int = 3             # 最大同时持仓数
    max_daily_loss_pct: float = 0.06   # 当日亏损占权益上限


@dataclass
class EvolveCfg:
    mode: str = "learning"                 # learning | paper | live
    live_enabled: bool = False             # 遗留配置开关：不再阻塞切档（保留 live_approve API 兼容）；live 切档只需 confirm=LIVE，下单仍受 8787 总开关保护
    live: LiveCfg = field(default_factory=LiveCfg)
    llm: LLMCfg = field(default_factory=LLMCfg)
    evolution: EvolutionCfg = field(default_factory=EvolutionCfg)
    data: DataCfg = field(default_factory=DataCfg)
    notify: NotifyCfg = field(default_factory=NotifyCfg)
    server: ServerCfg = field(default_factory=ServerCfg)
    console: ConsoleCfg = field(default_factory=ConsoleCfg)
    experience: ExperienceCfg = field(default_factory=ExperienceCfg)
    assist: AssistCfg = field(default_factory=AssistCfg)


def _fill(cls: Any, data: dict[str, Any] | None) -> Any:
    data = data or {}
    kwargs: dict[str, Any] = {}
    for f in fields(cls):
        if f.name not in data:
            continue
        value = data[f.name]
        # 嵌套 dataclass 字段递归处理
        ann = str(f.type)
        if f.name == "llm" and isinstance(value, dict):
            kwargs[f.name] = _fill(LLMCfg, value)
        elif f.name == "live" and isinstance(value, dict):
            kwargs[f.name] = _fill(LiveCfg, value)
        elif f.name == "fallback":
            kwargs[f.name] = _fill(LLMProviderCfg, value) if isinstance(value, dict) else None
        elif f.name == "evolution" and isinstance(value, dict):
            kwargs[f.name] = _fill(EvolutionCfg, value)
        elif f.name == "data" and isinstance(value, dict):
            kwargs[f.name] = _fill(DataCfg, value)
        elif f.name == "notify" and isinstance(value, dict):
            kwargs[f.name] = _fill(NotifyCfg, value)
        elif f.name == "server" and isinstance(value, dict):
            kwargs[f.name] = _fill(ServerCfg, value)
        elif f.name == "console" and isinstance(value, dict):
            kwargs[f.name] = _fill(ConsoleCfg, value)
        elif f.name == "experience" and isinstance(value, dict):
            kwargs[f.name] = _fill(ExperienceCfg, value)
        elif f.name == "assist" and isinstance(value, dict):
            kwargs[f.name] = _fill(AssistCfg, value)
        else:
            kwargs[f.name] = value
    return cls(**kwargs)


def config_path(workdir: Path) -> Path:
    return Path(workdir) / "evolve_config.json"


def load_config(workdir: Path) -> EvolveCfg:
    path = config_path(workdir)
    if not path.is_file():
        return EvolveCfg()
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"evolve_config.json 读取失败：{exc}") from exc
    cfg = _fill(EvolveCfg, doc)
    if cfg.mode not in VALID_MODES:
        cfg.mode = "learning"
    _migrate_console_timeout(workdir, cfg, doc)
    return cfg


def _migrate_console_timeout(workdir: Path, cfg: EvolveCfg, doc: dict) -> None:
    """旧配置 console.timeout_sec < 10 时夹紧到 10，并持久化迁移。

    幂等：值已 >= 10 时既不写盘也不打日志。写回只改这一个键，保留 JSON 中
    其余字段（含未知字段）；写回失败只记一条警告，不影响本次启动——内存里
    的夹紧值仍然生效。
    """
    if not isinstance(doc, dict) or not isinstance(cfg.console, ConsoleCfg):
        return
    try:
        old = float(cfg.console.timeout_sec)
    except (TypeError, ValueError):
        old = None
    if old is not None and old >= MIN_CONSOLE_TIMEOUT_SEC:
        return

    cfg.console.timeout_sec = MIN_CONSOLE_TIMEOUT_SEC
    console = doc.get("console")
    if not isinstance(console, dict):
        console = {}
        doc["console"] = console
    console["timeout_sec"] = MIN_CONSOLE_TIMEOUT_SEC
    try:
        _persist_json(workdir, doc)
        note = "已写回"
    except OSError as exc:
        note = f"写回失败（{exc}），本次运行仍使用 {MIN_CONSOLE_TIMEOUT_SEC}s"
    log.warning("evolve_config: console.timeout_sec %s -> %s（%s）",
                cfg.console.timeout_sec if old is None else old,
                MIN_CONSOLE_TIMEOUT_SEC, note)


def _persist_json(workdir: Path, doc: dict) -> None:
    path = config_path(workdir)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def save_config(workdir: Path, cfg: EvolveCfg) -> None:
    path = config_path(workdir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    doc = asdict(cfg)
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


# ---------- .env 小工具（与 trade-agent 的 load_dotenv 同语义：不覆盖已有环境变量）----------

def load_env_file(path: Path) -> list[str]:
    loaded: list[str] = []
    if not path.is_file():
        return loaded
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and v and not os.environ.get(k):
            os.environ[k] = v
            loaded.append(k)
    return loaded


def write_env_secret(path: Path, key: str, value: str) -> None:
    """更新 .env 中的单个键（保留其他行）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    replaced = False
    if path.is_file():
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if raw.strip().startswith(f"{key}="):
                lines.append(f"{key}={value}")
                replaced = True
            else:
                lines.append(raw)
    if not replaced:
        lines.append(f"{key}={value}")
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(path)
    os.environ[key] = value
