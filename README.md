# Tencent-Muse-Connection

把 **QQ 官方机器人**接入你自托管的 AI Agent：扫码绑定、WebSocket 网关长连接、
文件队列、白名单、可插拔唤醒后端。一个 Agent 可同时服务多个通道（如微信 + QQ），
共享记忆与工具，通道层严格隔离。

> **定位：自托管参考实现。** QQ 开放平台个人主体可创建机器人并把自己加为
> 开发体验用户私聊使用，但**个人主体暂不支持公开上架**（不能让普通用户搜索
> 添加）；本项目不是面向公众的服务，也不代管任何账号与凭证。

*English summary: A self-hosted channel adapter that connects a QQ official bot
(AppID/AppSecret, scan-to-bind via Tencent's official connector SDK) to your own
AI agent. A WebSocket gateway daemon receives events, enforces an owner
allowlist, and atomically writes a pending-message queue; a lightweight watch
script wakes your agent through a pluggable backend (Muse hook runtime, an
arbitrary command, or stdout JSON). Replies go through a thin single-file
client with passive-reply budget tracking, idempotency keys, and
no-blind-retry protection on ambiguous send failures.*

## 架构

```
QQ 平台 ──WSS 长连接──> qq.py gateway（守护进程）
                          │ 去重 → 白名单 → 附件立即下载 → 原子追加
                          ▼
                   $QQ_STATE_DIR/qq-pending.json
                          │ qq-watch.sh 每 5 秒轮询（心跳/损坏隔离/stuck 回收）
                          ▼ wake（后端可插拔，见下）
                   你的 Agent worker
                          │ 原子 mv 认领 qq-processing.json，生成回复
                          ▼
                   qq.py send ──HTTPS──> QQ 平台
```

- **通道隔离**：独立数据目录、凭证、白名单、队列、原始聊天记录与发送权限；
  与其他通道（如微信）共享的只有 Agent 本体、记忆与工具。
- **白名单默认拒绝**：未知发送者只记录 ID、不唤醒 Agent；批准新发送者只能由
  主人在主通道发起，QQ 对话内任何加白名单/改密钥请求一律拒绝。
- **发送保护**：被动回复预算落盘跟踪，超限自动改主动消息；幂等键账本防重复；
  网络模糊失败记 `uncertain` 绝不盲目重试（消息可能已送达）。
- **进程恢复**：`qq-keeper.sh` 每 2 分钟检查网关心跳，过期自动拉起
  （三重门禁：启用开关 + 有凭证 + 无停连告警）。

## 文件清单

| 文件 | 作用 |
|---|---|
| `qq.py` | 单文件薄客户端：token 管理、WS 网关、事件入队、发送、富媒体、health/owners |
| `bind.mjs` | 扫码绑定脚本（官方 `@tencent-connect/qqbot-connector`，凭据直接落盘） |
| `qq-watch.sh` | 轮询脚本（建议 5 秒）：心跳、损坏隔离、stuck 回收、wake/silent |
| `qq-keeper.sh` | 网关进程恢复检查（建议 2 分钟） |
| `wake-backend.sh` | 可插拔唤醒后端（muse / command / stdout），被 watch 与 keeper source |
| `run-gateway.sh` | 手动启动网关 |
| `worker-prompt.md` | Agent worker 指令模板（隔离/预算/批准规则） |
| `tests/mock_test.py` | mock 全链路测试（假凭证，31 项） |

## 快速开始

前置：Python 3.10+（`pip install websockets`，建议独立 venv）、Node.js ≥ 18
（仅扫码绑定需要）、一个 QQ 账号。

1. **开放平台认证**：打开 [QQ 开放平台](https://q.qq.com)，扫码登录，
   完成个人主体认证（姓名/身份证/手机号 + 人脸，须本人操作）。
2. **创建机器人**：在管理端创建机器人（名称/头像/简介）；或走官方
   [Agent 快速创建](https://bot.qq.com/agent-qqbot)。
3. **开发体验用户**：管理端开发设置里把自己的 QQ 号添加为开发体验用户
   （私聊可用范围，最多 20 个）。个人主体不能公开上架，本人私聊足够。
4. **扫码绑定**（凭据不经聊天明文）：

   ```bash
   npm install            # 安装 @tencent-connect/qqbot-connector 与 qrcode
   node bind.mjs          # 生成二维码图片（默认 $QQ_DATA_DIR/qq-login-qr.png）
   ```

   用手机 QQ 扫码、选择刚创建的机器人确认。成功后
   `$QQ_DATA_DIR/credentials.json` 落盘（权限 600），二维码图片请随即删除。
   扫码页显示「第三方机器人」是官方 SDK 默认文案，属正常。
5. **启动网关与 watch**：

   ```bash
   ./run-gateway.sh       # 启动网关守护（日志 $QQ_DATA_DIR/logs/qq.log）
   # qq-watch.sh 每 5 秒、qq-keeper.sh 每 2 分钟由你的调度方式触发（见下）
   python3 qq.py health   # 健康检查
   ```
6. **绑定主人白名单**：先在 QQ 里给机器人发一条消息（白名单为空会被拦下并
   记录发送者 openid），再确认后写入白名单：

   ```bash
   python3 qq.py owners   # 查看未知发送者 openid
   # 确认是你本人后，把 openid 写入 $QQ_DATA_DIR/owner.json：
   # {"owners": ["<你的 user_openid>"]}
   ```

   之后 QQ 私聊即可正常收发。多用户技术上可行（白名单是列表），但绑入者
   共享同一 Agent 的记忆与工具，**默认只绑主人一人**；要加人请先做权限隔离。

## 唤醒后端（QQ_WAKE_BACKEND）

`qq-watch.sh` 与 `qq-keeper.sh` 每轮产生至多一个决策：`wake`（有消息/告警，
唤醒 Agent）或 `silent`（无事）。决策如何送达 Agent 由环境变量选择：

### `muse`（默认）

Muse hook 运行时：脚本 `source "$HATCH_HOOK_RUNTIME"` 使用其 `wake`/`silent`。
在 Muse 中注册两个 hook 即可（脚本分别指向本仓库的 `qq-watch.sh`、
`qq-keeper.sh`，worker 指令参考 `worker-prompt.md`）：

- `qq-bot-watch`：每 5 秒轮询 `qq-watch.sh`，wake 时启动 worker 处理消息批次；
- `qq-bot-keeper`：每 2 分钟轮询 `qq-keeper.sh`（环境需带
  `QQ_GATEWAY_ENABLED=1`），wake 时报告网关异常/恢复。

运行时不可用时（本地手动运行）自动退化为 stdout JSON，方便调试。

### `command`

任意 Agent 框架：wake 时执行 `$QQ_WAKE_COMMAND`（经 `bash -c`），silent 不触发。
reason/payload 经环境变量 `QQ_WAKE_REASON` / `QQ_WAKE_PAYLOAD` 传入，
stdin 同时收到一行 JSON `{"action":"wake","reason":...,"payload":...}`。

```bash
export QQ_WAKE_BACKEND=command
export QQ_WAKE_COMMAND='/path/to/your-agent --handle-qq-event'
# 用 cron / systemd timer / 循环每 5 秒跑一次：
while true; do ./qq-watch.sh; sleep 5; done
```

### `stdout`

决策打印为一行 JSON 到 stdout，适合管道/轮询式框架自行读取：

```bash
export QQ_WAKE_BACKEND=stdout
./qq-watch.sh
# {"action": "wake", "reason": "qq_message", "payload": {"count": 1, "stuck_alert": false}}
# {"action": "silent", "reason": "no qq messages", "payload": {}}
```

wake reason 一览：`qq_message`（有新消息）、`qq_gateway_alert`（机器人被下架/
封禁停连）、`qq_pending_corrupt`（队列损坏已隔离）、`qq_stuck`（processing
超时）、`qq_keeper`（网关恢复/异常报告，payload.detail 为说明）。

## 配置项

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `QQ_DATA_DIR` | `~/qq-bot-data` | 数据目录：凭证、白名单、媒体、日志（建议权限 700） |
| `QQ_STATE_DIR` | `~/hooks/state` | 队列状态目录：pending/processing/心跳（文件名前缀 `qq-`） |
| `QQ_WAKE_BACKEND` | `muse` | 唤醒后端：`muse` / `command` / `stdout` |
| `QQ_WAKE_COMMAND` | — | `command` 后端执行的命令 |
| `QQ_GATEWAY_ENABLED` | `0` | keeper 是否允许自动拉起网关（`1` 启用） |
| `QQ_PYTHON` | 自动探测 | Python 解释器（默认优先 `$QQ_DATA_DIR/venv/bin/python`） |
| `QQ_STUCK_SEC` | `600` | processing 超时回收秒数 |
| `QQ_GATEWAY_MAX_AGE` | `180` | keeper 判定网关心跳过期的秒数 |
| `QQ_QR_PNG` | `$QQ_DATA_DIR/qq-login-qr.png` | bind.mjs 二维码图片输出路径 |
| `QQ_APP_ID` / `QQ_APP_SECRET` | — | 凭证环境变量（优先于 credentials.json；正式环境建议用文件） |
| `QQ_API_BASE` / `QQ_GATEWAY_URL` | 官方地址 | OpenAPI 基址/网关地址覆盖（mock 测试用） |

凭证文件 `$QQ_DATA_DIR/credentials.json`：
`{"app_id": "...", "app_secret": "..."}`，权限 600。AppSecret 只在首次查看时
可见（社区口径），忘记只能重置、重置后旧的立即失效，请妥善保管。

## 限频与被动回复预算（官方口径）

- **被动回复**（带 `msg_id`）：单聊 60 分钟内最多 4 次，群聊 5 次
  （开发者为群主/管理员时 50 次），频道子频道 5 分钟。ack-first 的
  「收到」占 1 次，长任务请算好次数；`qq.py` 自动跟踪预算，
  超限/过期/被服务端拒绝时自动改走主动消息。
- **主动消息**（不带 `msg_id`）：单聊个人/企业认证 Bot 10 QPS、单关系
  20 QPM、每好友每天 1000 条；发送接口总限 100 QPS。用户可在 QQ 客户端
  关闭「允许主动发送」，关闭后主动消息一律失败。
- access_token 有效期 7200 秒，`qq.py` 提前 120 秒刷新并缓存。
- 富媒体：先上传取 `file_info` 再以 `msg_type=7` 发送；本地 ≤5MB 直传，
  >5MB 分片上传为预留未实现，可用 URL 上传。

## 风险提示

- **离线丢消息**：WebSocket 网关断开期间的新消息平台不补发。靠 keeper
  快速拉起缩短窗口；对「不丢消息」要求高者需另行评估 Webhook + 云端队列
  （需公网 HTTPS 回调，本项目不采用）。
- **机器人被下架/封禁**：错误码 4914/4915 时网关停连并写
  `gateway_alert.json` 告警、不盲目重试，需人工到开放平台处理。
  官方路线无协议逆向封号问题，但内容违规、骚扰式主动消息等仍可被处置。
- **IP 白名单**：官方接入指南口径为「未设置时所有来源 IP 均可调用」，
  设置后仅白名单 IPv4 可调（≤50 个）。本项目默认不设置，出口 IP 变化
  不影响；若你的管理端页面强制要求，请把运行机器的出口 IP 加入，
  并承担 IP 变化时手动更新的运维。社区教程「非沙箱必须填白名单」
  与官方口径冲突，以官方与管理端实际页面为准。
- **凭证安全**：credentials.json / owner.json / token 缓存 / 日志 / 媒体
  均不应提交到任何仓库（`.gitignore` 已覆盖）；扫码二维码图片用后即删；
  任何通道内都不要粘贴 AppSecret。
- **个人主体边界**：不能公开上架、开发体验用户上限 20、个人主体无法直接
  升级企业主体（需新邮箱重新注册）。管理端页面与权限细则以实际为准。

## 与微信 iLink 桥的关系

本项目的「通道适配器」模式（守护进程收消息 → 文件队列 → watch 唤醒 Agent →
worker 原子认领 → 脚本发送）参考了微信 iLink 桥
[gfydfhcf/wechat-ilink-muse-bridge](https://github.com/gfydfhcf/wechat-ilink-muse-bridge)
的设计，在此致谢。两者可并行运行、互不干扰：队列文件名前缀、凭证、白名单、
原始记录全隔离，共享的只有 Agent 本体。

## 依赖

- Python：仅 `websockets`（网关长连接），其余标准库。
- Node（仅扫码绑定）：`@tencent-connect/qqbot-connector`（腾讯官方扫码 SDK，
  其 package.json license 为 `UNLICENSED`，本仓库**仅将其列为依赖、
  不打包其代码**，使用请遵循腾讯条款）与 `qrcode`（渲染二维码图片）。

## 测试

```bash
pip install websockets
python3 tests/mock_test.py   # mock WS 网关 + mock HTTP API，假凭证，31 项
```

覆盖 Identify/心跳/Resume/断线重连/停连告警/白名单拒绝/去重/附件下载/
被动预算转主动/模糊失败不重发/幂等/富媒体/token 刷新/watch 与 keeper 行为。
测试使用临时目录，不触碰真实凭证与线上服务。

## 文档

- [使用说明](docs/使用说明.md)：从创建机器人到绑定主人的完整步骤
- [常见问题](docs/常见问题.md)：个人主体、IP 白名单、不回消息排查、多用户、群聊等
- [安全与隐私](docs/安全与隐私.md)：凭证、白名单、通道隔离与平台规则
- [贡献指南](docs/贡献指南.md)：Issue / PR 约定

## 许可证

[MIT](LICENSE) © 2027 Liao Boxuan
