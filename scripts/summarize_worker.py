#!/usr/bin/env python3
"""Background worker that classifies, titles, and detects topic drift via Gemini 4 Hydrogen (Low)."""

from __future__ import annotations

import json
import os
import sys
import time
from typing import Any, Dict, List, Optional

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from common import (  # noqa: E402
    WORKER_TAG,
    ConversationClient,
    configure_utf8_stdio,
    conversation_lock,
    format_sidebar_title,
    format_turns_for_prompt,
    get_transcript_path,
    load_config,
    load_state,
    log,
    parse_json_from_llm,
    read_transcript_turns,
    run_hydrogen_low_prompt,
    save_state,
    utc_now_iso,
)


def build_initial_title_prompt(turns_text: str) -> str:
    return (
        "请阅读以下对话内容，为它在左侧边栏生成一个简洁、结构化的中文标题。\n"
        "要求：\n"
        "1. 标题格式严格为：`<emoji> <分类> | <简短核心摘要>`。\n"
        "2. 分类为 2~4 个中文字，可参考但不限于：后端、前端、部署、学习、讨论、调试、架构、工具、数据库、移动端、文档、脚本 等——"
        "**鼓励根据实际主题自由提炼最贴切的新分类**。\n"
        "3. 选择 1 个最能代表该分类或主题的直观 Emoji（如 ⚙️、🎨、🚀、📚、💬、🐛、🧩、🛠️、🗄️、📱、🐳 等）。\n"
        "4. 摘要为 6~15 个中文字（可含必要英文技术词如 Dockerfile、JWT、React），直接说清核心动作或问题（如“新增订单幂等校验”“学习 Dockerfile 指令”“安卓开发技术栈选型”）。\n"
        "5. 仅输出合法 JSON，不要输出任何解释或代码块，格式如下：\n"
        '{"emoji": "📚", "category": "学习", "summary": "Dockerfile 多阶段构建", "topic_brief": "一句话概括本段核心主题"}\n\n'
        f"对话内容：\n{turns_text}"
    )


def build_drift_check_prompt(
    current_title: str,
    segments: List[Dict[str, Any]],
    recent_turns_text: str,
) -> str:
    history_lines = []
    for seg in segments[-5:]:
        history_lines.append(
            f"- 片段#{seg.get('index')} (steps {seg.get('start_step')}~{seg.get('end_step')}): "
            f"{seg.get('title')} — {seg.get('summary', '')}"
        )
    history_block = "\n".join(history_lines) if history_lines else "（暂无历史分段）"

    return (
        "你是一个侧边栏标题维护助手，需要判断对话的最新内容是否发生了**明显的大话题切换（主题偏移）**。\n"
        "判定标准（务必严格防抖）：\n"
        "- 如果用户只是在原主题下继续追问、深入排查、补充细节、修同类问题或推进同一项任务 -> `drifted` 必须为 `false`。\n"
        "- 只有当用户明确转向了**完全不同的新任务、新领域或新问题**（例如原本在学 Dockerfile，后来改成排查前端 CSS 或讨论安卓技术栈）-> `drifted` 才设为 `true`。\n"
        "- 当 `drifted` 为 `true` 时，根据**最新对话内容**生成新的中文分类标题（允许自由创造最贴切的 2~4 字新分类与对应 Emoji），并用 1~2 句话总结偏移前的旧主题要点（`previous_segment_summary`）。\n"
        "仅输出合法 JSON，不要输出任何额外解释或代码块：\n"
        '{\n'
        '  "drifted": false,\n'
        '  "reason": "简短判定依据",\n'
        '  "emoji": "若drifted为true则填新emoji，否则空字符串",\n'
        '  "category": "若drifted为true则填2~4字新分类，否则空字符串",\n'
        '  "summary": "若drifted为true则填6~15字新摘要，否则空字符串",\n'
        '  "previous_segment_summary": "若drifted为true则用1~2句话总结切换前的旧主题进展，否则空字符串"\n'
        '}\n\n'
        f"当前侧边栏标题：{current_title}\n"
        f"历史分段：\n{history_block}\n\n"
        f"最新对话片段：\n{recent_turns_text}"
    )


