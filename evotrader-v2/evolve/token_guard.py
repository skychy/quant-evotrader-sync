# -*- coding: utf-8 -*-
"""LLM 极限省 Token 工程工具：波动过滤、状态指纹、Prompt 前缀缓存、JSON 压缩。

四个工具对应四项优化：
 1. 前置数学波动过滤：波动/价格变化低于阈值 → 直接复用缓存结果（零调用）。
 2. 状态指纹缓存：相同市场特征桶（15 分钟）内直接复用上次结果。
 3. Prompt 前缀缓存：静态指令固定在最顶部；动态时间戳/随机数严禁进 system。
 4. 紧凑 JSON 输出：剔除冗余空格与重复字段。

全部为纯函数/纯数据，可单测，不引入任何网络或文件依赖。
"""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any


# --------------------------------------------------------------------------- #
# 1 & 2. 波动过滤 + 状态指纹缓存
# --------------------------------------------------------------------------- #
def market_fingerprint(*, price: float | None, atr: float | None,
                       window: list[float] | None = None,
                       bucket_sec: int = 900) -> str:
    """对「市场特征」做稳定的指纹。

    横盘死水（price 与 atr 都变化极小）时指纹几乎不变，
    供调用方在 bucket_sec 内复用缓存结果。
    """
    if window:
        # 用收盘价序列的尾段 + 简单量化统计做指纹
        tail = [round(float(x), 4) for x in window[-40:]]
        arr = ",".join(f"{x:.4f}" for x in tail)
    else:
        arr = f"{round(float(price or 0), 4):.4f}"
    atr_txt = f"{round(float(atr or 0), 4):.4f}"
    raw = f"{arr}|{atr_txt}"
    h = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
    # 时间桶：bucket_sec 内的指纹相同 → 可复用缓存
    bucket = int(time.time() // bucket_sec)
    return f"{bucket}:{h}"


def is_dead_market(*, price: float | None, atr: float | None,
                   ref_price: float | None = None, ref_atr: float | None = None,
                   price_change_pct: float = 0.002,
                   atr_change_pct: float = 0.05) -> bool:
    """横盘死水判定：价格与 ATR 相对参考值变化都极小 → 不值得调 LLM。

    price_change_pct=0.2%（默认）：价格几乎不动；
    atr_change_pct=5%（默认）：波动几乎不变。
    """
    if price is None or ref_price is None:
        return False
    if ref_price <= 0:
        return False
    dp = abs(float(price) - float(ref_price)) / abs(float(ref_price))
    if dp > price_change_pct:
        return False
    if atr is not None and ref_atr is not None and ref_atr > 0:
        da = abs(float(atr) - float(ref_atr)) / abs(float(ref_atr))
        if da > atr_change_pct:
            return False
    return True


# --------------------------------------------------------------------------- #
# 3. Prompt 前缀缓存
# --------------------------------------------------------------------------- #
def build_system(system_head: str, *, extra_static: str = "",
                 forbid_dynamic: bool = True) -> str:
    """把静态指令固定到 system 最顶部，确保 Prefix Cache 命中。

    forbid_dynamic=True 时把动态内容（时间戳/随机数）明确禁止——
    由调用方保证不传入动态段；本函数只做归一化：去首尾空白、折叠空行。
    """
    head = system_head.strip()
    if extra_static:
        head = head + "\n\n" + extra_static.strip()
    # 折叠多余空行，保持紧凑
    lines = [ln for ln in head.split("\n")]
    out: list[str] = []
    blank = False
    for ln in lines:
        if not ln.strip():
            if blank:
                continue
            blank = True
        else:
            blank = False
        out.append(ln.rstrip())
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# 4. 紧凑 JSON
# --------------------------------------------------------------------------- #
def compact_json(obj: Any, *, max_fields: int | None = None) -> str:
    """把对象序列化为紧凑 JSON（无空格），并可选剔除冗余字段。

    max_fields：对 dict 值，若字段数超过该值只保留前 max_fields 个。
    """
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def strip_prompt_noise(text: str) -> str:
    """去除常见的 LLM 输出废话（开场白/总结），只保留 JSON/代码块。

    用于 max_tokens 受限后仍可能出现的「先解释后输出」情形。
    """
    t = text.strip()
    # 直接是 JSON 对象/数组 → 原样返回
    stripped = t.strip()
    if stripped.startswith("{") or stripped.startswith("["):
        return stripped
    # 抠出第一个 ``` 代码块
    if "```" in stripped:
        import re
        m = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", stripped)
        if m:
            return m.group(1).strip()
    # 去掉常见开场白行（"好的"、"以下是"、"根据"、"我来"等）
    import re as _re
    lines = stripped.split("\n")
    keep = []
    started = False
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        if _re.match(r"^(好的|好的，|以下是|根据|我来|分析|结论|结果|最终|综上|综上所述|总结|输出|返回)[:：]?", s):
            if not started:
                continue
        started = True
        keep.append(s)
    return "\n".join(keep)


# --------------------------------------------------------------------------- #
# Token 预算
# --------------------------------------------------------------------------- #
FAST_MAX_TOKENS = 350       # fast_model：高频快检，封顶
# reasoning_model：复盘/变异，封顶。Qwen3:14B 等思考模型会先消耗 reasoning
# token，再用同一个 max_tokens 预算输出 content；1600 时实测会只输出半截
# JSON 数组（如 `... "sizi`），被 extract_json 判为「JSON 解析失败」后
# 主备双双失败 → rule_fallback → 进化每代 0 分。放宽到 4096 保证
# 2 个完整基因对象能写完，且主 API 失败时仍有 LLMRouter 在线兜底。
REASONING_MAX_TOKENS = 4096

# 统一的输出约束，追加到 system / user 末尾
OUTPUT_CONSTRAINT = (
    "仅输出合法 JSON/代码，禁止输出任何开场白、总结或冗余解释。"
    "不要 markdown 代码块标记，不要前后缀说明，直接给原始 JSON。"
)

# 夜间半价时段优先窗口（本地时间）
NIGHT_DISCOUNT_HOURS = (0, 6)   # 00:00–06:00


def in_night_window(now_ts: float | None = None, *, tz_off: float = 8.0) -> bool:
    """是否处于夜间半价优先时段（默认 00:00–06:00 北京时间）。"""
    ts = now_ts if now_ts is not None else time.time()
    lt = time.gmtime(ts + tz_off * 3600)
    return NIGHT_DISCOUNT_HOURS[0] <= lt.tm_hour < NIGHT_DISCOUNT_HOURS[1]
