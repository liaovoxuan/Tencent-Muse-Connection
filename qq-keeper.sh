#!/usr/bin/env bash
# QQ 网关进程恢复检查（dispatch 式，仅文件，未接入现有 dispatch，未启用）。
# 未来启用方式二选一（需 Wong 确认后）：
#   a) 独立 hook 每 2 分钟跑本脚本；
#   b) 在现有 dispatch 节奏里加一段调用（改微信侧文件，需单独批准，第一期不做）。
# 行为：网关心跳新鲜 -> 静默；心跳过期且 QQ_GATEWAY_ENABLED=1 且有凭证 -> 拉起网关；
#       未启用/无凭证 -> 只报告，不启动任何进程。
set -euo pipefail
umask 077

DATA_DIR=${QQ_DATA_DIR:-$HOME/qq-bot-data}
STATE_DIR=${QQ_STATE_DIR:-$HOME/hooks/state}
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
