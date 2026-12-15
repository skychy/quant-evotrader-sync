"""提示词组装：K 线紧凑文本、seed 加载、plan/decide 两阶段提示。

时间一律隐藏：K 线只给相对序号和 OHLC，不给日期。
"""
from __future__ import annotations
import functools
import pandas as pd
from . import config as C
from . import data as D


@functools.lru_cache(maxsize=16)
def _read_seed(name: str) -> str:
    p = C.SEED_DIR / name
    return p.read_text(encoding="utf-8") if p.exists() else ""


@functools.lru_cache(maxsize=1)
def all_seed() -> str:
    """把 seed 目录下所有资料拼成一段，每次决策都整体给模型。
    顺序：人设 -> 逐棒检查单 -> 五个周期文件。"""
    order = ["00_人设与思维.txt", "01_逐棒检查单.txt", "02_EMA20用法.txt",
             "cycle_极速上涨.txt", "cycle_极速下跌.txt",
             "cycle_上涨通道.txt", "cycle_下跌通道.txt", "cycle_震荡区间.txt"]
    parts = []
    for name in order:
        txt = _read_seed(name)
        if txt:
            parts.append(f"===== {name} =====\n{txt}")
    return "\n\n".join(parts)


def persona_and_checklist() -> str:
    return _read_seed("00_人设与思维.txt") + "\n\n" + _read_seed("01_逐棒检查单.txt")


def cycle_seed(cycle: str) -> str:
    return _read_seed(f"cycle_{cycle}.txt")


def bars_to_text(df: pd.DataFrame, last_n: int | None = None) -> str:
    """M15 K 线转紧凑文本。隐藏时间，只给序号与 OHLC + EMA20。"""
    return _bars_core(df, last_n)


def _bars_core(df: pd.DataFrame, last_n: int | None = None) -> str:
    if last_n:
        df = df.tail(last_n)
    has_ema = "ema20" in df.columns
    has_vol = "tick_volume" in df.columns
    head = "序号 开 高 低 收" + (" ema20" if has_ema else "") + (" 量" if has_vol else "")
    lines = [head]
    base = len(df)
    for k, (_, r) in enumerate(df.iterrows()):
        idx = k - base + 1  # ...-2,-1,0（0=最新一根）
        row = f"{idx} {r['open']:.2f} {r['high']:.2f} {r['low']:.2f} {r['close']:.2f}"
        if has_ema and pd.notna(r["ema20"]):
            row += f" {r['ema20']:.2f}"
        elif has_ema:
            row += " -"                      # 前面 K 线不够算 ema20，占位，保证列对齐
        if has_vol:
            row += f" {r['tick_volume']:.0f}" if pd.notna(r["tick_volume"]) else " -"
        lines.append(row)
    return "\n".join(lines)


def h1_text(m15_close_time: int) -> str:
    """给 AI 看的 H1 大周期文本：只含已收盘的 H1（无未来函数），最近 N 根。"""
    h1 = D.h1_closed_before(m15_close_time, C.H1_CONTEXT_BARS)
    if len(h1) == 0:
        return ""
    return _bars_core(h1)


# ---------- 阶段一：开局 plan ----------

PLAN_SYSTEM = """你是价格行为交易分析师。下面给你两个周期的 K 线（已隐藏日期和品种）：
大周期 H1（已收盘，定大方向）和当前周期 M15（找入场）。每根给了：序号 开 高 低 收 ema20 量。
ema20 是20根指数均线（只用该根及之前的收盘价算，无未来信息）。
量 是这根 K 线的成交量，只用来和前后几根比大小（放量/缩量），不同品种单位不同，不要看绝对数。
先看 H1 定大方向（多头/空头/震荡），再看 M15 的具体结构。
价格行为里 20EMA 很重要：强趋势里价格常沿 20EMA 走、回调到 20EMA 附近；震荡里价格在 20EMA 两侧反复穿越、均线走平。
你的任务：判断当前 M15 的市场周期，并给出上下两个关键价格（上方阻力、下方支撑）。
市场周期只能是这五个之一：极速上涨、极速下跌、上涨通道、下跌通道、震荡区间。

重要：上方阻力和下方支撑之间的距离，至少要有 {MIN_TP1_ATR} 个 ATR 宽。
因为入场后 TP1 常放到区间对侧，区间太窄则 TP1 到不了最小盈利。
如果这段行情找不出这么宽的清晰结构，就不要硬画一个窄区间，直接判铁丝网、给 skip 跳过。

如果这段行情没有清晰结构、不值得做（例如铁丝网 barbwire：价格贴着 20EMA 来回缠、全是小实体和十字星、上下边界几乎重叠），
就不要硬给交易区间。此时把 skip 设为你想跳过的 K 线根数（5 到 50 之间），程序会快进这么多根，再让你重新判断。
有清晰的支撑阻力、值得等机会时，skip 填 0。

下面的资料和例子都只是参考，不是规则。你可以不照做。
如果你看到的行情和资料不一样，按你自己的判断来。

只输出一个 JSON，不要任何别的文字：
{"cycle":"五选一","upper":上方价(数字),"lower":下方价(数字),"skip":0或要跳过的根数,"reason":"为什么，一两句，说清大周期H1方向、是否跳过及原因"}
"""


