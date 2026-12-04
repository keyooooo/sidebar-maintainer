---
name: sidebar-maintainer
description: >-
  Manage and summarize Antigravity left sidebar conversation titles in structured
  Chinese with leading emojis using Gemini 4 Hydrogen (Low), detect topic drift,
  batch-organize older conversations, lock/unlock titles, and generate on-demand
  Markdown memory summary files for older conversation segments into the current
  conversation's Overview (Artifacts) and active project workspace.
---

# Sidebar Maintainer

This plugin automatically maintains left-sidebar titles via a non-blocking `Stop`
hook (`hooks.json`), and provides this skill for on-demand operations.

Resolve the plugin CLI script and Python executable according to the current OS:

- **macOS / Linux / WSL (bash)**:

```bash
PY="python3"
if [ -f "$HOME/.gemini/config/plugins/sidebar-maintainer/scripts/cli.py" ]; then
  CLI="$HOME/.gemini/config/plugins/sidebar-maintainer/scripts/cli.py"
elif [ -f ".agents/plugins/sidebar-maintainer/scripts/cli.py" ]; then
  CLI=".agents/plugins/sidebar-maintainer/scripts/cli.py"
else
  echo "sidebar-maintainer cli.py not found" >&2
fi
```

- **Windows (PowerShell)**:

```powershell
$PY = if (Get-Command python -ErrorAction SilentlyContinue) { "python" } else { "py" }
$CLI = Join-Path $HOME ".gemini\config\plugins\sidebar-maintainer\scripts\cli.py"
if (-not (Test-Path $CLI)) {
  $CLI = ".agents\plugins\sidebar-maintainer\scripts\cli.py"
}
```

Use `"$PY" "$CLI" ...` (or `& $PY $CLI ...` in PowerShell; pass `-3` right after `py` when using the `py` launcher) for all subcommands below.

## Operations

### 1. Retitle Current (or Specific) Conversation

Force re-summarization of the current conversation using `gemini-4-hydrogen-low`
and immediately update its sidebar title:

```bash
python3 "$CLI" retitle
```

To check only for major topic drift without forcing a rename:

```bash
python3 "$CLI" retitle --drift-only
```

### 2. Drain Pending Hook Queue or Batch Organize Sidebar

Process all conversations queued by the background `Stop` hook (new Turn-1
conversations and conversations crossing the topic-drift check threshold):

```bash
python3 "$CLI" drain-queue
```

Preview which recent conversations do not yet follow `<emoji> <分类> | <摘要>`:

```bash
python3 "$CLI" batch --limit 15 --only-unstructured --dry-run
```

Apply structured Chinese + Emoji titles to them (pass `--only-unstructured` to
preserve already-structured titles, or omit it to re-summarize all recent `N`):

```bash
python3 "$CLI" batch --limit 15 --only-unstructured
```

### 3. Inspect Topic Drift Segments

Show recorded historical topic segments (when the conversation pivoted to a new
major topic) and the user prompt timeline:

```bash
python3 "$CLI" segments
```

### 4. Generate On-Demand Memory Summary File for Old Records

When the user asks to archive/summarize an older portion of the conversation:

1. Run `python3 "$CLI" segments` first to inspect recorded drift segments (or
   step indices of earlier user prompts). If multiple segments exist and it is
   unclear which one the user wants, briefly confirm or default to the recorded
   pre-drift segment(s).
2. Generate the structured Markdown memory via `gemini-4-hydrogen-low`:
   - If the conversation has an active project workspace (`<workspace_root>`),
     pass `--workspace-dir "<workspace_root>"` so a copy is also stored under
     `<workspace_root>/.agents/memories/`.
   - Pass `--segment <index>` (for a recorded drift segment) or
     `--start-step <N> --end-step <M>` (for a custom range), plus optional
     `--topic "<focus>"`:

```bash
python3 "$CLI" generate-memory \
  --segment 1 \
  --workspace-dir "<workspace_root>"
```

3. **Save to the current conversation's Overview (Artifacts)**:
   Take the `markdown` content and `suggested_artifact_filename` from the JSON
   output, and call `write_file` to write it into `<Artifact Directory Path>/<suggested_artifact_filename>`
   with `ArtifactMetadata` (`UserFacing: true`, `RequestFeedback: false`, and a
   concise `Summary`). This surfaces the memory summary directly in the current
   conversation's Overview/Artifacts panel.
4. Report the clickable file links (both the conversation Overview artifact and
   the project workspace copy if created) to the user.

### 5. Lock / Unlock Automatic Title Updates

If the user manually edits a title in the sidebar, the plugin automatically
locks it to avoid overwriting. To explicitly lock or unlock:

```bash
python3 "$CLI" lock
python3 "$CLI" unlock
```

## Troubleshooting & Logs

Background `Stop` hook logs, pending queue, and per-conversation state are stored under the
plugin data directory (`~/.gemini/antigravity/plugin_data/sidebar-maintainer/` or
`$PLUGIN_DATA`):

- Logs: `logs/sidebar-maintainer.log`
- Pending hook queue: `pending_queue.json`
- Per-conversation state & drift segments: `conversations/<conversation-id>.json`
- Optional overrides (`config.json`): `model`, `drift_check_interval_turns` (default `3`), `enabled`.
