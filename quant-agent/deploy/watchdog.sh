#!/bin/bash
# 心跳看门狗：检测 trade-agent 是否假死（进程在但 tick 卡住）
# heartbeat 由引擎每个 tick 更新（poll_interval=3s）。
# 阈值 60s：正常 3s 更新，60s 未更新 = 假死，强制重启。
HEARTBEAT=/opt/quant-agent/data/heartbeat
STALE_AFTER=60
LOG=/var/log/trade-agent-watchdog.log

now=$(date +%s)
if [ ! -f "$HEARTBEAT" ]; then
    echo "$(date '+%F %T') heartbeat 文件不存在，重启 trade-agent" >> "$LOG"
    systemctl restart trade-agent
    exit 0
fi

hb=$(stat -c %Y "$HEARTBEAT" 2>/dev/null || echo 0)
age=$((now - hb))

# 服务必须 active 才检查心跳；服务没跑交给 systemd Restart=always
if ! systemctl is-active --quiet trade-agent; then
    echo "$(date '+%F %T') 服务未运行，尝试启动" >> "$LOG"
    systemctl start trade-agent
    exit 0
fi

if [ "$age" -gt "$STALE_AFTER" ]; then
    echo "$(date '+%F %T') 心跳超 ${age}s 未更新（阈值 ${STALE_AFTER}s），判定假死，重启" >> "$LOG"
    systemctl restart trade-agent
fi
