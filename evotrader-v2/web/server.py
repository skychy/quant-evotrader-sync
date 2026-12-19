"""实战看盘服务。启动：python -m web.server  然后打开 http://127.0.0.1:8777/

只绑定 127.0.0.1。/replay/ 下是原来的回放器（viz 目录）。
"""
from __future__ import annotations
import sys
from uuid import uuid4
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from sim import config as C
from sim.config import CYCLES
# 看盘引擎依赖 pandas/numpy/pyarrow；缺失时降级为不可用，进化控制台不受影响
try:
    from web.card_browser import browse_cards
    from web.live import LiveEngine, saved_market
    _LIVE_IMPORT_ERR = ""
except Exception as _exc:  # noqa: BLE001
    browse_cards = None
    LiveEngine = None
    saved_market = None
    _LIVE_IMPORT_ERR = f"{type(_exc).__name__}: {_exc}"

STATIC = Path(__file__).resolve().parent / "static"
VIZ = ROOT / "viz"
PORT = 8777
RUN_ID = uuid4().hex

app = FastAPI(title="EvoTrader Live")
manager = None
engine = None
LIVE_ERR = _LIVE_IMPORT_ERR
if not LIVE_ERR:
    try:
        if C.MULTI_MARKET_ENABLED:
            from web.markets import MarketManager
            manager = MarketManager()
        else:
            symbol, interval, source = saved_market()
            engine = LiveEngine(symbol, interval, source=source)
    except Exception as _exc:  # noqa: BLE001
        manager = None
        engine = None
        LIVE_ERR = f"{type(_exc).__name__}: {_exc}"


def _force_watch_paused():
    """零大模型开销：服务启动后看盘 AI 一律暂停，不沿用存档里的 paused=false。

    仅作用于本进程启动时构造的引擎；用户可在页面显式点「继续」。
    绝不下单、不碰 8787 实盘、不写 8788 state.json。
    """
    if manager is not None:
        for e in (manager.engines or {}).values():
            e.paused = True
    elif engine is not None:
        engine.paused = True


_force_watch_paused()


def _live_unavailable():
    return JSONResponse(
        {"ok": False, "degraded": True,
         "error": f"看盘引擎不可用（{LIVE_ERR}）；基因进化控制台在 /evolve 正常可用。"},
        status_code=503)


def _warmup_cold_paths(_done=None):
    """后台静默预热 evolve 三个冷点，消除首请求 5~6s 卡顿。

    只读安全：reconcile 只读个人中心 state.json（不写 8788 state.json）；
    console/watch 仅 GET 8788 各只读接口；全程不碰 8787 实盘、不下单。
    失败静默，绝不影响服务可用性。
    """
    import time
    # 关键冷点：equity_sync 首次 import（account_snapshot ~5.7s）必须在
    # 对外接流量前吸收，故在后台线程第一时间同步跑，不 sleep。
    try:
        from evolve import equity_sync as _EQ
        from evolve.server import get_shared_engine as _gse
        _eng = _gse(EVO_CONFIG_PATH)
        _EQ.account_snapshot(_eng.cfg.mode, sandbox=bool(_eng.cfg.live.sandbox))
    except Exception as exc:  # noqa: BLE001
        print(f"[warmup] account cold failed: {exc}", flush=True)
    jobs = (
        ("status", lambda: _evo_route(
            "GET", "/api/evolve/status", {}, None, config_path=EVO_CONFIG_PATH)),
        ("console", lambda: _evo_route(
            "GET", "/api/evolve/console", {}, None, config_path=EVO_CONFIG_PATH)),
        ("watch", lambda: _watch_monitor.read_monitor(
            _evo_workdir(EVO_CONFIG_PATH))),
    )
    for _name, _job in jobs:
        try:
            _job()
        except Exception as exc:  # noqa: BLE001 - 预热失败不影响服务可用性
            print(f"[warmup] {_name} failed: {exc}", flush=True)
    try:
        (Path(__file__).resolve().parent / ".warmup_done").write_text("ok", encoding="utf-8")
    except Exception:
        pass
    finally:
        if _done is not None:
            _done.set()


@app.on_event("startup")
def _start():
    import threading
    # 对外接流量前同步吸收冷点（上限 12s，只读；失败不阻塞服务）
    _done = threading.Event()
    threading.Thread(target=_warmup_cold_paths, args=(_done,), daemon=True,
                     name="evo-warmup").start()
    _done.wait(timeout=12)
    tgt = manager or engine
    if tgt is None:
        return
    threading.Thread(target=tgt.start, daemon=True).start()


@app.on_event('shutdown')
def _stop():
    tgt = manager or engine
    if tgt is not None:
        tgt.stop()


