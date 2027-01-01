#!/usr/bin/env bash
# QQ 官方机器人轮询脚本（仿微信 iLink 桥的 watch 模式）。
# 职责：网关守护进程负责收消息写 qq-pending.json；本脚本每轮（建议 5 秒触发）
# 只做：心跳、队列损坏隔离、stuck 回收、有 pending 时 wake worker。
# 无消息 -> silent。worker 认领方式：原子 mv qq-pending.json qq-processing.json。
#
# 唤醒方式由 QQ_WAKE_BACKEND 选择（muse|command|stdout，默认 muse），
# 见 wake-backend.sh 与 README「唤醒后端」一节。
set -euo pipefail
umask 077

STATE_DIR=${QQ_STATE_DIR:-$HOME/hooks/state}
DATA_DIR=${QQ_DATA_DIR:-$HOME/qq-bot-data}
mkdir -p "$STATE_DIR"
NOW=$(date +%s)
STUCK_SEC=${QQ_STUCK_SEC:-600}

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck disable=SC1091
source "$SCRIPT_DIR/wake-backend.sh"

# 单实例锁
exec 9>"$STATE_DIR/qq-watch.lock"
if ! flock -n 9; then
  exit 0
fi
touch "$STATE_DIR/qq-watch-heartbeat"

PENDING="$STATE_DIR/qq-pending.json"
PROCESSING="$STATE_DIR/qq-processing.json"

# 网关停连告警（4914/4915）：每小时至多报一次
if [ -f "$DATA_DIR/gateway_alert.json" ]; then
  alert_state="$STATE_DIR/qq-alert-reported"
  last=0
  [ -f "$alert_state" ] && last=$(stat -c %Y "$alert_state" 2>/dev/null || echo 0)
  if [ $((NOW - last)) -ge 3600 ]; then
    touch "$alert_state"
    wake "qq_gateway_alert" "$(cat "$DATA_DIR/gateway_alert.json")"
  fi
fi

# stuck 回收：processing 超时未被 worker 清理 -> 回收为 pending（无 pending 时）
# 或保留现场并随 wake 告警（已有新 pending 时不合并，避免覆盖）。
stuck_alert=false
if [ -f "$PROCESSING" ]; then
  mtime=$(stat -c %Y "$PROCESSING" 2>/dev/null || echo "$NOW")
  if [ $((NOW - mtime)) -ge "$STUCK_SEC" ]; then
    if [ ! -f "$PENDING" ]; then
      mv "$PROCESSING" "$PENDING"
    fi
    stuck_alert=true
  fi
fi

# pending 损坏隔离：不可解析时改名保留现场并 wake，绝不静默覆盖
if [ -f "$PENDING" ]; then
  if ! python3 -c "import json,sys; d=json.load(open(sys.argv[1])); assert d.get('channel')=='qq' and d.get('messages')" "$PENDING" 2>/dev/null; then
    mv "$PENDING" "$STATE_DIR/qq-pending.corrupt-$NOW.json"
    wake "qq_pending_corrupt" "{}"
  fi
  count=$(python3 -c "import json,sys; print(len(json.load(open(sys.argv[1]))['messages']))" "$PENDING")
  wake "qq_message" "{\"count\":$count,\"stuck_alert\":$stuck_alert}"
fi

if [ "$stuck_alert" = true ]; then
  wake "qq_stuck" "{}"
fi
silent "no qq messages"
