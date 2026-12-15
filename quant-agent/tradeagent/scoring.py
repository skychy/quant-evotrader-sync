# -*- coding: utf-8 -*-
"""策略打分与当日推荐：用历史行情给每个「策略 × 标的 × 周期」组合打分。

为什么不能只用一次回测的收益排名
--------------------------------
单窗口回测的收益基本是噪声。实测同一组数据：唐奇安 7 笔交易胜率 14% 却
盈利 4.6%（靠一笔 10.9R 的极端值撑起来），布林带 14 笔全亏 -15%。
拿这两种结果直接比"谁收益高"，等于在比谁的运气好。

所以打分必须是**多维度 + 多窗口**的：

  1. 把可用历史切成 K 个滚动窗口（默认 3 段），每段独立回测
  2. 每个窗口算一套指标，再看这些指标**跨窗口稳不稳定**
  3. 稳定性本身占权重：一个在 3 段里都赚 2% 的策略，
     远好于一个在 1 段赚 10%、另 2 段亏 8% 的策略
  4. 样本量不足直接扣分：5 笔交易的胜率没有统计意义

评分维度（满分 100）：
    returns   35  跨窗口平均收益，用 R 单位（不受仓位大小影响）
    stability 25  跨窗口收益的一致性（std 越小越高分）
    drawdown  20  最大回撤（跨窗口最差值）
    sample    10  交易笔数（不足按比例扣）
    fit       10  当前行情与该策略擅长行情的匹配度（趋势/震荡 regime 判别）

输出除了总分，还给一条**可执行的建议**：今天该跑哪几个、各配多少风险。
"""
from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, field
from typing import Any

from . import backtest
from .config import RiskCfg, StrategyCfg, sym_key
from .strategies import all_specs, spec_of

# 各维度的权重。加起来 = 100。
W_RETURN = 35
W_STABILITY = 25
W_DRAWDOWN = 20
W_SAMPLE = 10
W_FIT = 10

# 达到这个交易笔数才认为样本"够用"，不足按比例线性扣分。
ENOUGH_TRADES = 20
# 推荐器硬门槛：少于这个笔数一律不进推荐，不管分数多高。
# 定 5 而不是 20：A/B 级本身已经要求分数 >= 55，笔数 5~19 的策略
# 允许被推荐（小仓位试跑），但 score_one 会把它的等级压到最多 B。
MIN_TRADES_FOR_RECOMMEND = 5
# 单笔 R 的"满分"基准：跨窗口平均每笔 >= 0.5R 就给满分。
GOOD_R = 0.5
# 回撤满分基准：最大回撤 <= 8% 给满分，>= 30% 给 0 分。
GOOD_DD = 0.08
BAD_DD = 0.30
# 收益标准差满分基准：跨窗口 R 的 std <= 0.15 给满分，>= 0.8 给 0 分。
GOOD_STD = 0.15
BAD_STD = 0.80


@dataclass
class WindowStat:
    """单个窗口的回测结果摘要。"""

    idx: int
    bars: int
    trades: int
    ret_pct: float
    r_avg: float
    max_dd_pct: float
    win_rate: float
    profit_factor: float
    sharpe: float
    # 稳健统计量。r_avg 是算术平均，在趋势策略上会被少数巨赢单拉爆
    # （实测 BTC 日线 2% 止损吃 5 倍行情 = 单笔 224R，一个离群值就能
    #  把 80 笔的平均值从 0.8R 抬到 4R）。所以额外记中位数与截断均值，
    # 排序用它们，避免"一个幸运窗口决定全部分数"。
    r_median: float = 0.0
    r_trimmed: float = 0.0
    r_std: float = 0.0


@dataclass
class StrategyScore:
    """一个「策略 × 标的 × 周期」组合的打分结果。"""

    strategy: str
    title: str
    category: str
    symbol: str
    timeframe: str
    score: float = 0.0
    grade: str = ""
    windows: list[WindowStat] = field(default_factory=list)
    total_trades: int = 0
    r_mean: float = 0.0
    r_std: float = 0.0
    worst_dd: float = 0.0
    fit_ratio: float = 0.0          # 0~1，当前行情匹配度
    parts: dict[str, float] = field(default_factory=dict)   # 各维度得分
    reasons: list[str] = field(default_factory=list)
    error: str = ""


