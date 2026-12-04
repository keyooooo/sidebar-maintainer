#!/usr/bin/env python3
"""Fast, non-blocking Stop lifecycle hook for sidebar-maintainer."""

from __future__ import annotations

import json
import os
import subprocess
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from common import (  # noqa: E402
    WORKER_MAGIC_MARKER,
    configure_utf8_stdio,
    count_user_turns_fast,
    enqueue_pending_job,
    get_plugin_data_dir,
    get_transcript_path,
    load_config,
    load_state,
    log,
)


def main() -> None:
    configure_utf8_stdio()
    raw = sys.stdin.read()
    # Always respond promptly with empty JSON so the agent stops normally.
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        print("{}")
        return

    try:
        _handle(payload)
    except Exception as e:
        log(f"stop_hook error: {e}")
    finally:
        print("{}")


def _handle(payload: dict) -> None:
    cfg = load_config()
    if not cfg.get("enabled", True):
        return

    # Only run on clean turn completions, never on errors/cancellations or hook continuations.
    if payload.get("terminationReason") != "NO_TOOL_CALL":
        return
    if payload.get("continuationActive"):
        return

    # Layer 1 recursion guard: skip our own internal worker conversations immediately.
    last_user_input = str(payload.get("lastUserInput") or "")
    if WORKER_MAGIC_MARKER in last_user_input:
        return

    cid = str(payload.get("conversationId") or "").strip()
    if not cid:
        return

    tpath = get_transcript_path(cid, payload.get("transcriptPath"))
    user_turns, max_step = count_user_turns_fast(tpath)
    if user_turns <= 0:
        return

    state = load_state(cid)
    if state.get("user_locked"):
        return

    interval = max(1, int(cfg.get("drift_check_interval_turns", 3)))
    initial_done = bool(state.get("initial_done", False))
    last_turns = int(state.get("last_checked_user_turns", 0))

    if not initial_done:
        mode = "initial"
    elif (user_turns - last_turns) >= interval:
        mode = "drift"
    else:
        return

    job = {
        "mode": mode,
        "conversation_id": cid,
        "transcript_path": tpath,
        "artifact_directory_path": payload.get("artifactDirectoryPath", ""),
        "workspace_paths": payload.get("workspacePaths") or [],
        "user_turns": user_turns,
        "max_step": max_step,
    }

    # If Hook env has Language Server credentials, launch detached worker directly.
    # Otherwise (current Antigravity hook sandbox), enqueue for the companion
    # Scheduled Automation or manual `cli.py drain-queue` consumer.
    if not os.environ.get("ANTIGRAVITY_CSRF_TOKEN"):
        enqueue_pending_job(job)
        log(f"stop_hook enqueued mode={mode} cid={cid} turns={user_turns} max_step={max_step}")
        return

    jobs_dir = os.path.join(get_plugin_data_dir(), "jobs")
    os.makedirs(jobs_dir, exist_ok=True)
    job_path = os.path.join(jobs_dir, f"{cid}_{os.getpid()}.json")
    with open(job_path, "w", encoding="utf-8") as f:
        json.dump(job, f, ensure_ascii=False)

    worker_script = os.path.join(SCRIPT_DIR, "summarize_worker.py")
    env = os.environ.copy()
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")

    popen_kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
        "env": env,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    else:
        popen_kwargs["start_new_session"] = True

    subprocess.Popen([sys.executable, worker_script, job_path], **popen_kwargs)
    log(f"stop_hook dispatched worker mode={mode} cid={cid} turns={user_turns} max_step={max_step}")


if __name__ == "__main__":
    main()
