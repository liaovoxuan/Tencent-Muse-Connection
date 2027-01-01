#!/usr/bin/env bash
# 手动启动 QQ 网关（扫码绑定完成、确认启用后使用）。
set -euo pipefail
umask 077
DATA_DIR=${QQ_DATA_DIR:-$HOME/qq-bot-data}
SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
if [ ! -f "$DATA_DIR/credentials.json" ]; then
  echo "无凭证：请先完成扫码绑定（见 README）" >&2
  exit 2
fi
PYTHON=${QQ_PYTHON:-}
[ -z "$PYTHON" ] && [ -x "$DATA_DIR/venv/bin/python" ] && PYTHON="$DATA_DIR/venv/bin/python"
[ -z "$PYTHON" ] && PYTHON=python3
QQ_PY="$SCRIPT_DIR/qq.py"
[ -f "$QQ_PY" ] || QQ_PY="$DATA_DIR/qq.py"
mkdir -p "$DATA_DIR/logs"
nohup "$PYTHON" "$QQ_PY" gateway >>"$DATA_DIR/logs/gateway-stdout.log" 2>&1 &
echo $! >"$DATA_DIR/gateway.pid"
echo "QQ 网关已启动 pid=$!，日志 $DATA_DIR/logs/qq.log"
