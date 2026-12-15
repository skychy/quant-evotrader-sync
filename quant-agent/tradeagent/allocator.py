# -*- coding: utf-8 -*-
"""组合层风险预算分配：按相关矩阵反推每个槽位该给多少 risk_pct。

为什么需要它
------------
4 个槽位各 1% 风险看起来是分散的，但如果其中两条腿收益相关 +0.82，
它们其实是同一个仓位下的两次下注 —— 同时止损就是 2% 一起没。
等预算分配（每个槽位一样多）隐含假设「各腿互相独立」，这个假设在
趋势 + 回归混跑的组合里几乎从来不成立。

做法分两层
----------
**第一层：分组。** 先用正相关把槽位并成连通块（|ρ| ≥ 0.7 且同号）。

这一步是必须的，因为纯风险平价有个反直觉的性质：它让每条腿的风险贡献
相等，但两条对称的高相关腿各拿 50% 时，风险贡献也恰好是 50%/50%——
数学上「已经均等」了，可实际上它们是同一个仓位下了两遍。所以纯风险平价
在「只有两条同质腿」的场景下完全不降权，等于没用。

分组之后，同质腿共享同一份预算。两条 ρ=0.85 的腿 + 一条独立腿 →
组间各 50%，组内各 25%，即 25% / 25% / 50%，这才是直觉上对的答案。

**第二层：组间风险平价。** 每个组算一个「等权组合波动」作为该组的代表
波动，组间用风险平价分配预算，组内再按逆波动分。

风险平价本身：给定协方差矩阵 Σ，求权重 w 使风险贡献相等

    RC_i = w_i * (Σw)_i / (w'Σw) = 1/N

等价于凸问题

    min_y  0.5 * y'Σy - Σ b_i ln(y_i),   y > 0,   w = y / Σy

用牛顿法解（N ≤ 8，直接高斯消元），通常 5~15 次迭代收敛到 1e-10。

为什么不用最小方差：最小方差会给对冲腿极端权重（甚至隐含反向敞口），
实盘执行不了，也会让「一个槽位吃掉全部预算」。风险平价保持所有权重为
正，只调整相对大小 —— 这是账户层能落地的方案。

三个必须处理的现实约束
----------------------
1. 单槽上限 cap（风控 max_risk_per_trade）：某条腿再分散也不能独占预算。
2. 单槽下限 floor：低于 0.2% 的预算不值得开仓（手续费+滑点吃掉 edge），
   直接归零并把预算还给其它腿。
3. 总预算不变：只重新分配，不放大总风险。Σ建议 ≈ Σ现状。

波动口径
--------
传入的 vol 是「每 1% 风险预算对应的逐桶收益标准差」，即已经除过该槽位
当时的 risk_pct。不除的话，「risk 大的槽位 vol 大 → 被降权 → risk 更小」
会形成负反馈，把预算推到一个跟策略质量无关的均衡点上。
除完之后 vol 只反映策略本身的噪音水平（止损密集度、滑点敏感度、持仓
时长），这才是应该被风险平价惩罚的东西。
"""
from __future__ import annotations

import math
from typing import Any

EPS = 1e-12
RHO_CLIP = 0.999          # 相关系数裁剪：|ρ|=1 会让协方差矩阵奇异
DEFAULT_FLOOR = 0.002     # 单槽最低预算 0.2%：低于这个数不值得开一笔仓


# --------------------------------------------------------------------------- #
# 基础数值工具
# --------------------------------------------------------------------------- #
def _std(x: list[float]) -> float:
    """样本标准差。少于 2 个点返回 0。"""
    n = len(x)
    if n < 2:
        return 0.0
    m = sum(x) / n
    var = sum((v - m) ** 2 for v in x) / (n - 1)
    return math.sqrt(var) if var > 0 else 0.0


