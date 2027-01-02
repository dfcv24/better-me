# Better Me Brain + Edge 分布式架构与开源部署规范

架构设计稿 v0.2 · 2027-01-02（对齐 `v0.4.10` 已落地实现，承接 [产品定义与设计原则 v0.2](01-product-principles.md) 与 [主脑核心架构基线 v0.3](02-phase1-architecture.md)）

---

## 1. 演进背景与设计铁律

### 1.1 为什么彻底拆分为 Brain 与 Edge

单机桌面形态跑通了第一阶段闭环，但在真实长期使用和通用桌面 Agent 时代暴露出两个根本性的物理矛盾：

1. **“7×24 永远在线的主脑”与“随身笔记本合盖休眠”的矛盾**：Better Me 最具价值的场景之一是本人合盖回家、出差或睡觉时持续推进工作，以及随时在手机或另一台设备上秒回；单跑在随身笔记本上必然合盖断联。
2. **“工作与思考高度分散在多台终端与多个桌面 Agent 中”与“需要唯一统一主记忆”的矛盾**：当用户每天在 MacBook、办公 Windows 电脑上的 Antigravity / Codex / Claude Code、桌面微信以及未来的手机/录音笔之间频繁切换时，大量高价值思考、方案取舍与决策发生在各个终端局部现场。只有将**常驻主脑（Brain）**与**多端随身感官（Edge）**彻底解耦，才能同时做到 7×24 在线、跨工具跨终端统一记忆、且零冲突。

### 1.2 五条架构铁律（面向开源长期演进）

1. **彻底分离，两套独立发行物**：`Better Me Brain`（常驻主脑）与 `Better Me Edge`（随身边缘伴侣）在产品心智、运行依赖、安装包与发版节奏上彻底分离，不做“单机/边缘双人格”的复杂混合客户端。哪怕用户只有一台电脑想单机试用，底层也只需“本机 Brain + 本机 Edge 连 `127.0.0.1`”，全系统永远只有一套架构。
2. **严格单租户（One Brain Per Person）**：每个 Brain 实例只服务 1 个人，物理独占自己的 `workspace/`、密钥与记忆，绝不做多租户共享数据库。团队多人使用时，每人部署各自独立的 Brain 实例（可共用一个无状态 Relay 网关），数据主权 100% 物理隔离。
3. **唯一单写者（Single Writer）**：只有 Brain 持有并写入 `workspace/`（热冷记忆、人脉图谱、`chat_policies.json`、不可变归档、FTS5 索引、Git 快照与 `telemetry/`）。所有 Edge 设备都是无大脑的只读采集 + 本地断网缓存转发器 + 轻量触达端，彻底消除多端写入竞争与 Git 合并冲突。
4. **策略与认知归 Brain，清洗与脱敏归 Edge**：Edge 不运行 LLM、不持有大模型主 Key、不缓存群聊关注策略；Edge 只做确定性的现场采集、高噪声剥离、项目隐私过滤、出境脱敏与系统原生通知展示；Brain 入口统一负责跨设备幂等去重、模型驱动群聊路由（`chat_policy.py`）、图谱合并、入库、实时唤醒与在场感知推送路由。
5. **跨语言极简协议（HTTP + JSON + SSE）**：Brain ↔ Edge 之间只依赖标准 HTTPS/HTTP JSON（含纯出站 SSE 事件流）+ 设备级 Bearer Token，不绑定 Python 序列化或特定操作系统，天然支持 Mac、Windows、Linux 桌面端以及未来的手机 App、快捷指令和独立硬件录音笔接入。

---

## 2. 多平台全景拓扑与职责边界

### 2.1 全景架构图

```text
  ┌─────────────────────┐   ┌─────────────────────┐   ┌─────────────────────┐
  │  Mac Edge (.dmg)    │   │ Windows Edge (.zip) │   │ Android (.apk) / 未来│
  │ · 采集: 微信4.x/Agent│   │ · 采集: 微信4.x/Agent│   │ · Android: SSE推送/  │
  │   Git / SQLite队列   │   │   Git / SQLite队列   │   │   快聊/离线速记/分享 │
  │ · 触达: 原生系统通知 │   │ · 触达: 原生系统通知 │   │ · 规划: iOS 原生 App │
  │   快聊/审批/透明账本 │   │   快聊/审批/透明账本 │   │   与独立硬件录音笔流 │
  │ · 只读 stdio MCP    │   │ · 只读 stdio MCP    │   │                     │
  └──────────┬──────────┘   └──────────┬──────────┘   └──────────┬──────────┘
             │ ▲                       │ ▲                       │ ▲
             │ │                       │ │                       │ │
             └─┼───────────────────────┼─┼───────────────────────┼─┘
               │ 上行采集 (HTTPS JSON) │ │ 下行原生推送/快聊 (SSE + JSON)
               ▼                       │ │
  ┌────────────────────────────────────┴─┴──────────────────────────────────┐
  │                 Better Me Brain（单租户 · 全系统唯一主脑）                │
  │         家庭 Ubuntu 主机  │  家庭 Mac mini  │  Linux 云服务器 (Ubuntu)   │
  ├─────────────────────────────────────────────────────────────────────────┤
  │  [Brain HTTP API (:8790)]  配对/健康 · Ingest · SSE推送/快聊 · Setup页 · Query │
  │  [通道与在场路由]          默认官方 Edge 原生触达（按活跃设备路由 + 离机暂存补推）│
  │                           可选外部 App 通道：飞书 / Telegram / Bark / ntfy / Webhook │
  │  [自动适配插槽]            Docker / systemd / launchd                           │
  │  [现有核心引擎]            信息源连接器 · chat_policy · PeopleGraph ·           │
  │                           1M上下文双线程引擎 · 三层发声 · 三路现实对账 · guard.py │
  │  [唯一状态层]              workspace/ (纯文件 + Git锁快照 + FTS5 + 加密异地灾备)  │
  └────────────────────────────────────┬────────────────────────────────────┘
                                       │ (可选 · 按用户偏好开启，纯出站免穿透)
                                       ▼
                     [用户自选外部 App：飞书 / Telegram / Bark / ntfy / Webhook]
```

