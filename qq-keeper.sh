#!/usr/bin/env bash
# QQ 网关进程恢复检查（建议每 2 分钟跑一次：Muse hook / cron / systemd timer 均可）。
# 行为：网关心跳新鲜 -> silent；心跳过期且 QQ_GATEWAY_ENABLED=1 且有凭证且无
#       停连告警 -> 拉起网关并 wake 报告；未启用/无凭证/有告警 -> 只 wake 报告，
#       不启动任何进程。
# 唤醒方式由 QQ_WAKE_BACKEND 选择（muse|command|stdout，默认 muse），
# 见 wake-backend.sh 与 README「唤醒后端」一节。
set -euo pipefail
umask 077

DATA_DIR=${QQ_DATA_DIR:-$HOME/qq-bot-data}
STATE_DIR=${QQ_STATE_DIR:-$HOME/hooks/state}
SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck disable=SC1091
source "$SCRIPT_DIR/wake-backend.sh"

NOW=$(date +%s)
HB="$STATE_DIR/qq-gateway-heartbeat"
MAX_AGE=${QQ_GATEWAY_MAX_AGE:-180}

# 报告统一走 wake，detail 经 python 安全编码为 JSON（避免引号/中文转义问题）
report() {
  local payload
  payload=$(QQ_KEEPER_DETAIL="$1" python3 -c '
import json, os
print(json.dumps({"detail": os.environ["QQ_KEEPER_DETAIL"]}, ensure_ascii=False))')
  wake "qq_keeper" "$payload"
}

age=-1
[ -f "$HB" ] && age=$((NOW - $(stat -c %Y "$HB" 2>/dev/null || echo "$NOW")))
if [ "$age" -ge 0 ] && [ "$age" -lt "$MAX_AGE" ]; then
  silent "qq gateway healthy"   # 网关活着
fi

if [ "${QQ_GATEWAY_ENABLED:-0}" != "1" ]; then
  report "qq-keeper: 网关心跳 age=${age}s，但未启用（QQ_GATEWAY_ENABLED!=1），不启动"
fi
if [ -f "$DATA_DIR/gateway_alert.json" ]; then
  report "qq-keeper: 存在停连告警（4914/4915），不自动拉起，需人工处理"
fi
if [ ! -f "$DATA_DIR/credentials.json" ]; then
  report "qq-keeper: 无凭证，不启动网关"
fi

# 防重复拉起：pid 文件 + 存活检查
PID_FILE="$DATA_DIR/gateway.pid"
if [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
  report "qq-keeper: 网关进程仍在（pid $(cat "$PID_FILE")），心跳过期可能卡死，不重复拉起"
fi

PYTHON=${QQ_PYTHON:-}
[ -z "$PYTHON" ] && [ -x "$DATA_DIR/venv/bin/python" ] && PYTHON="$DATA_DIR/venv/bin/python"
[ -z "$PYTHON" ] && PYTHON=python3
QQ_PY="$SCRIPT_DIR/qq.py"
[ -f "$QQ_PY" ] || QQ_PY="$DATA_DIR/qq.py"

mkdir -p "$DATA_DIR/logs"
nohup "$PYTHON" "$QQ_PY" gateway >>"$DATA_DIR/logs/gateway-stdout.log" 2>&1 &
echo $! >"$PID_FILE"
report "qq-keeper: 已拉起 QQ 网关 pid=$!（心跳 age=${age}s）"
