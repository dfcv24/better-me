# Better Me

> **极简、单租户、可 Git 审计的“另一个更好的我”**  
> 24×7 常驻个人主脑（Brain）+ 极轻跨平台随身边缘伴侣（Edge）+ 只读 MCP 记忆反哺。

[English](README.md) · **简体中文** · [架构规范](docs/04-brain-edge-architecture.md) · [Protocol v1 OpenAPI](docs/openapi.yaml) · [安全策略](SECURITY.md) · [贡献指南](CONTRIBUTING.md)

---

- 产品定义与设计原则（v0.2）：[docs/01-product-principles.md](docs/01-product-principles.md)
- 第一阶段架构与工程规范（v0.3）：[docs/02-phase1-architecture.md](docs/02-phase1-architecture.md)
- 飞书信息源与双向实时对话绑定：[docs/03-feishu-setup.md](docs/03-feishu-setup.md)
- Brain + Edge 分布式架构与开源部署规范（v0.1）：[docs/04-brain-edge-architecture.md](docs/04-brain-edge-architecture.md)

## 核心理念与已落地能力

1. **客观无损的个人时间线**：不存在人工“投喂”信息——已打通**桌面 Agent 会话**（Antigravity / Codex / Claude Code 95% 降噪 + 合盖防丢草稿）、**白名单 Git/文档变更**、**飞书全链路**（群聊/私聊、日历、云文档/Wiki 索引与精准 Diff、妙记转写、本地截图 OCR）与**微信 macOS 4.x 本地只读**（`chatvault-mcp`），支持历史冷启动、实时新消息快车道优先插队与全量无损冷归档。
2. **模型驱动的自我引力场（Self-Centric Attention）**：告别“来啥总结啥、来啥抽待办”与硬编码黑名单。未定档群聊先抽样探路，由模型自主设定 `full / mentions_only / archive_only` 关注策略（本人发言自动重激活）；热工作记忆保持轻装，长专题下沉 `memory/topics/`，人脉沉淀进可扩展图谱与 FTS5 切片级索引。
3. **默认官方 Edge 原生触达 + 自由选择外部 App**：支持按设备活跃状态自动路由原生桌面通知（纯出站 SSE + 断线补推 + 多端消红点），也支持按需开启 **Telegram Bot（双向对话 + 按钮审批）**、**飞书**、**Bark**、**ntfy** 与通用 **Webhook** 作为偏好的外部通道或离机兜底。
4. **三路现实对账自校准**：事前静默记录影子预判（`prediction_check`）、双边发声与漏报复盘（`ignore/dismiss` + `missed_alert`），以及对外代笔前自动从历史 IM 归档抽取本人真实原话与气泡节奏（`sample_my_messages`）并在发出后做口吻对账（`voice_check`）。

## 快速开始

核心运行时零第三方重依赖，支持任意 **OpenAI 兼容接口**（OpenAI / DeepSeek / Qwen / OpenRouter / Ollama / vLLM，支持思考开关与思考程度）、**Anthropic** 与 **Gemini**。

### 方式一：Brain（7×24 常驻主脑）+ Edge（多端随身伴侣，开源推荐形态）

**1. 部署你的个人单租户 Brain**（先 `git clone https://github.com/dfcv24/better-me.git && cd better-me`，再按你的宿主机环境选对应一行）：

启动后终端会**直接输出一次性 `bm://pair?...` 配对串**，直接复制贴进 Edge 客户端即可开用，**无需打开浏览器做二次初始化**：

| 你的宿主机环境 | 一键启动命令 |
|---|---|
| **无域名 / 国内未备案云服务器 / 家里 Ubuntu（最推荐）** | `EASYTIER_NETWORK_NAME=mybm EASYTIER_NETWORK_SECRET=强密码 bash deploy/install-brain.sh --profile easytier` *(或 `--profile tailscale`)* |
| **有域名的云服务器（全自动免费 HTTPS）** | `BRAIN_DOMAIN=brain.你的域名.com bash deploy/install-brain.sh --profile caddy` |
| **无域名的海外云服务器（`sslip.io` 免费真 HTTPS）** | `bash deploy/install-brain.sh --auto-https` *（需放行 80/443 端口）* |
| **家庭局域网 / 本机试用 / Mac mini 原生** | `BRAIN_BIND_IP=0.0.0.0 bash deploy/install-brain.sh` *（或 `bash deploy/install-brain.sh --native`）* |

> *（可选）* 如果不想改 `.env`、更喜欢在浏览器点鼠标配置模型或外部推送 App，可随时打开 `<Brain地址>/setup`（首次进入凭 `docker logs better-me-brain` 里的 `setup_token` 验证）。

**2. 在随身 Mac / Windows 电脑安装轻量 Edge 伴侣**：

```bash
# 启动本地伴侣控制页（http://127.0.0.1:8791），粘贴配对串即完成绑定，无需手改配置：
PYTHONPATH=src python3 -m better_me_edge.cli ui

# 或命令行配对与体检：
better-me-edge pair "bm://pair?url=...&code=..."
better-me-edge project add ~/code/my-app --policy normal --git-watch
better-me-edge doctor
```

> **Windows 10/11**：执行 `powershell -ExecutionPolicy Bypass -File windows\install-edge.ps1` 自动安装并注册开机自启。  
> **macOS 自包含安装包**：执行 `python3 macos/build_edge_app.py --dmg`（或从 GitHub Releases 直接下载）。  
> **Android 手机端 APK**：直接安装 GitHub Releases 产出的 `BetterMe-Edge-android.apk`（原生 Kotlin：前台服务直连 Brain SSE 推送、通知栏一键批准/忽略、随时快聊、离线速记队列与系统「分享到 Better Me」，零 Google FCM / 厂商云依赖）。

**3. 把 Brain 记忆通过只读 MCP 反哺给 Antigravity / Codex / Claude Code / Cursor**：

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

### 方式二：macOS 单机一键安装（保留兼容，零手改 `.env`）

```bash
git clone https://github.com/dfcv24/better-me.git
cd better-me
bash install.sh
```

## 本地时间回放评测（无指令盲测）

使用 [examples/sample_replay.jsonl](examples/sample_replay.jsonl) 或脱敏历史记录按天回放（每天严格隐藏未来事件），检验无派活状态下的审辨消化、自主推进与交接表现：

```bash
PYTHONPATH=src python3 -m better_me.cli replay examples/sample_replay.jsonl --workspace ./replay-ws
```

## 硬安全与隐私边界（代码层强制执行）

- **路径与结构化写沙箱**：Better Me 仅允许写 `memory/*`、`outputs/*`、`threads.md`；不可篡改 `identity.md`、`inbox/*`、`archive/*`、`telemetry/*`；禁止访问 `.git/` 与 `.state/`。
- **双保险脱敏**：离开 Edge 设备前与发往云端模型前均自动打码 API Key、`bme_live_` 设备 Token、PEM 私钥、`Bearer` Token、URL 查询串密钥、数据库连接串与明文密码；标记 `sensitivity: local_only` 的内容直接阻断外发云端与只读 MCP。
- **对外行动硬拦截**：`request_external_action` 始终拦截转为 `outbox/` 待审批草稿，绝不静默外发；并发 Git 快照支持随时审计与回滚。