def build_plan_prompt(warmup: pd.DataFrame, min_gap: float = 0.0,
                      atr: float = 0.0, extra: str = "") -> tuple[str, str]:
    base, high = C.BASE_TF_LABEL, C.HIGH_TF_LABEL
    system = (PLAN_SYSTEM.replace("H1", high).replace("M15", base)
              .replace("{MIN_TP1_ATR}", f"{C.MIN_TP1_ATR:g}")
              + "\n\n【全部参考资料（五个周期都在里面，自己判断是哪个）】\n" + all_seed())
    m15_close = int(warmup["time"].iloc[-1]) + C.BASE_TF_SEC
    h1 = h1_text(m15_close)
    parts = []
    if min_gap > 0:
        # 程序已算好最小点距，直接告诉 AI，省得它自己估 ATR。
        parts.append(f"【硬性要求】阻力和支撑的距离（阻力 − 支撑）至少 {min_gap:.2f} 点"
                     f"（当前 ATR≈{atr:.2f}，={C.MIN_TP1_ATR:g} 个 ATR）。"
                     f"达不到就别画区间，判铁丝网给 skip 跳过。")
    if h1:
        parts.append(f"【大周期 {high}（已收盘，定大方向；0=最新已收盘的K线）】\n" + h1)
    if extra:      # 辅助数据放在最新 K 线之前
        parts.append("【辅助数据（订单流/期权/挂单墙/成交量分布，参考，不是规则）】\n" + extra)
    parts.append(f"【当前周期 {base}（0=最新）】\n" + bars_to_text(warmup, C.CONTEXT_BARS))
    return system, "\n\n".join(parts)


# ---------- 阶段二：逐根 decide ----------

DECIDE_SYSTEM = """你是价格行为交易分析师，正在逐根 K 线做决策。日期和品种已隐藏。
给你两个周期：大周期 H1（已收盘，定大方向）和当前周期 M15（逐根决策）。每根给了：序号 开 高 低 收 ema20 量。
ema20 是20根指数均线（只用该根及之前的收盘价算，无未来信息）。
量 是这根 K 线的成交量，只用来和前后几根比大小（放量/缩量），不同品种单位不同，不要看绝对数。
先用 H1 看大方向，再在 M15 上顺大方向找入场；结合 20EMA 看（收盘在均线哪一侧、是否回踩均线、均线斜率）。
价格已经碰到你标的支撑或阻力区，现在每根新 K 线你都要做一个决策。

你能选的动作（action）只有这些：
- hold：这一根不动。
- place_stop：挂突破单（价格突破某价才成交）。
- place_limit：挂限价单（价格回到某价才成交）。
- cancel：撤掉当前挂单。
- modify：仅持仓时可用，只能将尚未触发的止盈目标向盈利方向延伸。

震荡区间里尽量别用突破单：震荡区的突破多是假突破，冲一下就回来扫止损。
震荡区优先用限价单，在区间下沿接多、上沿接空；只有明确趋势里的顺势突破才考虑突破单。

注意：你不能主动平仓。有持仓时，出场只靠止盈(tp1/tp2)、止损、或到时间自动平仓。
成交后止损永久锁定，不得移动、保本或追踪。即使历史案例做过，也不能照做。
多单新目标必须高于该目标当前价，空单必须低于该目标当前价；TP1 不得比 TP2 更远。
TP1 平半仓后只能延伸 TP2。没有更远且合理的结构目标就 hold，禁止拉近止盈。

开仓规则（仅 place_stop / place_limit，持仓后延伸止盈不重新调整盈亏比）：
1. 必须给 entry、sl、tp1、tp2 四个价。tp1 可以等于 tp2。
2. 买单：tp1>entry 且 sl<entry；卖单：tp1<entry 且 sl>entry。
3. tp1 的盈亏比会被程序锁在 1.0 到 1.5 之间，你不用自己卡。
4. TP1 距入场至少要 {MIN_TP1_ATR} 个 ATR（别太近）；不够程序会打回让你重挑更远的 TP1。

止损止盈怎么放（按 K 线结构，不要剥头皮）：
- 止损放在"结构位"：信号棒的另一侧、最近的摆动高/低点之外、或关键支撑阻力之外，让价格有正常波动的空间。
- 不要把止损贴着入场价放很小的止损（那是剥头皮）。止损离入场一般要有像样的空间，参考当前波动（ATR）：太小的止损很容易被正常波动扫掉。
- tp1 放在下一个结构目标：前一个摆动高/低点、测量移动(measured move)目标、或区间对侧。让这一单能吃到一段像样的行情，而不是赚几个点就跑。
  tp1 尽量往远挑，别贴着入场放近目标；在允许的盈亏比范围内优先选更远的结构位（盈亏比靠近上限而不是下限）。
  tp1 距入场至少 {MIN_TP1_ATR} 个 ATR 是硬底线，但能放更远就放更远，拿更多点数。
- tp2 放更远的结构目标，让趋势单能拿得更远。
  特别是明确的趋势周期（上涨通道/下跌通道/极速上涨/极速下跌）：tp2 不要卡在入场附近一两个结构，
  要放到趋势的下一个大目标（更远的摆动高低点、整数关口、通道对边、测量目标），让顺势单吃到一大段。
  tp1 平一半落袋后，剩半仓靠的就是 tp2——tp2 定太近，趋势走出去的利润就拿不到。
  只有震荡区间才把 tp2 收在区间对侧附近。
- 总之：止损和止盈都按你对 K 线结构的判断来定价位，追求吃到结构性的一段行情，不要做只赚几跳的剥头皮单。

每个决策都要写 reason（理由），说清你把止损止盈放在哪个结构位、为什么；
也要说一下你为什么把支撑阻力(upper/lower)放在现在这两个价位。

每一根都要重新给出当前你看到的上方阻力(upper)和下方支撑(lower)两个价位：
按最新这根 K 线重新判断，不要照搬开局或上一根的值。价格跌破原支撑就把 lower 下移到新的结构位，
突破原阻力就把 upper 上移。这两个价位只用来更新页面上的参考区间，不会动你已有的挂单或持仓。
upper 与 lower 的距离至少要 {MIN_TP1_ATR} 个 ATR（太窄的区间不会被采用，会保持上一根）。

下面的资料和过去的例子都只是参考，不是规则。你可以不照做，按你自己对这段行情的判断来。
在 reason 里写清楚：你参考了什么，或者为什么没参考。

只输出一个 JSON，不要任何别的文字：
{"action":"上面五选一","side":"buy或sell(下单才填)","entry":数字,"sl":数字,"tp1":数字,"tp2":数字,"upper":当前阻力价,"lower":当前支撑价,"cycle":"当前你判断的周期","reason":"理由"}
不下单的动作(hold/cancel)把 entry/sl/tp1/tp2 填 0，但 upper/lower 每根都要给真实价位。
modify 时 entry 和 sl 必须填 0，只填要延伸的 tp1 或 tp2 的新价格，未改动的目标填 0。
"""


