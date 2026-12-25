"""Host environment management, Ollama restart helpers, Git version, and streaming terminal."""

from __future__ import annotations

import asyncio
import os
import platform
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent

OLLAMA_ENV_KEYS: tuple[str, ...] = (
    "OLLAMA_CONTEXT_LENGTH",
    "OLLAMA_FLASH_ATTENTION",
    "OLLAMA_KV_CACHE_TYPE",
    "OLLAMA_KEEP_ALIVE",
    "OLLAMA_NUM_PARALLEL",
    "OLLAMA_MAX_LOADED_MODELS",
    "OLLAMA_HOST",
)

_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def read_git_version(repo_root: Path = REPO_ROOT) -> dict[str, Any]:
    """Return current Git branch, short commit hash, and dirty status for the Studio repo."""
    info: dict[str, Any] = {
        "is_git": False,
        "branch": "",
        "commit": "",
        "subject": "",
        "dirty": False,
    }
    if not (repo_root / ".git").exists():
        return info

    def _run(*args: str) -> str:
        res = subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=3,
        )
        return res.stdout.strip() if res.returncode == 0 else ""

    try:
        commit = _run("rev-parse", "--short", "HEAD")
        if not commit:
            return info
        info["is_git"] = True
        info["commit"] = commit
        info["branch"] = _run("rev-parse", "--abbrev-ref", "HEAD")
        info["subject"] = _run("log", "-1", "--pretty=%s")
        info["dirty"] = bool(_run("status", "--porcelain"))
    except Exception:
        pass
    return info


def _read_windows_user_env() -> dict[str, str]:
    """Read HKCU\\Environment on Windows so UI reflects persisted setx values."""
    if platform.system() != "Windows":
        return {}
    result: dict[str, str] = {}
    try:
        import winreg  # type: ignore[import-not-found]

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as key:
            count = winreg.QueryInfoKey(key)[1]
            for i in range(count):
                name, val, _ = winreg.EnumValue(key, i)
                if isinstance(val, str):
                    result[name] = val
    except Exception:
        pass
    return result


def get_host_env_snapshot(saved_env: dict[str, str]) -> dict[str, Any]:
    """Return current values for Ollama tuning vars and user-saved custom env vars."""
    win_user_env = _read_windows_user_env()
    ollama_vars: dict[str, str] = {}
    for key in OLLAMA_ENV_KEYS:
        if key in saved_env:
            ollama_vars[key] = saved_env[key]
        elif key in os.environ:
            ollama_vars[key] = os.environ[key]
        elif key in win_user_env:
            ollama_vars[key] = win_user_env[key]
        else:
            ollama_vars[key] = ""

    custom_vars: dict[str, str] = {}
    for key, val in saved_env.items():
        if key not in OLLAMA_ENV_KEYS:
            custom_vars[key] = val

    return {
        "platform": platform.system(),
        "ollama": ollama_vars,
        "custom": custom_vars,
        "ollama_installed": bool(shutil.which("ollama")),
    }


def apply_saved_env_to_process(saved_env: dict[str, str]) -> None:
    """Apply saved host_env variables to the current Python process environment."""
    for key, val in (saved_env or {}).items():
        if not _ENV_KEY_RE.match(key):
            continue
        if val == "":
            os.environ.pop(key, None)
        else:
            os.environ[key] = str(val)


