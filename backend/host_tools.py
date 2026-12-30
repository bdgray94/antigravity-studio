"""Host environment management, Ollama restart helpers, Git version, and streaming terminal."""

from __future__ import annotations

import asyncio
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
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


def _parse_ollama_host_port(merged_env: dict[str, str]) -> tuple[str, int]:
    """Extract host and port for local Ollama readiness checks."""
    raw = (merged_env.get("OLLAMA_HOST") or "127.0.0.1:11434").strip()
    raw = re.sub(r"^https?://", "", raw).split("/", 1)[0]
    if ":" in raw:
        host_part, port_part = raw.rsplit(":", 1)
        try:
            port = int(port_part)
        except ValueError:
            port = 11434
    else:
        host_part, port = raw, 11434
    if host_part in ("", "0.0.0.0", "::", "[::]"):
        host_part = "127.0.0.1"
    return host_part, port


def _is_tcp_port_open(host: str, port: int, timeout: float = 0.25) -> bool:
    import socket

    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


async def restart_ollama(saved_env: dict[str, str]) -> dict[str, Any]:
    """Stop and relaunch Ollama on the host with the updated environment variables."""
    import time

    sys_name = platform.system()
    merged_env = os.environ.copy()
    # Explicitly clear any OLLAMA_* key not present in saved_env so stale values
    # from the parent process do not leak back into the restarted daemon.
    for key in OLLAMA_ENV_KEYS:
        val = (saved_env.get(key) or "").strip()
        if val:
            merged_env[key] = val
        else:
            merged_env.pop(key, None)
    for key, val in saved_env.items():
        if key not in OLLAMA_ENV_KEYS and val:
            merged_env[key] = val

    check_host, check_port = _parse_ollama_host_port(merged_env)

    def _wait_port_state(want_open: bool, max_wait: float) -> bool:
        deadline = time.monotonic() + max_wait
        while time.monotonic() < deadline:
            if _is_tcp_port_open(check_host, check_port) == want_open:
                return True
            time.sleep(0.25)
        return _is_tcp_port_open(check_host, check_port) == want_open

    def _do_restart() -> dict[str, Any]:
        if sys_name == "Windows":
            # Stop the tray app, CLI daemon, and any runner processes
            for img in ("ollama app.exe", "ollama.exe", "ollama_llama_server.exe"):
                subprocess.run(
                    ["taskkill", "/F", "/IM", img],
                    capture_output=True,
                    timeout=5,
                )
            _wait_port_state(want_open=False, max_wait=5.0)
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
                ready = _wait_port_state(want_open=True, max_wait=8.0)
                return {
                    "ok": ready,
                    "verified": ready,
                    "message": (
                        "Restarted Ollama desktop app and verified it is listening with updated environment."
                        if ready
                        else "Relaunched Ollama desktop app, but port 11434 did not respond within 8s — check Ollama tray icon."
                    ),
                }
            ollama_bin = shutil.which("ollama")
            if ollama_bin:
                subprocess.Popen(
                    [ollama_bin, "serve"],
                    env=merged_env,
                    creationflags=creationflags,
                    close_fds=True,
                )
                ready = _wait_port_state(want_open=True, max_wait=8.0)
                return {
                    "ok": ready,
                    "verified": ready,
                    "message": (
                        "Restarted `ollama serve` and verified it is listening with updated environment."
                        if ready
                        else "Relaunched `ollama serve`, but port 11434 did not respond within 8s."
                    ),
                }
            return {"ok": False, "verified": False, "message": "Ollama executable not found on PATH or LocalAppData."}

        elif sys_name == "Darwin":
            subprocess.run(["osascript", "-e", 'quit app "Ollama"'], capture_output=True, timeout=5)
            subprocess.run(["pkill", "-x", "ollama"], capture_output=True, timeout=5)
            _wait_port_state(want_open=False, max_wait=5.0)
            if Path("/Applications/Ollama.app").exists():
                subprocess.Popen(["open", "-a", "Ollama"], env=merged_env)
                ready = _wait_port_state(want_open=True, max_wait=8.0)
                return {
                    "ok": ready,
                    "verified": ready,
                    "message": (
                        "Restarted Ollama.app and verified it is listening with updated launchctl environment."
                        if ready
                        else "Relaunched Ollama.app, but port 11434 did not respond within 8s."
                    ),
                }
            ollama_bin = shutil.which("ollama")
            if ollama_bin:
                subprocess.Popen(
                    [ollama_bin, "serve"],
                    env=merged_env,
                    start_new_session=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                ready = _wait_port_state(want_open=True, max_wait=8.0)
                return {
                    "ok": ready,
                    "verified": ready,
                    "message": (
                        "Restarted `ollama serve` and verified it is listening with updated environment."
                        if ready
                        else "Relaunched `ollama serve`, but port 11434 did not respond within 8s."
                    ),
                }
            return {"ok": False, "verified": False, "message": "Ollama.app and `ollama` CLI were not found."}

        else:
            subprocess.run(["pkill", "-x", "ollama"], capture_output=True, timeout=5)
            _wait_port_state(want_open=False, max_wait=5.0)
            ollama_bin = shutil.which("ollama")
            if ollama_bin:
                subprocess.Popen(
                    [ollama_bin, "serve"],
                    env=merged_env,
                    start_new_session=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                ready = _wait_port_state(want_open=True, max_wait=8.0)
                return {
                    "ok": ready,
                    "verified": ready,
                    "message": (
                        "Restarted `ollama serve` and verified it is listening with updated environment."
                        if ready
                        else "Relaunched `ollama serve`, but port 11434 did not respond within 8s."
                    ),
                }
            return {"ok": False, "verified": False, "message": "`ollama` binary not found on PATH."}

    return await asyncio.to_thread(_do_restart)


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


# ---------- Host PATH Management & `agy` CLI Detection ----------


def _path_key(entry: str) -> str:
    """Canonical comparison key for PATH deduplication."""
    cleaned = entry.strip().strip('"').rstrip("\\/")
    return cleaned.lower() if platform.system() == "Windows" else cleaned


def normalize_path_dir(raw_path: str) -> str:
    """Expand env vars / ~ and strip executable filename if a full binary path was pasted."""
    cleaned = (raw_path or "").strip().strip('"').strip("'")
    if not cleaned:
        raise ValueError("Directory path cannot be empty.")
    expanded = os.path.expandvars(os.path.expanduser(cleaned))
    p = Path(expanded)
    if p.exists() and p.is_file():
        p = p.parent
    elif not p.exists() and p.suffix.lower() in (".exe", ".cmd", ".bat", ".ps1", ".sh"):
        p = p.parent
    return str(p)


def apply_extra_path_entries(entries: list[str]) -> None:
    """Prepend user-configured PATH directories into this process's PATH (idempotent)."""
    if not entries:
        return
    sep = os.pathsep
    current_raw = os.environ.get("PATH", "")
    current_parts = [p for p in current_raw.split(sep) if p.strip()]
    seen = {_path_key(p) for p in current_parts}
    to_prepend: list[str] = []
    for entry in entries:
        clean = (entry or "").strip()
        if not clean:
            continue
        k = _path_key(clean)
        if k not in seen:
            seen.add(k)
            to_prepend.append(clean)
    if to_prepend:
        os.environ["PATH"] = sep.join(to_prepend + current_parts)


def get_user_path_entries() -> list[str]:
    """Return user-level PATH entries (HKCU\\Environment\\Path on Windows, or process PATH)."""
    sep = os.pathsep
    if platform.system() == "Windows":
        try:
            import winreg  # type: ignore[import-not-found]

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as key:
                val, _ = winreg.QueryValueEx(key, "Path")
                if isinstance(val, str):
                    return [p.strip() for p in val.split(";") if p.strip()]
        except FileNotFoundError:
            return []
        except Exception:
            pass
    raw = os.environ.get("PATH", "")
    return [p.strip() for p in raw.split(sep) if p.strip()]


def _persist_os_path_entry(directory: str, remove: bool = False) -> Optional[str]:
    """Add or remove a single directory from the OS user PATH without clobbering existing entries."""
    sys_name = platform.system()
    target_key = _path_key(directory)

    if sys_name == "Windows":
        try:
            import winreg  # type: ignore[import-not-found]

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Environment",
                0,
                winreg.KEY_READ | winreg.KEY_SET_VALUE,
            ) as reg_key:
                try:
                    existing_val, reg_type = winreg.QueryValueEx(reg_key, "Path")
                    existing_str = existing_val if isinstance(existing_val, str) else ""
                except FileNotFoundError:
                    existing_str = ""
                    reg_type = winreg.REG_EXPAND_SZ

                parts = [p.strip() for p in existing_str.split(";") if p.strip()]
                if remove:
                    new_parts = [p for p in parts if _path_key(p) != target_key]
                else:
                    if any(_path_key(p) == target_key for p in parts):
                        new_parts = parts
                    else:
                        new_parts = parts + [directory]

                new_val = ";".join(new_parts)
                write_type = (
                    winreg.REG_EXPAND_SZ
                    if reg_type not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ)
                    else reg_type
                )
                winreg.SetValueEx(reg_key, "Path", 0, write_type, new_val)
            _broadcast_windows_env_change()
            return None
        except Exception as exc:
            return f"Windows Registry Path update failed: {exc}"

    # macOS / Linux: manage an idempotent export line in ~/.zshrc and/or ~/.bashrc
    marker = "# antigravity-studio-path"
    export_line = f'export PATH="{directory}:$PATH" {marker}'
    rc_files: list[Path] = []
    if sys_name == "Darwin":
        rc_files.append(Path.home() / ".zshrc")
    else:
        rc_files.append(Path.home() / ".bashrc")
        if (Path.home() / ".zshrc").exists():
            rc_files.append(Path.home() / ".zshrc")

    warnings: list[str] = []
    for rc in rc_files:
        try:
            existing_lines = (
                rc.read_text(encoding="utf-8", errors="replace").splitlines()
                if rc.exists()
                else []
            )
            if remove:
                filtered = [
                    ln
                    for ln in existing_lines
                    if not (marker in ln and directory in ln)
                ]
                if filtered != existing_lines:
                    rc.write_text("\n".join(filtered) + ("\n" if filtered else ""), encoding="utf-8")
            else:
                if not any(directory in ln and "PATH" in ln for ln in existing_lines):
                    new_lines = existing_lines + ["", export_line] if existing_lines else [export_line]
                    rc.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
        except Exception as exc:
            warnings.append(f"{rc.name}: {exc}")

    if sys_name == "Darwin":
        try:
            subprocess.run(
                ["launchctl", "setenv", "PATH", os.environ.get("PATH", "")],
                capture_output=True,
                timeout=4,
            )
        except Exception:
            pass

    return "; ".join(warnings) if warnings else None


