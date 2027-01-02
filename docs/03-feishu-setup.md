# 飞书信息源与双向通知绑定指南

Better Me 通过**企业自建应用 + 用户 OAuth（`user_access_token` + `offline_access` 自动续期）**读取你本人视角的聊天、日历、云文档与妙记，并通过**应用机器人（`tenant_access_token`）**实现 `outbox/` 推送与飞书私聊秒级双向对话（全程本地运行，无需公网域名或内网穿透）。

> **如果你是团队成员，管理员已经部署好共享 Relay 网关**：直接跳过第一步，看文末「第三步 · 团队成员一键接入」即可（无需创建飞书应用，也不需要 `FEISHU_APP_SECRET`）。

---

## 第一步：在飞书开放平台创建自建应用（约 3 分钟）

1. 打开 [飞书开发者后台](https://open.feishu.cn/app) → 点击 **创建企业自建应用**（名称可填 `Better Me`）。
2. 在左侧 **添加应用能力** → 开启 **机器人（Bot）**（用于接收 Better Me 的 `outbox/` 推送和你在飞书直接私聊对话）。
3. 在左侧 **安全设置 → 重定向 URL** 中添加：
   ```text
   http://127.0.0.1:8765/oauth/feishu/callback
   ```
   并确认「刷新 `user_access_token`」开关处于开启状态（默认开启）。
4. 在左侧 **权限管理**，搜索并开通以下权限（均可在后台批量勾选后申请发布）：

| 能力模块 | 权限 Scope 标识 | 用途 |
|---|---|---|
| 基础与续期 | `offline_access`（持续访问已授权的数据，**需在权限管理中显式开通**）<br>`contact:user.base:readonly` | 自动刷新 Token、识别你本人的 `open_id` |
| 聊天记录（个人视角） | `im:chat:readonly`<br>`im:message:readonly`<br>`im:message.p2p_msg:get_as_user`<br>`im:message.group_msg:get_as_user`<br>`search:message` | 以你本人身份只读同步群聊，并自动发现近期活跃单聊（P2P）增量拉取（无需把机器人拉进每个群） |
| 双向通知与回复 | `im:message:send_as_bot`（应用身份）<br>`im:message:readonly`（应用身份）<br>`im:message.p2p_msg:readonly`（应用身份） | Better Me 通过机器人向你私聊推送 `outbox/`，并接收你发给机器人的私聊消息 |
| 飞书日历 | `calendar:calendar:readonly` | 同步近期日程，支撑会前精准肉体事务提醒 |
| 云文档、知识库与妙记 | `drive:drive:readonly`<br>`docx:document:readonly`<br>`wiki:wiki:readonly`<br>`minutes:minutes:readonly`<br>`minutes:minutes.transcript:export` | 建立「我的空间」与知识库（Wiki）本地目录索引、精准 Diff 与按需直读全文，以及同步飞书妙记完整转写 |

5. 在左侧 **事件与回调 → 事件配置** 中：
   - 订阅方式选择 **「使用长连接接收事件」**（全程免公网 IP / 免内网穿透；保存时需保证本地已启动支持长连接的 `Better Me.app` 或 `relay` 服务，见第二步/第三步）；
   - 点击 **添加事件**，勾选 **`im.message.receive_v1`（接收消息 v2.0）** 与 **`minutes.minute.generated_v1`（生成妙记，自动实时捕获手机录音/录音笔生成的新妙记）**。
6. 在 **版本管理与发布** 中创建版本、将**可用范围设为“仅自己”**（或需要共用的同事范围），提交并审批通过。
7. 在 **凭证与基础信息** 复制 `App ID`（`cli_...`）和 `App Secret`。

---

## 第二步：接入飞书（两种方式按部署形态二选一）

### 方式 A：Brain + Edge 架构（推荐 · 支持 Linux / Docker / 云主机 / Mac mini）

部署好 Brain 后，直接打开 `http(s)://<你的Brain地址>/setup`（免 SSH 端口转发，也无需在服务器上打开浏览器）：

1. 在 Setup 页面填入 `App ID` 与 `App Secret`（或填入团队共享 `Relay` 地址）并保存；
2. 点击页面生成的飞书 OAuth 授权链接，在浏览器新标签页完成授权确认；
3. 浏览器会跳转至 `http://127.0.0.1:8765/oauth/feishu/callback?code=...`（即使该页面显示无法连接也没关系），**复制浏览器地址栏的完整回调 URL**，粘贴回 Brain Setup 页点击「完成绑定」；
4. Brain 后台自动换取并落盘 `workspace/.state/feishu_tokens.json`（受 `.gitignore` 与沙箱隔离），重启或保存后即自动开始同步与实时私聊；
5. 首次历史冷启动可通过 CLI 执行（Docker 下加 `docker exec better-me-brain`）：
   ```bash
   PYTHONPATH=src python3 -m better_me.cli feishu bootstrap --days 30
   ```

### 方式 B：单机 macOS 旧版菜单栏兼容模式（`Better Me.app`）

若你仍在本机使用单机一体版 `bash install.sh` 安装并启动 `Better Me.app`（由系统 `launchd` 单实例托管）：

1. 点击 macOS 顶部菜单栏的 Better Me 图标 → 打开 **「偏好设置与配置向导…」** → 切换到 **「信息源接入」** 标签页；
2. 填入 `App ID` 与 `App Secret`（或高级用户手动写入根目录 `.env` 中的 `FEISHU_APP_ID` / `FEISHU_APP_SECRET`）并保存；
3. 点击 **「去飞书授权 (OAuth)…」**（终端等价命令：`PYTHONPATH=src python3 -m better_me.cli feishu auth`），本地会**按需临时监听 `127.0.0.1:8765` 回环回调**并自动打开浏览器；
4. 飞书确认授权后，回调页面提示成功并立即关闭临时端口，菜单栏显示 **「飞书：已连接 · 你的名字」**；
5. 首次接入建议启动 **「历史冷启动（默认过去 30 天）」**，由近及远分批消化历史消息并建立人物、项目与记忆底盘（自动还原真实姓名、`@` 提及与引用回复）；
6. 之后直接在飞书里给 Better Me 机器人发私聊消息即可**秒级双向对话**（支持长连接自动重连或 3 秒轮询双模式，绝不被后台同步或冷启动阻塞）。

> **服务托管提醒**：后台常驻服务统一由 Docker / `systemd --user` / `launchd` 托管，变更配置或更新代码后请通过对应托管命令重启，避免手工在前台另起 `cli brain` / `cli daemon` 导致端口抢占或飞书消息重复回复。

---

## 第三步：团队多人共用同一飞书应用（无状态 Relay 网关模式）

当多名同事各自在本地电脑运行 Better Me 时，**全公司依然只需这 1 个飞书自建应用**（把同事加入应用「可用范围」并发布即可），无需每人建应用，也绝不向同事分发 `FEISHU_APP_SECRET`：

### 1. 管理员：在 1 台常驻机器部署无状态 Relay 网关
Relay 零数据库、不落盘聊天记录与个人记忆，只负责独占 1 条飞书 WebSocket 长连接并严格按 `sender.open_id` 路由；每次客户端拉取消息、代发回复或下载图片均校验其飞书 `user_access_token`（并支持可选 `FEISHU_RELAY_SECRET` 共享校验头 `X-Relay-Secret`）：

- 在托管机器的 `.env` 中配置 `FEISHU_APP_ID`、`FEISHU_APP_SECRET`（以及可选的 `FEISHU_RELAY_SECRET`）；
- 通过 `launchd` 注册并托管 Relay 服务（默认监听 `0.0.0.0:8780`）：
  ```bash
  PYTHONPATH=src .venv/bin/python -m better_me.cli service install relay --relay-host 0.0.0.0 --relay-port 8780
  ```
  （若为非 macOS Linux 服务器，可直接通过 systemd 托管 `uv run --with lark-oapi --python 3.12 better-me relay --host 0.0.0.0 --port 8780`。）

### 2. 团队成员：一键安装并绑定 Relay
每位同事在自己 Mac 上执行 `bash install.sh` 后，在自动弹出的 **2 Tab 配置窗口 →「信息源接入」** 中：
1. 填入管理员提供的 **团队飞书网关地址**（对应 `.env` 中的 `FEISHU_RELAY_URL=http://<Relay地址>:8780`，如有密钥一并填入 `FEISHU_RELAY_SECRET`）——**无需填写 `FEISHU_APP_SECRET`，也无需安装 `lark-oapi`**；
2. 点击 **「去飞书授权 (OAuth)…」** 完成本人授权；
3. 按需运行 30 天历史冷启动，然后点 **「打开飞书对话」** 即可开始日常使用。