def _persist_os_env_var(key: str, value: Optional[str]) -> Optional[str]:
    """Persist or unset a user-level OS environment variable. Returns warning text if any."""
    sys_name = platform.system()
    if sys_name == "Windows":
        try:
            import winreg  # type: ignore[import-not-found]

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Environment",
                0,
                winreg.KEY_SET_VALUE,
            ) as reg_key:
                if value is None or value == "":
                    try:
                        winreg.DeleteValue(reg_key, key)
                    except FileNotFoundError:
                        pass
                else:
                    winreg.SetValueEx(reg_key, key, 0, winreg.REG_SZ, value)
            return None
        except Exception:
            # Fallback to setx
            try:
                if value is None or value == "":
                    subprocess.run(
                        ["reg", "delete", r"HKCU\Environment", "/F", "/V", key],
                        capture_output=True,
                        timeout=5,
                    )
                else:
                    subprocess.run(
                        ["setx", key, value],
                        capture_output=True,
                        timeout=5,
                    )
                return None
            except Exception as exc:
                return f"{key}: {exc}"
    elif sys_name == "Darwin":
        try:
            if value is None or value == "":
                subprocess.run(["launchctl", "unsetenv", key], capture_output=True, timeout=5)
            else:
                subprocess.run(["launchctl", "setenv", key, value], capture_output=True, timeout=5)
            return None
        except Exception as exc:
            return f"{key}: {exc}"
    else:
        # Linux: update systemd user manager if available (best-effort)
        if shutil.which("systemctl"):
            try:
                if value is None or value == "":
                    subprocess.run(
                        ["systemctl", "--user", "unset-environment", key],
                        capture_output=True,
                        timeout=3,
                    )
                else:
                    subprocess.run(
                        ["systemctl", "--user", "set-environment", f"{key}={value}"],
                        capture_output=True,
                        timeout=3,
                    )
            except Exception:
                pass
        return None


def _broadcast_windows_env_change() -> None:
    """Notify Windows Explorer / shells that HKCU\\Environment changed."""
    if platform.system() != "Windows":
        return
    try:
        import ctypes

        HWND_BROADCAST = 0xFFFF
        WM_SETTINGCHANGE = 0x001A
        SMTO_ABORTIFHUNG = 0x0002
        ctypes.windll.user32.SendMessageTimeoutW(  # type: ignore[attr-defined]
            HWND_BROADCAST,
            WM_SETTINGCHANGE,
            0,
            "Environment",
            SMTO_ABORTIFHUNG,
            2000,
            None,
        )
    except Exception:
        pass


def update_host_env(
    updates: dict[str, Optional[str]],
    existing_saved: dict[str, str],
    persist_os: bool = True,
) -> tuple[dict[str, str], list[str]]:
    """Apply environment updates to process + saved dict + optional OS user env."""
    new_saved = dict(existing_saved)
    warnings: list[str] = []

    for raw_key, raw_val in updates.items():
        key = raw_key.strip()
        if not key or not _ENV_KEY_RE.match(key):
            warnings.append(f"Skipped invalid variable name: {raw_key!r}")
            continue
        val = "" if raw_val is None else str(raw_val).strip()
        if val == "":
            new_saved.pop(key, None)
            os.environ.pop(key, None)
            if persist_os:
                warn = _persist_os_env_var(key, None)
                if warn:
                    warnings.append(warn)
        else:
            new_saved[key] = val
            os.environ[key] = val
            if persist_os:
                warn = _persist_os_env_var(key, val)
                if warn:
                    warnings.append(warn)

    if persist_os:
        _broadcast_windows_env_change()

    return new_saved, warnings


