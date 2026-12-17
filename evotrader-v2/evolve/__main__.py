# -*- coding: utf-8 -*-
"""CLI 入口。

启动服务：
    python -m tradeagent.evolve serve --workdir data/evolve

单次/有限代进化（学习模式，跑完退出）：
    python -m tradeagent.evolve run --workdir data/evolve --generations 3

离线冒烟（合成行情 + 合成数据，不联网）：
    python -m tradeagent.evolve run --workdir data/evolve_smoke --generations 2 \
        --population 6 --synthetic --no-notify

查看状态：
    python -m tradeagent.evolve status --workdir data/evolve

切换模式（paper 需要确认词 PAPER，live 需要确认词 LIVE，切档后下单仍受 8787 总开关保护）：
    python -m tradeagent.evolve mode paper --confirm PAPER --workdir data/evolve
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from . import config as C
from .engine import EvolutionEngine
from .notify import build_notifier


def _build_engine(args: argparse.Namespace) -> EvolutionEngine:
    workdir = Path(args.workdir)
    cfg = C.load_config(workdir)
    if getattr(args, "synthetic", False):
        cfg.data.source = "synthetic"
    if getattr(args, "population", None):
        cfg.evolution.population_size = int(args.population)
    if getattr(args, "generations_default", None):
        pass
    notifier = build_notifier(workdir, cfg.notify, dry_run=getattr(args, "no_notify", False))
    return EvolutionEngine(workdir, cfg, notifier=notifier)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tradeagent.evolve",
                                     description="进化交易员 EvoTrader")
    parser.add_argument("command", nargs="?", default="serve",
                        choices=("serve", "run", "status", "mode"))
    parser.add_argument("--workdir", default="data/evolve")
    parser.add_argument("--generations", type=int, default=None)
    parser.add_argument("--population", type=int, default=None)
    parser.add_argument("--synthetic", action="store_true",
                        help="使用确定性合成行情（离线冒烟）")
    parser.add_argument("--no-notify", action="store_true", help="禁用 QQ 通知")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--confirm", default="")
    parser.add_argument("--mode", default="")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    # Windows 控制台默认 GBK，中文日志会乱码；文件内容不受影响。
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass

    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")

    engine = _build_engine(args)

    if args.command == "status":
        print(json.dumps(engine.snapshot(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "mode":
        try:
            out = engine.set_mode(args.mode, args.confirm)
        except Exception as exc:  # noqa: BLE001
            print(f"切换失败：{exc}", file=sys.stderr)
            return 2
        print(json.dumps(out, ensure_ascii=False))
        return 0

    if args.command == "run":
        try:
            out = engine.run_blocking(args.generations)
        except Exception as exc:  # noqa: BLE001
            print(f"运行失败：{exc}", file=sys.stderr)
            return 2
        print(json.dumps({**out, "generation": engine.generation,
                          "best_fitness": engine.best_fitness},
                         ensure_ascii=False, indent=2))
        return 0 if out.get("ok") else 1

    # serve
    if args.host:
        engine.cfg.server.host = args.host
    if args.port:
        engine.cfg.server.port = int(args.port)
    from .server import run_server
    run_server(engine)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
