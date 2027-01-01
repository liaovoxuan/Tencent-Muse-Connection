#!/usr/bin/env python3
"""QQ 机器人模拟测试：mock WebSocket 网关 + mock HTTP API，无真实凭证。
覆盖：Identify/心跳/Resume、4009 重连、断线重连、4915 停连告警、C2C/群入队、
白名单拒绝、去重、附件下载、被动/主动发送、预算超限切换、被动被拒降级、
模糊失败不重复发、幂等键、token 刷新、队列认领/stuck 回收/损坏隔离、keeper 门禁。
"""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import websockets

ROOT = Path(__file__).resolve().parent.parent
_venv_py = ROOT / "venv" / "bin" / "python"
PY = str(_venv_py) if _venv_py.exists() else sys.executable
OWNER = "owner-openid-1"
RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(f"{'PASS' if cond else 'FAIL'}  {name}  {detail}")


# ---------- mock HTTP API ----------
class MockAPI:
    def __init__(self):
        self.requests = []          # (method, path, body)
        self.token_calls = 0
        self.token_expires = 7200
        self.lock = threading.Lock()

    def handler(self):
        api = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, code, obj):
                raw = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                with api.lock:
                    api.requests.append(("GET", self.path, None))
                if self.path == "/files/pic.png":
                    raw = b"\x89PNG-mock-bytes"
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                elif self.path == "/gateway/bot":
                    self._json(200, {"url": api.ws_url, "shards": 1})
                else:
                    self._json(404, {})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")
                with api.lock:
                    api.requests.append(("POST", self.path, body))
                if self.path == "/app/getAppAccessToken":
                    with api.lock:
                        api.token_calls += 1
                        n = api.token_calls
                    assert body["appId"] == "mock-app-id"
                    self._json(200, {"access_token": f"mock-token-{n}",
                                     "expires_in": api.token_expires})
                elif "/users/drop/" in self.path:
                    self.connection.close()  # 模糊失败：不回响应直接断
                elif self.path.endswith("/messages"):
                    if body.get("content") == "reject-passive" and body.get("msg_id"):
                        self._json(400, {"code": 40034128, "message": "passive limit"})
                    else:
                        self._json(200, {"id": f"sent-{len(api.requests)}",
                                         "timestamp": int(time.time())})
                elif self.path.endswith("/files"):
                    self._json(200, {"file_info": "mock-file-info", "ttl": 300})
                else:
                    self._json(404, {})

        return H


