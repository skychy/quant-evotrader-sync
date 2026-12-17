# -*- coding: utf-8 -*-
"""QQ 通知：复用控制台已有的 QQ 官方机器人对接（tradeagent.qqbot）。

不实现独立 webhook，不引入任何第三方通知渠道。
控制台主配置按以下优先级解析（见 _candidates）：

1. 挂载运行时路径：api.py 把 `cfg._config_path` 经 route_request 传入，
   由 server.get_shared_engine 透传到这里（sim 即 /etc/trade-agent/config-sim.yaml）；
2. 环境变量 EVOLVE_CONSOLE_CONFIG；
3. evolve_config.json 的 notify.main_config；
4. workdir/config.yaml（最后兜底）、cwd/config.yaml、仓库根 config.yaml|config-sim.yaml。

从主配置读取 qq 段（app_id / push_targets / enabled），密钥走环境变量
QQ_APP_SECRET（与主站一致）。控制台把页面保存的非密钥 QQ 字段写进
runtime.state_file（state.json["qq"]），启动时覆盖 YAML 同名字段；
这里按同一语义做只读合并（_state_qq），与主站“有效配置”完全对齐。
发送失败只记日志，绝不影响进化循环；日志与 status 中的目标 openid、
AppSecret 一律打码。
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

log = logging.getLogger("tradeagent.evolve.notify")

CONSOLE_CONFIG_ENV = "EVOLVE_CONSOLE_CONFIG"


def _mask_target(value: str) -> str:
    """openid 打码：最多保留前 2 位，其余用 *** 代替。"""
    text = str(value or "")
    return f"{text[:2]}***" if len(text) > 2 else "***"


class QQNotifier:
    def __init__(self, *, client, targets: list[dict], enabled: bool,
                 reason: str = ""):
        self._client = client
        self._targets = targets
        self.enabled = enabled
        self.reason = reason
        self.last_error = ""

    @property
    def status(self) -> dict:
        # 只暴露启用状态、目标数量与原因；不含 app_id / secret / openid。
        return {
            "enabled": self.enabled,
            "targets": len(self._targets),
            "reason": self.reason,
            "last_error": self.last_error,
        }

    def _redact(self, text: str) -> str:
        """把异常文本里可能出现的 AppSecret / 目标 openid 打码。"""
        out = str(text or "")
        secret = str(getattr(self._client, "app_secret", "") or "")
        if secret:
            out = out.replace(secret, "***")
        for target in self._targets:
            oid = str(target.get("id") or "")
            if oid:
                out = out.replace(oid, _mask_target(oid))
        return out

    def send(self, text: str) -> bool:
        """同步发送到所有目标。返回是否至少一个成功。"""
        if not self.enabled or not self._client or not self._targets:
            return False
        ok = False
        for target in self._targets:
            try:
                self._client.send(target["type"], target["id"], text[:1800])
                ok = True
            except Exception as exc:  # noqa: BLE001 - 通知失败不能影响主流程
                self.last_error = self._redact(str(exc))[:300]
                log.warning("QQ 通知发送失败 %s:%s：%s",
                            target.get("type"), _mask_target(target.get("id")),
                            self.last_error)
        return ok


def _candidates(workdir: Path, configured: str,
                main_config: str | Path) -> list[tuple[str, Path]]:
    """按优先级返回 (来源, 路径)；越靠前越优先。"""
    out: list[tuple[str, Path]] = []
    if main_config:
        out.append(("mounted", Path(str(main_config)).expanduser()))
    env_path = os.environ.get(CONSOLE_CONFIG_ENV, "").strip()
    if env_path:
        out.append(("env", Path(env_path).expanduser()))
    if configured:
        out.append(("configured", Path(str(configured)).expanduser()))
    out.append(("workdir", Path(workdir) / "config.yaml"))
    out.append(("cwd", Path.cwd() / "config.yaml"))
    root = Path(__file__).resolve().parents[3]
    out.append(("repo", root / "config.yaml"))
    out.append(("repo", root / "config-sim.yaml"))
    return out


def _find_main_config(workdir: Path, configured: str,
                      main_config: str | Path = "") -> tuple[Path | None, str]:
    """按优先级找到控制台主配置。

    返回 (路径, 来源)；全部不存在时返回 (None, 失败原因)。
    第一个存在的文件即采用；读取失败不会静默换下一个，避免串用他环境配置。
    """
    seen: set[str] = set()
    for source, path in _candidates(workdir, configured, main_config):
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        if path.is_file():
            return path, source

    explicit: list[str] = []
    if main_config:
        explicit.append(f"挂载路径 {Path(str(main_config)).name}")
    env_path = os.environ.get(CONSOLE_CONFIG_ENV, "").strip()
    if env_path:
        explicit.append(f"{CONSOLE_CONFIG_ENV}={Path(env_path).name}")
    if configured:
        explicit.append(f"notify.main_config={Path(str(configured)).name}")
    if explicit:
        return None, ("未找到控制台配置（" + "、".join(explicit)
                      + " 均不存在，workdir 也无 config.yaml）")
    return None, "未找到控制台 config.yaml"


# 控制台 set_qq_config 写入 state.json 的非密钥字段（与 engine.py 一致）。
# 密钥只在 .env（QQ_APP_SECRET），任何情况下都不在 state.json 里。
QQ_STATE_FIELDS = ("enabled", "app_id", "admin_openids", "push_targets",
                   "push_alerts", "push_gate_news", "news_interval_sec",
                   "agent_url")


def _state_qq(main) -> dict:
    """只读读取主配置 runtime.state_file 里保存的 qq 段（可能为 {}）。

    路径解析与 engine 一致：Path(cfg.runtime.state_file) 原样使用
    （相对路径相对进程 cwd——挂载模式下与主站同一进程、同一 cwd）。
    state.json 缺失/损坏/无 qq 段时返回 {}，不影响仅依赖 YAML 的部署。
    """
    runtime = getattr(main, "runtime", None)
    state_file = str(getattr(runtime, "state_file", "") or "")
    if not state_file:
        return {}
    try:
        doc = json.loads(Path(state_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    qq = doc.get("qq") if isinstance(doc, dict) else None
    return qq if isinstance(qq, dict) else {}


def build_notifier(workdir: Path, cfg, *, dry_run: bool = False,
                   main_config: str | Path = "") -> QQNotifier:
    """按 evolve 配置 + 控制台主配置组装通知器。

    cfg 为 evolve.config.NotifyCfg。dry_run=True 时总是禁用（测试用）。
    main_config 是挂载模式下 api.py 的 `cfg._config_path`（运行时真实路径），
    优先级高于 EVOLVE_CONSOLE_CONFIG 与 workdir/config.yaml。
    """
    if dry_run or str(cfg.enabled).lower() == "off":
        return QQNotifier(client=None, targets=[], enabled=False, reason="已禁用")
    main_path, note = _find_main_config(
        Path(workdir), getattr(cfg, "main_config", ""), main_config)
    if main_path is None:
        return QQNotifier(client=None, targets=[], enabled=False, reason=note)
    try:
        try:
            from ..config import load as load_main_cfg       # 作为子包时
            from ..qqbot import QQClient, parse_targets
        except ImportError:
            from tradeagent.config import load as load_main_cfg  # 顶层包+控制台同机
            from tradeagent.qqbot import QQClient, parse_targets
    except Exception as exc:  # noqa: BLE001
        return QQNotifier(client=None, targets=[], enabled=False,
                          reason=f"无法导入控制台 QQ 模块：{exc}")
    try:
        main = load_main_cfg(main_path)
    except Exception as exc:  # noqa: BLE001
        return QQNotifier(client=None, targets=[], enabled=False,
                          reason=f"主配置读取失败：{exc}")
    q = main.qq
    overlay = _state_qq(main)
    if overlay:
        # 与 engine.__init__ 的 saved_qq 合并语义一致：state 里出现的字段
        # 覆盖 YAML，其余保持 YAML 值；只读，绝不回写 state.json。
        names = getattr(q, "__dataclass_fields__", None) or QQ_STATE_FIELDS
        for name in names:
            if "secret" in name:
                continue          # 密钥只允许来自 .env，state.json 永不采信
            if name in overlay:
                setattr(q, name, overlay[name])
    auto = str(cfg.enabled).lower() == "auto"
    if auto and not q.enabled:
        return QQNotifier(client=None, targets=[], enabled=False,
                          reason="控制台 QQ 机器人未启用")
    try:
        targets = parse_targets(q.push_targets)
    except ValueError as exc:
        return QQNotifier(client=None, targets=[], enabled=False,
                          reason=f"推送目标格式错误：{exc}")
    if not targets:
        return QQNotifier(client=None, targets=[], enabled=False,
                          reason="控制台未配置 QQ 推送目标")
    secret = q.secret
    if not q.app_id or not secret:
        return QQNotifier(client=None, targets=[], enabled=False,
                          reason="QQ AppID/Secret 未配置")
    return QQNotifier(client=QQClient(q.app_id, secret), targets=targets,
                      enabled=True,
                      reason=("使用控制台 QQ 机器人（" + main_path.name
                              + ("，含运行期 state.json 覆盖" if overlay else "")
                              + "）"))


def mode_label_text(mode: str) -> str:
    """推送文案中的模式标签：动态读取当前真实 mode，避免写死旧措辞。"""
    return {"learning": "learning 学习（仅回测）",
            "paper": "paper 模拟盘",
            "live": "live 实盘"}.get(mode, str(mode))


def format_generation(gen: int, champion_name: str, metrics: dict,
                      best: dict | None = None, mode: str = "learning") -> str:
    lines = [
        f"【进化AI·第 {gen} 代汇总】",
        f"最优 {champion_name}",
        f"平均收益 {metrics.get('avg_return_pct')}% · "
        f"胜率 {metrics.get('win_rate_pct')}% · "
        f"最大回撤 {metrics.get('max_dd_pct')}% · "
        f"交易 {metrics.get('trades')} 笔",
    ]
    if best:
        lines.append(f"历史最佳得分 {best.get('fitness')}（{best.get('name')}）")
    lines.append(f"模式：{mode_label_text(mode)}")
    return "\n".join(lines)


def format_champion(gene: dict, metrics: dict, mode: str) -> str:
    from . import gene as G
    return ("【进化AI·新纪录】\n"
            + G.describe(gene) + "\n"
            f"平均收益 {metrics.get('avg_return_pct')}% · "
            f"胜率 {metrics.get('win_rate_pct')}% · "
            f"最大回撤 {metrics.get('max_dd_pct')}%\n"
            f"模式：{mode_label_text(mode)}")
