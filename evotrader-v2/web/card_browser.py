"""设置页经验卡浏览：只读、按市场周期和来源分页。"""
from __future__ import annotations

from math import isfinite

from sim import cards, config as C

PAGE_SIZE = 8


def _result_r(card: dict) -> float | None:
    result = card.get("result")
    if not isinstance(result, dict):
        return None
    value = cards.selection_score(card)
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value) else None


def _text(value, limit=4000) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _preview(card: dict) -> dict:
    decision = card.get("decision")
    result = card.get("result")
    return {
        "id": _text(card.get("card_id"), 160),
        "symbol": _text(card.get("symbol"), 64),
        "action": _text(decision.get("action"), 40) if isinstance(decision, dict) else "",
        "side": _text(decision.get("side"), 12) if isinstance(decision, dict) else "",
        "outcome": _text(result.get("outcome"), 100) if isinstance(result, dict) else "",
        "r": result.get('R') if isinstance(result, dict) else None,
        "credit_R": cards.action_credit(card),
        "reaction": card.get('reaction'),
        **{key: _text(card.get(key)) for key in ("reason", "zone_text", "zone_reason", "after")},
    }


def browse_cards(source: str, cycle: str, page: int) -> dict:
    # 回测卡和实盘卡已合并到同一个卡库，不再区分来源；source 参数保留仅为兼容旧调用。
    rows = []
    selected = []
    for name in C.CYCLES:
        items = [c for c in cards.load_cards(name) if isinstance(c, dict)]
        returns = [_result_r(c) for c in items]
        wins = sum(r is not None and r > C.CARD_WIN_R for r in returns)
        losses = sum(r is not None and r < C.CARD_LOSS_R for r in returns)
        rows.append({"cycle": name, "total": len(items), "wins": wins, "losses": losses,
                     "other": len(items) - wins - losses})
        if name == cycle:
            selected = items
    pages = max(1, (len(selected) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages)
    offset = (page - 1) * PAGE_SIZE
    return {"cycles": rows, "page": page, "pages": pages,
            "cards": [_preview(c) for c in selected[::-1][offset:offset + PAGE_SIZE]]}
