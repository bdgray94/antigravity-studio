"""Google Antigravity Python SDK session manager with streaming & interactive approvals."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from .config import (
    TRAJECTORIES_DIR,
    AgentRoleConfig,
    AppSettings,
    ModelProfile,
    ensure_app_dirs,
    get_active_profile,
    get_agent_role,
)

from .git_tools import GIT_APPROVAL_TOOLS, make_workspace_git_tools
from .studio_tools import make_studio_memory_tools

# Detects degenerate repetition loops such as `<|channel|><|channel|>...` or `ôtsôtsôts...`
_REPETITION_LOOP_RE = re.compile(r"(.{2,32}?)\1{11,}$", re.DOTALL)


class TurnStalledError(RuntimeError):
    """Raised when an agent turn times out or enters a degenerate repetition loop."""

    def __init__(self, message: str, reason: str = "timeout", idle_sec: int = 0) -> None:
        super().__init__(message)
        self.reason = reason
        self.idle_sec = idle_sec


class SdkFatalStepError(RuntimeError):
    """Raised immediately when the Antigravity SDK logs a fatal termination error."""


class _SdkErrorLogHandler(logging.Handler):
    """Captures fatal SDK termination logs so turns fail fast without aborting recoverable retries."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        on_fatal: Callable[[str], None],
        on_retry: Optional[Callable[[str], None]] = None,
    ) -> None:
        super().__init__(level=logging.WARNING)
        self._loop = loop
        self._on_fatal = on_fatal
        self._on_retry = on_retry

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
        except Exception:
            return
        # Only abort when the SDK harness actually terminates execution (e.g. HTTP 2 max_token_limit).
        # Recoverable warnings like `System step error (HTTP 0): The model produced an invalid tool call`
        # are automatically retried by the SDK so the model can fix its tool arguments.
        if "Agent execution terminated due to error" in msg:
            try:
                self._loop.call_soon_threadsafe(self._on_fatal, msg)
            except Exception:
                pass
        elif "System step error" in msg and self._on_retry is not None:
            try:
                self._loop.call_soon_threadsafe(self._on_retry, msg)
            except Exception:
                pass


_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
_TEXT_EXTS = {
    ".txt", ".md", ".markdown", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg",
    ".env", ".csv", ".tsv", ".log", ".xml", ".html", ".htm", ".css", ".scss",
    ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".py", ".pyi", ".sh", ".bash",
    ".zsh", ".ps1", ".bat", ".cmd", ".sql", ".rs", ".go", ".java", ".kt", ".c",
    ".cpp", ".cc", ".h", ".hpp", ".cs", ".rb", ".php", ".swift", ".r", ".lua",
    ".dockerfile", ".gitignore", ".editorconfig",
}
MAX_INLINE_ATTACHMENT_CHARS = 20000
MAX_READ_ATTACHMENT_BYTES = 262144


def _try_read_text_attachment(path: str) -> Optional[str]:
    """Read a UTF-8 text file safely if it is not binary (contains no NUL bytes)."""
    try:
        raw = Path(path).read_bytes()[: MAX_READ_ATTACHMENT_BYTES + 1]
    except Exception:
        return None
    if b"\x00" in raw[:8192]:
        return None
    truncated_bytes = len(raw) > MAX_READ_ATTACHMENT_BYTES
    text = raw[:MAX_READ_ATTACHMENT_BYTES].decode("utf-8", errors="replace")
    if len(text) > MAX_INLINE_ATTACHMENT_CHARS:
        return (
            text[:MAX_INLINE_ATTACHMENT_CHARS]
            + f"\n... [attachment truncated at {MAX_INLINE_ATTACHMENT_CHARS:,} characters]"
        )
    if truncated_bytes:
        return text + "\n... [attachment truncated]"
    return text


def _extract_pdf_text(path: str) -> Optional[str]:
    """Extract readable text from a PDF file using pypdf, capped for local context limits."""
    try:
        from pypdf import PdfReader  # type: ignore[import-not-found]
    except Exception:
        return None
    try:
        reader = PdfReader(path)
        total_pages = len(reader.pages)
        chunks: list[str] = []
        total_chars = 0
        included_pages = 0
        for idx, page in enumerate(reader.pages, start=1):
            page_text = (page.extract_text() or "").strip()
            if not page_text:
                continue
            section = f"[Page {idx}/{total_pages}]\n{page_text}"
            if total_chars + len(section) > MAX_INLINE_ATTACHMENT_CHARS:
                remaining = MAX_INLINE_ATTACHMENT_CHARS - total_chars
                if remaining > 200:
                    chunks.append(section[:remaining])
                    included_pages = idx
                chunks.append(
                    f"\n... [PDF truncated at {MAX_INLINE_ATTACHMENT_CHARS:,} characters; "
                    f"showing through page {included_pages or idx} of {total_pages}]"
                )
                break
            chunks.append(section)
            total_chars += len(section) + 2
            included_pages = idx
        extracted = "\n\n".join(chunks).strip()
        if not extracted:
            return "(PDF contained no selectable text — it may be a scanned image PDF.)"
        return extracted
    except Exception:
        return None


def _extract_docx_text(path: str) -> Optional[str]:
    """Extract paragraph text from a .docx file using only the Python standard library."""
    import xml.etree.ElementTree as ET
    import zipfile

    try:
        with zipfile.ZipFile(path, "r") as zf:
            xml_bytes = zf.read("word/document.xml")
        root = ET.fromstring(xml_bytes)
        paragraphs: list[str] = []
        for para in root.iter():
            if para.tag.endswith("}p") or para.tag == "p":
                texts = [
                    elem.text
                    for elem in para.iter()
                    if (elem.tag.endswith("}t") or elem.tag == "t") and elem.text
                ]
                line = "".join(texts).strip()
                if line:
                    paragraphs.append(line)
        extracted = "\n\n".join(paragraphs).strip()
        if not extracted:
            return None
        if len(extracted) > MAX_INLINE_ATTACHMENT_CHARS:
            return (
                extracted[:MAX_INLINE_ATTACHMENT_CHARS]
                + f"\n... [document truncated at {MAX_INLINE_ATTACHMENT_CHARS:,} characters]"
            )
        return extracted
    except Exception:
        return None