def _solve(A: list[list[float]], b: list[float]) -> list[float]:
    """高斯消元（列主元）。N ≤ 8，不需要 numpy。"""
    n = len(A)
    if n == 1:
        if abs(A[0][0]) < EPS:
            raise ZeroDivisionError("奇异矩阵")
        return [b[0] / A[0][0]]
    M = [list(A[i]) + [b[i]] for i in range(n)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(M[r][col]))
        if abs(M[piv][col]) < EPS:
            raise ZeroDivisionError("奇异矩阵")
        if piv != col:
            M[col], M[piv] = M[piv], M[col]
        pv = M[col][col]
        for r in range(col + 1, n):
            f = M[r][col] / pv
            if f == 0.0:
                continue
            for c in range(col, n + 1):
                M[r][c] -= f * M[col][c]
    x = [0.0] * n
    for r in range(n - 1, -1, -1):
        s = M[r][n] - sum(M[r][c] * x[c] for c in range(r + 1, n))
        x[r] = s / M[r][r]
    return x


def _cov(corr: list[list[float]], vol: list[float]) -> list[list[float]]:
    """Σ = D R D，并把相关系数裁剪到 ±0.999 避免奇异。"""
    n = len(corr)
    out = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(n):
            r = 1.0 if i == j else max(-RHO_CLIP, min(RHO_CLIP, float(corr[i][j])))
            out[i][j] = r * vol[i] * vol[j]
    return out


def _objective(cov: list[list[float]], b: list[float], y: list[float]) -> float:
    n = len(y)
    quad = 0.5 * sum(y[i] * cov[i][j] * y[j] for i in range(n) for j in range(n))
    log = sum(b[i] * math.log(y[i]) for i in range(n))
    return quad - log


def risk_parity(
    corr: list[list[float]],
    vol: list[float],
    budget: list[float] | None = None,
    *,
    max_iter: int = 200,
    tol: float = 1e-11,
) -> list[float]:
    """解风险平价权重（和为 1）。

    budget 为目标风险贡献份额（默认等权 1/N）。返回的权重已经归一化，
    意味着「每 100 份总预算里，该槽位分到多少份」。
    """
    n = len(corr)
    if n == 0:
        return []
    if n == 1:
        return [1.0]

    b = list(budget) if budget else [1.0 / n] * n
    sb = sum(b)
    if not (sb > 0):
        b = [1.0 / n] * n
    else:
        b = [max(v, 1e-9) / sb for v in b]

    cov = _cov(corr, vol)
    # 对角加一点 ridge：两条腿完全相同（ρ=1）时 Hessian 会接近奇异
    tr = sum(cov[i][i] for i in range(n))
    ridge = max(tr, 1.0) * 1e-10
    for i in range(n):
        cov[i][i] += ridge

    # 逆波动是风险平价的经典起点，量级也接近答案
    y = [1.0 / max(vol[i], 1e-6) for i in range(n)]
    ys = sum(y)
    y = [v / ys for v in y]

    for _ in range(max_iter):
        Sy = [sum(cov[i][j] * y[j] for j in range(n)) for i in range(n)]
        g = [Sy[i] - b[i] / max(y[i], 1e-15) for i in range(n)]
        scale = max(1.0, max(abs(v) for v in Sy))
        if max(abs(v) for v in g) < tol * scale:
            break
        H = [
            [cov[i][j] + ((b[i] / max(y[i] ** 2, 1e-30)) if i == j else 0.0) for j in range(n)]
            for i in range(n)
        ]
        try:
            d = _solve(H, [-v for v in g])
        except ZeroDivisionError:
            break

        # 步长必须让 y 保持正数（目标里有 ln）
        t = 1.0
        for _ in range(40):
            if all(y[i] + t * d[i] > 0 for i in range(n)):
                break
            t *= 0.5
        else:
            break

        # 回退线搜索：牛顿方向理论上一定下降，数值上仍要保底
        f0 = _objective(cov, b, y)
        for _ in range(30):
            y_new = [y[i] + t * d[i] for i in range(n)]
            if _objective(cov, b, y_new) <= f0:
                break
            t *= 0.5
        else:
            break
        y = y_new

    tot = sum(y)
    if tot <= 0:
        return [1.0 / n] * n
    return [v / tot for v in y]


# --------------------------------------------------------------------------- #
# 第一层：按正相关分组
# --------------------------------------------------------------------------- #
GROUP_RHO = 0.7     # 正相关超过这个值就认为是同一个赌注，并成一组