if manager is not None:
    @app.get('/api/markets')
    def api_markets():
        return manager.list_markets()

    @app.post('/api/markets')
    async def api_add_markets(req: Request):
        return await run_in_threadpool(manager.add, await req.json())

    @app.post('/api/markets/{market_id}/select')
    def api_select_market(market_id: str):
        return manager.select(market_id)

    @app.delete('/api/markets/{market_id}')
    def api_remove_market(market_id: str):
        return manager.remove(market_id)


def _read(method, *args):
    if manager is None and engine is None:
        raise RuntimeError(LIVE_ERR or "看盘引擎不可用")
    if manager is not None:
        data = manager.read(method, *args)
    else:
        data = getattr(engine, method)(*args)
        if method in ('state', 'get_config'):
            data = dict(data, multi_market=False)
    if method == 'state':
        data['run_id'] = RUN_ID
    return JSONResponse(data)


@app.get("/")
def index():
    """根路径 = 进化交易控制台（8788 导航「进化交易」跳 8777/ 即见控制台）。"""
    return FileResponse(_EVO_WEBUI / "evolve.html", headers={"Cache-Control": "no-store"})


@app.get("/watch")
def watch():
    """看盘页（自主进化交易 AI · 实战），从根路径迁出，保留原访问路径。"""
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/api/state")
def api_state():
    if manager is None and engine is None:
        return _live_unavailable()
    return _read('state')


@app.get("/api/bars")
def api_bars():
    if manager is None and engine is None:
        return _live_unavailable()
    return _read('bars')


@app.get("/api/heat")
def api_heat(since: int = 0):
    if manager is None and engine is None:
        return _live_unavailable()
    return _read('heat_payload', since)


@app.get("/api/trace")
def api_trace():
    if manager is None and engine is None:
        return _live_unavailable()
    return _read('trace')


@app.post("/api/toggle")
def api_toggle(req: Request):
    if manager is None and engine is None:
        return _live_unavailable()
    if manager is not None:
        return JSONResponse(manager.toggle(req.headers.get('x-market-id')))
    return JSONResponse({"paused": engine.toggle_pause()})


@app.post("/api/switch")
async def api_switch(req: Request):
    if manager is None and engine is None:
        return _live_unavailable()
    body = await req.json()
    if manager is not None:
        return await run_in_threadpool(manager.set_config, body, req.headers.get('x-market-id'), switch_only=True)
    return JSONResponse(engine.request_switch(body.get("symbol"), body.get("interval"), body.get("source")))


@app.get("/api/config")
def api_config():
    if manager is None and engine is None:
        return _live_unavailable()
    return _read('get_config')


@app.post("/api/config")
async def api_set_config(req: Request):
    if manager is None and engine is None:
        return _live_unavailable()
    body = await req.json()
    if manager is not None:
        return await run_in_threadpool(manager.set_config, body, req.headers.get('x-market-id'))
    result = engine.set_config(body)
    if result.get('config') is not None:
        result['config']['multi_market'] = False
    return JSONResponse(result)


@app.get("/api/experience-cards")
def api_experience_cards(source: str = "backtest", cycle: str = CYCLES[0], page: int = Query(1, ge=1)):
    if source not in ("backtest", "live") or cycle not in CYCLES:
        return JSONResponse({"error": "无效的经验卡来源或市场周期"}, status_code=400)
    return JSONResponse(browse_cards(source, cycle, page), headers={"Cache-Control": "no-store"})


@app.post("/api/qq/test")
def api_qq_test(req: Request):
    if manager is None and engine is None:
        return _live_unavailable()
    if req.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        return JSONResponse({"ok": False, "error": "请从 QQ 通知设置中发起测试"}, status_code=415)
    target = manager.selected()[1] if manager is not None else engine
    return JSONResponse(target.test_qq())