### 2.2 职责边界对照表（明确“包含”与“严禁包含”）

| 维度 | **Better Me Brain** | **Better Me Edge** |
|---|---|---|
| **核心定位** | 单租户、7×24 唯一主大脑与个人真理源 | 极致轻量的随身感官采集器 + 默认原生触达端 + 只读 MCP 桥 |
| **包含模块** | `workspace/`、LLM 调度与引擎、云端信息源（如飞书）、`chat_policy` 路由、`PeopleGraph`、FTS5、`guard.py`、Brain HTTP API（含 SSE 推送与快聊）、在场感知通道路由、可选外部 App 通道插件、极薄 Setup & 设备配对页 | 本地采集插件（微信 4.x / 桌面 Agent / 白名单 Git）、噪音剥离器、项目黑白名单、出境正则脱敏、SQLite 断点续传队列、原生系统通知弹窗与轻量快聊/反馈卡片、红绿灯状态体检、stdio MCP Server |
| **明确不含** | macOS 桌面菜单栏壳、`chatvault-mcp` 微信数据库读取、`osascript` 桌面弹窗、多租户混库 | LLM SDK、大模型 API Key、`workspace/`、飞书长连接、群聊策略存储 |
| **更新频率** | 随记忆架构、Prompt 与工具能力高频迭代 | 协议稳定后低频更新，不频繁打扰用户重装桌面端 |

### 2.3 多宿主机与多终端适配矩阵

#### Brain 宿主机矩阵（全部类 POSIX，核心 100% 复用）

| 宿主机类型 | 首选运行方式 | 进程托管 | 外部互联方式 |
|---|---|---|---|
| **家庭 Ubuntu 主机** | Docker Compose（首选）<br>原生 `uv`（极客备选） | Docker `restart: unless-stopped`<br>或 `systemd --user` + linger | EasyTier / Tailscale sidecar（首选），或 `frp` / CF Tunnel |
| **家庭 Mac mini** | 原生 `uv`（首选）或 Docker/OrbStack | 复用现有 macOS `launchd` | EasyTier / Tailscale（首选），或 `frp` / CF Tunnel |
| **Linux 云服务器 (Ubuntu)** | Docker Compose 一键部署 | Docker `restart: unless-stopped` | 自带公网 IP/域名 → Caddy 自动 HTTPS，免穿透 |

#### Edge 终端矩阵

| 终端类型 | 采集能力 | 跨平台复用情况 | 分发形态 |
|---|---|---|---|
| **macOS 电脑** | 微信 4.x 只读（一键 `chatvault-mcp`）、Antigravity / Codex / Claude Code、白名单 Git/文档、只读 stdio MCP | 全部采集与队列 100% 跨平台 | 原生 Swift/AppKit 客户端 `BetterMe-Edge-macos.dmg`（菜单栏常驻 + SHA-256 热更新） |
| **Windows 电脑** | 微信 4.x 只读（一键 `chatvault-mcp`）、Antigravity / Codex / Claude Code、白名单 Git/文档、只读 stdio MCP | 全部采集与队列 100% 跨平台；路径统一走 `Path.home()` 与 `.exe` 自动探测 | 原生 C#/.NET 8 WPF 托盘客户端 `BetterMe-Edge-windows-x64.zip`（含 `install-edge.ps1` + SHA-256 热更新） |
| **Android 手机** | 离线速记、系统 Share Intent 分享、扫码配对（`bm://pair` 深链） | 原生 Kotlin 直连 Protocol v1 HTTP + SSE（零 Google FCM 依赖） | `BetterMe-Edge-android.apk`（前台服务 SSE 推送、通知栏审批、快聊、中英双语） |
| **Linux / 无头环境** | Agent 日志、白名单 Git/文档、只读 stdio MCP | 纯 Python 3.12 零第三方依赖 | CLI `better-me-edge` + `BetterMe-Edge-runtime.zip` 热更新 |
| **规划：iOS / 硬件录音笔** | 线下全天语音转写流（`transcript_chunk`）、语音速记 | 复用同一套 Protocol v1 HTTP JSON 接口，零 Brain 改动 | 当前可通过 iOS 快捷指令直连；远期补齐 iOS 原生轻 App 与录音笔采集器 |

---

## 3. Brain ↔ Edge Protocol v1 规范

协议遵循 **REST + UTF-8 JSON**（允许请求体 `Content-Encoding: gzip` 压缩），所有受保护接口携带 `Authorization: Bearer <device_token>` 与可选 `X-BetterMe-Protocol: 1`。

### 3.1 安全与设备生命周期规范

1. **一次性配对码（Pairing Code）**：
   - Brain 的 Setup 页或 CLI 生成短时配对码（默认 **5 分钟有效**、使用一次立即失效、连续失败 5 次自动作废并触发 IP 限流）。
   - 配对串编码为方便复制/扫码的 URI：`bm://pair?url=<encoded_brain_url>&code=<pair_code>`。
2. **多设备注册表（`workspace/.state/edge_devices.json`）**：
   - 每台 Edge 设备配对成功后获得独立 `device_id`（如 `dev_macbook_a1b2`）与高熵随机 `device_token`（32 字节 Base64URL，前缀 `bme_live_`）。
   - 请求支持携带稳定的 `client_fingerprint`（本机随机生成的持久 UUID），同一台设备重新配对时自动轮换旧 Token 而不产生僵尸设备记录。
   - Brain 侧**仅存储 `device_token` 的 SHA-256 哈希**，绝不明文落盘；记录 `device_name`、`platform`、`capabilities`、`created_at`、`last_seen_at`、`revoked`。
   - 单台设备丢失时在 Brain 侧一键吊销（`revoked: true`），不影响其他在线设备。
3. **传输安全基线**：
   - Brain 默认仅监听回环或指定私有接口（`127.0.0.1:8790` / 虚拟网卡 IP）；
   - 当请求经过公网传输时必须经 HTTPS（Caddy / Cloudflare Tunnel / 反向代理终结 TLS）；Edge 客户端默认在遇到非私有地址（非 `localhost` / RFC1918 / CGNAT `100.64.0.0/10`）的明文 `http://` 时拒绝发送并提示风险。