def add_to_host_path(
    raw_path: str,
    existing_extra: list[str],
    persist_os: bool = True,
) -> tuple[str, list[str], list[str]]:
    """Add a directory to process PATH, saved extra_path_entries, and OS user PATH."""
    norm_dir = normalize_path_dir(raw_path)
    target_key = _path_key(norm_dir)
    new_extra = list(existing_extra or [])
    if not any(_path_key(e) == target_key for e in new_extra):
        new_extra.append(norm_dir)

    apply_extra_path_entries([norm_dir])

    warnings: list[str] = []
    if not Path(norm_dir).exists():
        warnings.append(f"Added to PATH, though folder does not exist yet: {norm_dir}")
    if persist_os:
        warn = _persist_os_path_entry(norm_dir, remove=False)
        if warn:
            warnings.append(warn)
    return norm_dir, new_extra, warnings


def remove_from_host_path(
    raw_path: str,
    existing_extra: list[str],
    persist_os: bool = True,
) -> tuple[list[str], list[str]]:
    """Remove a directory from saved extra_path_entries, process PATH, and OS user PATH."""
    target_key = _path_key(raw_path)
    new_extra = [e for e in (existing_extra or []) if _path_key(e) != target_key]

    sep = os.pathsep
    parts = [p for p in os.environ.get("PATH", "").split(sep) if p.strip()]
    os.environ["PATH"] = sep.join(p for p in parts if _path_key(p) != target_key)

    warnings: list[str] = []
    if persist_os:
        warn = _persist_os_path_entry(raw_path.strip(), remove=True)
        if warn:
            warnings.append(warn)
    return new_extra, warnings


