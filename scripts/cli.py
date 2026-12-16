#!/usr/bin/env python3
"""CLI utility for manual sidebar maintenance, batch retitling, and on-demand memory archiving."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sys
from typing import Any, Dict, List, Optional

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from common import (  # noqa: E402
    WORKER_TAG,
    ConversationClient,
    configure_utf8_stdio,
    enqueue_pending_job,
    format_turns_for_prompt,
    get_transcript_path,
    load_config,
    load_state,
    log,
    pop_all_pending_jobs,
    read_transcript_turns,
    run_hydrogen_low_prompt,
    save_state,
)
from summarize_worker import process_conversation  # noqa: E402


def _resolve_cid(arg_cid: Optional[str]) -> str:
    cid = arg_cid or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")
    if not cid:
        raise SystemExit("Error: --conversation-id is required when ANTIGRAVITY_CONVERSATION_ID is unset.")
    return cid


def _looks_structured(title: str) -> bool:
    # Matches "<emoji/symbol> <category> | <summary>"
    return bool(re.match(r"^.{1,6}\s+[^|]{1,12}\s*\|\s*.+$", (title or "").strip()))


def cmd_retitle(args: argparse.Namespace) -> None:
    cid = _resolve_cid(args.conversation_id)
    client = ConversationClient()
    res = process_conversation(
        client=client,
        conversation_id=cid,
        mode="drift" if args.drift_only else "initial",
        force=not args.drift_only,
        wait_turn1_race=False,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))


def cmd_batch(args: argparse.Namespace) -> None:
    client = ConversationClient()
    data = client.list_conversations(page_size=min(100, args.limit), include_archived=False)
    convs = data.get("conversations") or []
    results: List[Dict[str, Any]] = []

    for conv in convs:
        cid = conv.get("id", "")
        meta = conv.get("metadata") or {}
        ann = conv.get("annotations") or {}
        if WORKER_TAG in (meta.get("tags") or []):
            continue
        if meta.get("parentConversationId"):
            continue

        old_title = str(ann.get("title") or "").strip()
        if args.only_unstructured and _looks_structured(old_title):
            results.append({"id": cid, "status": "skipped_already_structured", "title": old_title})
            continue

        if args.dry_run:
            results.append({"id": cid, "status": "would_retitle", "old_title": old_title})
            continue

        try:
            res = process_conversation(
                client=client,
                conversation_id=cid,
                mode="initial",
                force=True,
                wait_turn1_race=False,
            )
            res["id"] = cid
            res["old_title"] = old_title
            results.append(res)
        except Exception as e:
            results.append({"id": cid, "status": "error", "old_title": old_title, "error": str(e)})

    print(json.dumps({"processed": len(results), "results": results}, ensure_ascii=False, indent=2))


def cmd_segments(args: argparse.Namespace) -> None:
    cid = _resolve_cid(args.conversation_id)
    state = load_state(cid)
    tpath = get_transcript_path(cid)
    turns, total_user_turns, max_step = read_transcript_turns(tpath, start_step=0)
    output = {
        "conversation_id": cid,
        "last_plugin_title": state.get("last_plugin_title", ""),
        "user_locked": state.get("user_locked", False),
        "total_user_turns": total_user_turns,
        "max_step": max_step,
        "current_segment_start_step": state.get("current_segment_start_step", 0),
        "recorded_old_segments": state.get("segments") or [],
        "recent_user_prompts": [
            {"step_index": t["step_index"], "preview": t["text"][:120]}
            for t in turns
            if t["role"] == "user"
        ],
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))


def _slugify(text: str) -> str:
    cleaned = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", text.strip()).strip("-")
    return cleaned[:48] or "memory-segment"


def cmd_generate_memory(args: argparse.Namespace) -> None:
    cid = _resolve_cid(args.conversation_id)
    state = load_state(cid)
    tpath = get_transcript_path(cid)
    cfg = load_config()
    model = str(cfg.get("model") or "gemini-4-hydrogen-low")
    timeout_seconds = int(cfg.get("worker_timeout_seconds", 45))

    start_step: int = 0
    end_step: Optional[int] = None
    segment_title = ""

    if args.segment is not None:
        segments = state.get("segments") or []
        match = next((s for s in segments if int(s.get("index", -1)) == args.segment), None)
        if not match:
            raise SystemExit(f"Error: segment #{args.segment} not found. Run `segments` first.")
        start_step = int(match["start_step"])
        end_step = int(match["end_step"])
        segment_title = str(match.get("title") or f"segment-{args.segment}")
    else:
        if args.start_step is not None:
            start_step = args.start_step
        if args.end_step is not None:
            end_step = args.end_step
        elif state.get("current_segment_start_step", 0) > 0 and args.start_step is None:
            # Default to everything before the latest drifted segment
            start_step = 0
            end_step = max(0, int(state["current_segment_start_step"]) - 1)
            segment_title = "历史旧主题片段"

    turns, _, max_step = read_transcript_turns(
        tpath,
        start_step=start_step,
        end_step=end_step,
        max_user_chars=1200,
        max_assistant_chars=900,
    )
    if not turns:
        raise SystemExit(f"Error: no turns found in step range [{start_step}, {end_step}].")

    actual_end = end_step if end_step is not None else max_step
    transcript_excerpt = format_turns_for_prompt(turns, max_items=40)
    topic_hint = f"用户指定的聚焦主题：{args.topic}\n" if args.topic else ""

    prompt = (
        "请将以下历史对话片段整理成一份结构清晰、可复用的中文 Markdown 记忆总结文档。\n"
        f"{topic_hint}"
        "要求：\n"
        "1. 第一行使用 `# <简明中文标题>`。\n"
        "2. 包含以下小节（无内容的小节可省略）：\n"
        "   - `## 背景与目标`\n"
        "   - `## 核心结论与决策`\n"
        "   - `## 关键命令 / 代码 / 文件要点`\n"
        "   - `## 遗留问题与后续待办`\n"
        "3. 信息密度高、准确忠于原对话，不编造未提及内容。\n"
        "4. 直接输出 Markdown 正文，不要外包多余解释。\n\n"
        f"历史对话片段（step {start_step} ~ {actual_end}）：\n{transcript_excerpt}"
    )

    client = ConversationClient()
    md_body, used_model = run_hydrogen_low_prompt(
        client, prompt, model=model, timeout_seconds=timeout_seconds
    )

    # Extract title from first markdown heading if present
    first_line = md_body.strip().splitlines()[0] if md_body.strip() else ""
    heading = first_line.lstrip("#").strip() if first_line.startswith("#") else (segment_title or "对话记忆总结")
    today = datetime.date.today().isoformat()
    slug = _slugify(heading)

    frontmatter = (
        "---\n"
        f"source_conversation: {cid}\n"
        f"step_range: [{start_step}, {actual_end}]\n"
        f"generated_at: {datetime.datetime.now().isoformat(timespec='seconds')}\n"
        f"summarized_by: {used_model or model}\n"
        "---\n\n"
        f"> 来源对话：[查看原对话](conversation://{cid})（step `{start_step}` ~ `{actual_end}`）\n\n"
    )
    full_markdown = frontmatter + md_body.strip() + "\n"

    saved_paths: List[str] = []
    if args.workspace_dir:
        mem_dir = os.path.join(args.workspace_dir, ".agents", "memories")
        os.makedirs(mem_dir, exist_ok=True)
        ws_path = os.path.join(mem_dir, f"{today}-{slug}.md")
        with open(ws_path, "w", encoding="utf-8") as f:
            f.write(full_markdown)
        saved_paths.append(ws_path)

    if args.output:
        os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(full_markdown)
        saved_paths.append(args.output)

    result = {
        "status": "generated",
        "title": heading,
        "suggested_artifact_filename": f"memory-{today}-{slug}.md",
        "step_range": [start_step, actual_end],
        "model": used_model or model,
        "saved_paths": saved_paths,
        "markdown": full_markdown,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))


MAX_QUEUE_RETRIES = 3


def cmd_drain_queue(args: argparse.Namespace) -> None:
    client = ConversationClient()
    jobs = pop_all_pending_jobs()
    results: List[Dict[str, Any]] = []
    for cid, job in jobs.items():
        try:
            res = process_conversation(
                client=client,
                conversation_id=cid,
                mode=str(job.get("mode") or "initial"),
                transcript_path=job.get("transcript_path"),
                force=False,
                wait_turn1_race=False,
            )
            res["id"] = cid
            results.append(res)
        except Exception as e:
            retries = int(job.get("retry_count", 0)) + 1
            requeued = False
            if retries <= MAX_QUEUE_RETRIES:
                retry_job = dict(job)
                retry_job["retry_count"] = retries
                retry_job["last_error"] = str(e)
                try:
                    enqueue_pending_job(retry_job)
                    requeued = True
                except Exception as eq_err:
                    log(f"drain-queue failed to re-enqueue cid={cid}: {eq_err}")
            log(
                f"drain-queue error cid={cid} (retry {retries}/{MAX_QUEUE_RETRIES}, "
                f"requeued={requeued}): {e}"
            )
            results.append(
                {
                    "id": cid,
                    "status": "error",
                    "error": str(e),
                    "retry_count": retries,
                    "requeued": requeued,
                }
            )
    print(json.dumps({"drained": len(results), "results": results}, ensure_ascii=False, indent=2))


def cmd_lock(args: argparse.Namespace) -> None:
    cid = _resolve_cid(args.conversation_id)
    state = load_state(cid)
    state["user_locked"] = args.lock_value
    save_state(cid, state)
    print(json.dumps({"conversation_id": cid, "user_locked": state["user_locked"]}, ensure_ascii=False))


def main() -> None:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Antigravity Sidebar Maintainer CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_retitle = sub.add_parser("retitle", help="Summarize and update title for a conversation")
    p_retitle.add_argument("--conversation-id", default=None)
    p_retitle.add_argument("--drift-only", action="store_true", help="Only update if topic drift is detected")
    p_retitle.set_defaults(func=cmd_retitle)

    p_batch = sub.add_parser("batch", help="Batch retitle recent sidebar conversations")
    p_batch.add_argument("--limit", type=int, default=15)
    p_batch.add_argument("--only-unstructured", action="store_true", help="Skip titles already in '<emoji> <cat> | <summary>' format")
    p_batch.add_argument("--dry-run", action="store_true")
    p_batch.set_defaults(func=cmd_batch)

    p_seg = sub.add_parser("segments", help="Inspect topic drift segments and user turns for a conversation")
    p_seg.add_argument("--conversation-id", default=None)
    p_seg.set_defaults(func=cmd_segments)

    p_mem = sub.add_parser("generate-memory", help="Generate Markdown memory summary for an older segment")
    p_mem.add_argument("--conversation-id", default=None)
    p_mem.add_argument("--segment", type=int, default=None, help="Recorded segment index from `segments`")
    p_mem.add_argument("--start-step", type=int, default=None)
    p_mem.add_argument("--end-step", type=int, default=None)
    p_mem.add_argument("--topic", default=None, help="Optional topic focus hint")
    p_mem.add_argument("--workspace-dir", default=None, help="If provided, also mirror to <workspace>/.agents/memories/")
    p_mem.add_argument("--output", default=None, help="Optional explicit output path")
    p_mem.set_defaults(func=cmd_generate_memory)

    p_drain = sub.add_parser("drain-queue", help="Process all pending jobs queued by the Stop hook")
    p_drain.set_defaults(func=cmd_drain_queue)

    p_lock = sub.add_parser("lock", help="Lock conversation title against automatic updates")
    p_lock.add_argument("--conversation-id", default=None)
    p_lock.set_defaults(func=cmd_lock, lock_value=True)

    p_unlock = sub.add_parser("unlock", help="Unlock conversation title for automatic updates")
    p_unlock.add_argument("--conversation-id", default=None)
    p_unlock.set_defaults(func=cmd_lock, lock_value=False)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