def process_conversation(
    client: ConversationClient,
    conversation_id: str,
    mode: str,
    transcript_path: Optional[str] = None,
    force: bool = False,
    wait_turn1_race: bool = True,
) -> Dict[str, Any]:
    """Core processing routine usable by both Stop hook worker and manual CLI."""
    cfg = load_config()
    model = str(cfg.get("model") or "gemini-4-hydrogen-low")
    timeout_seconds = int(cfg.get("worker_timeout_seconds", 45))

    with conversation_lock(conversation_id, blocking=force) as acquired:
        if not acquired:
            log(f"Skip cid={conversation_id}: another worker holds the lock")
            return {"status": "skipped", "reason": "locked_by_another_worker"}

        conv = client.get_conversation(conversation_id)
        metadata = conv.get("metadata") or {}
        annotations = conv.get("annotations") or {}

        # Safety filters: never touch worker conversations, subagent children, or archived items (unless forced)
        meta_tags = metadata.get("tags") or []
        if WORKER_TAG in meta_tags:
            return {"status": "skipped", "reason": "worker_conversation"}
        if metadata.get("parentConversationId") and not force:
            return {"status": "skipped", "reason": "child_subagent_conversation"}
        if annotations.get("archived") and not force:
            return {"status": "skipped", "reason": "archived_conversation"}

        state = load_state(conversation_id)
        current_title = str(annotations.get("title") or "").strip()

        # Respect user's manual title edits unless force=True
        if (
            not force
            and state.get("initial_done")
            and state.get("last_plugin_title")
            and current_title
            and current_title != state["last_plugin_title"]
        ):
            state["user_locked"] = True
            save_state(conversation_id, state)
            log(
                f"Detected manual rename for cid={conversation_id}: "
                f"expected={state['last_plugin_title']!r}, actual={current_title!r}; marking user_locked=True"
            )
            return {"status": "skipped", "reason": "user_manually_renamed"}

        tpath = get_transcript_path(conversation_id, transcript_path)
        if mode == "initial" or force or not state.get("initial_done"):
            turns, total_user_turns, max_step = read_transcript_turns(tpath, start_step=0)
            if not turns:
                return {"status": "skipped", "reason": "empty_transcript"}

            prompt = build_initial_title_prompt(format_turns_for_prompt(turns, max_items=10))
            raw_reply, used_model = run_hydrogen_low_prompt(
                client, prompt, model=model, timeout_seconds=timeout_seconds
            )
            parsed = parse_json_from_llm(raw_reply)
            new_title = format_sidebar_title(
                str(parsed.get("emoji") or "💬"),
                str(parsed.get("category") or "对话"),
                str(parsed.get("summary") or "新对话"),
            )
            category = str(parsed.get("category") or "对话").strip()
            emoji = str(parsed.get("emoji") or "💬").strip()
            topic_brief = str(parsed.get("topic_brief") or "").strip()

            _apply_title_and_tags(client, conversation_id, new_title, category, annotations)

            # Turn 1 race guard: Antigravity's built-in title generator runs asynchronously near conversation start.
            if wait_turn1_race and not force and total_user_turns == 1:
                recheck_delay = float(cfg.get("turn1_race_recheck_seconds", 4.0))
                if recheck_delay > 0:
                    time.sleep(recheck_delay)
                    latest_conv = client.get_conversation(conversation_id)
                    latest_title = str((latest_conv.get("annotations") or {}).get("title") or "").strip()
                    if latest_title and latest_title != new_title and latest_title != current_title:
                        log(
                            f"Turn 1 host title race detected for cid={conversation_id}: "
                            f"host wrote {latest_title!r}, re-applying {new_title!r}"
                        )
                        _apply_title_and_tags(
                            client,
                            conversation_id,
                            new_title,
                            category,
                            latest_conv.get("annotations") or {},
                        )

            state["initial_done"] = True
            state["user_locked"] = False
            state["last_checked_step"] = max_step
            state["last_checked_user_turns"] = total_user_turns
            state["last_plugin_title"] = new_title
            state["last_category"] = category
            state["last_emoji"] = emoji
            if not state.get("segments"):
                state["current_segment_start_step"] = 0
                state["current_segment_brief"] = topic_brief
            save_state(conversation_id, state)
            log(
                f"Initial/forced title updated cid={conversation_id} model={used_model} -> {new_title!r}"
            )
            return {
                "status": "updated",
                "mode": "initial" if not force else "force",
                "title": new_title,
                "category": category,
                "model": used_model,
            }

        # mode == "drift"
        last_step = int(state.get("last_checked_step", -1))
        recent_turns, total_user_turns, max_step = read_transcript_turns(
            tpath, start_step=max(0, last_step + 1)
        )
        if not recent_turns:
            return {"status": "skipped", "reason": "no_new_turns"}

        prompt = build_drift_check_prompt(
            current_title=current_title or state.get("last_plugin_title", ""),
            segments=state.get("segments") or [],
            recent_turns_text=format_turns_for_prompt(recent_turns, max_items=10),
        )
        raw_reply, used_model = run_hydrogen_low_prompt(
            client, prompt, model=model, timeout_seconds=timeout_seconds
        )
        parsed = parse_json_from_llm(raw_reply)
        drifted = bool(parsed.get("drifted", False))
        reason = str(parsed.get("reason") or "").strip()

        state["last_checked_step"] = max_step
        state["last_checked_user_turns"] = total_user_turns

        if drifted and parsed.get("summary"):
            old_title = current_title or state.get("last_plugin_title", "")
            old_start = int(state.get("current_segment_start_step", 0))
            # Old segment ends right before the first new turn of the drifted slice
            first_recent_step = recent_turns[0]["step_index"]
            old_end = max(old_start, first_recent_step - 1)
            prev_summary = (
                str(parsed.get("previous_segment_summary") or "").strip()
                or str(state.get("current_segment_brief") or "").strip()
            )

            segments = list(state.get("segments") or [])
            segments.append(
                {
                    "index": len(segments) + 1,
                    "start_step": old_start,
                    "end_step": old_end,
                    "title": old_title,
                    "category": state.get("last_category", ""),
                    "summary": prev_summary,
                    "archived_at": utc_now_iso(),
                }
            )
            state["segments"] = segments
            state["current_segment_start_step"] = first_recent_step

            new_title = format_sidebar_title(
                str(parsed.get("emoji") or "💬"),
                str(parsed.get("category") or "对话"),
                str(parsed.get("summary") or "新主题"),
            )
            category = str(parsed.get("category") or "对话").strip()
            emoji = str(parsed.get("emoji") or "💬").strip()

            _apply_title_and_tags(client, conversation_id, new_title, category, annotations)
            state["last_plugin_title"] = new_title
            state["last_category"] = category
            state["last_emoji"] = emoji
            state["current_segment_brief"] = reason
            save_state(conversation_id, state)
            log(
                f"Drift detected cid={conversation_id} model={used_model}: "
                f"{old_title!r} -> {new_title!r} (reason: {reason})"
            )
            return {
                "status": "drifted_and_updated",
                "old_title": old_title,
                "title": new_title,
                "category": category,
                "reason": reason,
                "segment_recorded": segments[-1],
                "model": used_model,
            }

        save_state(conversation_id, state)
        log(f"Drift check negative cid={conversation_id} model={used_model} (reason: {reason})")
        return {
            "status": "unchanged",
            "title": current_title,
            "reason": reason,
            "model": used_model,
        }