4. **单请求体积硬限制**：
   - 默认单请求上限 `10 MB`（解压后 `32 MB`），防止异常日志把 Brain 内存打爆。

### 3.2 端点总览

| 方法与路径 | 鉴权 | 用途 | 阶段 |
|---|---|---|---|
| `POST /v1/pair` | 一次性 `pair_code` | 新设备配对，换取专属 `device_token` 并上报初始身份声明 | v1 |
| `GET /v1/health` | 无（基础） / Bearer（完整） | 连通性探测、协议版本协商、Brain 水位与设备活跃心跳更新 | v1 |
| `POST /v1/ingest/chat_batch` | Bearer | 上报结构化聊天批次（群聊/私聊），由 Brain 统一渲染并跑 `chat_policy.py` | v1 |
| `POST /v1/ingest/events` | Bearer | 上报标准化非聊天观察事件（Agent 会话、Git 摘要、录音转写分片、快捷指令速记） | v1 |
| `POST /v1/ingest/contacts` | Bearer | 上报联系人与群成员结构化元数据快照，由 Brain 合入 `PeopleGraph` | v1 |
| `GET /v1/stream` | Bearer | 纯出站 SSE 事件流：Brain 向在线 Edge 实时推送 `outbox` 提醒、多端消红点与 `on_next_chat` 兜里备料计数（支持 `Last-Event-ID` 断线补推） | v1 |
| `POST /v1/chat` | Bearer | Edge 轻量快聊入口：统一路由至 Brain `engine.chat()` 并顺嘴带出 `on_next_chat` 备料 | v1 |
| `POST /v1/outbox/{item_id}/feedback` | Bearer | Edge 通知卡片就地提交反馈（`accept` / `done` / `dismiss` / `defer`），同步闭环并通知其他设备消红点 | v1 |
| `POST /v1/query/search` | Bearer | 只读时间线（FTS5）与记忆检索，供 Edge 本地 MCP 使用 | v1.1（已落地） |
| `POST /v1/query/context` | Bearer | 只读获取活线程、核心原则、冷专题列表与人脉查询，供 Edge 本地 MCP 使用 | v1.1（已落地） |
| `GET /v1/query/overview` | Bearer | 只读获取 Brain 消化进度、热记忆摘要、近期运行日志、群聊策略与 Token 消耗（供桌面端透明化检查器使用） | v1.2（已落地） |
| `GET /v1/edge/latest-release` | Bearer | Brain 代理查询最新 Edge Release 元信息（规避客户端直连 GitHub API 限流或网络问题） | v1.2（已落地） |
| `GET /v1/edge/runtime-bundle` | Bearer | Brain 代理拉取 `BetterMe-Edge-runtime.zip` 与 SHA-256 校验信息，支撑 Edge 热更新 | v1.2（已落地） |

### 3.3 核心端点 Schema 定义

#### (1) `POST /v1/pair` — 设备配对与身份声明
```json
// Request
{
  "pair_code": "8492-K7X9",
  "client_fingerprint": "550e8400-e29b-41d4-a716-446655440000", // 设备本地持久 UUID，重配对时轮换 Token 防僵尸记录
  "device_name": "Alex's MacBook Pro",
  "platform": "macos",          // macos | windows | linux | ios | android
  "edge_version": "0.4.10",
  "capabilities": ["wechat", "agent:antigravity", "agent:codex", "git"],
  "self_identities": [          // 可选：本机探测到的客观本人身份硬事实
    {
      "channel": "wechat",
      "external_id": "wxid_abc123",
      "display_name": "Alex",
      "verified_by": "chatvault_active_wxid"
    }
  ]
}

// Response 200
{
  "protocol_version": 1,
  "device_id": "dev_9f3a1c2e",
  "device_token": "bme_live_...",
  "brain_id": "brain_7c1e2a",
  "accepted_at": "2026-12-31T15:00:00+08:00"
}
```
> **说明**：若后续某台设备重新探测到新的 `self_identities`（例如新开启了微信插件），也可通过 `POST /v1/ingest/contacts` 的 `self_identity` 字段增量刷新，Brain 持久化至 `workspace/.state/edge_identities.json` 并注入系统提示词。

#### (2) `GET /v1/health` — 健康检查与版本协商
```json
// Response 200（带有效 Bearer Token 时返回完整状态；无 Token 仅返回 ok + protocol_version）
{
  "status": "ok",
  "protocol_version": 1,
  "min_edge_protocol": 1,
  "brain_version": "0.4.10",
  "device_id": "dev_9f3a1c2e",
  "inbox_pending": 3,
  "last_wake_at": "2026-12-31T14:55:12+08:00",
  "server_time": "2026-12-31T15:00:00+08:00"
}
```

#### (3) `POST /v1/ingest/chat_batch` — 结构化聊天批次上报
Edge **只传结构化消息**，不拼装 Brain 私有 Markdown 模板，也不判断群聊关注档位；Brain 侧统一格式化、统计客观参与度并交给现有 `chat_policy.route_group_messages`：
```json
// Request
{
  "batch_id": "wechat:12345@chatroom:2026-12-31:sha256_12hex", // 幂等键
  "channel": "wechat",                 // wechat | other_im
  "chat_id": "12345678@chatroom",
  "chat_name": "核心产品讨论群",
  "is_group": true,
  "member_count": 8,
  "is_bootstrap": false,               // true 时 Brain 标记为冷启动批次，按双车道排在实时消息之后
  "sensitivity": "normal",             // normal | private | local_only
  "date_label": "2026-12-31",
  "messages": [
    {
      "msg_id": "s:908123456",         // 原始平台消息唯一 ID，用于跨设备去重
      "ts": "2026-12-31T14:20:05+08:00",
      "sender_id": "wxid_alice",
      "sender_name": "Alice",
      "is_self": false,
      "is_mention_me": true,
      "reply_to": "我: 下周发版时间定了么",
      "text": "@Alex 我们决定推迟到周四"
    }
  ]
}

// Response 200
{
  "batch_id": "wechat:12345@chatroom:2026-12-31:sha256_12hex",
  "status": "accepted",                // accepted | duplicate
  "routing_mode": "inbox",             // inbox | sample | archive_direct | reopen
  "ingested_messages": 1,
  "deduplicated_messages": 0,
  "wake_triggered": true
}
```
> **消息级跨设备去重与冷启动防刷屏机制**：
> 1. **消息级去重（`.state/edge_msg_dedup.db`）**：仅靠文件级指纹无法处理“同一群同一天多次增量同步夹杂部分重叠消息”以及“同一微信号先后在两台设备同步”的场景。Brain 侧对收到的 `messages` 先做逐条去重：有平台全局 `server_id` 时按 `(channel, chat_id, server_id)` 去重；无 `server_id`（仅本地 `local_id`）时回退按 `(channel, chat_id, ts_minute, sender_id, sha256(text))` 去重，过滤后仅将真正新增的消息入库。
> 2. **未定档大群冷启动防重复抽样**：对于未定档（`chat_policies.json` 无记录）的大群冷启动，`POST /v1/ingest/chat_batch` 支持通过可选 `days` 数组按单群一次提交多天分片；同时 Brain 侧对未定档大群维护 `pending_policy_sample` 冷却状态（默认 24 小时或直至模型调用 `set_chat_policy`）——冷却期内同一群的后续冷启动分片全部 0 Token 直落 `archive/YYYY-MM/`，严禁为一个群生成数十份重复探索样本。

