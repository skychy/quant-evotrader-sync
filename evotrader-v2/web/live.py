"""实盘引擎：币安实时 K 线 → 和回测同一个 EpisodeRunner 逐根推进 → 模拟成交。

- 只把已收盘的 M15/H1 交给 AI（正在走的那根只给页面画图）。
- AI 只在每根 M15 收盘时调用一次。
- 不真下单：挂单/成交/止盈止损都按收盘 K 线模拟，规则与回测完全一致。
- 读回测攒下的经验卡给 AI 参考；实盘结果写进单独的 cards_live / episodes_live。
"""
from __future__ import annotations
import collections
import dataclasses
import json
import logging
import re
import os
import threading
import time
import traceback
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request, build_opener

import pandas as pd

from sim import config as C, data as D, cards as CARDS, labels as LAB
from sim import llm as LLM
from web import orderflow as OF
from sim.engine import EpisodeRunner
from sim.ai_decider import AIDecider
from sim.runner import _chart_data
from . import executor as EXEC
from . import binance_feed as F
from . import binance_spot as SPOT
from . import heat as HEAT
from . import mt5_feed as MT5
from . import tradingview_feed as TV
from . import weex_feed as WEEX
from . import live_checkpoint as checkpoint

ROOT = C.ROOT
LIVE_EP_DIR = ROOT / "episodes_live"
LIVE_CARDS_DIR = ROOT / "knowledge" / "cards_live"
BOOT_M15 = 600
BOOT_H1 = 300
POLL_SEC = 1.5
MAX_CATCHUP = 8          # 较长积压仅补算已有订单，不追发过期信号


SETTINGS_FILE = Path(__file__).resolve().parent / ".live_settings.json"   # 设置页的值存盘（已 gitignore）

# 执行后端（WEEX 实盘/沙盒）的成交日志：只追加，不轮转。
EXEC_LOG = ROOT / "data" / "exec_trades.jsonl"


_LOG = logging.getLogger(__name__)

# QQ 机器人通知（复用 evolve.notify.build_notifier，同机对接控制台 qqbot）。
# 通知配置读控制台 config.yaml 的 qq 段，看盘页不再存盘 webhook。


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def build_qq_notifier(workdir=None):
    """按控制台主配置构建 QQ 机器人通知器（同机复用控制台 qqbot）。

    配置来源：控制台 config.yaml（qq.app_id / app_secret / push_targets / enabled）
    + 运行期 state.json 覆盖。未配置或控制台未启用时返回 enabled=False 的通知器，
    发送方直接跳过，不影响看盘主流程。
    """
    try:
        from pathlib import Path
        from evolve.notify import build_notifier
        from evolve.config import NotifyCfg
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("QQ 通知模块不可用：%s", exc)
        return None
    try:
        wd = Path(workdir) if workdir else Path.cwd()
        return build_notifier(
            wd, NotifyCfg(),
            main_config=os.environ.get("EVOLVE_CONSOLE_CONFIG", ""))
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("QQ 通知器构建失败：%s", exc)
        return None


def _send_qq_order(notifier, symbol: str, interval: str, order, reason: str):
    if notifier is None or not getattr(notifier, "enabled", False):
        return
    side = "做多" if order.side == "buy" else "做空"
    kind = "突破单" if order.kind == "stop" else "限价单"
    text = (f"【模拟挂单信号】{symbol} · {interval} · {side}{kind}\n"
            f"入场：{order.entry} | 止损：{order.sl}\n"
            f"止盈 1：{order.tp1} | 止盈 2：{order.tp2}")
    if reason:
        text += f"\n理由：{reason[:1000]}"
    notifier.send(text)


def _send_qq_text(notifier, text: str) -> dict:
    if notifier is None or not getattr(notifier, "enabled", False):
        return {"ok": False, "error": "QQ 机器人未启用（需在控制台 config 配置 app_id/app_secret 与推送目标）"}
    try:
        ok = notifier.send(text)
        return {"ok": True} if ok else {"ok": False, "error": "QQ 发送失败"}
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("QQ 通知发送失败：%s", type(exc).__name__)
        return {"ok": False, "error": f"未能发送到 QQ：{exc}"}


def _qq_status(notifier) -> dict:
    if notifier is None:
        return {"enabled": False, "targets": 0, "reason": "QQ 通知模块不可用"}
    try:
        return notifier.status
    except Exception:  # noqa: BLE001
        return {"enabled": False, "targets": 0, "reason": "QQ 通知状态读取失败"}


def load_settings(path: Path | None = SETTINGS_FILE) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8")) if path else {}
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


DEFAULT_SOURCE = "binance_spot"
DEFAULT_MARKET_SOURCE = DEFAULT_SOURCE  # 新部署默认币安现货 XAUTUSDT，已有设置优先。
SOURCES = [(DEFAULT_SOURCE, "币安现货"), ("binance", "币安合约"), ("weex", "WEEX 合约"),
           ("mt5", "MetaTrader 5 (MT5)"), ("tradingview", "TradingView")]
_SOURCE_NAMES = dict(SOURCES)
_FEEDS = {DEFAULT_SOURCE: SPOT, "binance": F, "weex": WEEX, "mt5": MT5, "tradingview": TV}
_BINANCE_SOURCES = {DEFAULT_SOURCE, "binance"}
# 支持「订单流/热力图」辅助数据的源：币安全功能；WEEX 支持持仓量+订单簿+成交分布（无期权/IV）
_ASSIST_SOURCES = {DEFAULT_SOURCE, "binance", "weex"}


def _normalize_symbol(symbol: str, source: str) -> str | None:
    symbol = symbol.strip()
    if source == "tradingview":
        return TV.normalize_symbol(symbol)
    if source == "weex":
        return WEEX.normalize_symbol(symbol)
    if source in _BINANCE_SOURCES:
        symbol = symbol.upper()
        pattern = r"[A-Z0-9]{3,20}"
    else:
        pattern = r"[A-Za-z0-9_.#&+/-]{1,64}"
    return symbol if re.fullmatch(pattern, symbol) else None


def _presets(source: str) -> list[str]:
    if source == 'mt5':
        return MT5.presets()
    return getattr(_FEEDS[source], "PRESETS", C.PRESET_SYMBOLS)


def saved_market(path: Path | None = SETTINGS_FILE) -> tuple[str, str, str]:
    """上次用的品种和周期；没有或不合法就用默认。"""
    s = load_settings(path)
    source = s.get("source")
    has_source = isinstance(source, str) and source in _FEEDS
    source = source if has_source else DEFAULT_MARKET_SOURCE
    stored_symbol = s.get("symbol") if has_source else None
    sym = _normalize_symbol(stored_symbol, source) if isinstance(stored_symbol, str) else None
    sym = sym or (MT5.PRESETS[0] if source == 'mt5' else _presets(source)[0])
    iv = s.get("interval", "15m")
    if not isinstance(iv, str) or iv not in C.TF_PAIR:
        iv = "15m"
    return sym, iv, source


