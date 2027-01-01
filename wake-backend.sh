#!/usr/bin/env bash
# 可插拔唤醒后端：被 qq-watch.sh / qq-keeper.sh source，提供 wake/silent 两个函数。
#
# 环境变量 QQ_WAKE_BACKEND 选择后端（默认 muse）：
#   muse    Muse hook 运行时：source "$HATCH_HOOK_RUNTIME"，使用其 wake/silent。
#           若运行时不可用（本地手动运行/模拟测试），退化为 stdout JSON。
#   command 执行 $QQ_WAKE_COMMAND（经 bash -c）。仅 wake 时触发（silent 不触发）；
#           reason/payload 经环境变量 QQ_WAKE_REASON / QQ_WAKE_PAYLOAD 传入，
#           同时 stdin 收到一行 JSON：{"action":"wake","reason":...,"payload":...}
#   stdout  把决策打印为一行 JSON 到 stdout，适合任意 Agent 框架轮询/管道读取：
#           {"action":"wake"|"silent","reason":...,"payload":...}
#
# wake/silent 调用后脚本即退出（每轮至多一个决策），与 Muse hook 语义一致。

_qq_wake_json() {  # $1=action $2=reason $3=payload(JSON 字符串，可空)
  QQ_WAKE_ACTION="$1" QQ_WAKE_REASON="$2" QQ_WAKE_PAYLOAD="${3:-{\}}" python3 -c '
import json, os, sys
try:
    payload = json.loads(os.environ.get("QQ_WAKE_PAYLOAD") or "{}")
except Exception:
    payload = {"raw": os.environ.get("QQ_WAKE_PAYLOAD", "")}
print(json.dumps({"action": os.environ["QQ_WAKE_ACTION"],
                  "reason": os.environ["QQ_WAKE_REASON"],
                  "payload": payload}, ensure_ascii=False))'
}

case "${QQ_WAKE_BACKEND:-muse}" in
  muse)
    if [ -n "${HATCH_HOOK_RUNTIME:-}" ] && [ -r "$HATCH_HOOK_RUNTIME" ]; then
      # shellcheck disable=SC1090
      source "$HATCH_HOOK_RUNTIME"   # 提供 wake/silent
    else
      wake()   { _qq_wake_json wake   "$1" "${2:-{\}}"; exit 0; }
      silent() { _qq_wake_json silent "$1" "${2:-{\}}"; exit 0; }
    fi
    ;;
  command)
    wake() {
      local reason="$1" payload="${2:-{\}}"
      if [ -n "${QQ_WAKE_COMMAND:-}" ]; then
        _qq_wake_json wake "$reason" "$payload" | \
          QQ_WAKE_REASON="$reason" QQ_WAKE_PAYLOAD="$payload" \
          bash -c "$QQ_WAKE_COMMAND" || true
      else
        echo "qq-watch: QQ_WAKE_BACKEND=command 但未设置 QQ_WAKE_COMMAND" >&2
      fi
      exit 0
    }
    silent() { exit 0; }
    ;;
  stdout)
    wake()   { _qq_wake_json wake   "$1" "${2:-{\}}"; exit 0; }
    silent() { _qq_wake_json silent "$1" "${2:-{\}}"; exit 0; }
    ;;
  *)
    echo "qq-watch: 未知 QQ_WAKE_BACKEND=${QQ_WAKE_BACKEND}（应为 muse|command|stdout）" >&2
    exit 2
    ;;
esac