# ---------- mock WS 网关（脚本化三条连接） ----------
class MockGateway:
    def __init__(self, api_base):
        self.api_base = api_base
        self.conn_count = 0
        self.seen_ops = []   # (conn, op, d)
        self.done = threading.Event()

    async def handler(self, ws):
        self.conn_count += 1
        conn = self.conn_count
        await ws.send(json.dumps({"op": 10, "d": {"heartbeat_interval": 300}}))
        seq = 0

        async def dispatch(t, d):
            nonlocal seq
            seq += 1
            await ws.send(json.dumps({"op": 0, "s": seq, "t": t, "d": d}))

        async def ack_heartbeats():
            # conn1 的心跳由主流程消费验证；conn2/3 后台自动回 ACK
            try:
                async for raw in ws:
                    m = json.loads(raw)
                    self.seen_ops.append((conn, m["op"], m.get("d")))
                    if m["op"] == 1:
                        await ws.send(json.dumps({"op": 11}))
            except Exception:
                pass

        try:
            if conn == 1:
                msg = json.loads(await asyncio.wait_for(ws.recv(), 10))
                self.seen_ops.append((conn, msg["op"], msg["d"]))
                await dispatch("READY", {"session_id": "sess-1",
                                         "user": {"id": "bot1", "bot": True}})
                await dispatch("C2C_MESSAGE_CREATE", {
                    "id": "m1", "author": {"user_openid": OWNER},
                    "content": "你好 QQ", "timestamp": "2027-01-01T10:00:00+08:00",
                    "attachments": [{"content_type": "image/png",
                                     "filename": "pic.png", "size": 15,
                                     "url": f"{self.api_base}/files/pic.png"}]})
                await dispatch("C2C_MESSAGE_CREATE", {
                    "id": "m-unknown", "author": {"user_openid": "stranger"},
                    "content": "我是陌生人", "timestamp": "2027-01-01T10:00:01+08:00"})
                await dispatch("C2C_MESSAGE_CREATE", {  # 重复投递 m1
                    "id": "m1", "author": {"user_openid": OWNER},
                    "content": "你好 QQ", "timestamp": "2027-01-01T10:00:00+08:00"})
                # 等心跳并回 ACK
                while True:
                    msg = json.loads(await asyncio.wait_for(ws.recv(), 10))
                    self.seen_ops.append((conn, msg["op"], msg.get("d")))
                    if msg["op"] == 1:
                        await ws.send(json.dumps({"op": 11}))
                        break
                await asyncio.sleep(0.3)
                await ws.close(code=4009, reason="session timeout")
            elif conn == 2:
                msg = json.loads(await asyncio.wait_for(ws.recv(), 10))
                self.seen_ops.append((conn, msg["op"], msg["d"]))
                asyncio.create_task(ack_heartbeats())
                await dispatch("RESUMED", "")
                await asyncio.sleep(0.3)
                ws.transport.close()  # 异常断线 1006
            elif conn == 3:
                msg = json.loads(await asyncio.wait_for(ws.recv(), 10))
                self.seen_ops.append((conn, msg["op"], msg["d"]))
                asyncio.create_task(ack_heartbeats())
                await dispatch("RESUMED", "")
                await dispatch("C2C_MESSAGE_CREATE", {
                    "id": "m2", "author": {"user_openid": OWNER},
                    "content": "第二条", "timestamp": "2027-01-01T10:01:00+08:00"})
                await dispatch("GROUP_AT_MESSAGE_CREATE", {
                    "id": "g1", "author": {"member_openid": OWNER},
                    "group_openid": "group-1", "content": "@机器人 群消息",
                    "timestamp": "2027-01-01T10:01:05+08:00"})
                await asyncio.sleep(1.0)
                await ws.close(code=4915, reason="banned")
                self.done.set()
        except Exception as e:
            print(f"mock gateway conn{conn} error: {e}")


def run_cli(env, *args):
    p = subprocess.run([PY, str(ROOT / "qq.py"), *args], env=env,
                       capture_output=True, text=True, timeout=60)
    return p


