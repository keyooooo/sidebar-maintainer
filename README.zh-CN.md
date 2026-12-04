# Sidebar Maintainer

[English](./README.md) | [简体中文](./README.zh-CN.md)

一个用于 [Antigravity](https://antigravity.google) 的插件，用来自动维护左侧边栏的对话标题，并按需把旧主题整理成 Markdown 记忆文件。

插件通过 Antigravity 本地 `ConversationService` 发起临时的 `gemini-4-hydrogen-low` 对话完成总结，用完后会自动归档并删除该临时对话。脚本仅依赖 Python 标准库，不需要额外配置外部 API Key，也不用安装第三方包。

## 运行环境

- 本地运行的 Antigravity App、CLI 或 IDE（在 Agent 终端会话中可读取 `ANTIGRAVITY_LS_ADDRESS` 与 `ANTIGRAVITY_CSRF_TOKEN`）。
- Python 3.9 及以上版本（macOS / Linux / WSL 使用 `python3`，Windows 使用 `python` 或 `py -3`）。
- 支持 macOS、Linux、WSL 与原生 Windows（文件锁在 Unix 使用 `fcntl`、在 Windows 使用 `msvcrt`，并自动将标准输入输出设为 UTF-8 以正常处理中文与 Emoji）。

## 安装方式

### 方式一：通过 Antigravity CLI 安装

```bash
agy plugin install https://github.com/keyooooo/sidebar-maintainer
```

### 方式二：手动克隆仓库

克隆到全局插件目录后，所有工作区都会生效：

```bash
# macOS / Linux / WSL
git clone https://github.com/keyooooo/sidebar-maintainer.git \
  ~/.gemini/config/plugins/sidebar-maintainer
```

```powershell
# Windows (PowerShell)
git clone https://github.com/keyooooo/sidebar-maintainer.git `
  "$HOME\.gemini\config\plugins\sidebar-maintainer"
```

如果只想在单个项目中启用，可以克隆到该项目根目录下的 `.agents/plugins/sidebar-maintainer`。

## 主要能力

- **首轮自动命名**：第一轮对话结束后生成 `<emoji> <分类> | <核心摘要>` 标题（例如 `🐳 学习 | Dockerfile 编写与最佳实践`），同步写入 `cat:<分类>` 标签且保留已有自定义标签。写入后默认 4 秒复查一次，避免被内置标题覆盖。
- **高阈值主题偏移更新**：默认每新增 3 轮用户消息检查一次是否转向了新的任务或领域。同类追问不会改名；确认切换后更新标题，并记录旧主题的 `step_index` 范围与摘要。
- **手动改名自动锁定**：在侧边栏手动改名后，下次检查发现标题与上次插件写入的不一致就会自动锁定该对话，不再覆盖；也支持随时手动锁定或解锁。
- **旧记录按需归档**：可将历史偏移分段或自定义步骤区间整理成中文 Markdown 记忆文件，直接写入当前对话的 Overview（Artifacts）面板，有项目工作区时同步保存到 `<workspace>/.agents/memories/`。

## 后台自动命名机制

插件通过根目录的 `hooks.json` 注册了一个非阻塞的 `Stop` Hook，只在对话正常完成一轮回复（`NO_TOOL_CALL`）时触发，跳过报错、取消、子 Agent 对话、已归档对话以及插件自身的总结任务。

在当前的 Antigravity Hook 沙箱中，Hook 进程默认拿不到 `ANTIGRAVITY_CSRF_TOKEN`，因此 `scripts/stop_hook.py` 会按环境自动切换两种执行方式：

1. **队列模式（当前沙箱默认）**：Hook 将待处理的对话 ID 和模式（`initial` 或 `drift`）写入 `$PLUGIN_DATA/pending_queue.json` 后立即退出，不阻塞当前对话；由伴生定时任务或手动执行 `drain-queue` 统一消费队列。
2. **后台直连模式**：如果运行环境把 `ANTIGRAVITY_CSRF_TOKEN` 传入了 Hook，脚本会直接拉起独立的后台进程运行 `scripts/summarize_worker.py`。

### 配置伴生定时任务

如果希望新对话在后台自动完成命名而不需要手动触发，可以在 Antigravity 的 Automations 中新建一个定时任务（例如每 15 分钟运行一次，`*/15 * * * *`），指定模型为 `gemini-4-hydrogen-low` 并开启对话复用（`--reuse-conversation`），让它执行：

```bash
# macOS / Linux / WSL
python3 "$HOME/.gemini/config/plugins/sidebar-maintainer/scripts/cli.py" drain-queue
```

```powershell
# Windows (PowerShell)
python "$HOME\.gemini\config\plugins\sidebar-maintainer\scripts\cli.py" drain-queue
```

在定时任务权限中放行上面这条命令，并在 Automations 面板中打开开关即可。

## 使用方法

### 对话中直接触发

插件内置了 `sidebar-maintainer` 技能，在任意对话中直接提出需求即可：

- 「重新总结并更新当前对话的侧边栏标题」
- 「批量整理我最近 15 个对话的侧边栏标题」
- 「查看当前对话的主题偏移分段」
- 「把当前对话前面聊过的旧主题整理成记忆总结文件」

### 命令行子命令

在具备 `ANTIGRAVITY_CSRF_TOKEN` 和 `ANTIGRAVITY_CONVERSATION_ID` 的 Antigravity 会话终端中，也可以直接调用 `scripts/cli.py`：

| 子命令 | 作用 |
| :--- | :--- |
| `retitle [--drift-only]` | 强制重新总结当前对话标题；加上 `--drift-only` 时仅在检测到明显主题偏移时更新。 |
| `drain-queue` | 消费 `Stop` Hook 写入队列的所有待处理对话。 |
| `batch --limit 15 --only-unstructured [--dry-run]` | 预览或批量整理最近对话，加上 `--only-unstructured` 会保留已经符合格式的标题。 |
| `segments` | 查看当前对话已记录的主题偏移分段以及用户提问的步骤时间线。 |
| `generate-memory --segment 1 [--workspace-dir <路径>]` | 为指定分段生成 Markdown 记忆总结，也支持 `--start-step`、`--end-step` 和 `--topic`。 |
| `lock` / `unlock` | 手动锁定或解锁当前对话的自动标题更新。 |

## 配置与数据目录

运行期状态、队列和日志都保存在 `$PLUGIN_DATA` 目录下（默认为 `~/.gemini/antigravity/plugin_data/sidebar-maintainer/`）：

- `config.json`：可选的自定义配置。
- `pending_queue.json`：`Stop` Hook 写入的待处理队列。
- `conversations/<conversation-id>.json`：每个对话的标题状态、锁定标记和主题偏移分段记录。
- `logs/sidebar-maintainer.log`：运行日志（超过 512 KB 自动轮转）。

如需调整默认行为，可以在该目录创建 `config.json`（下方为默认值）：

```json
{
  "model": "gemini-4-hydrogen-low",
  "drift_check_interval_turns": 3,
  "worker_timeout_seconds": 45,
  "turn1_race_recheck_seconds": 4.0,
  "enabled": true
}
```

## 开源协议

本项目基于 [MIT License](./LICENSE) 开源。
