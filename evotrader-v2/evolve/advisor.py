# -*- coding: utf-8 -*-
"""LLM 策略顾问：在既定基因 schema 内生成新基因或提出变异方向。

模型只输出 JSON 参数，不输出可执行代码；任何越界数值会被 gene.normalize
夹紧，结构错误则丢弃该候选并回退到随机算子，保证进化循环永不因模型异常中断。
"""
from __future__ import annotations

import json
import logging

from . import gene as G
from .llm import LLMClient, LLMError, LLMRouter

log = logging.getLogger("tradeagent.evolve.advisor")

SYSTEM_PROMPT = """你是一名量化策略研究员，任务是在固定的「策略基因」schema 内提出新的参数组合。

schema（字段与取值范围不可扩展）：
{
  "name": "任意短名",
  "entry": {"type": "ema_cross|rsi_reversion|donchian_break|macd_cross|atr_trend",
            "params": {参数见下}},
  "direction": "both|long|short",
  "exit": {"sl_pct": 0.002~0.08, "tp_pct": 0~0.30, "trail_pct": 0~0.05,
           "max_hold_bars": 8~500},
  "sizing": {"risk_pct": 0.002~0.05}
}
各入场类型的参数（整数）：
  ema_cross      fast 5~60, slow 15~240（fast < slow）
  rsi_reversion  period 5~30, lo 15~45, hi 55~85（lo < hi）
  donchian_break lookback 10~160
  macd_cross     fast 5~30, slow 15~60, signal 4~20（fast < slow）
  atr_trend      ema 30~240, atr_n 10~30

要求：
1. 只输出 JSON，不要输出解释、Markdown 或代码块。
2. 参数在给定范围内，注意止损与止盈的比例关系要合理（盈亏比与胜率配合）。
3. 高频信号（小周期参数）配小止损，低频信号配大止损与更长持仓上限。
4. 避免与已有基因完全相同的参数组合。"""


def _schema_line(gene: dict) -> str:
    return G.describe(gene)


def _collect_genes(data: dict | list) -> list[dict]:
    """兼容模型返回单个对象、数组或包裹字段。"""
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in ("genes", "candidates", "strategies"):
            if isinstance(data.get(key), list):
                return [x for x in data[key] if isinstance(x, dict)]
        if isinstance(data.get("gene"), dict):
            return [data["gene"]]
        if "entry" in data:
            return [data]
    return []


