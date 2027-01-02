"""FastAPI server & WebSocket hub for Antigravity Studio."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import platform
import socket
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import httpx
from fastapi import (
    Depends,
    FastAPI,
    File,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import storage
from .agent_service import (
    SDK_AVAILABLE,
    SDK_IMPORT_ERROR,
    AgentSessionManager,
    TurnStalledError,
)
from .cloud_reviewer import (
    _today_str as _reviewer_today_str,
    get_cloud_reviewer_status,
    run_cloud_review,
    run_local_review,
)
from .config import (
    UPLOADS_DIR,
    AgentRoleConfig,
    AppSettings,
    CloudReviewerConfig,
    CommonLibrariesConfig,
    McpServerEntry,
    ModelParameters,
    ModelProfile,
    ensure_app_dirs,
    get_active_profile,
    get_agent_role,
    load_settings,
    save_settings,
)
from .orchestrator import (
    ORCHESTRATION_PIPELINES,
    run_orchestrated_workflow,
)
from .project_setup import (
    build_ollama_modelfile,
    create_ollama_model,
    get_setup_job,
    start_project_setup,
)
from .studio_tools import build_cross_project_context
from .workspace_fs import (
    get_file_review_diff,
    get_git_overview,
    get_review_changes,
    list_workspace_tree,
    read_workspace_file,
    revert_workspace_file,
    write_workspace_file,
)
from .blueprint_runner import (
    build_architect_prompt,
    parse_todo_tasks,
    run_architect_escalation,
    run_architect_scaffold,
    run_micro_task,
    set_todo_task_status,
)
from .host_tools import (
    add_to_host_path,
    apply_extra_path_entries,
    apply_saved_env_to_process,
    detect_agy_cli,
    get_host_env_snapshot,
    get_user_path_entries,
    read_git_version,
    remove_from_host_path,
    resolve_cd_command,
    restart_ollama,
    spawn_terminal_process,
    test_agy_cli,
    update_host_env,
)

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
BOOT_ID = uuid.uuid4().hex[:12]

agent_manager = AgentSessionManager()
session_sockets: dict[str, set[WebSocket]] = {}
active_turns: dict[str, dict[str, Any]] = {}
active_turn_tasks: dict[str, asyncio.Task[Any]] = {}
session_queues: dict[str, list[dict[str, Any]]] = {}
session_steering_flags: set[str] = set()
session_last_errors: dict[str, dict[str, Any]] = {}
session_touched_files: dict[str, dict[str, dict[str, Any]]] = {}
blueprint_jobs: dict[str, dict[str, Any]] = {}


def _build_steered_prompt(
    original_prompt: str,
    steer_guidance: str,
    prior_snapshot: Optional[dict[str, Any]] = None,
) -> str:
    """Compose a compact continuation prompt that injects mid-turn user steering without restarting from scratch."""
    parts = [
        "## Live Steering Interjection from User",
        "You were mid-turn on the task below when the user stepped in with quick guidance. "
        "Pivot immediately to incorporate their hint without redoing completed work.",
    ]
    orig = (original_prompt or "").strip()
    if orig:
        parts.append(f"### Original Task\n{orig[:1500]}")

    if prior_snapshot:
        tool_summaries: list[str] = []
        for tc in (prior_snapshot.get("tool_calls") or [])[-10:]:
            if not isinstance(tc, dict):
                continue
            tname = tc.get("name") or "tool"
            args = tc.get("args") or {}
            target = (
                args.get("path")
                or args.get("file_path")
                or args.get("TargetFile")
                or args.get("command")
                or ""
            )
            tool_summaries.append(
                f"{tname}({str(target)[:70]})" if target else str(tname)
            )
        partial_text = (prior_snapshot.get("content") or "").strip()
        progress_lines: list[str] = []
        if tool_summaries:
            progress_lines.append("Tools already run: " + ", ".join(tool_summaries))
        if partial_text:
            progress_lines.append(f"Partial draft so far:\n{partial_text[:900]}")
        if progress_lines:
            parts.append("### Progress Before Steering\n" + "\n".join(progress_lines))

    parts.append(f"### User's Steering Guidance (follow this now)\n{steer_guidance.strip()}")
    return "\n\n".join(parts)

_FILE_MUTATING_TOOLS = {
    "create_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "delete_file",
    "write_file",
    "patch_file",
    "apply_patch",
}


def _record_agent_touched_file(
    session_id: str,
    workspace_path: str,
    tool_call: dict[str, Any],
) -> None:
    """Track files modified or created by the agent during a session for the Review tab."""
    tname = str(tool_call.get("name") or "").strip().lower()
    if tname not in _FILE_MUTATING_TOOLS:
        return
    args = tool_call.get("args") or {}
    if not isinstance(args, dict):
        return
    raw_target = (
        args.get("path")
        or args.get("file_path")
        or args.get("TargetFile")
        or args.get("filename")
        or ""
    )
    if not raw_target:
        return
    try:
        root = Path(workspace_path).expanduser().resolve()
        candidate = Path(str(raw_target))
        if not candidate.is_absolute():
            candidate = (root / candidate).resolve()
        else:
            candidate = candidate.resolve()
        rel = candidate.relative_to(root).as_posix()
    except Exception:
        rel = str(raw_target).replace("\\", "/").lstrip("./")
    if not rel:
        return
    bucket = session_touched_files.setdefault(session_id, {})
    bucket[rel] = {
        "action": tname,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

_reboot_handler: Optional[Any] = None
_reboot_in_progress = False


def register_reboot_handler(handler: Any) -> None:
    """Register a callback from main.py that exits with RESTART_EXIT_CODE (42)."""
    global _reboot_handler
    _reboot_handler = handler


@asynccontextmanager
async def lifespan(_app: FastAPI):
    ensure_app_dirs()
    settings = load_settings()
    apply_saved_env_to_process(settings.host_env)
    apply_extra_path_entries(settings.extra_path_entries)
    await storage.init_db()
    # Ensure at least one default project exists on first launch
    projects = await storage.list_projects()
    if not projects:
        default_ws = Path.cwd()
        proj = await storage.create_or_open_project(str(default_ws), default_ws.name)
        await storage.create_session(proj["id"], "Welcome Session")
    yield
    await agent_manager.close_all()


app = FastAPI(title="Antigravity Studio", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _compute_token(settings: AppSettings) -> str:
    if not settings.access_pin:
        return ""
    return hmac.new(
        settings.auth_secret.encode("utf-8"),
        settings.access_pin.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def verify_auth(x_studio_token: Optional[str] = Header(default=None)) -> AppSettings:
    settings = load_settings()
    if not settings.access_pin:
        return settings
    expected = _compute_token(settings)
    if not x_studio_token or not hmac.compare_digest(x_studio_token, expected):
        raise HTTPException(status_code=401, detail="PIN required")
    return settings


async def broadcast_session_event(session_id: str, event: dict[str, Any]) -> None:
    sockets = list(session_sockets.get(session_id, set()))
    stale: list[WebSocket] = []
    for ws in sockets:
        try:
            await ws.send_json(event)
        except Exception:
            stale.append(ws)
    for ws in stale:
        session_sockets.get(session_id, set()).discard(ws)


# ---------- Auth & Health ----------


class PinLoginRequest(BaseModel):
    pin: str


@app.get("/api/health")
async def health() -> dict[str, Any]:
    settings = load_settings()
    profile = get_active_profile(settings)
    return {
        "status": "ok",
        "boot_id": BOOT_ID,
        "supervised": os.environ.get("ANTIGRAVITY_STUDIO_SUPERVISED") == "1",
        "git": read_git_version(),
        "sdk_available": SDK_AVAILABLE,
        "sdk_import_error": SDK_IMPORT_ERROR,
        "demo_mode": settings.demo_mode or not SDK_AVAILABLE,
        "pin_required": bool(settings.access_pin),
        "active_profile": profile.model_dump(),
        "platform": platform.system(),
        "machine": platform.machine(),
    }


@app.post("/api/auth/login")
async def auth_login(req: PinLoginRequest) -> dict[str, Any]:
    settings = load_settings()
    if not settings.access_pin:
        return {"token": "", "pin_required": False}
    if not hmac.compare_digest(req.pin.strip(), settings.access_pin.strip()):
        raise HTTPException(status_code=401, detail="Incorrect PIN")
    return {"token": _compute_token(settings), "pin_required": True}


@app.get("/api/network-info")
async def network_info(
    _settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    port = int(os.environ.get("ANTIGRAVITY_STUDIO_PORT", "8765"))
    ips: list[str] = []
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))
        primary_ip = sock.getsockname()[0]
        sock.close()
        if primary_ip and not primary_ip.startswith("127."):
            ips.append(primary_ip)
    except Exception:
        pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in ips and not ip.startswith("127."):
                ips.append(ip)
    except Exception:
        pass

    urls = [f"http://{ip}:{port}" for ip in ips]
    return {
        "hostname": socket.gethostname(),
        "platform": platform.system(),
        "arch": platform.machine(),
        "port": port,
        "lan_ips": ips,
        "lan_urls": urls,
        "local_url": f"http://localhost:{port}",
    }


# ---------- Settings & Model Discovery ----------


class SettingsUpdateRequest(BaseModel):
    active_profile_id: Optional[str] = None
    profiles: Optional[list[ModelProfile]] = None
    agent_roles: Optional[list[AgentRoleConfig]] = None
    default_agent_role_id: Optional[str] = None
    auto_approve_commands: Optional[bool] = None
    lightweight_preset: Optional[bool] = None
    compaction_threshold: Optional[int] = None
    enable_git_tools: Optional[bool] = None
    mcp_servers: Optional[list[McpServerEntry]] = None
    send_shortcut: Optional[str] = None
    stall_timeout_seconds: Optional[int] = None
    prefill_timeout_seconds: Optional[int] = None
    max_tool_calls_per_turn: Optional[int] = None
    auto_detect_loops: Optional[bool] = None
    notify_on_complete: Optional[bool] = None
    notify_on_approval: Optional[bool] = None
    notify_sound: Optional[bool] = None
    system_instructions: Optional[str] = None
    global_memory: Optional[str] = None
    enable_cross_project_context: Optional[bool] = None
    model_params: Optional[ModelParameters] = None
    custom_modelfile: Optional[str] = None
    common_libraries: Optional[CommonLibrariesConfig] = None
    cloud_reviewer: Optional[CloudReviewerConfig] = None
    access_pin: Optional[str] = None
    demo_mode: Optional[bool] = None


@app.get("/api/settings")
async def get_settings(settings: AppSettings = Depends(verify_auth)) -> dict[str, Any]:
    data = settings.model_dump(exclude={"auth_secret"})
    data["has_pin"] = bool(settings.access_pin)
    data["access_pin"] = ""  # Never echo back stored PIN
    data["sdk_available"] = SDK_AVAILABLE
    return data


@app.put("/api/settings")
async def update_settings(
    req: SettingsUpdateRequest,
    settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    if req.active_profile_id is not None:
        settings.active_profile_id = req.active_profile_id
    if req.profiles is not None:
        settings.profiles = req.profiles
    if req.agent_roles is not None:
        settings.agent_roles = req.agent_roles
    if req.default_agent_role_id is not None:
        settings.default_agent_role_id = req.default_agent_role_id.strip() or "coder"
    if req.auto_approve_commands is not None:
        settings.auto_approve_commands = req.auto_approve_commands
    if req.lightweight_preset is not None:
        settings.lightweight_preset = req.lightweight_preset
    if req.compaction_threshold is not None:
        settings.compaction_threshold = max(2048, int(req.compaction_threshold))
    if req.enable_git_tools is not None:
        settings.enable_git_tools = req.enable_git_tools
    if req.mcp_servers is not None:
        settings.mcp_servers = req.mcp_servers
    if req.send_shortcut in ("enter", "shift_enter", "ctrl_enter"):
        settings.send_shortcut = req.send_shortcut  # type: ignore[assignment]
    if req.stall_timeout_seconds is not None:
        settings.stall_timeout_seconds = max(0, int(req.stall_timeout_seconds))
    if req.prefill_timeout_seconds is not None:
        settings.prefill_timeout_seconds = max(0, int(req.prefill_timeout_seconds))
    if req.max_tool_calls_per_turn is not None:
        settings.max_tool_calls_per_turn = max(0, int(req.max_tool_calls_per_turn))
    if req.auto_detect_loops is not None:
        settings.auto_detect_loops = req.auto_detect_loops
    if req.notify_on_complete is not None:
        settings.notify_on_complete = req.notify_on_complete
    if req.notify_on_approval is not None:
        settings.notify_on_approval = req.notify_on_approval
    if req.notify_sound is not None:
        settings.notify_sound = req.notify_sound
    if req.system_instructions is not None:
        settings.system_instructions = req.system_instructions
    if req.global_memory is not None:
        settings.global_memory = req.global_memory.strip()[:4000]
    if req.enable_cross_project_context is not None:
        settings.enable_cross_project_context = req.enable_cross_project_context
    if req.model_params is not None:
        settings.model_params = req.model_params
    if req.custom_modelfile is not None:
        settings.custom_modelfile = req.custom_modelfile[:16000]
    if req.common_libraries is not None:
        settings.common_libraries = req.common_libraries
    if req.cloud_reviewer is not None:
        prev_count = settings.cloud_reviewer.daily_review_count
        prev_date = settings.cloud_reviewer.daily_review_date
        updated_cr = req.cloud_reviewer
        updated_cr.daily_review_count = prev_count
        updated_cr.daily_review_date = prev_date
        settings.cloud_reviewer = updated_cr
    if req.access_pin is not None:
        settings.access_pin = req.access_pin.strip()
    if req.demo_mode is not None:
        settings.demo_mode = req.demo_mode

    save_settings(settings)
    data = settings.model_dump(exclude={"auth_secret"})
    data["has_pin"] = bool(settings.access_pin)
    data["access_pin"] = ""
    data["sdk_available"] = SDK_AVAILABLE
    data["new_token"] = _compute_token(settings)
    return data


@app.get("/api/agents")
async def api_list_agents(
    settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    """Return configured specialist agent roles and team orchestration pipelines."""
    return {
        "default_role_id": settings.default_agent_role_id or "coder",
        "roles": [r.model_dump() for r in settings.agent_roles],
        "pipelines": ORCHESTRATION_PIPELINES,
    }


async def _probe_ollama_ps(base_url: str) -> Optional[list[dict[str, Any]]]:
    """Query Ollama's /api/ps endpoint (when available) for live GPU % and context length."""
    clean = base_url.rstrip("/")
    origin = clean[:-3] if clean.endswith("/v1") else clean
    ps_url = f"{origin}/api/ps"
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            resp = await client.get(ps_url)
            if resp.status_code != 200:
                return None
            payload = resp.json()
            raw_models = payload.get("models")
            if not isinstance(raw_models, list):
                return None
            loaded: list[dict[str, Any]] = []
            for item in raw_models:
                if not isinstance(item, dict):
                    continue
                size = int(item.get("size") or 0)
                size_vram = int(item.get("size_vram") or 0)
                gpu_pct = round((size_vram / size) * 100) if size > 0 else None
                loaded.append(
                    {
                        "name": item.get("name") or item.get("model") or "",
                        "context_length": int(item.get("context_length") or 0),
                        "size_gb": round(size / (1024**3), 2) if size > 0 else 0,
                        "gpu_percent": gpu_pct,
                    }
                )
            return loaded
    except Exception:
        return None


