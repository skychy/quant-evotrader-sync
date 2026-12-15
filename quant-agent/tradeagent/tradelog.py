# -*- coding: utf-8 -*-
"""交易流水账本：每笔开仓/平仓落一行，明确写出「赚了多少 / 亏了多少」。

为什么单独一个模块
------------------
平仓盈亏这件事原来散在三个地方：`engine._archive_closed_position` 算了个裸
`pnl` 塞进 `state.json`，`alert()` 打了句「仓位已平」不带钱，而 stdout 日志
重启就丢。用户在控制台上完全看不到「这单到底赚了还是亏了」。

这里把它收成唯一实现，同时写两份文件：

  data/trades.log    人看的。一行一笔，`grep 亏损` 就能捞出所有亏损单。
  data/trades.jsonl  机器看的。一行一个 JSON，`jq` 直接算汇总。

两份都**只追加不改写**（append-only）。理由：交易流水属于事后审计材料，
中途改写一次就等于事后篡改，和「回测结果可复现」是一个性质的要求。

口径（重要）
------------
1. `pnl` 是毛利 = (出场价 - 开仓价) × 数量 × 方向。
2. `fee` 是按 taker 双边估算的手续费，**不是真实成交回报**：
   reconcile 只能看到「仓位没了」，拿不到 fill 明细。默认 5bps（WEEX 合约
   taker 水平），可通过 config.exchange.taker_fee_bps 改。
3. `pnl_net` = pnl - fee，这才是回答用户问题「我赚了多少」的那个数字。
4. 出场价是 `rec["mark"]`（最后一次看到的标记价），不是成交价 ——
   所以整条记录带 `is_estimate: True`。止损单被打穿时 mark 会贴着 stop，
   误差通常在 1 个 tick 量级；但绝不把它当精确成交价做归因分析。
5. `r_multiple` 相对本笔计划风险（1R = qty × |entry - stop|）。
   R 是唯一能跨品种跨仓位比较的单位，钱数不行。

一条记录的字段顺序刻意保持稳定，方便 `cut -d'|'` 这类老办法也能解析。
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import threading
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

TZ_CN = dt.timezone(dt.timedelta(hours=8))

# WEEX 合约 taker 费率，单位 bps（万分之一）。双边各收一次。
DEFAULT_FEE_BPS = 5.0

# 原因码 → 中文。写给人看的日志里不能出现 stop/manual 这种内部枚举。
REASON_LABELS = {
    "stop": "止损",
    "manual": "手动/指令",
    "end": "回测到期",
    "unknown": "未识别",
    "close_all": "全平",
    "close_slot": "槽位平仓",
    "tp": "策略止盈",
    "tp_partial": "策略止盈减仓",
}

SOURCE_LABELS = {
    "reconcile": "对账发现",
    "close_slot": "远程平槽",
    "close_all": "远程全平",
    "backtest": "回测",
}


def reason_label(code: str) -> str:
    return REASON_LABELS.get(str(code or ""), str(code or "未识别"))


def source_label(code: str) -> str:
    return SOURCE_LABELS.get(str(code or ""), str(code or "—"))


def close_label(reason: str, source: str) -> str:
    """平仓原因 → 用户可读标签，区分「策略自动平仓/止损」和「远程平仓」。

    用户规则：策略自动平仓或止损 → 标「策略自动平仓」/「策略止损」；
    手动（网页）或 QQ 远程指令平仓 → 统一归「远程平仓」。

    判定规则（source 优先级更高，因为它是平仓入口，最可靠）：
      - source == close_slot / close_all  → 远程平仓（用户手动/QQ 指令）
      - source == reconcile 且 reason == stop → 策略止损（交易所止损单触发）
      - source == reconcile 且 reason == manual → 策略自动平仓（止盈/信号平仓）
      - 其余 → 回退 reason_label
    """
    src = str(source or "")
    rs = str(reason or "unknown")
    if src in ("close_slot", "close_all"):
        return "远程平仓"
    if src == "reconcile":
        if rs == "stop":
            return "策略止损"
        if rs == "manual":
            return "策略自动平仓"
        if rs == "unknown":
            return "策略平仓（对账发现）"
    return reason_label(rs)


# ---------------------------------------------------------------- 格式化小工具
def fmt_usdt(v: float, *, sign: bool = False) -> str:
    """USDT 金额。sign=True 时强制带正负号（用于盈亏）。"""
    if v is None:
        return "—"
    return f"{v:+,.2f}" if sign else f"{v:,.2f}"


def fmt_dur(sec: float | None) -> str:
    """持仓时长。1 小时内给分钟，超过给 小时+分钟，超过一天再带天数。"""
    if not sec or sec <= 0:
        return "—"
    sec = int(sec)
    d, rem = divmod(sec, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return f"{d}天{h}小时"
    if h:
        return f"{h}小时{m}分"
    return f"{max(1, m)}分"


def fmt_ts(epoch: float | int | None) -> str:
    if not epoch:
        return "—"
    return dt.datetime.fromtimestamp(int(epoch), TZ_CN).strftime("%Y-%m-%d %H:%M:%S")


def _f(rec: dict, key: str, default: float = 0.0) -> float:
    """安全取浮点。账本是持久化数据，可能是旧版本写的、也可能是手工改的。"""
    try:
        v = rec.get(key)
        return float(v) if v is not None else default
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------- 记录构建
def build_open(rec: dict, *, slot: str, leverage: int = 0, fee_bps: float = DEFAULT_FEE_BPS) -> dict:
    """开仓记录。

    开仓也要记的理由：只看平仓记录会得到一堆没有分母的盈亏 ——
    「亏了 166 U」到底是冒 150 U 风险换来的，还是冒 1500 U 换来的？
    没有开仓那条，R 倍数算不出来，也无法回答「这笔值不值得做」。
    """
    entry = _f(rec, "entry")
    qty = abs(_f(rec, "qty"))
    stop = _f(rec, "stop")
    risk = _f(rec, "risk") or (qty * abs(entry - stop) if entry > 0 else 0.0)
    notional = entry * qty
    lev = int(leverage or rec.get("leverage") or 0) or 0
    margin = notional / lev if lev > 0 else 0.0
    return {
        "kind": "open",
        "slot": str(slot),
        "symbol": str(rec.get("symbol") or ""),
        "side": str(rec.get("side") or rec.get("position_side") or ""),
        "qty": round(qty, 8),
        "entry": entry,
        "stop": stop,
        "risk": round(risk, 6),
        "notional": round(notional, 4),
        "leverage": lev,
        "margin": round(margin, 4),
        "fee_est": round(notional * fee_bps / 10000.0, 6),
        "strategy": str(rec.get("strategy") or ""),
        "client_id": str(rec.get("client_id") or ""),
        "opened_at": int(rec.get("opened_at") or 0) or int(dt.datetime.now(TZ_CN).timestamp()),
        "logged_at": int(dt.datetime.now(TZ_CN).timestamp()),
    }


def build_close(
    rec: dict,
    *,
    slot: str,
    source: str = "reconcile",
    fee_bps: float = DEFAULT_FEE_BPS,
) -> dict | None:
    """平仓记录。数据不全（qty/entry 非法）时返回 None，绝不写垃圾行。

    rec["fill_actual"] 存在时（engine 从交易所 userTrades/income 拉到的
    实际成交），毛利/手续费/资金费一律用实际值，is_estimate=False；
    拿不到才按 fee_bps 估算并显式标注 is_estimate=True。
    """
    entry = _f(rec, "entry")
    exit_px = _f(rec, "mark") or entry
    qty = abs(_f(rec, "qty")) or abs(_f(rec, "closed_qty"))
    side = str(rec.get("position_side") or rec.get("side") or "")
    fill = rec.get("fill_actual") if isinstance(rec.get("fill_actual"), dict) else None
    if fill:
        try:
            qty = abs(float(fill.get("qty") or qty))
            entry = float(fill.get("entry") or entry)
            exit_px = float(fill.get("exit") or exit_px)
        except (TypeError, ValueError):
            fill = None
    if qty <= 0 or entry <= 0 or side not in ("long", "short"):
        return None

    sign = 1.0 if side == "long" else -1.0
    if fill:
        # 交易所口径：Σ realizedPnl − Σ commission + Σ funding
        gross = _f(fill, "realized")
        fee = _f(fill, "commission")
        funding = _f(fill, "funding")
        is_estimate = False
        fill_source = "exchange"
        fill_count = int(fill.get("fills") or 0)
    else:
        gross = (exit_px - entry) * qty * sign
        # 手续费 = 开仓名义 + 平仓名义，各收一次 taker
        fee = (entry * qty + exit_px * qty) * fee_bps / 10000.0
        funding = 0.0
        is_estimate = True
        fill_source = "estimate"
        fill_count = 0
    net = gross - fee + funding

    stop = _f(rec, "stop")
    risk = _f(rec, "risk") or (qty * abs(entry - stop) if stop > 0 else 0.0)
    r_mult = net / risk if risk > 0 else 0.0

    lev = int(rec.get("leverage") or 0) or 0
    margin = entry * qty / lev if lev > 0 else 0.0
    pct = net / margin if margin > 0 else 0.0

    # 推断平仓原因：止盈清仓时 rec 已写 close_reason，直接用；否则只能看
    # 最后已知价与止损价的关系（exit 贴着 stop = 止损被打掉）。
    close_reason = str(rec.get("close_reason") or "")
    if close_reason in ("tp", "tp_r", "tp_partial"):
        # 止盈/动态止盈：不再覆盖成 manual，保留 tp/tp_partial，
        # close_label() 依据 source=take_profit* 输出「策略止盈/减仓」。
        reason = close_reason if close_reason != "tp_r" else "tp"
    elif close_reason in ("stop", "manual"):
        reason = close_reason
    else:
        reason = "unknown"
        if stop > 0:
            if side == "long":
                reason = "stop" if exit_px <= stop * 1.005 else "manual"
            else:
                reason = "stop" if exit_px >= stop * 0.995 else "manual"

    opened_at = int(rec.get("opened_at") or 0)
    closed_at = int(dt.datetime.now(TZ_CN).timestamp())

    return {
        "kind": "close",
        "slot": str(slot),
        "symbol": str(rec.get("symbol") or ""),
        "side": side,
        "qty": round(qty, 8),
        "entry": entry,
        "exit": exit_px,
        "stop": stop or None,
        "leverage": lev,
        "margin": round(margin, 4),
        # 三个口径都留着：毛利解释价格，手续费解释成本，净额回答用户的问题
        "pnl": round(gross, 6),
        "fee": round(fee, 6),
        # 资金费有正有负：actual_net = pnl − fee + funding
        "funding": round(funding, 6),
        "pnl_net": round(net, 6),
        "pnl_pct": round(pct, 6),
        "risk": round(risk, 6),
        "r_multiple": round(r_mult, 6),
        "reason": reason,
        # 细分出场类型（tp/tp_r/stop/manual），reason 保持旧枚举兼容
        "exit_kind": close_reason or None,
        "source": str(source),
        "strategy": str(rec.get("strategy") or ""),
        "opened_at": opened_at,
        "closed_at": closed_at,
        "hold_sec": (closed_at - opened_at) if opened_at > 0 else 0,
        # exchange = 交易所成交明细（实际值）；estimate = 估算值
        "is_estimate": is_estimate,
        "fill_source": fill_source,
        "fill_count": fill_count,
    }


# ---------------------------------------------------------------- 单行文本
def one_line_open(a: dict) -> str:
    """开仓单行。风控金额必须出现 —— 它是这笔交易的天花板。"""
    risk = a["risk"]
    body = (
        f"[{a['slot']}] {a['symbol']} {a['side'].upper()} 开仓 · "
        f"qty={a['qty']:g} · 开 {a['entry']:.2f} · 止损 {a['stop']:.2f}"
    )
    if risk > 0:
        body += f" · 最大亏损 {fmt_usdt(risk)} USDT（1R）"
    if a["leverage"]:
        body += f" · {a['leverage']}x"
    return body


def one_line_close(a: dict) -> str:
    """平仓单行。**「盈利 X USDT」/「亏损 X USDT」必须是一眼能看到的词**。

    这是用户唯一真正关心的信息，所以放在行首第二段，不带符号混用：
    亏损时写「亏损 166.20 USDT」而不是「亏损 -166.20 USDT」（双重否定）。
    """
    net = a["pnl_net"]
    word = "盈利" if net >= 0 else "亏损"
    body = (
        f"[{a['slot']}] {a['symbol']} {a['side'].upper()} 平仓 · "
        f"{word} {fmt_usdt(abs(net))} USDT · {a['r_multiple']:+.2f}R"
    )
    if a["pnl_pct"]:
        body += f"（保证金 {a['pnl_pct']:+.2%}）"
    body += f" · 开 {a['entry']:.2f} → 平 {a['exit']:.2f} · 原因={close_label(a['reason'], a['source'])}"
    return body


def text_open(a: dict) -> str:
    """写进 trades.log 的一行。管道分隔，方便 grep / cut。"""
    return (
        f"{fmt_ts(a['logged_at'])} | 开仓 | {a['slot']} {a['symbol']} {a['side'].upper()} "
        f"| qty={a['qty']:g} 开={a['entry']:.4f} 止损={a['stop']:.4f} "
        f"| 风险={fmt_usdt(a['risk'])}U 名义={fmt_usdt(a['notional'])}U "
        f"杠杆={a['leverage'] or '?'}x 手续费约={fmt_usdt(a['fee_est'])}U "
        f"| 策略={a['strategy'] or '—'}\n"
    )


def text_close(a: dict) -> str:
    net = a["pnl_net"]
    word = "盈利" if net >= 0 else "亏损"
    flag = "（出场价为估算）" if a.get("is_estimate") else ""
    fund = a.get("funding") or 0
    fund_txt = f" 资费={fmt_usdt(fund, sign=True)}U" if fund else ""
    return (
        f"{fmt_ts(a['closed_at'])} | 平仓 | {a['slot']} {a['symbol']} {a['side'].upper()} "
        f"| {word}={fmt_usdt(abs(net))}U 净 毛={fmt_usdt(a['pnl'], sign=True)}U "
        f"费={fmt_usdt(a['fee'])}U{fund_txt} {a['r_multiple']:+.2f}R {a['pnl_pct']:+.2%}保证 "
        f"| 开={a['entry']:.4f} 平={a['exit']:.4f} "
        f"| 持仓={fmt_dur(a['hold_sec'])} 原因={close_label(a['reason'], a['source'])} "
        f"出处={source_label(a['source'])}{flag}\n"
    )


# ---------------------------------------------------------------- 汇总统计
def summarize(closed: list[dict], *, day_start_ms: int | None = None) -> dict:
    """把 closed_trades 汇总成「一共赚了多少、胜率多少、最大单笔多少」。

    单次遍历，同一条记录同时更新全局、按槽位、按原因三份统计 ——
    分开遍历三次在 500 条时无感，但这个函数会被页面每几秒调一次。
    """
    n = len(closed or [])
    out: dict[str, Any] = {
        "trades": n,
        "wins": 0,
        "losses": 0,
        "flat": 0,
        "gross": 0.0,
        "fee": 0.0,
        "net": 0.0,
        "r_sum": 0.0,
        "win_net": 0.0,
        "loss_net": 0.0,
        "best": None,
        "worst": None,
        "today_net": 0.0,
        "today_trades": 0,
        "today_wins": 0,
        "today_fee": 0.0,
        "by_slot": {},
        "by_reason": {},
        "first_at": None,
        "last_at": None,
    }
    if not n:
        out.update({"win_rate": None, "avg_win": None, "avg_loss": None,
                    "profit_factor": None, "expectancy": None, "expectancy_r": None})
        return out

    for t in closed:
        net = _f(t, "pnl_net", _f(t, "pnl"))
        gross = _f(t, "pnl", net)
        fee = _f(t, "fee")
        r = _f(t, "r_multiple")
        out["gross"] += gross
        out["fee"] += fee
        out["net"] += net
        out["r_sum"] += r
        if net > 0:
            out["wins"] += 1
            out["win_net"] += net
        elif net < 0:
            out["losses"] += 1
            out["loss_net"] += net
        else:
            out["flat"] += 1

        if out["best"] is None or net > _f(out["best"], "pnl_net", -1e18):
            out["best"] = t
        if out["worst"] is None or net < _f(out["worst"], "pnl_net", 1e18):
            out["worst"] = t

        slot = str(t.get("slot") or "?")
        s = out["by_slot"].setdefault(
            slot, {"trades": 0, "wins": 0, "net": 0.0, "r_sum": 0.0}
        )
        s["trades"] += 1
        s["wins"] += 1 if net > 0 else 0
        s["net"] += net
        s["r_sum"] += r

        rk = str(t.get("reason") or "unknown")
        rr = out["by_reason"].setdefault(rk, {"trades": 0, "net": 0.0})
        rr["trades"] += 1
        rr["net"] += net

        ts = int(_f(t, "closed_at"))
        if ts:
            out["first_at"] = ts if out["first_at"] is None else min(out["first_at"], ts)
            out["last_at"] = ts if out["last_at"] is None else max(out["last_at"], ts)
        if day_start_ms is not None and ts and ts * 1000 >= day_start_ms:
            out["today_net"] += net
            out["today_trades"] += 1
            out["today_fee"] += fee
            if net > 0:
                out["today_wins"] += 1

    decided = out["wins"] + out["losses"]
    out["win_rate"] = (out["wins"] / decided) if decided else None
    out["avg_win"] = (out["win_net"] / out["wins"]) if out["wins"] else None
    out["avg_loss"] = (out["loss_net"] / out["losses"]) if out["losses"] else None
    # 盈亏比：总盈利 / 总亏损的绝对值。无亏损单时给 None 而不是 inf ——
    # JSON 里 inf 不是合法值，前端会直接崩掉。
    out["profit_factor"] = (
        out["win_net"] / abs(out["loss_net"]) if out["loss_net"] < 0 else None
    )
    out["expectancy"] = out["net"] / n
    out["expectancy_r"] = out["r_sum"] / n

    for s in out["by_slot"].values():
        s["net"] = round(s["net"], 6)
        s["r_sum"] = round(s["r_sum"], 6)
        s["win_rate"] = (s["wins"] / s["trades"]) if s["trades"] else None
    for rr in out["by_reason"].values():
        rr["net"] = round(rr["net"], 6)

    for k in ("gross", "fee", "net", "r_sum", "win_net", "loss_net",
              "today_net", "today_fee"):
        out[k] = round(out[k], 6)
    for k in ("expectancy", "expectancy_r"):
        out[k] = round(out[k], 6)
    for k in ("win_rate", "avg_win", "avg_loss", "profit_factor"):
        if out[k] is not None:
            out[k] = round(out[k], 6)

    # 只留关键字段，别把整条记录塞进接口响应（前端表格不需要）
    for k in ("best", "worst"):
        t = out[k]
        out[k] = {
            "slot": t.get("slot"), "symbol": t.get("symbol"), "side": t.get("side"),
            "pnl_net": _f(t, "pnl_net", _f(t, "pnl")),
            "r_multiple": _f(t, "r_multiple"),
            "entry": _f(t, "entry"), "exit": _f(t, "exit"),
            "reason": t.get("reason"), "closed_at": t.get("closed_at"),
        } if t else None
    return out


# ---------------------------------------------------------------- 落盘
class TradeJournal:
    """双写账本。线程安全，写失败只 warning 不抛 —— 记账绝不能带崩交易。"""

    def __init__(
        self,
        text_path: str | Path,
        jsonl_path: str | Path,
        fee_bps: float = DEFAULT_FEE_BPS,
    ) -> None:
        self.text_path = Path(text_path)
        self.jsonl_path = Path(jsonl_path)
        self.fee_bps = float(fee_bps)
        self._lock = threading.Lock()
        self._disabled = False

    # -- 内部 --
    def _append(self, path: Path, line: str) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8", newline="\n") as f:
                f.write(line)
        except Exception as exc:  # noqa: BLE001
            log.warning("写交易流水失败（%s）：%s", path.name, exc)

    def _dump(self, rec: dict) -> str:
        return json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n"

    # -- 对外 --
    def record_open(self, rec: dict, *, slot: str, leverage: int = 0) -> dict | None:
        if self._disabled:
            return None
        try:
            a = build_open(rec, slot=slot, leverage=leverage, fee_bps=self.fee_bps)
        except Exception as exc:  # noqa: BLE001
            log.warning("[%s] 开仓流水生成失败：%s", slot, exc)
            return None
        with self._lock:
            self._append(self.jsonl_path, self._dump(a))
            self._append(self.text_path, text_open(a))
        log.info("开仓流水 %s", one_line_open(a))
        return a

    def record_close(
        self, rec: dict, *, slot: str, source: str = "reconcile",
        fee_bps: float | None = None,
    ) -> dict | None:
        if self._disabled:
            return None
        try:
            a = build_close(
                rec, slot=slot, source=source,
                fee_bps=(float(fee_bps) if fee_bps is not None else self.fee_bps),
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("[%s] 平仓流水生成失败：%s", slot, exc)
            return None
        if a is None:
            log.warning("[%s] 平仓流水跳过：账本数据不全 %s", slot,
                        {k: rec.get(k) for k in ("symbol", "qty", "entry", "side")})
            return None
        with self._lock:
            self._append(self.jsonl_path, self._dump(a))
            self._append(self.text_path, text_close(a))
        log.info("平仓流水 %s", one_line_close(a))
        return a

    def tail(self, limit: int = 100) -> list[dict]:
        """从 jsonl 尾部取最近 N 条。文件很大时也不整份读进内存。"""
        path = self.jsonl_path
        if not path.is_file():
            return []
        limit = max(1, min(int(limit or 100), 2000))
        try:
            # 从尾部倒着按块读：流水文件可能有几十 MB，不能 read_text()
            with path.open("rb") as f:
                f.seek(0, 2)
                size = f.tell()
                block = 64 * 1024
                buf = b""
                pos = size
                while pos > 0 and buf.count(b"\n") <= limit:
                    step = min(block, pos)
                    pos -= step
                    f.seek(pos)
                    buf = f.read(step) + buf
            lines = [ln for ln in buf.split(b"\n") if ln.strip()]
            rows: list[dict] = []
            for ln in lines[-limit:]:
                try:
                    rows.append(json.loads(ln.decode("utf-8")))
                except Exception:  # noqa: BLE001 - 半行/损坏行直接跳过
                    continue
            rows.reverse()
            return rows
        except Exception as exc:  # noqa: BLE001
            log.warning("读取交易流水失败：%s", exc)
            return []

    def status(self) -> dict:
        return {
            "text_path": str(self.text_path),
            "jsonl_path": str(self.jsonl_path),
            "fee_bps": self.fee_bps,
            "text_exists": self.text_path.is_file(),
            "jsonl_exists": self.jsonl_path.is_file(),
            "jsonl_size_kb": round(self.jsonl_path.stat().st_size / 1024, 1)
            if self.jsonl_path.is_file() else 0,
            "disabled": self._disabled,
        }