def groups(corr: list[list[float]], *, rho: float = GROUP_RHO) -> list[list[int]]:
    """把正相关达到 rho 的槽位并成连通块（并查集）。

    只用「正」相关：负相关是真正的对冲，应该分开各拿预算，不能合并。
    传递性也照并：A~B 0.8、B~C 0.8 就归成一组，即使 A~C 只有 0.3——
    因为通过 B 它们已经站在同一边了。
    """
    n = len(corr)
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i in range(n):
        for j in range(i + 1, n):
            if corr[i][j] >= rho:
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[rj] = ri

    buckets: dict[int, list[int]] = {}
    for i in range(n):
        buckets.setdefault(find(i), []).append(i)
    return list(buckets.values())


def grouped_weights(
    corr: list[list[float]],
    vol: list[float],
    *,
    rho: float = GROUP_RHO,
    cap_ratio: float = 1.0,
) -> tuple[list[float], list[list[int]]]:
    """分组风险预算：组间风险平价，组内逆波动。返回 (权重, 分组)。

    cap_ratio 是「单槽上限 / 总预算」。组的预算也要受它约束 —— 一个
    内部高度相关的组，在风险上等价于一条腿，不能因为组里塞了 3 个槽位
    就给它 3 倍预算。所以这里对「组」做一次封顶，权重之和可能小于 1
    （花不完的预算就是花不完，不能硬塞）。
    """
    n = len(corr)
    if n == 0:
        return [], []
    if n == 1:
        return [1.0], [[0]]

    gs = groups(corr, rho=rho)

    # 每个组的代表波动 = 组内等权组合的波动
    g_vol: list[float] = []
    for g in gs:
        k = len(g)
        w = [1.0 / k] * k
        var = sum(
            w[a] * w[b] * corr[g[a]][g[b]] * vol[g[a]] * vol[g[b]]
            for a in range(k)
            for b in range(k)
        )
        g_vol.append(math.sqrt(max(var, 0.0)) or 1e-6)

    # 组间相关 = 两组之间所有点对相关的均值
    m = len(gs)
    g_corr = [[1.0] * m for _ in range(m)]
    for a in range(m):
        for b in range(a + 1, m):
            vals = [corr[i][j] for i in gs[a] for j in gs[b]]
            r = sum(vals) / len(vals) if vals else 0.0
            g_corr[a][b] = g_corr[b][a] = r

    gw = risk_parity(g_corr, g_vol)

    if 0 < cap_ratio < 1.0:
        # 截断而不是重分配：被封顶的组预算直接作废，不转给别的组。
        # 转过去等于「因为 A 组重复，就让 B 组加倍下注」，组合波动反而更大
        # （实测过：重分配会让组合波动从 0.23 升到 0.41，比等权还差）。
        gw = [min(x, cap_ratio) for x in gw]

    # 组内逆波动（组只有一个成员时直接给满）
    out = [0.0] * n
    for gi, g in enumerate(gs):
        inv = [1.0 / max(vol[i], 1e-6) for i in g]
        s = sum(inv)
        for pos, i in enumerate(g):
            out[i] = gw[gi] * (inv[pos] / s if s > 0 else 1.0 / len(g))
    return out, gs


# --------------------------------------------------------------------------- #
# 约束裁剪
# --------------------------------------------------------------------------- #
def water_fill(raw: list[float], total: float, cap: float, floor: float) -> list[float]:
    """把归一化权重换算成 risk_pct，同时满足单槽上限与下限。

    顺序很重要：先封顶（上限是硬约束，风控会直接拒单），再砍下限（下限是
    经济性约束，0.2% 的仓位连手续费都盖不住）。每砍掉一个槽位就把它的
    预算还给还在场的槽位，按 raw 比例分，循环到稳定。
    """
    n = len(raw)
    out = [0.0] * n
    if total <= 0 or n == 0:
        return out
    alive = [i for i in range(n) if raw[i] > EPS]
    budget = float(total)

    for _ in range(2 * n + 6):
        if not alive or budget <= EPS:
            break
        s = sum(raw[i] for i in alive)
        if s <= EPS:
            break
        share = {i: budget * raw[i] / s for i in alive}

        capped = [i for i in alive if share[i] > cap + 1e-12]
        if capped:
            for i in capped:
                out[i] = cap
                budget -= cap
                alive.remove(i)
            continue

        tiny = [i for i in alive if share[i] < floor - 1e-12]
        if tiny:
            # 归零，预算不消耗，下一轮在剩下的槽位里重新分
            for i in tiny:
                out[i] = 0.0
                alive.remove(i)
            continue

        for i in alive:
            out[i] = share[i]
        budget = 0.0
        break

    # 极端情况：总预算连每个槽位的下限都盖不住 → 只保留 raw 最大的一个
    if sum(out) <= EPS and n:
        best = max(range(n), key=lambda i: raw[i])
        out[best] = min(total, cap)
    return out