@app.get("/api/llm/health")
async def api_llm_health(force: int = 0):
    """模型配置 & 兜底 API 的实时连通状态（分别探测 /models）。

    前端「测试连接」按钮带 force=1；当前后端每次都做真实轻量探测，
    故 force 只作语义标记，不影响结果。
    """
    from web import llm_health
    try:
        result = await run_in_threadpool(llm_health.health_snapshot)
    except Exception as exc:  # noqa: BLE001 - 探测异常也要给前端结构化状态
        result = {"ok": False, "error": str(exc)[:200],
                  "primary": {"status": "offline", "error": str(exc)[:120]},
                  "fallback": {"status": "unconfigured"}}
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@app.get("/api/stream")
def api_stream():
    """AI 实时分析：SSE 流式推送（思考 + 正文增量）。"""
    if manager is None and engine is None:
        return _live_unavailable()
    return StreamingResponse((manager or engine).stream_events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


app.mount("/static", StaticFiles(directory=STATIC), name="static")
if VIZ.exists():
    app.mount("/replay", StaticFiles(directory=VIZ, html=True), name="replay")


# ==================== 基因进化控制台（evolve 包挂载） ====================
# 复用 evolve/server.py 的 route_request，不重复实现业务逻辑。
# evolve 引擎懒加载单例，工作目录由 config_path 推导（v2 项目内独立目录）。
from evolve.server import (route_request as _evo_route, WEBUI_DIR as _EVO_WEBUI,
                           workdir_for_main_config as _evo_workdir)
from web import watch_monitor as _watch_monitor

# 控制台主配置（决定 evolve 复用哪份 exchange/qq 配置）：
#   1) 环境变量 EVOLVE_CONSOLE_CONFIG（显式指定，优先级最高）
#   2) 与控制台同机时的默认 sim 配置
#   3) 本项目内 config.yaml（完全独立运行时自备）
def _resolve_evo_config() -> Path:
    import os as _os
    env_path = _os.environ.get("EVOLVE_CONSOLE_CONFIG", "").strip()
    if env_path and Path(env_path).exists():
        return Path(env_path)
    for cand in ("/etc/trade-agent/config-sim.yaml",
                 "/etc/trade-agent/config.yaml"):
        if Path(cand).exists():
            return Path(cand)
    return ROOT / "config.yaml"


EVO_CONFIG_PATH = _resolve_evo_config()


@app.get("/evolve")
def evo_index():
    return FileResponse(_EVO_WEBUI / "evolve.html", headers={"Cache-Control": "no-store"})


@app.get("/evolve/{fname}")
def evo_asset(fname: str):
    if fname not in ("evolve.js", "evolve.css"):
        return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
    # 静态资源禁缓存：避免前端重构后浏览器命中旧 JS，与新 HTML 元素错配
    # （旧 JS 里 $("sel-mode").value=... 会在新页面抛 setting 'value' of null）
    return FileResponse(_EVO_WEBUI / fname, headers={"Cache-Control": "no-store"})


@app.get("/api/evolve/{rest:path}")
def evo_get(rest: str, request: Request):
    qs = {k: [v] for k, v in request.query_params.items()}
    code, payload = _evo_route("GET", "/api/evolve/" + rest, qs, None,
                               config_path=EVO_CONFIG_PATH)
    return JSONResponse(payload, status_code=code)


@app.post("/api/evolve/{rest:path}")
async def evo_post(rest: str, request: Request):
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    code, payload = await run_in_threadpool(
        _evo_route, "POST", "/api/evolve/" + rest, {}, body if isinstance(body, dict) else {},
        config_path=EVO_CONFIG_PATH)
    return JSONResponse(payload, status_code=code)


@app.get("/api/watch/monitor")
async def watch_monitor_api():
    """看盘页只读联动：8777 冠军 / 8788 模拟盘持仓 / paper 账本最近记录。

    纯只读，不调用任何大模型；8788 仅 GET /api/state，不写 state.json。
    """
    try:
        workdir = _evo_workdir(EVO_CONFIG_PATH)
        data = await run_in_threadpool(_watch_monitor.read_monitor, workdir)
        return JSONResponse(data, headers={"Cache-Control": "no-store"})
    except Exception as exc:  # noqa: BLE001 - 监控失败不影响看盘主流程
        return JSONResponse({"ok": False, "error": str(exc)[:200]},
                            status_code=503, headers={"Cache-Control": "no-store"})


@app.post("/api/watch/market-close")
async def watch_market_close():
    """看盘页市价全平：仅 8788 模拟盘，须经前端 confirm 二次确认后调用。

    透传 8788 /api/command close_all（broker.close_position reduceOnly，
    dry_run 下 8788 拒绝执行）。绝不触碰 8787 实盘、绝不直接写 state.json。
    """
    try:
        result = await run_in_threadpool(_watch_monitor.market_close)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except Exception as exc:  # noqa: BLE001 - 平仓异常如实回传
        return JSONResponse({"ok": False, "error": str(exc)[:200]},
                            status_code=503, headers={"Cache-Control": "no-store"})


@app.post("/api/watch/live-toggle")
async def watch_live_toggle(request: Request):
    """看盘页 8787 策略总开关：须经前端 confirm 二次确认后调用。

    仅转发 enable_strategy / disable_strategy 到 8787 /api/command，
    绝不修改 dry_run / 风控阈值 / state.json。异步队列指令，受理后下个 tick 执行。
    """
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    enabled = bool(body.get("enabled")) if isinstance(body, dict) else False
    result = await run_in_threadpool(_watch_monitor.live_toggle, enabled)
    if not isinstance(result, dict):
        result = {"ok": False, "error": "响应格式异常"}
    # 回传实际下发的指令，便于前端/审计确认只碰了策略开关
    result["cmd"] = "enable_strategy" if enabled else "disable_strategy"
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