# --------------------------------------------------------------------------- #
# 行情状态判别
# --------------------------------------------------------------------------- #
def detect_regime(rows: list[list[float]], lookback: int = 120) -> dict[str, Any]:
    """判别当前行情更像趋势还是震荡。

    用两个最朴素但有效的指标，不引入新依赖：
      - 效率比 ER = |净位移| / 路径总长。ER 高 = 走得直 = 趋势
        这是 Kaufman 自适应均线的核心量，0~1，0.3 以上算有趋势
      - 波动率分位：当前 ATR% 在过去 lookback 根里的位置。
        低波动 + 低 ER = 挤压，突破类策略的温床

    返回 dict 而不是枚举：策略匹配度需要的是连续量，不是三分类标签。
    """
    if len(rows) < 20:
        return {"trend": 0.0, "vol_pct": 0.5, "er": 0.0, "label": "样本不足"}

    tail = rows[-lookback:] if len(rows) > lookback else rows
    closes = [r[4] for r in tail]
    highs = [r[2] for r in tail]
    lows = [r[3] for r in tail]

    net = abs(closes[-1] - closes[0])
    path = sum(abs(closes[i] - closes[i - 1]) for i in range(1, len(closes)))
    er = (net / path) if path > 0 else 0.0

    # ATR% 序列
    atrs: list[float] = []
    for i in range(1, len(tail)):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        atrs.append(tr / closes[i] if closes[i] else 0.0)
    cur_atr = statistics.fmean(atrs[-14:]) if len(atrs) >= 14 else (
        statistics.fmean(atrs) if atrs else 0.0
    )
    vol_pct = (sum(1 for a in atrs if a <= cur_atr) / len(atrs)) if atrs else 0.5

    if er >= 0.35:
        label = "趋势"
    elif er <= 0.15:
        label = "震荡"
    else:
        label = "过渡"
    return {"trend": er, "vol_pct": vol_pct, "er": er, "label": label,
            "atr_pct": cur_atr}


# 各策略类别擅长什么行情。值是 (趋势权重, 低波动权重)：
#   趋势类：趋势越强越好，波动率无所谓
#   回归类：越震荡越好（趋势权重取负），波动越小越好
#   动量类：要波动放大 + 有一定方向性
CATEGORY_FIT = {
    "trend": (1.0, 0.0),
    "mean_reversion": (-1.0, 1.0),
    "momentum": (0.6, -0.4),      # 动量突破怕死水行情
}


def _fit_score(category: str, regime: dict[str, Any]) -> tuple[float, str]:
    """当前行情与策略类别的匹配度，0~1。"""
    tw, vw = CATEGORY_FIT.get(category, (0.0, 0.0))
    er = float(regime.get("er") or 0.0)
    vol = float(regime.get("vol_pct") or 0.5)

    # ER 归一到 -1~1 的"趋势强度"，0.25 是中性点
    trend_sig = max(-1.0, min(1.0, (er - 0.25) / 0.25))
    # 波动分位归一到 -1~1，0.5 是中性点
    vol_sig = (vol - 0.5) * 2.0

    raw = tw * trend_sig + vw * vol_sig
    # raw 在 -2~2，压到 0~1
    score = (raw + 2.0) / 4.0
    note = (
        f"{regime.get('label', '')}（ER={er:.2f}，波动分位={vol:.0%}）"
        f"对{category}类匹配度 {score:.0%}"
    )
    return max(0.0, min(1.0, score)), note


