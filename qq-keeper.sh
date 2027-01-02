#!/usr/bin/env bash
# QQ 网关进程恢复检查。推荐由 systemd timer（qq-keeper.timer）每分钟在 VM 内运行，
# 不依赖外部定时任务或 agent 轮询；hook/cron 只作换机后的首次恢复兜底。
# 行为：网关心跳新鲜 -> 静默；心跳过期且 QQ_GATEWAY_ENABLED=1 且有凭证 -> 拉起网关；
#       未启用/无凭证 -> 只报告，不启动任何进程。
set -euo pipefail
umask 077

DATA_DIR=${QQ_DATA_DIR:-$HOME/qq-bot-data}
STATE_DIR=${QQ_STATE_DIR:-$HOME/hooks/state}
# 自愈 systemd timer：/etc 随 VM 替换丢失时，从数据目录备份恢复每分钟 keeper 定时器，
# 外部唤醒只需成功一次，后续恢复由 VM 内 timer 接管。
if command -v systemctl >/dev/null 2>&1 && [ -f "$DATA_DIR/qq-keeper.timer" ] && [ ! -f /etc/systemd/system/qq-keeper.timer ]; then
  cp "$DATA_DIR/qq-keeper.service" "$DATA_DIR/qq-keeper.timer" /etc/systemd/system/ 2>/dev/null || true
  systemctl daemon-reload 2>/dev/null || true
  systemctl enable --now qq-keeper.timer >/dev/null 2>&1 || true
fi
NOW=$(date +%s)
HB="$STATE_DIR/qq-gateway-heartbeat"
MAX_AGE=${QQ_GATEWAY_MAX_AGE:-180}

age=-1
[ -f "$HB" ] && age=$((NOW - $(stat -c %Y "$HB" 2>/dev/null || echo "$NOW")))
if [ "$age" -ge 0 ] && [ "$age" -lt "$MAX_AGE" ]; then
  exit 0  # 网关活着，静默
fi

if [ "${QQ_GATEWAY_ENABLED:-0}" != "1" ]; then
  echo "qq-keeper: 网关心跳 age=${age}s，但未启用（QQ_GATEWAY_ENABLED!=1），不启动"
  exit 0
fi
if [ -f "$DATA_DIR/gateway_alert.json" ]; then
  echo "qq-keeper: 存在停连告警（4914/4915），不自动拉起，需人工处理"
  exit 0
fi
if [ ! -f "$DATA_DIR/credentials.json" ]; then
  echo "qq-keeper: 无凭证，不启动网关"
  exit 0
fi

# 防重复拉起：pid 文件 + 存活检查
PID_FILE="$DATA_DIR/gateway.pid"
if [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
  echo "qq-keeper: 网关进程仍在（pid $(cat "$PID_FILE")），心跳过期可能卡死，不重复拉起"
  exit 0
fi
mkdir -p "$DATA_DIR/logs"
# 优先 systemd 托管（Restart=always，常驻进程不受 hook 调度压制）；
# /etc 不随 VM 替换保留，unit 丢了从 home 备份恢复（借鉴 wechat-ilink-muse-bridge keeper）。
if command -v systemctl >/dev/null 2>&1 && [ -f "$DATA_DIR/qq-gateway.service" ]; then
  if [ ! -f /etc/systemd/system/qq-gateway.service ]; then
    cp "$DATA_DIR/qq-gateway.service" /etc/systemd/system/qq-gateway.service
    systemctl daemon-reload
    systemctl enable qq-gateway >/dev/null 2>&1 || true
  fi
  if systemctl start qq-gateway 2>/dev/null; then
    sleep 2
    main_pid=$(systemctl show qq-gateway -p MainPID --value 2>/dev/null || echo "")
    [ -n "$main_pid" ] && [ "$main_pid" != "0" ] && echo "$main_pid" >"$PID_FILE"
    echo "qq-keeper: 已用 systemd 拉起 QQ 网关 pid=${main_pid}（心跳 age=${age}s）"
    exit 0
  fi
fi
nohup "$DATA_DIR/venv/bin/python" "$DATA_DIR/qq.py" gateway \
  >>"$DATA_DIR/logs/gateway-stdout.log" 2>&1 &
echo $! >"$PID_FILE"
echo "qq-keeper: 已拉起 QQ 网关 pid=$!（心跳 age=${age}s）"