def _build_prompt_payload(
    prompt: str,
    attachments: list[dict[str, Any]],
) -> Any:
    """Inline text/code/PDF/DOCX attachments into the prompt and attach images safely."""
    base_prompt = (prompt or "").strip() or "Please inspect the attached file(s)."
    if not attachments:
        return base_prompt

    inline_sections: list[str] = []
    binary_parts: list[Any] = []

    for att in attachments:
        path = att.get("path")
        name = str(att.get("name") or (Path(path).name if path else "attachment"))
        mime = str(att.get("mime_type") or "").lower()
        if not path or not os.path.exists(path):
            inline_sections.append(f"[Attached file `{name}` could not be found on host]")
            continue

        ext = Path(name).suffix.lower()
        is_image = mime.startswith("image/") or ext in _IMAGE_EXTS
        is_pdf = mime == "application/pdf" or ext == ".pdf"
        is_docx = (
            mime
            == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            or ext == ".docx"
        )
        is_known_text = (
            mime.startswith("text/")
            or mime in (
                "application/json",
                "application/xml",
                "application/javascript",
                "application/x-yaml",
                "application/yaml",
                "application/toml",
            )
            or ext in _TEXT_EXTS
        )

        if is_image:
            if sdk_from_file is not None:
                try:
                    binary_parts.append(sdk_from_file(path))
                    inline_sections.append(f"[Attached image: `{name}`]")
                    continue
                except Exception as exc:
                    inline_sections.append(
                        f"[Attached image `{name}` could not be encoded for this runtime: {exc}]"
                    )
                    continue
            inline_sections.append(f"[Attached image `{name}` — multimodal SDK unavailable]")
            continue

        if is_pdf:
            pdf_text = _extract_pdf_text(path)
            if pdf_text is not None:
                inline_sections.append(
                    f"--- Attached PDF content: `{name}` "
                    "(already extracted below — do not call view_file on it) ---\n"
                    f"{pdf_text}\n"
                    f"--- End of `{name}` ---"
                )
                continue

        if is_docx:
            docx_text = _extract_docx_text(path)
            if docx_text is not None:
                inline_sections.append(
                    f"--- Attached document content: `{name}` "
                    "(already extracted below — do not call view_file on it) ---\n"
                    f"{docx_text}\n"
                    f"--- End of `{name}` ---"
                )
                continue

        # Inline text/code/config files (or any UTF-8 non-binary file) so OpenAI-compatible
        # local models like Ollama/LM Studio can always read them directly.
        text_body = _try_read_text_attachment(path)
        if text_body is not None and (is_known_text or ext not in (".pdf", ".docx", ".zip", ".tar", ".gz")):
            lang = ext.lstrip(".")
            inline_sections.append(
                f"--- Attached file content: `{name}` "
                "(already included below — do not call view_file on it) ---\n"
                f"```{lang}\n{text_body}\n```\n"
                f"--- End of `{name}` ---"
            )
            continue

        # Fallback for audio / video / other binary files
        if sdk_from_file is not None:
            try:
                binary_parts.append(sdk_from_file(path))
                inline_sections.append(f"[Attached binary file: `{name}` ({mime or ext or 'file'})]")
                continue
            except Exception as exc:
                inline_sections.append(
                    f"[Attached binary file `{name}` could not be attached directly: {exc}]"
                )
                continue
        inline_sections.append(f"[Attached binary file `{name}` — unsupported by current runtime]")

    full_text = base_prompt
    if inline_sections:
        full_text = f"{base_prompt}\n\n" + "\n\n".join(inline_sections)

    if binary_parts:
        return [full_text, *binary_parts]
    return full_text


def _detect_repetition_loop(tail: str) -> Optional[str]:
    """Return the repeating token/fragment if the tail is stuck in a loop."""
    if len(tail) < 36:
        return None
    window = tail[-420:]
    match = _REPETITION_LOOP_RE.search(window)
    if not match:
        return None
    fragment = match.group(1)
    # Ignore benign whitespace or markdown dividers like `---` / `===`
    if not fragment.strip() or set(fragment.strip()) <= {"-", "=", "_", "*", ".", "#"}:
        return None
    return fragment

# Check whether google-antigravity SDK is installed in this environment
try:
    from google.antigravity import (
        Agent,
        CompactionConfig,
        LiteRTAgentConfig,
        LocalOpenAIAgentConfig,
        hooks as sdk_hooks,
        policy,
    )
    from google.antigravity.types import (
        McpStdioServer,
        SessionContinuationMode,
        from_file as sdk_from_file,
    )

    SDK_AVAILABLE = True
    SDK_IMPORT_ERROR = ""
except Exception as exc:  # pragma: no cover - depends on local install
    Agent = None  # type: ignore[assignment]
    CompactionConfig = None  # type: ignore[assignment]
    LiteRTAgentConfig = None  # type: ignore[assignment]
    LocalOpenAIAgentConfig = None  # type: ignore[assignment]
    sdk_hooks = None  # type: ignore[assignment]
    policy = None  # type: ignore[assignment]
    McpStdioServer = None  # type: ignore[assignment]
    SessionContinuationMode = None  # type: ignore[assignment]
    sdk_from_file = None  # type: ignore[assignment]
    SDK_AVAILABLE = False
    SDK_IMPORT_ERROR = str(exc)


EventCallback = Callable[[dict[str, Any]], Awaitable[None]]


@dataclass
class PendingApproval:
    """Represents a pending run_command / tool call approval awaiting user input."""

    approval_id: str
    session_id: str
    tool_name: str
    args: dict[str, Any]
    reason: str
    future: asyncio.Future[bool]


@dataclass
class ActiveSessionRuntime:
    """Holds a live Antigravity SDK Agent instance for a workspace session."""

    session_id: str
    workspace_path: str
    config_fingerprint: str
    agent: Any
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    current_task: Optional[asyncio.Task[Any]] = None


