# -*- coding: utf-8 -*-
"""进程入口：python -m tradeagent.run --config config.yaml"""
from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import signal
import sys
import threading
from pathlib import Path

from .api import start_api
from .broker import BrokerError, build_broker
from .config import load
from .engine import Engine

LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"


def setup_logging(level: str, *, log_file: str = "", max_mb: float = 8.0,
                  backups: int = 5) -> None:
    """进程日志：stdout + 可选文件（轮转）。

    原来只有 stdout，跑在 systemd 里重定向到 journal，重启一次就翻不到了。
    用户要的是「我这几笔到底赚了多少」—— 这类问题注定要事后翻，所以必须有文件。

    轮转而不是单文件：常驻进程一年能写几 GB，磁盘写满的连带后果是
    state.json 也写不进去，引擎重启后等于失忆（不知道自己开过什么仓）。
    """
    lvl = getattr(logging, level.upper(), logging.INFO)
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]

    if log_file:
        try:
            path = Path(log_file)
            path.parent.mkdir(parents=True, exist_ok=True)
            fh = logging.handlers.RotatingFileHandler(
                path,
                maxBytes=max(1, int(max_mb * 1024 * 1024)),
                backupCount=max(1, int(backups)),
                encoding="utf-8",
            )
            fh.setFormatter(logging.Formatter(LOG_FORMAT))
            handlers.append(fh)
        except Exception as exc:  # noqa: BLE001 - 落盘失败不能挡住启动
            print(f"[warn] 日志文件不可写（{log_file}）：{exc}，仅输出到 stdout",
                  file=sys.stderr)

    logging.basicConfig(level=lvl, format=LOG_FORMAT, handlers=handlers)



def load_dotenv(*candidates: Path) -> list[str]:
    """读 .env 补进环境变量，返回实际加载的键名（不回显值）。

    不引入 python-dotenv —— 软路由上少一个依赖少一个坏掉的理由。
    已存在的环境变量不覆盖，这样 systemd 的 EnvironmentFile / 手动 export
    优先级永远高于 .env 文件，符合部署时的直觉。
    """
    loaded: list[str] = []
    for path in candidates:
        if not path.is_file():
            continue
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if not k or not v:
                continue
            if not os.environ.get(k):
                os.environ[k] = v
                loaded.append(k)
    return loaded


def main() -> int:
    parser = argparse.ArgumentParser(description="常驻交易 Agent（风控优先）")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--once", action="store_true", help="只跑一个 tick，用于连通性自检")
    args = parser.parse_args()

    cfg_path = Path(args.config)
    # 配置文件同目录的 .env 优先于当前目录，方便把配置和密钥放一起。
    # 注意：AI / QQ 密钥由 engine._env_path() 写到 state_file 同目录的 .env
    #（通常是 data/.env），而配置文件同目录是 /etc/trade-agent/ —— 这里
    # 必须把 state_file 同目录也加载进来，否则重启后 AI/QQ 密钥不进内存，
    # 页面 key_masked 显示空、AI 调用静默降级。
    try:
        import yaml as _yaml
        _doc = _yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        _sf = (_doc.get("runtime") or {}).get("state_file") or "data/state.json"
        _state_env = Path(_sf).parent / ".env"
    except Exception:
        _state_env = Path("data/.env")
    got = load_dotenv(cfg_path.parent / ".env", Path(".env"), _state_env)

    cfg = load(cfg_path)
    cfg._config_path = str(cfg_path)   # 让 engine.update_risk 知道写哪个文件（双引擎各自写自己的）
    setup_logging(
        cfg.runtime.log_level,
        log_file=getattr(cfg.runtime, "log_file", ""),
        max_mb=getattr(cfg.runtime, "log_max_mb", 8.0),
        backups=getattr(cfg.runtime, "log_backups", 5),
    )
    log = logging.getLogger("tradeagent")

    if got:
        log.info("从 .env 载入 %s", ", ".join(got))
    log.info(
        "配置载入：dry_run=%s · 槽位 %d 个 · 密钥 %s",
        cfg.runtime.dry_run,
        len(cfg.slots),
        "已就绪" if (cfg.exchange.api_key and cfg.exchange.api_secret) else "缺失（仅公开行情可用）",
    )
    if getattr(cfg.runtime, "log_file", ""):
        log.info("进程日志落盘：%s（%s MB × %s 份轮转）",
                 cfg.runtime.log_file, cfg.runtime.log_max_mb, cfg.runtime.log_backups)
    log.info("交易流水：%s / %s（只追加，不轮转）",
             cfg.runtime.trade_log, cfg.runtime.trade_jsonl)


    try:
        # 挂载底层硬风控护栏：这是发单前的最后一道闸门，挂在 broker 的写请求
        # 唯一入口上，策略/AI/手动指令都绕不过。状态文件按环境分桶，
        # 与 engine._rebuild_broker 保持同一命名规则，避免两边基线互相污染。
        _env = "sim" if getattr(cfg.exchange, "sandbox", True) else "live"
        _state = Path(cfg.runtime.state_file)
        broker = build_broker(
            cfg.exchange,
            risk_cfg=getattr(cfg, "risk", None),
            state_path=_state.parent / f"hard_risk_{_env}.json",
        )
    except BrokerError as exc:
        log.error("初始化交易所失败（%s）：%s", exc.kind, exc)
        if "api_key" in str(exc) or "passphrase" in str(exc):
            log.error(
                "密钥没读到。填 .env（复制 .env.example）或 export EX_API_KEY / "
                "EX_API_SECRET / EX_PASSPHRASE，然后先用只读探针验一遍："
            )
            log.error("    python tools/live_probe.py --symbol BTCUSDT")
        return 2

    if not cfg.runtime.dry_run:
        log.warning("=" * 60)
        log.warning("dry_run = false：这是实盘。开仓会真的花保证金。")
        log.warning("确认：逐仓已开、杠杆 ≤ 5x、每个槽位 risk_pct ≤ 2%")
        log.warning("=" * 60)

    engine = Engine(cfg, broker)

    if args.once:
        engine.tick()
        for item in engine.alerts_since(0):
            log.info("ALERT %s %s", item["level"], item["text"])
        return 0

    httpd = start_api(engine, cfg)
    threading.Thread(target=httpd.serve_forever, name="api", daemon=True).start()

    # QQ 官方机器人作为守护线程随交易 Agent 一起启动。SDK 不可用或凭证缺失
    # 只记录日志，绝不挡住交易主循环。
    # 同 AppID 防冲突：ensure_qq_bot 内部做端口选举，仅低端口节点建 WebSocket，
    # 其余走 HTTP 主动推送。个人中心保存后由 set_qq_config 调 ensure_qq_bot 热重载。
    if getattr(cfg, "qq", None) and cfg.qq.enabled:
        try:
            from .qq_service import ensure_qq_bot
            if cfg.qq.agent_url in ("", "http://127.0.0.1:8787") and cfg.api.port != 8787:
                cfg.qq.agent_url = f"http://127.0.0.1:{cfg.api.port}"
            bot = ensure_qq_bot(cfg)
            if bot is not None:
                log.info("QQ 官方机器人守护线程已启动/已在运行")
            else:
                log.info("QQ 机器人未启用或非 WebSocket 持有节点，仅按配置处理")
        except Exception as exc:  # noqa: BLE001
            log.error("QQ 官方机器人启动失败（交易继续运行）：%s", exc)

    def _shutdown(signum, frame):  # noqa: ARG001
        log.warning("收到信号 %s，正在停止（持仓止损仍在交易所服务器端生效）", signum)
        engine.stop()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    try:
        engine.run_forever()
    finally:
        httpd.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