@app.get("/api/models/discover")
async def discover_models(
    base_url: str = Query(..., description="OpenAI-compatible base URL, e.g. http://localhost:11434/v1"),
    _settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    clean = base_url.rstrip("/")
    url = f"{clean}/models"
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            payload = resp.json()
            models = [
                item.get("id")
                for item in payload.get("data", [])
                if isinstance(item, dict) and item.get("id")
            ]
            ollama_loaded = await _probe_ollama_ps(clean)
            return {
                "reachable": True,
                "endpoint": url,
                "models": models,
                "ollama_loaded": ollama_loaded,
            }
    except Exception as exc:
        return {
            "reachable": False,
            "endpoint": url,
            "models": [],
            "ollama_loaded": None,
            "error": str(exc),
        }


@app.get("/api/models/runtime")
async def model_runtime(
    base_url: Optional[str] = Query(default=None),
    settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    profile = get_active_profile(settings)
    target_url = (base_url or profile.base_url or "").strip()
    if not target_url or profile.provider != "openai":
        return {"supported": False, "loaded": []}
    loaded = await _probe_ollama_ps(target_url)
    return {
        "supported": loaded is not None,
        "loaded": loaded or [],
    }


# ---------- Projects & Sessions ----------


class CreateProjectRequest(BaseModel):
    path: str
    name: Optional[str] = None
    create_if_missing: bool = False
    install_common_libraries: Optional[bool] = None


class CreateSessionRequest(BaseModel):
    title: str = "New Session"


class RenameSessionRequest(BaseModel):
    title: str


@app.get("/api/projects")
async def api_list_projects(_settings: AppSettings = Depends(verify_auth)) -> list[dict[str, Any]]:
    projects = await storage.list_projects()
    for proj in projects:
        proj["exists"] = Path(proj["path"]).exists()
    return projects


@app.post("/api/projects")
async def api_create_project(
    req: CreateProjectRequest,
    settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    target = Path(req.path).expanduser().resolve()
    created_new_dir = False
    if not target.exists():
        if req.create_if_missing:
            target.mkdir(parents=True, exist_ok=True)
            created_new_dir = True
        else:
            raise HTTPException(
                status_code=400,
                detail=f"Directory does not exist: {target}. Check 'Create folder if missing' to create it.",
            )
    if not target.is_dir():
        raise HTTPException(status_code=400, detail=f"Not a directory: {target}")

    proj = await storage.create_or_open_project(str(target), req.name)
    sessions = await storage.list_sessions(proj["id"])
    if not sessions:
        await storage.create_session(proj["id"], "Main Session")
    proj["exists"] = True

    should_install = (
        req.install_common_libraries
        if req.install_common_libraries is not None
        else (created_new_dir and settings.common_libraries.auto_install_on_new_project)
    )
    if should_install and settings.common_libraries.has_any_items():
        proj["setup_job"] = start_project_setup(
            project_id=proj["id"],
            workspace_path=proj["path"],
            config=settings.common_libraries,
            host_env=settings.host_env,
        )
    return proj


@app.post("/api/projects/{project_id}/setup-libraries")
async def api_setup_project_libraries(
    project_id: str,
    settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    proj = await storage.get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="Project not found")
    if not settings.common_libraries.has_any_items():
        raise HTTPException(
            status_code=400,
            detail="No common libraries or setup commands are configured in Settings yet.",
        )
    return start_project_setup(
        project_id=project_id,
        workspace_path=proj["path"],
        config=settings.common_libraries,
        host_env=settings.host_env,
    )


@app.get("/api/projects/{project_id}/setup-status")
async def api_project_setup_status(
    project_id: str,
    _settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    return get_setup_job(project_id)


@app.delete("/api/projects/{project_id}")
async def api_delete_project(
    project_id: str,
    _settings: AppSettings = Depends(verify_auth),
) -> dict[str, str]:
    sessions = await storage.list_sessions(project_id)
    for sess in sessions:
        await agent_manager.close_session(sess["id"])
    await storage.delete_project(project_id)
    return {"status": "deleted"}


@app.get("/api/projects/{project_id}/sessions")
async def api_list_sessions(
    project_id: str,
    _settings: AppSettings = Depends(verify_auth),
) -> list[dict[str, Any]]:
    return await storage.list_sessions(project_id)


@app.post("/api/projects/{project_id}/sessions")
async def api_create_session(
    project_id: str,
    req: CreateSessionRequest,
    settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    proj = await storage.get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="Project not found")
    return await storage.create_session(
        project_id=project_id,
        title=req.title.strip() or "New Session",
        model_profile_id=settings.active_profile_id,
    )


@app.patch("/api/sessions/{session_id}")
async def api_rename_session(
    session_id: str,
    req: RenameSessionRequest,
    _settings: AppSettings = Depends(verify_auth),
) -> dict[str, str]:
    await storage.update_session(session_id, title=req.title.strip() or "Untitled")
    return {"status": "updated"}


@app.delete("/api/sessions/{session_id}")
async def api_delete_session(
    session_id: str,
    _settings: AppSettings = Depends(verify_auth),
) -> dict[str, str]:
    await agent_manager.close_session(session_id)
    active_turns.pop(session_id, None)
    session_queues.pop(session_id, None)
    session_steering_flags.discard(session_id)
    session_last_errors.pop(session_id, None)
    await storage.delete_session(session_id)
    return {"status": "deleted"}


@app.get("/api/sessions/{session_id}/messages")
async def api_list_messages(
    session_id: str,
    _settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    session = await storage.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    messages = await storage.list_messages(session_id)
    pending = agent_manager.list_pending_approvals(session_id)
    return {
        "session": session,
        "messages": messages,
        "pending_approvals": pending,
        "active_turn": active_turns.get(session_id),
        "queued_messages": list(session_queues.get(session_id, [])),
        "last_error": session_last_errors.get(session_id),
    }


# ---------- Cross-Session Project Memory & Handoff ----------


class UpdateMemoryRequest(BaseModel):
    memory: str


def _build_session_transcript(messages: list[dict[str, Any]], max_chars: int = 10000) -> str:
    """Flatten recent session messages & tool call targets into a compact transcript."""
    parts: list[str] = []
    for msg in messages:
        role = (msg.get("role") or "user").upper()
        content = (msg.get("content") or "").strip()
        if len(content) > 1400:
            content = content[:1100] + "\n...[trimmed]...\n" + content[-250:]
        tool_notes: list[str] = []
        for tc in msg.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            tname = tc.get("name") or "tool"
            args = tc.get("args") or {}
            target = (
                args.get("path")
                or args.get("file_path")
                or args.get("TargetFile")
                or args.get("command")
                or ""
            )
            if target:
                tool_notes.append(f"{tname}({str(target)[:80]})")
            else:
                tool_notes.append(str(tname))
        block = f"[{role}]"
        if tool_notes:
            block += f" Tools: {', '.join(tool_notes[:8])}"
        if content:
            block += f"\n{content}"
        parts.append(block)

    joined = "\n\n".join(parts)
    if len(joined) > max_chars:
        joined = "...[earlier messages omitted]...\n\n" + joined[-max_chars:]
    return joined


def _build_fallback_handoff_memory(
    existing_memory: str,
    messages: list[dict[str, Any]],
    git_info: dict[str, Any],
) -> str:
    """Deterministic fallback digest when the local LLM is unavailable or busy."""
    lines: list[str] = []
    if existing_memory.strip():
        lines.append("### Previous Project Notes")
        lines.append(existing_memory.strip()[:1200])

    user_msgs = [
        (m.get("content") or "").strip()
        for m in messages
        if m.get("role") == "user" and (m.get("content") or "").strip()
    ]
    if user_msgs:
        lines.append("\n### Recent Requests")
        for req in user_msgs[-4:]:
            snippet = " ".join(req.split())[:220]
            lines.append(f"- {snippet}")

    changed = git_info.get("changed_files") or []
    if changed:
        lines.append("\n### Modified Files (Git)")
        for item in changed[:12]:
            if isinstance(item, dict):
                lines.append(f"- {item.get('status', 'M')} {item.get('path', '')}")
            else:
                lines.append(f"- {item}")

    assistant_msgs = [
        (m.get("content") or "").strip()
        for m in messages
        if m.get("role") == "assistant" and (m.get("content") or "").strip()
    ]
    if assistant_msgs:
        lines.append("\n### Last Agent Update")
        lines.append(assistant_msgs[-1][:900])

    return "\n".join(lines).strip()[:3600]


async def _summarize_session_memory(
    project: dict[str, Any],
    messages: list[dict[str, Any]],
    settings: AppSettings,
) -> tuple[str, str]:
    """Produce a compact (<900 tok) project memory update via tool-free local LLM call or fallback."""
    existing_memory = (project.get("memory") or "").strip()
    git_info = get_git_overview(project["path"])
    transcript = _build_session_transcript(messages)

    changed_list = []
    for item in (git_info.get("changed_files") or [])[:15]:
        if isinstance(item, dict):
            changed_list.append(f"{item.get('status', 'M')} {item.get('path', '')}")
        else:
            changed_list.append(str(item))
    git_block = "\n".join(changed_list) if changed_list else "(none detected)"

    profile = get_active_profile(settings)
    if (
        not settings.demo_mode
        and profile.provider == "openai"
        and profile.base_url.strip()
        and profile.model.strip()
        and messages
    ):
        url = f"{profile.base_url.rstrip('/')}/chat/completions"
        sys_prompt = (
            "You update a compact Project Memory note so a fresh coding agent session can "
            "immediately continue work in this workspace. Output concise markdown bullets under "
            "4 headings: Goal, Completed & Modified Files, Key Decisions/Constraints, and Next Steps. "
            "Keep the entire response under 350 words (plain markdown, no preamble)."
        )
        user_prompt = (
            f"Project: {project['name']}\n\n"
            f"Existing Project Memory:\n{existing_memory or '(none yet)'}\n\n"
            f"Current Git Modified Files:\n{git_block}\n\n"
            f"Recent Session Transcript:\n{transcript}\n\n"
            "Write the updated, consolidated Project Memory now:"
        )
        try:
            async with httpx.AsyncClient(timeout=25.0) as client:
                resp = await client.post(
                    url,
                    json={
                        "model": profile.model,
                        "messages": [
                            {"role": "system", "content": sys_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                        "temperature": 0.2,
                        "max_tokens": 700,
                        "stream": False,
                    },
                )
                if resp.status_code == 200:
                    data = resp.json()
                    choices = data.get("choices") or []
                    if choices:
                        msg_obj = choices[0].get("message") or {}
                        text = (msg_obj.get("content") or "").strip()
                        if len(text) >= 40:
                            return text[:3600], "llm"
        except Exception:
            pass

    return _build_fallback_handoff_memory(existing_memory, messages, git_info), "fallback"


@app.get("/api/projects/{project_id}/memory")
async def api_get_project_memory(
    project_id: str,
    _settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    proj = await storage.get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="Project not found")
    return {"project_id": project_id, "memory": proj.get("memory") or ""}


@app.put("/api/projects/{project_id}/memory")
async def api_update_project_memory(
    project_id: str,
    req: UpdateMemoryRequest,
    _settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    proj = await storage.update_project_memory(project_id, req.memory)
    if not proj:
        raise HTTPException(status_code=404, detail="Project not found")
    return {"project_id": project_id, "memory": proj.get("memory") or ""}


@app.post("/api/sessions/{session_id}/handoff")
async def api_handoff_session(
    session_id: str,
    settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    """Summarize the current session into Project Memory and start a fresh session."""
    session = await storage.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    project = await storage.get_project(session["project_id"])
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    messages = await storage.list_messages(session_id)
    new_memory, source = await _summarize_session_memory(project, messages, settings)
    await storage.update_project_memory(project["id"], new_memory)

    # Close the old session's SDK subprocess cleanly so resources are freed
    await agent_manager.cancel_turn(session_id)
    await agent_manager.close_session(session_id)
    active_turns.pop(session_id, None)
    session_last_errors.pop(session_id, None)

    base_title = (session.get("title") or "Session").replace(" (cont.)", "").strip()
    next_title = f"{base_title[:36]} (cont.)" if base_title else "Continued Session"
    new_session = await storage.create_session(
        project_id=project["id"],
        title=next_title,
        model_profile_id=settings.active_profile_id,
    )
    return {
        "session": new_session,
        "memory": new_memory,
        "summary_source": source,
    }


# ---------- Workspace Files & Git ----------


class SaveFileRequest(BaseModel):
    path: str
    content: str


@app.get("/api/projects/{project_id}/tree")
async def api_project_tree(
    project_id: str,
    dir: str = Query(default=""),
    _settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    proj = await storage.get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="Project not found")
    try:
        tree = await asyncio.to_thread(list_workspace_tree, proj["path"], dir)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"root": proj["path"], "entries": tree}


@app.get("/api/projects/{project_id}/file")
async def api_read_file(
    project_id: str,
    path: str = Query(...),
    _settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    proj = await storage.get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="Project not found")
    try:
        return await asyncio.to_thread(read_workspace_file, proj["path"], path)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.put("/api/projects/{project_id}/file")
async def api_write_file(
    project_id: str,
    req: SaveFileRequest,
    _settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    proj = await storage.get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="Project not found")
    try:
        return await asyncio.to_thread(
            write_workspace_file, proj["path"], req.path, req.content
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@app.get("/api/projects/{project_id}/git")
async def api_project_git(
    project_id: str,
    _settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    proj = await storage.get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="Project not found")
    return await asyncio.to_thread(get_git_overview, proj["path"])


# ---------- Review Tab (Agent File Changes & Diffs) ----------


class RevertFileRequest(BaseModel):
    path: str


@app.get("/api/projects/{project_id}/review")
async def api_project_review(
    project_id: str,
    session_id: Optional[str] = Query(default=None),
    _settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    proj = await storage.get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="Project not found")
    touched = dict(session_touched_files.get(session_id, {})) if session_id else {}
    return await asyncio.to_thread(
        get_review_changes, proj["path"], agent_touched=touched
    )


@app.get("/api/projects/{project_id}/review/diff")
async def api_project_review_diff(
    project_id: str,
    path: str = Query(...),
    _settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    proj = await storage.get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="Project not found")
    try:
        return await asyncio.to_thread(get_file_review_diff, proj["path"], path)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/projects/{project_id}/review/revert")
async def api_project_review_revert(
    project_id: str,
    req: RevertFileRequest,
    _settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    proj = await storage.get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="Project not found")
    try:
        return await asyncio.to_thread(revert_workspace_file, proj["path"], req.path)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ---------- Cloud Reviewer (Local Lead + Cloud Verification) ----------


class CloudReviewRequest(BaseModel):
    session_id: Optional[str] = None
    file_path: str = ""
    user_prompt: str = ""
    assistant_summary: str = ""


@app.get("/api/cloud-reviewer/status")
async def api_cloud_reviewer_status(
    settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    return await asyncio.to_thread(get_cloud_reviewer_status, settings.cloud_reviewer)


@app.post("/api/projects/{project_id}/cloud-review")
async def api_project_cloud_review(
    project_id: str,
    req: CloudReviewRequest,
    settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    proj = await storage.get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="Project not found")

    user_prompt = (req.user_prompt or "").strip()
    assistant_summary = (req.assistant_summary or "").strip()

    # Pull the latest user prompt & local assistant reply from the session if not explicitly provided
    if req.session_id and (not user_prompt or not assistant_summary):
        try:
            msgs = await storage.list_messages(req.session_id)
            for msg in reversed(msgs):
                if not assistant_summary and msg.get("role") == "assistant" and msg.get("content"):
                    assistant_summary = str(msg["content"])
                elif not user_prompt and msg.get("role") == "user" and msg.get("content"):
                    user_prompt = str(msg["content"])
                if user_prompt and assistant_summary:
                    break
        except Exception:
            pass

    result = await run_cloud_review(
        cfg=settings.cloud_reviewer,
        workspace_path=proj["path"],
        file_path=req.file_path or "",
        user_prompt=user_prompt,
        assistant_summary=assistant_summary,
    )

    today = _reviewer_today_str()
    if result.get("ok"):
        cr = settings.cloud_reviewer
        if cr.daily_review_date != today:
            cr.daily_review_date = today
            cr.daily_review_count = 1
        else:
            cr.daily_review_count = max(0, int(cr.daily_review_count or 0)) + 1
        save_settings(settings)

    result["daily_count"] = (
        settings.cloud_reviewer.daily_review_count
        if settings.cloud_reviewer.daily_review_date == today
        else 0
    )
    result["daily_limit"] = max(0, int(settings.cloud_reviewer.daily_review_limit or 0))
    return result


@app.post("/api/projects/{project_id}/local-review")
async def api_local_review(
    project_id: str,
    req: CloudReviewRequest,
    settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    proj = await storage.get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="Project not found")

    user_prompt = (req.user_prompt or "").strip()
    assistant_summary = (req.assistant_summary or "").strip()

    if req.session_id and (not user_prompt or not assistant_summary):
        try:
            msgs = await storage.list_messages(req.session_id)
            for msg in reversed(msgs):
                if not assistant_summary and msg.get("role") == "assistant" and msg.get("content"):
                    assistant_summary = str(msg["content"])
                elif not user_prompt and msg.get("role") == "user" and msg.get("content"):
                    user_prompt = str(msg["content"])
                if user_prompt and assistant_summary:
                    break
        except Exception:
            pass

    return await run_local_review(
        settings=settings,
        workspace_path=proj["path"],
        file_path=req.file_path or "",
        user_prompt=user_prompt,
        assistant_summary=assistant_summary,
    )


# ---------- Architect Boss Blueprint & Stateless Micro-Task Runner ----------


class BlueprintScaffoldRequest(BaseModel):
    feature_description: str
    extra_notes: str = ""
    model_override: str = ""


class BlueprintToggleTaskRequest(BaseModel):
    done: bool


class BlueprintRunTaskRequest(BaseModel):
    max_retries: int = 3
    auto_revert_out_of_scope: bool = True
    post_review: str = "none"  # "none" | "local" | "cloud"


class BlueprintEscalateRequest(BaseModel):
    error_output: str = ""
    modified_files: list[str] = []
    model_override: str = ""


@app.get("/api/projects/{project_id}/blueprint")
async def api_get_blueprint(
    project_id: str,
    settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    proj = await storage.get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="Project not found")

    todo = await asyncio.to_thread(parse_todo_tasks, proj["path"])
    root = Path(proj["path"]).expanduser().resolve()
    cr_status = get_cloud_reviewer_status(settings.cloud_reviewer)

    coder_role = get_agent_role(settings, "coder")
    coder_prof = (
        next((p for p in settings.profiles if p.id == coder_role.model_profile_id), None)
        if coder_role and coder_role.model_profile_id
        else None
    ) or get_active_profile(settings)
    rev_role = get_agent_role(settings, "reviewer")
    rev_prof = (
        next((p for p in settings.profiles if p.id == rev_role.model_profile_id), None)
        if rev_role and rev_role.model_profile_id
        else None
    ) or get_active_profile(settings)

    return {
        "todo": todo,
        "agents_md_exists": (root / "AGENTS.md").is_file(),
        "agy_cli_found": cr_status.get("agy_cli_found", False),
        "agy_cli_model": settings.cloud_reviewer.agy_cli_model or "",
        "coder_model": coder_prof.model if coder_prof else "",
        "local_reviewer_model": rev_prof.model if rev_prof else "",
        "cloud_reviewer_backend": settings.cloud_reviewer.primary_backend,
        "job": blueprint_jobs.get(project_id),
    }


@app.post("/api/projects/{project_id}/blueprint/prompt")
async def api_blueprint_prompt(
    project_id: str,
    req: BlueprintScaffoldRequest,
    _settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    proj = await storage.get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="Project not found")
    return {
        "prompt": build_architect_prompt(req.feature_description, extra_notes=req.extra_notes),
    }


@app.post("/api/projects/{project_id}/blueprint/scaffold")
async def api_blueprint_scaffold(
    project_id: str,
    req: BlueprintScaffoldRequest,
    settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    proj = await storage.get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="Project not found")

    return await run_architect_scaffold(
        workspace_path=proj["path"],
        cfg=settings.cloud_reviewer,
        feature_description=req.feature_description,
        model_override=req.model_override,
        extra_notes=req.extra_notes,
    )


@app.post("/api/projects/{project_id}/blueprint/tasks/{task_id}/toggle")
async def api_blueprint_toggle_task(
    project_id: str,
    task_id: str,
    req: BlueprintToggleTaskRequest,
    _settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    proj = await storage.get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="Project not found")
    ok = await asyncio.to_thread(set_todo_task_status, proj["path"], task_id, req.done)
    if not ok:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found in TODO.md")
    return {"ok": True, "todo": await asyncio.to_thread(parse_todo_tasks, proj["path"])}


@app.get("/api/projects/{project_id}/blueprint/job")
async def api_blueprint_job_status(
    project_id: str,
    _settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    return {"job": blueprint_jobs.get(project_id)}


@app.post("/api/projects/{project_id}/blueprint/tasks/{task_id}/run")
async def api_blueprint_run_task(
    project_id: str,
    task_id: str,
    req: BlueprintRunTaskRequest,
    settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    proj = await storage.get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="Project not found")

    existing_job = blueprint_jobs.get(project_id)
    if existing_job and existing_job.get("running"):
        raise HTTPException(status_code=409, detail="A micro-task is already running for this project.")

    todo = await asyncio.to_thread(parse_todo_tasks, proj["path"])
    task = next(
        (t for t in todo.get("tasks", []) if t["id"].lower() == task_id.strip().lower()),
        None,
    )
    if task is None:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found in TODO.md")

    job_state: dict[str, Any] = {
        "job_id": uuid.uuid4().hex[:10],
        "project_id": project_id,
        "task_id": task["id"],
        "task_title": task["title"],
        "running": True,
        "phase": "starting",
        "detail": f"Starting stateless micro-task [{task['id']}]…",
        "attempt": 1,
        "max_attempts": max(1, min(int(req.max_retries or 3), 5)),
        "logs": [],
        "scope_warnings": [],
        "verified": False,
        "needs_escalation": False,
        "verify_exit_code": None,
        "verify_output": "",
        "touched_files": [],
        "review_result": None,
        "coder_summary": "",
        "started_at": datetime.now(timezone.utc).isoformat(),
    }
    blueprint_jobs[project_id] = job_state

    async def _on_progress(update: dict[str, Any]) -> None:
        job_state.update(update)

    async def _run_bg() -> None:
        try:
            fresh_settings = load_settings()
            latest_proj = await storage.get_project(project_id)
            proj_mem = (latest_proj or proj).get("memory") or ""
            res = await run_micro_task(
                agent_manager=agent_manager,
                workspace_path=proj["path"],
                project_id=project_id,
                project_memory=proj_mem,
                settings=fresh_settings,
                task=task,
                on_progress=_on_progress,
                max_retries=req.max_retries,
                auto_revert_out_of_scope=req.auto_revert_out_of_scope,
                post_review=req.post_review,
            )
            job_state.update(res)
            job_state["phase"] = "done" if res.get("verified") else "failed"
            job_state["detail"] = (
                f"[{task['id']}] Verified & marked complete ✓"
                if res.get("verified")
                else f"[{task['id']}] Failed after {job_state['max_attempts']} attempts — ready to escalate to Architect Boss"
            )
        except Exception as exc:
            job_state["phase"] = "error"
            job_state["detail"] = f"Micro-task runner error: {exc}"
            job_state["needs_escalation"] = True
            job_state["verify_output"] = str(exc)
        finally:
            job_state["running"] = False
            job_state["finished_at"] = datetime.now(timezone.utc).isoformat()

    asyncio.create_task(_run_bg())
    return {"ok": True, "job": job_state}


@app.post("/api/projects/{project_id}/blueprint/tasks/{task_id}/escalate")
async def api_blueprint_escalate_task(
    project_id: str,
    task_id: str,
    req: BlueprintEscalateRequest,
    settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    proj = await storage.get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="Project not found")

    todo = await asyncio.to_thread(parse_todo_tasks, proj["path"])
    task = next(
        (t for t in todo.get("tasks", []) if t["id"].lower() == task_id.strip().lower()),
        None,
    )
    if task is None:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found in TODO.md")

    last_job = blueprint_jobs.get(project_id) or {}
    err_txt = req.error_output.strip() or str(last_job.get("verify_output") or "")
    mod_files = req.modified_files or list(last_job.get("touched_files") or [])

    return await run_architect_escalation(
        workspace_path=proj["path"],
        cfg=settings.cloud_reviewer,
        task=task,
        error_output=err_txt,
        modified_files=mod_files,
        model_override=req.model_override,
    )


# ---------- Global Memory & Ollama Modelfile Studio ----------


@app.get("/api/memory/global")
async def api_get_global_memory(
    settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    return {
        "global_memory": settings.global_memory or "",
        "enable_cross_project_context": settings.enable_cross_project_context,
    }


class UpdateGlobalMemoryRequest(BaseModel):
    global_memory: Optional[str] = None
    enable_cross_project_context: Optional[bool] = None


@app.put("/api/memory/global")
async def api_update_global_memory(
    req: UpdateGlobalMemoryRequest,
    settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    if req.global_memory is not None:
        settings.global_memory = req.global_memory.strip()[:4000]
    if req.enable_cross_project_context is not None:
        settings.enable_cross_project_context = req.enable_cross_project_context
    save_settings(settings)
    return {
        "global_memory": settings.global_memory,
        "enable_cross_project_context": settings.enable_cross_project_context,
    }


class ModelfilePreviewRequest(BaseModel):
    base_model: Optional[str] = None
    system_instructions: Optional[str] = None
    global_memory: Optional[str] = None
    model_params: Optional[ModelParameters] = None


class ModelfileCreateRequest(BaseModel):
    model_name: str
    modelfile: str
    base_url: Optional[str] = None
    activate_profile: bool = False


@app.post("/api/ollama/modelfile/preview")
async def api_ollama_modelfile_preview(
    req: ModelfilePreviewRequest,
    settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    profile = get_active_profile(settings)
    base_model = (req.base_model or profile.model or "gemma4:12b").strip()
    sys_prompt = (
        req.system_instructions
        if req.system_instructions is not None
        else settings.system_instructions
    )
    global_mem = (
        req.global_memory
        if req.global_memory is not None
        else settings.global_memory
    )
    params = req.model_params if req.model_params is not None else settings.model_params
    content = build_ollama_modelfile(
        base_model=base_model,
        system_prompt=sys_prompt,
        global_memory=global_mem,
        params=params,
    )
    return {"base_model": base_model, "modelfile": content}


@app.post("/api/ollama/modelfile/create")
async def api_ollama_modelfile_create(
    req: ModelfileCreateRequest,
    settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    profile = get_active_profile(settings)
    base_url = (req.base_url or profile.base_url or "http://localhost:11434/v1").strip()
    try:
        result = await create_ollama_model(
            base_url=base_url,
            model_name=req.model_name,
            modelfile=req.modelfile,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    settings.custom_modelfile = req.modelfile[:16000]
    cleared_proxy_params = False
    if req.activate_profile:
        for prof in settings.profiles:
            if prof.id == settings.active_profile_id:
                prof.model = req.model_name.strip()
                break
        if settings.model_params.has_any_override():
            # Parameters are now baked into the custom Ollama Modelfile; clear
            # per-request proxy overrides so Studio talks directly to Ollama and
            # does not overwrite the Modelfile's PARAMETER directives.
            settings.model_params = ModelParameters()
            cleared_proxy_params = True
    save_settings(settings)
    if req.activate_profile:
        await agent_manager.close_all()
        if cleared_proxy_params:
            result["message"] = (
                f"{result.get('message', '')} Activated on profile and cleared proxy parameter overrides so the Modelfile's baked parameters apply directly."
            ).strip()
    result["activated"] = req.activate_profile
    result["cleared_proxy_params"] = cleared_proxy_params
    return result


# ---------- Transparent Local OpenAI Parameter Proxy ----------


def _inject_model_params(body: dict[str, Any], params: ModelParameters, is_ollama: bool) -> dict[str, Any]:
    """Inject user-configured sampling parameters into an OpenAI /chat/completions payload."""
    out = dict(body)
    if params.temperature is not None:
        out["temperature"] = float(params.temperature)
    if params.top_p is not None:
        out["top_p"] = float(params.top_p)
    if params.max_tokens is not None:
        out["max_tokens"] = int(params.max_tokens)
    if params.presence_penalty is not None:
        out["presence_penalty"] = float(params.presence_penalty)
    if params.frequency_penalty is not None:
        out["frequency_penalty"] = float(params.frequency_penalty)
    if params.seed is not None:
        out["seed"] = int(params.seed)

    # Extra sampling parameters supported by Ollama (`options`) and llama.cpp / LM Studio / vLLM
    if is_ollama:
        opts = dict(out.get("options") or {})
        if params.top_k is not None:
            opts["top_k"] = int(params.top_k)
        if params.repeat_penalty is not None:
            opts["repeat_penalty"] = float(params.repeat_penalty)
        if params.min_p is not None:
            opts["min_p"] = float(params.min_p)
        if params.num_ctx is not None:
            opts["num_ctx"] = int(params.num_ctx)
        if opts:
            out["options"] = opts
    else:
        if params.top_k is not None:
            out["top_k"] = int(params.top_k)
        if params.repeat_penalty is not None:
            out["repeat_penalty"] = float(params.repeat_penalty)
        if params.min_p is not None:
            out["min_p"] = float(params.min_p)
    return out


@app.api_route("/api/llm-proxy/{profile_id}/v1/{path:path}", methods=["GET", "POST"])
@app.api_route("/api/llm-proxy/{profile_id}/r/{role_id}/v1/{path:path}", methods=["GET", "POST"])
async def api_llm_proxy(
    profile_id: str,
    path: str,
    request: Request,
    role_id: Optional[str] = None,
) -> Response:
    """Loopback-only OpenAI-compatible proxy that injects user/role model parameters (temperature, top_p, etc.)."""
    client_host = request.client.host if request.client else ""
    if client_host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(status_code=403, detail="LLM parameter proxy is loopback-only.")

    settings = load_settings()
    profile = next((p for p in settings.profiles if p.id == profile_id), None)
    if profile is None:
        profile = get_active_profile(settings)
    upstream_base = (profile.base_url or "").rstrip("/")
    if not upstream_base:
        raise HTTPException(status_code=400, detail="Active profile has no OpenAI base_url.")

    upstream_url = f"{upstream_base}/{path.lstrip('/')}"
    if request.url.query:
        upstream_url = f"{upstream_url}?{request.url.query}"

    effective_params = settings.model_params.model_copy()
    if role_id:
        role_cfg = get_agent_role(settings, role_id)
        if role_cfg is not None and role_cfg.temperature is not None:
            effective_params.temperature = role_cfg.temperature

    is_ollama = ":11434" in upstream_base or "ollama" in (profile.name or "").lower()
    raw_body = await request.body()
    is_streaming = False

    if request.method == "POST" and path.strip("/") == "chat/completions" and raw_body:
        try:
            payload = json.loads(raw_body.decode("utf-8"))
            if isinstance(payload, dict):
                is_streaming = bool(payload.get("stream"))
                payload = _inject_model_params(payload, effective_params, is_ollama=is_ollama)
                raw_body = json.dumps(payload).encode("utf-8")
        except Exception:
            pass

    fwd_headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in ("host", "content-length", "connection", "transfer-encoding")
    }

    if is_streaming:
        client = httpx.AsyncClient(timeout=httpx.Timeout(connect=10.0, read=None, write=30.0, pool=10.0))
        req_obj = client.build_request(
            request.method,
            upstream_url,
            headers=fwd_headers,
            content=raw_body,
        )
        upstream_resp = await client.send(req_obj, stream=True)

        async def _iter_stream():
            try:
                async for chunk in upstream_resp.aiter_raw():
                    yield chunk
            finally:
                await upstream_resp.aclose()
                await client.aclose()

        return StreamingResponse(
            _iter_stream(),
            status_code=upstream_resp.status_code,
            media_type=upstream_resp.headers.get("content-type", "text/event-stream"),
        )

    async with httpx.AsyncClient(timeout=300.0) as client:
        upstream_resp = await client.request(
            request.method,
            upstream_url,
            headers=fwd_headers,
            content=raw_body,
        )
        return Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            media_type=upstream_resp.headers.get("content-type", "application/json"),
        )


# ---------- Multimodal Uploads ----------


@app.post("/api/upload")
async def api_upload_file(
    file: UploadFile = File(...),
    _settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    ensure_app_dirs()
    safe_name = Path(file.filename or "attachment").name
    unique_name = f"{uuid.uuid4().hex[:10]}_{safe_name}"
    dest = UPLOADS_DIR / unique_name
    content = await file.read()
    dest.write_bytes(content)
    return {
        "id": unique_name,
        "name": safe_name,
        "mime_type": file.content_type or "application/octet-stream",
        "size": len(content),
        "path": str(dest),
    }


# ---------- Real-Time WebSocket Session ----------


@app.websocket("/ws/sessions/{session_id}")
async def ws_session(
    websocket: WebSocket,
    session_id: str,
    token: Optional[str] = Query(default=None),
) -> None:
    settings = load_settings()
    if settings.access_pin:
        expected = _compute_token(settings)
        if not token or not hmac.compare_digest(token, expected):
            await websocket.close(code=4401)
            return

    session = await storage.get_session(session_id)
    if not session:
        await websocket.close(code=4404)
        return
    project = await storage.get_project(session["project_id"])
    if not project:
        await websocket.close(code=4404)
        return

    await websocket.accept()
    session_sockets.setdefault(session_id, set()).add(websocket)

    try:
        while True:
            data = await websocket.receive_json()
            msg_type = data.get("type")

            if msg_type == "ping":
                await websocket.send_json({"type": "pong"})
                continue

            if msg_type == "approval_decision":
                approval_id = str(data.get("approval_id", ""))
                approved = bool(data.get("approved", False))
                agent_manager.resolve_approval(approval_id, approved)
                continue

            def _is_turn_running() -> bool:
                t = active_turn_tasks.get(session_id)
                return bool(t is not None and not t.done())

            async def _broadcast_queue() -> None:
                await broadcast_session_event(
                    session_id,
                    {
                        "type": "queue_updated",
                        "queue": list(session_queues.get(session_id, [])),
                    },
                )

            async def _launch_turn(
                user_display_prompt: str,
                attachments: list[dict[str, Any]],
                req_role_id: str,
                req_pipeline_id: str,
                req_use_cloud_rev: bool,
                model_prompt_override: Optional[str] = None,
                is_steer: bool = False,
            ) -> None:
                prompt_text = user_display_prompt.strip() or "Please inspect the attached file(s)."
                effective_prompt = (model_prompt_override or prompt_text).strip()

                # Auto-title new sessions from the first user prompt
                existing_msgs = await storage.list_messages(session_id)
                if not existing_msgs and session["title"] in (
                    "New Session",
                    "Main Session",
                    "Welcome Session",
                ):
                    new_title = prompt_text[:44] + ("…" if len(prompt_text) > 44 else "")
                    await storage.update_session(session_id, title=new_title)
                    session["title"] = new_title
                    await broadcast_session_event(
                        session_id, {"type": "session_renamed", "title": new_title}
                    )

                user_msg = await storage.add_message(
                    session_id=session_id,
                    role="user",
                    content=prompt_text,
                    attachments=attachments,
                    usage={"steered": True} if is_steer else {},
                )
                await broadcast_session_event(
                    session_id, {"type": "user_message", "message": user_msg}
                )
                session_last_errors.pop(session_id, None)

                current_settings_pre = load_settings()
                selected_role_pre = get_agent_role(current_settings_pre, req_role_id or None)
                turn_role_meta = (
                    {
                        "agent_role_id": "orchestrator",
                        "agent_role_name": f"Team ({req_pipeline_id})",
                        "agent_role_icon": "🤖",
                    }
                    if req_pipeline_id
                    else {
                        "agent_role_id": selected_role_pre.id if selected_role_pre else "coder",
                        "agent_role_name": selected_role_pre.name if selected_role_pre else "Coder",
                        "agent_role_icon": selected_role_pre.icon if selected_role_pre else "⚡",
                    }
                )
                turn_snapshot: dict[str, Any] = {
                    "running": True,
                    "steered": False,
                    "prompt": prompt_text,
                    "content": "",
                    "thoughts": "",
                    "tool_calls": [],
                    "orchestration_steps": [],
                    "role_meta": turn_role_meta,
                    "last_heartbeat": None,
                }
                active_turns[session_id] = turn_snapshot
                await broadcast_session_event(
                    session_id, {"type": "turn_start", "role_meta": turn_role_meta}
                )

                async def _emit_and_track(
                    ev: dict[str, Any],
                    snap: dict[str, Any] = turn_snapshot,
                ) -> None:
                    if snap.get("steered"):
                        return
                    etype = ev.get("type")
                    if etype == "text_delta":
                        snap["content"] += ev.get("delta") or ""
                    elif etype == "thought_delta":
                        snap["thoughts"] += ev.get("delta") or ""
                    elif etype == "tool_call" and ev.get("tool_call"):
                        snap["tool_calls"].append(ev["tool_call"])
                        _record_agent_touched_file(
                            session_id, project["path"], ev["tool_call"]
                        )
                    elif etype == "orchestration_step" and ev.get("step"):
                        step = ev["step"]
                        sidx = int(step.get("step_index", 0))
                        while len(snap["orchestration_steps"]) <= sidx:
                            snap["orchestration_steps"].append({})
                        snap["orchestration_steps"][sidx] = dict(step)
                    elif etype == "orchestration_step_delta":
                        sidx = int(ev.get("step_index", 0))
                        if 0 <= sidx < len(snap["orchestration_steps"]):
                            snap["orchestration_steps"][sidx]["content"] = (
                                snap["orchestration_steps"][sidx].get("content", "")
                                + (ev.get("delta") or "")
                            )
                    elif etype == "heartbeat":
                        snap["last_heartbeat"] = ev
                    await broadcast_session_event(session_id, ev)

                # Run agent turn in background task so WS stays responsive to
                # approval_decision, queue, steer, and cancel frames!
                async def _run_turn_bg(
                    p: str = effective_prompt,
                    disp_p: str = prompt_text,
                    atts: list[dict[str, Any]] = attachments,
                    snap: dict[str, Any] = turn_snapshot,
                    role_id_arg: str = req_role_id,
                    pipeline_id_arg: str = req_pipeline_id,
                    use_cloud_arg: bool = req_use_cloud_rev,
                ) -> None:
                    current_settings = load_settings()
                    latest_proj = await storage.get_project(project["id"])
                    proj_memory = (latest_proj or project).get("memory") or ""
                    cross_ctx = ""
                    if current_settings.enable_cross_project_context:
                        all_projs = await storage.list_projects()
                        cross_ctx = build_cross_project_context(
                            project["id"], all_projs
                        )
                    completed_cleanly = False
                    try:
                        if pipeline_id_arg:
                            result = await run_orchestrated_workflow(
                                agent_manager=agent_manager,
                                session_id=session_id,
                                workspace_path=project["path"],
                                prompt=p,
                                attachments=atts,
                                settings=current_settings,
                                emit=_emit_and_track,
                                pipeline_id=pipeline_id_arg,
                                project_id=project["id"],
                                project_memory=proj_memory,
                                cross_project_context=cross_ctx,
                                use_cloud_reviewer=use_cloud_arg,
                            )
                        else:
                            chosen_role = get_agent_role(current_settings, role_id_arg or None)
                            result = await agent_manager.run_turn(
                                session_id=session_id,
                                workspace_path=project["path"],
                                prompt=p,
                                attachments=atts,
                                settings=current_settings,
                                emit=_emit_and_track,
                                project_id=project["id"],
                                project_memory=proj_memory,
                                cross_project_context=cross_ctx,
                                role=chosen_role,
                            )
                            if chosen_role is not None:
                                res_usage = dict(result.get("usage") or {})
                                res_usage["agent_role_id"] = chosen_role.id
                                res_usage["agent_role_name"] = chosen_role.name
                                res_usage["agent_role_icon"] = chosen_role.icon
                                res_usage["read_only"] = bool(chosen_role.read_only)
                                if snap.get("orchestration_steps"):
                                    res_usage["orchestration_steps"] = list(snap["orchestration_steps"])
                                result["usage"] = res_usage
                                if chosen_role.read_only and not res_usage.get("checkin_paused"):
                                    base_content = (result.get("content") or "").rstrip()
                                    ro_banner = (
                                        f"> {chosen_role.icon or '🧭'} **Read-Only Mode ({chosen_role.name}):** "
                                        "No folders or files were created or modified on disk during this turn. "
                                        "Switch to **⚡ Coder** (or a Team) when you're ready to implement changes."
                                    )
                                    if "Read-Only Mode (" not in base_content:
                                        result["content"] = (
                                            f"{base_content}\n\n{ro_banner}" if base_content else ro_banner
                                        )
                        if snap.get("steered") or session_id in session_steering_flags:
                            return
                        assistant_msg = await storage.add_message(
                            session_id=session_id,
                            role="assistant",
                            content=result.get("content", ""),
                            thoughts=result.get("thoughts", ""),
                            tool_calls=result.get("tool_calls", []),
                            usage=result.get("usage", {}),
                        )
                        usage = result.get("usage") or {}
                        await storage.update_session(
                            session_id,
                            add_input_tokens=int(usage.get("input_tokens", 0)),
                            add_output_tokens=int(usage.get("output_tokens", 0)),
                        )
                        updated_session = await storage.get_session(session_id)
                        if active_turns.get(session_id) is snap:
                            active_turns.pop(session_id, None)
                        await broadcast_session_event(
                            session_id,
                            {
                                "type": "turn_complete",
                                "message": assistant_msg,
                                "session": updated_session,
                            },
                        )
                        completed_cleanly = not bool(usage.get("checkin_paused"))
                    except asyncio.CancelledError:
                        if active_turns.get(session_id) is snap:
                            active_turns.pop(session_id, None)
                        if not snap.get("steered") and session_id not in session_steering_flags:
                            await broadcast_session_event(
                                session_id,
                                {"type": "turn_cancelled", "cancelled": True},
                            )
                    except TurnStalledError as exc:
                        if active_turns.get(session_id) is snap:
                            active_turns.pop(session_id, None)
                        if snap.get("steered") or session_id in session_steering_flags:
                            return
                        stall_ev = {
                            "type": "turn_stalled",
                            "id": f"stall-{uuid.uuid4().hex[:8]}",
                            "reason": exc.reason,
                            "error": str(exc),
                            "last_prompt": disp_p,
                        }
                        session_last_errors[session_id] = stall_ev
                        await broadcast_session_event(session_id, stall_ev)
                    except Exception as exc:
                        if active_turns.get(session_id) is snap:
                            active_turns.pop(session_id, None)
                        if snap.get("steered") or session_id in session_steering_flags:
                            return
                        raw_err = str(exc)
                        lower = raw_err.lower()
                        hint = ""
                        suggest_handoff = False
                        if (
                            "checkpoint_empty_summary" in lower
                            or "context summarization" in lower
                            or "cortex_step_type_checkpoint" in lower
                        ):
                            suggest_handoff = True
                            hint = (
                                "\n\n**Tip:** This session hit the context compaction limit and the local model returned "
                                "an empty summary. Tap **Continue in New Session** below to save a compact Project Memory "
                                "handoff and pick up right where you left off in a clean session."
                            )
                        elif (
                            "max_token_limit" in lower
                            or "checkpoint_config" in lower
                            or "could not convert a single message before hitting truncation" in lower
                        ):
                            suggest_handoff = True
                            hint = (
                                "\n\n**Tip:** Your **Auto-Compaction Threshold** in Settings is lower than the Antigravity SDK's "
                                "base prompt + tool definitions (~16k tokens). Raise `OLLAMA_CONTEXT_LENGTH` to `32768` "
                                "(with `OLLAMA_FLASH_ATTENTION=1` and `OLLAMA_KV_CACHE_TYPE=q8_0`), set **Auto-Compaction Threshold** "
                                "to `26000`–`28000`, and verify **Lightweight Preset** is ON."
                            )
                        elif (
                            "context length" in lower
                            or "prompt is longer" in lower
                            or "too many tokens" in lower
                            or "n_ctx" in lower
                        ):
                            suggest_handoff = True
                            hint = (
                                "\n\n**Tip:** Your local server's context window is smaller than this prompt. "
                                "Tap **Continue in New Session** below to carry Project Memory into a fresh session, "
                                "or raise `OLLAMA_CONTEXT_LENGTH` in Settings."
                            )
                        elif (
                            "compute error" in lower
                            or "out of memory" in lower
                            or ("500" in lower and "llama" in lower)
                        ):
                            hint = (
                                "\n\n**Tip:** Your GPU/RAM likely ran out of memory for the KV cache. "
                                "Enable `OLLAMA_FLASH_ATTENTION=1` and `OLLAMA_KV_CACHE_TYPE=q8_0` (or `q4_0`), "
                                "or lower `OLLAMA_CONTEXT_LENGTH`, then restart Ollama."
                            )
                        err_msg = f"Agent error: {raw_err}{hint}"
                        err_ev = {
                            "type": "turn_error",
                            "id": f"err-{uuid.uuid4().hex[:8]}",
                            "error": err_msg,
                            "last_prompt": disp_p,
                            "suggest_handoff": suggest_handoff,
                        }
                        session_last_errors[session_id] = err_ev
                        await broadcast_session_event(session_id, err_ev)
                    finally:
                        if active_turns.get(session_id) is snap:
                            active_turns.pop(session_id, None)
                        if active_turn_tasks.get(session_id) is asyncio.current_task():
                            active_turn_tasks.pop(session_id, None)

                    # Auto-drain next queued message when this turn finished cleanly
                    if completed_cleanly:
                        q = session_queues.get(session_id)
                        if q:
                            next_item = q.pop(0)
                            await _broadcast_queue()
                            await _launch_turn(
                                user_display_prompt=next_item["prompt"],
                                attachments=next_item.get("attachments") or [],
                                req_role_id=next_item.get("agent_role_id") or "",
                                req_pipeline_id=next_item.get("orchestration_pipeline") or "",
                                req_use_cloud_rev=bool(next_item.get("use_cloud_reviewer", False)),
                            )

                active_turn_tasks[session_id] = asyncio.create_task(_run_turn_bg())

            async def _steer_active_turn(
                steer_prompt: str,
                attachments: list[dict[str, Any]],
                req_role_id: str,
                req_pipeline_id: str,
                req_use_cloud_rev: bool,
            ) -> None:
                live_snap = active_turns.get(session_id)
                if live_snap is not None:
                    live_snap["steered"] = True
                prior_snap = dict(live_snap or {})
                orig_prompt = str(prior_snap.get("prompt") or "")

                session_steering_flags.add(session_id)
                try:
                    await agent_manager.cancel_turn(session_id)
                    bg_task = active_turn_tasks.get(session_id)
                    if bg_task and not bg_task.done():
                        bg_task.cancel()
                        try:
                            await asyncio.wait_for(asyncio.shield(bg_task), timeout=4.0)
                        except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                            pass
                    active_turns.pop(session_id, None)
                    active_turn_tasks.pop(session_id, None)
                finally:
                    session_steering_flags.discard(session_id)

                await broadcast_session_event(
                    session_id,
                    {"type": "turn_steered", "steer_prompt": steer_prompt},
                )
                steered_model_prompt = _build_steered_prompt(
                    original_prompt=orig_prompt,
                    steer_guidance=steer_prompt,
                    prior_snapshot=prior_snap,
                )
                await _launch_turn(
                    user_display_prompt=steer_prompt,
                    attachments=attachments,
                    req_role_id=req_role_id,
                    req_pipeline_id=req_pipeline_id,
                    req_use_cloud_rev=req_use_cloud_rev,
                    model_prompt_override=steered_model_prompt,
                    is_steer=True,
                )

            if msg_type == "cancel":
                cancelled = await agent_manager.cancel_turn(session_id)
                bg_task = active_turn_tasks.get(session_id)
                if bg_task and not bg_task.done():
                    bg_task.cancel()
                    cancelled = True
                await broadcast_session_event(
                    session_id, {"type": "turn_cancelled", "cancelled": cancelled}
                )
                continue

            if msg_type == "reset_runtime":
                bg_task = active_turn_tasks.pop(session_id, None)
                if bg_task and not bg_task.done():
                    bg_task.cancel()
                await agent_manager.cancel_turn(session_id)
                await agent_manager.close_session(session_id)
                active_turns.pop(session_id, None)
                session_queues.pop(session_id, None)
                session_steering_flags.discard(session_id)
                session_last_errors.pop(session_id, None)
                await _broadcast_queue()
                await broadcast_session_event(
                    session_id, {"type": "runtime_reset"}
                )
                continue

            if msg_type == "queue_remove":
                item_id = str(data.get("item_id") or "")
                q = session_queues.get(session_id, [])
                session_queues[session_id] = [it for it in q if it.get("id") != item_id]
                await _broadcast_queue()
                continue

            if msg_type == "queue_clear":
                session_queues[session_id] = []
                await _broadcast_queue()
                continue

            if msg_type == "queue_steer_now":
                item_id = str(data.get("item_id") or "")
                q = session_queues.get(session_id, [])
                target_item = next((it for it in q if it.get("id") == item_id), None)
                if target_item is not None:
                    session_queues[session_id] = [it for it in q if it.get("id") != item_id]
                    await _broadcast_queue()
                    if _is_turn_running():
                        await _steer_active_turn(
                            steer_prompt=target_item["prompt"],
                            attachments=target_item.get("attachments") or [],
                            req_role_id=target_item.get("agent_role_id") or "",
                            req_pipeline_id=target_item.get("orchestration_pipeline") or "",
                            req_use_cloud_rev=bool(target_item.get("use_cloud_reviewer", False)),
                        )
                    else:
                        await _launch_turn(
                            user_display_prompt=target_item["prompt"],
                            attachments=target_item.get("attachments") or [],
                            req_role_id=target_item.get("agent_role_id") or "",
                            req_pipeline_id=target_item.get("orchestration_pipeline") or "",
                            req_use_cloud_rev=bool(target_item.get("use_cloud_reviewer", False)),
                        )
                continue

            if msg_type == "chat":
                prompt = str(data.get("prompt", "")).strip()
                attachments = data.get("attachments") or []
                req_role_id = str(data.get("agent_role_id") or "").strip()
                req_pipeline_id = str(data.get("orchestration_pipeline") or "").strip()
                req_use_cloud_rev = bool(data.get("use_cloud_reviewer", False))
                delivery_mode = str(data.get("delivery_mode") or "queue").strip().lower()
                if not prompt and not attachments:
                    continue
                if not prompt:
                    prompt = "Please inspect the attached file(s)."

                if _is_turn_running():
                    if delivery_mode == "steer":
                        await _steer_active_turn(
                            steer_prompt=prompt,
                            attachments=attachments,
                            req_role_id=req_role_id,
                            req_pipeline_id=req_pipeline_id,
                            req_use_cloud_rev=req_use_cloud_rev,
                        )
                    else:
                        q = session_queues.setdefault(session_id, [])
                        q.append(
                            {
                                "id": f"q-{uuid.uuid4().hex[:8]}",
                                "prompt": prompt,
                                "attachments": attachments,
                                "agent_role_id": req_role_id,
                                "orchestration_pipeline": req_pipeline_id,
                                "use_cloud_reviewer": req_use_cloud_rev,
                                "created_at": datetime.now(timezone.utc).isoformat(),
                            }
                        )
                        await _broadcast_queue()
                else:
                    await _launch_turn(
                        user_display_prompt=prompt,
                        attachments=attachments,
                        req_role_id=req_role_id,
                        req_pipeline_id=req_pipeline_id,
                        req_use_cloud_rev=req_use_cloud_rev,
                    )

    except WebSocketDisconnect:
        pass
    finally:
        session_sockets.get(session_id, set()).discard(websocket)


# ---------- Remote Server Update & Reboot ----------


@app.post("/api/server/reboot")
async def api_server_reboot(
    _settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    global _reboot_in_progress
    if _reboot_handler is None:
        raise HTTPException(
            status_code=503,
            detail="Reboot is unavailable in --reload dev mode. Launch via start.sh / start.ps1 or main.py.",
        )
    if _reboot_in_progress:
        return {
            "status": "rebooting",
            "boot_id": BOOT_ID,
            "supervised": os.environ.get("ANTIGRAVITY_STUDIO_SUPERVISED") == "1",
        }
    _reboot_in_progress = True

    async def _trigger_delayed_reboot() -> None:
        await asyncio.sleep(0.45)
        try:
            await agent_manager.close_all()
        except Exception:
            pass
        if _reboot_handler is not None:
            _reboot_handler()

    asyncio.create_task(_trigger_delayed_reboot())
    return {
        "status": "rebooting",
        "boot_id": BOOT_ID,
        "supervised": os.environ.get("ANTIGRAVITY_STUDIO_SUPERVISED") == "1",
    }


# ---------- Host Environment & Ollama Controls ----------


class HostEnvUpdateRequest(BaseModel):
    env: dict[str, Optional[str]]
    persist_os: bool = True
    restart_ollama: bool = False


@app.get("/api/host/env")
async def api_get_host_env(
    settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    return get_host_env_snapshot(settings.host_env)


@app.put("/api/host/env")
async def api_update_host_env(
    req: HostEnvUpdateRequest,
    settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    new_saved, warnings = update_host_env(
        updates=req.env,
        existing_saved=settings.host_env,
        persist_os=req.persist_os,
    )
    settings.host_env = new_saved
    save_settings(settings)

    ollama_result: Optional[dict[str, Any]] = None
    if req.restart_ollama:
        ollama_result = await restart_ollama(settings.host_env)

    snapshot = get_host_env_snapshot(settings.host_env)
    snapshot["warnings"] = warnings
    snapshot["ollama_restart"] = ollama_result
    return snapshot


@app.post("/api/host/ollama/restart")
async def api_restart_ollama(
    settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    return await restart_ollama(settings.host_env)


class HostPathModifyRequest(BaseModel):
    path: str
    persist_os: bool = True


@app.get("/api/host/path")
async def api_get_host_path(
    scan: bool = Query(default=False, description="Deep-scan common folders for agy CLI"),
    settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    agy_info = await asyncio.to_thread(detect_agy_cli, scan)
    return {
        "platform": platform.system(),
        "extra_path_entries": list(settings.extra_path_entries or []),
        "user_path_entries": get_user_path_entries(),
        "agy": agy_info,
    }


@app.post("/api/host/path/add")
async def api_add_host_path(
    req: HostPathModifyRequest,
    settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    try:
        added_dir, new_extra, warnings = add_to_host_path(
            raw_path=req.path,
            existing_extra=settings.extra_path_entries,
            persist_os=req.persist_os,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    settings.extra_path_entries = new_extra
    save_settings(settings)
    agy_info = await asyncio.to_thread(detect_agy_cli, False)
    return {
        "added_dir": added_dir,
        "extra_path_entries": new_extra,
        "user_path_entries": get_user_path_entries(),
        "warnings": warnings,
        "agy": agy_info,
    }


@app.post("/api/host/path/remove")
async def api_remove_host_path(
    req: HostPathModifyRequest,
    settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    new_extra, warnings = remove_from_host_path(
        raw_path=req.path,
        existing_extra=settings.extra_path_entries,
        persist_os=req.persist_os,
    )
    settings.extra_path_entries = new_extra
    save_settings(settings)
    agy_info = await asyncio.to_thread(detect_agy_cli, False)
    return {
        "extra_path_entries": new_extra,
        "user_path_entries": get_user_path_entries(),
        "warnings": warnings,
        "agy": agy_info,
    }


@app.post("/api/host/agy/test")
async def api_test_agy(
    _settings: AppSettings = Depends(verify_auth),
) -> dict[str, Any]:
    return await test_agy_cli()


# ---------- Remote Host Terminal WebSocket ----------


@app.websocket("/ws/terminal")
async def ws_terminal(
    websocket: WebSocket,
    token: Optional[str] = Query(default=None),
    project_id: Optional[str] = Query(default=None),
) -> None:
    settings = load_settings()
    if settings.access_pin:
        expected = _compute_token(settings)
        if not token or not hmac.compare_digest(token, expected):
            await websocket.close(code=4401)
            return

    await websocket.accept()

    cwd = Path.cwd()
    if project_id:
        proj = await storage.get_project(project_id)
        if proj and Path(proj["path"]).is_dir():
            cwd = Path(proj["path"])

    active_proc: Optional[asyncio.subprocess.Process] = None
    active_task: Optional[asyncio.Task[Any]] = None

    async def _send(payload: dict[str, Any]) -> None:
        try:
            await websocket.send_json(payload)
        except Exception:
            pass

    await _send(
        {
            "type": "ready",
            "cwd": str(cwd),
            "platform": platform.system(),
            "hostname": socket.gethostname(),
        }
    )

    async def _run_command(cmd: str) -> None:
        nonlocal active_proc, cwd
        cd_target = resolve_cd_command(cmd, cwd)
        if cd_target is not None:
            if cd_target.is_dir():
                cwd = cd_target
                await _send({"type": "cwd", "cwd": str(cwd)})
                await _send({"type": "done", "exit_code": 0, "cwd": str(cwd)})
            else:
                await _send(
                    {
                        "type": "output",
                        "data": f"cd: no such directory: {cd_target}\n",
                    }
                )
                await _send({"type": "done", "exit_code": 1, "cwd": str(cwd)})
            return

        current_settings = load_settings()
        try:
            proc = await spawn_terminal_process(cmd, cwd, current_settings.host_env)
            active_proc = proc
            await _send({"type": "started", "command": cmd, "cwd": str(cwd)})

            assert proc.stdout is not None
            while True:
                chunk = await proc.stdout.read(2048)
                if not chunk:
                    break
                text = chunk.decode("utf-8", errors="replace")
                await _send({"type": "output", "data": text})

            code = await proc.wait()
            await _send({"type": "done", "exit_code": code, "cwd": str(cwd)})
        except asyncio.CancelledError:
            if active_proc and active_proc.returncode is None:
                try:
                    active_proc.terminate()
                except Exception:
                    pass
            await _send({"type": "output", "data": "\n^C (terminated)\n"})
            await _send({"type": "done", "exit_code": 130, "cwd": str(cwd)})
        except Exception as exc:
            await _send({"type": "output", "data": f"Error: {exc}\n"})
            await _send({"type": "done", "exit_code": 1, "cwd": str(cwd)})
        finally:
            active_proc = None

    try:
        while True:
            msg = await websocket.receive_json()
            mtype = msg.get("type")

            if mtype == "set_cwd":
                raw_path = str(msg.get("path", "")).strip()
                if raw_path == "~":
                    target = Path.home()
                else:
                    target = Path(raw_path).expanduser()
                if target.is_dir():
                    cwd = target.resolve()
                    await _send({"type": "cwd", "cwd": str(cwd)})
                else:
                    await _send({"type": "output", "data": f"Directory not found: {raw_path}\n"})
                continue

            if mtype == "kill":
                if active_proc and active_proc.returncode is None:
                    try:
                        active_proc.terminate()
                    except Exception:
                        pass
                if active_task and not active_task.done():
                    active_task.cancel()
                continue

            if mtype == "run":
                cmd = str(msg.get("command", "")).strip()
                if not cmd:
                    continue
                if active_task and not active_task.done():
                    await _send(
                        {
                            "type": "output",
                            "data": "[A command is already running — click Stop first.]\n",
                        }
                    )
                    continue
                active_task = asyncio.create_task(_run_command(cmd))

    except WebSocketDisconnect:
        pass
    finally:
        if active_proc and active_proc.returncode is None:
            try:
                active_proc.terminate()
            except Exception:
                pass
        if active_task and not active_task.done():
            active_task.cancel()


# ---------- Static PWA Frontend ----------

if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


@app.get("/manifest.json")
async def manifest() -> FileResponse:
    return FileResponse(FRONTEND_DIR / "manifest.json", media_type="application/manifest+json")


@app.get("/sw.js")
async def service_worker() -> FileResponse:
    return FileResponse(
        FRONTEND_DIR / "sw.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.get("/")
async def index() -> HTMLResponse:
    html = (FRONTEND_DIR / "index.html").read_text(encoding="utf-8")
    html = html.replace("/static/styles.css", f"/static/styles.css?v={BOOT_ID}")
    html = html.replace("/static/app.js", f"/static/app.js?v={BOOT_ID}")
    return HTMLResponse(
        content=html,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )
