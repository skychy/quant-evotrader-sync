# -*- coding: utf-8 -*-
"""今日盈亏：用「权益差 + 流水定基线」算，不对流水做朴素求和。

为什么不能直接 Σ income
----------------------
`POST /capi/v3/account/income` 的 `income` 字段名字看着像"盈亏"，
实际是"这笔单据对钱包余额的影响"，而**开仓单和它的平仓单是成对出现的**：

    position_open_short   +81336.81   balance 121183.36
    position_close_short  -87582.72   balance  33600.63

平掉一对，差值才是这笔交易的盈亏（这里亏 6245 + 手续费）。只要仓位还开着，
开仓那一半就没有对手方 —— Σ income 会把"开仓收到的名义金额"算成盈利。
实测：开了两个仓，页面显示今日盈亏 -9,957，而权益其实只掉了 29。

所以采用：
    今日盈亏 = 当前权益 - 当日 00:00 权益 - 今日净划入

- `当日 00:00 权益` 优先用引擎本地记录的基线（`state.json` 的 day_start_equity）；
  没有就**从流水反推**：最早一条的 `balance - income` 就是它之前那一刻的余额。
- 净划入只算 deposit/withdraw/transfer_*，这样充值不会被当成盈利。
- 权益里已经含未实现盈亏，所以 total 天然包含浮盈亏，不用再单独加。

这个口径对"仓位开着""中途划转""重启换机器"都成立 —— 权益是交易所给的
唯一真账本，流水只用来确定基线和剔除划转。

时区
----
按 UTC+8 切日。交易所返回的是毫秒时间戳，日界线必须自己算，
用 UTC 零点会变成"北京时间早上 8 点换日"，用户会以为数据错乱。
"""
from __future__ import annotations

import datetime as dt
from typing import Any

# 这些是"钱的进出"，不是"赚亏"。算盈亏必须剔除，否则充值会被当成盈利。
TRANSFER_TYPES = {"deposit", "withdraw", "transfer_in", "transfer_out"}

# 这些单据只是"钱包↔保证金"之间挪钱，仓位平掉后会原路回来，
# 既不是盈亏，也不是外部划转。单独认出来是为了在反推基线时不被它干扰。
MARGIN_TYPES = {"margin_move_in", "margin_move_out"}

TZ_CN = dt.timezone(dt.timedelta(hours=8))


def day_window(now: dt.datetime | None = None) -> tuple[int, int, str]:
    """返回 (start_ms, end_ms, 标签)。按北京时间当天 00:00 起算。"""
    now = now or dt.datetime.now(TZ_CN)
    if now.tzinfo is None:
        now = now.replace(tzinfo=TZ_CN)
    else:
        now = now.astimezone(TZ_CN)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(start.timestamp() * 1000), int(now.timestamp() * 1000), start.strftime("%m-%d")


def fetch_income(broker, start_ms: int, end_ms: int, max_pages: int = 6) -> tuple[list[dict], str]:
    """拉完区间内的全部流水。返回 (items, error)。

    分页游标是两个字段（nextKeyId + nextKeyTime），少传一个会从第一页重来
    —— 那样会死循环，所以页数上限是硬保护，不是可选优化。
    """
    items: list[dict] = []
    cursor: dict[str, Any] = {"nextKeyId": None, "nextKeyTime": None}
    for _ in range(max_pages):
        body = {
            "asset": "USDT",
            "startTime": start_ms,
            "endTime": end_ms,
            "limit": 100,
            **cursor,
        }
        try:
            resp = broker._request("POST", "/capi/v3/account/income", body=body)
        except Exception as exc:  # noqa: BLE001 盈亏算不出来不该拖垮整个页面
            return items, f"{type(exc).__name__}: {exc}"
        node = resp if isinstance(resp, dict) else {}
        page = node.get("items") or node.get("data") or []
        if not isinstance(page, list):
            break
        items.extend([row for row in page if isinstance(row, dict)])
        if not node.get("hasNextPage"):
            break
        nid, ntime = node.get("nextKeyId"), node.get("nextKeyTime")
        if not nid and not ntime:
            break
        cursor = {"nextKeyId": nid, "nextKeyTime": ntime}
    return items, ""


def _earliest(items: list[dict]) -> dict | None:
    rows = [r for r in items if r.get("time") is not None]
    if not rows:
        return None
    return min(rows, key=lambda r: int(r.get("time") or 0))


def baseline_from_bills(items: list[dict]) -> tuple[float | None, str]:
    """从流水反推「当日 00:00 权益」。

    每条单据都带 `balance`（这笔之后的钱包余额），所以
    `balance - income` 就是这笔之前那一刻的余额。取最早一条即可。

    比"拿当前权益减所有流水"稳：流水分页可能截断，但最早一条总是有的。
    """
    first = _earliest(items)
    if first is None:
        return None, ""
    try:
        after = float(first.get("balance"))
        delta = float(first.get("income") or 0)
    except (TypeError, ValueError):
        return None, ""
    # 那条单据本身可能是划转/开仓，它之前那一刻的余额就是基线
    return after - delta, str(first.get("incomeType") or "")


