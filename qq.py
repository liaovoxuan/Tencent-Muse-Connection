#!/usr/bin/env python3
"""QQ 官方机器人客户端（Muse 双通道接入，QQ 侧）。

单文件薄客户端，模式仿微信 iLink 桥：网关守护进程收事件 -> 白名单/去重 ->
原子写 pending 队列 -> hook 唤醒 worker -> worker 调本脚本 send 回复。
与微信侧完全隔离：独立目录、独立凭证、独立队列、独立白名单。

子命令：
  gateway   WebSocket 网关守护（长连接、自动重连；正式启用前不要常驻）
  send      发送文本（被动回复优先，预算超限/过期自动改主动）
  send-media 发送富媒体（先上传取 file_info 再发）
  health    健康检查（只读）
  owners    查看白名单与未知发送者（只读）

环境变量：
  QQ_DATA_DIR    数据目录（默认 ~/qq-bot-data）
  QQ_STATE_DIR   队列状态目录（默认 ~/hooks/state，与微信同目录但文件名前缀 qq-）
  QQ_API_BASE    OpenAPI 基址（默认 https://api.bot.qq.com，mock 测试可覆盖）
  QQ_GATEWAY_URL 网关地址覆盖（默认调 /gateway/bot 获取；mock 测试用）
  QQ_APP_ID / QQ_APP_SECRET  凭证（优先于 credentials.json；正式环境用文件）
"""
import argparse
import asyncio
import base64
import hashlib
import json
import logging
import logging.handlers
import os
import random
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

# ---------- 路径与常量 ----------

DATA_DIR = Path(os.environ.get("QQ_DATA_DIR", str(Path.home() / "qq-bot-data")))
STATE_DIR = Path(os.environ.get("QQ_STATE_DIR", str(Path.home() / "hooks" / "state")))
API_BASE = os.environ.get("QQ_API_BASE", "https://api.bot.qq.com").rstrip("/")
GATEWAY_URL_OVERRIDE = os.environ.get("QQ_GATEWAY_URL", "")

CREDENTIALS_FILE = DATA_DIR / "credentials.json"   # {"app_id": "...", "app_secret": "..."}，600
TOKEN_CACHE_FILE = DATA_DIR / "token-cache.json"   # access_token 缓存，600
OWNER_FILE = DATA_DIR / "owner.json"               # {"owners": [user_openid, ...]}
UNKNOWN_FILE = DATA_DIR / "unknown_senders.json"
SEEN_FILE = DATA_DIR / "seen_ids.json"
LEDGER_FILE = DATA_DIR / "send_ledger.json"        # 幂等键 -> 发送结果
BUDGET_FILE = DATA_DIR / "passive_budget.json"     # msg_id -> {count, first_ts}
SESSION_FILE = DATA_DIR / "gateway_session.json"   # {session_id, seq}，Resume 用
ALERT_FILE = DATA_DIR / "gateway_alert.json"       # 4914/4915 等停连告警
MEDIA_DIR = DATA_DIR / "media"
LOG_FILE = DATA_DIR / "logs" / "qq.log"
PENDING_FILE = STATE_DIR / "qq-pending.json"
PROCESSING_FILE = STATE_DIR / "qq-processing.json"
HEARTBEAT_FILE = STATE_DIR / "qq-gateway-heartbeat"

INTENT_GROUP_AND_C2C = 1 << 25   # C2C_MESSAGE_CREATE / GROUP_AT_MESSAGE_CREATE 等
INTENT_INTERACTION = 1 << 26
DEFAULT_INTENTS = INTENT_GROUP_AND_C2C | INTENT_INTERACTION

PASSIVE_LIMIT_C2C = 4            # 单聊被动回复次数上限（官方）
PASSIVE_LIMIT_GROUP = 5          # 群聊被动回复次数上限（官方，群主/管理员 50）
PASSIVE_WINDOW_SEC = 60 * 60     # 被动回复有效期 60 分钟（官方）
SEEN_CAP = 5000
TOKEN_REFRESH_AHEAD_SEC = 120    # 过期前 120 秒提前刷新（官方窗口 60 秒，留余量）