class StrategyAdvisor:
    def __init__(self, client: LLMClient | LLMRouter, *, generate_per_round: int = 2,
                 max_tokens: int = 1600, temperature: float = 0.8):
        # 省 Token：reasoning 槽位默认 1600 封顶（原 1200 → 提高但严格约束纯 JSON）
        from . import token_guard as TG
        self.client = client
        self.generate_per_round = max(0, int(generate_per_round))
        self.max_tokens = min(int(max_tokens) or 1600, TG.REASONING_MAX_TOKENS)
        self.temperature = temperature
        self.last_error = ""

    def propose_new(self, pool: list[dict], n: int) -> list[dict]:
        """基于当前种群摘要，提出 n 个全新基因。失败返回空列表。"""
        if n <= 0 or not self.client:
            return []
        existing = "\n".join(f"- {_schema_line(g)}" for g in pool[:10])
        user = (f"当前种群（供参考，避免重复）：\n{existing}\n\n"
                f"请提出 {n} 个新的策略基因，输出 JSON 数组，每个元素符合 schema。")
        return self._ask(user, n)

    def propose_mutations(self, scored_top: list[dict], n: int) -> list[dict]:
        """基于本轮最优个体的表现，提出 n 个定向变异。

        E3：提示词喂入「验证段」表现（样本外），让 LLM 能区分样本内过拟合
        与样本外稳健的个体，提出更有针对性的调整。验证段仅作提示词上下文，
        不参与任何评分/选择（决策语义不变）。
        """
        if n <= 0 or not self.client:
            return []
        lines = []
        for item in scored_top[:3]:
            m = item.get("metrics") or {}
            # E3：验证段（样本外）表现
            v = (item.get("valid") or {}).get("metrics") or {}
            vfit = (item.get("valid") or {}).get("fitness")
            if v:
                vseg = (f" | 验证段(样本外) 收益 {v.get('avg_return_pct')}% "
                        f"胜率 {v.get('win_rate_pct')}% 回撤 {v.get('max_dd_pct')}% "
                        f"交易 {v.get('trades')} 笔"
                        f" 得分 {'—' if vfit is None else round(float(vfit), 3)}")
            else:
                vseg = " | 验证段(样本外) 无数据"
            # E3：valid 晋级门槛标记（样本外是否稳健，供 LLM 参考）
            vp = item.get("valid_passed", True)
            vreason = str(item.get("valid_reason", "") or "")
            gate = " | 样本外晋级 " + ("通过" if vp else f"未通过（{vreason}）")
            lines.append(
                f"- {G.describe(item['gene'])} | 训练段 收益 {m.get('avg_return_pct')}% | "
                f"胜率 {m.get('win_rate_pct')}% | 回撤 {m.get('max_dd_pct')}% | "
                f"交易 {m.get('trades')} 笔" + vseg + gate)
        user = ("以下是个体表现（训练段回测 + 样本外验证段回测，同一段历史行情）：\n"
                + "\n".join(lines) +
                f"\n\n请同时参考训练段与样本外验证段表现（尤其关注样本外稳健性，"
                "避免只拟合训练段的过拟合参数），针对这些表现调整参数，"
                f"提出 {n} 个改进版本。输出 JSON 数组，每个元素是完整的基因对象。")
        return self._ask(user, n)

    def _ask(self, user: str, n: int) -> list[dict]:
        # 省 Token：静态指令固定 system 最顶部（前缀缓存命中）；
        # 纯 JSON 约束追加到 user 末尾；reasoning 槽位已封顶 1600。
        from . import token_guard as TG
        system = TG.build_system(SYSTEM_PROMPT)
        user = user + "\n\n" + TG.OUTPUT_CONSTRAINT
        try:
            data = self.client.chat_json(system, user,
                                         max_tokens=self.max_tokens,
                                         temperature=self.temperature,
                                         tier="reasoning")
        except LLMError as exc:
            self.last_error = str(exc)[:300]
            log.warning("LLM 建议失败（回退随机算子）：%s", self.last_error)
            return []
        # LLMRouter 主备全失败返回 None → 走指标驱动定向变异器（不进 LLM 分支）
        if data is None:
            self.last_error = "主备大模型均不可用（rule_fallback），走规则定向变异"
            return []
        out: list[dict] = []
        for raw in _collect_genes(data)[:n]:
            try:
                gene, fixes = G.normalize(raw)
            except G.GeneError as exc:
                log.info("丢弃非法 LLM 基因：%s", exc)
                continue
            gene["meta"]["origin"] = "llm"
            gene["meta"]["reason"] = (str(raw.get("reason") or "") or "LLM 生成")[:200]
            if fixes:
                gene["meta"]["reason"] += f"（已修复 {len(fixes)} 处）"
            out.append(gene)
        self.last_error = "" if out else self.last_error or "模型未返回可用基因"
        return out


def summarize_pool_for_prompt(scored: list[dict], limit: int = 10) -> str:
    """（供页面/日志复用的种群摘要文本）

    省 Token：用紧凑 JSON（无空格、无缩进）而非默认带空格的序列化，
    并剔除冗余字段。
    """
    from . import token_guard as TG
    rows = []
    for item in scored[:limit]:
        m = item.get("metrics") or {}
        rows.append({
            "name": item["gene"].get("name"),
            "fit": item.get("fitness"),
            "ret": m.get("avg_return_pct"),
            "wr": m.get("win_rate_pct"),
        })
    return TG.compact_json(rows)
