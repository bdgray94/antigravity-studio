"""Common library auto-installer for new projects & Ollama Modelfile builder."""

from __future__ import annotations

import asyncio
import os
import platform
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import httpx

from .config import CommonLibrariesConfig, ModelParameters
from .host_tools import spawn_terminal_process

# In-memory registry of active/recent library setup jobs per project_id
_setup_jobs: dict[str, dict[str, Any]] = {}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_setup_job(project_id: str) -> dict[str, Any]:
    """Return the latest setup job status for a project."""
    job = _setup_jobs.get(project_id)
    if not job:
        return {
            "project_id": project_id,
            "status": "idle",
            "steps": [],
            "logs": "",
            "started_at": None,
            "finished_at": None,
        }
    return dict(job)


async def _run_step_cmd(
    cmd: list[str],
    cwd: Path,
    env: Optional[dict[str, str]] = None,
    timeout: int = 300,
) -> tuple[int, str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(cwd),
        env=merged_env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return 124, f"Timed out after {timeout}s: {' '.join(cmd)}"
    return proc.returncode or 0, (stdout or b"").decode("utf-8", errors="replace")


async def _run_project_setup(
    project_id: str,
    workspace_path: str,
    config: CommonLibrariesConfig,
    host_env: dict[str, str],
) -> None:
    job = _setup_jobs[project_id]
    root = Path(workspace_path).expanduser().resolve()
    log_chunks: list[str] = []

    def append_log(line: str) -> None:
        log_chunks.append(line)
        joined = "\n".join(log_chunks)
        job["logs"] = joined[-24000:]

    def add_step(label: str, status: str = "running") -> dict[str, Any]:
        step = {"label": label, "status": status}
        job["steps"].append(step)
        return step

    try:
        root.mkdir(parents=True, exist_ok=True)
        py_pkgs = [p.strip() for p in config.python_packages if p.strip()]
        node_pkgs = [p.strip() for p in config.node_packages if p.strip()]
        custom_cmds = [c.strip() for c in config.custom_setup_commands if c.strip()]

        if not py_pkgs and not node_pkgs and not custom_cmds:
            append_log("No common libraries or setup commands configured.")
            job["status"] = "completed"
            job["finished_at"] = _now_iso()
            return

        # 1. Python virtual environment + pip install
        if py_pkgs:
            venv_dir = root / ".venv"
            pip_exe: Optional[str] = None
            if config.python_create_venv:
                if not venv_dir.exists():
                    step = add_step("Create Python .venv")
                    append_log(f"$ {sys.executable} -m venv .venv")
                    rc, out = await _run_step_cmd(
                        [sys.executable, "-m", "venv", str(venv_dir)],
                        cwd=root,
                        env=host_env,
                    )
                    if out.strip():
                        append_log(out.strip())
                    if rc != 0:
                        step["status"] = "error"
                        raise RuntimeError(f"Failed to create .venv (exit {rc})")
                    step["status"] = "done"

                candidate = (
                    venv_dir / "Scripts" / "pip.exe"
                    if platform.system() == "Windows"
                    else venv_dir / "bin" / "pip"
                )
                if candidate.exists():
                    pip_exe = str(candidate)

            step = add_step(f"pip install {', '.join(py_pkgs[:4])}{'…' if len(py_pkgs) > 4 else ''}")
            pip_cmd = (
                [pip_exe, "install", *py_pkgs]
                if pip_exe
                else [sys.executable, "-m", "pip", "install", *py_pkgs]
            )
            append_log(f"$ {' '.join(pip_cmd)}")
            rc, out = await _run_step_cmd(pip_cmd, cwd=root, env=host_env, timeout=300)
            if out.strip():
                append_log(out.strip())
            if rc != 0:
                step["status"] = "error"
                raise RuntimeError(f"pip install failed (exit {rc})")
            step["status"] = "done"

        # 2. Node.js package.json + npm install
        if node_pkgs:
            npm_bin = shutil.which("npm")
            if not npm_bin:
                step = add_step("npm install (skipped: npm not found)", "error")
                append_log("Warning: `npm` was not found on PATH; skipping Node packages.")
            else:
                if config.node_init_package_json and not (root / "package.json").exists():
                    step = add_step("npm init -y")
                    append_log("$ npm init -y")
                    rc, out = await _run_step_cmd(
                        [npm_bin, "init", "-y"], cwd=root, env=host_env, timeout=60
                    )
                    if out.strip():
                        append_log(out.strip())
                    step["status"] = "done" if rc == 0 else "error"

                step = add_step(f"npm install {', '.join(node_pkgs[:4])}{'…' if len(node_pkgs) > 4 else ''}")
                append_log(f"$ npm install {' '.join(node_pkgs)}")
                rc, out = await _run_step_cmd(
                    [npm_bin, "install", *node_pkgs],
                    cwd=root,
                    env=host_env,
                    timeout=300,
                )
                if out.strip():
                    append_log(out.strip())
                if rc != 0:
                    step["status"] = "error"
                    raise RuntimeError(f"npm install failed (exit {rc})")
                step["status"] = "done"

        # 3. Custom setup commands
        for cmd_str in custom_cmds:
            step = add_step(cmd_str[:60])
            append_log(f"$ {cmd_str}")
            proc = await spawn_terminal_process(cmd_str, root, host_env)
            assert proc.stdout is not None
            raw_out = await asyncio.wait_for(proc.stdout.read(), timeout=180)
            rc = await proc.wait()
            text = raw_out.decode("utf-8", errors="replace").strip()
            if text:
                append_log(text)
            if rc != 0:
                step["status"] = "error"
                raise RuntimeError(f"Setup command failed (exit {rc}): {cmd_str}")
            step["status"] = "done"

        job["status"] = "completed"
        job["finished_at"] = _now_iso()
    except Exception as exc:
        append_log(f"Error: {exc}")
        job["status"] = "error"
        job["error"] = str(exc)
        job["finished_at"] = _now_iso()


def start_project_setup(
    project_id: str,
    workspace_path: str,
    config: CommonLibrariesConfig,
    host_env: dict[str, str],
) -> dict[str, Any]:
    """Start an asynchronous common-libraries installation job for a project."""
    existing = _setup_jobs.get(project_id)
    if existing and existing.get("status") == "running":
        return dict(existing)

    job: dict[str, Any] = {
        "project_id": project_id,
        "status": "running",
        "steps": [],
        "logs": "Starting project library setup…",
        "started_at": _now_iso(),
        "finished_at": None,
        "error": "",
    }
    _setup_jobs[project_id] = job
    asyncio.create_task(_run_project_setup(project_id, workspace_path, config, host_env))
    return dict(job)


def build_ollama_modelfile(
    base_model: str,
    system_prompt: str = "",
    global_memory: str = "",
    params: Optional[ModelParameters] = None,
) -> str:
    """Generate a clean Ollama Modelfile from Studio's active model, prompts, and parameters."""
    base = (base_model or "gemma4:12b").strip()
    lines = [f"FROM {base}"]

    sys_parts = []
    if system_prompt.strip():
        sys_parts.append(system_prompt.strip())
    if global_memory.strip():
        sys_parts.append(f"## General Memories & Preferences\n{global_memory.strip()}")
    combined_sys = "\n\n".join(sys_parts).strip()

    if combined_sys:
        escaped = combined_sys.replace('"""', '\\"\\"\\"')
        lines.append("")
        lines.append(f'SYSTEM """\n{escaped}\n"""')

    if params is not None:
        param_lines: list[str] = []
        mapping = [
            ("temperature", params.temperature),
            ("top_p", params.top_p),
            ("top_k", params.top_k),
            ("repeat_penalty", params.repeat_penalty),
            ("min_p", params.min_p),
            ("num_predict", params.max_tokens),
            ("presence_penalty", params.presence_penalty),
            ("frequency_penalty", params.frequency_penalty),
            ("num_ctx", params.num_ctx),
            ("seed", params.seed),
        ]
        for key, val in mapping:
            if val is not None:
                param_lines.append(f"PARAMETER {key} {val}")
        if param_lines:
            lines.append("")
            lines.extend(param_lines)

    return "\n".join(lines) + "\n"


def _parse_modelfile_for_api(modelfile: str) -> tuple[str, str, dict[str, Any]]:
    """Parse FROM, SYSTEM, and PARAMETER directives from a Modelfile for Ollama v0.5+ /api/create."""
    base_model = ""
    system_text = ""
    parameters: dict[str, Any] = {}

    lines = modelfile.splitlines()
    i = 0
    while i < len(lines):
        raw = lines[i]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        upper = stripped.upper()
        if upper.startswith("FROM "):
            base_model = stripped[5:].strip()
        elif upper.startswith("SYSTEM "):
            rest = stripped[7:].strip()
            if rest.startswith('"""'):
                rest = rest[3:]
                if rest.endswith('"""') and len(rest) >= 3:
                    system_text = rest[:-3].strip()
                else:
                    buf = [rest] if rest else []
                    i += 1
                    while i < len(lines):
                        if '"""' in lines[i]:
                            before = lines[i].split('"""', 1)[0]
                            if before:
                                buf.append(before)
                            break
                        buf.append(lines[i])
                        i += 1
                    system_text = "\n".join(buf).strip()
            else:
                system_text = rest.strip('"').strip("'")
        elif upper.startswith("PARAMETER "):
            parts = stripped.split(None, 2)
            if len(parts) == 3:
                pkey = parts[1].strip()
                pval_raw = parts[2].strip()
                try:
                    if "." in pval_raw:
                        parameters[pkey] = float(pval_raw)
                    else:
                        parameters[pkey] = int(pval_raw)
                except ValueError:
                    parameters[pkey] = pval_raw
        i += 1

    return base_model, system_text, parameters


async def create_ollama_model(
    base_url: str,
    model_name: str,
    modelfile: str,
) -> dict[str, Any]:
    """Create/build a custom Ollama model via Ollama HTTP API (with CLI fallback)."""
    name = (model_name or "").strip()
    if not name:
        raise ValueError("Custom model name is required (e.g. gemma4-studio:custom).")

    clean = (base_url or "http://localhost:11434/v1").rstrip("/")
    origin = clean[:-3] if clean.endswith("/v1") else clean
    create_url = f"{origin}/api/create"

    base_model, system_text, parameters = _parse_modelfile_for_api(modelfile)
    if not base_model:
        raise ValueError("Modelfile must include a `FROM <model>` line.")

    # Modern Ollama (>=0.5.5) structured /api/create payload
    payload: dict[str, Any] = {
        "model": name,
        "from": base_model,
        "stream": False,
    }
    if system_text:
        payload["system"] = system_text
    if parameters:
        payload["parameters"] = parameters

    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(create_url, json=payload)
            if resp.status_code == 200:
                return {
                    "ok": True,
                    "model": name,
                    "method": "api",
                    "message": f"Built custom Ollama model `{name}` from `{base_model}`.",
                }
            api_err = resp.text[:400]
    except Exception as exc:
        api_err = str(exc)

    # Fallback: `ollama create <name> -f <temp_modelfile>` CLI if available on host
    ollama_bin = shutil.which("ollama")
    if ollama_bin:
        with tempfile.NamedTemporaryFile(
            "w", suffix=".Modelfile", delete=False, encoding="utf-8"
        ) as tf:
            tf.write(modelfile)
            tmp_path = tf.name
        try:
            rc, out = await _run_step_cmd(
                [ollama_bin, "create", name, "-f", tmp_path],
                cwd=Path.home(),
                timeout=120,
            )
            if rc == 0:
                return {
                    "ok": True,
                    "model": name,
                    "method": "cli",
                    "message": f"Built custom Ollama model `{name}` via Ollama CLI.",
                }
            raise RuntimeError(f"Ollama CLI failed (exit {rc}): {out[:400]}")
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    raise RuntimeError(f"Ollama /api/create failed: {api_err}")
