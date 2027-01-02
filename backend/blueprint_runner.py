"""Architect Boss (Google AI Pro) Skeleton Builder + Stateless TODO.md Micro-Task Runner.

Implements the flipped local-coding workflow:
  1. Architect Boss (`agy` CLI / Google AI Pro) designs architecture, locks READ-ONLY
     contract files, writes typed stubs (`NotImplementedError` / `TODO`), and populates
     atomic 1-2 file tasks in `TODO.md`.
  2. Stateless Micro-Task Runner executes ONE task at a time on the local Coder LLM
     with a fresh zero-history context window and strict context diet.
  3. Scope Guardrail detects (and optionally reverts) out-of-scope edits to read-only files.
  4. Zero-Token Verification Gate runs deterministic CLI checks (lint/typecheck/tests),
     feeds trimmed stderr back to the local Coder (up to MAX_RETRIES=3), and only invokes
     the Context-Aware Reviewer once checks pass — or prepares a token-minimal Escalation
     packet for Architect Boss if retries are exhausted.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import re
import shlex
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from .agent_service import AgentSessionManager
from .cloud_reviewer import (
    _collect_repo_tree,
    _looks_like_quota_error,
    _strip_ansi,
    _today_str,
    run_cloud_review,
    run_local_review,
)
from .config import AgentRoleConfig, AppSettings, CloudReviewerConfig, get_agent_role, save_settings

ProgressCallback = Callable[[dict[str, Any]], Awaitable[None]]

_TASK_HEADER_RE = re.compile(
    r"^###\s+(?:\[(?P<id_b>[^\]]+)\]|(?P<id_p>[A-Za-z0-9._-]+))\s*[:\-–—]\s*(?P<title>.+?)\s*$"
)


def build_architect_prompt(feature_description: str, extra_notes: str = "") -> str:
    """Build the token-frugal Lead Architect prompt for Google AI Pro (`agy` CLI)."""
    notes_block = f"\nAdditional constraints from user:\n{extra_notes.strip()}\n" if extra_notes.strip() else ""
    return (
        "You are acting as the Lead Architect. Your job is to design the architecture, "
        "scaffold the exact file stubs, and write strict micro-task specs so a smaller local LLM "
        "(9B-12B via Ollama) can implement the logic one file at a time without drifting or breaking "
        "cross-file contracts.\n\n"
        f"Feature / Milestone to scaffold:\n{feature_description.strip()}\n"
        f"{notes_block}\n"
        "Follow these rules strictly to maximize quality while conserving tokens:\n\n"
        "1. **Audit First:** Inspect the current directory structure, `AGENTS.md` (if present), "
        "and any existing files this feature touches so you reuse existing patterns, types, and helpers.\n"
        "2. **Lock the Contracts:** If this feature needs shared types, schemas, interfaces, or core "
        "state definitions, write them completely in their dedicated file(s). Mark these files as "
        "`READ-ONLY` in the task specs below so the local model never alters them.\n"
        "3. **Write Stub Files Only (Do NOT Implement Full Logic):**\n"
        "   - Create or update the target files with exact imports, class/function names, complete "
        "type annotations, and clear docstrings.\n"
        "   - Inside every docstring, explicitly state: expected inputs, return shape, side effects, "
        "and edge cases to handle.\n"
        "   - Leave function bodies as `raise NotImplementedError(\"TODO: <Task ID>\")` "
        "(or `throw new Error(\"TODO: <Task ID>\")` for JS/TS).\n"
        "   - Do NOT spend tokens writing full implementation logic yourself.\n"
        "4. **Create or Update `TODO.md` with Stateless Micro-Tasks:**\n"
        "   Break the implementation into sequential, atomic tasks. Each task must touch **at most 1-2 files** "
        "and be solvable in a fresh context window with zero prior chat history. Use this EXACT format for every task:\n\n"
        "   ### [T1]: Short descriptive title\n"
        "   - **Status:** `[ ]`\n"
        "   - **Files to Edit (Allowed):** `path/to/file.py`\n"
        "   - **Files to Read Only (Context):** `path/to/types.py`, `AGENTS.md`\n"
        "   - **Goal:** 2-3 sentences describing the exact behavior to implement in the stubbed functions.\n"
        "   - **Constraints:** Explicit rules (e.g., \"Do not change function signatures\", \"Do not add dependencies\", \"Return [] on empty input\").\n"
        "   - **Verification Command:** `pytest tests/test_foo.py` (exact deterministic CLI command to verify this task)\n\n"
        "5. **Write Failing Unit Tests (Recommended when applicable):** If the feature has clear logic boundaries, "
        "create focused unit tests now so the local model has an immediate pass/fail verification target.\n\n"
        "When finished, output ONLY a concise summary of the contract/stub files created and the Task IDs added to `TODO.md`."
    )


def _parse_file_list(raw: str) -> list[str]:
    if not raw:
        return []
    cleaned = raw.strip()
    if cleaned.lower() in ("none", "n/a", "null", "-", "—"):
        return []
    # Prefer backticked paths if present; otherwise split by commas
    backticked = re.findall(r"`([^`]+)`", cleaned)
    candidates = backticked if backticked else re.split(r"[,;]+", cleaned)
    out: list[str] = []
    seen: set[str] = set()
    for item in candidates:
        p = item.strip().strip("`'\"()[]").replace("\\", "/")
        p = re.sub(r"^\./", "", p)
        if not p or p.lower() in ("none", "n/a", "read-only", "read only"):
            continue
        # Strip trailing notes like "path/to/file.py (read-only)"
        p = re.split(r"\s+\(", p, maxsplit=1)[0].strip()
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return out


def _extract_field(block_lines: list[str], prefixes: tuple[str, ...]) -> str:
    for ln in block_lines:
        stripped = ln.strip()
        # Strip leading markdown bullet and bold markers
        norm = re.sub(r"^[-*•]\s*", "", stripped)
        norm_no_bold = norm.replace("**", "")
        low = norm_no_bold.lower()
        for pref in prefixes:
            if low.startswith(pref.lower()):
                val = norm_no_bold[len(pref) :].strip()
                if val.startswith(":"):
                    val = val[1:].strip()
                return val
    return ""


def parse_todo_tasks(workspace_path: str) -> dict[str, Any]:
    """Parse structured micro-tasks from workspace `TODO.md`."""
    root = Path(workspace_path).expanduser().resolve()
    todo_path = root / "TODO.md"
    if not todo_path.is_file():
        return {"exists": False, "path": str(todo_path), "tasks": []}

    try:
        text = todo_path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return {"exists": False, "path": str(todo_path), "tasks": []}

    lines = text.splitlines()
    blocks: list[tuple[str, str, int, int]] = []
    for idx, line in enumerate(lines):
        m = _TASK_HEADER_RE.match(line.strip())
        if m:
            tid = (m.group("id_b") or m.group("id_p") or "").strip()
            title = (m.group("title") or "").strip()
            blocks.append((tid, title, idx, len(lines)))

    for i in range(len(blocks) - 1):
        tid, title, start, _ = blocks[i]
        blocks[i] = (tid, title, start, blocks[i + 1][2])

    tasks: list[dict[str, Any]] = []
    for tid, title, start, end in blocks:
        # Stop block early if a higher-level heading (# or ##) starts before next ###
        actual_end = end
        for j in range(start + 1, end):
            s = lines[j].strip()
            if s.startswith("# ") or s.startswith("## "):
                actual_end = j
                break
        body_lines = lines[start + 1 : actual_end]
        raw_block = "\n".join(lines[start:actual_end]).strip()

        status_raw = _extract_field(body_lines, ("status",))
        done = bool(re.search(r"\[[xX]\]", status_raw)) or bool(
            re.search(r"\b(done|completed|passed)\b", status_raw, re.IGNORECASE)
        )
        allowed_raw = _extract_field(
            body_lines,
            ("files to edit (allowed)", "files to edit", "allowed files"),
        )
        readonly_raw = _extract_field(
            body_lines,
            ("files to read only (context)", "files to read only", "read-only files", "read only"),
        )
        goal = _extract_field(body_lines, ("goal", "objective", "description"))
        constraints = _extract_field(body_lines, ("constraints", "rules"))
        verify_raw = _extract_field(
            body_lines,
            ("verification command", "verify command", "verify", "test command"),
        )
        verify_cmd = verify_raw.strip()
        if verify_cmd.startswith("`") and verify_cmd.endswith("`") and len(verify_cmd) >= 2:
            verify_cmd = verify_cmd[1:-1].strip()
        elif "`" in verify_cmd:
            m_cmd = re.search(r"`([^`]+)`", verify_cmd)
            if m_cmd:
                verify_cmd = m_cmd.group(1).strip()

        tasks.append(
            {
                "id": tid,
                "title": title,
                "done": done,
                "allowed_files": _parse_file_list(allowed_raw),
                "readonly_files": _parse_file_list(readonly_raw),
                "goal": goal,
                "constraints": constraints,
                "verify_command": verify_cmd,
                "raw_block": raw_block,
            }
        )

    return {"exists": True, "path": str(todo_path), "tasks": tasks}


def set_todo_task_status(workspace_path: str, task_id: str, done: bool = True) -> bool:
    """Toggle a task's `[ ]` / `[x]` status inside `TODO.md` cleanly."""
    root = Path(workspace_path).expanduser().resolve()
    todo_path = root / "TODO.md"
    if not todo_path.is_file():
        return False

    text = todo_path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    target_idx = -1
    next_heading_idx = len(lines)
    for idx, line in enumerate(lines):
        m = _TASK_HEADER_RE.match(line.strip())
        if m:
            tid = (m.group("id_b") or m.group("id_p") or "").strip()
            if tid.lower() == task_id.strip().lower():
                target_idx = idx
            elif target_idx >= 0:
                next_heading_idx = idx
                break

    if target_idx < 0:
        return False

    mark = "[x]" if done else "[ ]"
    updated = False
    for j in range(target_idx + 1, next_heading_idx):
        if "status" in lines[j].lower():
            if re.search(r"\[[ xX]\]", lines[j]):
                lines[j] = re.sub(r"\[[ xX]\]", mark, lines[j], count=1)
                updated = True
                break
            lines[j] = f"- **Status:** `{mark}`"
            updated = True
            break

    if not updated:
        lines.insert(target_idx + 1, f"- **Status:** `{mark}`")

    todo_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return True