# --------------------------------------------------------------------------- #
# 单窗口回测
# --------------------------------------------------------------------------- #
def _run_window(
    idx: int,
    symbol: str,
    cfg: StrategyCfg,
    rows: list[list[float]],
    risk_cfg: RiskCfg,
    *,
    initial: float,
    risk_pct: float,
    leverage: int,
    fee_bps: float,
    slip_bps: float,
) -> WindowStat:
    r = backtest.run_slot(
        slot_id=f"{cfg.name}-w{idx}",
        symbol=symbol,
        cfg=cfg,
        rows=rows,
        risk_cfg=risk_cfg,
        initial_equity=initial,
        risk_pct=risk_pct,
        leverage=leverage,
        fee_bps=fee_bps,
        slippage_bps=slip_bps,
    )
    st = backtest._stats(r, backtest.timeframe_seconds(cfg.timeframe))
    # 平均每笔 R：比收益率更能横向比较（不受配了多少风险影响）
    rs = [float(t.r_multiple) for t in r.trades if getattr(t, "r_multiple", None) is not None]
    r_avg = statistics.fmean(rs) if rs else 0.0
    r_med = statistics.median(rs) if rs else 0.0
    r_trim = _trimmed_mean(rs, cut=3.0)
    r_std = statistics.pstdev(rs) if len(rs) > 1 else 0.0
    return WindowStat(
        idx=idx,
        bars=len(rows),
        trades=int(st.get("trades") or 0),
        ret_pct=float(st.get("return_pct") or 0.0),
        r_avg=r_avg,
        max_dd_pct=float(st.get("max_drawdown_pct") or 0.0),
        win_rate=float(st.get("win_rate") or 0.0),
        profit_factor=float(st.get("profit_factor") or 0.0),
        sharpe=float(st.get("sharpe") or 0.0),
        r_median=r_med,
        r_trimmed=r_trim,
        r_std=r_std,
    )


def _trimmed_mean(xs: list[float], *, cut: float = 3.0) -> float:
    """截断均值：先把每笔 R 夹到 ±cut 再取平均。

    为什么要夹：趋势策略的 R 分布是极度右偏的（大量 -1R 止损 + 少量 20R 大赢）。
    用原始平均时，一笔 224R 能把 79 笔亏损的窗口算成"平均每笔 +4.4R"，
    分数虚高；而只用中位数又会把真正赚钱的趋势策略压成 0（因为一半以上
    的交易是止损）。截断均值是这两者之间的折中：保留"大赢比小亏多"的信息，
    但不让单个离群值主导。
    """
    if not xs:
        return 0.0
    clipped = [max(-cut, min(cut, x)) for x in xs]
    return statistics.fmean(clipped)


def _robust_std(xs: list[float]) -> float:
    """基于 MAD 的稳健标准差。

    MAD = median(|x - median(x)|)，乘 1.4826 后与正态分布下的标准差同尺度，
    但对离群值不敏感。窗口数很少（3~6 个）时，pstdev 的估计本身就不稳，
    再被一个异常窗口污染，稳定性维度的分数就完全不可信了。
    """
    if len(xs) < 2:
        return 0.0
    med = statistics.median(xs)
    mad = statistics.median([abs(x - med) for x in xs])
    return mad * 1.4826


# --------------------------------------------------------------------------- #
# 打分主流程
# --------------------------------------------------------------------------- #
def _clamp01(x: float) -> float:
    return max(0.0, min(1.0, x))


def _stability_score(r_std: float) -> float:
    """跨窗口 R 标准差 → 稳定性得分（0~1）。

    单独抽成函数是为了能被直接单测：它是评分里最容易被"看起来对"
    但实际方向反了的维度 —— std 越小必须分越高。
    """
    return _clamp01(1.0 - (r_std - GOOD_STD) / (BAD_STD - GOOD_STD))


