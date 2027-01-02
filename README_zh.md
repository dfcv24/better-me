# Better Me

> **极简、单租户、可 Git 审计的“另一个更好的我”**  
> 24×7 常驻个人主脑（Brain）+ 极轻跨平台随身边缘伴侣（Edge）+ 只读 MCP 记忆反哺。

[English](README.md) · **简体中文** · [架构规范](docs/04-brain-edge-architecture.md) · [Protocol v1 OpenAPI](docs/openapi.yaml) · [安全策略](SECURITY.md) · [贡献指南](CONTRIBUTING.md)

---

- 产品定义与设计原则（v0.2）：[docs/01-product-principles.md](docs/01-product-principles.md)
- 第一阶段架构与工程规范（v0.3）：[docs/02-phase1-architecture.md](docs/02-phase1-architecture.md)
- 飞书信息源与双向实时对话绑定：[docs/03-feishu-setup.md](docs/03-feishu-setup.md)
- Brain + Edge 分布式架构与开源部署规范（v0.2）：[docs/04-brain-edge-architecture.md](docs/04-brain-edge-architecture.md)

## 核心理念与已落地能力

1. **客观无损的个人时间线**：不存在人工“投喂”信息——已打通**桌面 Agent 会话**（Antigravity / Codex / Claude Code 95% 降噪 + 合盖防丢草稿）、**白名单 Git/文档变更**、**飞书全链路**（群聊/私聊、日历、云文档/Wiki 索引与精准 Diff、妙记转写）与**微信 macOS & Windows 4.x 本地只读**（一键 `chatvault-mcp` 引导配置），支持可选时间范围（含不限）的历史冷启动、增量同步统一与全量无损冷归档。
2. **模型驱动的自我引力场（Self-Centric Attention）**：告别“来啥总结啥、来啥抽待办”与硬编码黑名单。未定档群聊先抽样探路，由模型自主设定 `full / mentions_only / archive_only` 关注策略（本人发言自动重激活）；热工作记忆保持轻装，长专题下沉 `memory/topics/`，人脉沉淀进可扩展图谱与 FTS5 切片级索引；桌面端提供全透明导入账本与 Brain 记忆摘要检查器。
3. **默认官方 Edge 原生触达 + 自由选择外部 App**：支持按设备活跃状态自动路由原生桌面通知（纯出站 SSE + 断线补推 + 多端消红点），也支持按需开启 **Telegram Bot（双向对话 + 按钮审批）**、**飞书**、**Bark**、**ntfy** 与通用 **Webhook** 作为偏好的外部通道或离机兜底。
4. **三路现实对账自校准**：事前静默记录影子预判（`prediction_check`）、双边发声与漏报复盘（`ignore/dismiss` + `missed_alert`），以及对外代笔前自动从历史 IM 归档抽取本人真实原话与气泡节奏（`sample_my_messages`）并在发出后做口吻对账（`voice_check`）。

## 快速开始（三步上线，全程零手改配置）

核心运行时零第三方重依赖，支持任意 **OpenAI 兼容接口**（OpenAI / DeepSeek / Qwen / OpenRouter / Ollama / vLLM，支持思考开关与思考程度）、**Anthropic** 与 **Gemini**。

### 第 1 步 · 启动你的个人单租户 Brain

```bash
git clone https://github.com/dfcv24/better-me.git && cd better-me
```

按你的宿主机环境选对应一行即可：