def _resolve_agy_cli(cfg: CloudReviewerConfig) -> str:
    cli_cmd = (cfg.agy_cli_path or "agy").strip() or "agy"
    return shutil.which(cli_cmd) or (cli_cmd if Path(cli_cmd).is_file() else "")


async def _run_agy_headless(
    workspace_path: str,
    cfg: CloudReviewerConfig,
    short_prompt: str,
    stdin_payload: str,
    model_override: str = "",
    timeout_sec: float = 240.0,
) -> dict[str, Any]:
    resolved = _resolve_agy_cli(cfg)
    if not resolved:
        return {
            "ok": False,
            "quota_exhausted": False,
            "message": (
                f"Antigravity CLI (`{cfg.agy_cli_path or 'agy'}`) was not found on PATH. "
                "Use Settings → Host PATH & agy CLI to detect/add it."
            ),
        }

    full_prompt = (stdin_payload or short_prompt or "").strip()
    is_batch_shim = resolved.lower().endswith((".cmd", ".bat"))
    brief_path: Optional[Path] = None

    if is_batch_shim or len(full_prompt) > 16000:
        brief_name = f".antigravity-studio-brief-{uuid.uuid4().hex[:8]}.md"
        brief_path = Path(workspace_path).expanduser().resolve() / brief_name
        brief_path.write_text(full_prompt, encoding="utf-8")
        cli_prompt = (
            f"Read the workspace file {brief_name} and follow ALL instructions inside it exactly. "
            f"Do not edit or mention {brief_name} in your final response."
        )
    else:
        cli_prompt = full_prompt

    cmd = [resolved, "-p", cli_prompt]
    chosen_model = (model_override or cfg.agy_cli_model or "").strip()
    if chosen_model:
        cmd.extend(["--model", chosen_model])
    if (cfg.agy_cli_extra_args or "").strip():
        try:
            cmd.extend(shlex.split(cfg.agy_cli_extra_args.strip()))
        except ValueError:
            pass

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=workspace_path,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(),
                timeout=timeout_sec,
            )
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            return {
                "ok": False,
                "quota_exhausted": False,
                "message": f"Architect Boss (`agy`) timed out after {int(timeout_sec)}s.",
            }
    finally:
        if brief_path is not None:
            try:
                brief_path.unlink(missing_ok=True)
            except Exception:
                pass

    stdout_txt = _strip_ansi(stdout_b.decode("utf-8", errors="replace")).strip()
    stderr_txt = _strip_ansi(stderr_b.decode("utf-8", errors="replace")).strip()
    combined = f"{stderr_txt}\n{stdout_txt}".strip()

    if proc.returncode != 0:
        is_quota = _looks_like_quota_error(combined)
        return {
            "ok": False,
            "quota_exhausted": is_quota,
            "message": (
                f"Google AI Pro / `agy` quota reached: {stderr_txt[:240] or stdout_txt[:240]}"
                if is_quota
                else f"Architect Boss (`agy`) exited with code {proc.returncode}: {stderr_txt[:350] or stdout_txt[:350]}"
            ),
            "output": stdout_txt,
        }

    return {
        "ok": True,
        "quota_exhausted": False,
        "model_used": chosen_model or "Google AI Pro (default)",
        "output": stdout_txt or "Scaffold completed.",
    }