def main():
    tmp = Path(tempfile.mkdtemp(prefix="qq-mock-"))
    data, state = tmp / "data", tmp / "state"
    (data / "logs").mkdir(parents=True)
    (data / "media").mkdir()
    state.mkdir()
    (data / "owner.json").write_text(json.dumps({"owners": [OWNER]}))

    api = MockAPI()
    http = ThreadingHTTPServer(("127.0.0.1", 0), api.handler())
    http_port = http.server_address[1]
    api_base = f"http://127.0.0.1:{http_port}"
    threading.Thread(target=http.serve_forever, daemon=True).start()

    gw = MockGateway(api_base)
    ws_ready = threading.Event()
    ws_holder = {}

    def run_ws():
        async def serve():
            async with websockets.serve(gw.handler, "127.0.0.1", 0) as server:
                ws_holder["port"] = server.sockets[0].getsockname()[1]
                ws_ready.set()
                await asyncio.Future()
        asyncio.run(serve())

    threading.Thread(target=run_ws, daemon=True).start()
    ws_ready.wait(10)
    ws_url = f"ws://127.0.0.1:{ws_holder['port']}"
    api.ws_url = ws_url

    env = dict(os.environ, QQ_DATA_DIR=str(data), QQ_STATE_DIR=str(state),
               QQ_API_BASE=api_base, QQ_GATEWAY_URL=ws_url,
               QQ_APP_ID="mock-app-id", QQ_APP_SECRET="mock-secret")

    # ---- 网关全链路 ----
    proc = subprocess.Popen([PY, str(ROOT / "qq.py"), "gateway"], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        rc = proc.wait(timeout=60)
    except subprocess.TimeoutExpired:
        proc.kill()
        rc = None
    out = proc.stdout.read() if proc.stdout else ""

    ops = {(c, op) for c, op, _ in gw.seen_ops}
    identify = [d for c, op, d in gw.seen_ops if c == 1 and op == 2]
    check("Identify 发送且 intents 含 C2C(1<<25)",
          identify and identify[0]["intents"] & (1 << 25)
          and identify[0]["token"].startswith("QQBot mock-token"))
    check("心跳 op1 已发送", (1, 1) in ops)
    resumes = [d for c, op, d in gw.seen_ops if op == 6]
    check("4009 后 Resume（session/seq 正确）",
          len(resumes) >= 1 and resumes[0]["session_id"] == "sess-1")
    check("异常断线后再次 Resume 重连", len(resumes) >= 2)
    check("4915 停连且进程退出码=3", rc == 3, f"rc={rc}")
    alert = json.loads((data / "gateway_alert.json").read_text())
    check("4915 告警文件落盘", alert["code"] == 4915)

    pending = json.loads((state / "qq-pending.json").read_text())
    ids = [m["message_id"] for m in pending["messages"]]
    check("入队仅主人消息 m1/m2/g1（未知拒绝+重复去重）",
          ids == ["m1", "m2", "g1"], f"ids={ids}")
    m1 = pending["messages"][0]
    check("批次格式 channel/scene/sender/text/ts",
          m1["channel"] == "qq" and m1["scene"] == "c2c"
          and m1["sender_id"] == OWNER and m1["text"] == "你好 QQ")
    att = m1["attachments"][0]
    check("附件已下载落盘", att["local_path"] and Path(att["local_path"]).exists()
          and Path(att["local_path"]).read_bytes().startswith(b"\x89PNG"))
    unknown = json.loads((data / "unknown_senders.json").read_text())
    check("未知发送者只记录不入队", unknown.get("stranger", {}).get("count") == 1)
    check("群消息 scene/group_id 正确",
          pending["messages"][2]["scene"] == "group"
          and pending["messages"][2]["group_id"] == "group-1")

    # ---- 发送：被动预算 / 超限转主动 / 幂等 ----
    now = str(int(time.time()))
    bodies_before = len([r for r in api.requests if r[1].endswith("/messages")])
    for i in range(4):
        p = run_cli(env, "send", "--to", OWNER, "--text", f"回复{i}",
                    "--msg-id", "m1", "--msg-ts", now, "--key", f"m1-{i}")
        assert json.loads(p.stdout)["passive"] is True, p.stdout + p.stderr
    check("被动回复 4 次均带 msg_id", True)
    p = run_cli(env, "send", "--to", OWNER, "--text", "第5条",
                "--msg-id", "m1", "--msg-ts", now, "--key", "m1-4")
    check("被动预算超限(>4)自动改主动", json.loads(p.stdout)["passive"] is False)
    sent = [r[2] for r in api.requests if r[1].endswith("/messages")][bodies_before:]
    check("msg_seq 递增 1..4", [b.get("msg_seq") for b in sent[:4]] == [1, 2, 3, 4])
    check("主动消息不带 msg_id", "msg_id" not in sent[4])

    n_req = len(api.requests)
    p = run_cli(env, "send", "--to", OWNER, "--text", "重复键",
                "--msg-id", "m1", "--msg-ts", now, "--key", "m1-0")
    check("幂等键重复发送被跳过且无新请求",
          json.loads(p.stdout)["result"] == "duplicate_skipped"
          and len([r for r in api.requests if r[1].endswith("/messages")])
          == len([r for r in api.requests[:n_req] if r[1].endswith("/messages")]))

    p = run_cli(env, "send", "--to", OWNER, "--text", "过期被动",
                "--msg-id", "m-old", "--msg-ts", str(int(time.time()) - 7200),
                "--key", "old-1")
    check("被动窗口过期(>60min)改主动", json.loads(p.stdout)["passive"] is False)

    p = run_cli(env, "send", "--to", OWNER, "--text", "reject-passive",
                "--msg-id", "m2", "--msg-ts", now, "--key", "m2-0")
    r = json.loads(p.stdout)
    check("服务端拒被动(40034128)降级主动成功",
          r["result"] == "ok" and r["passive"] is False)

    # ---- 模糊失败不重复发 ----
    p = run_cli(env, "send", "--to", "drop", "--text", "可能已送达", "--key", "drop-1")
    check("模糊失败记 uncertain", json.loads(p.stdout)["result"] == "uncertain")
    p = run_cli(env, "send", "--to", "drop", "--text", "可能已送达", "--key", "drop-1")
    drop_reqs = [r for r in api.requests if "/users/drop/" in r[1]]
    check("uncertain 后同键不重发（服务端只收到1次）",
          json.loads(p.stdout)["result"] == "duplicate_skipped" and len(drop_reqs) == 1)

    # ---- 富媒体 ----
    p = run_cli(env, "send-media", "--to", OWNER, "--url", f"{api_base}/files/pic.png",
                "--msg-id", "m2", "--msg-ts", now, "--key", "m2-media")
    r = json.loads(p.stdout)
    media_body = [x[2] for x in api.requests if x[1].endswith("/messages")][-1]
    check("富媒体上传+msg_type=7 发送",
          r["result"] == "ok" and media_body["msg_type"] == 7
          and media_body["media"]["file_info"] == "mock-file-info")

    # ---- token 刷新 ----
    (data / "token-cache.json").unlink(missing_ok=True)
    api.token_expires = 100   # 小于提前刷新窗口 120s -> 每次都刷新
    before = api.token_calls
    run_cli(env, "send", "--to", OWNER, "--text", "t1", "--key", "tok-1")
    run_cli(env, "send", "--to", OWNER, "--text", "t2", "--key", "tok-2")
    check("token 临期自动刷新", api.token_calls - before == 2,
          f"calls={api.token_calls - before}")
    (data / "token-cache.json").unlink(missing_ok=True)
    api.token_expires = 7200
    before = api.token_calls
    run_cli(env, "send", "--to", OWNER, "--text", "t3", "--key", "tok-3")
    run_cli(env, "send", "--to", OWNER, "--text", "t4", "--key", "tok-4")
    check("token 缓存复用", api.token_calls - before == 1,
          f"calls={api.token_calls - before}")

    # ---- health ----
    p = run_cli(env, "health")
    h = json.loads(p.stdout)
    check("health 报告完整（告警/队列/白名单）",
          h["owners"] == 1 and h["pending_messages"] == 3
          and "ALERT" in h["verdict"], h["verdict"])

    # ---- qq-watch.sh ----
    watch_env = dict(env)
    p = subprocess.run(["bash", str(ROOT / "qq-watch.sh")], env=watch_env,
                       capture_output=True, text=True)
    check("watch 停连告警优先 wake（每小时一次）",
          "qq_gateway_alert" in p.stdout, p.stdout.strip())
    p = subprocess.run(["bash", str(ROOT / "qq-watch.sh")], env=watch_env,
                       capture_output=True, text=True)
    check("watch 有 pending 时 wake qq_message",
          '"wake"' in p.stdout and "qq_message" in p.stdout, p.stdout.strip())
    os.replace(state / "qq-pending.json", state / "qq-processing.json")  # worker 认领
    p = subprocess.run(["bash", str(ROOT / "qq-watch.sh")], env=watch_env,
                       capture_output=True, text=True)
    check("watch 认领后无新消息 silent", '"silent"' in p.stdout, p.stdout.strip())
    old = time.time() - 700
    os.utime(state / "qq-processing.json", (old, old))
    p = subprocess.run(["bash", str(ROOT / "qq-watch.sh")], env=watch_env,
                       capture_output=True, text=True)
    check("stuck processing 回收为 pending 并 wake",
          (state / "qq-pending.json").exists() and "qq_message" in p.stdout)
    (state / "qq-pending.json").write_text("{broken json")
    p = subprocess.run(["bash", str(ROOT / "qq-watch.sh")], env=watch_env,
                       capture_output=True, text=True)
    check("pending 损坏隔离并 wake",
          "qq_pending_corrupt" in p.stdout
          and list(state.glob("qq-pending.corrupt-*.json")))

    # ---- keeper 门禁 ----
    hb = state / "qq-gateway-heartbeat"
    old = time.time() - 3600
    os.utime(hb, (old, old))
    p = subprocess.run(["bash", str(ROOT / "qq-keeper.sh")], env=env,
                       capture_output=True, text=True)
    check("keeper 未启用时不启动进程", "未启用" in p.stdout)
    p = subprocess.run(["bash", str(ROOT / "qq-keeper.sh")],
                       env=dict(env, QQ_GATEWAY_ENABLED="1"),
                       capture_output=True, text=True)
    check("keeper 有停连告警时不自动拉起", "停连告警" in p.stdout)

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed; tmp={tmp}")
    if failed:
        print("FAILED:", [f[0] for f in failed])
        print("gateway output tail:", out[-2000:])
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
