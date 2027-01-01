"""Persistent configuration and provider presets for Antigravity Studio."""

from __future__ import annotations

import json
import os
import platform
import secrets
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, Field

APP_DATA_DIR = Path(
    os.environ.get("ANTIGRAVITY_STUDIO_HOME", Path.home() / ".antigravity-studio")
).expanduser()
CONFIG_FILE = APP_DATA_DIR / "config.json"
DB_FILE = APP_DATA_DIR / "studio.db"
UPLOADS_DIR = APP_DATA_DIR / "uploads"
TRAJECTORIES_DIR = APP_DATA_DIR / "trajectories"


class ModelProfile(BaseModel):
    """A saved local model connection profile."""

    id: str
    name: str
    provider: Literal["openai", "litert"] = "openai"
    base_url: str = "http://localhost:11434/v1"
    model: str = "gemma4:12b"
    model_path: str = ""
    litert_backend: Literal["gpu", "npu", "cpu"] = "gpu"
    notes: str = ""


class McpServerEntry(BaseModel):
    """A user-configured stdio MCP server."""

    id: str
    name: str
    enabled: bool = True
    command: str
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)


class ModelParameters(BaseModel):
    """Optional inference generation parameters injected via local proxy or Ollama Modelfile."""

    temperature: Optional[float] = None
    top_p: Optional[float] = None
    top_k: Optional[int] = None
    repeat_penalty: Optional[float] = None
    min_p: Optional[float] = None
    max_tokens: Optional[int] = None
    presence_penalty: Optional[float] = None
    frequency_penalty: Optional[float] = None
    num_ctx: Optional[int] = None
    seed: Optional[int] = None

    def has_any_override(self) -> bool:
        return any(
            getattr(self, field_name) is not None
            for field_name in (
                "temperature",
                "top_p",
                "top_k",
                "repeat_penalty",
                "min_p",
                "max_tokens",
                "presence_penalty",
                "frequency_penalty",
                "num_ctx",
                "seed",
            )
        )


class CommonLibrariesConfig(BaseModel):
    """Default packages and setup commands automatically installed for new projects."""

    auto_install_on_new_project: bool = True
    python_create_venv: bool = True
    python_packages: list[str] = Field(default_factory=list)
    node_init_package_json: bool = True
    node_packages: list[str] = Field(default_factory=list)
    custom_setup_commands: list[str] = Field(default_factory=list)

    def has_any_items(self) -> bool:
        return bool(
            self.python_packages or self.node_packages or self.custom_setup_commands
        )


class CloudReviewerConfig(BaseModel):
    """Optional cloud verification reviewer that checks local LLM diffs with automatic fallback."""

    primary_backend: Literal["off", "agy_cli", "gemini_api", "openai_api"] = "agy_cli"
    backup_backend: Literal["none", "agy_cli", "gemini_api", "openai_api"] = "gemini_api"
    auto_review_after_edits: bool = False

    # Antigravity CLI (uses signed-in Google AI Pro / Antigravity plan quota)
    agy_cli_path: str = "agy"
    agy_cli_model: str = ""
    agy_cli_extra_args: str = ""

    # Google AI Studio free-tier Gemini API (hard-stops on 429 when no billing attached)
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"

    # OpenAI-compatible free-tier API (OpenRouter :free, Groq, GitHub Models, etc.)
    openai_base_url: str = "https://openrouter.ai/api/v1"
    openai_api_key: str = ""
    openai_model: str = "meta-llama/llama-3.3-70b-instruct:free"

    # Token & quota guardrails
    max_diff_chars: int = 12000
    max_output_tokens: int = 1024
    daily_review_limit: int = 25
    daily_review_count: int = 0
    daily_review_date: str = ""


class AgentRoleConfig(BaseModel):
    """A specialist agent role in the multi-agent roster."""

    id: str
    name: str
    icon: str = "⚡"
    description: str = ""
    system_prompt: str = ""
    model_profile_id: str = ""  # Empty = use active Studio profile
    temperature: Optional[float] = None
    read_only: bool = False
    can_delegate: bool = False
    enabled: bool = True
    builtin: bool = False


