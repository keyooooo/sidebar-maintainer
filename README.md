# Sidebar Maintainer

[English](./README.md) | [简体中文](./README.zh-CN.md)

An [Antigravity](https://antigravity.google) plugin that keeps left-sidebar conversation titles organized in structured Chinese (`<emoji> <分类> | <核心摘要>`), updates titles when a conversation shifts to a different topic, and exports older segments as Markdown memory files on demand.

All summarization runs through Antigravity's local `ConversationService` using `gemini-4-hydrogen-low` in an ephemeral, auto-deleted worker conversation. It uses only the Python standard library and does not require external API keys or third-party packages.

## Requirements

- Antigravity App, CLI, or IDE running with the local Language Server (`ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN` in agent tool sessions).
- Python 3.9 or later (`python3` on macOS/Linux/WSL, or `python` / `py -3` on Windows).
- macOS, Linux, WSL, or Windows (uses `fcntl` on Unix and `msvcrt` on Windows, with UTF-8 stdio reconfiguration for Chinese and emoji output).

## Installation

### Option 1: Install with Antigravity CLI

```bash
agy plugin install https://github.com/keyooooo/sidebar-maintainer
```

### Option 2: Manual clone

Clone the repository into your global plugins folder to activate it across all workspaces:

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

To enable the plugin only for one project, clone it into `.agents/plugins/sidebar-maintainer` at that repository's root instead.

## Features

- **Structured first-turn titles**: After turn 1, generates a `<emoji> <分类> | <核心摘要>` title (for example, `🐳 学习 | Dockerfile 编写与最佳实践`) and syncs a `cat:<分类>` tag while keeping your own tags. A 4-second recheck prevents Antigravity's built-in title generator from overwriting it.
- **High-threshold topic drift updates**: Every 3 user turns by default, checks whether the conversation moved to a different task or domain. Follow-ups on the same task do not rename the conversation; confirmed shifts update the title and record the previous segment's `step_index` range and summary.
- **Manual rename protection**: If you edit a title in the sidebar, the next check detects the mismatch and locks that conversation against automatic overwrites. You can also lock or unlock a conversation manually.
- **On-demand memory archiving**: Summarizes any recorded drift segment or custom step range into a Chinese Markdown file, writes it to the current conversation's Overview (Artifacts) panel, and mirrors a copy to `<workspace>/.agents/memories/` when a workspace is open.

## How Background Titling Works

The plugin registers a non-blocking `Stop` hook (`hooks.json`) that runs `scripts/stop_hook.py` after clean turn completions (`NO_TOOL_CALL`). It ignores errors, cancellations, subagent child conversations, archived conversations, and its own worker runs.

Because Antigravity's hook sandbox currently omits `ANTIGRAVITY_CSRF_TOKEN`, the hook runs in two modes automatically:

1. **Queue mode (default in current hook sandbox)**: `stop_hook.py` writes the conversation ID and mode (`initial` or `drift`) to `$PLUGIN_DATA/pending_queue.json` and exits immediately. A companion Scheduled Automation or manual `drain-queue` command consumes the queue.
2. **Direct background mode**: If `ANTIGRAVITY_CSRF_TOKEN` is available in the hook environment, `stop_hook.py` spawns `scripts/summarize_worker.py` in a detached background process right away.

### Setting up the companion Scheduled Automation

To process queued titles automatically without manual triggers, create a recurring Automation in Antigravity (for example, every 15 minutes with `*/15 * * * *`) using `gemini-4-hydrogen-low` and `--reuse-conversation` that runs:

```bash
# macOS / Linux / WSL
python3 "$HOME/.gemini/config/plugins/sidebar-maintainer/scripts/cli.py" drain-queue
```

```powershell
# Windows (PowerShell)
python "$HOME\.gemini\config\plugins\sidebar-maintainer\scripts\cli.py" drain-queue
```

Allowlist that exact command in the automation's permissions and enable the automation in the Automations dashboard.

## Usage

### Natural prompts in chat

Because the plugin bundles the `sidebar-maintainer` skill, you can ask in any conversation:

- "重新总结并更新当前对话的侧边栏标题" (Retitle the current conversation)
- "批量整理我最近 15 个对话的侧边栏标题" (Batch-organize recent unstructured titles)
- "查看当前对话的主题偏移分段" (Inspect recorded topic-drift segments)
- "把当前对话前面聊过的旧主题整理成记忆总结文件" (Export an older segment as a Markdown memory file)

### CLI subcommands

You can also invoke `scripts/cli.py` directly inside an Antigravity shell session (where `ANTIGRAVITY_CSRF_TOKEN` and `ANTIGRAVITY_CONVERSATION_ID` are set):

| Command | Purpose |
| :--- | :--- |
| `retitle [--drift-only]` | Force-retitle the current conversation, or only update if major topic drift is detected. |
| `drain-queue` | Process all conversations queued by the `Stop` hook. |
| `batch --limit 15 --only-unstructured [--dry-run]` | Preview or apply structured titles to recent conversations not yet in `<emoji> <分类> \| <摘要>` format. |
| `segments` | Show recorded topic-drift segments and the user prompt step timeline. |
| `generate-memory --segment 1 [--workspace-dir <path>]` | Generate a Markdown memory summary for a recorded segment (or pass `--start-step` / `--end-step` and `--topic`). |
| `lock` / `unlock` | Lock or unlock automatic title updates for the current conversation. |

## Configuration and Data Files

Runtime data is stored in `$PLUGIN_DATA` (defaults to `~/.gemini/antigravity/plugin_data/sidebar-maintainer/`):

- `config.json`: Optional user overrides.
- `pending_queue.json`: Conversations queued by the `Stop` hook.
- `conversations/<conversation-id>.json`: Per-conversation title state, lock flag, and drift segments.
- `logs/sidebar-maintainer.log`: Rotating log file (rotates at 512 KB).

Example `config.json` with default values:

```json
{
  "model": "gemini-4-hydrogen-low",
  "drift_check_interval_turns": 3,
  "worker_timeout_seconds": 45,
  "turn1_race_recheck_seconds": 4.0,
  "enabled": true
}
```

## License

[MIT](./LICENSE)