#### (4) `POST /v1/ingest/events` — 通用观察事件上报（Agent / Git / 录音转写 / 速记）
支持批量数组，也兼容极简单条结构（便于 iOS 快捷指令等零代码工具调用）：
```json
// Request
{
  "events": [
    {
      "event_id": "evt_antigravity_conv123_slice04", // 确定性幂等 ID
      "kind": "agent_session",        // agent_session | git_activity | doc_change | transcript_chunk | note
      "source": "agent:antigravity",  // 规范命名空间：agent:<tool> | git:<repo> | audio:<app> | mobile:<app>
      "actor": "user",                // 仅允许 user | other | system；严禁冒充 pa
      "timestamp": "2026-12-31T14:35:00+08:00",
      "title": "better-me: Brain 与 Edge 彻底分离架构讨论",
      "sensitivity": "normal",        // normal | private | local_only
      "tags": ["project:better-me", "agent:antigravity"],
      "metadata": {
        "project_name": "better-me",
        "session_id": "conv-00000000-0000-0000-0000-000000000001",
        "files_touched": ["docs/04-brain-edge-architecture.md"]
      },
      "content": "## 会话元数据\n- 工具：Antigravity\n- 项目：better-me\n...\n### 【我】\n...\n### 【Antigravity 结论】\n..."
    }
  ]
}

// 预留手机/录音笔分片转写事件示例（同一接口零改造接入）：
// {
//   "event_id": "evt_rec_20261231_sess01_0003",
//   "kind": "transcript_chunk",
//   "source": "audio:iphone_recorder",
//   "actor": "other",
//   "timestamp": "2026-12-31T16:10:00+08:00",
//   "title": "线下会议录音切片 #3",
//   "metadata": { "session_id": "sess01", "seq": 3, "start_ms": 180000, "end_ms": 240000 },
//   "content": "- [16:10:02] Speaker_A: ...\n- [16:10:15] 我: ..."
// }

// Response 200
{
  "results": [
    { "event_id": "evt_antigravity_conv123_slice04", "status": "accepted", "inbox_path": "inbox/..." }
  ],
  "wake_triggered": true
}
```
> **极简兼容规则**：若请求体顶层不含 `"events"` 数组，而直接包含 `"source"` 与 `"content"`，服务端自动包装为单条 `events` 处理（自动补 `event_id` 哈希与当前时间戳），让 iOS 快捷指令 / Webhook 3 行 JSON 即可直连。

#### (5) `POST /v1/ingest/contacts` — 联系人与群成员图谱快照
```json
// Request
{
  "channel": "wechat",
  "self_identity": {
    "external_id": "wxid_abc123",
    "display_name": "Alex"
  },
  "contacts": [
    {
      "external_id": "wxid_alice",
      "display_name": "Alice",
      "remark": "Alice-产品负责人",
      "aliases": ["小A"],
      "chats": ["核心产品讨论群"],
      "small_chats": ["核心产品讨论群"]
    }
  ]
}

// Response 200
{ "merged": 1, "skipped": 0 }
```

#### (6) `GET /v1/stream`、`POST /v1/chat` & `POST /v1/outbox/{item_id}/feedback` — Edge 原生推送与轻量快聊
让官方 Edge（Mac / Windows / 未来手机）成为零第三方依赖的默认交互端，无需暴露端口：
```text
// GET /v1/stream  (Content-Type: text/event-stream; 支持 Last-Event-ID 重连补推)
id: 1735628400_a1b2
event: outbox_push
data: {"item_id":"ob_01","kind":"reminder","title":"周四评审会前备料已就绪","body":"...","actions":["accept","defer","dismiss"]}

id: 1735628499_c3d4
event: outbox_resolved
data: {"item_id":"ob_01","resolved_by_device":"dev_9f3a1c2e"}   // 其余在线设备收到后自动消除红点/通知

id: 1735628510_e5f6
event: pocket_update
data: {"on_next_chat_count":2}                                  // 菜单栏静默气泡提示兜里备料数，零弹窗
```
```json
// POST /v1/chat  (Edge 轻量快聊)
// Request
{ "text": "周四评审我有哪些待确认的风险？", "session_hint": "edge_quick_chat" }
// Response 200
{ "reply": "...", "consumed_pocket_ids": ["ob_02"], "replied_at": "2026-12-31T15:02:10+08:00" }

// POST /v1/outbox/{item_id}/feedback  (通知卡片就地闭环)
// Request
{ "action": "defer", "note": "明早再提醒", "deliver_after": "2027-01-01T09:00:00+08:00" }
// Response 200
{ "item_id": "ob_01", "status": "pending", "updated": true }
```

