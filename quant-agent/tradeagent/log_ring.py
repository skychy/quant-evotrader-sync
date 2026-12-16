# -*- coding: utf-8 -*-
"""WARNING/ERROR 日志环形缓冲：给 QQ /logs 指令查看最近告警。"""
from __future__ import annotations

import logging
from collections import deque

_RING: deque[str] = deque(maxlen=500)
_installed = False


class _RingHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            if record.levelno < logging.WARNING:
                return
            ts = self.formatter.formatTime(record, "%m-%d %H:%M:%S") if self.formatter \
                else ""
            _RING.append(f"{ts} [{record.levelname}] {record.getMessage()}")
        except Exception:  # noqa: BLE001 - 日志处理不能反过来抛错
            pass


def install_log_ring() -> None:
    """挂载到 root logger（幂等）。"""
    global _installed
    if _installed:
        return
    h = _RingHandler()
    h.setFormatter(logging.Formatter())
    logging.getLogger().addHandler(h)
    _installed = True


def recent(limit: int = 15) -> list[str]:
    """最近 N 行 WARNING/ERROR。"""
    n = max(1, int(limit or 15))
    return list(_RING)[-n:]