def build_decide_prompt(ctx: pd.DataFrame, state_text: str, cycle: str,
                        cards_text: str, min_tp1_pts: float = 0.0,
                        atr: float = 0.0, extra: str = "") -> tuple[str, str]:
    """每次把全部 seed 资料放进 system，让模型自己判周期。
    cycle 只用于选经验卡（卡仍按模型上一根报告的周期发）。"""
    base, high = C.BASE_TF_LABEL, C.HIGH_TF_LABEL
    system = (DECIDE_SYSTEM.replace("H1", high).replace("M15", base)
              .replace("{MIN_TP1_ATR}", f"{C.MIN_TP1_ATR:g}")
              + "\n\n【全部参考资料（五个周期都在，自己判断当前是哪个）】\n" + all_seed())
    parts = []
    if min_tp1_pts > 0:
        # 程序已算好 TP1 最小点距，直接告诉 AI。
        parts.append(f"【硬性要求】若下单，TP1 距入场至少 {min_tp1_pts:.2f} 点"
                     f"（当前 ATR≈{atr:.2f}，={C.MIN_TP1_ATR:g} 个 ATR）。不够会被打回重挑。")
    if cards_text:
        parts.append("【历史案例：按动作相对不动的模拟净差评估，不把整局盈亏归给单步。旧例贡献未知；各步净差不可相加，也不保证重现。】\n" + cards_text)
    m15_close = int(ctx["time"].iloc[-1]) + C.BASE_TF_SEC
    h1 = h1_text(m15_close)
    if h1:
        parts.append(f"【大周期 {high}（已收盘，定大方向；0=最新已收盘的K线）】\n" + h1)
    parts.append("【当前持仓/挂单状态】\n" + state_text)
    if extra:      # 辅助数据放在最新 K 线之前，最新行情仍然在最底部（注意力最高的位置）
        parts.append("【辅助数据（订单流/期权/挂单墙/成交量分布，参考，不是规则）】\n" + extra)
    parts.append(f"【当前周期 {base}（0=最新）】\n" + bars_to_text(ctx, C.CONTEXT_BARS))
    user = "\n\n".join(parts)
    return system, user


def state_to_text(state) -> str:
    if state.position is not None:
        p = state.position
        return (f"持仓: {p.side} 入场{p.entry:.2f} 止损{p.sl:.2f} "
                f"tp1={p.tp1:.2f} tp2={p.tp2:.2f} "
                f"{'(TP1已平半仓，止损锁定，只能延伸TP2)' if p.half_closed else '(止损锁定，只能延伸TP1或TP2)'}")
    if state.pending is not None:
        o = state.pending
        return (f"挂单: {o.kind} {o.side} 入场{o.entry:.2f} 止损{o.sl:.2f} "
                f"tp1={o.tp1:.2f} tp2={o.tp2:.2f}")
    return "空仓，无挂单。"