# WebSocket 关闭码处理（官方文档）
CLOSE_STOP = {4914, 4915}                    # 已下架/已封禁：停连告警，不重试
CLOSE_RESUME = {4008, 4009}                  # 可 Resume
CLOSE_REIDENTIFY = {4006, 4007}              # session 失效：重新 Identify
# 4900~4913 内部错误：重新 Identify；其余未知码：先 Resume，失败再 Identify


def setup_logging():
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("qq")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    handler = logging.handlers.RotatingFileHandler(
        LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
    console = logging.StreamHandler(sys.stderr)
    console.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(console)
    return logger


LOG = setup_logging()


def log_event(event, **fields):
    rec = {"ts": int(time.time()), "event": event}
    rec.update(fields)
    LOG.info(json.dumps(rec, ensure_ascii=False))


# ---------- 原子文件读写 ----------

def atomic_write_json(path, obj, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return default


# ---------- 凭证与 access_token ----------

class CredentialError(Exception):
    pass


def load_credentials():
    app_id = os.environ.get("QQ_APP_ID", "")
    app_secret = os.environ.get("QQ_APP_SECRET", "")
    if app_id and app_secret:
        return app_id, app_secret
    cred = read_json(CREDENTIALS_FILE, {})
    if cred.get("app_id") and cred.get("app_secret"):
        return cred["app_id"], cred["app_secret"]
    raise CredentialError(
        f"无 QQ 凭证：请先扫码绑定或把 AppID/AppSecret 写入 {CREDENTIALS_FILE}（600）")


def http_json(method, url, body=None, headers=None, timeout=15):
    """返回 (status, parsed_json)。网络层异常向上抛，由调用方区分模糊/明确失败。"""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = {"raw": raw.decode("utf-8", "replace")[:500]}
        return e.code, parsed


class TokenManager:
    def __init__(self):
        self._token = None
        self._expires_at = 0

    def get(self, force_refresh=False):
        now = time.time()
        if not force_refresh:
            if self._token and now < self._expires_at - TOKEN_REFRESH_AHEAD_SEC:
                return self._token
            cache = read_json(TOKEN_CACHE_FILE, {})
            if cache.get("access_token") and now < cache.get("expires_at", 0) - TOKEN_REFRESH_AHEAD_SEC:
                self._token = cache["access_token"]
                self._expires_at = cache["expires_at"]
                return self._token
        app_id, app_secret = load_credentials()
        status, resp = http_json(
            "POST", f"{API_BASE}/app/getAppAccessToken",
            {"appId": app_id, "clientSecret": app_secret})
        if status != 200 or not resp.get("access_token"):
            raise CredentialError(f"获取 access_token 失败 status={status} resp={resp}")
        self._token = resp["access_token"]
        self._expires_at = now + int(resp.get("expires_in", 7200))
        atomic_write_json(TOKEN_CACHE_FILE,
                          {"access_token": self._token, "expires_at": self._expires_at})
        log_event("token_refreshed", expires_in=int(resp.get("expires_in", 7200)))
        return self._token

    def auth_header(self, force_refresh=False):
        return {"Authorization": f"QQBot {self.get(force_refresh)}"}


TOKENS = TokenManager()


def api_call(method, path, body=None, timeout=15):
    """带 token 的 OpenAPI 调用。401 时刷新 token 重试一次（明确失败，可安全重试）。"""
    status, resp = http_json(method, f"{API_BASE}{path}", body, TOKENS.auth_header(), timeout)
    if status == 401:
        status, resp = http_json(method, f"{API_BASE}{path}", body,
                                 TOKENS.auth_header(force_refresh=True), timeout)
    return status, resp


# ---------- 白名单 / 去重 / 队列 ----------

def load_owners():
    return set(read_json(OWNER_FILE, {}).get("owners", []))


def record_unknown(sender_id, scene):
    data = read_json(UNKNOWN_FILE, {})
    rec = data.get(sender_id, {"count": 0, "first_seen": int(time.time()), "scene": scene})
    rec["count"] += 1
    rec["last_seen"] = int(time.time())
    data[sender_id] = rec
    atomic_write_json(UNKNOWN_FILE, data)


def seen_check_and_add(message_id):
    """True=已见过（重复，应丢弃）；False=新消息，已记录。"""
    seen = read_json(SEEN_FILE, [])
    if message_id in seen:
        return True
    seen.append(message_id)
    if len(seen) > SEEN_CAP:
        seen = seen[-SEEN_CAP:]
    atomic_write_json(SEEN_FILE, seen)
    return False


def enqueue(message):
    """把一条消息原子追加进 pending 批次。pending 已存在则合并，不覆盖。"""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    batch = read_json(PENDING_FILE, None)
    if not isinstance(batch, dict) or batch.get("channel") != "qq":
        if PENDING_FILE.exists():
            corrupt = PENDING_FILE.with_name(f"qq-pending.corrupt-{int(time.time())}.json")
            os.replace(PENDING_FILE, corrupt)
            log_event("pending_corrupt_quarantined", file=str(corrupt))
        batch = {"channel": "qq", "messages": []}
    batch["messages"].append(message)
    atomic_write_json(PENDING_FILE, batch)


def download_attachment(att, message_id):
    """附件 URL 会过期，收到立即下载落盘。返回本地路径或 None。"""
    url = att.get("url", "")
    if not url:
        return None
    if url.startswith("//"):
        url = "https:" + url
    elif not url.startswith("http"):
        url = "https://" + url
    name = att.get("filename") or f"{message_id}-{hashlib.md5(url.encode()).hexdigest()[:8]}"
    name = "".join(c for c in name if c.isalnum() or c in "._-") or "attachment"
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    dest = MEDIA_DIR / f"{int(time.time())}-{name}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "muse-qq-bot/1.0"})
        with urllib.request.urlopen(req, timeout=30) as resp, open(dest, "wb") as f:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                f.write(chunk)
        os.chmod(dest, 0o600)
        return str(dest)
    except Exception as e:  # 下载失败不丢消息正文
        log_event("attachment_download_failed", error=str(e), filename=name)
        return None


def handle_event(event_type, d):
    """处理下行事件。返回 True 表示已入队（应唤醒 worker 由 hook 负责）。"""
    if event_type == "C2C_MESSAGE_CREATE":
        scene = "c2c"
        sender_id = (d.get("author") or {}).get("user_openid", "")
        group_id = None
    elif event_type in ("GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"):
        scene = "group"
        sender_id = (d.get("author") or {}).get("member_openid", "")
        group_id = d.get("group_openid")
    else:
        log_event("event_ignored", type=event_type)
        return False

    message_id = d.get("id", "")
    if not message_id or not sender_id:
        log_event("event_malformed", type=event_type)
        return False
    if seen_check_and_add(message_id):
        log_event("message_duplicate_dropped", message_id=message_id)
        return False
    if sender_id not in load_owners():
        record_unknown(sender_id, scene)
        log_event("message_rejected_not_owner", scene=scene, sender_id=sender_id)
        return False

    attachments = []
    for att in d.get("attachments") or []:
        local = download_attachment(att, message_id)
        attachments.append({
            "content_type": att.get("content_type"),
            "filename": att.get("filename"),
            "size": att.get("size"),
            "local_path": local,
        })
    ts_raw = d.get("timestamp", "")
    try:
        ts = int(time.mktime(time.strptime(ts_raw[:19], "%Y-%m-%dT%H:%M:%S")))
    except (ValueError, TypeError):
        ts = int(time.time())
    message = {
        "channel": "qq",
        "scene": scene,
        "message_id": message_id,
        "sender_id": sender_id,
        "group_id": group_id,
        "text": d.get("content", ""),
        "attachments": attachments,
        "ts": ts,
    }
    enqueue(message)
    log_event("message_enqueued", scene=scene, message_id=message_id,
              attachments=len(attachments))
    return True


# ---------- WebSocket 网关 ----------

class GatewayStop(Exception):
    """4914/4915 等不可重试停连。"""


async def gateway_once(url, session):
    """跑一条长连接。返回关闭码；正常断开抛 ConnectionClosed 由上层处理。
    session: dict，可含 session_id/seq（Resume 用），原地更新。"""
    import websockets
    from websockets.exceptions import ConnectionClosed

    token = TOKENS.get()
    async with websockets.connect(url, max_size=8 * 1024 * 1024,
                                      open_timeout=15, close_timeout=5, ping_interval=15, ping_timeout=10) as ws:
        hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
        if hello.get("op") != 10:
            raise RuntimeError(f"期望 Hello(op10)，收到 op={hello.get('op')}")
        interval = (hello.get("d") or {}).get("heartbeat_interval", 45000) / 1000.0

        if session.get("session_id") and session.get("seq") is not None:
            await ws.send(json.dumps({"op": 6, "d": {
                "token": f"QQBot {token}",
                "session_id": session["session_id"],
                "seq": session["seq"],
            }}))
            log_event("gateway_resume_sent", seq=session["seq"])
        else:
            await ws.send(json.dumps({"op": 2, "d": {
                "token": f"QQBot {token}",
                "intents": DEFAULT_INTENTS,
                "shard": [0, 1],
                "properties": {"$os": "linux", "$browser": "muse-qq-bot",
                               "$device": "muse-qq-bot"},
            }}))
            log_event("gateway_identify_sent", intents=DEFAULT_INTENTS)

        state = {"last_ack": time.time(), "seq": session.get("seq")}

        async def heartbeat():
            while True:
                await asyncio.sleep(min(interval, 15))  # 高频心跳保活代理隧道
                if time.time() - state["last_ack"] > interval * 2.5:
                    log_event("gateway_heartbeat_ack_timeout")
                    await asyncio.wait_for(ws.close(code=4000, reason="heartbeat ack timeout"), timeout=5)
                    return
                await asyncio.wait_for(ws.send(json.dumps({"op": 1, "d": state["seq"]})), timeout=10)
                HEARTBEAT_FILE.touch()
                _PROGRESS["ts"] = time.time()

        async def rotate():
            # 主动轮换：代理隧道寿命约 3-6 分钟，提前优雅重连避免被掐
            await asyncio.sleep(100)
            session["_rotate"] = True
            log_event("gateway_proactive_rotate")
            try:
                await asyncio.wait_for(ws.close(code=4000, reason="proactive rotate"), timeout=5)
            except Exception:
                pass

        hb_task = asyncio.create_task(heartbeat())
        rotate_task = asyncio.create_task(rotate())
        try:
            async for raw in ws:
                payload = json.loads(raw)
                op = payload.get("op")
                if payload.get("s") is not None:
                    state["seq"] = payload["s"]
                    session["seq"] = payload["s"]
                STATE_DIR.mkdir(parents=True, exist_ok=True)
                HEARTBEAT_FILE.touch()
                _PROGRESS["ts"] = time.time()
                if op == 11:      # Heartbeat ACK
                    state["last_ack"] = time.time()
                elif op == 7:     # 服务端要求重连 -> Resume
                    log_event("gateway_reconnect_requested")
                    await asyncio.wait_for(ws.close(code=4000, reason="server reconnect"), timeout=5)
                    break
                elif op == 9:     # Invalid Session -> 重新 Identify
                    log_event("gateway_invalid_session")
                    session.clear()
                    await asyncio.wait_for(ws.close(code=4000, reason="invalid session"), timeout=5)
                    break
                elif op == 0:     # Dispatch
                    t, d = payload.get("t"), payload.get("d") or {}
                    if t == "READY":
                        session["session_id"] = d.get("session_id")
                        atomic_write_json(SESSION_FILE, session)
                        log_event("gateway_ready")
                    elif t == "RESUMED":
                        log_event("gateway_resumed")
                    else:
                        # 事件处理（含附件下载）可能阻塞，放线程池
                        await asyncio.wait_for(
                            asyncio.get_event_loop().run_in_executor(
                                None, handle_event, t, d), timeout=60)
                        atomic_write_json(SESSION_FILE, session)
        except ConnectionClosed as e:
            code = e.code or 1006
            log_event("gateway_closed", code=code, reason=str(e.reason)[:200])
            return code
        finally:
            hb_task.cancel()
            rotate_task.cancel()
    return 1000


_PROGRESS = {"ts": time.time()}


def _watchdog():
    """进程级看门狗：事件循环/重连路径卡死超过阈值直接退出，
    交给 systemd Restart=always 或 keeper 拉起新进程。"""
    import threading

    def run():
        while True:
            time.sleep(15)
            if time.time() - _PROGRESS["ts"] > 45:
                log_event("gateway_watchdog_exit",
                          stale_sec=int(time.time() - _PROGRESS["ts"]))
                os._exit(3)

    threading.Thread(target=run, daemon=True, name="qq-watchdog").start()


async def gateway_loop(max_reconnects=None):
    """常驻网关：指数退避重连；4914/4915 停连告警；4006/4007/4900-4913 重 Identify。"""
    session = read_json(SESSION_FILE, {})
    _watchdog()
    attempt = 0
    while True:
        try:
            _PROGRESS["ts"] = time.time()
            log_event("gateway_connect_attempt", attempt=attempt + 1)
            if GATEWAY_URL_OVERRIDE:
                url = GATEWAY_URL_OVERRIDE
            else:
                status, resp = await asyncio.wait_for(
                    asyncio.get_event_loop().run_in_executor(
                        None, api_call, "GET", "/gateway/bot"),
                    timeout=30)
                if status != 200 or not resp.get("url"):
                    raise RuntimeError(f"获取网关地址失败 status={status} resp={resp}")
                url = resp["url"]
            code = await gateway_once(url, session)
            attempt = 0 if code in (1000, 4009) else attempt
        except CredentialError:
            raise
        except Exception as e:
            code = 1006
            log_event("gateway_error", error=str(e)[:300])
        if code in CLOSE_STOP:
            atomic_write_json(ALERT_FILE, {
                "ts": int(time.time()), "code": code,
                "meaning": "机器人已下架(4914)或已封禁(4915)，已停连，需人工处理"})
            log_event("gateway_stopped_alert", code=code)
            raise GatewayStop(f"close code {code}")
        if code in CLOSE_REIDENTIFY or 4900 <= code <= 4913:
            session.clear()
            if SESSION_FILE.exists():
                SESSION_FILE.unlink()
        attempt += 1
        if max_reconnects is not None and attempt > max_reconnects:
            log_event("gateway_max_reconnects_reached", attempts=attempt)
            return
        delay = 0.5 if session.pop('_rotate', None) else min(10, 2 ** min(attempt, 4)) + random.uniform(0, 1)
        log_event("gateway_reconnect_wait", attempt=attempt, delay=round(delay, 1), code=code)
        await asyncio.sleep(delay)


# ---------- 发送 ----------

class SendUncertain(Exception):
    """网络模糊失败：消息可能已送达，绝不盲目重试。"""


def _ledger_get(key):
    return read_json(LEDGER_FILE, {}).get(key)


def _ledger_put(key, record):
    ledger = read_json(LEDGER_FILE, {})
    ledger[key] = record
    if len(ledger) > 2000:  # 限长，保留最近
        ledger = dict(list(ledger.items())[-2000:])
    atomic_write_json(LEDGER_FILE, ledger)


def _passive_decision(msg_id, msg_ts, scene):
    """返回 (use_passive, msg_seq)。预算跟踪落盘，超限/过期改主动。"""
    if not msg_id:
        return False, None
    limit = PASSIVE_LIMIT_GROUP if scene == "group" else PASSIVE_LIMIT_C2C
    if msg_ts and time.time() - msg_ts > PASSIVE_WINDOW_SEC - 30:
        return False, None
    budget = read_json(BUDGET_FILE, {})
    rec = budget.get(msg_id, {"count": 0})
    if rec["count"] >= limit:
        return False, None
    return True, rec["count"] + 1


def _budget_consume(msg_id):
    budget = read_json(BUDGET_FILE, {})
    rec = budget.get(msg_id, {"count": 0})
    rec["count"] += 1
    rec["last_ts"] = int(time.time())
    budget[msg_id] = rec
    # 清理过期预算
    cutoff = time.time() - PASSIVE_WINDOW_SEC * 2
    budget = {k: v for k, v in budget.items() if v.get("last_ts", 0) > cutoff}
    atomic_write_json(BUDGET_FILE, budget)


def send_message(openid, content, scene="c2c", group_id=None, msg_id=None,
                 msg_ts=None, key=None, msg_type=0, media=None):
    """发送一条消息。key=幂等键（批次首条 message_id，多气泡加后缀）。
    返回 dict: {result: ok|uncertain|failed|duplicate_skipped, passive: bool, ...}"""
    if key:
        prev = _ledger_get(key)
        if prev and prev.get("result") in ("ok", "uncertain"):
            log_event("send_duplicate_skipped", key=key, prev=prev.get("result"))
            return {"result": "duplicate_skipped", "prev": prev.get("result")}
    use_passive, msg_seq = _passive_decision(msg_id, msg_ts, scene)
    body = {"msg_type": msg_type}
    if content is not None:
        body["content"] = content
    if media is not None:
        body["media"] = media
    if use_passive:
        body["msg_id"] = msg_id
        body["msg_seq"] = msg_seq
    if scene == "group":
        path = f"/v2/groups/{group_id}/messages"
    else:
        path = f"/v2/users/{openid}/messages"
    try:
        status, resp = api_call("POST", path, body)
    except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as e:
        # 请求可能已到达服务端：记 uncertain，绝不自动重试（防重复发送）
        record = {"result": "uncertain", "ts": int(time.time()), "error": str(e)[:200]}
        if key:
            _ledger_put(key, record)
        log_event("send_uncertain", key=key, error=str(e)[:200])
        return {"result": "uncertain", "passive": use_passive, "error": str(e)}
    if status == 200 and (resp.get("id") or resp.get("msg_id") or "timestamp" in resp):
        if use_passive:
            _budget_consume(msg_id)
        record = {"result": "ok", "ts": int(time.time()), "passive": use_passive,
                  "resp_id": resp.get("id")}
        if key:
            _ledger_put(key, record)
        log_event("send_ok", key=key, passive=use_passive)
        return {"result": "ok", "passive": use_passive, "resp": resp}
    # 明确的业务失败：被动超限类错误自动降级主动再试一次（服务端明确拒绝，未送达）
    err_code = resp.get("code")
    if use_passive and err_code in (40034128, 304082, 304083):
        log_event("send_passive_rejected_fallback_active", code=err_code)
        return send_message(openid, content, scene, group_id, None, None,
                            key, msg_type, media)
    record = {"result": "failed", "ts": int(time.time()), "status": status,
              "code": err_code, "message": str(resp.get("message", ""))[:200]}
    if key:
        _ledger_put(key, record)
    log_event("send_failed", key=key, status=status, code=err_code)
    return {"result": "failed", "passive": use_passive, "status": status, "resp": resp}


def upload_media(openid, file_path=None, file_url=None, file_type=1, scene="c2c",
                 group_id=None):
    """富媒体上传取 file_info。file_type: 1图片 2视频 3语音 4文件（官方）。
    本地文件 ≤5MB 走 base64 直传；大文件分片上传为预留（见 README）。"""
    body = {"file_type": file_type, "srv_send_msg": False}
    if file_url:
        body["url"] = file_url
    elif file_path:
        data = Path(file_path).read_bytes()
        if len(data) > 5 * 1024 * 1024:
            raise ValueError("本地文件 >5MB 需分片上传（预留未实现），请改用 URL 上传")
        body["file_data"] = base64.b64encode(data).decode()
    else:
        raise ValueError("file_path 与 file_url 至少给一个")
    path = (f"/v2/groups/{group_id}/files" if scene == "group"
            else f"/v2/users/{openid}/files")
    status, resp = api_call("POST", path, body, timeout=60)
    if status != 200 or not resp.get("file_info"):
        raise RuntimeError(f"富媒体上传失败 status={status} resp={resp}")
    return resp["file_info"]


# ---------- 健康检查 / CLI ----------

def health():
    now = time.time()
    cred_ok = True
    try:
        load_credentials()
    except CredentialError:
        cred_ok = False
    cache = read_json(TOKEN_CACHE_FILE, {})
    hb_age = None
    if HEARTBEAT_FILE.exists():
        hb_age = int(now - HEARTBEAT_FILE.stat().st_mtime)
    pending = read_json(PENDING_FILE, {})
    processing = read_json(PROCESSING_FILE, {})
    alert = read_json(ALERT_FILE, None)
    verdict = "OK"
    if alert:
        verdict = f"ALERT gateway stopped code={alert.get('code')}"
    elif not cred_ok:
        verdict = "NOT_BOUND（无凭证，等待扫码绑定）"
    elif hb_age is None or hb_age > 180:
        verdict = "GATEWAY_DOWN（心跳过期或网关未运行）"
    return {
        "credentials": "present" if cred_ok else "missing",
        "token_expires_in_sec": (int(cache["expires_at"] - now)
                                 if cache.get("expires_at") else None),
        "gateway_heartbeat_age_sec": hb_age,
        "pending_messages": len(pending.get("messages", [])) if isinstance(pending, dict) else 0,
        "processing_messages": len(processing.get("messages", [])) if isinstance(processing, dict) else 0,
        "owners": len(load_owners()),
        "unknown_senders": len(read_json(UNKNOWN_FILE, {})),
        "alert": alert,
        "verdict": verdict,
    }


def main():
    parser = argparse.ArgumentParser(description="QQ 官方机器人客户端")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("gateway")
    sub.add_parser("health")
    sub.add_parser("owners")
    p_send = sub.add_parser("send")
    p_send.add_argument("--to", required=True, help="user_openid（群聊时为发送者 openid，可填 -）")
    p_send.add_argument("--text", required=True)
    p_send.add_argument("--scene", choices=["c2c", "group"], default="c2c")
    p_send.add_argument("--group-id")
    p_send.add_argument("--msg-id", help="被动回复绑定的入站 message_id")
    p_send.add_argument("--msg-ts", type=int, help="入站消息时间戳（判被动窗口）")
    p_send.add_argument("--key", help="幂等键（批次首条 message_id，多气泡加后缀）")
    p_media = sub.add_parser("send-media")
    p_media.add_argument("--to", required=True)
    p_media.add_argument("--file")
    p_media.add_argument("--url")
    p_media.add_argument("--file-type", type=int, default=1)
    p_media.add_argument("--scene", choices=["c2c", "group"], default="c2c")
    p_media.add_argument("--group-id")
    p_media.add_argument("--msg-id")
    p_media.add_argument("--msg-ts", type=int)
    p_media.add_argument("--key")
    args = parser.parse_args()

    if args.cmd == "gateway":
        try:
            asyncio.run(gateway_loop())
        except GatewayStop as e:
            print(f"网关已停连告警：{e}", file=sys.stderr)
            sys.exit(3)
        except CredentialError as e:
            print(str(e), file=sys.stderr)
            sys.exit(2)
    elif args.cmd == "health":
        print(json.dumps(health(), ensure_ascii=False, indent=2))
    elif args.cmd == "owners":
        print(json.dumps({
            "owners": sorted(load_owners()),
            "unknown_senders": read_json(UNKNOWN_FILE, {}),
        }, ensure_ascii=False, indent=2))
    elif args.cmd == "send":
        result = send_message(args.to, args.text, args.scene, args.group_id,
                              args.msg_id, args.msg_ts, args.key)
        print(json.dumps(result, ensure_ascii=False))
        sys.exit(0 if result["result"] in ("ok", "duplicate_skipped") else 1)
    elif args.cmd == "send-media":
        file_info = upload_media(args.to, args.file, args.url, args.file_type,
                                 args.scene, args.group_id)
        result = send_message(args.to, None, args.scene, args.group_id,
                              args.msg_id, args.msg_ts, args.key,
                              msg_type=7, media={"file_info": file_info})
        print(json.dumps(result, ensure_ascii=False))
        sys.exit(0 if result["result"] in ("ok", "duplicate_skipped") else 1)


if __name__ == "__main__":
    main()
