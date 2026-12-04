#!/usr/bin/env python3
"""Shared utilities for the sidebar-maintainer Antigravity plugin."""

from __future__ import annotations

import datetime
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from typing import Any, Dict, List, Optional, Tuple

try:
    import fcntl  # type: ignore
except ImportError:
    fcntl = None  # type: ignore

try:
    import msvcrt  # type: ignore
except ImportError:
    msvcrt = None  # type: ignore

WORKER_MAGIC_MARKER = "[SIDEBAR_MAINTAINER_INTERNAL_WORKER]"
WORKER_TAG = "sidebar-maintainer-worker"
DEFAULT_MODEL = "gemini-4-hydrogen-low"
DEFAULT_DRIFT_CHECK_INTERVAL_TURNS = 3
DEFAULT_MAX_USER_CHARS = 500
DEFAULT_MAX_ASSISTANT_CHARS = 350


def configure_utf8_stdio() -> None:
    """Ensure stdin/stdout/stderr use UTF-8 on Windows consoles with legacy codepages."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def get_app_data_dir() -> str:
    raw = os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or "~/.gemini/antigravity"
    return os.path.expanduser(raw)


def get_plugin_data_dir() -> str:
    base = os.environ.get("PLUGIN_DATA")
    if base:
        base = os.path.expanduser(base)
    else:
        base = os.path.join(
            get_app_data_dir(),
            "plugin_data",
            "sidebar-maintainer",
        )
    os.makedirs(base, exist_ok=True)
    return base


def _atomic_write_json(path: str, payload: Any) -> None:
    """Atomically write JSON with brief retry on Windows PermissionError contention."""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


@contextmanager
def _file_lock(lock_path: str, blocking: bool = True, timeout_seconds: float = 10.0):
    """Cross-platform exclusive file lock using fcntl on Unix and msvcrt on Windows."""
    parent = os.path.dirname(os.path.abspath(lock_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd = open(lock_path, "a+b")
    acquired = False
    try:
        if fcntl is not None:
            flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
            try:
                fcntl.flock(fd.fileno(), flags)
                acquired = True
            except BlockingIOError:
                acquired = False
        elif msvcrt is not None:
            # Ensure at least 1 byte exists so locking byte 0 works reliably on Windows.
            fd.seek(0, os.SEEK_END)
            if fd.tell() == 0:
                fd.write(b"\0")
                fd.flush()
            deadline = time.monotonic() + timeout_seconds
            while True:
                fd.seek(0)
                try:
                    msvcrt.locking(fd.fileno(), msvcrt.LK_NBLCK, 1)
                    acquired = True
                    break
                except OSError:
                    if not blocking or time.monotonic() >= deadline:
                        acquired = False
                        break
                    time.sleep(0.02)
        else:
            acquired = True
        yield acquired
    finally:
        if acquired:
            if fcntl is not None:
                try:
                    fcntl.flock(fd.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            elif msvcrt is not None:
                try:
                    fd.seek(0)
                    msvcrt.locking(fd.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        fd.close()


def get_queue_path() -> str:
    return os.path.join(get_plugin_data_dir(), "pending_queue.json")


def enqueue_pending_job(job: Dict[str, Any]) -> None:
    """Thread/process-safe enqueue of a pending title/drift job for the background consumer."""
    qpath = get_queue_path()
    lock_path = qpath + ".lock"
    with _file_lock(lock_path, blocking=True) as acquired:
        if not acquired:
            raise TimeoutError(f"Could not acquire queue lock: {lock_path}")
        items: Dict[str, Dict[str, Any]] = {}
        if os.path.exists(qpath):
            try:
                with open(qpath, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    items = data
            except Exception:
                items = {}
        cid = str(job["conversation_id"])
        existing = items.get(cid)
        # Preserve "initial" mode if already queued as initial
        if existing and existing.get("mode") == "initial":
            job["mode"] = "initial"
        job["queued_at"] = utc_now_iso()
        items[cid] = job
        _atomic_write_json(qpath, items)


def pop_all_pending_jobs() -> Dict[str, Dict[str, Any]]:
    """Atomically read and clear pending jobs."""
    qpath = get_queue_path()
    lock_path = qpath + ".lock"
    with _file_lock(lock_path, blocking=True) as acquired:
        if not acquired:
            raise TimeoutError(f"Could not acquire queue lock: {lock_path}")
        if not os.path.exists(qpath):
            return {}
        try:
            with open(qpath, "r", encoding="utf-8") as f:
                data = json.load(f)
            items = data if isinstance(data, dict) else {}
        except Exception:
            items = {}
        _atomic_write_json(qpath, {})
        return items


def get_log_path() -> str:
    log_dir = os.path.join(get_plugin_data_dir(), "logs")
    os.makedirs(log_dir, exist_ok=True)
    return os.path.join(log_dir, "sidebar-maintainer.log")


def log(msg: str) -> None:
    try:
        path = get_log_path()
        # Simple size cap (~512 KB) to prevent unbounded growth
        if os.path.exists(path) and os.path.getsize(path) > 512 * 1024:
            rotated = path + ".old"
            try:
                os.replace(path, rotated)
            except OSError:
                pass
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


def load_config() -> Dict[str, Any]:
    defaults: Dict[str, Any] = {
        "model": DEFAULT_MODEL,
        "drift_check_interval_turns": DEFAULT_DRIFT_CHECK_INTERVAL_TURNS,
        "worker_timeout_seconds": 45,
        "turn1_race_recheck_seconds": 4.0,
        "enabled": True,
    }
    cfg_path = os.path.join(get_plugin_data_dir(), "config.json")
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                user_cfg = json.load(f)
            if isinstance(user_cfg, dict):
                defaults.update(user_cfg)
        except Exception as e:
            log(f"Failed to load config.json: {e}")
    return defaults


def get_state_path(conversation_id: str) -> str:
    state_dir = os.path.join(get_plugin_data_dir(), "conversations")
    os.makedirs(state_dir, exist_ok=True)
    safe_id = re.sub(r"[^a-zA-Z0-9._-]", "_", conversation_id)
    return os.path.join(state_dir, f"{safe_id}.json")


def load_state(conversation_id: str) -> Dict[str, Any]:
    path = get_state_path(conversation_id)
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception as e:
            log(f"Failed to read state for {conversation_id}: {e}")
    return {
        "conversation_id": conversation_id,
        "initial_done": False,
        "last_checked_step": -1,
        "last_checked_user_turns": 0,
        "last_plugin_title": "",
        "last_category": "",
        "last_emoji": "",
        "user_locked": False,
        "current_segment_start_step": 0,
        "segments": [],
        "updated_at": "",
    }


def save_state(conversation_id: str, state: Dict[str, Any]) -> None:
    path = get_state_path(conversation_id)
    state["updated_at"] = utc_now_iso()
    _atomic_write_json(path, state)


@contextmanager
def conversation_lock(conversation_id: str, blocking: bool = False):
    lock_dir = os.path.join(get_plugin_data_dir(), "locks")
    os.makedirs(lock_dir, exist_ok=True)
    safe_id = re.sub(r"[^a-zA-Z0-9._-]", "_", conversation_id)
    lock_path = os.path.join(lock_dir, f"{safe_id}.lock")
    with _file_lock(lock_path, blocking=blocking) as acquired:
        yield acquired


class ConversationClient:
    """Thin client for Antigravity's local product.v1.ConversationService."""

    def __init__(
        self,
        ls_address: Optional[str] = None,
        csrf_token: Optional[str] = None,
    ) -> None:
        self.ls_address = ls_address or os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")
        self.csrf_token = csrf_token or os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")
        if not self.ls_address:
            self.ls_address = "localhost:5387"

    def available(self) -> bool:
        return bool(self.ls_address and self.csrf_token)

    def rpc(self, method: str, payload: Dict[str, Any], timeout: int = 15) -> Dict[str, Any]:
        url = f"http://{self.ls_address}/product.v1.ConversationService/{method}"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": self.csrf_token,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"ConversationService.{method} HTTP {e.code}: {detail}") from e

    def get_conversation(self, conversation_id: str) -> Dict[str, Any]:
        return self.rpc("GetConversation", {"conversationId": conversation_id})

    def list_conversations(
        self,
        page_size: int = 20,
        include_archived: bool = False,
        page_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "pageSize": page_size,
            "includeArchived": include_archived,
        }
        if page_token:
            payload["pageToken"] = page_token
        return self.rpc("ListConversations", payload)

    def update_conversation(
        self, conversation_id: str, annotations: Dict[str, Any]
    ) -> Dict[str, Any]:
        return self.rpc(
            "UpdateConversation",
            {
                "conversationId": conversation_id,
                "annotations": annotations,
            },
        )

    def create_conversation(
        self,
        prompt_text: str,
        model: str = DEFAULT_MODEL,
        title: str = "[sidebar-maintainer-worker]",
        tags: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "title": title,
            "model": model,
            "tags": tags or [WORKER_TAG],
            "prompt": [{"text": prompt_text}],
        }
        return self.rpc("CreateConversation", payload)

    def delete_conversation(self, conversation_id: str) -> Dict[str, Any]:
        return self.rpc("DeleteConversation", {"conversationId": conversation_id})