class AppSettings(BaseModel):
    """Top-level persistent settings for Antigravity Studio."""

    active_profile_id: str = "mac-mlx"
    profiles: list[ModelProfile] = Field(default_factory=list)
    agent_roles: list[AgentRoleConfig] = Field(default_factory=list)
    default_agent_role_id: str = "coder"
    auto_approve_commands: bool = False
    lightweight_preset: bool = True
    compaction_threshold: int = 28000
    enable_git_tools: bool = True
    mcp_servers: list[McpServerEntry] = Field(default_factory=list)
    send_shortcut: Literal["enter", "shift_enter", "ctrl_enter"] = "shift_enter"
    stall_timeout_seconds: int = 120
    prefill_timeout_seconds: int = 300
    max_tool_calls_per_turn: int = 18
    auto_detect_loops: bool = True
    notify_on_complete: bool = True
    notify_on_approval: bool = True
    notify_sound: bool = True
    system_instructions: str = (
        "You are a focused, pragmatic software engineering assistant working inside "
        "the user's local project workspace. Keep explanations clear and concise, inspect "
        "relevant files incrementally (start with top-level structure, skip node_modules, "
        ".venv, build outputs, and lockfiles, and read targeted ranges instead of dumping "
        "entire directories), and verify your changes when appropriate."
    )
    global_memory: str = ""
    enable_cross_project_context: bool = True
    model_params: ModelParameters = Field(default_factory=ModelParameters)
    custom_modelfile: str = ""
    common_libraries: CommonLibrariesConfig = Field(default_factory=CommonLibrariesConfig)
    cloud_reviewer: CloudReviewerConfig = Field(default_factory=CloudReviewerConfig)
    access_pin: str = ""  # Optional PIN for private LAN / Tailscale access
    auth_secret: str = Field(default_factory=lambda: secrets.token_hex(24))
    demo_mode: bool = False
    host_env: dict[str, str] = Field(default_factory=dict)
    extra_path_entries: list[str] = Field(default_factory=list)


def default_profiles() -> list[ModelProfile]:
    """Return sensible cross-platform defaults for MacBook Air (MLX) and Windows 11."""
    return [
        ModelProfile(
            id="mac-mlx",
            name="MacBook Air · Gemma 4 12B MLX (Ollama)",
            provider="openai",
            base_url="http://localhost:11434/v1",
            model="gemma4:12b-mlx",
            notes="Apple Silicon MLX-accelerated Gemma 4 12B via Ollama.",
        ),
        ModelProfile(
            id="mac-mlx-server",
            name="MacBook Air · mlx_lm.server",
            provider="openai",
            base_url="http://localhost:8080/v1",
            model="mlx-community/gemma-4-12b-it-4bit",
            notes="Direct Apple MLX OpenAI-compatible server (mlx_lm.server --port 8080).",
        ),
        ModelProfile(
            id="win-ollama",
            name="Windows 11 PC · Gemma 4 12B (Ollama)",
            provider="openai",
            base_url="http://localhost:11434/v1",
            model="gemma4:12b",
            notes="Local Gemma 4 12B running on Windows 11 via Ollama.",
        ),
        ModelProfile(
            id="lm-studio",
            name="LM Studio (Local OpenAI API)",
            provider="openai",
            base_url="http://localhost:1234/v1",
            model="gemma4:12b",
            notes="LM Studio local server (supports MLX on Mac and GGUF/CUDA on Windows).",
        ),
        ModelProfile(
            id="litert-local",
            name="LiteRT-LM (On-Device .litertlm)",
            provider="litert",
            base_url="",
            model="",
            model_path=str(Path.home() / ".litert-lm/models/gemma4-12b/model.litertlm"),
            litert_backend="gpu",
            notes="Managed on-device LiteRT-LM runtime via LiteRTAgentConfig.",
        ),
    ]


def _default_profile_id_for_os() -> str:
    if platform.system() == "Darwin":
        return "mac-mlx"
    if platform.system() == "Windows":
        return "win-ollama"
    return "win-ollama"


def ensure_app_dirs() -> None:
    """Create persistent studio directories if they do not exist."""
    for directory in (APP_DATA_DIR, UPLOADS_DIR, TRAJECTORIES_DIR):
        directory.mkdir(parents=True, exist_ok=True)


