"""Cross-project memory, global memory, and read-only workspace reference tools for Studio agents."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Callable, Optional

from .config import DB_FILE, load_settings, save_settings
from .workspace_fs import IGNORED_DIRS, _resolve_within_workspace


def build_cross_project_context(
    active_project_id: str,
    projects: list[dict[str, Any]],
    max_chars: int = 1800,
) -> str:
    """Build a compact index of other Studio projects & their memories for system instructions."""
    others = [p for p in projects if p.get("id") != active_project_id]
    if not others:
        return ""

    lines: list[str] = []
    used = 0
    for proj in others[:12]:
        name = str(proj.get("name") or "Project").strip()
        path = str(proj.get("path") or "").strip()
        mem = " ".join(str(proj.get("memory") or "").split())
        if mem:
            excerpt = mem[:220] + ("…" if len(mem) > 220 else "")
            entry = f"- **{name}** (`{path}`): {excerpt}"
        else:
            entry = f"- **{name}** (`{path}`)"
        if used + len(entry) + 1 > max_chars:
            break
        lines.append(entry)
        used += len(entry) + 1

    if not lines:
        return ""

    return (
        "## Other Projects in Antigravity Studio (Cross-Project Context)\n"
        "You have read-only access to the user's other projects via `list_studio_projects`, "
        "`read_other_project_memory`, and `peek_other_project_files` when the user references them.\n"
        + "\n".join(lines)
    )


def _query_projects_sync() -> list[dict[str, Any]]:
    if not DB_FILE.exists():
        return []
    conn = sqlite3.connect(str(DB_FILE))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, name, path, memory, last_opened_at FROM projects ORDER BY last_opened_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _find_project_sync(project_name_or_id: str) -> Optional[dict[str, Any]]:
    needle = (project_name_or_id or "").strip().lower()
    if not needle:
        return None
    projects = _query_projects_sync()
    for p in projects:
        if p["id"].lower() == needle or p["name"].lower() == needle:
            return p
    for p in projects:
        if needle in p["name"].lower() or needle in Path(p["path"]).name.lower():
            return p
    return None


def make_studio_memory_tools(
    active_project_id: str,
    enable_cross_project: bool = True,
) -> list[Callable[..., str]]:
    """Build lightweight memory & cross-project reference tools for the local agent."""

    def save_memory_note(note: str, scope: str = "project") -> str:
        """Save a persistent memory note for this project (`scope='project'`) or across all projects (`scope='global'`)."""
        cleaned = (note or "").strip()
        if not cleaned:
            return "Error: memory note cannot be empty."
        target_scope = (scope or "project").strip().lower()

        if target_scope == "global":
            settings = load_settings()
            existing = (settings.global_memory or "").strip()
            combined = f"{existing}\n- {cleaned}" if existing else f"- {cleaned}"
            settings.global_memory = combined.strip()[:4000]
            save_settings(settings)
            return "Saved note to Global Memory (applies across all projects and sessions)."

        if not DB_FILE.exists():
            return "Error: Studio database is not initialized."
        conn = sqlite3.connect(str(DB_FILE))
        try:
            row = conn.execute(
                "SELECT memory FROM projects WHERE id = ?", (active_project_id,)
            ).fetchone()
            existing = (row[0] if row and row[0] else "").strip()
            combined = f"{existing}\n- {cleaned}" if existing else f"- {cleaned}"
            conn.execute(
                "UPDATE projects SET memory = ? WHERE id = ?",
                (combined.strip()[:4000], active_project_id),
            )
            conn.commit()
        finally:
            conn.close()
        return "Saved note to active Project Memory (shared across sessions in this workspace)."

    tools: list[Callable[..., str]] = [save_memory_note]

    if not enable_cross_project:
        return tools

    def list_studio_projects() -> str:
        """List all projects registered in Antigravity Studio with their paths and memory status."""
        projects = _query_projects_sync()
        if not projects:
            return "No projects registered in Antigravity Studio."
        lines = []
        for p in projects:
            marker = " (active)" if p["id"] == active_project_id else ""
            has_mem = "has memory" if (p.get("memory") or "").strip() else "no memory yet"
            lines.append(f"- {p['name']}{marker} | path: {p['path']} | {has_mem}")
        return "\n".join(lines)

    def read_other_project_memory(project_name: str) -> str:
        """Read the saved Project Memory and recent session titles of another project in Antigravity Studio."""
        proj = _find_project_sync(project_name)
        if not proj:
            return f"Project not found matching '{project_name}'. Call list_studio_projects() to see available projects."
        conn = sqlite3.connect(str(DB_FILE))
        try:
            sessions = conn.execute(
                "SELECT title, updated_at FROM sessions WHERE project_id = ? ORDER BY updated_at DESC LIMIT 8",
                (proj["id"],),
            ).fetchall()
        finally:
            conn.close()

        mem = (proj.get("memory") or "").strip() or "(No saved project memory yet.)"
        sess_lines = [f"- {r[0]}" for r in sessions] if sessions else ["- (none)"]
        return (
            f"Project: {proj['name']}\n"
            f"Path: {proj['path']}\n\n"
            f"Saved Memory:\n{mem}\n\n"
            f"Recent Sessions:\n" + "\n".join(sess_lines)
        )

    def peek_other_project_files(project_name: str, subpath: str = "") -> str:
        """Read-only peek into another Studio project: lists a directory or reads a small file snippet."""
        proj = _find_project_sync(project_name)
        if not proj:
            return f"Project not found matching '{project_name}'."
        root = Path(proj["path"]).expanduser().resolve()
        if not root.exists() or not root.is_dir():
            return f"Project folder does not exist on disk: {root}"
        try:
            target = _resolve_within_workspace(str(root), subpath.strip())
        except PermissionError as exc:
            return f"Access denied: {exc}"

        if not target.exists():
            return f"Path not found in {proj['name']}: {subpath}"

        if target.is_dir():
            entries = []
            try:
                for child in sorted(
                    target.iterdir(),
                    key=lambda p: (not p.is_dir(), p.name.lower()),
                ):
                    if child.name in IGNORED_DIRS:
                        continue
                    rel = child.relative_to(root).as_posix()
                    entries.append(f"{rel}/" if child.is_dir() else rel)
                    if len(entries) >= 80:
                        entries.append("... (truncated)")
                        break
            except PermissionError:
                return f"Permission denied reading directory: {target}"
            return f"Files in {proj['name']}/{subpath}:\n" + ("\n".join(entries) or "(empty)")

        try:
            raw = target.read_bytes()[:8192]
            if b"\x00" in raw[:4096]:
                return f"{subpath} is a binary file ({target.stat().st_size:,} bytes)."
            text = raw.decode("utf-8", errors="replace")
            if len(text) > 6000:
                text = text[:6000] + "\n... [truncated at 6,000 chars]"
            return f"--- {proj['name']}:{subpath} ---\n{text}"
        except Exception as exc:
            return f"Could not read {subpath}: {exc}"

    tools.extend([list_studio_projects, read_other_project_memory, peek_other_project_files])
    return tools