# --------------------------------------------------------------------------- #
# 方案评估
# --------------------------------------------------------------------------- #
def _scheme(
    weights: list[float],
    corr: list[list[float]],
    vol: list[float],
    *,
    total: float = 1.0,
) -> dict[str, Any]:
    """给一套权重打分：组合波动、最大单腿风险贡献、预算加权有效槽位数。

    port_vol 按「相对总预算」算，不归一化 —— 建议方案有时只用掉 2.55%/3.5%
    的预算，归一化会把这个优势抹掉，让「少下注、波动更低」的方案看起来
    和「用满预算」的一样甚至更差。
    """
    n = len(weights)
    s = sum(weights)
    if n == 0 or s <= EPS:
        return {"weights": [0.0] * n, "port_vol": 0.0, "max_contrib": 0.0, "effective": 0.0,
                "contrib": [0.0] * n}

    base = total if total > 0 else s
    w_abs = [v / base for v in weights]     # 占总预算的比例，花不满就小
    wn = [v / s for v in weights]           # 结构比例，用于贡献/分散度

    cov = _cov(corr, vol)
    mrc = [sum(cov[i][j] * w_abs[j] for j in range(n)) for i in range(n)]
    var = sum(w_abs[i] * mrc[i] for i in range(n))
    sd = math.sqrt(var) if var > 0 else 0.0

    mrc_n = [sum(cov[i][j] * wn[j] for j in range(n)) for i in range(n)]
    var_n = sum(wn[i] * mrc_n[i] for i in range(n))
    contrib = [(wn[i] * mrc_n[i] / var_n) if var_n > EPS else 1.0 / n for i in range(n)]

    den = sum(wn[i] * wn[j] * abs(corr[i][j]) for i in range(n) for j in range(n))
    eff = (1.0 / den) if den > EPS else float(n)

    return {
        "weights": [round(v, 6) for v in wn],
        "port_vol": round(sd, 6),
        "max_contrib": round(max(contrib), 4),
        "effective": round(eff, 2),
        "contrib": [round(v, 4) for v in contrib],
    }


def _avg_abs_corr(i: int, corr: list[list[float]]) -> float:
    n = len(corr)
    if n <= 1:
        return 0.0
    vals = [abs(corr[i][j]) for j in range(n) if j != i]
    return sum(vals) / len(vals) if vals else 0.0


