"""Multi-agent team orchestrator running specialist roles sequentially on top of AgentSessionManager."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any, Awaitable, Callable, Optional

from .agent_service import AgentSessionManager
from .cloud_reviewer import _today_str as _reviewer_today_str, run_cloud_review
from .config import AgentRoleConfig, AppSettings, get_agent_role, save_settings

EventCallback = Callable[[dict[str, Any]], Awaitable[None]]

ORCHESTRATION_PIPELINES: list[dict[str, Any]] = [
    {
        "id": "plan_code_review",
        "name": "Plan → Code → Review",
        "description": "Planner maps the edits, Coder implements them, and Reviewer audits the diff.",
        "roles": ["planner", "coder", "reviewer"],
    },
    {
        "id": "code_review",
        "name": "Code → Review",
        "description": "Coder implements the change, then Reviewer audits the resulting diff for bugs.",
        "roles": ["coder", "reviewer"],
    },
    {
        "id": "boss_review",
        "name": "Boss → Review",
        "description": "Boss delegates focused low-context subtasks to specialists, then Reviewer audits the final diff.",
        "roles": ["boss", "reviewer"],
    },
    {
        "id": "code_test_review",
        "name": "Code → Test → Review",
        "description": "Coder implements, Tester verifies entrypoints & tests, Reviewer audits the diff.",
        "roles": ["coder", "tester", "reviewer"],
    },
    {
        "id": "plan_code_test_review",
        "name": "Full Team (Plan → Code → Test → Review)",
        "description": "Complete 4-agent workflow with architecture plan, implementation, tests, and audit.",
        "roles": ["planner", "coder", "tester", "reviewer"],
    },
]


def get_pipeline(pipeline_id: str) -> Optional[dict[str, Any]]:
    target = (pipeline_id or "").strip()
    for p in ORCHESTRATION_PIPELINES:
        if p["id"] == target:
            return p
    return None


def _trim_handoff(text: str, max_chars: int = 3500) -> str:
    cleaned = (text or "").strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 240] + "\n...[trimmed for handoff]...\n" + cleaned[-200:]


def _build_stage_prompt(
    role: AgentRoleConfig,
    original_prompt: str,
    prior_steps: list[dict[str, Any]],
) -> str:
    """Build a focused, token-efficient handoff prompt for a specialist stage."""
    parts = [f"## User Request\n{original_prompt.strip()}"]
    if prior_steps:
        handoff_blocks: list[str] = []
        for prev in prior_steps:
            prev_out = _trim_handoff(prev.get("content") or "", max_chars=2600)
            if prev_out:
                handoff_blocks.append(
                    f"### Output from {prev.get('role_icon', '')} {prev.get('role_name', 'Agent')}\n{prev_out}"
                )
        if handoff_blocks:
            parts.append("## Prior Team Handoff\n" + "\n\n".join(handoff_blocks))

    if role.id == "planner":
        parts.append(
            "## Your Task (Planner)\n"
            "Inspect the relevant files and produce a concise, file-by-file implementation plan "
            "for the Coder. Call out existing imports/contracts that must be preserved. Do NOT edit files."
        )
    elif role.id == "boss":
        parts.append(
            "## Your Task (Boss / Lead Orchestrator)\n"
            "Break this request into small, focused subtasks and delegate implementation/verification via "
            "`delegate_to_specialist(role_id, task)` so each specialist runs with fresh, low context. "
            "Ensure real files are created/modified on disk, then summarize exact files changed for the Reviewer."
        )
    elif role.id == "coder":
        parts.append(
            "## Your Task (Coder)\n"
            "Implement the request (following the Planner's plan if provided) using minimal, surgical edits. "
            "Verify real workspace paths on disk (`list_dir`) and create any missing directories/files before editing. "
            "Preserve all existing working code and imports. Summarize the exact files you modified."
        )
    elif role.id == "tester":
        parts.append(
            "## Your Task (Tester)\n"
            "Verify the changes in the workspace: check syntax, import real entrypoints, and run or add "
            "focused tests. Report exact verification results."
        )
    elif role.id == "reviewer":
        parts.append(
            "## Your Task (Reviewer)\n"
            "Inspect the current Git diff and modified files for bugs, broken imports, unintended deletions, "
            "or regressions. Start with a Verdict (`LGTM`, `MINOR ISSUES`, or `NEEDS FIXES`) and concise findings."
        )
    else:
        parts.append(
            f"## Your Task ({role.name})\n"
            "Complete your specialist stage based on the user request and prior handoff above."
        )

    return "\n\n".join(parts)


async def run_orchestrated_workflow(
    agent_manager: AgentSessionManager,
    session_id: str,
    workspace_path: str,
    prompt: str,
    attachments: list[dict[str, Any]],
    settings: AppSettings,
    emit: EventCallback,
    pipeline_id: str,
    project_id: str = "",
    project_memory: str = "",
    cross_project_context: str = "",
    use_cloud_reviewer: bool = False,
) -> dict[str, Any]:
    """Execute a multi-agent team pipeline and stream live per-stage step cards."""
    pipeline = get_pipeline(pipeline_id) or ORCHESTRATION_PIPELINES[0]
    role_ids: list[str] = list(pipeline["roles"])

    stages: list[AgentRoleConfig] = []
    for rid in role_ids:
        role = get_agent_role(settings, rid)
        if role is not None:
            stages.append(role)

    if not stages:
        raise ValueError("No enabled specialist agent roles found for this pipeline.")

    total_steps = len(stages)
    completed_steps: list[dict[str, Any]] = []
    all_tool_calls: list[dict[str, Any]] = []
    all_thoughts: list[str] = []
    total_in = 0
    total_out = 0

    for idx, role in enumerate(stages):
        step_record: dict[str, Any] = {
            "step_index": idx,
            "total_steps": total_steps,
            "role_id": role.id,
            "role_name": role.name,
            "role_icon": role.icon or "⚡",
            "status": "running",
            "content": "",
            "tool_calls": [],
            "source": "local",
        }
        await emit({"type": "orchestration_step", "step": dict(step_record)})
        await emit(
            {
                "type": "heartbeat",
                "phase": "connecting",
                "detail": f"{role.icon} {role.name} ({idx + 1}/{total_steps})",
                "elapsed_sec": 0,
                "idle_sec": 0,
                "state": "active",
                "chunks": 0,
            }
        )

        # Optional Cloud Reviewer fast-path for the Reviewer stage
        used_cloud = False
        if (
            role.id == "reviewer"
            and use_cloud_reviewer
            and settings.cloud_reviewer.primary_backend != "off"
            and not settings.demo_mode
        ):
            coder_summary = next(
                (s["content"] for s in reversed(completed_steps) if s["role_id"] in ("coder", "boss")),
                "",
            )
            try:
                cloud_res = await run_cloud_review(
                    workspace_path=workspace_path,
                    cfg=settings.cloud_reviewer,
                    user_prompt=prompt,
                    assistant_summary=coder_summary,
                )
                if cloud_res.get("ok") and cloud_res.get("review_markdown"):
                    today = _reviewer_today_str()
                    cr = settings.cloud_reviewer
                    if cr.daily_review_date != today:
                        cr.daily_review_date = today
                        cr.daily_review_count = 1
                    else:
                        cr.daily_review_count = max(0, int(cr.daily_review_count or 0)) + 1
                    save_settings(settings)

                    used_cloud = True
                    step_record["status"] = "done"
                    step_record["source"] = f"cloud:{cloud_res.get('backend_used', 'cloud')}"
                    step_record["content"] = cloud_res["review_markdown"]
                    completed_steps.append(step_record)
                    await emit({"type": "orchestration_step", "step": dict(step_record)})
            except Exception:
                used_cloud = False

        if used_cloud:
            continue

        # Run specialist stage through AgentSessionManager with isolated UUID sub-session
        sub_session_id = str(
            uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"antigravity-studio:{session_id}:role:{role.id}",
            )
        )
        stage_prompt = _build_stage_prompt(role, prompt, completed_steps)
        stage_attachments = attachments if idx == 0 else []

        async def _stage_emit(ev: dict[str, Any], cur_role: AgentRoleConfig = role, cur_idx: int = idx) -> None:
            etype = ev.get("type")
            if etype in ("approval_request", "approval_resolved", "tool_call", "compaction"):
                # Forward interactive approvals & tool calls directly to the active session UI
                if etype == "tool_call" and ev.get("tool_call"):
                    tc = dict(ev["tool_call"])
                    tc["role_name"] = cur_role.name
                    await emit({"type": "tool_call", "tool_call": tc})
                    return
                await emit(ev)
            elif etype == "heartbeat":
                hb = dict(ev)
                detail = hb.get("detail") or ""
                prefix = f"{cur_role.icon} {cur_role.name} ({cur_idx + 1}/{total_steps})"
                hb["detail"] = f"{prefix} · {detail}" if detail else prefix
                await emit(hb)
            elif etype == "text_delta":
                step_record["content"] += ev.get("delta") or ""
                await emit(
                    {
                        "type": "orchestration_step_delta",
                        "step_index": cur_idx,
                        "delta": ev.get("delta") or "",
                    }
                )
            elif etype == "thought_delta":
                await emit(ev)

        try:
            res = await agent_manager.run_turn(
                session_id=sub_session_id,
                workspace_path=workspace_path,
                prompt=stage_prompt,
                attachments=stage_attachments,
                settings=settings,
                emit=_stage_emit,
                project_id=project_id,
                project_memory=project_memory,
                cross_project_context=cross_project_context,
                role=role,
            )
        except asyncio.CancelledError:
            await agent_manager.cancel_turn(sub_session_id)
            raise
        except Exception as exc:
            step_record["status"] = "error"
            step_record["content"] = f"Stage failed: {exc}"
            completed_steps.append(step_record)
            await emit({"type": "orchestration_step", "step": dict(step_record)})
            raise

        step_record["status"] = "done"
        step_record["content"] = res.get("content", "") or step_record["content"]
        step_record["tool_calls"] = res.get("tool_calls", [])
        completed_steps.append(step_record)
        all_tool_calls.extend(step_record["tool_calls"])
        if res.get("thoughts"):
            all_thoughts.append(f"[{role.name}]\n{res['thoughts']}")

        stage_usage = res.get("usage") or {}
        total_in += int(stage_usage.get("input_tokens", 0) or 0)
        total_out += int(stage_usage.get("output_tokens", 0) or 0)

        await emit({"type": "orchestration_step", "step": dict(step_record)})

    # Build concise final summary from the completed stages
    summary_parts = [f"### Team Workflow Complete: {pipeline['name']}"]
    for st in completed_steps:
        src_badge = f" _({st['source']})_" if st["source"] != "local" else ""
        snippet = _trim_handoff(st["content"], max_chars=1800)
        summary_parts.append(
            f"#### {st['role_icon']} {st['role_name']}{src_badge}\n{snippet}"
        )
    final_content = "\n\n".join(summary_parts)

    return {
        "content": final_content,
        "thoughts": "\n\n".join(all_thoughts),
        "tool_calls": all_tool_calls,
        "usage": {
            "input_tokens": total_in,
            "output_tokens": total_out,
            "total_tokens": total_in + total_out,
            "agent_role_id": "orchestrator",
            "agent_role_name": f"Team: {pipeline['name']}",
            "agent_role_icon": "🤖",
            "orchestration_pipeline": pipeline["id"],
            "orchestration_steps": completed_steps,
        },
    }