class AgentSessionManager:
    """Coordinates live Antigravity SDK agents, streaming events, and command approvals."""

    def __init__(self) -> None:
        self._sessions: dict[str, ActiveSessionRuntime] = {}
        self._approvals: dict[str, PendingApproval] = {}
        self._session_emitters: dict[str, EventCallback] = {}

    def set_emitter(self, session_id: str, emitter: EventCallback) -> None:
        self._session_emitters[session_id] = emitter

    def clear_emitter(self, session_id: str) -> None:
        self._session_emitters.pop(session_id, None)

    async def _emit(self, session_id: str, event: dict[str, Any]) -> None:
        emitter = self._session_emitters.get(session_id)
        if emitter:
            await emitter(event)

    def resolve_approval(self, approval_id: str, approved: bool) -> bool:
        pending = self._approvals.pop(approval_id, None)
        if not pending or pending.future.done():
            return False
        pending.future.set_result(approved)
        return True

    def list_pending_approvals(self, session_id: str) -> list[dict[str, Any]]:
        return [
            {
                "approval_id": item.approval_id,
                "session_id": item.session_id,
                "tool_name": item.tool_name,
                "args": item.args,
                "reason": item.reason,
            }
            for item in self._approvals.values()
            if item.session_id == session_id and not item.future.done()
        ]

    async def cancel_turn(self, session_id: str) -> bool:
        runtime = self._sessions.get(session_id)
        if runtime and runtime.current_task and not runtime.current_task.done():
            runtime.current_task.cancel()
            return True
        return False

    async def close_session(self, session_id: str) -> None:
        runtime = self._sessions.pop(session_id, None)
        if runtime and runtime.agent is not None:
            try:
                await runtime.agent.__aexit__(None, None, None)
            except Exception:
                pass

    async def close_all(self) -> None:
        for sid in list(self._sessions.keys()):
            await self.close_session(sid)

    def _fingerprint(
        self,
        workspace_path: str,
        profile: ModelProfile,
        settings: AppSettings,
        project_id: str = "",
        project_memory: str = "",
        cross_project_context: str = "",
        role: Optional[AgentRoleConfig] = None,
    ) -> str:
        return json.dumps(
            {
                "workspace": workspace_path,
                "project_id": project_id,
                "provider": profile.provider,
                "base_url": profile.base_url,
                "model": profile.model,
                "model_path": profile.model_path,
                "litert_backend": profile.litert_backend,
                "auto_approve": settings.auto_approve_commands,
                "lightweight": settings.lightweight_preset,
                "compaction_threshold": settings.compaction_threshold,
                "enable_git_tools": settings.enable_git_tools,
                "enable_cross_project_context": settings.enable_cross_project_context,
                "mcp_servers": [s.model_dump() for s in settings.mcp_servers],
                "system_instructions": settings.system_instructions,
                "global_memory": (settings.global_memory or "").strip()[:4000],
                "project_memory": (project_memory or "").strip()[:4000],
                "cross_project_context": (cross_project_context or "").strip()[:2200],
                "model_params": settings.model_params.model_dump(),
                "role": role.model_dump() if role is not None else None,
            },
            sort_keys=True,
        )

    def _make_approval_handler(self, session_id: str):
        async def _handler(tool_call: Any, reason: str = "") -> bool:
            approval_id = uuid.uuid4().hex[:10]
            tool_name = getattr(tool_call, "name", str(tool_call))
            raw_args = getattr(tool_call, "args", None)
            if isinstance(raw_args, dict):
                args = raw_args
            elif raw_args is not None:
                args = {"input": str(raw_args)}
            else:
                args = {}

            loop = asyncio.get_running_loop()
            fut: asyncio.Future[bool] = loop.create_future()
            self._approvals[approval_id] = PendingApproval(
                approval_id=approval_id,
                session_id=session_id,
                tool_name=tool_name,
                args=args,
                reason=reason or "Approval required before executing this tool.",
                future=fut,
            )

            await self._emit(
                session_id,
                {
                    "type": "approval_request",
                    "approval_id": approval_id,
                    "tool_name": tool_name,
                    "args": args,
                    "reason": reason or "Approval required before executing this tool.",
                },
            )

            try:
                approved = await asyncio.wait_for(fut, timeout=300.0)
            except asyncio.TimeoutError:
                self._approvals.pop(approval_id, None)
                approved = False
            except asyncio.CancelledError:
                self._approvals.pop(approval_id, None)
                raise

            await self._emit(
                session_id,
                {
                    "type": "approval_resolved",
                    "approval_id": approval_id,
                    "approved": approved,
                },
            )
            return approved

        return _handler

    def _make_delegation_tool(
        self,
        parent_session_id: str,
        workspace_path: str,
        settings: AppSettings,
        project_id: str = "",
        project_memory: str = "",
        cross_project_context: str = "",
    ) -> Callable[..., Awaitable[str]]:
        """Create an async `delegate_to_specialist` tool for Boss / Lead roles.

        Each delegated specialist runs sequentially in a fresh, ephemeral sub-session
        (keeping context tiny and avoiding 2x KV-cache VRAM spikes on a single GPU),
        streams live step cards to the UI, and returns a compact summary to the Boss.
        """
        step_counter = [0]

        async def delegate_to_specialist(role_id: str, task: str) -> str:
            """Delegate a focused subtask to a fresh, low-context specialist agent (`planner`, `coder`, `tester`, or `reviewer`)."""
            target_id = (role_id or "").strip().lower()
            clean_task = (task or "").strip()
            if not clean_task:
                return "Error: delegated task cannot be empty."
            target_role = get_agent_role(settings, target_id)
            if target_role is None or target_role.id != target_id:
                avail = ", ".join(
                    r.id for r in settings.agent_roles if r.enabled and not r.can_delegate
                )
                return f"Error: unknown or disabled role '{role_id}'. Available specialists: {avail}."
            if target_role.can_delegate:
                return "Error: cannot delegate recursively to another Boss/delegator role. Pick `planner`, `coder`, `tester`, or `reviewer`."

            step_idx = step_counter[0]
            step_counter[0] += 1
            sub_session_id = str(uuid.uuid4())
            step_record: dict[str, Any] = {
                "step_index": step_idx,
                "total_steps": step_idx + 1,
                "role_id": target_role.id,
                "role_name": f"Delegated {target_role.name}",
                "role_icon": target_role.icon or "⚡",
                "status": "running",
                "content": "",
                "tool_calls": [],
                "source": "delegated",
            }
            await self._emit(parent_session_id, {"type": "orchestration_step", "step": dict(step_record)})

            async def _sub_emit(ev: dict[str, Any]) -> None:
                etype = ev.get("type")
                if etype in ("approval_request", "approval_resolved", "tool_call", "compaction"):
                    if etype == "tool_call" and ev.get("tool_call"):
                        tc = dict(ev["tool_call"])
                        tc["role_name"] = target_role.name
                        await self._emit(parent_session_id, {"type": "tool_call", "tool_call": tc})
                        return
                    await self._emit(parent_session_id, ev)
                elif etype == "heartbeat":
                    hb = dict(ev)
                    detail = hb.get("detail") or ""
                    prefix = f"{target_role.icon} Delegated {target_role.name}"
                    hb["detail"] = f"{prefix} · {detail}" if detail else prefix
                    await self._emit(parent_session_id, hb)
                elif etype == "text_delta":
                    step_record["content"] += ev.get("delta") or ""
                    await self._emit(
                        parent_session_id,
                        {
                            "type": "orchestration_step_delta",
                            "step_index": step_idx,
                            "delta": ev.get("delta") or "",
                        },
                    )

            try:
                res = await self.run_turn(
                    session_id=sub_session_id,
                    workspace_path=workspace_path,
                    prompt=clean_task,
                    attachments=[],
                    settings=settings,
                    emit=_sub_emit,
                    project_id=project_id,
                    project_memory=project_memory,
                    cross_project_context=cross_project_context,
                    role=target_role,
                )
                out_text = (res.get("content") or step_record["content"] or "").strip()
                step_record["status"] = "done"
                step_record["content"] = out_text
                await self._emit(parent_session_id, {"type": "orchestration_step", "step": dict(step_record)})
                if len(out_text) > 2800:
                    out_text = out_text[:2500] + "\n...[trimmed for Boss context]...\n" + out_text[-250:]
                return f"[{target_role.icon} {target_role.name} Result]\n{out_text or '(completed with no text output)'}"
            except Exception as exc:
                step_record["status"] = "error"
                step_record["content"] = f"Delegated task failed: {exc}"
                await self._emit(parent_session_id, {"type": "orchestration_step", "step": dict(step_record)})
                return f"[{target_role.name} Error] {exc}"
            finally:
                # Immediately close ephemeral sub-session so its runtime/memory is freed
                await self.close_session(sub_session_id)

        return delegate_to_specialist

    def _build_sdk_config(
        self,
        session_id: str,
        workspace_path: str,
        profile: ModelProfile,
        settings: AppSettings,
        project_id: str = "",
        project_memory: str = "",
        cross_project_context: str = "",
        role: Optional[AgentRoleConfig] = None,
    ) -> Any:
        ensure_app_dirs()
        workspace = os.path.abspath(os.path.expanduser(workspace_path))
        os.makedirs(workspace, exist_ok=True)

        # Build custom workspace Git/GitHub tools + Studio memory/cross-project tools
        custom_tools: list[Any] = []
        if settings.enable_git_tools:
            custom_tools.extend(make_workspace_git_tools(workspace))
        if project_id:
            custom_tools.extend(
                make_studio_memory_tools(
                    active_project_id=project_id,
                    enable_cross_project=bool(settings.enable_cross_project_context),
                )
            )
        if role is not None and role.can_delegate:
            custom_tools.append(
                self._make_delegation_tool(
                    parent_session_id=session_id,
                    workspace_path=workspace,
                    settings=settings,
                    project_id=project_id,
                    project_memory=project_memory,
                    cross_project_context=cross_project_context,
                )
            )

        # Build configured stdio MCP servers
        mcp_configs: list[Any] = []
        if McpStdioServer is not None:
            for srv in settings.mcp_servers:
                if not srv.enabled or not srv.command.strip():
                    continue
                mcp_kwargs: dict[str, Any] = {
                    "name": srv.name.strip() or srv.id,
                    "command": srv.command.strip(),
                    "args": list(srv.args),
                }
                if srv.env:
                    mcp_kwargs["env"] = dict(srv.env)
                mcp_configs.append(McpStdioServer(**mcp_kwargs))

        # Safety policies: workspace containment + approval gates for shell, Git push/commit, and MCP
        if settings.auto_approve_commands:
            policies: list[Any] = [
                policy.allow_all(),
                *policy.workspace_only([workspace]),
            ]
        else:
            handler = self._make_approval_handler(session_id)
            policies = [
                policy.confirm_run_command(handler=handler),
                *policy.workspace_only([workspace]),
            ]
            if settings.enable_git_tools:
                for git_tool_name in GIT_APPROVAL_TOOLS:
                    policies.append(policy.ask_user(git_tool_name, handler=handler))
            for mcp_srv in mcp_configs:
                policies.append(policy.ask_user(mcp_srv, handler=handler))

        sdk_conversation_id = (
            session_id
            if len(session_id) >= 32
            else str(uuid.uuid5(uuid.NAMESPACE_URL, f"antigravity-studio:{session_id}"))
        )

        common_kwargs: dict[str, Any] = {
            "workspaces": [workspace],
            "policies": policies,
            "save_dir": str(TRAJECTORIES_DIR),
            "conversation_id": sdk_conversation_id,
        }
        if custom_tools:
            common_kwargs["tools"] = custom_tools
        if mcp_configs:
            common_kwargs["mcp_servers"] = mcp_configs
        if SessionContinuationMode is not None:
            common_kwargs["session_continuation_mode"] = (
                SessionContinuationMode.CREATE_OR_RESUME
            )

        # Configure automatic context compaction threshold
        threshold = max(2048, int(settings.compaction_threshold or 28000))
        if CompactionConfig is not None:
            common_kwargs["compaction_config"] = CompactionConfig(
                token_threshold=threshold
            )

        # Notify UI when automatic context compaction fires
        if sdk_hooks is not None and hasattr(sdk_hooks, "on_compaction"):
            @sdk_hooks.on_compaction
            async def _notify_compaction(*_args: Any, **_kwargs: Any) -> None:
                await self._emit(
                    session_id,
                    {"type": "compaction", "threshold": threshold},
                )

            common_kwargs["hooks"] = [_notify_compaction]

        sys_parts: list[str] = []
        if settings.system_instructions.strip():
            sys_parts.append(settings.system_instructions.strip())
        global_mem = (settings.global_memory or "").strip()[:4000]
        if global_mem:
            sys_parts.append(
                "## General Memories & User Preferences (applies across all projects)\n"
                f"{global_mem}"
            )
        mem_clean = (project_memory or "").strip()[:4000]
        if mem_clean:
            sys_parts.append(
                "## Project Memory (carried over from previous sessions in this workspace)\n"
                "Use this as background context for what was already built, decided, and modified. "
                "Verify files on disk if anything looks outdated.\n\n"
                f"{mem_clean}"
            )
        if settings.enable_cross_project_context and (cross_project_context or "").strip():
            sys_parts.append(cross_project_context.strip()[:2200])
        if role is not None and role.system_prompt.strip():
            ro_note = (
                "\n- **Read-Only Advisory Role:** Do NOT create, edit, or delete files in this role."
                if role.read_only
                else ""
            )
            sys_parts.append(
                f"## Active Specialist Role: {role.icon} {role.name}\n"
                f"{role.system_prompt.strip()}{ro_note}"
            )
        if sys_parts:
            common_kwargs["system_instructions"] = "\n\n".join(sys_parts)

        if profile.provider == "litert":
            model_path = os.path.abspath(os.path.expanduser(profile.model_path))
            if not os.path.exists(model_path):
                raise FileNotFoundError(
                    f"LiteRT model checkpoint not found at {model_path}. "
                    "Import it first with `litert-lm import ...` or switch to an Ollama/MLX profile."
                )
            return LiteRTAgentConfig(
                model_path=model_path,
                backend=profile.litert_backend,
                **common_kwargs,
            )

        effective_base_url = profile.base_url
        has_role_temp = role is not None and role.temperature is not None
        if (settings.model_params.has_any_override() or has_role_temp) and profile.base_url.strip():
            studio_port = int(os.environ.get("ANTIGRAVITY_STUDIO_PORT", "8765"))
            if has_role_temp and role is not None:
                effective_base_url = (
                    f"http://127.0.0.1:{studio_port}/api/llm-proxy/{profile.id}/r/{role.id}/v1"
                )
            else:
                effective_base_url = (
                    f"http://127.0.0.1:{studio_port}/api/llm-proxy/{profile.id}/v1"
                )

        cfg = LocalOpenAIAgentConfig(
            model=profile.model,
            base_url=effective_base_url,
            **common_kwargs,
        )
        if settings.lightweight_preset:
            cfg = cfg.lightweight()
        return cfg

    async def _get_or_create_runtime(
        self,
        session_id: str,
        workspace_path: str,
        profile: ModelProfile,
        settings: AppSettings,
        project_id: str = "",
        project_memory: str = "",
        cross_project_context: str = "",
        role: Optional[AgentRoleConfig] = None,
    ) -> ActiveSessionRuntime:
        fp = self._fingerprint(
            workspace_path,
            profile,
            settings,
            project_id=project_id,
            project_memory=project_memory,
            cross_project_context=cross_project_context,
            role=role,
        )
        existing = self._sessions.get(session_id)
        if existing and existing.config_fingerprint == fp:
            return existing

        if existing:
            await self.close_session(session_id)

        cfg = self._build_sdk_config(
            session_id,
            workspace_path,
            profile,
            settings,
            project_id=project_id,
            project_memory=project_memory,
            cross_project_context=cross_project_context,
            role=role,
        )
        agent = Agent(cfg)
        await agent.__aenter__()
        runtime = ActiveSessionRuntime(
            session_id=session_id,
            workspace_path=workspace_path,
            config_fingerprint=fp,
            agent=agent,
        )
        self._sessions[session_id] = runtime
        return runtime

    async def run_turn(
        self,
        session_id: str,
        workspace_path: str,
        prompt: str,
        attachments: list[dict[str, Any]],
        settings: AppSettings,
        emit: EventCallback,
        project_id: str = "",
        project_memory: str = "",
        cross_project_context: str = "",
        role: Optional[AgentRoleConfig] = None,
    ) -> dict[str, Any]:
        """Run one agent turn, streaming thoughts, tool calls, and text tokens."""
        self.set_emitter(session_id, emit)

        # Roles pinned to Antigravity CLI (__agy_cli__) run via Google AI Pro (e.g. Neon):
        # Delegating Boss uses 1 frugal cloud call then hands off heavy lifting to local LLMs.
        if (
            role is not None
            and role.model_profile_id == "__agy_cli__"
            and not settings.demo_mode
        ):
            from .blueprint_runner import run_agy_cli_role_turn

            return await run_agy_cli_role_turn(
                agent_manager=self,
                session_id=session_id,
                workspace_path=workspace_path,
                prompt=prompt,
                settings=settings,
                emit=emit,
                project_id=project_id,
                project_memory=project_memory,
                role=role,
            )

        profile = get_active_profile(settings)
        if role is not None and role.model_profile_id:
            pinned = next(
                (p for p in settings.profiles if p.id == role.model_profile_id),
                None,
            )
            if pinned is not None:
                profile = pinned

        if settings.demo_mode or not SDK_AVAILABLE:
            return await self._run_demo_turn(
                session_id=session_id,
                workspace_path=workspace_path,
                prompt=prompt,
                attachments=attachments,
                profile=profile,
                settings=settings,
                emit=emit,
            )

        await emit(
            {
                "type": "heartbeat",
                "phase": "connecting",
                "detail": (
                    f"{role.icon} {role.name} · {profile.model or profile.name}"
                    if role is not None
                    else (profile.model or profile.name)
                ),
                "elapsed_sec": 0,
                "idle_sec": 0,
                "state": "active",
                "chunks": 0,
            }
        )

        runtime = await self._get_or_create_runtime(
            session_id=session_id,
            workspace_path=workspace_path,
            profile=profile,
            settings=settings,
            project_id=project_id,
            project_memory=project_memory,
            cross_project_context=cross_project_context,
            role=role,
        )

        async with runtime.lock:
            task = asyncio.create_task(
                self._execute_sdk_turn(
                    runtime=runtime,
                    prompt=prompt,
                    attachments=attachments,
                    settings=settings,
                    emit=emit,
                )
            )
            runtime.current_task = task
            try:
                result = await task
                if (result.get("usage") or {}).get("checkin_paused"):
                    # Stop the underlying SDK process cleanly so Ollama halts immediately;
                    # saved trajectory + files on disk stay intact for the next turn.
                    await self.close_session(session_id)
                return result
            except (TurnStalledError, SdkFatalStepError):
                # Reset the stuck/failed SDK subprocess so the next retry starts fresh
                await self.close_session(session_id)
                raise
            finally:
                runtime.current_task = None

    async def _execute_sdk_turn(
        self,
        runtime: ActiveSessionRuntime,
        prompt: str,
        attachments: list[dict[str, Any]],
        settings: AppSettings,
        emit: EventCallback,
    ) -> dict[str, Any]:
        payload: Any = _build_prompt_payload(prompt, attachments)

        started_at = time.monotonic()
        recent_token_samples: deque[tuple[float, int]] = deque()
        turn_state: dict[str, Any] = {
            "phase": "prefilling",
            "detail": "",
            "last_activity": started_at,
            "gen_started_at": None,
            "last_token_at": None,
            "active_gen_sec": 0.0,
            "chunks": 0,
            "thought_chars": 0,
            "text_chars": 0,
            "tool_count": 0,
            "loop_fragment": None,
        }

        def _record_token_activity(now: float, char_count: int) -> None:
            if turn_state["gen_started_at"] is None:
                turn_state["gen_started_at"] = now
            prev_tok = turn_state["last_token_at"]
            # Only count inter-token deltas <= 2.5s as active decoding; longer gaps are
            # tool execution, approval waits, or subsequent prompt prefills.
            if prev_tok is not None:
                gap = now - prev_tok
                if 0.0 < gap <= 2.5:
                    turn_state["active_gen_sec"] += gap
            turn_state["last_token_at"] = now
            recent_token_samples.append((now, char_count))
            cutoff = now - 6.0
            while recent_token_samples and recent_token_samples[0][0] < cutoff:
                recent_token_samples.popleft()

        stall_timeout = max(0, int(settings.stall_timeout_seconds or 0))
        prefill_timeout = max(0, int(getattr(settings, "prefill_timeout_seconds", 300) or 0))
        max_tool_calls = max(0, int(getattr(settings, "max_tool_calls_per_turn", 18) or 0))
        detect_loops = bool(settings.auto_detect_loops)

        loop = asyncio.get_running_loop()
        sdk_fatal_exc: list[SdkFatalStepError] = []
        stream_tasks: list[asyncio.Task[Any]] = []
        pause_info: list[dict[str, Any]] = []

        def _trigger_checkin_pause(reason: str, summary: str, note: str) -> None:
            if not pause_info:
                pause_info.append({"reason": reason, "summary": summary, "note": note})
            for t in stream_tasks:
                if not t.done():
                    t.cancel()

        def _on_sdk_fatal_error(msg: str) -> None:
            if not sdk_fatal_exc:
                sdk_fatal_exc.append(SdkFatalStepError(msg))
            for t in stream_tasks:
                if not t.done():
                    t.cancel()

        def _on_sdk_retry(_msg: str) -> None:
            turn_state["last_activity"] = time.monotonic()
            turn_state["last_token_at"] = None
            turn_state["phase"] = "prefilling"
            turn_state["detail"] = "retrying tool call"

        root_logger = logging.getLogger()
        sdk_log_handler = _SdkErrorLogHandler(
            loop,
            on_fatal=_on_sdk_fatal_error,
            on_retry=_on_sdk_retry,
        )
        root_logger.addHandler(sdk_log_handler)

        try:
            response = await runtime.agent.chat(payload)
            if sdk_fatal_exc:
                raise sdk_fatal_exc[0]
        except Exception:
            root_logger.removeHandler(sdk_log_handler)
            raise

        text_chunks: list[str] = []
        thought_chunks: list[str] = []
        tool_calls_log: list[dict[str, Any]] = []
        recent_tool_sigs: list[str] = []
        thought_tail = ""
        text_tail = ""
        stop_heartbeat = asyncio.Event()
        stalled_exc: list[TurnStalledError] = []

        async def stream_thoughts() -> None:
            nonlocal thought_tail
            if not hasattr(response, "thoughts"):
                return
            async for thought in response.thoughts:
                if thought:
                    now = time.monotonic()
                    thought_chunks.append(thought)
                    thought_tail = (thought_tail + thought)[-500:]
                    turn_state["phase"] = "thinking"
                    turn_state["last_activity"] = now
                    _record_token_activity(now, len(thought))
                    turn_state["chunks"] += 1
                    turn_state["thought_chars"] += len(thought)
                    await emit({"type": "thought_delta", "delta": thought})
                    if detect_loops:
                        frag = _detect_repetition_loop(thought_tail)
                        if frag:
                            turn_state["loop_fragment"] = frag
                            raise TurnStalledError(
                                f"Detected a model repetition loop ({frag!r}) in thoughts. "
                                "Stopped automatically and reset the agent session — click Retry to try again.",
                                reason="repetition_loop",
                            )

        async def stream_tools() -> None:
            if not hasattr(response, "tool_calls"):
                return
            async for call in response.tool_calls:
                raw_args = getattr(call, "args", {})
                if not isinstance(raw_args, dict):
                    raw_args = {"input": str(raw_args)}
                tool_name = getattr(call, "name", "tool")
                entry = {
                    "id": getattr(call, "id", uuid.uuid4().hex[:8]),
                    "name": tool_name,
                    "args": raw_args,
                    "status": "completed",
                }
                tool_calls_log.append(entry)
                turn_state["phase"] = "tool_running"
                turn_state["detail"] = tool_name
                turn_state["last_activity"] = time.monotonic()
                turn_state["last_token_at"] = None
                turn_state["tool_count"] += 1
                await emit({"type": "tool_call", "tool_call": entry})

                # Detect identical or alternating A-B-A-B-A-B agentic tool loops
                if detect_loops:
                    try:
                        sig = f"{tool_name}:{json.dumps(raw_args, sort_keys=True, default=str)[:260]}"
                    except Exception:
                        sig = tool_name
                    recent_tool_sigs.append(sig)
                    if len(recent_tool_sigs) > 8:
                        recent_tool_sigs.pop(0)
                    repeated_same = (
                        len(recent_tool_sigs) >= 4
                        and len(set(recent_tool_sigs[-4:])) == 1
                    )
                    alternating_ab = (
                        len(recent_tool_sigs) >= 6
                        and recent_tool_sigs[-6] == recent_tool_sigs[-4] == recent_tool_sigs[-2]
                        and recent_tool_sigs[-5] == recent_tool_sigs[-3] == recent_tool_sigs[-1]
                        and recent_tool_sigs[-6] != recent_tool_sigs[-5]
                    )
                    if repeated_same or alternating_ab:
                        _trigger_checkin_pause(
                            reason="tool_loop",
                            summary=f"Paused — repeated `{tool_name}` tool loop detected",
                            note=(
                                f"⏸️ **Check-In Pause (Tool Loop Detected):** The agent repeated `{tool_name}` "
                                f"in a loop ({turn_state['tool_count']} tool calls so far). "
                                "All edits already written to disk are preserved. Check the **Review / Files** tab "
                                "and send a steering hint or click **Continue** to proceed."
                            ),
                        )
                        return

                # Enforce configurable per-turn tool-call check-in cap
                if max_tool_calls > 0 and turn_state["tool_count"] >= max_tool_calls:
                    _trigger_checkin_pause(
                        reason="max_tool_calls",
                        summary=f"Paused for check-in ({turn_state['tool_count']}/{max_tool_calls} tool calls)",
                        note=(
                            f"⏸️ **Check-In Pause:** Reached your safety limit of **{max_tool_calls} tool calls** "
                            "for a single turn so the agent checks in before continuing. "
                            "All changes made so far are preserved on disk — inspect the **Review / Files** tab, "
                            "then click **Continue** or reply with feedback."
                        ),
                    )
                    return

        async def stream_text() -> None:
            nonlocal text_tail
            async for token in response:
                if token:
                    now = time.monotonic()
                    text_chunks.append(token)
                    text_tail = (text_tail + token)[-500:]
                    turn_state["phase"] = "writing"
                    turn_state["last_activity"] = now
                    _record_token_activity(now, len(token))
                    turn_state["chunks"] += 1
                    turn_state["text_chars"] += len(token)
                    await emit({"type": "text_delta", "delta": token})
                    if detect_loops:
                        frag = _detect_repetition_loop(text_tail)
                        if frag:
                            turn_state["loop_fragment"] = frag
                            raise TurnStalledError(
                                f"Detected a model repetition loop ({frag!r}). "
                                "Stopped automatically and reset the agent session — click Retry to try again.",
                                reason="repetition_loop",
                            )

        stream_tasks.extend(
            [
                asyncio.create_task(stream_thoughts()),
                asyncio.create_task(stream_tools()),
                asyncio.create_task(stream_text()),
            ]
        )

        async def heartbeat_watchdog() -> None:
            while not stop_heartbeat.is_set():
                await asyncio.sleep(1.5)
                if stop_heartbeat.is_set():
                    break
                now = time.monotonic()
                elapsed = int(now - started_at)
                waiting_approval = bool(
                    self.list_pending_approvals(runtime.session_id)
                )
                total_chars = turn_state["thought_chars"] + turn_state["text_chars"]
                est_tokens = total_chars // 4

                cutoff = now - 6.0
                while recent_token_samples and recent_token_samples[0][0] < cutoff:
                    recent_token_samples.popleft()

                active_sec = float(turn_state["active_gen_sec"])
                gen_started = turn_state["gen_started_at"]
                if (
                    turn_state["phase"] in ("thinking", "writing")
                    and len(recent_token_samples) >= 2
                    and (now - recent_token_samples[-1][0]) <= 3.0
                ):
                    win_chars = sum(c for _, c in recent_token_samples)
                    win_span = max(
                        0.35,
                        recent_token_samples[-1][0] - recent_token_samples[0][0],
                    )
                    tok_per_sec = round((win_chars / 4.0) / win_span, 1)
                elif active_sec >= 0.35 and est_tokens > 0:
                    tok_per_sec = round(est_tokens / active_sec, 1)
                elif gen_started is not None and est_tokens > 0:
                    tok_per_sec = round(est_tokens / max(0.5, now - gen_started), 1)
                else:
                    tok_per_sec = 0.0

                if waiting_approval:
                    turn_state["last_activity"] = now
                    phase = "waiting_approval"
                    idle = 0
                    effective_timeout = 0
                    health_state = "waiting"
                else:
                    phase = turn_state["phase"]
                    idle = int(now - turn_state["last_activity"])
                    is_prefill_phase = phase in ("connecting", "prefilling", "tool_running")
                    if is_prefill_phase:
                        effective_timeout = (
                            max(prefill_timeout, stall_timeout)
                            if prefill_timeout > 0 and stall_timeout > 0
                            else prefill_timeout
                        )
                        slow_after = 60
                    else:
                        effective_timeout = stall_timeout
                        slow_after = 25
                    health_state = "slow" if idle >= slow_after else "active"

                await emit(
                    {
                        "type": "heartbeat",
                        "phase": phase,
                        "detail": turn_state["detail"],
                        "elapsed_sec": elapsed,
                        "idle_sec": idle,
                        "state": health_state,
                        "chunks": turn_state["chunks"],
                        "thought_chars": turn_state["thought_chars"],
                        "text_chars": turn_state["text_chars"],
                        "est_tokens": est_tokens,
                        "tok_per_sec": tok_per_sec,
                        "effective_timeout": effective_timeout,
                        "tool_count": turn_state["tool_count"],
                        "max_tool_calls": max_tool_calls,
                    }
                )

                # Hard single-turn runaway token safety cap (prevents multi-million token runaways)
                if detect_loops and est_tokens >= 32000:
                    _trigger_checkin_pause(
                        reason="runaway_tokens",
                        summary=f"Paused for check-in (~{est_tokens:,} generated tokens in one turn)",
                        note=(
                            f"⏸️ **Check-In Pause (Runaway Output Guard):** This single turn generated "
                            f"~**{est_tokens:,} tokens**, so Studio paused to check in before burning more GPU time. "
                            "Inspect the progress in **Review / Files**, then click **Continue** or reply with feedback."
                        ),
                    )
                    break

                if effective_timeout > 0 and not waiting_approval and idle >= effective_timeout:
                    phase_label = (
                        "prompt prefill / tool processing"
                        if phase in ("connecting", "prefilling", "tool_running")
                        else "streaming"
                    )
                    stalled_exc.append(
                        TurnStalledError(
                            f"Agent produced no activity for {idle}s during {phase_label} "
                            f"(timeout: {effective_timeout}s). "
                            "Cancelled automatically and reset the runtime — click Retry to try again.",
                            reason="timeout",
                            idle_sec=idle,
                        )
                    )
                    for t in stream_tasks:
                        t.cancel()
                    break

        watchdog_task = asyncio.create_task(heartbeat_watchdog())
        try:
            await asyncio.gather(*stream_tasks)
            if sdk_fatal_exc:
                raise sdk_fatal_exc[0]
        except TurnStalledError:
            for t in stream_tasks:
                t.cancel()
            raise
        except asyncio.CancelledError:
            if pause_info:
                pass
            elif sdk_fatal_exc:
                raise sdk_fatal_exc[0] from None
            elif stalled_exc:
                raise stalled_exc[0] from None
            else:
                for t in stream_tasks:
                    t.cancel()
                raise
        finally:
            root_logger.removeHandler(sdk_log_handler)
            stop_heartbeat.set()
            watchdog_task.cancel()
            await asyncio.gather(watchdog_task, *stream_tasks, return_exceptions=True)

        usage: dict[str, Any] = {}
        meta = getattr(response, "usage_metadata", None)
        if meta is not None:
            usage = {
                "input_tokens": getattr(meta, "prompt_token_count", 0)
                or getattr(meta, "input_token_count", 0)
                or 0,
                "output_tokens": getattr(meta, "candidates_token_count", 0)
                or getattr(meta, "output_token_count", 0)
                or 0,
                "total_tokens": getattr(meta, "total_token_count", 0) or 0,
            }

        final_text = "".join(text_chunks)
        if pause_info:
            info = pause_info[0]
            usage["checkin_paused"] = True
            usage["pause_reason"] = info["reason"]
            usage["pause_summary"] = info["summary"]
            final_text = (
                f"{final_text.rstrip()}\n\n> {info['note']}"
                if final_text.strip()
                else f"> {info['note']}"
            )

        return {
            "content": final_text,
            "thoughts": "".join(thought_chunks),
            "tool_calls": tool_calls_log,
            "usage": usage,
        }

    async def _run_demo_turn(
        self,
        session_id: str,
        workspace_path: str,
        prompt: str,
        attachments: list[dict[str, Any]],
        profile: ModelProfile,
        settings: AppSettings,
        emit: EventCallback,
    ) -> dict[str, Any]:
        """Interactive preview mode when google-antigravity SDK or local LLM is not active."""
        thought_text = (
            f"Inspecting workspace `{Path(workspace_path).name}` using profile "
            f"`{profile.name}` ({profile.model or profile.model_path}). "
            "Checking project files before answering."
        )
        for chunk in [thought_text[i : i + 24] for i in range(0, len(thought_text), 24)]:
            await emit({"type": "thought_delta", "delta": chunk})
            await asyncio.sleep(0.03)

        # Inspect real files in the workspace so the preview feels grounded
        ws = Path(workspace_path)
        sample_files = []
        if ws.exists() and ws.is_dir():
            sample_files = sorted(
                p.name
                for p in ws.iterdir()
                if not p.name.startswith(".")
            )[:8]

        tool_entry = {
            "id": uuid.uuid4().hex[:8],
            "name": "view_file",
            "args": {"path": str(ws), "entries_found": len(sample_files)},
            "status": "completed",
        }
        await emit({"type": "tool_call", "tool_call": tool_entry})
        await asyncio.sleep(0.15)

        mode_note = (
            "**Preview Mode is active** (enable live inference by installing `google-antigravity` "
            "and turning off Demo Mode in Settings once Ollama / MLX is running)."
            if not SDK_AVAILABLE
            else "**Demo Mode is enabled** in Settings — toggle it off to send prompts directly to your local Gemma 4 model."
        )

        files_md = (
            ", ".join(f"`{name}`" for name in sample_files)
            if sample_files
            else "_(empty workspace)_"
        )
        attach_note = (
            f"\n\nAttached files received: {', '.join(a.get('name', 'file') for a in attachments)}"
            if attachments
            else ""
        )

        reply = (
            f"{mode_note}\n\n"
            f"### Workspace Ready: `{ws.name}`\n"
            f"- **Active Profile:** `{profile.name}`\n"
            f"- **Model:** `{profile.model or profile.model_path}`\n"
            f"- **Endpoint:** `{profile.base_url or 'LiteRT-LM on-device'}`\n"
            f"- **Top-level files:** {files_md}"
            f"{attach_note}\n\n"
            f"You asked:\n> {prompt}\n\n"
            "```python\n"
            "# Under the hood, Antigravity Studio runs:\n"
            "from google.antigravity import Agent, LocalOpenAIAgentConfig, policy\n\n"
            "config = LocalOpenAIAgentConfig(\n"
            f"    model={profile.model or 'gemma4:12b-mlx'!r},\n"
            f"    base_url={profile.base_url or 'http://localhost:11434/v1'!r},\n"
            f"    workspaces=[{str(ws)!r}],\n"
            ").lightweight()\n"
            "```\n"
        )

        for chunk in [reply[i : i + 18] for i in range(0, len(reply), 18)]:
            await emit({"type": "text_delta", "delta": chunk})
            await asyncio.sleep(0.015)

        usage = {
            "input_tokens": max(48, len(prompt.split()) * 2),
            "output_tokens": len(reply.split()) * 2,
            "total_tokens": max(48, len(prompt.split()) * 2) + len(reply.split()) * 2,
        }
        return {
            "content": reply,
            "thoughts": thought_text,
            "tool_calls": [tool_entry],
            "usage": usage,
        }