#### (7) `POST /v1/query/search`、`POST /v1/query/context` & `GET /v1/query/overview`（只读下行与透明化检查）
- 严格**只读**，严禁外部桌面 Agent 直接写 `memory/`、`threads.md` 或 `outbox/`；
- 查询结果在返回给 Edge 之前，同样遵守 `guard.py` 的敏感度过滤与 `.state/` 物理隔离（默认隐藏 `local_only` 条目并自动脱敏密钥）；
- `GET /v1/query/overview` 向已配对桌面端暴露脱敏后的消化水位、热记忆摘要、近期 `runs`、群聊策略与累计 Token 统计，支撑“导入透明账本 + Brain 摘要检查器”。

### 3.4 错误码与重试语义
- `200 OK`：全部或部分处理完成（含幂等 `duplicate`，客户端均视为成功并移出本地队列）；
- `400 Bad Request` / `413 Payload Too Large` / `422 Unprocessable Entity`：永久性格式错误，Edge 移入死信队列并告警，不无限重试；
- `401 Unauthorized` / `403 Forbidden`：Token 无效或已吊销，Edge 暂停推送并在托盘/菜单栏标红提示“请重新配对”；
- `429 Too Many Requests` / `5xx` / 网络超时：临时错误，Edge 保留在 SQLite 队列中按指数退避（`5s → 15s → 60s → 5m`，上限 `10m`）自动重试。

---

## 4. Brain 端改造设计

Brain 在现有 `src/better_me/` 基础上做 **4 项增量改造**，保持核心引擎极简且向后兼容：

### 4.1 跨平台薄插槽（2 处）
1. **托管服务抽象（`service.py`）**：
   - macOS（Mac mini）：继续复用现有 `launchd` 实现；
   - Linux（家庭/云 Ubuntu）：新增 `systemd --user` 后端（生成 `~/.config/systemd/user/better-me-brain.service`，自动配置 `Restart=always`、`RestartSec=5`，安装时检测并提示/执行 `loginctl enable-linger $USER`）；
   - Docker 内：直接前台运行 `better-me brain`，由 Docker `restart: unless-stopped` 托管。
2. **工具优雅降级（`tools.py`）**：
   - 当 Brain 所在主机未配置本机 `chatvault-mcp` 时，自动不暴露 `search_wechat_messages` / `read_wechat_session` 工具（避免模型调到不可用工具报错）；通过 Edge 冷启动无损沉淀到 `archive/YYYY-MM/` 的微信历史，全部由 Brain 本地的 SQLite FTS5 (`search_workspace`) 无缝检索。

### 4.2 Brain HTTP 服务与即时唤醒（`src/better_me/brain_api.py`）
- 零重框架依赖（沿用 `relay.py` 的标准库 `ThreadingHTTPServer` 风格，避免引入庞大 Web 栈）；
- 随 `better-me brain` 同进程启动后台服务线程，写入 `inbox/` 后立即调用调度器的 `notify_wakeup()`，实现“笔记本刚结束一段 Agent 讨论 / 刚收到微信 → 秒级进入 Brain 实时快车道消化”；
- 跨设备去重：复用并扩展 `src/better_me/ingest.py` 的 `.state/fingerprints.json`（同时索引 `event_id` 与内容指纹），确保任意多台 Edge 重复重传或跨机采集同源消息均为 O(1) 幂等去重。

### 4.3 极薄 Setup & 设备配对页（`http://<brain>:8790/setup`）
定位为**类似路由器后台的“极简运维初始化页”**（不做重型日常 AI 看板）：
1. **模型配置**：下拉预设模型（Gemini / Claude / OpenAI / DeepSeek / Ollama）、填 API Key、一键测连通，原子写入配置；
2. **多设备配对与管理（默认零第三方配置即可开用）**：
   - 一键生成 5 分钟一次性配对码与 `bm://pair?...` 复制串（自动探测本机局域网 IP、EasyTier/Tailscale 虚拟 IP 或配置的外部 HTTPS 域名供勾选）；
   - 列表展示已配对的 Edge 设备、平台、活跃状态与一键吊销按钮；配对首台 Edge 后即可直接接收桌面原生推送与快聊；
3. **可选信息源与外部推送 App 绑定（按需启用）**：
   - **飞书（免 SSH 转发 OAuth）**：解决无头 Linux/云端 Brain 无法打开本地浏览器回调 `http://127.0.0.1:8765/oauth/feishu/callback` 的痛点——用户在新标签页完成飞书确认后，只需把地址栏回调 URL 粘贴回 Setup 页点「完成绑定」，Brain 后台直接用 `code` 换 Token 落盘；
   - **其他可选外部 App**：按需填入 Telegram Bot Token、Bark / ntfy URL 或自定义 Webhook，并选择推送路由策略（`edge_only` / `edge_then_fallback` / `always_external`）；
4. **一键数据迁移导入与加密备份设置**：支持拖拽导入旧单机打包的 `workspace` 迁移包，以及配置定时加密备份（S3/OSS/R2/WebDAV）。

> **Setup 页访问与迁移包安全红线**：
> - **强制一次性初始化令牌**：无论是在公网云服务器还是局域网，首次进入 Setup 页均**必须输入容器/进程启动日志打印的随机 `setup_token`**（彻底杜绝公网云主机被扫描器抢先初始化）；初始化完成后 `setup_token` 立即作废，后续访问强制校验管理员口令 + `HttpOnly`/`SameSite=Strict` Session Cookie（含登录失败限流与 CSRF 校验）。
> - **迁移包解压安全**：导入 `.bm-bundle` 时严格校验防 Zip Slip 路径穿越与符号链接逃逸，仅允许解包至 `workspace/` 合法子目录，解包前自动对现有目录留存回滚快照。

### 4.4 通道无关的推送与交互路由（官方 Edge 优先 + 可选外部 App）

为了彻底摆脱“强绑定飞书”对开源用户的门槛，Brain 将**信息源采集（Input）**与**推送/对话触达（Interaction Channel）**解耦，由统一的 `NotificationRouter` 调度，且所有通道共享同一套三层发声节奏（静默 / `on_next_chat` / `push`）与 24h 自动转 `ignore` 反馈闭环：