async def run_architect_scaffold(
    workspace_path: str,
    cfg: CloudReviewerConfig,
    feature_description: str,
    model_override: str = "",
    extra_notes: str = "",
) -> dict[str, Any]:
    """Invoke Google AI Pro (`agy` CLI) as Architect Boss to create locked contracts, stubs, and TODO.md."""
    if not (feature_description or "").strip():
        return {"ok": False, "message": "Enter a feature or milestone description first."}

    full_prompt = build_architect_prompt(feature_description, extra_notes=extra_notes)
    res = await _run_agy_headless(
        workspace_path=workspace_path,
        cfg=cfg,
        short_prompt=(
            "Follow the Lead Architect instructions provided on stdin to inspect this repository, "
            "create/update locked contract files, write typed stub files (no full implementations), "
            "and update TODO.md with atomic micro-tasks."
        ),
        stdin_payload=full_prompt,
        model_override=model_override,
        timeout_sec=240.0,
    )
    parsed = parse_todo_tasks(workspace_path)
    res["todo"] = parsed
    return res


def _read_workspace_file_snippet(root: Path, rel_path: str, max_chars: int = 8000) -> str:
    try:
        p = (root / rel_path).resolve()
        if not str(p).startswith(str(root)) or not p.is_file():
            return "(file does not exist yet — create it if listed under Allowed Files)"
        raw = p.read_bytes()
        if b"\x00" in raw:
            return "(binary file omitted)"
        txt = raw.decode("utf-8", errors="replace")
        if len(txt) > max_chars:
            return txt[:max_chars] + "\n... [truncated]"
        return txt
    except Exception as exc:
        return f"(unable to read: {exc})"


async def run_architect_escalation(
    workspace_path: str,
    cfg: CloudReviewerConfig,
    task: dict[str, Any],
    error_output: str,
    modified_files: list[str],
    model_override: str = "",
) -> dict[str, Any]:
    """Escalate a single stuck micro-task (after 3 failed local retries) to Architect Boss (`agy`)."""
    root = Path(workspace_path).expanduser().resolve()
    file_sections: list[str] = []
    for rel in (modified_files or task.get("allowed_files") or [])[:4]:
        snippet = _read_workspace_file_snippet(root, rel, max_chars=7000)
        file_sections.append(f"#### `{rel}`\n```\n{snippet}\n```")

    escalation_prompt = (
        "You are the Lead Architect resolving a targeted blocker escalated from the local 9B-12B Coder "
        "after 3 failed verification attempts. Fix ONLY this specific task surgically (do not rewrite unrelated files) "
        "and run the verification command to confirm it passes.\n\n"
        f"### Failing Micro-Task (`TODO.md`)\n{task.get('raw_block', '')}\n\n"
        f"### Verification Command\n`{task.get('verify_command', '')}`\n\n"
        f"### Final Failure Output (trimmed)\n```\n{(error_output or '')[-3500:]}\n```\n\n"
        "### Current File Contents\n"
        + ("\n\n".join(file_sections) if file_sections else "(none)")
    )

    res = await _run_agy_headless(
        workspace_path=workspace_path,
        cfg=cfg,
        short_prompt=(
            f"Resolve the escalated blocker for TODO.md task {task.get('id', '')} using the "
            "targeted context provided on stdin, fix the issue surgically, and verify it passes."
        ),
        stdin_payload=escalation_prompt,
        model_override=model_override,
        timeout_sec=240.0,
    )
    if res.get("ok") and task.get("verify_command"):
        v_rc, v_out = await run_verification_command(workspace_path, task["verify_command"])
        res["verify_exit_code"] = v_rc
        res["verify_output"] = v_out
        if v_rc == 0:
            set_todo_task_status(workspace_path, task["id"], done=True)
    res["todo"] = parse_todo_tasks(workspace_path)
    return res


def _git_status_map(workspace_path: str) -> dict[str, str]:
    """Return {rel_path: status_code} for dirty/untracked files in workspace."""
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain", "-uall"],
            cwd=workspace_path,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode != 0:
            return {}
        out: dict[str, str] = {}
        for ln in (proc.stdout or "").splitlines():
            if len(ln) < 4:
                continue
            code = ln[:2]
            path = ln[3:].strip()
            if " -> " in path:
                path = path.split(" -> ", 1)[1].strip()
            path = path.strip('"').replace("\\", "/")
            out[path] = code
        return out
    except Exception:
        return {}


