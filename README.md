# Better Me

> **极简、本地优先的“另一个更好的我”**  
> 架构只做确定性的硬底座（自动信息源、双线程实时与后台时钟、冷热分层文件工作区与人脉图谱、Git 快照、代码层权限与自动脱敏）；认知、审辨过滤、群聊策略、压缩遗忘、后台推进与沟通完全交给强基座模型。

- 产品定义与设计原则（v0.2）：[docs/01-product-principles.md](docs/01-product-principles.md)
- 第一阶段架构与工程规范（v0.3）：[docs/02-phase1-architecture.md](docs/02-phase1-architecture.md)
- 飞书信息源与双向实时对话绑定：[docs/03-feishu-setup.md](docs/03-feishu-setup.md)
- Brain + Edge 分布式架构与开源部署规范（v0.1）：[docs/04-brain-edge-architecture.md](docs/04-brain-edge-architecture.md)

## 核心理念与已落地能力

1. **客观无损的个人时间线**：不存在人工“投喂”信息——已打通**飞书全链路**（群聊/私聊、日历、云文档/Wiki 索引与精准 Diff、妙记转写、本地 Apple Vision 截图 OCR）与**微信 macOS 4.x 本地只读**（`chatvault-mcp`），支持历史冷启动、实时新消息快车道优先插队与全量无损冷归档。
2. **模型驱动的自我引力场（Self-Centric Attention）**：告别“来啥总结啥、来啥抽待办”与硬编码黑名单。未定档群聊先抽样探路，由模型自主设定 `full / mentions_only / archive_only` 关注策略（本人发言自动重激活）；热工作记忆保持轻装，长专题下沉 `memory/topics/`，人脉沉淀进可扩展图谱与 FTS5 切片级索引。
3. **后台真推进 + 三层克制发声 + 实时秒回**：后台先穷尽只读自查并把能做完的分析/备料落盘 `outputs/`（重活派给隔离上下文的 `spawn_worker`）；按**静默 / `on_next_chat` 兜里备料 / `push` 破静默推送**三层节奏克制发声（支持合并、改写、撤回与 24h 无回应静默反馈）；飞书私聊与 CLI 支持秒级实时对话。
4. **三路现实对账自校准**：事前静默记录影子预判（`prediction_check`）、双边发声与漏报复盘（`ignore/dismiss` + `missed_alert`），以及对外代笔前自动从历史归档抽取本人真实原话与气泡节奏（`sample_my_messages`）并在发出后做口吻对账（`voice_check`）。

## 快速开始

核心运行时零第三方重依赖，支持任意 **OpenAI 兼容接口**（OpenAI / DeepSeek / Qwen / OpenRouter / Ollama / vLLM，支持思考开关与思考程度）、**Anthropic** 与 **Gemini**。

### 方式一：Brain（7×24 常驻主脑）+ Edge（多端随身伴侣，开源推荐形态）

**1. 部署你的个人单租户 Brain**（家庭 Ubuntu / 家庭 Mac mini / 云端 Ubuntu）：

```bash
# Docker 一键启动（支持 --profile easytier | tailscale | caddy | cloudflare | frpc）
bash deploy/install-brain.sh

# 或家庭 Mac mini / Ubuntu 原生 systemd / launchd 模式：
bash deploy/install-brain.sh --native
```

启动后在浏览器打开 `http://<你的Brain地址>:8790/setup`，输入日志打印的一次性 `setup_token` 设置管理员口令，即可可视化配置模型、可选外部推送 App（Telegram / Bark / ntfy / 飞书免 SSH 绑定），并生成 5 分钟一次性 `bm://pair?...` 配对串。

**2. 在随身 Mac / Windows 电脑安装轻量 Edge 伴侣**：

```bash
# 启动本地伴侣控制页（http://127.0.0.1:8791），粘贴配对串即完成绑定，无需手改配置：
PYTHONPATH=src .venv/bin/python -m better_me_edge.cli ui

# 或命令行配对与体检：
better-me-edge pair "bm://pair?url=...&code=..."
better-me-edge project add ~/code/my-app --policy normal --git-watch
better-me-edge doctor
```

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
# 1. 下载源代码并运行一键安装脚本（自动建环境、编译安装 Better Me.app 并注册开机自启）
git clone git@gitlab.jingheinno.com:agent/better-me.git
cd better-me
bash install.sh
```

安装完成后顶部菜单栏会出现 **Better Me** 图标，并自动弹出原生 **2 Tab 配置窗口**：
1. **模型与偏好**：选模型预设 → 粘贴 API Key → 点「测试模型连通性」→ 按需设置思考程度；
2. **信息源接入**：填团队飞书网关（或独立自建应用）→ 保存并点「去飞书授权…」→ 设置回溯天数（默认 30 天）点「开始历史冷启动」；如需微信本地只读，在同页授予磁盘权限并点 **「一键配置微信」** 即可（也可手动 `uv tool install popcornnn-chatvault-mcp`）；
3. 点 **「打开飞书对话」**，日常直接在飞书私聊即可。后续升级代码可直接点菜单栏 **「检查并更新」** 或 `git pull` 后点 **「重启后台服务」**。

> **保持 macOS 权限不随重编失效（可选）**：在系统「钥匙串访问 → 证书助理 → 创建证书」建一张名为 `Better Me Local Signer` 的「代码签名」证书后，`macos/build_app.py` 会自动使用它签名，以后重编 `Better Me.app` 不会再重置「完全磁盘访问权限」。日常拉取 Python 代码更新只需重启后台服务，无需重编 App。

<details>
<summary>常用 CLI 命令（开发者/无界面模式）</summary>

```bash
alias bm="PYTHONPATH=src .venv/bin/python -m better_me.cli"
bm service status                      # 查看 launchd 托管服务状态
bm service restart                     # 热重启后台服务
bm feishu auth                         # 终端一次性飞书 OAuth 授权
bm feishu bootstrap --days 30 --wake   # 飞书历史冷启动
bm wechat bootstrap --days 30 --wake   # 微信本地只读历史冷启动
bm chat "今天哪几件事最需要我拍板？"     # 终端实时对话
bm diff HEAD                           # 审计最近一次记忆变更
bm rollback <commit>                   # 一键回滚到历史快照
```

</details>

## 本地时间回放评测（无指令盲测）

使用 [examples/sample_replay.jsonl](examples/sample_replay.jsonl) 或脱敏历史记录按天回放（每天严格隐藏未来事件），检验无派活状态下的审辨消化、自主推进与交接表现：

```bash
bm replay examples/sample_replay.jsonl --workspace ./replay-ws
```

## 硬安全与隐私边界（代码层强制执行）

- **路径与结构化写沙箱**：Better Me 仅允许写 `memory/*`（人脉图谱 JSONL 与 `chat_policies.json` 必须走结构化工具）、`outputs/*`、`threads.md`；不可篡改 `identity.md`、`inbox/*`、`archive/*`、`telemetry/*`；禁止访问 `.git/` 与 `.state/`（OAuth Token 与解密凭据物理隔离）。
- **云端自动脱敏**：外发云端模型前代码层自动打码 API Key、`Bearer` Token、URL 查询串密钥、数据库连接串与明文密码；标记 `sensitivity: local_only` 的内容直接阻断外发云端。
- **对外行动硬拦截**：`request_external_action` 始终拦截转为 `outbox/` 待审批草稿，绝不静默外发；未发 `pending outbox` 支持动态合并与撤回。
- **并发 Git 快照与一键回滚**：跨进程文件锁保护每次提交，所有记忆增删改可审计、可回滚。