1. **默认主通道（零配置、零第三方依赖）— 官方 Edge 原生触达**：
   - **在场感知路由（Presence-Aware Routing）**：Brain 依据各配对 Edge 设备的 SSE 连接与最近活跃心跳，优先将 `push` 推送给当前正在使用的活跃 Edge（如正在工作的 MacBook 或 Windows 电脑）弹系统原生通知，避免多台设备同时狂响；
   - **多端状态同步**：在任意一台设备点击「批准 / 忽略 / 延期」或回复后，Brain 通过 `outbox_resolved` 事件广播其余在线设备自动消红点；
   - **离线暂存与开盖补推**：所有 Edge 离线时（例如笔记本合盖），推送安全暂存于 `outbox/`，一旦任一 Edge 重连 `GET /v1/stream` 立刻补推。
2. **可选外部 App 通道（按用户习惯自选，默认关闭不强制）**：
   - 抽象极薄的 `InteractionChannel` 接口（仅需 `send_push`、`listen_messages`、`send_reply`、`recall_or_update`），按需在 Setup 页启用：
     - **双向 IM 插件（纯出站，免公网 IP）**：飞书 Bot（已落地）、Telegram Bot（免企业审核，支持按钮就地审批 `outbox`，适合全球个人开源用户），以及社区可扩展的钉钉 / 企业微信 / Slack / Discord 插件；
     - **单向手机强提醒插件**：Bark（iOS）/ ntfy / Gotify / 通用 Webhook / 邮件。
   - **灵活投递策略**：支持 `edge_only`（纯官方 Edge，零外部依赖）、`edge_then_fallback`（**推荐**：有活跃桌面 Edge 时只弹桌面；所有桌面 Edge 离线超过 N 分钟时，紧急 `push` 自动转推用户选定的手机/外部 App，填补手机 Edge App 上线前的离机触达窗口）、以及 `always_external`（始终同步推往偏好的 IM）。
3. **内置极简对话兜底（可选）**：Brain Setup 同端口附带轻量受鉴权 Web 对话/收件箱页，供临时在无客户端设备上浏览器应急查看 `outbox` 与 `outputs/`（不做成重型日常看板）。

---

## 5. Edge 端改造设计（`src/better_me_edge/`）

### 5.1 核心分层（极轻、零 LLM 依赖、Mac/Win 跨平台）

```text
  [Edge Collector 插件层]
   ├─ agent_logs   (跨平台：Antigravity / Codex / Claude Code)
   ├─ git_docs     (跨平台：白名单 Git 仓库 commit + 关键文档变更)
   ├─ wechat_macos (跨平台：macOS & Windows 微信 4.x，复用 chatvault-mcp 抽取结构化消息)
   └─ [预留] custom_dir / audio_recorder
           │
           ▼
  [两层硬清洗管道]
   1) 结构降噪器（剥离 ~95% 机器刷屏，按空闲窗口聚合）
   2) 隐私与出境闸门（项目 ignore/local_only/normal + redact_secrets 脱敏）
           │
           ▼
  [SQLite 持久化队列 (~/.better-me-edge/queue.db)]
   · 原子入队 · 断网/合盖自动暂存 · gzip 批量上传 · 指数退避重试 · 死信隔离
           │
           ▼
  [Brain HTTP Client] ──▶ Brain /v1/ingest/*  (上行采集)
                      ◀── Brain /v1/stream    (下行 SSE 原生通知弹窗 / 消红点)
                      ◀─▶ Brain /v1/chat & /v1/outbox/*/feedback (轻量快聊与就地审批)
  [Edge MCP Server]   ◀── Brain /v1/query/*   (标准 stdio MCP，严格只读)
  [Edge IPC Host]     ◀─▶ Native Swift / WPF  (stdio JSON-Lines，零本地端口)
```

### 5.2 各采集器关键工程细则

1. **微信 4.x 采集器（`wechat_macos.py` / `WeChatEdgeCollector` — macOS & Windows 通用）**：
   - 复用跨平台 `chatvault-mcp` CLI（支持 macOS & Windows 微信 4.x，自动探测 `chatvault-mcp.exe` 与处理 CRLF 换行）进行严格只读采集，内置一键配置引导（`chatvault-mcp` 安装、显式退出微信一次性登录提示、影子密钥初始化与首轮同步），自动处理账号尾缀 `_<4hex>` 归一化、本人身份识别与联系人读取；
   - 统一**首次历史同步（可选时间范围，含不限）**与**定期增量同步**（默认 10 分钟，严格在首次初始化同步完成后才放行周期同步，并自动探测新开启的信息源），全程记录可查阅的**全透明导入账本**。
2. **桌面 Agent 会话采集器（`agent_logs` — Mac & Windows 通用）**：
   - **数据源路径**（基于 `Path.home()` 自动跨平台）：
     - **Antigravity（反重力）**：`~/.gemini/antigravity/brain/<conv-id>/.system_generated/logs/transcript.jsonl`（结合同目录产物元信息）；
     - **Codex**：`~/.codex/sessions/YYYY/MM/DD/*.jsonl`；
     - **Claude Code**：`~/.claude/projects/*/*.jsonl`。
   - **增量游标与合盖防丢**：本地 SQLite 记录 `(file_path, inode/file_id, byte_offset, last_mtime)`，按行增量读取并支持文件轮转。**关键约束**：正在等待空闲窗口聚合的草稿切片必须持久化在 SQLite 中，且**仅当聚合切片原子写入 Outbox 队列后才推进 `byte_offset`**——避免笔记本在静默窗口期间突然合盖/重启导致未发对话丢失。
   - **空闲窗口聚合（防碎片化刷屏）**：同一会话有新活动时先在本地聚合缓冲；当该会话**静默达到窗口（默认 8 分钟）**、或累计达到阈值（如 20 轮用户交互 / 40 KB 精华文本）时，打包生成 1 条 `agent_session` 事件入队。
   - **95% 机器噪音硬剥离规范**：
     - **保留**：① 用户原始输入全文（提问、否决、纠偏、拍板）；② Agent 的阶段性文字回复与最终结论（过长单条按头尾摘要截断并保留字数提示）；③ 极简工具动作清单（如 `edit_file(docs/04-brain-edge-architecture.md)`、`run_command(unittest -> exit 0)`）；④ 元数据（工具名、项目目录、分支、时间段）。
     - **丢弃**：`read_file` 吐出的大段源码正文、完整 `grep` 结果列表、长终端构建/测试刷屏日志、原始工具 JSON 参数与模型内部长思考链。