def _git_file_diff_hash(workspace_path: str, rel_path: str) -> str:
    try:
        p = Path(workspace_path) / rel_path
        if not p.is_file():
            return "MISSING"
        return str(hash(p.read_bytes()))
    except Exception:
        return "ERR"


def _revert_tracked_file(workspace_path: str, rel_path: str) -> bool:
    try:
        proc = subprocess.run(
            ["git", "checkout", "--", rel_path],
            cwd=workspace_path,
            capture_output=True,
            text=True,
            timeout=10,
        )
        return proc.returncode == 0
    except Exception:
        return False


def _infer_fallback_verify_command(workspace_path: str, allowed_files: list[str]) -> str:
    root = Path(workspace_path).expanduser().resolve()
    py_files = [f for f in allowed_files if f.endswith(".py") and (root / f).is_file()]
    js_files = [f for f in allowed_files if f.endswith((".js", ".mjs", ".cjs")) and (root / f).is_file()]
    cmds: list[str] = []
    if py_files:
        quoted = " ".join(shlex.quote(f) for f in py_files)
        cmds.append(f"{shlex.quote(sys.executable)} -m py_compile {quoted}")
    if js_files:
        for f in js_files:
            cmds.append(f"node --check {shlex.quote(f)}")
    return " && ".join(cmds)


def _trim_command_output(raw: str, max_lines: int = 75, max_chars: int = 3600) -> str:
    lines = (raw or "").strip().splitlines()
    if len(lines) > max_lines:
        lines = ["... [earlier output trimmed] ...", *lines[-max_lines:]]
    joined = "\n".join(lines).strip()
    if len(joined) > max_chars:
        joined = "... [trimmed] ...\n" + joined[-max_chars:]
    return joined


