# -*- coding: utf-8 -*-
"""控制台 broker 工厂：构建 WeexBroker + 读取实盘双锁配置。

设计原则
--------
1. **零隐式实盘**：任何一步失败（无控制台配置、缺 Key、配置错误）都返回
   ``None``，由调用方（live.py）降级为纸面成交，绝不阻断看盘主流程。
2. **配置来源优先级**（实盘开关）：
   a) 控制台主配置的 ``live`` 段（若存在，最贴近部署位置）
   b) evolve 工作目录的 ``evolve_config.json`` 的 ``live`` 段（evolve 的 LiveCfg）
   两处都没有 → 返回 None（降级纸面，等价于「未启用实盘」）。
3. **只读探测**：本模块只把控制台里「已验证可用」的 ``WeexBroker`` 暴露给
   执行适配器，不修改任何协议细节。
"""
from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

log = logging.getLogger("tradeagent.evo.broker_factory")

# 控制台主配置路径解析顺序（与 evolve/server.py 的 _resolve_evo_config 一致）
_CONSOLE_CANDIDATES = (
    "/etc/trade-agent/config-sim.yaml",
    "/etc/trade-agent/config-live.yaml",
)


def _resolve_console_config() -> Path | None:
    env = os.environ.get("EVOLVE_CONSOLE_CONFIG", "").strip()
    if env and Path(env).exists():
        return Path(env)
    for cand in _CONSOLE_CANDIDATES:
        if Path(cand).exists():
            return Path(cand)
    # 项目内自带（独立运行时）：handover/quant-agent/config.yaml
    here = Path(__file__).resolve().parent            # evotrader-v2/web
    for cand in (here.parent.parent / "quant-agent" / "config.yaml",
                 here.parent / "config.yaml"):
        if cand.exists():
            return cand
    return None


def _read_yaml(path: Path) -> dict:
    try:
        import yaml
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return doc if isinstance(doc, dict) else {}
    except Exception as exc:  # noqa: BLE001
        log.warning("读取配置失败 %s：%s", path, exc)
        return {}


def weex_live_cfg() -> dict | None:
    """读取实盘开关。返回 {order_enabled, sandbox, live_confirm} 或 None。

    优先控制台主配置的 ``live`` 段，其次 evolve 工作目录的
    ``evolve_config.json`` 的 ``live`` 段。都没有 → None（降级纸面）。
    """
    console = _resolve_console_config()
    # a) 控制台主配置 live 段
    if console is not None:
        doc = _read_yaml(console)
        live = doc.get("live")
        if isinstance(live, dict):
            return _normalize_live(live)
        # b) evolve 工作目录配置（由 state_file 父目录推导，见 evolve/server.py）
        workdir = _workdir_for(console)
        if workdir is not None:
            cfg_path = workdir / "evolve_config.json"
            if cfg_path.is_file():
                import json
                try:
                    ev = json.loads(cfg_path.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    ev = {}
                live = ev.get("live") if isinstance(ev, dict) else None
                if isinstance(live, dict):
                    return _normalize_live(live)
    return None


def _normalize_live(live: dict) -> dict:
    """统一 live 段字段（含下单名义额/杠杆，用于把价格换算成数量）。"""
    return {
        "order_enabled": bool(live.get("order_enabled", False)),
        "sandbox": bool(live.get("sandbox", True)),
        "live_confirm": str(live.get("live_confirm", "") or ""),
        "notional_usdt": float(live.get("notional_usdt", 20.0) or 20.0),
        "leverage": int(live.get("leverage", 5) or 5),
        # 等风险仓位：>0 时按「风险额/止损距离」定仓；0=沿用固定名义额
        "risk_per_trade_usdt": float(live.get("risk_per_trade_usdt", 0.0) or 0.0),
        # 单笔最大名义额上限（USDT）；0=由底层硬风控兜底
        "max_notional_usdt": float(live.get("max_notional_usdt", 0.0) or 0.0),
    }


def _workdir_for(config_path: Path) -> Path | None:
    """复用 evolve/server.py 的工作目录推导（state_file 父目录 / evolve-<env>）。"""
    try:
        from evolve.server import workdir_for_main_config
        return Path(workdir_for_main_config(config_path))
    except Exception as exc:  # noqa: BLE001
        log.debug("工作目录推导失败：%s", exc)
        return None


def _tradeagent_root(config_path: Path) -> Path | None:
    """定位包含 ``tradeagent`` 包的目录，用于 sys.path。

    候选（按优先级）：
      1) 环境变量 ``EVO_TRADEAGENT_ROOT``（显式指定，最可靠）
      2) 配置文件同目录及其父目录（若含 tradeagent/ 子目录）
      3) 本项目同级的 quant-agent/（handover 布局）
    """
    env = os.environ.get("EVO_TRADEAGENT_ROOT", "").strip()
    if env and (Path(env) / "tradeagent").is_dir():
        return Path(env)
    for cand in (config_path.parent, config_path.parent.parent):
        if (cand / "tradeagent").is_dir():
            return cand
    here = Path(__file__).resolve().parent            # evotrader-v2/web
    sibling = here.parent.parent / "quant-agent"      # handover/quant-agent
    if (sibling / "tradeagent").is_dir():
        return sibling
    return None


def build_weex_broker(symbol: str):
    """从控制台配置构建 WeexBroker（缺 Key/配置缺失返回 None）。"""
    path = _resolve_console_config()
    if path is None:
        log.info("无控制台主配置，WeexBroker 不可用")
        return None
    try:
        root = _tradeagent_root(path)
        if root is None:
            log.warning("未找到 tradeagent 包，WeexBroker 不可用（降级纸面）")
            return None
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from tradeagent.config import load
        from tradeagent.broker import build_broker, BrokerError

        cfg = load(path)
        if symbol:
            cfg.exchange.symbol = symbol
        try:
            return build_broker(cfg.exchange)
        except BrokerError as exc:
            log.warning("WeexBroker 构建失败（缺 Key？）：%s", exc)
            return None
    except Exception as exc:  # noqa: BLE001
        log.warning("WeexBroker 工厂异常（降级纸面）：%s", exc)
        return None