def score_one(
    cfg: StrategyCfg,
    symbol: str,
    rows: list[list[float]],
    risk_cfg: RiskCfg,
    *,
    windows: int = 3,
    initial: float = 100.0,
    risk_pct: float = 0.01,
    leverage: int = 5,
    fee_bps: float = 5.0,
    slip_bps: float = 1.0,
) -> StrategyScore:
    """给单个组合打分。rows 必须是升序 K 线。"""
    spec = spec_of(cfg.name)
    out = StrategyScore(
        strategy=spec.name,
        title=spec.title,
        category=spec.category,
        symbol=symbol,
        timeframe=cfg.timeframe,
    )

    # 每个窗口至少要能让策略暖机（spec.bars）+ 若干可交易 bar
    min_win = max(int(spec.bars) + 30, 80)
    n = len(rows)
    if n < min_win + 10:
        out.error = f"样本不足：{n} 根，{spec.name} 至少需要 {min_win + 10} 根"
        out.reasons.append(out.error)
        return out

    # 滚动窗口：最后一个窗口必须贴着"现在"，因为要回答的是"今天该跑什么"。
    # 前面的窗口往前推，窗口之间允许重叠（数据就那么点，不重叠会切得太碎）。
    usable = n
    win_len = max(min_win, usable // windows)
    win_len = min(win_len, usable)
    starts = []
    for i in range(windows):
        # 从尾部往前排，保证最后一个窗口的结尾是 rows[-1]
        end = usable - i * (win_len // 2)
        start = max(0, end - win_len)
        if end - start < min_win:
            break
        starts.append((start, end))
    starts.reverse()
    if not starts:
        out.error = "切不出有效窗口"
        out.reasons.append(out.error)
        return out

    for i, (s, e) in enumerate(starts):
        seg = rows[s:e]
        try:
            ws = _run_window(
                i, symbol, cfg, seg, risk_cfg,
                initial=initial, risk_pct=risk_pct, leverage=leverage,
                fee_bps=fee_bps, slip_bps=slip_bps,
            )
        except Exception as exc:  # noqa: BLE001 - 单窗口失败不该让整条打分挂掉
            out.reasons.append(f"窗口{i} 回测失败：{exc}")
            continue
        out.windows.append(ws)

    if not out.windows:
        out.error = "所有窗口都回测失败"
        out.reasons.append(out.error)
        return out

    # ---- 汇总跨窗口统计 ------------------------------------------------
    # 用**截断**后的窗口均值做跨窗口汇总，而不是原始 r_avg。
    # 实测例子：BTC 日线 ema_cross 在 2400 根上跑 4 窗口，原始 r_avg 分别是
    # 72.8 / 45.2 / ... —— 这些数字来自每窗口仅十几笔交易里的一两笔巨赢，
    # 用它们算出来的"平均每笔 72R"毫无意义，还会把所有策略的收益维度顶到满分，
    # 于是分数差异全靠别的维度，排序等于失效。
    rs = [w.r_trimmed for w in out.windows]
    out.total_trades = sum(w.trades for w in out.windows)
    out.r_mean = statistics.fmean(rs)
    # 跨窗口离散度用 MAD 稳健估计（1.4826 是正态下与 std 对齐的系数）。
    # pstdev 会被单个离群窗口拉爆：4 个窗口值 [0.3, 0.4, 0.2, 12.0] 的
    # pstdev 是 5.0（看起来极不稳定），其实只有最后一个窗口异常。
    out.r_std = _robust_std(rs)
    out.worst_dd = max(w.max_dd_pct for w in out.windows)

    # ---- 各维度得分 ----------------------------------------------------
    # 收益：平均每笔 R，[-0.5, +0.5] 映射到 [0, 1]
    p_ret = _clamp01((out.r_mean + 0.5) / (2 * GOOD_R))
    # 稳定性：std 越小越好。
    # 但「稳定地亏钱」不是稳定，是没救 —— MAD 在几个窗口表现完全一致时会等于 0
    # （4 个窗口全是 -1.0R → MAD=0 → 满分），这会给亏钱策略发一张"稳定"奖状。
    # 所以亏损时按亏损幅度折算：r_mean = 0 时乘 1，越亏越低。
    p_stab = _stability_score(out.r_std)
    if out.r_mean < 0:
        p_stab *= _clamp01(1.0 + out.r_mean / GOOD_R)     # r_mean=-0.5R 时归零
    # 回撤：worst_dd 越小越好
    p_dd = _clamp01(1.0 - (out.worst_dd - GOOD_DD) / (BAD_DD - GOOD_DD))
    # 样本：交易笔数占总窗口的"期望笔数"比例
    p_sample = _clamp01(out.total_trades / (ENOUGH_TRADES * len(out.windows)))

    regime = detect_regime(rows)
    out.fit_ratio, fit_note = _fit_score(spec.category, regime)
    p_fit = out.fit_ratio

    out.parts = {
        "returns": round(p_ret * W_RETURN, 1),
        "stability": round(p_stab * W_STABILITY, 1),
        "drawdown": round(p_dd * W_DRAWDOWN, 1),
        "sample": round(p_sample * W_SAMPLE, 1),
        "fit": round(p_fit * W_FIT, 1),
    }
    out.score = round(sum(out.parts.values()), 1)
    out.grade = (
        "A" if out.score >= 70 else
        "B" if out.score >= 55 else
        "C" if out.score >= 40 else
        "D"
    )

    # ---- 样本硬门槛：笔数太少直接降级 --------------------------------
    # 为什么光靠 p_sample 扣分不够：它只占 10 分权重。
    # 实测 ema_cross 在 BTC 日线上 2400 根只成交 1 笔（EMA 在长趋势里
    # 从死叉到死叉持了 2320 根），靠那一笔 +224R 拿到 35 分收益分，
    # 总分 44 就进了 C 级 —— 而"一笔运气"根本不能证明策略有效。
    # 分数可以保留（它确实描述了历史表现），但等级必须压下来，
    # 因为等级是推荐器唯一看的字段。
    if out.total_trades < 5:
        out.grade = "D"
        out.reasons.append(
            f"仅 {out.total_trades} 笔交易，样本不足以判断策略优劣（等级强制降为 D）"
        )
    elif out.total_trades < ENOUGH_TRADES and out.grade in ("A", "B"):
        # 5~19 笔：最多给到 B，不给 A。A 级是要真金白银加仓的，
        # 十几笔撑不起这个结论。
        out.grade = "B"
        out.reasons.append(
            f"仅 {out.total_trades} 笔交易（< {ENOUGH_TRADES}），最高只能评 B 级"
        )

    # ---- 人话解释 ------------------------------------------------------
    out.reasons.append(
        f"{len(out.windows)} 个窗口共 {out.total_trades} 笔，"
        f"平均每笔 {out.r_mean:+.2f}R（波动 {out.r_std:.2f}），最差回撤 {out.worst_dd:.1%}"
    )
    out.reasons.append(fit_note)
    if out.total_trades < ENOUGH_TRADES:
        out.reasons.append(
            f"样本偏少（{out.total_trades} 笔 < {ENOUGH_TRADES} 笔），评分可信度打折"
        )
    if out.r_std > BAD_STD * 0.7:
        out.reasons.append("跨窗口收益极不稳定，历史上时赚时亏，别重仓")
    if out.worst_dd > BAD_DD * 0.6:
        out.reasons.append(f"回撤偏大（{out.worst_dd:.1%}），实盘心理压力会很大")
    if out.r_mean < 0:
        out.reasons.append(f"跨窗口平均亏损 {out.r_mean:.2f}R，当前参数下不建议启用")
    return out


def rank(
    specs: list[str] | None,
    symbols: list[str],
    timeframes: dict[str, str] | None,
    rows_by: dict[tuple[str, str], list[list[float]]],
    risk_cfg: RiskCfg,
    *,
    windows: int = 3,
    initial: float = 100.0,
    risk_pct: float = 0.01,
    leverage: int = 5,
    fee_bps: float = 5.0,
    slip_bps: float = 1.0,
) -> list[StrategyScore]:
    """批量打分并排序。rows_by 的键是 (sym_key(symbol), timeframe)。"""
    names = specs or [s.name for s in all_specs()]
    tfs = timeframes or {}
    results: list[StrategyScore] = []
    for sym in symbols:
        key = sym_key(sym)
        for name in names:
            spec = spec_of(name)
            # 周期没指定就用该策略的默认建议周期：bars 越多越适合大周期
            tf = tfs.get(name) or suggest_tf(spec.bars)
            rows = rows_by.get((key, tf))
            if not rows:
                sc = StrategyScore(
                    strategy=name, title=spec.title, category=spec.category,
                    symbol=sym, timeframe=tf,
                )
                sc.error = f"没有 {sym} {tf} 的行情数据"
                sc.reasons.append(sc.error)
                results.append(sc)
                continue
            cfg = StrategyCfg(
                name=name,
                timeframe=tf,
                stop_pct=float(spec.stop_hint or 0.015),
                params={},
            )
            results.append(
                score_one(
                    cfg, sym, rows, risk_cfg,
                    windows=windows, initial=initial, risk_pct=risk_pct,
                    leverage=leverage, fee_bps=fee_bps, slip_bps=slip_bps,
                )
            )
    results.sort(key=lambda r: (r.error == "", r.score), reverse=True)
    return results


def suggest_tf(bars_needed: int) -> str:
    """按策略需要的暖机根数反推合适的周期。

    bars 越多说明策略看的历史越长：squeeze_break 要 120 根，
    跑在 5m 上只覆盖 10 小时，跑在 1h 上覆盖 5 天。后者才符合设计意图。
    """
    if bars_needed >= 100:
        return "4h"
    if bars_needed >= 60:
        return "1h"
    if bars_needed >= 30:
        return "30m"
    return "15m"


def recommend(
    scores: list[StrategyScore],
    *,
    max_slots: int = 3,
    total_risk: float = 0.04,
) -> dict[str, Any]:
    """把打分变成"今天跑什么、各配多少风险"的可执行建议。

    分配规则：
      - 只有 A/B 级（分数 >= 55）且平均 R > 0 的才进入候选
      - 按分数平方加权分配总风险预算（分数高的拿更多，但不是赢家通吃）
      - 同类别不超过 2 个（避免三个都是趋势策略，一起被震荡打爆）

    筛选条件里**必须同时看 grade 和 trade 笔数**，不能只看 score：
    score_one() 会因为「交易笔数太少」把等级强制压到 D（那笔运气好的
    单笔不能作为加仓依据），但它不会改分数 —— 分数如实反映历史表现。
    如果这里只判 score >= 55，那条强制降级就形同虚设，
    一个只有 1 笔交易的策略照样会被推荐上实盘。

    笔数检查在这里**再独立做一遍**，不信任上游 grade：StrategyScore 是
    公开 dataclass，任何调用方（未来的新端点、脚本、外部集成）都可能
    构造出一个 grade="A" 但只有 1 笔交易的对象。把资金安全的判断
    放在真正分配风险预算的这一层，才不会因为上游少做一步就漏过去。
    """
    ok = [
        s for s in scores
        if not s.error
        and s.grade in ("A", "B")
        and s.score >= 55
        and s.r_mean > 0
        and s.total_trades >= MIN_TRADES_FOR_RECOMMEND
    ]
    if not ok:
        return {
            "picks": [],
            "advice": "当前没有策略达到可启用标准（A/B 级且历史平均 R > 0）。"
                      "建议保持观望，或放宽参数后重跑打分。",
            "considered": len(scores),
        }

    # 同类别限额
    by_cat: dict[str, int] = {}
    picked: list[StrategyScore] = []
    for s in ok:
        if len(picked) >= max_slots:
            break
        if by_cat.get(s.category, 0) >= 2:
            continue
        by_cat[s.category] = by_cat.get(s.category, 0) + 1
        picked.append(s)

    # 按分数平方加权
    weights = [s.score ** 2 for s in picked]
    wsum = sum(weights) or 1.0
    # 先算原始份额，最后一个用"预算 - 已分配"补齐：
    # 每个都四舍五入到 6 位后累加会漂（实测 0.0401 vs 0.04），
    # 而风险预算差 0.0001 就意味着实盘多开了 0.01% 的仓，
    # 这种"看起来没差"的误差不该出现在钱上。
    shares = [total_risk * (w / wsum) for w in weights]
    picks = []
    allocated = 0.0
    for i, (s, sh) in enumerate(zip(picked, shares)):
        if i == len(shares) - 1:
            risk = round(total_risk - allocated, 6)
        else:
            risk = round(sh, 6)
            allocated += risk
        picks.append({
            "strategy": s.strategy,
            "title": s.title,
            "category": s.category,
            "symbol": s.symbol,
            "timeframe": s.timeframe,
            "score": s.score,
            "grade": s.grade,
            "risk_pct": risk,
            "r_mean": round(s.r_mean, 3),
            "worst_dd_pct": round(s.worst_dd, 4),
            "trades": s.total_trades,
            "why": s.reasons[:2],
        })

    dropped = [s for s in scores if not s.error and s not in picked]
    advice = (
        f"建议今日启用 {len(picks)} 个策略：" +
        "、".join(f"{p['title']}({p['grade']}级，{p['risk_pct']:.2%}风险)" for p in picks) +
        f"。其余 {len(dropped)} 个组合分数不足或同类超额，暂不启用。"
    )
    return {
        "picks": picks,
        "advice": advice,
        "considered": len(scores),
        "total_risk": total_risk,
    }