- **云服务器（80/443 端口空闲的新服务器 · 内置 Caddy 自动申请 HTTPS）**
  ```bash
  # 有已解析到本机的域名（把 brain.example.com 换成你的域名）：
  BRAIN_DOMAIN=brain.example.com bash deploy/install-brain.sh --profile caddy

  # 没有域名（用免费 sslip.io 自动申请 HTTPS，需公网可直连 80/443）：
  bash deploy/install-brain.sh --auto-https
  ```
  > *服务器里已经装了 Nginx / 别的网站占着 80/443 端口？* 不要加 `--profile caddy`，直接跑 `bash deploy/install-brain.sh`（仅监听 `127.0.0.1:8790`），再从你已有的 Nginx 反代过来即可（配置模板见 [进阶部署指南](docs/advanced-deploy.md#1-existing-nginx--reverse-proxy-bring-your-own-https)）。*（注：中国大陆未备案云服务器默认封禁 80/443，`--auto-https` 会签发失败，请改用下方 EasyTier 或已有已备案域名。）*
- **家庭主机 / NAS / 本机（无需公网 IP 与域名）**
  ```bash
  # EasyTier 加密内网穿透（推荐，穿透家庭宽带与 NAT）：
  EASYTIER_NETWORK_NAME=mybm EASYTIER_NETWORK_SECRET=StrongPass bash deploy/install-brain.sh --profile easytier

  # 或仅在家庭局域网内访问：
  BRAIN_BIND_IP=0.0.0.0 bash deploy/install-brain.sh
  ```
  > *使用 EasyTier 时*：请同时在你的随身电脑/手机上安装 EasyTier 并加入**相同的网络名与密钥**，才能在浏览器打开 `http://10.144.144.10:8790`。

> 已有 Nginx 反向代理、想用 `frp` / Tailscale / Cloudflare Tunnel、原生 Mac mini `launchd` / Ubuntu `systemd`，或纯命令行配对？详见 **[进阶部署指南](docs/advanced-deploy.md)**。

### 第 2 步 · 打开终端打印的直达链接，完成 3 步网页向导

安装脚本启动后，终端会打印一条已自动填好一次性令牌的直达链接：

```text
👉 https://<你的Brain地址>/setup?token=bms_...
```

浏览器打开即可在 1 分钟内走完线性三步向导：
1. **设置管理员口令**（一次性令牌自动填入并在提交后即刻焚毁）
2. **配置大模型 API Key 并测试连通**（安全写入本地 `.env`，绝不回显给浏览器）
3. **自动生成配对二维码与 `bm://pair?...` 配对串**（纯离线生成，一键复制）

### 第 3 步 · 安装随身 Edge 客户端并配对

从 **[GitHub Releases](https://github.com/dfcv24/better-me/releases)** 直接下载对应平台的安装包：

- **macOS（`BetterMe-Edge-macos.dmg`）**：原生 Swift/AppKit 菜单栏客户端（无网页、无 Electron）。拖入应用程序并打开，粘贴或直接点击 `bm://pair?...` 配对串即可；内置原生毛玻璃交互通知、目录选择器、快聊与一键热更新。*（开源安装包未做 Apple 公证，首次打开若被系统拦截，请右键选「打开」或终端执行 `xattr -cr "/Applications/Better Me Edge.app"`；运行依赖本机 Python 3。）*
- **Windows（`BetterMe-Edge-windows-x64.zip`）**：原生 C#/.NET 8 WPF 系统托盘客户端（`BetterMeEdge.exe` + 无头核心 `better-me-edge.exe`，无网页、无 Electron）。解压后可直接双击运行 `BetterMeEdge.exe`，或在解压目录内运行安装脚本完成系统集成：
  ```powershell
  powershell -ExecutionPolicy Bypass -File install-edge.ps1
  ```
  *（`install-edge.ps1` 会自动安装到 `%LOCALAPPDATA%\BetterMeEdge`、把 `better-me-edge` 写入用户 `PATH` 供 MCP 使用、注册 `bm://` 配对协议、创建开始菜单快捷方式并开启登录自启。）*
- **Android（`BetterMe-Edge-android.apk`）**：安装 APK 后，用手机系统相机直接扫第 2 步二维码（通过 `bm://pair` 深链直接唤起 App 填入，确认即可）或在 App 内粘贴配对串，即可接收前台服务 SSE 原生推送、通知栏一键批准/忽略、快聊、离线速记与系统分享，零 Google FCM 依赖。
- **Linux / 无头命令行运行**：
  ```bash
  PYTHONPATH=src python3 -m better_me_edge.cli pair "bm://pair?..."
  PYTHONPATH=src python3 -m better_me_edge.cli run
  ```

*（可选）* **把 Brain 长期记忆通过只读 MCP 反哺给桌面 Coding Agent**（Antigravity / Codex / Claude Code / Cursor）：

- **Windows（执行过 `install-edge.ps1` 后）或源码 CLI 安装**：
  ```json
  {
    "mcpServers": {
      "better-me": {
        "command": "better-me-edge",
        "args": ["mcp"]
      }
    }
  }
  ```
- **macOS `.dmg` 安装包用户**（无需额外安装全局 CLI）：
  ```json
  {
    "mcpServers": {
      "better-me": {
        "command": "python3",
        "args": ["-m", "better_me_edge.cli", "mcp"],
        "env": {
          "PYTHONPATH": "/Applications/Better Me Edge.app/Contents/Resources/edge_src"
        }
      }
    }
  }
  ```

> 保留兼容：macOS 单机一体化试用仍可执行 `bash install.sh`；更多文档见 [进阶部署指南](docs/advanced-deploy.md)。

## 本地时间回放评测（无指令盲测）

使用 [examples/sample_replay.jsonl](examples/sample_replay.jsonl) 或脱敏历史记录按天回放（每天严格隐藏未来事件），检验无派活状态下的审辨消化、自主推进与交接表现：

```bash
PYTHONPATH=src python3 -m better_me.cli replay examples/sample_replay.jsonl --workspace ./replay-ws
```

## 硬安全与隐私边界（代码层强制执行）

- **路径与结构化写沙箱**：Better Me 仅允许写 `memory/*`、`outputs/*`、`threads.md`；不可篡改 `identity.md`、`inbox/*`、`archive/*`、`telemetry/*`；禁止访问 `.git/` 与 `.state/`。
- **双保险脱敏**：离开 Edge 设备前与发往云端模型前均自动打码 API Key、`bme_live_` 设备 Token、PEM 私钥、`Bearer` Token、URL 查询串密钥、数据库连接串与明文密码；标记 `sensitivity: local_only` 的内容直接阻断外发云端与只读 MCP。
- **对外行动硬拦截**：`request_external_action` 始终拦截转为 `outbox/` 待审批草稿，绝不静默外发；并发 Git 快照支持随时审计与回滚。