def get_transcript_path(conversation_id: str, explicit_path: Optional[str] = None) -> str:
    if explicit_path:
        expanded = os.path.expanduser(explicit_path)
        if os.path.exists(expanded):
            return expanded
    return os.path.join(
        get_app_data_dir(),
        "brain",
        conversation_id,
        ".system_generated",
        "logs",
        "transcript.jsonl",
    )


def _extract_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts: List[str] = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                t = item.get("text") or item.get("content")
                if isinstance(t, str):
                    parts.append(t)
        return "\n".join(p.strip() for p in parts if p and p.strip()).strip()
    if isinstance(value, dict):
        for key in ("text", "content", "response", "modified_response"):
            if isinstance(value.get(key), str):
                return value[key].strip()
    return ""


def read_transcript_turns(
    transcript_path: str,
    start_step: int = 0,
    end_step: Optional[int] = None,
    max_user_chars: int = DEFAULT_MAX_USER_CHARS,
    max_assistant_chars: int = DEFAULT_MAX_ASSISTANT_CHARS,
) -> Tuple[List[Dict[str, Any]], int, int]:
    """Read condensed user/assistant turns from transcript.jsonl.

    Returns (turns, total_user_turns_in_file, max_step_index_in_file).
    Each turn dict has: step_index, role ('user'|'assistant'), text, created_at.
    """
    if not os.path.exists(transcript_path):
        return [], 0, -1

    turns: List[Dict[str, Any]] = []
    total_user_turns = 0
    max_step = -1

    with open(transcript_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue

            step_idx = obj.get("step_index")
            if isinstance(step_idx, int) and step_idx > max_step:
                max_step = step_idx

            step_type = obj.get("type")
            if step_type == "USER_INPUT":
                text = _extract_text(obj.get("content"))
                if not text:
                    continue
                total_user_turns += 1
                idx = step_idx if isinstance(step_idx, int) else max_step
                if idx < start_step:
                    continue
                if end_step is not None and idx > end_step:
                    continue
                if len(text) > max_user_chars:
                    text = text[:max_user_chars] + "…"
                turns.append(
                    {
                        "step_index": idx,
                        "role": "user",
                        "text": text,
                        "created_at": obj.get("created_at", ""),
                    }
                )
            elif step_type == "PLANNER_RESPONSE":
                # Prefer final user-facing content; ignore internal thinking & tool dumps
                text = _extract_text(
                    obj.get("content") or obj.get("response") or obj.get("modified_response")
                )
                if not text:
                    continue
                idx = step_idx if isinstance(step_idx, int) else max_step
                if idx < start_step:
                    continue
                if end_step is not None and idx > end_step:
                    continue
                if len(text) > max_assistant_chars:
                    text = text[:max_assistant_chars] + "…"
                turns.append(
                    {
                        "step_index": idx,
                        "role": "assistant",
                        "text": text,
                        "created_at": obj.get("created_at", ""),
                    }
                )

    return turns, total_user_turns, max_step


def count_user_turns_fast(transcript_path: str) -> Tuple[int, int]:
    """Fast scan of transcript.jsonl to count USER_INPUT entries and max step_index."""
    if not os.path.exists(transcript_path):
        return 0, -1
    user_turns = 0
    max_step = -1
    with open(transcript_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if '"USER_INPUT"' in line:
                try:
                    obj = json.loads(line)
                    if obj.get("type") == "USER_INPUT" and _extract_text(obj.get("content")):
                        user_turns += 1
                    si = obj.get("step_index")
                    if isinstance(si, int) and si > max_step:
                        max_step = si
                except json.JSONDecodeError:
                    pass
            elif '"step_index"' in line:
                m = re.search(r'"step_index"\s*:\s*(\d+)', line)
                if m:
                    si = int(m.group(1))
                    if si > max_step:
                        max_step = si
    return user_turns, max_step


def format_turns_for_prompt(turns: List[Dict[str, Any]], max_items: int = 12) -> str:
    selected = turns[-max_items:] if len(turns) > max_items else turns
    lines: List[str] = []
    for t in selected:
        prefix = "用户" if t["role"] == "user" else "助手"
        lines.append(f"[step {t['step_index']}] {prefix}: {t['text']}")
    return "\n".join(lines)


def parse_json_from_llm(raw_text: str) -> Dict[str, Any]:
    text = raw_text.strip()
    # Strip markdown code fences if present
    fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.S)
    if fence_match:
        text = fence_match.group(1).strip()
    else:
        # Find outermost JSON object
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            text = text[start : end + 1]
    return json.loads(text)


def run_hydrogen_low_prompt(
    client: ConversationClient,
    prompt_body: str,
    model: str = DEFAULT_MODEL,
    timeout_seconds: int = 45,
) -> Tuple[str, str]:
    """Run a one-shot ephemeral conversation on Gemini 4 Hydrogen (Low) and clean it up.

    Returns (response_text, actual_model_used).
    """
    full_prompt = (
        f"{WORKER_MAGIC_MARKER}\n"
        "You are a fast, stateless text-summarization utility. "
        "CRITICAL: Do NOT call any tools, do NOT read files, do NOT run commands. "
        "Reply directly with ONLY the requested output.\n\n"
        + prompt_body
    )

    worker_cid: Optional[str] = None
    try:
        res = client.create_conversation(
            prompt_text=full_prompt,
            model=model,
            title="[sidebar-maintainer-worker]",
            tags=[WORKER_TAG],
        )
        worker_cid = (res.get("conversation") or {}).get("id")
        if not worker_cid:
            raise RuntimeError(f"CreateConversation returned no id: {res}")

        # Immediately archive so it stays hidden from the sidebar while running
        try:
            client.update_conversation(worker_cid, {"archived": True})
        except Exception as e:
            log(f"Warning: failed to archive worker {worker_cid}: {e}")

        deadline = time.time() + timeout_seconds
        # Give the worker a brief moment to transition into RUNNING or finish
        time.sleep(0.6)
        while time.time() < deadline:
            conv = client.get_conversation(worker_cid)
            run_state = (conv.get("state") or {}).get("runState", "")
            if run_state == "RUN_STATE_IDLE":
                # Double-check transcript has a PLANNER_RESPONSE
                tpath = get_transcript_path(worker_cid)
                reply, used_model = _read_worker_reply(tpath)
                if reply:
                    return reply, used_model
            time.sleep(0.5)

        # Final attempt before timeout
        tpath = get_transcript_path(worker_cid)
        reply, used_model = _read_worker_reply(tpath)
        if reply:
            return reply, used_model
        raise TimeoutError(f"Worker {worker_cid} did not produce a reply within {timeout_seconds}s")
    finally:
        if worker_cid:
            try:
                client.delete_conversation(worker_cid)
            except Exception as e:
                log(f"Warning: failed to delete worker {worker_cid}: {e}")


def _read_worker_reply(transcript_path: str) -> Tuple[str, str]:
    if not os.path.exists(transcript_path):
        return "", ""
    reply = ""
    used_model = ""
    with open(transcript_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if obj.get("type") == "PLANNER_RESPONSE":
                text = _extract_text(
                    obj.get("content") or obj.get("response") or obj.get("modified_response")
                )
                if text:
                    reply = text
                if obj.get("model"):
                    used_model = str(obj["model"])
    return reply, used_model


def _truncate_display_width(text: str, max_width: int = 38) -> str:
    """Truncate text by visual width (CJK=2, ASCII=1) without cutting mid-ASCII-word."""
    width = 0
    cut_idx = len(text)
    for i, ch in enumerate(text):
        w = 2 if ord(ch) > 127 else 1
        if width + w > max_width:
            cut_idx = i
            break
        width += w
    if cut_idx == len(text):
        return text
    prefix = text[:cut_idx]
    # Avoid chopping an ASCII word in half
    if cut_idx < len(text) and text[cut_idx].isascii() and text[cut_idx].isalnum():
        trimmed = re.sub(r"[A-Za-z0-9_]+$", "", prefix).rstrip(" -/")
        if trimmed:
            prefix = trimmed
    return prefix.rstrip() + "…"


def format_sidebar_title(emoji: str, category: str, summary: str) -> str:
    emoji = (emoji or "💬").strip()
    category = (category or "对话").strip().replace("|", "").strip()
    summary = (summary or "").strip().replace("\n", " ").strip()
    summary = _truncate_display_width(summary, max_width=38)
    return f"{emoji} {category} | {summary}"