3. **白名单项目变更采集器（`git_docs` — Mac & Windows 通用）**：
   - **默认不开启全盘扫描**，仅扫描用户显式加入白名单的仓库目录；
   - 定时检查 `HEAD` 新增 commit（仅采集 commit hash、作者、时间、commit message、`git show --stat` 变更文件清单），以及可选的文档类路径（如 `docs/**/*.md`）变更摘要；**绝不整仓上传源代码**。

### 5.3 出境隐私与防污染红线

1. **按项目目录三档策略**（存放在 Edge 本地配置 `edge_config.json`）：
   - `ignore`：本地直接跳过，永不采集、永不入队（适用于高保密客户/公司仓库）；
   - `local_only`：可采集但强制打标 `sensitivity: local_only`（若 Brain 运行在云端模型模式下，会被 `guard.py` 硬阻断外发）；
   - `normal`：正常采集并在出境前过本地脱敏。
2. **双保险脱敏**：共享 `better_me_protocol.redact`（抽取并增强自现有 `src/better_me/guard.py` 的 `redact_secrets` 规则，同步新增 **`bme_live_...` Better Me 设备 Token** 与 **PEM 私钥块 `-----BEGIN ... PRIVATE KEY-----`** 脱敏），数据**离开笔记本前**先做一次脱敏，Brain 发往云端模型前再做第二次校验。
3. **防自我污染与口吻隔离**：
   - Agent 会话正文必须显式区隔 `【我】` 与 `【Antigravity】` / `【Codex】`，且 `source` 统一落在 `agent:*` 命名空间，遵循 [01-product-principles.md](01-product-principles.md) 原理三，避免 Brain 将其他 Agent 的建议混淆为本人原则；
   - `src/better_me/voice.py` 的 `sample_my_messages` 显式限定**仅从真实对外 IM 渠道（`feishu*`、`wechat*`）采样口吻**，严禁从 `agent:*`、`git:*` 中采样，杜绝 Brain 把写给编程助手的命令式 prompt 学成对外聊天语气。

---

## 6. 开源零门槛部署与分发方案

面向“不太想折腾代码的用户”，将安装、网络穿透、升级与排障全部收口为确定性体验：

### 6.1 Brain 部署（3 条零代码入口）

1. **Docker Compose 一键部署（家庭 Ubuntu / 云端 Ubuntu / NAS 第一公民）**：
   - GitHub Actions 自动构建并推送多架构镜像（`linux/amd64` + `linux/arm64`）至 GHCR；
   - 镜像内置 `git`（支撑 `workspace/` 自动快照与回滚）并支持非 root `PUID`/`PGID` 映射，避免宿主机挂载目录 `./workspace` 产生 `root:root` 权限污染；挂载卷要求使用支持 POSIX `flock` 的本地文件系统（不推荐 NFSv3/SMB 网络盘）；
   - 提供 `deploy/docker-compose.yml` 与一行引导脚本：
     ```bash
     curl -fsSL https://raw.githubusercontent.com/<org>/better-me/main/deploy/install-brain.sh | bash
     ```
   - 同步提供 **飞牛 fnOS / 群晖 / 绿联 / 1Panel / CasaOS** 现成 Compose 模板与一键云平台部署模板。
2. **网络穿透 Sidecar 插件化（`docker-compose.yml` `--profile` 开关）**：
   - `--profile easytier` / `--profile tailscale`（**家庭主机首选**）：零公网暴露、不用买域名，填一个房间号或 Auth Key 即可与手机/Mac/Windows 组成私有加密局域网；
   - `--profile cloudflare`：填一个 `TUNNEL_TOKEN` 零配置获得公网 HTTPS；
   - `--profile caddy`（**云端 Ubuntu 首选**）：填入域名自动签发 Let's Encrypt HTTPS 证书；
   - `--profile frpc`：国内已有 VPS 用户的开箱模板。
3. **原生安装（家庭 Mac mini 首选 / Ubuntu 极客备选）**：
   - `install-brain.sh --native` 自动装 `uv`、拉齐环境并注册 `launchd`（macOS）或 `systemd --user`（Ubuntu）。

### 6.2 Edge 分发（macOS / Windows / Android 原生客户端 + 热更新包）

- **macOS**：独立原生 Swift/AppKit 客户端 **`Better Me Edge.app`**（`macos/BetterMeEdge.swift`，由 `macos/build_edge_app.py` 编译打包），通过 stdio JSON-Lines IPC（`better-me-edge ipc`）驱动内置的无头 `better_me_edge` 核心（零本地 HTTP 端口、零浏览器标签页）。提供原生菜单栏状态与兜里备料数、原生毛玻璃可点击交互通知、原生 4 Tab 窗口（总览与配对 / 采集与隐私目录选择器 / 快捷对话 / 透明账本与 Brain 摘要）、`bm://` 深链、完全磁盘访问权限一键跳转与 SHA-256 一键热更新，打包发布 **`BetterMe-Edge-macos.dmg`**。
- **Windows**：独立原生 C#/.NET 8 WPF 客户端 **`BetterMeEdge.exe`**（`windows/BetterMeEdge/`），同样通过 stdio JSON-Lines IPC 驱动无头 `better-me-edge.exe` 核心（零本地 HTTP 端口、零浏览器标签页）。提供原生系统托盘、Windows 原生交互式弹窗通知、原生 4 Tab 窗口、开机自启可视化开关、`bm://` 协议注册、用户 `PATH`（供 MCP 使用）与 SHA-256 一键热更新，由 GitHub Actions `windows-latest` 自包含发布 **`BetterMe-Edge-windows-x64.zip`**（内含 `install-edge.ps1`）。
- **Android**：独立原生 Kotlin 客户端 **`BetterMe-Edge-android.apk`**（`android/`），支持系统相机扫 `bm://pair` 二维码直连配对、前台服务长连 SSE 原生推送（零 Google FCM 依赖）、通知栏一键批准/忽略、快聊、离线速记队列、系统 Share Intent 分享与中英双语自适应。
- **热更新核心包（`BetterMe-Edge-runtime.zip`）**：由 `scripts/build_runtime_bundle.py` 构建并附带 `.sha256` 校验文件随每次 GitHub Release 发布，支持 macOS / Windows / Linux Edge 客户端在免重装安装包的前提下完成 SHA-256 校验与看门狗守护的原子热更新（含 Brain 代理兜底）。