def _candidate_agy_dirs() -> list[Path]:
    """Return common installation directories where `agy` CLI may reside."""
    home = Path.home()
    dirs: list[Path] = [
        home / ".antigravity" / "bin",
        home / ".local" / "bin",
        Path(sys.executable).resolve().parent,
        Path(sys.executable).resolve().parent / "Scripts",
    ]
    if platform.system() == "Windows":
        local_app = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
        roaming_app = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
        prog_files = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
        dirs.extend(
            [
                local_app / "Programs" / "Antigravity" / "bin",
                local_app / "Programs" / "Antigravity" / "resources" / "app" / "bin",
                local_app / "Antigravity" / "bin",
                local_app / "Microsoft" / "WinGet" / "Links",
                roaming_app / "npm",
                prog_files / "Antigravity" / "bin",
                home / ".cargo" / "bin",
                home / "go" / "bin",
            ]
        )
        # Also check per-user Python Scripts directories on Windows
        py_roaming = roaming_app / "Python"
        if py_roaming.exists():
            for child in py_roaming.glob("Python*/Scripts"):
                dirs.append(child)
    else:
        dirs.extend(
            [
                Path("/Applications/Antigravity.app/Contents/Resources/app/bin"),
                Path("/usr/local/bin"),
                Path("/opt/homebrew/bin"),
                home / ".npm-global" / "bin",
                home / ".cargo" / "bin",
            ]
        )
    return dirs


