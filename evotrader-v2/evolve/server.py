# -*- coding: utf-8 -*-
"""进化模块 HTTP 服务：JSON API + 自带页面。

两种接入方式：
  1. 独立进程：python -m tradeagent.evolve serve（默认 127.0.0.1:8790），
     自带页面与 API，不修改控制台任何文件。
  2. 挂载到控制台 api.py：在 do_GET / do_POST 的 /api/ 分支里调用
     route_request()（约 4 行），静态页把 evolve.html/js/css 加入白名单。
     evolve 引擎由 get_shared_engine() 懒加载并复用控制台主配置。

本模块不注册任何回调、不监听公网端口；独立服务默认只绑定 127.0.0.1。
"""
from __future__ import annotations

import json
import logging
import mimetypes
import os
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import config as C
from . import config_sync
from . import llm_sync
from .engine import EvolutionEngine, ModeError
from .notify import build_notifier

log = logging.getLogger("tradeagent.evolve.server")

WEBUI_DIR = Path(__file__).resolve().parent / "webui"


def _json_bytes(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


# ---------- 共享引擎（供 api.py 挂载时使用） ----------

_SHARED: dict = {"engine": None, "key": None}
_SHARED_LOCK = threading.Lock()


def _read_main_config(config_path: str | Path) -> dict:
    try:
        import yaml
        doc = yaml.safe_load(Path(config_path).read_text(encoding="utf-8")) or {}
        return doc if isinstance(doc, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _config_env_kind(doc: dict) -> str:
    """从主配置判定运行环境。顺序：runtime.env 显式值 → exchange.sandbox。

    与 engine._env_kind() 的配置层规则一致（sandbox=true 即 sim）。
    刻意不读 state.json 的运行期 env_override：工作目录必须在重启之间稳定，
    否则同一个目录可能在两次启动里归属不同环境，账本会串。
    """
    runtime = doc.get("runtime") if isinstance(doc.get("runtime"), dict) else {}
    got = str(runtime.get("env") or "").strip().lower()
    if got in ("sim", "live"):
        return got
    exchange = doc.get("exchange") if isinstance(doc.get("exchange"), dict) else {}
    sandbox = exchange.get("sandbox")
    if isinstance(sandbox, bool):
        return "sim" if sandbox else "live"
    return ""


def workdir_for_main_config(config_path: str | Path) -> Path:
    """由控制台主配置推导 evolve 工作目录，sim/live 严格分开。

    依据（两项配置事实）：
      1. runtime.state_file —— 工作目录与 state.json 同盘（同一父目录），
         保证可写性与备份归属一致；
      2. env 判定（见 _config_env_kind）—— runtime.env 显式值优先，
         否则 exchange.sandbox：true=sim / false=live。

    规则：<state.json 父目录>/evolve-<env>。env 无法判定时退回
    <配置目录>/evolve-data-<配置文件名>，不同配置文件必然不同目录，
    避免两个进程共写一个工作目录。
    """
    path = Path(config_path)
    doc = _read_main_config(path)
    env_kind = _config_env_kind(doc)
    runtime = doc.get("runtime") if isinstance(doc.get("runtime"), dict) else {}
    state_file = str(runtime.get("state_file") or "")
    stem = path.stem or "default"
    if state_file:
        parent = Path(state_file).parent
        return parent / (f"evolve-{env_kind}" if env_kind else f"evolve-{stem}")
    parent = path.resolve().parent
    return parent / (f"evolve-data-{env_kind}" if env_kind
                     else f"evolve-data-{stem}")


ENV_GUARD_FILE = "_env_guard.json"


def ensure_env_guard(workdir: Path, env_kind: str, config_path: str | Path) -> None:
    """环境守卫：一个工作目录一旦归属某 env，拒绝被另一个 env 复用。

    目录命名已按 env 隔离，这里再兜底一次：若配置错误导致 sim 与 live
    指向同一目录，宁可在首个请求就报错，也不能把两套账本混在一起。
    """
    workdir.mkdir(parents=True, exist_ok=True)
    guard = workdir / ENV_GUARD_FILE
    new_env = env_kind or "unknown"
    if guard.is_file():
        try:
            old = json.loads(guard.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            old = {}
        old_env = str(old.get("env") or "")
        if old_env and old_env != new_env:
            raise RuntimeError(
                f"evolve 工作目录 {workdir} 已归属 env={old_env}，"
                f"当前配置判定为 env={new_env}，拒绝复用（防止混写 sim/live 数据）")
        return
    payload = {
        "env": new_env,
        "config": str(Path(config_path).resolve())
        if Path(config_path).exists() else str(config_path),
        "created_at": int(time.time()),
    }
    guard.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                     encoding="utf-8")


def _console_base_from_main_config(doc: dict, env_kind: str) -> str:
    """由主配置 api.host/port 推导控制台只读聚合地址（仅本机回环）。

    **实盘硬隔离红线**：8777（evotrader）的自动推送目标**唯一**指向
    ``http://127.0.0.1:8788``（模拟盘），禁止后台无人值守自动向 8787
    实盘推送或覆盖策略。即便主配置误判为 live，也强制回落到 8788。
    实盘晋升只能由人工显式审批通道（QQ「晋升 <编号>」或 Web「晋升至实盘」）触发。
    """
    api = doc.get("api") if isinstance(doc.get("api"), dict) else {}
    host = str(api.get("host") or "").strip()
    if not host or host in ("0.0.0.0", "::", "[::]"):
        host = "127.0.0.1"
    # 硬隔离：evolve 只读聚合/推送一律指向 8788 模拟盘
    port = 8788
    try:
        port = int(port)
    except (TypeError, ValueError):
        return ""
    if not 1 <= port <= 65535:
        return ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{port}"


def get_shared_engine(config_path: str | Path) -> EvolutionEngine:
    """懒加载单例（进程内）。api.py 挂载模式下所有 /api/evolve/* 共用一个引擎。

    单例键用工作目录而不是配置文件路径：即使同进程内配置切换，不同 env
    目录也会各自持有独立引擎，不会串账。
    """
    workdir = workdir_for_main_config(config_path)
    doc = _read_main_config(config_path)
    env_kind = _config_env_kind(doc)
    with _SHARED_LOCK:
        key = str(workdir)
        if _SHARED["engine"] is None or _SHARED["key"] != key:
            ensure_env_guard(workdir, env_kind, config_path)
            cfg = C.load_config(workdir)
            # 统一配置源：启动时把个人中心在线大模型配置（主 LLM .11 +
            # 在线兜底大模型）对齐并持久化到 evolve_config.json，解锁历史
            # 熔断，防止回退到 .12。只写 evolve 自身配置，不改任何 yaml。
            try:
                config_sync.sync_all(main_config=config_path, do_yaml=False)
                cfg = C.load_config(workdir)   # 内存态与落盘保持一致
            except Exception as exc:  # noqa: BLE001
                log.warning("启动统一配置同步失败（沿用现有配置）：%s", exc)
                llm_sync.reconcile(cfg, main_config=config_path)
            if not cfg.console.base_url:
                cfg.console.base_url = _console_base_from_main_config(doc, env_kind)
            # 通知必须复用控制台真实主配置（sim：/etc/trade-agent/config-sim.yaml）。
            # 该路径来自 api.py 的 cfg._config_path，经 route_request 运行时传入；
            # notify 侧再依次回退 EVOLVE_CONSOLE_CONFIG 与 workdir/config.yaml。
            notifier = build_notifier(workdir, cfg.notify,
                                      main_config=config_path)
            # main_config 传入引擎：个人中心是外部设置（大模型等）的唯一真值源
            _SHARED["engine"] = EvolutionEngine(
                workdir, cfg, notifier=notifier, main_config=config_path)
            _SHARED["key"] = key
        return _SHARED["engine"]


# ---------- 路由（独立服务与 api.py 挂载共用同一套处理） ----------

def dispatch_get(engine: EvolutionEngine, path: str, qs: dict) -> tuple[int, dict]:
    if path == "/api/evolve/status":
        # 每次状态读取先对齐真值源：个人中心或 /watch 改了模型配置后
        # 无需重启即可同步（只在值变化时写盘）。
        llm_sync.reconcile(engine.cfg, main_config=getattr(engine, "_main_config", None))
        return 200, engine.snapshot()
    if path == "/api/evolve/events":
        try:
            since = int((qs.get("since_seq") or ["0"])[0])
        except (TypeError, ValueError):
            since = 0
        try:
            limit = int((qs.get("limit") or ["200"])[0])
        except (TypeError, ValueError):
            limit = 200
        return 200, engine.events_since(since, limit)
    if path == "/api/evolve/population":
        return 200, engine.population_view()
    if path == "/api/evolve/results":
        try:
            limit = int((qs.get("limit") or ["30"])[0])
        except (TypeError, ValueError):
            limit = 30
        detail = str((qs.get("detail") or ["0"])[0]).lower() in ("1", "true", "yes")
        generation = None
        if detail:
            try:
                generation = int((qs.get("generation") or [""])[0] or 0) or None
            except (TypeError, ValueError):
                generation = None
        return 200, engine.results_view(limit, detail=detail, generation=generation)
    if path == "/api/evolve/decisions":
        try:
            limit = int((qs.get("limit") or ["20"])[0])
            offset = int((qs.get("offset") or ["0"])[0])
        except (TypeError, ValueError):
            limit, offset = 20, 0
        return 200, engine.decisions_view(limit, offset)
    if path == "/api/evolve/experience":
        try:
            limit = int((qs.get("limit") or ["20"])[0])
            offset = int((qs.get("offset") or ["0"])[0])
        except (TypeError, ValueError):
            limit, offset = 20, 0
        mark = str((qs.get("mark") or [""])[0] or "")
        if mark not in ("", "useful", "ignored", "star"):
            return 409, {"ok": False, "error": "mark 只能是 useful / ignored / star"}
        return 200, engine.experience_view(limit, offset, mark)
    if path == "/api/evolve/console":
        return 200, engine.console_view()
    if path == "/api/evolve/profile":
        # 只读联动摘要：/evolve 页面据此显示「已联动个人中心」与生效模型名。
        # 绝不含密钥明文；修改请前往个人中心（/profile）。
        from . import profile_sync
        return 200, {"ok": True,
                     **profile_sync.profile_view(getattr(engine, "_main_config", None))}
    return 404, {"ok": False, "error": "not found"}


def dispatch_post(engine: EvolutionEngine, path: str, body: dict) -> tuple[int, dict]:
    try:
        if path == "/api/evolve/deploy":
            # 三段式晋升第 1 步：把当前冠军推送到 quant-agent 模拟盘策略库（sim）。
            # 只写 sim，绝不动实盘库；实盘需人工在策略库点「晋升至实盘」。
            return 200, engine.deploy_champion()
        if path == "/api/evolve/start":
            gens = body.get("generations")
            gens = int(gens) if gens is not None else None
            if gens is not None and not 1 <= gens <= 50:
                raise ModeError("generations 必须在 1~50 之间")
            continuous = bool(body.get("continuous", False))
            return 200, engine.start(gens, continuous=continuous)
        if path == "/api/evolve/stop":
            # 立即返回（最多等一个原子小步由引擎内部语义保证），不阻塞 HTTP 线程。
            return 200, engine.stop(wait_sec=0.0)
        if path == "/api/evolve/mode":
            return 200, engine.set_mode(str(body.get("mode") or ""),
                                        str(body.get("confirm") or ""))
        if path == "/api/evolve/live_approve":
            return 200, engine.live_approve(bool(body.get("enabled")))
        if path == "/api/evolve/live":
            return 200, engine.update_live(
                order_enabled=body.get("order_enabled"),
                sandbox=body.get("sandbox"),
                symbol=body.get("symbol"),
                leverage=body.get("leverage"),
                notional_usdt=body.get("notional_usdt"),
                max_notional_pct=body.get("max_notional_pct"),
                max_positions=body.get("max_positions"),
                max_daily_loss_pct=body.get("max_daily_loss_pct"),
                paper_enabled=body.get("paper_enabled"),
                paper_initial_equity=body.get("paper_initial_equity"),
                confirm=str(body.get("confirm") or ""))
        if path == "/api/evolve/llm":
            fb = body.get("fallback")
            fb = fb if isinstance(fb, dict) else {}
            return 200, engine.update_llm(
                base_url=body.get("base_url"),
                model=body.get("model"),
                fast_model=body.get("fast_model"),
                reasoning_model=body.get("reasoning_model"),
                api_key=body.get("api_key"),
                timeout_sec=body.get("timeout_sec"),
                max_tokens=body.get("max_tokens"),
                enabled=body.get("enabled"),
                generate_per_round=body.get("generate_per_round"),
                fallback_enabled=fb.get("enabled"),
                fallback_name=fb.get("name"),
                fallback_base_url=fb.get("base_url"),
                fallback_model=fb.get("model"),
                fallback_api_key=fb.get("api_key"),
                fallback_timeout_sec=fb.get("timeout_sec"),
            )
        if path == "/api/evolve/config_sync":
            # 统一配置源广播：个人中心在线大模型 → 8787/8788 yaml ai 段 +
            # 8777 evolve 主 LLM(.11) 与「在线兜底大模型」，并热更新/解锁熔断。
            return 200, config_sync.sync_all(
                main_config=getattr(engine, "_main_config", None),
                do_yaml=bool(body.get("do_yaml", True)))
        if path == "/api/evolve/llm/test":
            return 200, engine.test_llm()
        if path == "/api/evolve/data":
            return 200, engine.update_data(
                source=body.get("source"),
                symbols=body.get("symbols"),
                interval=body.get("interval"),
                bars=body.get("bars"),
                console_data_dir=body.get("console_data_dir"),
            )
        if path == "/api/evolve/experience/mark":
            return 200, engine.mark_experience(
                str(body.get("id") or ""), str(body.get("mark") or ""))
        if path == "/api/evolve/assist":
            return 200, engine.ask_assist(str(body.get("question") or ""))
    except (ModeError, ValueError) as exc:
        return 409, {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        log.exception("evolve API 处理失败")
        return 500, {"ok": False, "error": str(exc)[:300]}
    return 404, {"ok": False, "error": "not found"}


def route_request(method: str, path: str, query: dict | None = None,
                  body: dict | None = None, *, engine: EvolutionEngine | None = None,
                  config_path: str | Path = "config.yaml") -> tuple[int, dict]:
    """供 api.py 挂载调用的统一入口。

    用法（api.py 最小追加）：
        from .evolve.server import route_request
        code, payload = route_request("GET", path, qs, None,
                                      config_path=getattr(cfg, "_config_path", "config.yaml"))
        # POST 同样传 self._body() 作为 body；鉴权由 api.py 现有逻辑负责。
    """
    if engine is None:
        try:
            engine = get_shared_engine(config_path)
        except RuntimeError as exc:   # 环境守卫拒绝复用（sim/live 混写防护）
            return 500, {"ok": False, "error": str(exc)[:300]}
        except Exception as exc:  # noqa: BLE001
            log.exception("evolve 引擎初始化失败")
            return 500, {"ok": False, "error": f"evolve 初始化失败：{exc}"[:300]}
    m = str(method).upper()
    if m == "GET":
        return dispatch_get(engine, path, query or {})
    if m == "POST":
        return dispatch_post(engine, path, body or {})
    return 405, {"ok": False, "error": "method not allowed"}



def make_handler(engine: EvolutionEngine, token: str = ""):
    class Handler(BaseHTTPRequestHandler):
        server_version = "tradeagent-evolve/1.0"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args) -> None:
            log.debug("http " + fmt, *args)

        def _send(self, code: int, payload: dict) -> None:
            body = _json_bytes(payload)
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_file(self, path: Path) -> None:
            if not path.is_file():
                self._send(404, {"ok": False, "error": "not found"})
                return
            body = path.read_bytes()
            ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            if path.suffix in (".html", ".js", ".css"):
                ctype += "; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(body)

        def _auth_ok(self) -> bool:
            if not token:
                return True
            supplied = self.headers.get("X-Evolve-Token", "")
            if not supplied:
                return False
            try:
                return secrets.compare_digest(supplied, token)
            except TypeError:
                return False

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            try:
                data = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                return data if isinstance(data, dict) else {}
            except json.JSONDecodeError:
                return {}

        # ---------- GET ----------
        def do_GET(self) -> None:  # noqa: N802
            url = urlparse(self.path)
            path = url.path
            qs = parse_qs(url.query)

            if path in ("/", "/index.html"):
                self._send_file(WEBUI_DIR / "evolve.html")
                return
            if path in ("/evolve.js", "/evolve.css"):
                self._send_file(WEBUI_DIR / path.lstrip("/"))
                return
            if path == "/health":
                self._send(200, {"ok": True, "ts": int(time.time())})
                return
            if path.startswith("/api/evolve/"):
                if not self._auth_ok():
                    self._send(401, {"ok": False, "error": "token invalid"})
                    return
                code, payload = dispatch_get(engine, path, qs)
                self._send(code, payload)
                return
            self._send(404, {"ok": False, "error": "not found"})

        # ---------- POST ----------
        def do_POST(self) -> None:  # noqa: N802
            url = urlparse(self.path)
            path = url.path
            if not path.startswith("/api/evolve/"):
                self._send(404, {"ok": False, "error": "not found"})
                return
            if not self._auth_ok():
                self._send(401, {"ok": False, "error": "token invalid"})
                return
            code, payload = dispatch_post(engine, path, self._body())
            self._send(code, payload)

    return Handler


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    """浏览器预连接/刷新主动断开时只记访问日志，不打印 Traceback。"""

    def handle_error(self, request, client_address) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def create_server(engine: EvolutionEngine, host: str = "127.0.0.1",
                  port: int = 8790, token: str = "") -> ThreadingHTTPServer:
    handler = make_handler(engine, token)
    httpd = _QuietThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    return httpd


def run_server(engine: EvolutionEngine) -> None:
    cfg = engine.cfg
    token = os.environ.get(cfg.server.token_env, "")
    httpd = create_server(engine, cfg.server.host, cfg.server.port, token)
    log.info("进化模块服务启动：http://%s:%d/（token %s）",
             cfg.server.host, cfg.server.port, "已启用" if token else "未启用")
    try:
        httpd.serve_forever()
    finally:
        httpd.shutdown()