async def run_verification_command(
    workspace_path: str,
    command: str,
    timeout_sec: float = 90.0,
) -> tuple[int, str]:
    """Run a deterministic zero-token verification command in workspace_path."""
    cmd = (command or "").strip()
    if not cmd:
        return 0, "(no verification command specified)"
    proc = await asyncio.create_subprocess_shell(
        cmd,
        cwd=workspace_path,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        return 124, f"Verification command timed out after {int(timeout_sec)}s: {cmd}"

    out = stdout_b.decode("utf-8", errors="replace")
    err = stderr_b.decode("utf-8", errors="replace")
    combined = "\n".join(part for part in (out.strip(), err.strip()) if part).strip()
    return int(proc.returncode or 0), _trim_command_output(combined)


def _build_strict_micro_task_prompt(
    workspace_path: str,
    task: dict[str, Any],
) -> str:
    """Build a strict-context-diet prompt containing ONLY AGENTS.md, task spec, and allowed/read-only files."""
    root = Path(workspace_path).expanduser().resolve()
    sections: list[str] = []

    agents_md = root / "AGENTS.md"
    if agents_md.is_file():
        try:
            rules = agents_md.read_text(encoding="utf-8", errors="replace").strip()
            if rules:
                sections.append(f"## Project Rules (`AGENTS.md`)\n{rules[:3000]}")
        except Exception:
            pass

    sections.append(f"## Assigned Micro-Task (`TODO.md`)\n{task['raw_block']}")

    ro_files: list[str] = list(task.get("readonly_files") or [])
    if ro_files:
        ro_blocks: list[str] = []
        for rel in ro_files[:6]:
            if rel.lower() == "agents.md":
                continue
            ro_blocks.append(
                f"### `{rel}` (READ-ONLY — DO NOT MODIFY)\n```\n{_read_workspace_file_snippet(root, rel, 6000)}\n```"
            )
        if ro_blocks:
            sections.append("## Read-Only Reference Context\n" + "\n\n".join(ro_blocks))

    allowed_files: list[str] = list(task.get("allowed_files") or [])
    if allowed_files:
        ed_blocks: list[str] = []
        for rel in allowed_files[:4]:
            ed_blocks.append(
                f"### `{rel}` (ALLOWED TO EDIT)\n```\n{_read_workspace_file_snippet(root, rel, 9000)}\n```"
            )
        sections.append("## Target Stub File(s) to Implement\n" + "\n\n".join(ed_blocks))

    allowed_list_str = ", ".join(f"`{f}`" for f in allowed_files) if allowed_files else "(files specified in task)"
    sections.append(
        "## Strict Execution Rules\n"
        f"- Complete ONLY Task `{task['id']}`.\n"
        f"- ONLY create or modify: {allowed_list_str}. Do NOT touch any Read-Only or unlisted file.\n"
        "- Do NOT alter existing function signatures, type annotations, or shared contracts.\n"
        "- Replace `NotImplementedError` / `TODO` placeholders with clean, working implementation logic.\n"
        "- Stop immediately once the implementation is written and briefly summarize what you implemented."
    )
    return "\n\n".join(sections)


async def run_micro_task(
    agent_manager: AgentSessionManager,
    workspace_path: str,
    project_id: str,
    project_memory: str,
    settings: AppSettings,
    task: dict[str, Any],
    on_progress: Optional[ProgressCallback] = None,
    max_retries: int = 3,
    auto_revert_out_of_scope: bool = True,
    post_review: str = "none",
) -> dict[str, Any]:
    """Run one atomic `TODO.md` micro-task through the stateless local loop + zero-token verification gate."""
    max_attempts = max(1, min(int(max_retries or 3), 5))
    allowed_set = {f.replace("\\", "/").lstrip("./") for f in (task.get("allowed_files") or [])}
    coder_role = get_agent_role(settings, "coder")

    # Completely fresh ephemeral sub-session so zero prior chat history leaks into this task
    ephemeral_session_id = str(uuid.uuid4())
    logs: list[str] = []
    scope_warnings: list[str] = []

    async def _report(phase: str, detail: str, attempt: int = 1, extra: Optional[dict[str, Any]] = None) -> None:
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        logs.append(f"[{ts}] {detail}")
        if on_progress is not None:
            payload: dict[str, Any] = {
                "phase": phase,
                "detail": detail,
                "attempt": attempt,
                "max_attempts": max_attempts,
                "logs": list(logs[-40:]),
                "scope_warnings": list(scope_warnings),
            }
            if extra:
                payload.update(extra)
            await on_progress(payload)

    # Snapshot pre-existing dirty files + hashes so we only judge files touched during THIS task
    before_status = _git_status_map(workspace_path)
    before_hashes = {p: _git_file_diff_hash(workspace_path, p) for p in before_status}

    last_coder_summary = ""
    last_verify_output = ""
    last_verify_rc = 0
    touched_files: list[str] = []
    verified = False

    async def _noop_emit(_ev: dict[str, Any]) -> None:
        return None

    try:
        current_prompt = _build_strict_micro_task_prompt(workspace_path, task)

        for attempt in range(1, max_attempts + 1):
            await _report(
                "coding",
                f"Attempt {attempt}/{max_attempts}: Running stateless local Coder on [{task['id']}]…",
                attempt=attempt,
            )
            try:
                res = await agent_manager.run_turn(
                    session_id=ephemeral_session_id,
                    workspace_path=workspace_path,
                    prompt=current_prompt,
                    attachments=[],
                    settings=settings,
                    emit=_noop_emit,
                    project_id=project_id,
                    project_memory=project_memory,
                    cross_project_context="",
                    role=coder_role,
                )
                last_coder_summary = (res.get("content") or "").strip()
            except Exception as exc:
                last_verify_rc = 1
                last_verify_output = f"Local Coder error: {exc}"
                await _report("error", f"Attempt {attempt}/{max_attempts} Coder error: {exc}", attempt=attempt)
                break

            # Scope Guardrail: check what changed on disk during this attempt
            after_status = _git_status_map(workspace_path)
            newly_touched: list[str] = []
            for p, code in after_status.items():
                if p not in before_status or _git_file_diff_hash(workspace_path, p) != before_hashes.get(p):
                    newly_touched.append(p)
            touched_files = sorted(set(newly_touched))

            unauthorized: list[str] = []
            if allowed_set:
                for p in touched_files:
                    norm_p = p.replace("\\", "/").lstrip("./")
                    if norm_p.lower() == "todo.md":
                        continue
                    if norm_p not in allowed_set:
                        unauthorized.append(norm_p)

            if unauthorized:
                reverted_list: list[str] = []
                flagged_list: list[str] = []
                for u_path in unauthorized:
                    if auto_revert_out_of_scope and after_status.get(u_path, "") != "??":
                        if _revert_tracked_file(workspace_path, u_path):
                            reverted_list.append(u_path)
                        else:
                            flagged_list.append(u_path)
                    else:
                        flagged_list.append(u_path)
                warn_parts: list[str] = []
                if reverted_list:
                    warn_parts.append(f"Auto-reverted unauthorized edits: {', '.join(reverted_list)}")
                if flagged_list:
                    warn_parts.append(f"Out-of-scope file(s) touched: {', '.join(flagged_list)}")
                warn_msg = "Scope Guardrail — " + "; ".join(warn_parts)
                scope_warnings.append(warn_msg)
                await _report("scope_warning", warn_msg, attempt=attempt)

            # Zero-Token Verification Gate
            verify_cmd = (task.get("verify_command") or "").strip() or _infer_fallback_verify_command(
                workspace_path, task.get("allowed_files") or touched_files
            )
            await _report(
                "verifying",
                f"Attempt {attempt}/{max_attempts}: Running zero-token check `{verify_cmd or 'syntax check'}`…",
                attempt=attempt,
            )
            last_verify_rc, last_verify_output = await run_verification_command(workspace_path, verify_cmd)

            if last_verify_rc == 0:
                verified = True
                await _report(
                    "verified",
                    f"Verification passed on attempt {attempt}/{max_attempts}!",
                    attempt=attempt,
                    extra={"verify_output": last_verify_output},
                )
                break

            await _report(
                "retry",
                f"Verification failed (exit {last_verify_rc}) on attempt {attempt}/{max_attempts}.",
                attempt=attempt,
                extra={"verify_output": last_verify_output},
            )

            if attempt < max_attempts:
                scope_reminder = (
                    f"\nIMPORTANT: Do NOT edit out-of-scope files ({', '.join(unauthorized)}). "
                    f"ONLY edit: {', '.join(sorted(allowed_set))}."
                    if unauthorized
                    else ""
                )
                current_prompt = (
                    f"The verification command (`{verify_cmd}`) failed with exit code {last_verify_rc}.\n"
                    "Fix ONLY the reported errors below without changing function signatures or read-only files."
                    f"{scope_reminder}\n\n"
                    f"### Terminal Output (trimmed)\n```\n{last_verify_output}\n```"
                )
    finally:
        # Always close ephemeral sub-session immediately to free local runtime memory
        await agent_manager.close_session(ephemeral_session_id)

    review_result: Optional[dict[str, Any]] = None
    if verified:
        set_todo_task_status(workspace_path, task["id"], done=True)
        review_mode = (post_review or "none").strip().lower()
        target_file = (task.get("allowed_files") or [""])[0] if len(task.get("allowed_files") or []) == 1 else ""
        if review_mode == "cloud" and settings.cloud_reviewer.primary_backend != "off":
            await _report("reviewing", "Verification passed! Running Context-Aware Cloud Review…")
            review_result = await run_cloud_review(
                cfg=settings.cloud_reviewer,
                workspace_path=workspace_path,
                file_path=target_file,
                user_prompt=f"Task [{task['id']}]: {task['title']} — {task.get('goal', '')}",
                assistant_summary=last_coder_summary,
            )
            if review_result.get("ok"):
                today = _today_str()
                cr = settings.cloud_reviewer
                if cr.daily_review_date != today:
                    cr.daily_review_date = today
                    cr.daily_review_count = 1
                else:
                    cr.daily_review_count = max(0, int(cr.daily_review_count or 0)) + 1
                save_settings(settings)
        elif review_mode == "local":
            await _report("reviewing", "Verification passed! Running Context-Aware Local Review (0 cloud tokens)…")
            review_result = await run_local_review(
                settings=settings,
                workspace_path=workspace_path,
                file_path=target_file,
                user_prompt=f"Task [{task['id']}]: {task['title']} — {task.get('goal', '')}",
                assistant_summary=last_coder_summary,
            )

    return {
        "ok": verified,
        "task_id": task["id"],
        "task_title": task["title"],
        "verified": verified,
        "needs_escalation": not verified,
        "verify_exit_code": last_verify_rc,
        "verify_output": last_verify_output,
        "coder_summary": last_coder_summary,
        "touched_files": touched_files,
        "scope_warnings": scope_warnings,
        "review_result": review_result,
        "logs": logs[-40:],
        "todo": parse_todo_tasks(workspace_path),
    }


_DELEGATION_BLOCK_RE = re.compile(
    r"```(?:studio-delegation|json)\s*(\{[\s\S]*?\})\s*```",
    re.IGNORECASE,
)


def _parse_delegation_block(markdown_text: str) -> tuple[str, Optional[dict[str, Any]]]:
    """Extract a ```studio-delegation``` JSON plan from Cloud Boss output if present."""
    if not markdown_text:
        return "", None
    matches = list(_DELEGATION_BLOCK_RE.finditer(markdown_text))
    for match in reversed(matches):
        raw_json = match.group(1).strip()
        try:
            parsed = json.loads(raw_json)
        except Exception:
            continue
        if isinstance(parsed, dict) and isinstance(parsed.get("tasks"), list) and parsed["tasks"]:
            cleaned_md = (
                markdown_text[: match.start()].rstrip()
                + "\n"
                + markdown_text[match.end() :].lstrip()
            ).strip()
            return cleaned_md, parsed
    return markdown_text.strip(), None


def _build_cloud_boss_prompt(
    workspace_path: str,
    user_prompt: str,
    project_memory: str = "",
    role: Optional[AgentRoleConfig] = None,
) -> str:
    """Build a compact, token-frugal 1-shot prompt for Google AI Pro (`agy` CLI) Boss."""
    root = Path(workspace_path).expanduser().resolve()
    parts: list[str] = []

    if role and role.can_delegate:
        parts.append(
            "You are the Lead Architect Boss running on Google AI Pro (`agy`). "
            "Your #1 priority is **extreme token frugality**: spend ONE compact turn guiding the "
            "user's local LLM (9B-12B via Ollama), which will do all the heavy coding work for free.\n\n"
            "Rules:\n"
            "1. If the user is only asking a question or seeking advice/explanation, answer concisely in plain Markdown and do NOT output a delegation block.\n"
            "2. If the user wants code created, refactored, or fixed:\n"
            "   - Inspect only the minimum files needed (do NOT dump whole files).\n"
            "   - Optionally create/lock tiny shared contract/interface/stub files ONLY if establishing new cross-file boundaries (leave function bodies as `NotImplementedError` / `TODO` — do NOT write full implementations yourself).\n"
            "   - End your reply with ONE fenced ```studio-delegation``` JSON block containing 1 to 4 atomic, sequential subtasks for the local specialists (`coder`, `tester`, `planner`). Each subtask must touch at most 1-2 files and include a deterministic zero-token `verify_command`:\n"
            "```studio-delegation\n"
            "{\n"
            '  "summary": "1-2 sentence overview of the plan",\n'
            '  "tasks": [\n'
            "    {\n"
            '      "role_id": "coder",\n'
            '      "title": "Short title",\n'
            '      "allowed_files": ["path/to/file.py"],\n'
            '      "readonly_files": ["path/to/types.py"],\n'
            '      "task": "Exact concrete instructions for the local Coder (inputs, outputs, edge cases, constraints)",\n'
            '      "verify_command": "python3 -m py_compile path/to/file.py"\n'
            "    }\n"
            "  ]\n"
            "}\n"
            "```\n"
            "3. Keep your prose outside the JSON block under 8 lines to conserve Google AI Pro quota."
        )
    else:
        ro_note = (
            "\nIMPORTANT: This is a READ-ONLY role. Do NOT create, edit, or delete files."
            if (role and role.read_only)
            else ""
        )
        base_sys = (role.system_prompt.strip() if (role and role.system_prompt) else "")
        parts.append(
            f"You are acting as {role.icon if role else '☁️'} {role.name if role else 'Cloud Assistant'} "
            f"via Google AI Pro (`agy`). Be concise and token-efficient.{ro_note}"
            + (f"\n\n{base_sys}" if base_sys else "")
        )

    repo_tree = _collect_repo_tree(root, max_files=120)
    if repo_tree:
        parts.append(f"### Repository Tree\n```\n{repo_tree[:3000]}\n```")

    agents_md = root / "AGENTS.md"
    if agents_md.is_file():
        try:
            rules_txt = agents_md.read_text(encoding="utf-8", errors="replace").strip()
            if rules_txt:
                parts.append(f"### Project Rules (`AGENTS.md`)\n{rules_txt[:2500]}")
        except Exception:
            pass

    if (project_memory or "").strip():
        parts.append(f"### Project Memory\n{project_memory.strip()[:2000]}")

    parts.append(f"### User Request\n{user_prompt.strip()}")
    return "\n\n".join(parts)


async def run_agy_cli_role_turn(
    agent_manager: AgentSessionManager,
    session_id: str,
    workspace_path: str,
    prompt: str,
    settings: AppSettings,
    emit: Callable[[dict[str, Any]], Awaitable[None]],
    project_id: str = "",
    project_memory: str = "",
    role: Optional[AgentRoleConfig] = None,
) -> dict[str, Any]:
    """Execute a chat role pinned to `__agy_cli__` (Google AI Pro / Neon).

    When `role.can_delegate` is True (Boss), runs ONE frugal `agy` call to plan/scaffold,
    then executes every delegated subtask locally on Ollama with fresh stateless context,
    Scope Guardrail, and Zero-Token Verification Gate (0 extra cloud tokens).
    """
    role_icon = role.icon if role else "👔"
    role_name = role.name if role else "Boss"
    is_delegating_boss = bool(role and role.can_delegate)

    await emit(
        {
            "type": "heartbeat",
            "phase": "connecting",
            "detail": f"{role_icon} {role_name} · Google AI Pro (agy CLI)",
            "elapsed_sec": 0,
            "idle_sec": 0,
            "state": "active",
            "chunks": 0,
        }
    )

    boss_step: dict[str, Any] = {
        "step_index": 0,
        "total_steps": 1,
        "role_id": role.id if role else "boss",
        "role_name": f"{role_name} (agy Pro)",
        "role_icon": role_icon,
        "status": "running",
        "content": "",
        "source": "cloud:agy_cli",
    }
    if is_delegating_boss:
        await emit({"type": "orchestration_step", "step": dict(boss_step)})

    stdin_prompt = _build_cloud_boss_prompt(
        workspace_path=workspace_path,
        user_prompt=prompt,
        project_memory=project_memory,
        role=role,
    )
    short_cmd_prompt = (
        "Follow the Lead Architect Boss instructions on stdin. Conserve tokens and delegate heavy coding to the local LLM via the studio-delegation JSON block."
        if is_delegating_boss
        else "Follow the instructions provided on stdin concisely."
    )

    agy_res = await _run_agy_headless(
        workspace_path=workspace_path,
        cfg=settings.cloud_reviewer,
        short_prompt=short_cmd_prompt,
        stdin_payload=stdin_prompt,
        timeout_sec=240.0,
    )

    if not agy_res.get("ok"):
        err_msg = agy_res.get("message") or "Antigravity CLI (`agy`) failed."
        if is_delegating_boss:
            boss_step["status"] = "error"
            boss_step["content"] = err_msg
            await emit({"type": "orchestration_step", "step": dict(boss_step)})
        raise RuntimeError(err_msg)

    raw_boss_output = (agy_res.get("output") or "").strip()
    model_used = agy_res.get("model_used") or "Google AI Pro (agy)"

    if not is_delegating_boss:
        await emit({"type": "text_delta", "delta": raw_boss_output})
        return {
            "content": raw_boss_output,
            "thoughts": "",
            "tool_calls": [],
            "usage": {"source": "cloud:agy_cli", "model_used": model_used},
        }

    boss_prose, plan = _parse_delegation_block(raw_boss_output)
    delegated_tasks: list[dict[str, Any]] = []
    if plan and isinstance(plan.get("tasks"), list):
        delegated_tasks = [t for t in plan["tasks"] if isinstance(t, dict) and (t.get("task") or "").strip()][:5]

    total_steps = 1 + len(delegated_tasks)
    boss_step["total_steps"] = total_steps
    boss_step["status"] = "done"
    boss_step["source"] = f"cloud:{model_used}"
    boss_summary_text = (
        (plan.get("summary") or "").strip() if plan else ""
    ) or boss_prose or raw_boss_output
    boss_step["content"] = (
        f"{boss_prose}\n\n**Delegated {len(delegated_tasks)} local micro-task(s)** (1 cloud turn used)."
        if delegated_tasks
        else boss_summary_text
    )
    await emit({"type": "orchestration_step", "step": dict(boss_step)})

    # If Neon answered directly (Q&A / advice with no local tasks needed), finish in 1 turn!
    if not delegated_tasks:
        await emit({"type": "text_delta", "delta": boss_summary_text})
        return {
            "content": boss_summary_text,
            "thoughts": "",
            "tool_calls": [],
            "usage": {
                "source": "cloud:agy_cli",
                "model_used": model_used,
                "orchestration_steps": [boss_step],
            },
        }

    # Execute each delegated subtask locally on Ollama in a fresh, stateless sub-session
    completed_steps: list[dict[str, Any]] = [boss_step]
    all_tool_calls: list[dict[str, Any]] = []
    total_in = 0
    total_out = 0
    worker_report_lines: list[str] = []

    for idx, sub in enumerate(delegated_tasks, start=1):
        target_role_id = str(sub.get("role_id") or "coder").strip().lower()
        if target_role_id == "boss":
            target_role_id = "coder"
        target_role = get_agent_role(settings, target_role_id) or get_agent_role(settings, "coder")
        # Never recurse back into __agy_cli__ for delegated local workers!
        if target_role is not None and target_role.model_profile_id == "__agy_cli__":
            target_role = target_role.model_copy(update={"model_profile_id": ""})

        sub_title = str(sub.get("title") or f"Subtask {idx}").strip()
        allowed_files = [
            str(f).replace("\\", "/").lstrip("./")
            for f in (sub.get("allowed_files") or [])
            if str(f).strip()
        ]
        readonly_files = [
            str(f).replace("\\", "/").lstrip("./")
            for f in (sub.get("readonly_files") or [])
            if str(f).strip()
        ]
        verify_cmd = str(sub.get("verify_command") or "").strip()
        task_desc = str(sub.get("task") or "").strip()

        step_rec: dict[str, Any] = {
            "step_index": idx,
            "total_steps": total_steps,
            "role_id": target_role.id if target_role else "coder",
            "role_name": f"{target_role.name if target_role else 'Coder'}: {sub_title[:36]}",
            "role_icon": target_role.icon if target_role else "⚡",
            "status": "running",
            "content": "",
            "source": "local",
        }
        await emit({"type": "orchestration_step", "step": dict(step_rec)})

        synthetic_task = {
            "id": f"B{idx}",
            "title": sub_title,
            "allowed_files": allowed_files,
            "readonly_files": readonly_files,
            "goal": task_desc,
            "constraints": "",
            "verify_command": verify_cmd,
            "raw_block": (
                f"### [B{idx}]: {sub_title}\n"
                f"- **Files to Edit (Allowed):** {', '.join(f'`{f}`' for f in allowed_files) or 'as requested'}\n"
                f"- **Files to Read Only (Context):** {', '.join(f'`{f}`' for f in readonly_files) or 'none'}\n"
                f"- **Goal:** {task_desc}\n"
                + (f"- **Verification Command:** `{verify_cmd}`\n" if verify_cmd else "")
            ),
        }

        ephemeral_sid = str(uuid.uuid4())
        before_status = _git_status_map(workspace_path)
        before_hashes = {p: _git_file_diff_hash(workspace_path, p) for p in before_status}
        allowed_set = set(allowed_files)
        max_local_attempts = 2
        worker_prompt = _build_strict_micro_task_prompt(workspace_path, synthetic_task)
        step_verified = True
        step_verify_out = ""
        step_scope_warns: list[str] = []
        last_worker_text = ""

        async def _worker_emit(
            ev: dict[str, Any],
            cur_step: dict[str, Any] = step_rec,
            cur_idx: int = idx,
        ) -> None:
            etype = ev.get("type")
            if etype in ("approval_request", "approval_resolved", "compaction"):
                await emit(ev)
            elif etype == "tool_call" and ev.get("tool_call"):
                tc = dict(ev["tool_call"])
                tc["role_name"] = cur_step["role_name"]
                all_tool_calls.append(tc)
                await emit({"type": "tool_call", "tool_call": tc})
            elif etype == "heartbeat":
                hb = dict(ev)
                hb["detail"] = f"{cur_step['role_icon']} {cur_step['role_name']} ({cur_idx + 1}/{total_steps})"
                await emit(hb)
            elif etype == "text_delta":
                cur_step["content"] += ev.get("delta") or ""
                await emit(
                    {
                        "type": "orchestration_step_delta",
                        "step_index": cur_idx,
                        "delta": ev.get("delta") or "",
                    }
                )

        try:
            for attempt in range(1, max_local_attempts + 1):
                res = await agent_manager.run_turn(
                    session_id=ephemeral_sid,
                    workspace_path=workspace_path,
                    prompt=worker_prompt,
                    attachments=[],
                    settings=settings,
                    emit=_worker_emit,
                    project_id=project_id,
                    project_memory=project_memory,
                    cross_project_context="",
                    role=target_role,
                )
                last_worker_text = (res.get("content") or step_rec["content"] or "").strip()
                u = res.get("usage") or {}
                total_in += int(u.get("input_tokens", 0))
                total_out += int(u.get("output_tokens", 0))

                # Scope Guardrail on allowed_files
                if allowed_set:
                    after_status = _git_status_map(workspace_path)
                    unauthorized: list[str] = []
                    for p in after_status:
                        if p not in before_status or _git_file_diff_hash(workspace_path, p) != before_hashes.get(p):
                            norm_p = p.replace("\\", "/").lstrip("./")
                            if norm_p.lower() != "todo.md" and norm_p not in allowed_set:
                                unauthorized.append(norm_p)
                    if unauthorized:
                        reverted = [
                            u_p for u_p in unauthorized
                            if after_status.get(u_p, "") != "??" and _revert_tracked_file(workspace_path, u_p)
                        ]
                        if reverted:
                            step_scope_warns.append(f"Auto-reverted out-of-scope edit(s): {', '.join(reverted)}")

                # Zero-token Verification Gate
                effective_cmd = verify_cmd or _infer_fallback_verify_command(workspace_path, allowed_files)
                if effective_cmd:
                    v_rc, v_out = await run_verification_command(workspace_path, effective_cmd)
                    step_verify_out = v_out
                    if v_rc == 0:
                        step_verified = True
                        break
                    step_verified = False
                    if attempt < max_local_attempts:
                        worker_prompt = (
                            f"Verification command (`{effective_cmd}`) failed with exit code {v_rc}. "
                            "Fix ONLY these errors without changing signatures or read-only files:\n\n"
                            f"```\n{v_out}\n```"
                        )
                else:
                    step_verified = True
                    break
        except asyncio.CancelledError:
            await agent_manager.cancel_turn(ephemeral_sid)
            raise
        except Exception as exc:
            step_verified = False
            step_verify_out = str(exc)
            last_worker_text = f"Local worker error: {exc}"
        finally:
            await agent_manager.close_session(ephemeral_sid)

        step_rec["status"] = "done" if step_verified else "error"
        notes: list[str] = []
        if step_scope_warns:
            notes.append("> ⚠️ " + "; ".join(step_scope_warns))
        if not step_verified and step_verify_out:
            notes.append(f"**Verification failed:**\n```\n{step_verify_out[-1200:]}\n```")
        elif step_verified and (verify_cmd or allowed_files):
            notes.append("_Zero-token verification passed ✓_")
        step_rec["content"] = "\n\n".join(p for p in (last_worker_text, *notes) if p).strip()
        completed_steps.append(step_rec)
        await emit({"type": "orchestration_step", "step": dict(step_rec)})

        badge = "✅" if step_verified else "⚠️"
        worker_report_lines.append(
            f"- {badge} **{sub_title}** ({target_role.icon if target_role else '⚡'} {target_role.name if target_role else 'Coder'})"
            + (f" — `{', '.join(allowed_files)}`" if allowed_files else "")
        )

    final_parts = [
        f"### 👔 Architect Boss Plan (`{model_used}` · 1 cloud call)",
        boss_summary_text,
        "### ⚡ Local Specialist Execution (0 cloud tokens)",
        "\n".join(worker_report_lines),
        "_Tip: Click **☁️ Cloud Review** in the Review tab (or use **👔 Team: Boss → Review** with **Cloud Rev**) to verify the final Diff + Surroundings with your free Gemini API._",
    ]
    final_content = "\n\n".join(p for p in final_parts if p.strip())
    await emit({"type": "text_delta", "delta": final_content})

    return {
        "content": final_content,
        "thoughts": "",
        "tool_calls": all_tool_calls,
        "usage": {
            "input_tokens": total_in,
            "output_tokens": total_out,
            "total_tokens": total_in + total_out,
            "source": f"cloud:{model_used}",
            "orchestration_steps": completed_steps,
        },
    }