def detect_agy_cli(deep_scan: bool = False) -> dict[str, Any]:
    """Check whether `agy` is on PATH and locate candidate install directories on the host."""
    is_win = platform.system() == "Windows"
    exe_names = ("agy.exe", "agy.cmd", "agy.bat", "agy") if is_win else ("agy",)

    resolved = shutil.which("agy") or ""
    if not resolved and is_win:
        for nm in ("agy.exe", "agy.cmd", "agy.bat"):
            found = shutil.which(nm)
            if found:
                resolved = found
                break

    candidates: list[dict[str, str]] = []
    seen_dirs: set[str] = set()

    def _record(exe_path: Path) -> None:
        parent = str(exe_path.parent)
        k = _path_key(parent)
        if k not in seen_dirs:
            seen_dirs.add(k)
            candidates.append({"exe": str(exe_path), "dir": parent})

    for d in _candidate_agy_dirs():
        if not d.exists() or not d.is_dir():
            continue
        for nm in exe_names:
            cand = d / nm
            if cand.exists() and cand.is_file():
                _record(cand)
                break

    if deep_scan and not candidates:
        home = Path.home()
        scan_roots: list[Path] = []
        if is_win:
            local_app = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
            roaming_app = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
            scan_roots = [
                local_app / "Programs",
                local_app / "Antigravity",
                roaming_app,
                home / ".antigravity",
            ]
        else:
            scan_roots = [
                home / ".antigravity",
                home / ".local",
                Path("/Applications"),
            ]

        target_names = set(exe_names)
        for root in scan_roots:
            if not root.exists() or not root.is_dir():
                continue
            root_depth = len(root.parts)
            for dirpath, dirnames, filenames in os.walk(root):
                cur_depth = len(Path(dirpath).parts) - root_depth
                if cur_depth >= 4:
                    dirnames[:] = []
                # Skip noisy caches/node_modules
                dirnames[:] = [
                    dn
                    for dn in dirnames
                    if dn.lower() not in ("node_modules", ".git", "cache", "caches", "temp", "tmp")
                ]
                for fn in filenames:
                    if fn.lower() in target_names:
                        _record(Path(dirpath) / fn)
                        if len(candidates) >= 8:
                            break
                if len(candidates) >= 8:
                    break

    return {
        "on_path": bool(resolved),
        "resolved_path": resolved,
        "candidates": candidates,
        "platform": platform.system(),
    }


async def test_agy_cli() -> dict[str, Any]:
    """Run `agy --version` on the host to verify PATH resolution works remotely."""
    exe = shutil.which("agy") or (
        shutil.which("agy.cmd") or shutil.which("agy.exe") if platform.system() == "Windows" else None
    )
    if not exe:
        return {
            "ok": False,
            "executable": "",
            "exit_code": 127,
            "output": "`agy` is not currently on PATH. Use Scan or Add Folder to PATH above first.",
        }
    try:
        proc = await asyncio.create_subprocess_exec(
            exe,
            "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=os.environ.copy(),
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
        out = (stdout or b"").decode("utf-8", errors="replace").strip()
        return {
            "ok": (proc.returncode or 0) == 0,
            "executable": exe,
            "exit_code": proc.returncode or 0,
            "output": out or "(no output)",
        }
    except Exception as exc:
        return {
            "ok": False,
            "executable": exe,
            "exit_code": 1,
            "output": str(exc),
        }

