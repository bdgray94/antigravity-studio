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


def _git_status_label(code: str) -> tuple[str, str]:
    """Normalize git porcelain status code into (short_status, human_label)."""
    clean = (code or "").strip()
    if clean == "??":
        return "U", "Untracked"
    if "D" in clean:
        return "D", "Deleted"
    if "R" in clean:
        return "R", "Renamed"
    if "A" in clean:
        return "A", "Added"
    if "M" in clean:
        return "M", "Modified"
    return clean or "M", "Changed"


def _count_file_lines(path: Path, max_bytes: int = 262144) -> int:
    try:
        if not path.exists() or not path.is_file():
            return 0
        raw = path.read_bytes()[:max_bytes]
        if b"\x00" in raw[:4096]:
            return 0
        return len(raw.decode("utf-8", errors="replace").splitlines())
    except Exception:
        return 0


def get_review_changes(
    workspace_root: str,
    agent_touched: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return structured changed files with +/- stats and agent-touched annotations."""
    root = Path(workspace_root).expanduser().resolve()
    touched = agent_touched or {}
    is_git = (root / ".git").exists()

    files_map: dict[str, dict[str, Any]] = {}
    branch = ""

    if is_git:
        def run_git(*args: str) -> tuple[int, str]:
            proc = subprocess.run(
                ["git", *args],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=8,
            )
            return proc.returncode, proc.stdout

        _, branch_out = run_git("rev-parse", "--abbrev-ref", "HEAD")
        branch = branch_out.strip()

        # Check whether HEAD exists (repos with no commits yet cannot diff against HEAD)
        rc_head, _ = run_git("rev-parse", "--verify", "HEAD")
        has_head = rc_head == 0

        # Gather per-file addition/deletion counts via git diff --numstat
        numstat: dict[str, tuple[int, int]] = {}
        diff_args = (
            ["diff", "--numstat", "HEAD"] if has_head else ["diff", "--numstat"]
        )
        _, numstat_out = run_git(*diff_args)
        for line in numstat_out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3:
                adds = int(parts[0]) if parts[0].isdigit() else 0
                dels = int(parts[1]) if parts[1].isdigit() else 0
                fpath = parts[2].strip()
                numstat[fpath] = (adds, dels)

        if not has_head:
            _, cached_out = run_git("diff", "--cached", "--numstat")
            for line in cached_out.splitlines():
                parts = line.split("\t")
                if len(parts) >= 3:
                    adds = int(parts[0]) if parts[0].isdigit() else 0
                    dels = int(parts[1]) if parts[1].isdigit() else 0
                    fpath = parts[2].strip()
                    prev = numstat.get(fpath, (0, 0))
                    numstat[fpath] = (prev[0] + adds, prev[1] + dels)

        _, status_raw = run_git("status", "--porcelain", "-uall")
        for line in status_raw.splitlines():
            if len(line) < 4:
                continue
            xy = line[:2]
            raw_path = line[3:].strip()
            # Handle renames: "old -> new"
            if " -> " in raw_path:
                raw_path = raw_path.split(" -> ", 1)[1].strip()
            raw_path = raw_path.strip('"')
            short_status, label = _git_status_label(xy)
            staged = xy[0] not in (" ", "?")
            adds, dels = numstat.get(raw_path, (0, 0))
            if short_status == "U" and adds == 0:
                adds = _count_file_lines(root / raw_path)

            t_info = touched.get(raw_path)
            files_map[raw_path] = {
                "path": raw_path,
                "status": short_status,
                "status_label": label,
                "staged": staged,
                "additions": adds,
                "deletions": dels,
                "agent_touched": bool(t_info),
                "agent_action": t_info.get("action", "") if t_info else "",
                "agent_timestamp": t_info.get("timestamp", "") if t_info else "",
            }

    # Merge any agent-touched files not already listed by git (e.g. non-git workspace)
    for rel_path, t_info in touched.items():
        if rel_path in files_map:
            continue
        target = root / rel_path
        exists = target.exists() and target.is_file()
        files_map[rel_path] = {
            "path": rel_path,
            "status": "A" if t_info.get("action") in ("create_file", "write_to_file") else "M",
            "status_label": "Agent Edit" if exists else "Removed",
            "staged": False,
            "additions": _count_file_lines(target) if exists else 0,
            "deletions": 0,
            "agent_touched": True,
            "agent_action": t_info.get("action", ""),
            "agent_timestamp": t_info.get("timestamp", ""),
        }

    # Sort: agent-touched first, then path
    files_list = sorted(
        files_map.values(),
        key=lambda item: (not item["agent_touched"], item["path"].lower()),
    )
    total_add = sum(f["additions"] for f in files_list)
    total_del = sum(f["deletions"] for f in files_list)
    agent_count = sum(1 for f in files_list if f["agent_touched"])

    return {
        "is_git": is_git,
        "branch": branch,
        "files": files_list,
        "total_files": len(files_list),
        "agent_files": agent_count,
        "total_additions": total_add,
        "total_deletions": total_del,
    }


def get_file_review_diff(workspace_root: str, relative_path: str) -> dict[str, Any]:
    """Return a unified diff for a single workspace file (including untracked/new files)."""
    root = Path(workspace_root).expanduser().resolve()
    target = _resolve_within_workspace(workspace_root, relative_path)
    rel_posix = target.relative_to(root).as_posix()
    is_git = (root / ".git").exists()

    def _synthesize_new_file_diff(path: Path) -> str:
        if not path.exists() or not path.is_file():
            return ""
        raw = path.read_bytes()[:131072]
        if b"\x00" in raw[:4096]:
            return f"Binary file {rel_posix} ({path.stat().st_size:,} bytes)"
        lines = raw.decode("utf-8", errors="replace").splitlines()
        header = [
            f"--- /dev/null",
            f"+++ b/{rel_posix}",
            f"@@ -0,0 +1,{len(lines)} @@",
        ]
        body = [f"+{ln}" for ln in lines[:1200]]
        if len(lines) > 1200:
            body.append(f"+... [{len(lines) - 1200} more lines truncated]")
        return "\n".join(header + body)

    if not is_git:
        return {
            "path": rel_posix,
            "is_git": False,
            "diff": _synthesize_new_file_diff(target),
        }

    def run_git(*args: str) -> tuple[int, str]:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=8,
        )
        return proc.returncode, proc.stdout

    rc_head, _ = run_git("rev-parse", "--verify", "HEAD")
    has_head = rc_head == 0

    diff_text = ""
    if has_head:
        _, diff_text = run_git("diff", "HEAD", "--", rel_posix)
    if not diff_text:
        _, diff_text = run_git("diff", "--", rel_posix)
    if not diff_text:
        _, diff_text = run_git("diff", "--cached", "--", rel_posix)
    if not diff_text and target.exists() and target.is_file():
        # Untracked file or newly created file
        diff_text = _synthesize_new_file_diff(target)

    if len(diff_text) > 80000:
        diff_text = diff_text[:80000] + "\n... [diff truncated at 80,000 chars]"

    return {
        "path": rel_posix,
        "is_git": True,
        "diff": diff_text,
    }


def revert_workspace_file(workspace_root: str, relative_path: str) -> dict[str, Any]:
    """Revert a tracked Git file to HEAD, or remove an untracked file inside the workspace."""
    root = Path(workspace_root).expanduser().resolve()
    target = _resolve_within_workspace(workspace_root, relative_path)
    rel_posix = target.relative_to(root).as_posix()

    if not (root / ".git").exists():
        raise ValueError("Revert requires a Git repository.")

    status_proc = subprocess.run(
        ["git", "status", "--porcelain", "--", rel_posix],
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=5,
    )
    status_line = (status_proc.stdout or "").strip()
    if status_line.startswith("??"):
        if target.exists() and target.is_file():
            target.unlink()
        return {"path": rel_posix, "action": "deleted_untracked"}

    # Unstage if staged, then restore from HEAD
    subprocess.run(
        ["git", "reset", "HEAD", "--", rel_posix],
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=5,
    )
    proc = subprocess.run(
        ["git", "checkout", "HEAD", "--", rel_posix],
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=8,
    )
    if proc.returncode != 0:
        # Fallback for newly staged file with no HEAD commit
        if target.exists() and target.is_file():
            raise ValueError(proc.stderr.strip() or f"Could not revert {rel_posix}")
    return {"path": rel_posix, "action": "reverted"}