class LiveEngine:
    # 周期标签和高周期行情提供器仍由 sim 进程共享，锁顺序：context → market → lock。
    _context_lock = threading.RLock()

    def __init__(self, symbol: str | None = None, interval: str = "15m",
                 settings_path: Path | None = SETTINGS_FILE, heat_cache: Path | None = HEAT.CACHE_FILE,
                 *, source: str = DEFAULT_SOURCE, instance_id: str | None = None):
        if instance_id is not None and not re.fullmatch(r'm[1-9][0-9]*', instance_id):
            raise ValueError('无效监控编号')
        self.instance_id = instance_id or 'default'
        self.on_mt5_resolved = None
        self._stop_event = threading.Event()
        self._threads = []
        self._capture_stream = None
        if instance_id:
            settings_path = None  # 多路设置由管理器统一持久化
        self.settings_path = settings_path       # None = 不存盘（测试用）
        self.symbol = symbol if symbol is not None else _presets(source)[0]
        self.source = source
        self._market_lock = threading.Lock()  # 切源与 AI 推进互斥；不会在持锁时等待行情
        self.interval = interval
        self.high_interval = C.TF_PAIR[interval] if instance_id else C.set_timeframe(interval)
        self.tf_sec = C.TF_SECONDS[interval]
        self.lock = threading.RLock()
        self.m15: pd.DataFrame | None = None
        self.h1: pd.DataFrame | None = None
        self.forming: dict | None = None
        self.forming_h1: dict | None = None
        self.price: float | None = None
        self.queue: collections.deque[int] = collections.deque()
        self.runner: EpisodeRunner | None = None
        self.ai: AIDecider | None = None
        self._plan_retry_index: int | None = None
        self.paused = False
        self.ai_busy = False
        self.ai_task = ""
        self.error = ""
        self.connectivity_failed = False
        self.orderflow_on = True                # 默认开启订单流/期权辅助
        self.heat_ai_on = True                  # 默认开启热力图/成交量辅助
        self._qq_notifier = None            # QQ 机器人通知器（懒加载）
        self._restore_settings()                # 读回上次设置页存的值（没有就用默认）
        prefix = f'.heat_{instance_id}' if instance_id else '.heat'
        if instance_id and heat_cache:
            heat_cache = heat_cache.with_name(f'{prefix}_cache.jsonl')
        spot_cache = heat_cache.with_name(f'{prefix}_spot_cache.jsonl') if heat_cache else None
        self._heat_feeds = {"binance": HEAT.HeatFeed(cache_path=heat_cache),
                            DEFAULT_SOURCE: HEAT.HeatFeed(cache_path=spot_cache, feed=SPOT),
                            "weex": HEAT.HeatFeed(cache_path=heat_cache, feed=WEEX)}
        self.history: list[dict] = []          # 已结束的实盘局（新的在后）
        self.pending_labels: list[str] = []
        self.started = False
        # 流式：当前这次 AI 调用的思考/正文缓冲 + 历史段落（SSE 推给页面）
        self.stream_cond = threading.Condition(self.lock)
        self.stream_seq = 0
        self.stream_cur = {"id": 0, "reasoning": "", "content": "", "t": 0, "phase": "", "done": True}
        self.stream_log: list[dict] = []       # 过去几段，新的在后
        self.switch_req: dict | None = None     # 待处理的切换请求
        self._decision_requested = False
        self._order_window = None
        self._last_action_time = None
        self._checkpoint_path = LIVE_EP_DIR / '.active.json.gz' if settings_path == SETTINGS_FILE else (
            settings_path.with_suffix('.active.json.gz') if settings_path else None)
        if instance_id:
            self._checkpoint_path = LIVE_EP_DIR / f'.active_{instance_id}.json.gz'
        self._offline_end = -1
        self._restored_id = None
        self._save_failed = False
        self._poll_wakeup = threading.Event()
        # 单笔名义额（USDT）：实盘下单时把价格换算成数量，默认 20U（保守）
        self._exec_notional_usdt = 20.0
        # ---- 执行后端（纸面 / WEEX 沙盒）：默认纸面，绝不隐式开真盘 ----
        self.executor = self._build_executor()
        LIVE_EP_DIR.mkdir(parents=True, exist_ok=True)
        LIVE_CARDS_DIR.mkdir(parents=True, exist_ok=True)
        self._load_history()
        self._load_pending()      # 恢复上次没补完标签的局（重启不丢，B 修复）

    # ---------------- 执行后端 ----------------
    def _build_executor(self) -> EXEC.BaseExecutor:
        """按控制台配置构建执行后端。

        默认走 PaperExecutor（纸面成交，与既有行为完全一致，零风险）。
        只有当控制台主配置里显式启用 WEEX 实盘开关时，才桥接 WeexBroker。
        任何异常（缺 Key、配置缺失）都降级为纸面，绝不阻断看盘主流程。
        **例外**：双锁拦截（sandbox=false 且 live_confirm 不匹配）会直接抛出
        ``LiveSafetyError``，不降级 —— 这是红线，宁可启动失败也不能静默跑。
        """
        try:
            from . import _broker_factory
            live_cfg = _broker_factory.weex_live_cfg()
            if live_cfg is None:
                return EXEC.PaperExecutor(symbol=self.symbol)
            # 安全优先：先做双锁校验，再构建 broker。
            # 顺序不能反 —— 否则 sandbox=false 且缺 Key 时会因 broker=None
            # 静默降级纸面，绕过红线（用户以为在跑实盘，实际什么都没做）。
            if live_cfg.get("order_enabled", False) and not live_cfg.get("sandbox", True):
                if str(live_cfg.get("live_confirm", "")) != EXEC.LIVE_CONFIRM_TOKEN:
                    raise EXEC.LiveSafetyError(
                        "拒绝初始化实盘执行器：live.sandbox=false 时必须同时显式声明 "
                        f'live.live_confirm="{EXEC.LIVE_CONFIRM_TOKEN}"。'
                        "为避免误开真金白银实盘，已拦截（未构建任何执行后端）。")
            broker = _broker_factory.build_weex_broker(self.symbol)
            if broker is None:
                return EXEC.PaperExecutor(symbol=self.symbol)
            # 单笔名义额（USDT）：用于把价格换算成下单数量
            self._exec_notional_usdt = float(live_cfg.get("notional_usdt", 20.0) or 20.0)
            return EXEC.build_executor(
                backend="weex", symbol=self.symbol,
                order_enabled=live_cfg.get("order_enabled", False),
                sandbox=live_cfg.get("sandbox", True),
                live_confirm=live_cfg.get("live_confirm", ""),
                broker=broker,
                risk_per_trade_usdt=live_cfg.get("risk_per_trade_usdt", 0.0),
                max_notional_usdt=live_cfg.get("max_notional_usdt", 0.0))
        except EXEC.LiveSafetyError as exc:
            # 双锁拦截是「预期内的拒绝」：明确记录并抛出，不降级成纸面
            # （避免用户误以为在跑实盘）。
            _LOG.error("实盘双锁拦截：%s", exc)
            raise
        except Exception as exc:  # noqa: BLE001 - 其它构建失败一律降级纸面
            _LOG.warning("执行后端构建失败，降级为纸面成交：%s", exc)
            return EXEC.PaperExecutor(symbol=self.symbol)

    # ---------------- 启动 ----------------
    def import_single_checkpoint(self):
        """首次启用时让 m1 接手旧局；沿用原局号和已有动作 ID。"""
        if self.instance_id != 'm1':
            raise ValueError('单路存档只能导入首路')
        previous = LIVE_EP_DIR / '.active.json.gz'
        if previous.exists() and not self._checkpoint_path.exists():
            previous.replace(self._checkpoint_path)
        pending = LIVE_EP_DIR / '.pending_labels.json'
        if pending.exists() and not self._pending_file().exists():
            pending.replace(self._pending_file())
            self._load_pending()

    def _activate_context(self):
        self.high_interval = C.set_timeframe(self.interval)
        D.H1_PROVIDER = self._h1_provider

    def start(self):
        with self.lock:
            if self.started or self._stop_event.is_set():
                return
            self.started = True
            if self.instance_id == 'default':
                self._activate_context()
            for name, target in [('live-poll', self._poll_loop), ('market-snapshots', self._capture_loop),
                                 ('live-ai', self._worker_loop)]:
                thread = threading.Thread(target=target, name=f'{name}-{self.instance_id}', daemon=True)
                self._threads.append(thread)
                thread.start()

    def stop(self):
        """删除一路不作废其模拟局；已落盘的检查点、历史和经验卡都保留。"""
        self._stop_event.set()
        self._poll_wakeup.set()
        with self.stream_cond:
            self.started = False
            self.stream_cond.notify_all()
            stream = self._capture_stream
        if stream is not None:
            stream.stop()
        for feed in self._heat_feeds.values():
            feed.stop()
        deadline = time.monotonic() + 1
        for thread in self._threads:
            if thread is not threading.current_thread():
                thread.join(max(0, deadline - time.monotonic()))

    @property
    def _feed(self):
        return _FEEDS[self.source]

    @property
    def heat(self):
        return self._heat_feeds.get(self.source)

    def _bootstrap(self):
        if self.source == 'mt5':
            actual = MT5.resolve(self.symbol)
            if self.on_mt5_resolved:
                self.on_mt5_resolved(self, actual)
            elif actual != self.symbol:
                with self.lock:
                    self.symbol = actual
                    if not self._save_settings():
                        raise RuntimeError('无法保存 MT5 实际品种名称')
        m, fm = self._feed.klines(self.symbol, self.interval, BOOT_M15)
        h, fh = self._feed.klines(self.symbol, self.high_interval, BOOT_H1)
        if len(m) < C.WARMUP_BARS or h.empty:
            raise RuntimeError(f"{self.symbol} 历史行情不足，等待至少 {C.WARMUP_BARS} 根主周期 K 线")
        m, h = F.add_indicators(m, self.interval), F.add_indicators(h, self.high_interval)
        price = fm["close"] if fm else float(m["close"].iloc[-1])
        if self._stop_event.is_set():
            return
        if self.heat is not None:
            self.heat.start(self.symbol, price)
            if self._stop_event.is_set():
                self.heat.stop()
                return
            if self.heat.symbol != self.symbol:
                self.heat.set_symbol(self.symbol, price)
        with self.lock:
            if self._checkpoint_path and self._checkpoint_path.exists():
                try:
                    m = checkpoint.restore(self, self._checkpoint_path, m)
                    self._restored_id = self.runner.episode_id
                except Exception as exc:
                    self.runner = self.ai = None
                    raise RuntimeError(f'恢复原模拟局失败，暂停开新局：{exc}') from exc
            self.m15, self.h1 = m, h
            self.forming, self.forming_h1 = fm, fh
            self.price = price
            self.error = ""
            self.connectivity_failed = False

    def _save_active(self):
        path = getattr(self, '_checkpoint_path', None)
        if not path:
            return
        self._save_failed = True
        if self.runner is None:
            path.unlink(missing_ok=True)
        else:
            checkpoint.write(path, checkpoint.snapshot(self))
        self._save_failed = False

    def _h1_provider(self, m15_close_time: int, n: int | None):
        h = self.h1
        hi_sec = C.TF_SECONDS[self.high_interval]
        closed = h[h["time"] + hi_sec <= m15_close_time]
        if n:
            closed = closed.tail(n)
        return closed.reset_index(drop=True)

    # ---------------- 流式：AI 边想边推 ----------------
    def _open_stream(self, phase: str):
        """一根 K 线的决策开始：开一段新流（本段内的重试都并进来）。"""
        with self.stream_cond:
            self.stream_seq += 1
            self.stream_cur = {"id": self.stream_seq, "reasoning": "", "content": "",
                               "t": int(time.time()), "phase": phase, "done": False}
            self.ai_busy = True
            self.ai_task = {"plan": "开局判周期", "manual": "手动模拟决策"}.get(phase, "逐根决策")
            self.stream_cond.notify_all()

    def _make_sink(self, phase: str, try_idx: int = 0):
        """返回写入当前段的 sink。try_idx>0 表示本段内的重试，先插一个分隔标记。
        若还没开段（兼容直接调用），则补开一段。"""
        with self.stream_cond:
            if self._stop_event.is_set():
                raise InterruptedError('监控已停止')
            if self.stream_cur.get("done", True):
                self._open_stream_locked(phase)
            if try_idx > 0:
                sep = f"\n\n── 第 {try_idx + 1} 次（重挑，上次不合规）──\n"
                self.stream_cur["content"] += sep
                self.stream_cond.notify_all()

        def sink(piece: str, kind: str):
            with self.stream_cond:
                if self._stop_event.is_set():
                    raise InterruptedError('监控已停止')
                if kind == "reasoning":
                    self.stream_cur["reasoning"] += piece
                else:
                    self.stream_cur["content"] += piece
                self.stream_cond.notify_all()
        return sink

    def _open_stream_locked(self, phase: str):
        """已持 stream_cond 时开段。"""
        self.stream_seq += 1
        self.stream_cur = {"id": self.stream_seq, "reasoning": "", "content": "",
                           "t": int(time.time()), "phase": phase, "done": False}
        self.ai_busy = True
        self.ai_task = {"plan": "开局判周期", "manual": "手动模拟决策"}.get(phase, "逐根决策")
        self.stream_cond.notify_all()

    def _flush_stream(self):
        with self.stream_cond:
            cur = self.stream_cur
            cur["done"] = True
            if cur["reasoning"] or cur["content"]:
                self.stream_log.append(dict(cur))
                self.stream_log = self.stream_log[-12:]
            self.stream_cond.notify_all()

    def _capture_loop(self):
        try:
            self._capture_until_stopped()
        finally:
            if self._capture_stream is not None:
                self._capture_stream.stop()
                self._capture_stream = None

    def _capture_until_stopped(self):
        """网络与存储不占用 AI 线程；单线程拥有 stream，切换后丢弃旧请求。"""
        from microstructure import storage, tradeflow
        stream = active = None
        due = 0
        while not self._stop_event.is_set():
            try:
                with self.lock:
                    key = self.source, self.symbol, self.interval, self.orderflow_on, self.heat_ai_on
                    frame, price, heat = self.m15, self.price, self.heat
                source, symbol, interval, flow_on, heat_on = key
                if key != active:
                    if stream is not None:
                        stream.stop()
                        self._capture_stream = None
                    stream, active, due = None, key, 0
                if (source not in _ASSIST_SOURCES or not (flow_on or heat_on) or
                        frame is None or price is None or time.monotonic() < due):
                    self._stop_event.wait(1)
                    continue
                due = time.monotonic() + 30
                data = {}
                if flow_on:
                    if source == "weex":
                        # WEEX 无期权/多空比/实时深度流，只取当前持仓量（openInterest）。
                        try:
                            oi = WEEX.open_interest(symbol)
                            if oi:
                                data['flow'] = {"oi": oi["oi"], "oi_time_ms": oi["time_ms"],
                                                "available": True, "source": "weex"}
                        except Exception:
                            _LOG.exception('WEEX 持仓量不可用')
                    else:
                        if stream is None:
                            try:
                                from microstructure.stream import MarketStream
                                stream = MarketStream(symbol, spot=source == DEFAULT_SOURCE)
                                with self.lock:
                                    self._capture_stream = stream
                                    if self._stop_event.is_set():
                                        return
                                    stream.start()
                            except Exception:
                                stream = None
                                _LOG.exception('实时深度不可用，保留K线成交数据')
                        try:
                            data['options'] = OF.snapshot_data(symbol, interval)
                        except Exception:
                            _LOG.exception('衍生品数据不可用')
                        if self._stop_event.is_set():
                            return
                        try:
                            minutes, _ = _FEEDS[source].klines(symbol, '1m', 180)
                            data['flow'] = tradeflow.features(minutes, '1m')
                        except Exception:
                            _LOG.exception('分钟成交数据不可用')
                        if stream is not None:
                            data['book'] = stream.snapshot()
                if heat_on and heat is not None and heat.symbol == symbol:
                    try:
                        atr = float(frame['atr'].iloc[-1])
                        profile = heat.profile_data(price, atr)
                        profile['text'] = '\n'.join(filter(None, [heat.ai_text(price, atr), profile.get('text')]))
                        data['profile'] = profile
                    except Exception:
                        _LOG.exception('成交分布不可用')
                if data and not self._stop_event.is_set() and key == (self.source, self.symbol, self.interval, self.orderflow_on, self.heat_ai_on):
                    storage.save(source, symbol, interval, time.time_ns() // 1000000, data)
            except Exception:
                _LOG.exception('市场快照采集失败')
                self._stop_event.wait(5)

    def _market_context(self, frame):
        from microstructure import context, tradeflow
        if self.source not in _ASSIST_SOURCES or not (self.orderflow_on or self.heat_ai_on):
            return {}
        period = C.TF_SECONDS[self.interval]
        close = int(frame['time'].iloc[-1]) + period
        # 补跑积压K线绝不能带入现在的盘口。最新一根则按实际决策时刻取数。
        now = time.time_ns() // 1000000
        cutoff = now if close <= now / 1000 < close + period else close * 1000
        data = context.at_close(self.source, self.symbol, self.interval, cutoff, period,
                                flow=self.orderflow_on, heat=self.heat_ai_on)
        if self.orderflow_on and not data.get('flow', {}).get('available'):
            flow = tradeflow.features(frame, self.interval)
            if flow.get('available'):
                if not data:
                    data = dict(source=self.source, symbol=self.symbol, interval=self.interval,
                                available_ms=close * 1000, age_s=(cutoff - close * 1000) // 1000)
                data['flow'] = flow
        return data

    def stream_events(self):
        """SSE 生成器：先发快照，再按片段推增量。只比较长度，不排队，断线重连也不会乱。"""
        def ev(name, data):
            return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        with self.stream_cond:
            log = [dict(x) for x in self.stream_log[-6:]]
            cur = dict(self.stream_cur)
        yield ev("snapshot", {"log": log, "cur": cur})
        cid, r_len, c_len, done = cur["id"], len(cur["reasoning"]), len(cur["content"]), cur["done"]
        idle = 0
        while not self._stop_event.is_set():
            with self.stream_cond:
                self.stream_cond.wait(timeout=1.0)
                if self._stop_event.is_set():
                    return
                cur = dict(self.stream_cur)
            if cur["id"] != cid:
                yield ev("start", cur)
                cid, r_len, c_len, done = cur["id"], len(cur["reasoning"]), len(cur["content"]), cur["done"]
                idle = 0
                continue
            out = {}
            if len(cur["reasoning"]) > r_len:
                out["reasoning"] = cur["reasoning"][r_len:]; r_len = len(cur["reasoning"])
            if len(cur["content"]) > c_len:
                out["content"] = cur["content"][c_len:]; c_len = len(cur["content"])
            if out:
                out["id"] = cid
                yield ev("delta", out)
                idle = 0
            if cur["done"] and not done:
                done = True
                yield ev("end", {"id": cid})
            idle += 1
            if idle >= 15:
                idle = 0
                yield ": ping\n\n"

    # ---------------- 行情轮询 ----------------
    def _poll_market(self, h1_tick: int) -> int:
        m, fm = self._feed.klines(self.symbol, self.interval, 8)
        with self.lock:
            previous = self.m15
        last_t = int(previous["time"].iloc[-1])
        fresh = m[m["time"] > last_t]
        if len(fresh) and int(fresh["time"].iloc[0]) - last_t > self.tf_sec:
            m, fm = self._feed.klines(self.symbol, self.interval, 200)
            fresh = m[m["time"] > last_t]
        updated = previous
        if len(fresh):
            if self.source in ('binance', 'binance_spot') and any(
                    int(t) != last_t + i * self.tf_sec for i, t in enumerate(fresh.time, 1)):
                raise RuntimeError('行情存在缺口，保留当前模拟局并等待补齐')
            base = previous.drop(columns=['atr', 'ema20', 'close_time'], errors='ignore')
            updated = F.add_indicators(pd.concat([base, fresh], ignore_index=True), self.interval)
        refresh_high = len(fresh) > 0 or h1_tick <= 0
        if refresh_high:
            h, fh = self._feed.klines(self.symbol, self.high_interval, BOOT_H1)
            if h.empty:
                raise RuntimeError("大周期无已收盘 K 线")
            h = F.add_indicators(h, self.high_interval)
            h1_tick = 2 if self.source == "tradingview" else 20
        price = fm["close"] if fm else float(updated["close"].iloc[-1])
        # 指标和大周期成功后才一起提交主图游标与决策队列，失败留待下轮补抓。
        with self.lock:
            self.m15, self.forming, self.price = updated, fm, price
            if getattr(self, '_order_window', None) is not None and fm:
                self._observe_after_order(fm)
            if refresh_high:
                self.h1, self.forming_h1 = h, fh
            self.queue.extend(range(len(previous), len(updated)))
            self.error = ""
            self.connectivity_failed = False
        if len(fresh):
            self._check_labels()
        return h1_tick - 1

    def _poll_loop(self):
        h1_tick = 0
        while not self._stop_event.is_set():
            self._poll_wakeup.clear()
            try:
                self._apply_switch()
                if self.m15 is None:
                    self._bootstrap()
                    h1_tick = 2 if self.source == "tradingview" else 20
                    continue
                h1_tick = self._poll_market(h1_tick)
            except Exception as e:
                name = _SOURCE_NAMES[self.source]
                with self.lock:
                    self.error = f"{name}行情获取失败：{e}"
                    self.connectivity_failed = (
                        (self.source == "binance" and isinstance(e, F.FeedUnavailable))
                        or (self.source == "tradingview" and isinstance(e, TV.FeedUnavailable))
                    )
            delay = 15 if self.source == "tradingview" else (5 if self.m15 is None else POLL_SEC)
            self._poll_wakeup.wait(delay)

    # ---------------- AI 决策线程 ----------------
    def _worker_loop(self):
        while not self._stop_event.is_set():
            try:
                if not self._context_lock.acquire(timeout=.25):
                    continue
                try:
                    if self._stop_event.is_set():
                        return
                    self._activate_context()
                    with self._market_lock:
                        delay = self._worker_step()
                finally:
                    self._context_lock.release()
                if delay:
                    self._stop_event.wait(delay)
            except Exception as e:
                self._set_busy(False)
                if self._stop_event.is_set():
                    return
                self.error = f"AI 调用出错，20 秒后重试：{e}"
                traceback.print_exc()
                self._stop_event.wait(20)

    # ---------------- 交易所对账（K 线收盘前） ----------------
    def _reconcile_before_decision(self):
        """AI 决策前，若接了 WEEX 执行器，把交易所真实状态与本地内存仓位对齐。

        只在「执行器真正触达交易所」时运行；纸面成交模式直接返回，零开销。
        对账逻辑幂等且只读本地状态；拉交易所失败时跳过（绝不误清本地仓位）。
        发现「本地有仓、交易所已无仓」（外部止损/止盈/手动平仓）时：
          - 清理本地 position/pending，结束本局（防幽灵仓位、防重复反向开仓）
          - 记录成交日志 + QQ 通知状态变更
        """
        ex = getattr(self, "executor", None)
        if ex is None or not ex.touches_exchange:
            return
        runner = self.runner
        if runner is None or runner.done:
            return
        with self.lock:
            st = runner.state
            local: list[EXEC.PositionSnapshot] = []
            if st.position is not None:
                side = "long" if st.position.side == "buy" else "short"
                # qty 仅用于「本地是否持有该方向仓」判定（按 side 维度对账）
                local.append(EXEC.PositionSnapshot(
                    symbol=self.symbol, side=side, qty=1.0,
                    entry=float(st.position.entry)))
        try:
            res = ex.reconcile(local)
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("对账拉取交易所持仓失败，本次跳过（不清本地仓位）：%s", exc)
            return
        if not res.externally_closed:
            return
        for gone in res.externally_closed:
            _LOG.warning("对账：本地 %s/%s 在交易所已不存在（外部止损/手动平仓），清理本地状态",
                         self.symbol, gone.side)
            with self.lock:
                st = runner.state
                if st.position is not None and \
                        ("long" if st.position.side == "buy" else "short") == gone.side:
                    st.position = None
                    st.pending = None
                    st.risk = 0.0
                    runner.done = True
                    runner._finish(
                        f"外部平仓（交易所对账：{gone.side} 仓已不在交易所）")
                self._save_active()
            # QQ 通知状态变更（失败不影响对账已完成的本地清理）
            try:
                notifier = self._qq()
                if notifier is not None and notifier.enabled:
                    text = (f"【状态变更】{self.symbol} {self.interval} {gone.side} 仓"
                            f"在交易所已不存在（外部止损/手动平仓），本地已同步清理，本局结束。")
                    threading.Thread(target=lambda: notifier.send(text),
                                     name="qq-reconcile", daemon=True).start()
            except Exception as exc:  # noqa: BLE001
                _LOG.warning("对账 QQ 通知发送失败：%s", exc)

    # ---------------- 执行后端回调（仅 WEEX 实盘/沙盒模式挂载） ----------------
    def _exec_log(self, event: dict) -> None:
        """成交/挂单/平仓日志：追加到 data 目录的 trades.jsonl（只追加，不轮转）。"""
        try:
            import json as _json
            EXEC_LOG.parent.mkdir(parents=True, exist_ok=True)
            with EXEC_LOG.open("a", encoding="utf-8") as f:
                f.write(_json.dumps(event, ensure_ascii=False) + "\n")
        except Exception as exc:  # noqa: BLE001 - 日志失败不能影响交易主流程
            _LOG.warning("执行日志写入失败：%s", exc)

    def _exec_on_order(self, order, reason: str = "") -> None:
        """新挂单产生：经执行后端精度对齐后发单，并记录日志。

        sim.engine 的 Order 不含数量（回测按 R 计），实盘下单数量由
        「单笔名义额 / 入场价」换算，再由执行器的 round_qty 按品种步长对齐。
        """
        ex = getattr(self, "executor", None)
        if ex is None:
            return
        entry = float(getattr(order, "entry", 0.0) or 0.0)
        if entry <= 0:
            return
        notional = float(getattr(self, "_exec_notional_usdt", 20.0) or 20.0)
        raw_qty = notional / entry
        cid = f"evo-{getattr(self.runner, 'episode_id', 'x')}-{int(time.time() * 1000)}"
        side = "buy" if order.side == "buy" else "sell"
        res = ex.place_entry(
            side=side, qty=raw_qty, kind=str(getattr(order, "kind", "")),
            entry=entry, stop=float(order.sl),
            tp1=float(order.tp1), tp2=float(order.tp2), client_id=cid)
        self._exec_log({
            "ts": int(time.time()), "event": "entry", "ok": bool(res.ok),
            "symbol": self.symbol, "side": side, "raw_qty": raw_qty, "qty": res.qty,
            "notional_usdt": notional, "entry": order.entry, "sl": order.sl,
            "tp1": order.tp1, "tp2": order.tp2, "client_id": cid,
            "order_id": res.order_id, "reason": reason[:200],
            "err": "" if res.ok else res.reason,
        })
        # 开仓成功后立即挂保护止损（数量向上取整，价格已对齐）
        if res.ok and res.qty > 0:
            sres = ex.place_stop(position_side="long" if side == "buy" else "short",
                                 qty=res.qty, trigger=float(order.sl),
                                 client_id=f"{cid}-sl")
            self._exec_log({
                "ts": int(time.time()), "event": "stop", "ok": bool(sres.ok),
                "symbol": self.symbol, "qty": sres.qty, "trigger": sres.price,
                "client_id": f"{cid}-sl", "order_id": sres.order_id,
                "err": "" if sres.ok else sres.reason,
            })

    def _exec_on_exit(self, outcome: str, exit_px) -> None:
        """本局结束：若本地仍持有仓位，市价平仓（reduceOnly），并记录日志。

        平仓数量以「入场名义额/入场价」为基准向上取整，确保平干净。
        """
        ex = getattr(self, "executor", None)
        st = getattr(self.runner, "state", None)
        if ex is None or st is None or st.position is None:
            return
        pos = st.position
        entry = float(getattr(pos, "entry", 0.0) or 0.0)
        notional = float(getattr(self, "_exec_notional_usdt", 20.0) or 20.0)
        raw_qty = (notional / entry) if entry > 0 else 0.0
        side = "long" if pos.side == "buy" else "short"
        cid = f"evo-{getattr(self.runner, 'episode_id', 'x')}-close-{int(time.time() * 1000)}"
        res = ex.close_position(position_side=side, qty=raw_qty, client_id=cid)
        self._exec_log({
            "ts": int(time.time()), "event": "exit", "ok": bool(res.ok),
            "symbol": self.symbol, "side": side, "raw_qty": raw_qty, "qty": res.qty,
            "outcome": outcome, "exit_px": exit_px, "client_id": cid,
            "order_id": res.order_id, "err": "" if res.ok else res.reason,
        })

    def _worker_step(self):
        if self.m15 is None or self.switch_req:
            return 1
        # 每根 K 线收盘、AI 决策前：若接了 WEEX 执行器，先对账交易所真实状态，
        # 防止「幽灵仓位」（本地有仓、交易所已被止损/手动平掉）或重复反向开仓。
        self._reconcile_before_decision()
        if getattr(self, '_save_failed', False):
            with self.lock:
                self._save_active()
        if self.paused:
            self._decision_requested = False
            return 1
        if self.runner is None or self.runner.done:
            if self.runner is not None and self.runner.done:
                self._finalize(self.runner)
            self._new_episode()
            return 0
        with self.lock:
            if len(self.queue) > MAX_CATCHUP:
                self._offline_end = self.queue[-1]
            j = self.queue[0] if self.queue else None
            df = self.m15
        if j is None:
            if not self._decision_requested:
                return 0.5
            self._decision_requested = False
            self._decide_latest_close(df)
            return 0
        self._set_busy(True, self._task_name())
        previous_order = self.runner.state.pending
        with self.lock:
            execution_bar = self._observe_after_order(df.iloc[j]) if self._order_window else None
        passive = j <= getattr(self, '_offline_end', -1)
        self.runner.feed(df, j, execution_bar=execution_bar, passive=passive)
        with self.lock:
            self._order_window = None
            ep = self.runner.ep
            if ep and ep.steps and ep.steps[-1].get('bar_index') == j and 'decision' in ep.steps[-1]:
                self._last_action_time = int(df['time'].iloc[j])
            if self.queue and self.queue[0] == j:
                self.queue.popleft()
            self._save_active()
        self._set_busy(False)
        if not passive:
            self._notify_order(previous_order)
        return 0

    def _qq(self):
        """懒加载 QQ 通知器（一次构建，随实例复用，禁用态也缓存）。"""
        if self._qq_notifier is None:
            self._qq_notifier = build_qq_notifier()
        return self._qq_notifier

    def _notify_order(self, previous_order):
        if getattr(self, '_stop_event', None) and self._stop_event.is_set():
            return
        order = self.runner.state.pending
        if order is not None and order is not previous_order and order != previous_order:
            notifier = self._qq()
            if notifier is None or not notifier.enabled:
                return
            decision = self.runner.ep.steps[-1]["decision"]
            threading.Thread(target=_send_qq_order, name="qq-notify", daemon=True,
                             args=(notifier, self.symbol, self.interval, order,
                                   decision.get("reason") or "")).start()

    def _decide_latest_close(self, df):
        """仅绕过等区间，不绕过暂停、跳过或已处理的收盘线。"""
        j = len(df) - 1
        stamp = int(df['time'].iloc[j])
        if self.runner.phase != 'waiting' or stamp == self._last_action_time:
            return
        ctx = df.tail(C.CONTEXT_BARS).reset_index(drop=True)
        self._set_busy(True, '手动模拟决策')
        previous_order = self.runner.state.pending
        try:
            dec = self.ai.decide(ctx, self.runner.state, phase='manual')
            with self.lock:
                switching = self.switch_req and any(self.switch_req[k] != getattr(self, k)
                                                    for k in ('source', 'symbol', 'interval'))
                if self.paused or switching or self.queue or int(self.m15['time'].iloc[-1]) != stamp:
                    self.error = '行情或运行状态已变化，手动决策未执行'
                    return
                if not self.runner.commit_decision(df, j, dec, manual=True):
                    return
                self._last_action_time = stamp
                if self.runner.state.pending is not None:
                    # 当前未收盘线可能早在挂单前就触价，不能整根用于成交判断。
                    self._order_window = {'time': stamp + self.tf_sec, 'baseline': dict(self.forming or {}),
                                          'bar': None}
                self._save_active()
            self._notify_order(previous_order)
        finally:
            self._set_busy(False)

    def _observe_after_order(self, bar):
        """仅采纳挂单后轮询到的价格及突破原极值的新高低；无法确认的触价不算。"""
        window = self._order_window
        if window is None or int(bar['time']) != window['time']:
            return None
        base, seen = window['baseline'], window['bar']
        px = float(bar['close'])
        if seen is None:
            seen = window['bar'] = dict(time=window['time'], open=px, high=px, low=px)
        seen['close'] = px
        high = float(bar['high']) if bar['high'] > base.get('high', float('inf')) else px
        low = float(bar['low']) if bar['low'] < base.get('low', -float('inf')) else px
        seen['high'] = max(seen['high'], high, px)
        seen['low'] = min(seen['low'], low, px)
        return dict(seen)

    def _task_name(self) -> str:
        ph = self.runner.phase if self.runner else "planning"
        return {"skipping": "跳过计数", "waiting": "等价格碰区间",
                "engaged": "逐根决策", "planning": "开局判周期"}.get(ph, ph)

    def _set_busy(self, busy: bool, task: str = ""):
        with self.lock:
            self.ai_busy = busy
            self.ai_task = task if busy else ""

    def _next_id(self) -> str:
        prefix = 'live_' if self.instance_id == 'default' else f'live_{self.instance_id}_'
        nums = [int(p.stem[len(prefix):]) for p in LIVE_EP_DIR.glob(prefix + '*.json')
                if p.stem[len(prefix):].isdigit()]
        # m1 从旧版迁入的未完成局也可能仍使用旧编号，单路模式不能再次占用。
        if self.instance_id == 'default' and (LIVE_EP_DIR / '.active_m1.json.gz').exists():
            nums.append(max(nums, default=0) + 1)
        return f'{prefix}{max(nums, default=0) + 1:04d}'

    def _new_episode(self):
        with self.lock:
            df = self.m15
            if self._plan_retry_index is None:
                self._plan_retry_index = len(df) - 1
            last_idx = self._plan_retry_index
            self._prepare_ai(df, last_idx)
        self._begin_episode(df, last_idx)
        with self.lock:
            self.queue = collections.deque(j for j in self.queue if j > last_idx)
            self._plan_retry_index = None
            self._offline_end = -1
            self._save_active()

    def _begin_episode(self, df, last_idx: int):
        self._set_busy(True, "开局判周期")
        try:
            self.runner.begin(df, last_idx)
        except Exception:
            # 失败的局不能留给逐根处理；保留起点和队列，下次重新开局。
            with self.lock:
                self.runner = self.ai = None
            raise
        finally:
            self._set_busy(False)

    def _prepare_ai(self, df, last_idx: int):
        """建好 AIDecider + runner（开局 plan 之前）。调用方已持锁或在单线程里。"""
        self._order_window = None
        provider = CARDS.make_provider()
        def scoped_cards(cycle, around_time=None, market_context=None):
            # 关闭订单流或外部行情缺失时也要按本路过滤带市场标签的卡片。
            context = dict(market_context or {}, source=self.source, symbol=self.symbol, interval=self.interval)
            return provider(cycle, around_time, context)

        self.ai = AIDecider(card_provider=scoped_cards,
                            around_time=int(df["time"].iloc[last_idx]),
                            max_tokens_plan=None, max_tokens_decide=None)
        self.ai.stream_open = self._open_stream      # 一根K线决策开始时开一段
        self.ai.stream_factory = self._make_sink     # 每次调用模型写入当前段，重试并进来
        self.ai.stream_end = self._flush_stream
        self.ai.market_provider = self._market_context
        # 本地历史报价属于固定品种和周期，不能用于实时行情的同根先后判定。
        self.runner = EpisodeRunner(self.ai, self._next_id(), use_ticks=False)
        # 接入执行后端（仅当真正触达交易所时才挂回调；纸面模式保持 None）
        ex = getattr(self, "executor", None)
        if ex is not None and ex.touches_exchange:
            self.runner.on_order = self._exec_on_order
            self.runner.on_exit = self._exec_on_exit

    def _new_episode_at(self, df, last_idx: int):
        """从指定下标开局（历史回放用）：last_idx 是开局 plan 能看到的最后一根已收盘。
        与 _new_episode 唯一区别是起点可指定，其余（AI/卡/流式/落盘）完全一致。"""
        with self.lock:
            self._prepare_ai(df, last_idx)
        self._begin_episode(df, last_idx)

    def _abandon(self, why: str):
        r = self.runner
        if r is not None and r.ep is not None:
            if not r.done:
                r._finish(why)
            self._save_active()
            self._finalize(r)
        elif r is not None:
            self.runner = None
            self._save_active()
        self.runner = None
        self._plan_retry_index = None
        self.queue.clear()

    # ---------------- 设置存盘 ----------------
    def _restore_settings(self):
        s = load_settings(self.settings_path)
        if not s:
            return
        self.orderflow_on = bool(s.get("orderflow", self.orderflow_on))
        self.heat_ai_on = bool(s.get("heat_ai", self.heat_ai_on))
        # 通知配置已迁移到 QQ 机器人（读控制台 config.yaml），看盘页不再存盘 webhook。
        try:
            if "atr_mult" in s:
                C.ATR_MULT = max(0.1, min(3.0, float(s["atr_mult"])))
            if "min_tp1_atr" in s:
                C.MIN_TP1_ATR = max(0.0, min(10.0, float(s["min_tp1_atr"])))
            if "cards_per_side" in s:
                C.CARDS_PER_SIDE = max(1, min(60, int(s["cards_per_side"])))
        except (TypeError, ValueError):
            pass

    def _save_settings(self) -> bool:
        if not self.settings_path:
            return True
        data = {"symbol": self.symbol, "interval": self.interval, "source": self.source,
                "orderflow": self.orderflow_on, "heat_ai": self.heat_ai_on,
                "atr_mult": C.ATR_MULT, "min_tp1_atr": C.MIN_TP1_ATR,
                "cards_per_side": C.CARDS_PER_SIDE}
        try:
            tmp = self.settings_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.settings_path)
            return True
        except OSError as e:
            self.error = f"设置没能存盘：{e}"
            return False

    # ---------------- 切换品种 / 周期 ----------------
    def get_config(self) -> dict:
        with self.lock:
            market = self.switch_req or {"source": self.source, "symbol": self.symbol, "interval": self.interval}
        source, interval = market["source"], market["interval"]
        return {
            "source": source, "symbol": market["symbol"], "interval": interval,
            "high_interval": C.TF_PAIR[interval],
            "presets": _presets(source), "intervals": list(C.TF_PAIR.keys()),
            "sources": SOURCES,
            "atr_mult": C.ATR_MULT, "min_tp1_atr": C.MIN_TP1_ATR,
            "cards_per_side": C.CARDS_PER_SIDE, "min_tp1_retry": C.MAX_TP1_RETRY,
            "orderflow": self.orderflow_on,
            "heat_ai": self.heat_ai_on,
            "qq": _qq_status(self._qq()),
            "model": LLM.model_config(),
        }

    def test_qq(self) -> dict:
        notifier = self._qq()
        if notifier is None or not notifier.enabled:
            reason = notifier.reason if notifier else "QQ 通知模块不可用"
            return {"ok": False, "error": f"QQ 机器人未启用：{reason}",
                    "status": notifier.status if notifier else {}}
        return _send_qq_text(notifier, "【通知测试】EvoTrader 看盘页测试消息。此消息不是交易信号。")

    def set_config(self, body: dict) -> dict:
        changed = []
        try:
            if "atr_mult" in body:
                C.ATR_MULT = max(0.1, min(3.0, float(body["atr_mult"]))); changed.append("区间ATR")
            if "min_tp1_atr" in body:
                C.MIN_TP1_ATR = max(0.0, min(10.0, float(body["min_tp1_atr"]))); changed.append("TP1最小ATR")
            if "cards_per_side" in body:
                C.CARDS_PER_SIDE = max(1, min(60, int(body["cards_per_side"]))); changed.append("发卡数")
            if "orderflow" in body:
                self.orderflow_on = bool(body["orderflow"]); changed.append("订单流辅助")
            if "heat_ai" in body:
                self.heat_ai_on = bool(body["heat_ai"]); changed.append("热力图/成交量辅助")
        except (TypeError, ValueError) as e:
            return {"ok": False, "error": f"参数错误：{e}"}
        # 模型 base/model/key（key 留空=不改）
        m = body.get("model")
        if isinstance(m, dict) and ("base" in m or "model" in m or "key" in m):
            LLM.set_overrides(base=m.get("base"), model=m.get("model"), key=m.get("key"))
            changed.append("模型")
        # 在线模型兜底：本地慢/失败时自动切换（base/model 留空=关闭兜底）
        fb = body.get("fallback")
        if isinstance(fb, dict) and any(
                k in fb for k in ("base", "model", "key", "slow_sec", "enabled")):
            if fb.get("enabled") is False:
                LLM.set_fallback(base="", model="")
                changed.append("在线兜底（已关闭）")
            else:
                LLM.set_fallback(base=fb.get("base"), model=fb.get("model"),
                                 key=fb.get("key"), slow_sec=fb.get("slow_sec"))
                changed.append("在线兜底")
        # 统一配置源：在 /watch「保存模型」时，把主 API + 兜底 API 同时
        # 持久化到 evolve_config.json 并热更新共享引擎（重启后不回退）。
        if any(x in changed for x in ("模型", "在线兜底", "在线兜底（已关闭）")):
            try:
                from evolve import llm_sync
                synced = llm_sync.sync_and_hot_apply()
                if synced.get("ok"):
                    changed.append("进化引擎 LLM 配置（已同步）")
                else:
                    _LOG.warning("同步 LLM 配置到 evolve 未成功：%s", synced)
            except Exception as exc:  # noqa: BLE001 - 同步失败不该阻断设置页保存
                _LOG.warning("同步 LLM 配置到 evolve 失败：%s", exc)
        # 品种/周期切换走 request_switch（会作废当前局重开）
        if any(k in body for k in ("symbol", "interval", "source")):
            analyze_now = body.get("analyze_now") is True
            r = self.request_switch(body.get("symbol"), body.get("interval"), body.get("source"),
                                    analyze_now=analyze_now)
            if not r.get("ok"):
                return r
            changed.append("行情设置（已请求模拟决策，暂停、跳过或本根已处理时不重复执行）" if analyze_now else "行情设置")
        if changed and not self._save_settings():
            return {"ok": False, "error": "设置未能存盘"}
        return {"ok": True, "changed": changed, "config": self.get_config()}

    def request_switch(self, symbol: str | None, interval: str | None, source: str | None = None,
                       *, analyze_now: bool = False) -> dict:
        with self.lock:
            current = self.switch_req or {"source": self.source, "symbol": self.symbol, "interval": self.interval}
        target = current["source"] if source is None else source
        if not isinstance(target, str) or target not in _FEEDS:
            return {"ok": False, "error": "不支持的数据源"}
        iv = current["interval"] if interval is None else interval
        if not isinstance(iv, str) or iv not in C.TF_PAIR:
            return {"ok": False, "error": "不支持的周期"}
        if symbol is None:
            symbol = current["symbol"] if target == current["source"] else (
                MT5.PRESETS[0] if target == 'mt5' else _presets(target)[0])
        if not isinstance(symbol, str):
            return {"ok": False, "error": "无效的品种"}
        sym = _normalize_symbol(symbol, target)
        if sym is None:
            error = "请填写交易所:品种，例如 OANDA:XAUUSD" if target == "tradingview" else "无效的品种"
            return {"ok": False, "error": error}
        if target == 'mt5':
            try:
                sym = MT5.cached_symbol(sym)
            except ValueError as exc:
                return {'ok': False, 'error': str(exc)}
        # MT5 与 TradingView 在行情线程连接；离线时仍能保存并切回。
        if target in _BINANCE_SOURCES and sym not in _presets(target) and (target, sym) != (self.source, self.symbol):
            try:
                _FEEDS[target].price(sym)
            except F.FeedUnavailable:
                if target != "binance":
                    return {"ok": False, "error": f"{_SOURCE_NAMES[target]}行情暂时不可用"}
                # 合约网络不通仍允许切换，交给行情线程报告连通性故障。
            except Exception:
                return {"ok": False, "error": f"{_SOURCE_NAMES[target]}行情不可用或未找到品种：{sym}"}
        with self.lock:
            self.switch_req = {"source": target, "symbol": sym, "interval": iv, "analyze_now": analyze_now}
            self._poll_wakeup.set()
        return {"ok": True, "pending": True}

    def _apply_switch(self):
        if self.switch_req is None or not self._context_lock.acquire(blocking=False):
            return
        if not self._market_lock.acquire(blocking=False):
            self._context_lock.release()
            return
        try:
            self._activate_context()
            with self.lock:
                req = self.switch_req
                self.switch_req = None
                if not req:
                    return
                if (req["source"], req["symbol"], req["interval"]) == (self.source, self.symbol, self.interval):
                    self._decision_requested |= req["analyze_now"]
                    return
                self._decision_requested = req["analyze_now"]
                self._last_action_time = None
                self._order_window = None
                self._abandon(f"切换到 {req['source']} {req['symbol']} {req['interval']}")
                old_heat = self.heat
                self.source, self.symbol, self.interval = req["source"], req["symbol"], req["interval"]
                self._activate_context()
                self.tf_sec = C.TF_SECONDS[self.interval]
                self.m15 = self.h1 = self.forming = self.forming_h1 = self.price = None
                self.ai = None
                self.stream_log = []
                self.error = "正在连接新行情…"
                self.connectivity_failed = False
                self.stream_seq += 1
                self.stream_cur = {"id": self.stream_seq, "reasoning": "", "content": "", "t": 0,
                                   "phase": "", "done": True}
                self.stream_cond.notify_all()
                self._save_settings()
            if old_heat is not None and old_heat.symbol:
                old_heat.set_symbol("", 0)  # 暂停旧市场的订单簿和成交量采集
        finally:
            self._market_lock.release()
            self._context_lock.release()

    # ---------------- 一局结束 ----------------
    def _finalize(self, r: EpisodeRunner):
        ep = r.ep
        if ep is None:
            return
        with self.lock:
            df = self.m15
        d = dataclasses.asdict(ep)
        d["symbol"] = self.symbol
        d["meta"] = {"model": "ai", "calls": self.ai.usage["calls"] if self.ai else 0,
                     "prompt_tokens": self.ai.usage["prompt"] if self.ai else 0,
                     "source": f"{self.source}_live", "symbol": self.symbol, "interval": self.interval}
        try:
            d["meta"]["chart"] = _chart_data(df, ep)
        except Exception:
            pass
        path = LIVE_EP_DIR / f"{ep.episode_id}.json"
        checkpoint.write(path, d)
        if ep.result_R is not None or any((s.get('extra') or {}).get('counterfactual') for s in ep.steps):
            try:
                new_cards = CARDS.extract_cards_from_episode(d, df)
                for c in new_cards:
                    c["symbol"] = self.symbol
                    c['source'], c['interval'] = self.source, self.interval
                # 实盘卡和回测卡写进同一个卡库 knowledge/cards/（不再分 cards_live）
                CARDS.save_cards(new_cards)
            except Exception as exc:
                raise RuntimeError(f'经验卡写入失败，保留原局重试：{exc}') from exc
        with self.lock:
            if ep.result_R is not None and ep.episode_id not in self.pending_labels:
                self.pending_labels.append(ep.episode_id)
                self._save_pending()
            self.history = [h for h in self.history if h['episode_id'] != ep.episode_id]
            self.history.append(self._summary(d))
            self.history = self.history[-30:]
            self.runner = None
            self._save_active()

    def _check_labels(self):
        """局结束就算三重障碍标签。compute_labels 已改为用"已有的 K 线"算，
        不再死等满 MAX_BARS 根未来数据（实盘里那要等很久，重启还会丢）。
        算出即定、从 pending 移除；成交但数据实在不足(seg 为空)的极少数才保留重试。"""
        with self.lock:
            df = self.m15
            pending = list(self.pending_labels)
        if df is None:
            return
        keep = []
        for eid in pending:
            p = LIVE_EP_DIR / f"{eid}.json"
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                meta = d.get("meta", {})
                if (meta.get("source"), d.get("symbol"), meta.get("interval", "15m")) != (
                        f"{self.source}_live", self.symbol, self.interval):
                    keep.append(eid)
                    continue
                lab = LAB.compute_labels(d, df)
                if lab:
                    d["labels"] = lab
                    checkpoint.write(p, d)
                else:
                    keep.append(eid)      # 成交步之后还没有一根可用 K 线，下个 tick 再试
            except Exception:
                keep.append(eid)
        with self.lock:
            self.pending_labels = keep + [eid for eid in self.pending_labels if eid not in pending]
            self._save_pending()

    def _pending_file(self) -> Path:
        suffix = '' if self.instance_id == 'default' else '_' + self.instance_id
        return LIVE_EP_DIR / f'.pending_labels{suffix}.json'

    def _save_pending(self):
        """待补标签的局 ID 落盘，重启能恢复（否则重启后这些局永远补不上标签）。"""
        try:
            checkpoint.write(self._pending_file(), self.pending_labels)
        except OSError:
            pass

    def _load_pending(self):
        try:
            data = json.loads(self._pending_file().read_text(encoding="utf-8"))
            if isinstance(data, list):
                self.pending_labels = [str(x) for x in data]
        except (OSError, ValueError):
            pass

    def _load_history(self):
        prefix = 'live_' if self.instance_id == 'default' else f'live_{self.instance_id}_'
        files = [p for p in LIVE_EP_DIR.glob(prefix + '*.json') if p.stem[len(prefix):].isdigit()]
        if self.instance_id == 'm1':
            files.extend(p for p in LIVE_EP_DIR.glob('live_*.json') if p.stem[5:].isdigit())
        files = sorted(files, key=lambda p: p.stat().st_mtime_ns)[-20:]
        for p in files:
            try:
                self.history.append(self._summary(json.loads(p.read_text(encoding="utf-8"))))
            except Exception:
                pass

    @staticmethod
    def _summary(d: dict) -> dict:
        meta = d.get("meta", {})
        return {"episode_id": d["episode_id"], "cycle": d.get("cycle"),
                "market": (meta.get("source"), d.get("symbol"), meta.get("interval", "15m")),
                "outcome": d.get("outcome"), "R": d.get("result_R"),
                "upper": d.get("upper"), "lower": d.get("lower"),
                "steps": [_compact(s, d["episode_id"]) for s in d.get("steps", [])]}

    # ---------------- 给页面的数据 ----------------
    def toggle_pause(self) -> bool:
        self.paused = not self.paused
        return self.paused

    def state(self) -> dict:
        with self.lock:
            if self.m15 is None:
                return {"booting": True, "source": self.source, "symbol": self.symbol,
                        "interval": self.interval, "error": self.error,
                        "connectivity_failed": self.connectivity_failed}
            r = self.runner
            plan = r.plan if r else None
            st = r.state if r else None
            steps = [_compact(s, r.episode_id) for s in (r.ep.steps if r and r.ep else [])]
            if r and not r.ep and r.skip_events:
                steps = [_compact(s, r.episode_id) for s in r.skip_events]
            market = (f"{self.source}_live", self.symbol, self.interval)
            history = [h for h in self.history if h.get("market") == market]
            last_dec = next((s for s in reversed(steps) if s["kind"] == "decision" and not s.get('offline')), None)
            if last_dec is None and r is None:
                for h in reversed(history):
                    last_dec = next((s for s in reversed(h["steps"]) if s["kind"] == "decision"), None)
                    if last_dec:
                        break
            now = time.time()
            countdown = int(self.forming["time"] + self.tf_sec - now) if self.forming else None
            pos_v, pend_v, tent = self._view_pos_pend(st)
            ub, lb = (r.upper_band, r.lower_band) if r else (None, None)
            if plan is not None and ub is None and r.skip_left == 0 and self.m15 is not None:
                half = C.ATR_MULT * float(self.m15["atr"].iloc[-1])   # 区间还没激活：用最新 ATR 预览
                ub = (plan.upper - half, plan.upper + half)
                lb = (plan.lower - half, plan.lower + half)
            stream = self._capture_stream
            timeouts = []
            if (self.orderflow_on and self.source in _BINANCE_SOURCES and stream is not None
                    and stream.symbol == self.symbol and stream.spot == (self.source == DEFAULT_SOURCE)):
                timeouts = stream.timed_out_streams()
            return {
                "stream_timeouts": timeouts,
                "symbol": self.symbol, "interval": self.interval, "high_interval": self.high_interval,
                "source": self.source, "presets": _presets(self.source), "intervals": list(C.TF_PAIR.keys()),
                "price": self.price, "atr_mult": C.ATR_MULT,
                "atr": (float(self.m15["atr"].iloc[-1])
                        if self.m15 is not None and len(self.m15)
                        and pd.notna(self.m15["atr"].iloc[-1]) else None),
                "min_tp1_atr": C.MIN_TP1_ATR,
                "countdown": max(0, countdown) if countdown is not None else None,
                "tf_sec": self.tf_sec,
                "error": '模拟局存档未成功，暂停推进并重试，请检查磁盘。' if self._save_failed else self.error,
                "connectivity_failed": self.connectivity_failed,
                "ai": {"paused": self.paused, "busy": self.ai_busy, "task": self.ai_task,
                       "phase": r.phase if r else "planning",
                       "skip_left": r.skip_left if r else 0,
                        "queue": len(self.queue),
                        "recovering": sum(j <= self._offline_end for j in self.queue)},
                "episode": {"id": r.episode_id if r else None,
                            "restored": bool(r and r.episode_id == self._restored_id),
                            "start_t": r.ep.real_time_start if r and r.ep else None},
                "plan": None if plan is None else {
                    "cycle": plan.cycle, "upper": plan.upper, "lower": plan.lower,
                    "reason": plan.reason, "skip": plan.skip,
                    "upper_band": list(ub) if ub else None,
                    "lower_band": list(lb) if lb else None},
                "position": pos_v,
                "pending": pend_v,
                "tentative_fill": tent,
                "last_decision": last_dec,
                "timeline": steps,
                "history": history[-8:],
            }

    def _view_pos_pend(self, st):
        """给页面的持仓/挂单视图。挂单被正在走的这根 K 线碰到时，页面立刻显示"已成交"
        (tentative=True)。只改显示，不动引擎状态：真正的成交、出场、AI 决策仍按收盘 K 线，
        所以结果和回测一致。AI 还在想或有积压时不提前显示（那一步 AI 可能撤单）。"""
        if st is None:
            return None, None, False
        if st.position:
            return _pos(st.position, self.price, st.risk), None, False
        if st.pending is None:
            return None, None, False
        if self.forming and not self.queue and not self.ai_busy:
            from sim.engine import _fill_pending, Position
            o = st.pending
            bar = self.forming
            if self._order_window and self._order_window['time'] == int(bar['time']):
                bar = self._order_window['bar']
            if bar is not None and _fill_pending(o, bar):
                p = Position(o.side, o.entry, o.sl, o.tp1, o.tp2)
                return _pos(p, self.price, abs(o.entry - o.sl)), None, True
        return None, dataclasses.asdict(st.pending), False

    def bars(self) -> dict:
        with self.lock:
            if self.m15 is None:
                return {"booting": True}
            m = self.m15.tail(400)
            h = self.h1.tail(200)
            pack = lambda df: [{"time": int(t), "open": o, "high": hi, "low": lo, "close": c,
                                "ema20": None if pd.isna(e) else round(float(e), 3),
                                "vol": 0.0 if pd.isna(v) else float(v)}
                               for t, o, hi, lo, c, e, v in zip(df["time"], df["open"], df["high"],
                                                                df["low"], df["close"], df["ema20"],
                                                                df["tick_volume"])]
            return {"market": [self.source, self.symbol, self.interval], "m15": pack(m), "h1": pack(h),
                    "forming": self.forming, "forming_h1": self.forming_h1}

    def heat_payload(self, since: int = 0) -> dict:
        """页面画挂单热力图和成交量分布用。只给图上能看到的那段时间。"""
        with self.lock:
            if self.heat is None:
                return {"available": False}
            m = self.m15
            if m is None:
                return {"booting": True}
            first = int(m["time"].iloc[-min(400, len(m))])
            tf, price = self.tf_sec, self.price
            data = self.heat.payload(tf, max(int(since or 0), first), price)
            data["key"] = f"{self.source}:{data['key']}"
            return data

    def trace(self) -> dict:
        with self.lock:
            t = self.ai.last_trace if self.ai else None
        return t or {}


def _pos(p, price, risk) -> dict:
    d = dataclasses.asdict(p)
    if price is not None and risk:
        d["float_R"] = round(((price - p.entry) if p.side == "buy" else (p.entry - price)) / risk, 3)
    d["risk"] = risk
    return d


def _compact(s: dict, eid: str) -> dict:
    """把一步压成页面用的小结构（不带 trace 全文）。"""
    if "event" in s:
        return {"kind": "event", "event": s["event"], "t": s.get("t"), "ep": eid,
                "upper": s.get("upper"), "lower": s.get("lower"), "cycle": s.get("cycle"),
                "n": s.get("n"), "reason": s.get("reason", "")}
    d = s.get("decision", {})
    ex = s.get("extra", {}) or {}
    return {"kind": "decision", "action": d.get("action"), "side": d.get("side"),
            "manual": ex.get('manual', False), "applied": ex.get('applied'), "offline": ex.get('offline', False),
            "entry": d.get("entry"), "sl": d.get("sl"), "tp1": d.get("tp1"), "tp2": d.get("tp2"),
            "cycle": d.get("cycle"), "reason": d.get("reason", ""), "t": s.get("t"), "ep": eid,
            "filled_at": ex.get("filled_at"), "exit": ex.get("exit"), "outcome": ex.get("outcome")}
