"""Google Antigravity Python SDK session manager with streaming & interactive approvals."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from .config import (
    TRAJECTORIES_DIR,
    AppSettings,
    ModelProfile,
    ensure_app_dirs,
    get_active_profile,
)

from .git_tools import GIT_APPROVAL_TOOLS, make_workspace_git_tools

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
        self, workspace_path: str, profile: ModelProfile, settings: AppSettings
    ) -> str:
        return json.dumps(
            {
                "workspace": workspace_path,
                "provider": profile.provider,
                "base_url": profile.base_url,
                "model": profile.model,
                "model_path": profile.model_path,
                "litert_backend": profile.litert_backend,
                "auto_approve": settings.auto_approve_commands,
                "lightweight": settings.lightweight_preset,
                "compaction_threshold": settings.compaction_threshold,
                "enable_git_tools": settings.enable_git_tools,
                "mcp_servers": [s.model_dump() for s in settings.mcp_servers],
                "system_instructions": settings.system_instructions,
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

    def _build_sdk_config(
        self,
        session_id: str,
        workspace_path: str,
        profile: ModelProfile,
        settings: AppSettings,
    ) -> Any:
        ensure_app_dirs()
        workspace = os.path.abspath(os.path.expanduser(workspace_path))
        os.makedirs(workspace, exist_ok=True)

        # Build custom workspace Git/GitHub tools when enabled
        custom_tools = (
            make_workspace_git_tools(workspace) if settings.enable_git_tools else []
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
        threshold = max(2048, int(settings.compaction_threshold or 16384))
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

        if settings.system_instructions.strip():
            common_kwargs["system_instructions"] = settings.system_instructions.strip()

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

        cfg = LocalOpenAIAgentConfig(
            model=profile.model,
            base_url=profile.base_url,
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
    ) -> ActiveSessionRuntime:
        fp = self._fingerprint(workspace_path, profile, settings)
        existing = self._sessions.get(session_id)
        if existing and existing.config_fingerprint == fp:
            return existing

        if existing:
            await self.close_session(session_id)

        cfg = self._build_sdk_config(session_id, workspace_path, profile, settings)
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
    ) -> dict[str, Any]:
        """Run one agent turn, streaming thoughts, tool calls, and text tokens."""
        self.set_emitter(session_id, emit)
        profile = get_active_profile(settings)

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

        runtime = await self._get_or_create_runtime(
            session_id=session_id,
            workspace_path=workspace_path,
            profile=profile,
            settings=settings,
        )

        async with runtime.lock:
            task = asyncio.create_task(
                self._execute_sdk_turn(
                    runtime=runtime,
                    prompt=prompt,
                    attachments=attachments,
                    emit=emit,
                )
            )
            runtime.current_task = task
            try:
                return await task
            finally:
                runtime.current_task = None

    async def _execute_sdk_turn(
        self,
        runtime: ActiveSessionRuntime,
        prompt: str,
        attachments: list[dict[str, Any]],
        emit: EventCallback,
    ) -> dict[str, Any]:
        payload: Any = prompt
        if attachments and sdk_from_file is not None:
            parts: list[Any] = [prompt]
            for att in attachments:
                path = att.get("path")
                if path and os.path.exists(path):
                    parts.append(sdk_from_file(path))
            payload = parts

        response = await runtime.agent.chat(payload)

        text_chunks: list[str] = []
        thought_chunks: list[str] = []
        tool_calls_log: list[dict[str, Any]] = []

        async def stream_thoughts() -> None:
            if not hasattr(response, "thoughts"):
                return
            async for thought in response.thoughts:
                if thought:
                    thought_chunks.append(thought)
                    await emit({"type": "thought_delta", "delta": thought})

        async def stream_tools() -> None:
            if not hasattr(response, "tool_calls"):
                return
            async for call in response.tool_calls:
                raw_args = getattr(call, "args", {})
                if not isinstance(raw_args, dict):
                    raw_args = {"input": str(raw_args)}
                entry = {
                    "id": getattr(call, "id", uuid.uuid4().hex[:8]),
                    "name": getattr(call, "name", "tool"),
                    "args": raw_args,
                    "status": "completed",
                }
                tool_calls_log.append(entry)
                await emit({"type": "tool_call", "tool_call": entry})

        async def stream_text() -> None:
            async for token in response:
                if token:
                    text_chunks.append(token)
                    await emit({"type": "text_delta", "delta": token})

        await asyncio.gather(stream_thoughts(), stream_tools(), stream_text())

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

        return {
            "content": "".join(text_chunks),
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
