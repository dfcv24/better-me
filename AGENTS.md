# AGENTS.md — Better Me 仓库协作与运行规范

所有在本仓库工作的 Agent / 新对话必须遵守以下约定，避免多对话并发修改和重复进程冲突。

## 1. 后台服务统一由 macOS `launchd` 托管（禁止在对话内私起后台进程）

Better Me 的后台常驻服务（`app` 菜单栏壳，或无界面 `daemon` / `relay`）统一由系统级 `launchd` LaunchAgents 托管（位于 `~/Library/LaunchAgents/com.better-me.*.plist`，统一日志位于 `workspace/.state/logs/`）：

- **严禁**在对话中通过 `IsDaemon` 或后台 shell 直接启动 `better_me.cli daemon` 或 `better_me.cli relay`（会导致多对话抢占端口和飞书消息重复回复）。
- **查看状态**：
  ```bash
  PYTHONPATH=src .venv/bin/python -m better_me.cli service status
  ```
- **查看统一日志**：
  ```bash
  PYTHONPATH=src .venv/bin/python -m better_me.cli service logs --lines 50
  ```
- **改完代码后热重启全机唯一服务**：
  ```bash
  PYTHONPATH=src .venv/bin/python -m better_me.cli service restart
  ```
- **首次安装 / 卸载**：
  ```bash
  # 推荐：构建并安装轻量原生菜单栏壳 Better Me.app（统一 TCC 权限归口，告别 python3.12 弹窗）
  .venv/bin/python macos/build_app.py --install
  PYTHONPATH=src .venv/bin/python -m better_me.cli service install --app

  # 或无界面纯后台 LaunchAgent 模式：
  PYTHONPATH=src .venv/bin/python -m better_me.cli service install
  PYTHONPATH=src .venv/bin/python -m better_me.cli service uninstall
  ```

## 2. Git 与测试纪律

- **先拉再改、测完再推**：每次修改代码前先执行 `git pull --rebase`，改完后跑全套单元测试再提交并推送至 `origin/main`：
  ```bash
  PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
  ```
- **绝不提交个人数据与密钥**：`.env` 与 `workspace/` 必须在 `.gitignore` 中，禁止提交或推送。

## 3. 核心架构原则（改代码前先读 `docs/01-product-principles.md` 与 `docs/02-phase1-architecture.md`）

- 遵循 *The Bitter Lesson*：核心底座极简、模型无关，不写死职业规则/分类/人为步数上限（上下文统一以 `1M` 为上限、`750k` 自动压缩检查点）。
- 不提供“手动投喂到 inbox”的 UI；Better Me 自主从连接器采集信息，只在穷尽只读自查仍无答案时主动向本人提问。
- 硬安全边界全部在代码层执行（`guard.py`）：路径沙箱、`.state/` 隔离、云端密钥自动脱敏、`local_only` 阻断、`request_external_action` 硬拦截。