# --------------------------------------------------------------------------- #
# 主入口
# --------------------------------------------------------------------------- #
def allocate(
    *,
    labels: list[str],
    corr: list[list[float]],
    vol: list[float],
    current_risk: list[float],
    total_risk: float | None = None,
    cap: float | None = None,
    floor: float = DEFAULT_FLOOR,
    max_total_risk: float = 0.04,
    threshold: float = 0.6,
    edge: list[float] | None = None,
    edge_tilt: float = 0.0,
    group_rho: float = GROUP_RHO,
) -> dict[str, Any]:
    """按相关矩阵反推每个槽位的 risk_pct。

    参数
    ----
    labels        槽位 id，顺序与 corr / vol / current_risk 一致
    corr          收益相关矩阵（N×N，对角线 1）
    vol           每 1% 风险预算的逐桶收益波动
    current_risk  当前各槽位 risk_pct
    total_risk    要分配的总风险；None 表示「不放大」，取 Σcurrent 与
                  max_total_risk 的较小者
    cap           单槽上限；None 取 min(max_total_risk, total_risk)
    floor         单槽下限，低于它归零
    edge          可选的 edge 分数（如夏普），配合 edge_tilt 做倾斜
    edge_tilt     0 = 纯风险平价（默认）；越大越偏向 edge 高的槽位
    """
    n = len(labels)
    if n == 0:
        return {"ok": False, "error": "没有槽位"}

    corr = [[float(corr[i][j]) for j in range(n)] for i in range(n)]
    for i in range(n):
        corr[i][i] = 1.0

    vol = [float(v) if v and v > 0 else 0.0 for v in vol]
    med = sorted(v for v in vol if v > 0)
    fallback = med[len(med) // 2] if med else 1.0
    vol_eff = [v if v > 0 else fallback for v in vol]

    cur = [float(v) if v and v > 0 else 0.0 for v in current_risk]
    sum_cur = sum(cur)
    if total_risk is None or total_risk <= 0:
        total = min(max_total_risk, sum_cur) if sum_cur > 0 else max_total_risk
    else:
        total = float(total_risk)
    total = min(total, max_total_risk) if max_total_risk > 0 else total
    if cap is None or cap <= 0:
        cap = min(max_total_risk, total)
    cap = max(cap, floor)
    # 总预算不可能超过「每条腿都顶格」的量，超出的部分没有地方放
    total = min(total, cap * n)

    # ---- 1. 目标预算（默认等风险贡献） -----------------------------------
    budget = None
    if edge and edge_tilt > 0:
        vals = [float(x or 0.0) for x in edge]
        m = sum(vals) / n
        sd = _std(vals) or 1.0
        z = [(v - m) / sd for v in vals]
        raw_b = [math.exp(max(-3.0, min(3.0, edge_tilt * zi))) for zi in z]
        budget = raw_b

    if budget is not None:
        # edge 倾斜时不再分组：目标本身就是「按质量分预算」，再合并会互相打架
        w = risk_parity(corr, vol_eff, budget)
        gs = [[i] for i in range(n)]
        method = "risk_parity_edge"
        suggested = water_fill(w, total, cap, floor)
    else:
        # 默认：先按正相关分组（同质腿共享一份预算），组间风险平价，组内逆波动。
        # cap_ratio 让「组」也受单槽上限约束：3 条完全重复的腿合成一组后
        # 最多只能拿一条腿的预算，否则加腿等于加倍下注。
        w, gs = grouped_weights(corr, vol_eff, rho=group_rho, cap_ratio=(cap / total) if total > 0 else 1.0)
        method = "grouped_risk_parity"
        # w 之和可能 < 1（组级封顶后预算花不完），先换算成绝对值再兜底裁单槽
        raw = [x * total for x in w]
        suggested = water_fill(raw, sum(raw), cap, floor) if sum(raw) > EPS else [0.0] * n
        # 归一化权重供 capped 判定用（w 本身可能不满 1）
        sw = sum(w)
        w = [x / sw for x in w] if sw > EPS else w

    # ---- 3. 方案对比 ------------------------------------------------------
    # 四个方案必须过同一套 cap/floor，否则比的是「可执行 vs 不可执行」：
    # 逆波动经常把某条腿顶到 2% 以上，实盘风控会直接拒单，那种方案的低波动
    # 是纸面数字，拿来当对照会误导人。
    def _fit(raw: list[float]) -> list[float]:
        # 全被 floor 砍光时退回原始权重，避免 _scheme 拿全 0 算出「零波动」假优解
        fitted = water_fill(raw, total, cap, floor)
        return fitted if sum(fitted) > EPS else raw

    equal = _scheme(_fit([1.0] * n), corr, vol_eff, total=total)
    inv_vol = _scheme(_fit([1.0 / v for v in vol_eff]), corr, vol_eff, total=total)
    rp = _scheme(_fit(risk_parity(corr, vol_eff)), corr, vol_eff, total=total)
    final = _scheme(suggested, corr, vol_eff, total=total) if sum(suggested) > 0 else rp

    slot_group: dict[int, int] = {}
    for gi, g in enumerate(gs):
        for i in g:
            slot_group[i] = gi

    # ---- 4. 逐槽位明细 ---------------------------------------------------
    plan: list[dict[str, Any]] = []
    for i in range(n):
        c = cur[i]
        s = suggested[i]
        scale = (s / c) if c > 0 else 0.0
        ac = _avg_abs_corr(i, corr)
        share = (s / total) if total > 0 else 0.0
        contrib = final["contrib"][i] if i < len(final["contrib"]) else 0.0
        g = gs[slot_group[i]]

        # 降权原因必须说准：是「相关」「波动」还是「撞上限」。
        # 判断用「占总预算的份额 vs 均等份额」，不用「相对当前值」——
        # 用户把 total_risk 调小时所有腿都会缩水，那不是策略判断。
        want = w[i] * total
        capped = want > cap + 1e-9
        rel = (share * n) if n else 1.0

        if s <= EPS:
            verdict = "建议停用：预算低于下限，一手的手续费都盖不住"
        elif capped:
            verdict = f"封顶：按分散度可给 {want:.2%}，但单槽上限是 {cap:.2%}"
        elif len(g) > 1:
            peers = "/".join(labels[j] for j in g if j != i)
            # 组内用「份额」描述，不用「上调/下调」—— 组内 0.99→0.99 也会命中
            # 下调分支，写成「下调」会让人以为预算被砍了
            if rel > 1.1:
                verdict = f"同组：与 {peers} 正相关 ≥ {group_rho:.0%}，预算合并后分得 {s:.2%}"
            elif rel < 0.9:
                verdict = f"同组：与 {peers} 正相关 ≥ {group_rho:.0%}，预算合并后分得 {s:.2%}"
            else:
                verdict = f"同组：与 {peers} 正相关 ≥ {group_rho:.0%}，平分这份预算"
        elif rel > 1.15:
            verdict = f"上调：与其它腿平均相关仅 {ac:.2f}，是独立的一条腿"
        elif rel < 0.87:
            verdict = f"下调：同等 1% 风险下波动 {vol[i]:.2f}，噪音高于其它腿"
        else:
            verdict = "维持：风险贡献已接近均等"

        plan.append(
            {
                "slot": labels[i],
                "current": round(c, 6),
                "suggested": round(s, 6),
                "delta": round(s - c, 6),
                "scale": round(scale, 3),
                "share": round(share, 4),
                "risk_contrib": round(contrib, 4),
                "vol": round(vol[i], 6),
                "avg_abs_corr": round(ac, 3),
                "group": slot_group[i],
                "capped": bool(capped),
                "verdict": verdict,
            }
        )

    # ---- 5. 结论文字 -----------------------------------------------------
    notes: list[str] = []
    pairs: list[tuple[float, int, int]] = []
    for i in range(n):
        for j in range(i + 1, n):
            pairs.append((corr[i][j], i, j))
    pairs.sort(key=lambda x: -abs(x[0]))

    multi = [g for g in gs if len(g) > 1]
    for g in multi:
        ids = "/".join(labels[i] for i in g)
        budget_g = sum(suggested[i] for i in g)
        notes.append(
            f"{ids} 归为同一组（组内正相关 ≥ {group_rho:.0%}），"
            f"共享 {budget_g:.2%} 预算，各 {budget_g / len(g):.2%}"
        )

    if pairs:
        rho, i, j = pairs[0]
        if abs(rho) >= threshold:
            notes.append(
                f"{labels[i]} 与 {labels[j]} 收益相关 {rho:+.2f}，"
                f"预算 {cur[i]:.2%}/{cur[j]:.2%} → {suggested[i]:.2%}/{suggested[j]:.2%}"
                f"，合起来仍只算一条腿"
            )
        elif not multi:
            notes.append(
                f"最高相关是 {labels[i]} 与 {labels[j]} 的 {rho:+.2f}，"
                f"没有两条腿在赌同一件事，不需要分组"
            )

    if n >= 3 and pairs:
        rho, i, j = pairs[-1]
        # -0.01 这种弱负相关不叫对冲，只是碰巧反了一下，说成对冲是误导
        if rho < -0.2:
            notes.append(
                f"{labels[i]} 与 {labels[j]} 负相关 {rho:+.2f}，是对冲腿，风险预算不该和同向腿一样"
            )

    used = sum(suggested)
    if used < total - 1e-9:
        notes.append(
            f"建议合计 {used:.2%} < 可用 {total:.2%}，"
            f"差额是封顶/下限裁剪后没花掉的预算，不要强行加回去"
        )
    else:
        notes.append(f"建议合计 {used:.2%}，与可分配预算一致，总风险敞口没有放大")

    # 组级风险贡献：分组后单条腿贡献 50% 是正常的（它自己就占一组），
    # 只有「某一组吃掉远超均等的份额」才值得报警。
    if len(gs) > 1 and final["contrib"]:
        g_contrib = {gi: sum(final["contrib"][i] for i in g) for gi, g in enumerate(gs)}
        gi_top = max(g_contrib, key=g_contrib.get)
        top_share = g_contrib[gi_top]
        if top_share > 1.0 / len(gs) * 1.6:
            notes.append(
                f"{'/'.join(labels[i] for i in gs[gi_top])} 承担了 {top_share:.0%} 的组合风险"
                f" —— 预算分散了，风险没有分散"
            )

    if any(p["capped"] for p in plan):
        hit = "、".join(p["slot"] for p in plan if p["capped"])
        notes.append(
            f"{hit} 撞到单槽上限 {cap:.2%}，风险贡献不再均等 —— "
            f"上限是硬约束，实盘里超出的部分会被风控直接拒单"
        )

    drop = 0.0
    if equal["port_vol"] > EPS:
        drop = 1.0 - final["port_vol"] / equal["port_vol"]
    if abs(drop) >= 0.02:
        notes.append(
            f"同总预算下组合波动 {final['port_vol']:.4f}，等权是 {equal['port_vol']:.4f}，"
            f"{'降' if drop > 0 else '升'} {abs(drop):.1%}"
        )
    elif abs(equal["max_contrib"] - final["max_contrib"]) < 0.01:
        # 四个方案收敛到同一个解，说明瓶颈不在分配比例上，得说清楚，
        # 否则用户会以为「调了没用」是工具坏了
        notes.append(
            "四个方案在现有约束下几乎相同：瓶颈是单槽上限和波动差异，不是相关性。"
            "想真正分散，得加一条波动特性不同的腿，继续调预算没用"
        )

    return {
        "ok": True,
        "method": method,
        "labels": list(labels),
        "total_risk": round(total, 6),
        "cap": round(cap, 6),
        "floor": round(floor, 6),
        "max_total_risk": round(max_total_risk, 6),
        "edge_tilt": round(float(edge_tilt), 3),
        "plan": plan,
        "groups": [
            {"id": gi, "slots": [labels[i] for i in g], "budget": round(sum(suggested[i] for i in g), 6)}
            for gi, g in enumerate(gs)
        ],
        "schemes": {"equal": equal, "inv_vol": inv_vol, "risk_parity": rp, "suggested": final},
        "improvement": {
            "vs": "equal",
            "port_vol": final["port_vol"],
            "equal_port_vol": equal["port_vol"],
            "rp_port_vol": rp["port_vol"],
            "drop_pct": round(drop, 4),
            "max_contrib": final["max_contrib"],
            "equal_max_contrib": equal["max_contrib"],
            "rp_max_contrib": rp["max_contrib"],
        },
        "effective_slots": final["effective"],
        "worst_case_pct": round(used, 6),
        "corr_clipped": [[round(v, 4) for v in row] for row in corr],
        # 自描述输入：接口层想在「不重跑回测」的前提下改总预算重算，靠的就是这一份
        "inputs": {
            "labels": list(labels),
            "corr": [[round(float(v), 6) for v in row] for row in corr],
            "vol": [round(float(v), 8) for v in vol],
            "current_risk": [round(float(v), 6) for v in cur],
            "edge": [round(float(v), 4) for v in (edge or [])],
        },
        "notes": notes,
    }