async def restart_ollama(saved_env: dict[str, str]) -> dict[str, Any]:
    """Stop and relaunch Ollama on the host with the updated environment variables."""
    sys_name = platform.system()
    merged_env = os.environ.copy()
    for key, val in saved_env.items():
        if val:
            merged_env[key] = val

    def _do_restart() -> dict[str, Any]:
        if sys_name == "Windows":
            # Stop both the tray app and CLI daemon
            for img in ("ollama.exe", "ollama app.exe"):
                subprocess.run(
                    ["taskkill", "/F", "/IM", img],
                    capture_output=True,
                    timeout=5,
                )
            # Relaunch Ollama app if installed, else `ollama serve`
            local_app = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama app.exe"
            creationflags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
            if local_app.exists():
                subprocess.Popen(
                    [str(local_app)],
                    env=merged_env,
                    creationflags=creationflags,
                    close_fds=True,
                )
                return {"ok": True, "message": "Restarted Ollama desktop app with updated environment."}
            ollama_bin = shutil.which("ollama")
            if ollama_bin:
                subprocess.Popen(
                    [ollama_bin, "serve"],
                    env=merged_env,
                    creationflags=creationflags,
                    close_fds=True,
                )
                return {"ok": True, "message": "Restarted `ollama serve` with updated environment."}
            return {"ok": False, "message": "Ollama executable not found on PATH or LocalAppData."}

        elif sys_name == "Darwin":
            subprocess.run(["osascript", "-e", 'quit app "Ollama"'], capture_output=True, timeout=5)
            subprocess.run(["pkill", "-x", "ollama"], capture_output=True, timeout=5)
            if Path("/Applications/Ollama.app").exists():
                subprocess.Popen(["open", "-a", "Ollama"], env=merged_env)
                return {"ok": True, "message": "Restarted Ollama.app with updated launchctl environment."}
            ollama_bin = shutil.which("ollama")
            if ollama_bin:
                subprocess.Popen(
                    [ollama_bin, "serve"],
                    env=merged_env,
                    start_new_session=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return {"ok": True, "message": "Restarted `ollama serve` with updated environment."}
            return {"ok": False, "message": "Ollama.app and `ollama` CLI were not found."}

        else:
            subprocess.run(["pkill", "-x", "ollama"], capture_output=True, timeout=5)
            ollama_bin = shutil.which("ollama")
            if ollama_bin:
                subprocess.Popen(
                    [ollama_bin, "serve"],
                    env=merged_env,
                    start_new_session=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return {"ok": True, "message": "Restarted `ollama serve` with updated environment."}
            return {"ok": False, "message": "`ollama` binary not found on PATH."}

    result = await asyncio.to_thread(_do_restart)
    # Give Ollama a brief moment to bind its port
    if result.get("ok"):
        await asyncio.sleep(1.5)
    return result


def resolve_cd_command(command: str, current_cwd: Path) -> Optional[Path]:
    """If `command` is a standalone `cd <path>`, return the resolved new Path, else None."""
    stripped = command.strip()
    if stripped == "cd":
        return Path.home()
    if not (stripped.startswith("cd ") or stripped.startswith("cd\t")):
        return None
    # Do not intercept chained commands like `cd foo && ls`
    if any(op in stripped for op in ("&&", "||", ";", "|", "\n")):
        return None
    target_raw = stripped[2:].strip()
    if (target_raw.startswith('"') and target_raw.endswith('"')) or (
        target_raw.startswith("'") and target_raw.endswith("'")
    ):
        target_raw = target_raw[1:-1]
    if not target_raw or target_raw == "~":
        return Path.home()
    expanded = Path(target_raw).expanduser()
    candidate = expanded if expanded.is_absolute() else (current_cwd / expanded)
    return candidate.resolve()


async def spawn_terminal_process(
    command: str,
    cwd: Path,
    saved_env: dict[str, str],
) -> asyncio.subprocess.Process:
    """Spawn a streaming subprocess in the host's native shell."""
    env = os.environ.copy()
    for key, val in saved_env.items():
        if val:
            env[key] = val

    if platform.system() == "Windows":
        shell_exe = shutil.which("pwsh") or shutil.which("powershell") or "cmd.exe"
        if shell_exe.lower().endswith("cmd.exe"):
            cmd_args = [shell_exe, "/C", command]
        else:
            cmd_args = [shell_exe, "-NoProfile", "-Command", command]
        return await asyncio.create_subprocess_exec(
            *cmd_args,
            cwd=str(cwd),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    else:
        shell_exe = os.environ.get("SHELL") or shutil.which("zsh") or shutil.which("bash") or "/bin/sh"
        return await asyncio.create_subprocess_exec(
            shell_exe,
            "-c",
            command,
            cwd=str(cwd),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
