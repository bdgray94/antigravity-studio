"""Safe workspace file explorer, editor, and Git status/diff helpers."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

IGNORED_DIRS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    ".next",
    ".DS_Store",
}

MAX_FILE_BYTES = 512 * 1024  # 512 KB cap for inline editor


def _resolve_within_workspace(workspace_root: str, relative_path: str) -> Path:
    root = Path(workspace_root).expanduser().resolve()
    target = (root / relative_path).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise PermissionError("Path escapes active project workspace.") from exc
    return target


def list_workspace_tree(
    workspace_root: str, relative_dir: str = "", max_depth: int = 3
) -> list[dict[str, Any]]:
    """Return a clean nested file tree inside the project workspace."""
    root = Path(workspace_root).expanduser().resolve()
    base = _resolve_within_workspace(workspace_root, relative_dir)
    if not base.exists() or not base.is_dir():
        return []

    def walk(directory: Path, depth: int) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        try:
            children = sorted(
                directory.iterdir(),
                key=lambda p: (not p.is_dir(), p.name.lower()),
            )
        except PermissionError:
            return entries

        for child in children:
            if child.name in IGNORED_DIRS:
                continue
            rel = child.relative_to(root).as_posix()
            if child.is_dir():
                node: dict[str, Any] = {
                    "name": child.name,
                    "path": rel,
                    "type": "dir",
                    "children": walk(child, depth + 1) if depth < max_depth else [],
                }
                entries.append(node)
            else:
                try:
                    size = child.stat().st_size
                except OSError:
                    size = 0
                entries.append(
                    {
                        "name": child.name,
                        "path": rel,
                        "type": "file",
                        "size": size,
                        "ext": child.suffix.lower().lstrip("."),
                    }
                )
        return entries

    return walk(base, 0)


def read_workspace_file(workspace_root: str, relative_path: str) -> dict[str, Any]:
    target = _resolve_within_workspace(workspace_root, relative_path)
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"File not found: {relative_path}")
    size = target.stat().st_size
    if size > MAX_FILE_BYTES:
        raise ValueError(f"File is too large to open inline ({size:,} bytes).")
    try:
        content = target.read_text(encoding="utf-8")
        is_binary = False
    except UnicodeDecodeError:
        content = ""
        is_binary = True
    return {
        "path": relative_path,
        "name": target.name,
        "size": size,
        "ext": target.suffix.lower().lstrip("."),
        "is_binary": is_binary,
        "content": content,
    }


def write_workspace_file(
    workspace_root: str, relative_path: str, content: str
) -> dict[str, Any]:
    target = _resolve_within_workspace(workspace_root, relative_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return {
        "path": relative_path,
        "name": target.name,
        "size": target.stat().st_size,
    }


def get_git_overview(workspace_root: str) -> dict[str, Any]:
    """Return git branch, status, and diff if workspace is a git repo."""
    root = Path(workspace_root).expanduser().resolve()
    if not (root / ".git").exists():
        return {"is_git": False, "branch": "", "changes": [], "diff": ""}

    def run_git(*args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=5,
        )
        return proc.stdout if proc.returncode == 0 else ""

    branch = run_git("rev-parse", "--abbrev-ref", "HEAD").strip()
    status_raw = run_git("status", "--porcelain")
    changes = []
    for line in status_raw.splitlines():
        if len(line) >= 4:
            changes.append({"code": line[:2].strip() or "?", "path": line[3:].strip()})
    diff = run_git("diff")[:40000]
    return {
        "is_git": True,
        "branch": branch,
        "changes": changes,
        "diff": diff,
    }