### 6.3 红绿灯自检、灾备与平滑迁移

1. **红绿灯自检（`better-me-edge doctor` + 托盘状态面板）**：
   - 直观显示 5 项健康灯：Brain 连通性与延迟（断联超 30 分钟标红提醒，第一时间感知家里停电/断网）、微信权限状态、Antigravity/Codex 目录扫描状态、SQLite 待传队列积压数、最近同步时间；
   - 一键「复制脱敏诊断报告」方便开源社区提交 Issue。
2. **客户端加密异地灾备**：
   - Brain 内置定时备份脚本模板（`restic` / `rclone crypt`），将 `workspace/` 在本地强加密后每日增量备份至 S3 / 阿里云 OSS / Cloudflare R2 / WebDAV；硬件损毁时新机拉镜像解密恢复目录即可 5 分钟原地复活。
3. **旧单机用户一键迁入 Brain + Edge**：
   - 提供 `better-me export-bundle`（将旧 `workspace/` 打包加密）→ 在新 Brain Setup 页导入 → 笔记本装 `Better Me Edge` 贴配对码，记忆、图谱与飞书授权无缝续接。

---

## 7. 仓库目录拆分与分阶段实施路线

### 7.1 单仓 Monorepo 分层结构（独立依赖，独立发版）

```text
better-me/
├─ src/
│  ├─ better_me_protocol/    # 零重依赖：Protocol v1 Schema、错误码、共享 redact 脱敏规则、Release 解析
│  ├─ better_me/             # Brain 核心：engine、workspace、brain_api、setup_ui、channels、relay、systemd/launchd
│  └─ better_me_edge/        # Edge 核心：极轻依赖（无 LLM/飞书），collectors/、queue、client、ipc、updater、mcp_server
├─ macos/                    # Better Me Edge.app 原生 Swift/AppKit 客户端（及旧单机 BetterMeMenuBar.swift 兼容壳）
├─ windows/                  # BetterMeEdge 原生 C#/.NET 8 WPF 客户端与 install-edge.ps1
├─ android/                  # BetterMe Edge 原生 Kotlin Android 客户端（SSE 推送、快聊、离线队列、Share Intent）
├─ deploy/                   # Dockerfile、docker-compose.yml（含网络 sidecar）、install-brain.sh、backup-workspace.sh
├─ scripts/                  # build_runtime_bundle.py（Edge SHA-256 热更新核心包构建）
├─ tests/                    # 零依赖全套单元测试（193 项：协议/Brain API/Edge/热更新/跨平台/引擎/安全回归）
└─ docs/
   ├─ 01-product-principles.md
   ├─ 02-phase1-architecture.md
   ├─ 03-feishu-setup.md
   ├─ 04-brain-edge-architecture.md
   ├─ advanced-deploy.md
   └─ openapi.yaml
```

> `pyproject.toml` 拆分可选依赖组：`[brain]`（含飞书 SDK）、`[edge]`（零额外依赖），确保 Docker 镜像和桌面 Edge 安装包各自最小化。

### 7.2 实施进度与下一阶段路线

> **截至 `v0.4.10` 状态**：下表 Phase 1–4 核心交付均已落地发布（含超前补齐的 Android 原生 App、Edge SHA-256 热更新与全透明导入账本）；旧单机 `better-me daemon` 与 `Better Me.app` 仍保持过渡期兼容。

| 阶段 | 状态 | 核心交付 |
|---|---|---|
| **Phase 1：协议层 + Brain 跨平台与 API** | **已落地** | `better_me_protocol`、`brain_api.py`（配对/设备表/3 个 Ingest 端点/SSE 推送流/快聊与反馈/实时唤醒）、在场感知推送路由、`service.py` Linux `systemd`、`voice.py` IM 渠道采样隔离 |
| **Phase 2：Edge 核心、三大采集器与原生通知** | **已落地** | `better_me_edge`（SQLite 队列 + `wechat_macos`[macOS & Windows 微信 4.x 一键配置] + `agent_logs`[Antigravity/Codex/Claude Code] + `git_docs` + 出境脱敏与项目黑白名单 + SSE 接收原生通知与反馈回传） |
| **Phase 3：开源零门槛部署与外部 App 插件** | **已落地** | Brain 3 步线性 Setup 向导（`?token=` 自动填充、离线 SVG 二维码、免 SSH 飞书 OAuth、可选 Telegram/Bark/ntfy/Webhook 外部推送）、多架构 `Dockerfile`、`docker-compose.yml`（EasyTier/Tailscale/Caddy/CF Tunnel/frpc profile）、`install-brain.sh` |
| **Phase 4：多端原生客户端、热更新与只读 MCP** | **已落地** | macOS 原生 Swift 客户端（`BetterMe-Edge-macos.dmg`）、Windows 原生 WPF 客户端（`BetterMe-Edge-windows-x64.zip`）、Android 原生 Kotlin 客户端（`BetterMe-Edge-android.apk`）、SHA-256 热更新（`BetterMe-Edge-runtime.zip`）、Brain `/v1/query/*` 与 `better-me-edge mcp`、透明导入账本与 Brain 摘要检查器 |

#### 下一步演进（v0.5+）
1. **线下语音与独立录音笔输入**：落地针对 `transcript_chunk` 的持续语音转写采集器，补齐第一性原理中的第三路核心信息源；
2. **长期自用验收与模块收敛**：基于真实 `telemetry/` 数据持续验证免维护红线与 `threads.md` 轻装收敛，逐步下线旧单机壳并按职责拆分超大核心文件；
3. **iOS 原生客户端与 Phase 3 演进**：补齐 iOS 轻量 Edge App，并在样本充足后验证轻量本地个人注意力门控（Salience）与白名单 `A3` 受控代理。
