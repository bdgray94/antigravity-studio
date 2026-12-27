"""SQLite persistence for projects, sessions, and rich agent messages."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import aiosqlite

from .config import DB_FILE, ensure_app_dirs


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def init_db() -> None:
    """Initialize SQLite schema."""
    ensure_app_dirs()
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute("PRAGMA journal_mode=WAL;")
        await db.execute("PRAGMA foreign_keys=ON;")
        await db.executescript(
            """
            CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                path TEXT NOT NULL UNIQUE,
                memory TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                last_opened_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                title TEXT NOT NULL,
                model_profile_id TEXT DEFAULT '',
                total_input_tokens INTEGER DEFAULT 0,
                total_output_tokens INTEGER DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL DEFAULT '',
                thoughts TEXT NOT NULL DEFAULT '',
                tool_calls_json TEXT NOT NULL DEFAULT '[]',
                attachments_json TEXT NOT NULL DEFAULT '[]',
                usage_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
            );
            """
        )
        # Migrate existing databases that predate project memory
        async with db.execute("PRAGMA table_info(projects)") as cur:
            cols = {row[1] for row in await cur.fetchall()}
        if "memory" not in cols:
            await db.execute(
                "ALTER TABLE projects ADD COLUMN memory TEXT NOT NULL DEFAULT ''"
            )
        await db.commit()


async def list_projects() -> list[dict[str, Any]]:
    async with aiosqlite.connect(DB_FILE) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM projects ORDER BY last_opened_at DESC"
        ) as cur:
            rows = await cur.fetchall()
            return [dict(r) for r in rows]


async def get_project(project_id: str) -> Optional[dict[str, Any]]:
    async with aiosqlite.connect(DB_FILE) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM projects WHERE id = ?", (project_id,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def create_or_open_project(path: str, name: Optional[str] = None) -> dict[str, Any]:
    resolved = str(Path(path).expanduser().resolve())
    display_name = (name or "").strip() or Path(resolved).name or resolved
    now = _now_iso()

    async with aiosqlite.connect(DB_FILE) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM projects WHERE path = ?", (resolved,)
        ) as cur:
            existing = await cur.fetchone()
        if existing:
            await db.execute(
                "UPDATE projects SET last_opened_at = ?, name = ? WHERE id = ?",
                (now, display_name, existing["id"]),
            )
            await db.commit()
            result = dict(existing)
            result["last_opened_at"] = now
            result["name"] = display_name
            return result

        project_id = uuid.uuid4().hex[:12]
        await db.execute(
            "INSERT INTO projects (id, name, path, created_at, last_opened_at) VALUES (?, ?, ?, ?, ?)",
            (project_id, display_name, resolved, now, now),
        )
        await db.commit()
        return {
            "id": project_id,
            "name": display_name,
            "path": resolved,
            "memory": "",
            "created_at": now,
            "last_opened_at": now,
        }


async def update_project_memory(project_id: str, memory: str) -> Optional[dict[str, Any]]:
    """Save capped cross-session memory notes for a project."""
    cleaned = (memory or "").strip()[:4000]
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute(
            "UPDATE projects SET memory = ? WHERE id = ?",
            (cleaned, project_id),
        )
        await db.commit()
    return await get_project(project_id)


async def delete_project(project_id: str) -> None:
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute("PRAGMA foreign_keys=ON;")
        await db.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        await db.commit()


async def list_sessions(project_id: str) -> list[dict[str, Any]]:
    async with aiosqlite.connect(DB_FILE) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM sessions WHERE project_id = ? ORDER BY updated_at DESC",
            (project_id,),
        ) as cur:
            rows = await cur.fetchall()
            return [dict(r) for r in rows]


async def get_session(session_id: str) -> Optional[dict[str, Any]]:
    async with aiosqlite.connect(DB_FILE) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM sessions WHERE id = ?", (session_id,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def create_session(
    project_id: str, title: str = "New Session", model_profile_id: str = ""
) -> dict[str, Any]:
    session_id = str(uuid.uuid4())
    now = _now_iso()
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute(
            """
            INSERT INTO sessions (id, project_id, title, model_profile_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (session_id, project_id, title, model_profile_id, now, now),
        )
        await db.execute(
            "UPDATE projects SET last_opened_at = ? WHERE id = ?",
            (now, project_id),
        )
        await db.commit()
    return {
        "id": session_id,
        "project_id": project_id,
        "title": title,
        "model_profile_id": model_profile_id,
        "total_input_tokens": 0,
        "total_output_tokens": 0,
        "created_at": now,
        "updated_at": now,
    }


async def update_session(
    session_id: str,
    title: Optional[str] = None,
    add_input_tokens: int = 0,
    add_output_tokens: int = 0,
) -> None:
    now = _now_iso()
    async with aiosqlite.connect(DB_FILE) as db:
        if title is not None:
            await db.execute(
                "UPDATE sessions SET title = ?, updated_at = ? WHERE id = ?",
                (title, now, session_id),
            )
        if add_input_tokens or add_output_tokens:
            await db.execute(
                """
                UPDATE sessions
                SET total_input_tokens = total_input_tokens + ?,
                    total_output_tokens = total_output_tokens + ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (add_input_tokens, add_output_tokens, now, session_id),
            )
        else:
            await db.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (now, session_id),
            )
        await db.commit()


async def delete_session(session_id: str) -> None:
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute("PRAGMA foreign_keys=ON;")
        await db.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        await db.commit()


async def list_messages(session_id: str) -> list[dict[str, Any]]:
    async with aiosqlite.connect(DB_FILE) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM messages WHERE session_id = ? ORDER BY created_at ASC",
            (session_id,),
        ) as cur:
            rows = await cur.fetchall()
            results = []
            for r in rows:
                item = dict(r)
                item["tool_calls"] = json.loads(item.pop("tool_calls_json") or "[]")
                item["attachments"] = json.loads(item.pop("attachments_json") or "[]")
                item["usage"] = json.loads(item.pop("usage_json") or "{}")
                results.append(item)
            return results


async def add_message(
    session_id: str,
    role: str,
    content: str = "",
    thoughts: str = "",
    tool_calls: Optional[list[dict[str, Any]]] = None,
    attachments: Optional[list[dict[str, Any]]] = None,
    usage: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    msg_id = uuid.uuid4().hex[:12]
    now = _now_iso()
    tool_calls = tool_calls or []
    attachments = attachments or []
    usage = usage or {}
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute(
            """
            INSERT INTO messages (
                id, session_id, role, content, thoughts,
                tool_calls_json, attachments_json, usage_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                msg_id,
                session_id,
                role,
                content,
                thoughts,
                json.dumps(tool_calls),
                json.dumps(attachments),
                json.dumps(usage),
                now,
            ),
        )
        await db.execute(
            "UPDATE sessions SET updated_at = ? WHERE id = ?",
            (now, session_id),
        )
        await db.commit()
    return {
        "id": msg_id,
        "session_id": session_id,
        "role": role,
        "content": content,
        "thoughts": thoughts,
        "tool_calls": tool_calls,
        "attachments": attachments,
        "usage": usage,
        "created_at": now,
    }
