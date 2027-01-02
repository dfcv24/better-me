# AGENTS.md — Better Me 仓库协作与运行规范

所有在本仓库工作的 Agent / 新对话必须遵守以下约定，避免多对话并发修改和重复进程冲突。

## 1. 后台服务统一由系统/容器托管（禁止在对话内私起后台进程）

Better Me 当前采用 **Brain（常驻主脑）+ Edge（跨平台随身伴侣）** 分布式架构，后台常驻服务按宿主机形态分别由 **Docker Compose**、**Linux `systemd --user`** 或 **macOS `launchd`** 托管（统一日志位于 `workspace/.state/logs/` 或容器日志）：

- **严禁**在对话中通过 `IsDaemon` 或后台 shell 私自拉起 `better_me.cli brain`、`better_me.cli daemon`、`better_me.cli relay` 或 `better_me_edge.cli run/ipc`（会导致端口抢占、双写冲突和消息重复回复）。
- **Docker 部署（Linux / 云主机 / 家庭主机首选）**：
  ```bash
  docker compose -f deploy/docker-compose.yml ps
  docker compose -f deploy/docker-compose.yml logs --tail=50 brain
  docker compose -f deploy/docker-compose.yml restart brain
  ```
- **原生系统服务（Linux `systemd --user` / macOS `launchd`）**：
  ```bash
  # 若项目已创建 .venv 则优先用 .venv/bin/python，否则可用系统 python3（核心零外部依赖）
  PYTHONPATH=src python3 -m better_me.cli service status
  PYTHONPATH=src python3 -m better_me.cli service logs --lines 50
  PYTHONPATH=src python3 -m better_me.cli service restart
  ```
- **旧版单机 macOS 菜单栏壳兼容（`Better Me.app`）**：
  ```bash
  python3 macos/build_app.py --install
  PYTHONPATH=src python3 -m better_me.cli service install --app
  ```
  *(新桌面端优先使用 Brain + 原生 `Better Me Edge` 客户端：`macos/build_edge_app.py` / `windows/BetterMeEdge/` / `android/`。)*

## 2. Git 与测试纪律

- **先拉再改、测完再推**：每次修改代码前先执行 `git pull --rebase`，改完后跑全套单元测试再提交并推送至 `origin/main`（核心测试零第三方依赖，Python 3.12+ 直接可跑）：
  ```bash
  PYTHONPATH=src python3 -m unittest discover -s tests -v
  ```
- **绝不提交个人数据与密钥**：`.env` 与 `workspace/` 必须在 `.gitignore` 中，禁止提交或推送。

## 3. 核心架构原则（改代码前先读核心文档）

改代码前请先阅读 [docs/01-product-principles.md](docs/01-product-principles.md)、[docs/02-phase1-architecture.md](docs/02-phase1-architecture.md) 与 [docs/04-brain-edge-architecture.md](docs/04-brain-edge-architecture.md)：

- **遵循 *The Bitter Lesson***：核心底座极简、模型无关，不写死职业规则/分类/人为步数上限（上下文统一以 `1M` 为上限、`750k` 自动压缩检查点）。
- **严格分层与单写者边界**：
  - `better_me_protocol` 保持纯标准库零依赖；
  - `better_me_edge` 保持极轻（零 LLM SDK、零大模型 Key、严禁写 `workspace/`），桌面端原生壳（macOS Swift / Windows WPF）通过 stdio JSON-Lines IPC（`better-me-edge ipc`）与无头核心通信；
  - 只有 `better_me`（Brain）持有并写入 `workspace/`。
- **不提供“手动投喂到 inbox”的 UI**：Better Me 自主从连接器与 Edge 采集信息，只在穷尽只读自查仍无答案时主动向本人提问。
- **硬安全边界全部在代码层执行**（`guard.py` + `better_me_protocol/redact.py`）：路径沙箱、`.state/` 隔离、出境与云端双重密钥脱敏、`local_only` 硬阻断、`request_external_action` 硬拦截。