def summarize(
    items: list[dict],
    unrealized: float | None = None,
    equity: float | None = None,
) -> dict:
    """把流水 + 当前权益汇总成页面要的几个数。

    total      今日盈亏 = 权益 - 日初权益 - 净划入
    realized   已实现 = total - 当前浮盈亏
    transfer   今日净划入（正=转入），单独显示，不计入盈亏
    fee        手续费合计（从 fillFee 汇总，仅用于解释成本）
    trades     平仓笔数
    """
    transfer = 0.0
    funding = 0.0
    fee = 0.0
    trades = 0
    for row in items:
        try:
            amt = float(row.get("income") or 0)
        except (TypeError, ValueError):
            amt = 0.0
        itype = str(row.get("incomeType") or "").lower()
        if itype in TRANSFER_TYPES:
            transfer += amt
        if itype == "position_funding":
            funding += amt
        if itype.startswith("position_close"):
            trades += 1
        try:
            fee += float(row.get("fillFee") or 0)
        except (TypeError, ValueError):
            pass

    un = float(unrealized or 0.0)
    # 基线只用流水反推，**不接受外部传值**。原因：外部基线（引擎第一次采样）
    # 可能已经包含了当天早些时候的划转，再从 total 里减 transfer 就重复扣一次。
    # 流水反推的基线天然是"今天第一笔之前那一刻"，和 transfer 的口径严格对齐。
    base, _src = baseline_from_bills(items)

    total: float | None = None
    err = ""
    if equity is None:
        err = "拿不到当前权益，无法计算今日盈亏"
    elif base is None:
        # 今天一条流水都没有，且本地没基线：只能认为「今天没变化」。
        # 这时给 0 是诚实的（既没划转也没交易），但要把浮盈亏算进去。
        base = float(equity) - un
    if equity is not None and base is not None:
        total = float(equity) - float(base) - transfer

    realized: float | None = None
    if total is not None:
        realized = total - un

    return {
        "realized": round(realized, 8) if realized is not None else None,
        "unrealized": round(un, 8),
        "transfer": round(transfer, 8),
        "funding": round(funding, 8),
        "fee": round(abs(fee), 8),
        "trades": trades,
        "total": round(total, 8) if total is not None else None,
        "bills": len(items),
        "day_start_equity": round(float(base), 8) if base is not None else None,
        "error": err,
    }


def day_snapshot(broker) -> dict:
    """今日流水快照（**可以缓存很久**）。

    流水是"发生了才有一条"的账本，不是行情：一秒钟刷十次和一分钟刷一次
    拿到的内容几乎总是一样。而权益是每时每刻都在变的。
    所以拆开：流水 30 秒拉一次，权益每次现取，页面就能真正 3 秒一动。
    """
    start_ms, end_ms, label = day_window()
    items, err = fetch_income(broker, start_ms, end_ms)
    return {"ok": not err, "error": err, "day": label, "items": items,
            "start_ms": start_ms, "end_ms": end_ms}


def today_pnl(broker, equity: float | None, unrealized: float | None) -> dict:
    """页面直接用这个。任何异常都退回「算不出来」而不是 0.00。

    区别很重要：0.00 是「今天没赚没亏」，None 是「没算出来」。
    把后者显示成前者，用户会以为策略一整天没动过。
    """
    start_ms, end_ms, label = day_window()
    items, err = fetch_income(broker, start_ms, end_ms)
    if err:
        return {"ok": False, "error": err, "day": label}

    s = summarize(items, unrealized, equity)
    pct = None
    try:
        base = s.get("day_start_equity")
        total = s.get("total")
        if base and base > 0 and total is not None:
            # 分母用日初权益：用当前权益当分母会把刚划进来的钱也算进收益率
            pct = total / float(base)
    except (TypeError, ValueError):
        pct = None

    ok = s.get("total") is not None
    out = {"ok": ok, "day": label, "pct": pct, "since": "北京时间 00:00 起"}
    if not ok:
        out["error"] = s.get("error") or "算不出来"
    out.update({k: v for k, v in s.items() if k != "error"})
    return out


def probe_income(broker) -> dict:
    """诊断用：确认流水接口在「实盘 / 模拟盘」都通。"""
    start_ms, end_ms, label = day_window()
    items, err = fetch_income(broker, start_ms, end_ms)
    return {
        "day": label,
        "ok": not err,
        "error": err,
        "bills": len(items),
        "types": sorted({str(i.get("incomeType")) for i in items}),
    }