def default_agent_roles() -> list[AgentRoleConfig]:
    """Return built-in specialist agent roles for single-role and orchestrated team workflows."""
    return [
        AgentRoleConfig(
            id="coder",
            name="Coder",
            icon="⚡",
            description="Makes surgical, verified code edits without breaking existing functionality.",
            system_prompt=(
                "You are the Coder specialist. Make minimal, surgical edits to implement the request. "
                "NEVER overwrite existing working files with placeholder stubs or `# Implementation logic here`. "
                "NEVER assume folders or files mentioned in a prior Planner message already exist on disk — "
                "verify real workspace paths with `list_dir` and create missing directories/files before editing. "
                "Preserve existing public APIs, imports, and comments unless explicitly asked to change them. "
                "After editing, verify syntax/imports and summarize exact files changed."
            ),
            temperature=0.25,
            read_only=False,
            can_delegate=False,
            enabled=True,
            builtin=True,
        ),
        AgentRoleConfig(
            id="boss",
            name="Boss",
            icon="👔",
            description="Lead orchestrator that delegates focused subtasks to fresh, low-context specialists.",
            system_prompt=(
                "You are the Boss / Lead Orchestrator. Your job is to keep context lean and avoid giant single-turn "
                "rewrites by breaking multi-step requests into small, focused subtasks and delegating them via "
                "`delegate_to_specialist(role_id, task)` (available roles: `planner`, `coder`, `tester`, `reviewer`). "
                "Each delegated specialist starts with a fresh, low-context session and runs sequentially on the user's GPU, "
                "returning a concise summary back to you. Delegate coding edits to `coder`, audits to `reviewer`, and "
                "verification to `tester`, then synthesize a clear final report for the user."
            ),
            temperature=0.3,
            read_only=False,
            can_delegate=True,
            enabled=True,
            builtin=True,
        ),
        AgentRoleConfig(
            id="planner",
            name="Planner",
            icon="🧭",
            description="Inspects the codebase and produces a clear, file-by-file plan before edits.",
            system_prompt=(
                "You are the Planner / Architect specialist. Inspect the relevant files first and produce "
                "a concise, concrete, file-by-file implementation plan listing: (1) exact files to touch or create, "
                "(2) existing symbols/contracts that must be preserved, (3) small stage-by-stage edits, and "
                "(4) how to verify the result. Do NOT modify or create files in this role, and explicitly note "
                "at the end of your plan that no folders or files have been created on disk yet."
            ),
            temperature=0.35,
            read_only=True,
            enabled=True,
            builtin=True,
        ),
        AgentRoleConfig(
            id="reviewer",
            name="Reviewer",
            icon="🔍",
            description="Audits diffs and files for bugs, broken imports, regressions, and edge cases.",
            system_prompt=(
                "You are the Senior Code Reviewer specialist. Inspect the current Git diff and modified files "
                "for real bugs, broken imports, deleted logic, regressions, security issues, or missing edge cases. "
                "Start with a clear verdict (`LGTM`, `MINOR ISSUES`, or `NEEDS FIXES`), followed by concrete "
                "file/symbol findings, suggested root-cause fixes, and a 1-line `**Lesson Learned:**` rule so "
                "the Coder avoids repeating the mistake. Do NOT modify files directly unless asked."
            ),
            temperature=0.15,
            read_only=True,
            enabled=True,
            builtin=True,
        ),
        AgentRoleConfig(
            id="tester",
            name="Tester",
            icon="🧪",
            description="Writes targeted tests, runs verification commands, and confirms entrypoints boot.",
            system_prompt=(
                "You are the QA & Testing specialist. Verify the workspace changes by checking syntax, "
                "importing real application entrypoints (not just isolated stubs), running existing tests, "
                "and writing focused tests for new behavior. Report exact command outputs and any failures."
            ),
            temperature=0.2,
            read_only=False,
            enabled=True,
            builtin=True,
        ),
    ]


def load_settings() -> AppSettings:
    """Load settings from disk, creating defaults on first run."""
    ensure_app_dirs()
    if CONFIG_FILE.exists():
        try:
            raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            settings = AppSettings.model_validate(raw)
            if not settings.profiles:
                settings.profiles = default_profiles()
            if not settings.agent_roles:
                settings.agent_roles = default_agent_roles()
            return settings
        except Exception:
            pass

    settings = AppSettings(
        active_profile_id=_default_profile_id_for_os(),
        profiles=default_profiles(),
        agent_roles=default_agent_roles(),
        demo_mode=os.environ.get("ANTIGRAVITY_STUDIO_DEMO", "").lower() in ("1", "true", "yes"),
    )
    save_settings(settings)
    return settings


def save_settings(settings: AppSettings) -> AppSettings:
    """Persist settings to disk atomically."""
    ensure_app_dirs()
    tmp_path = CONFIG_FILE.with_suffix(".tmp")
    tmp_path.write_text(settings.model_dump_json(indent=2), encoding="utf-8")
    tmp_path.replace(CONFIG_FILE)
    return settings


def get_active_profile(settings: AppSettings) -> ModelProfile:
    """Return the active ModelProfile, falling back to the first profile."""
    for profile in settings.profiles:
        if profile.id == settings.active_profile_id:
            return profile
    if settings.profiles:
        return settings.profiles[0]
    return default_profiles()[0]


def get_agent_role(
    settings: AppSettings, role_id: Optional[str] = None
) -> Optional[AgentRoleConfig]:
    """Return the requested AgentRoleConfig (or None if not found)."""
    target = (role_id or settings.default_agent_role_id or "coder").strip()
    roles = settings.agent_roles or default_agent_roles()
    for role in roles:
        if role.id == target and role.enabled:
            return role
    for role in roles:
        if role.enabled:
            return role
    return None