def _apply_title_and_tags(
    client: ConversationClient,
    conversation_id: str,
    new_title: str,
    category: str,
    existing_annotations: Dict[str, Any],
) -> None:
    existing_tags = list(existing_annotations.get("tags") or [])
    # Replace previous cat:* tag while keeping any custom user tags
    cleaned_tags = [t for t in existing_tags if not str(t).startswith("cat:")]
    if category:
        cleaned_tags.append(f"cat:{category}")
    update_payload: Dict[str, Any] = {"title": new_title}
    if cleaned_tags:
        update_payload["tags"] = cleaned_tags
    client.update_conversation(conversation_id, update_payload)


def main() -> None:
    configure_utf8_stdio()
    if len(sys.argv) < 2:
        return
    job_path = sys.argv[1]
    try:
        with open(job_path, "r", encoding="utf-8") as f:
            job = json.load(f)
    except Exception as e:
        log(f"Worker failed to read job {job_path}: {e}")
        return
    finally:
        try:
            os.remove(job_path)
        except OSError:
            pass

    client = ConversationClient()
    if not client.available():
        log("Worker aborted: Language Server env vars missing")
        return

    try:
        result = process_conversation(
            client=client,
            conversation_id=job["conversation_id"],
            mode=job.get("mode", "initial"),
            transcript_path=job.get("transcript_path"),
            force=False,
            wait_turn1_race=True,
        )
        log(f"Worker finished cid={job['conversation_id']}: {json.dumps(result, ensure_ascii=False)}")
    except Exception as e:
        log(f"Worker exception cid={job.get('conversation_id')}: {e}")


if __name__ == "__main__":
    main()
