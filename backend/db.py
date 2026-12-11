import csv
import hashlib
import io
import json
import re
import secrets
import shutil
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from .config import DB_PATH, SKILLS_DIR


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                local_path TEXT NOT NULL UNIQUE,
                antigravity_project_id TEXT DEFAULT '',
                description TEXT DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS chat_sessions (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                requester_name TEXT NOT NULL,
                title TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'CHATTING',
                latest_plan TEXT DEFAULT '',
                active_task_id TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS chat_messages (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                attachments_json TEXT NOT NULL DEFAULT '[]',
                meta_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                FOREIGN KEY (session_id) REFERENCES chat_sessions(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS attachments (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                filename TEXT NOT NULL,
                stored_path TEXT NOT NULL,
                mime_type TEXT NOT NULL,
                size_bytes INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                FOREIGN KEY (session_id) REFERENCES chat_sessions(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS change_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                project_id TEXT NOT NULL,
                requester_name TEXT NOT NULL,
                title TEXT NOT NULL,
                req_type TEXT NOT NULL DEFAULT '功能修改',
                priority TEXT NOT NULL DEFAULT '中',
                requester_note TEXT DEFAULT '',
                plan_snapshot TEXT NOT NULL,
                attachments_json TEXT NOT NULL DEFAULT '[]',
                refined_prompt TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'PENDING_REVIEW',
                reject_reason TEXT DEFAULT '',
                selected_model TEXT DEFAULT 'pro',
                agy_conversation_id TEXT DEFAULT '',
                agy_run_state TEXT DEFAULT '',
                agy_summary TEXT DEFAULT '',
                agy_update_time TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (session_id) REFERENCES chat_sessions(id) ON DELETE CASCADE,
                FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS requirement_folders (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                project_id TEXT DEFAULT '',
                description TEXT DEFAULT '',
                created_by TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS folder_change_logs (
                id TEXT PRIMARY KEY,
                folder_id TEXT NOT NULL,
                request_id INTEGER DEFAULT NULL,
                title TEXT NOT NULL,
                change_summary TEXT NOT NULL,
                author TEXT DEFAULT '',
                status TEXT DEFAULT 'RECORDED',
                created_at TEXT NOT NULL,
                FOREIGN KEY (folder_id) REFERENCES requirement_folders(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS admin_refinements (
                id TEXT PRIMARY KEY,
                request_id INTEGER NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                meta_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                FOREIGN KEY (request_id) REFERENCES change_requests(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                display_name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                password_salt TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDING',
                reject_reason TEXT NOT NULL DEFAULT '',
                remark TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS user_project_permissions (
                user_id TEXT NOT NULL,
                project_id TEXT NOT NULL,
                is_project_admin INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                PRIMARY KEY (user_id, project_id),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS project_skills (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL DEFAULT '',
                stages TEXT NOT NULL DEFAULT 'ALL',
                enabled INTEGER NOT NULL DEFAULT 1,
                file_path TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS token_usage_logs (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL DEFAULT '',
                user_id TEXT NOT NULL DEFAULT '',
                requester_name TEXT NOT NULL DEFAULT '',
                session_id TEXT NOT NULL DEFAULT '',
                request_id INTEGER DEFAULT NULL,
                folder_id TEXT NOT NULL DEFAULT '',
                stage TEXT NOT NULL,
                source_key TEXT NOT NULL DEFAULT '',
                conversation_id TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '',
                input_tokens INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                thinking_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                turns INTEGER NOT NULL DEFAULT 1,
                duration_seconds REAL NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS releases (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                version TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'PLANNING',
                artifact_path TEXT NOT NULL DEFAULT '',
                git_branch TEXT NOT NULL DEFAULT '',
                git_commit TEXT NOT NULL DEFAULT '',
                git_tag TEXT NOT NULL DEFAULT '',
                pack_prompt TEXT NOT NULL DEFAULT '',
                agy_conversation_id TEXT NOT NULL DEFAULT '',
                agy_run_state TEXT NOT NULL DEFAULT '',
                released_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_sessions_requester ON chat_sessions(requester_name, updated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_messages_session ON chat_messages(session_id, created_at ASC);
            CREATE INDEX IF NOT EXISTS idx_requests_status ON change_requests(status, updated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_requests_session ON change_requests(session_id);
            CREATE INDEX IF NOT EXISTS idx_folder_logs_folder ON folder_change_logs(folder_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_admin_refinements_req ON admin_refinements(request_id, created_at ASC);
            CREATE INDEX IF NOT EXISTS idx_users_status ON users(status, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_upp_project ON user_project_permissions(project_id, is_project_admin);
            CREATE INDEX IF NOT EXISTS idx_project_skills_proj ON project_skills(project_id, enabled);
            CREATE INDEX IF NOT EXISTS idx_tokens_project ON token_usage_logs(project_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_tokens_request ON token_usage_logs(request_id);
            CREATE INDEX IF NOT EXISTS idx_tokens_session ON token_usage_logs(session_id);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_tokens_source_key ON token_usage_logs(source_key) WHERE source_key != '';
            CREATE INDEX IF NOT EXISTS idx_releases_project ON releases(project_id, created_at DESC);
            """
        )
        # Safe additive migrations for existing SQLite databases
        _ensure_column(conn, "projects", "plan_prompt", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "projects", "refine_prompt", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "projects", "exec_prompt", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "projects", "release_prompt", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "projects", "bound_skills_json", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(conn, "projects", "default_plan_model", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "projects", "default_exec_model", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "chat_sessions", "user_id", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "chat_sessions", "response_role", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "chat_sessions", "folder_id", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "chat_sessions", "jira_key", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "chat_sessions", "jira_url", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "chat_sessions", "jira_type", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "chat_sessions", "jira_priority", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "change_requests", "user_id", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "change_requests", "folder_id", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "change_requests", "complete_note", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "change_requests", "active_refine_task_id", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "change_requests", "jira_key", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "change_requests", "jira_url", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "change_requests", "jira_type", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "change_requests", "estimated_scope", "TEXT NOT NULL DEFAULT 'MEDIUM'")
        _ensure_column(conn, "change_requests", "release_id", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "change_requests", "git_mode", "TEXT NOT NULL DEFAULT 'DIRECT'")
        _ensure_column(conn, "change_requests", "git_base_branch", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "change_requests", "git_branch", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "change_requests", "git_worktree_path", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "change_requests", "git_stash_ref", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "change_requests", "git_merge_status", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "change_requests", "git_merge_commit", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "change_requests", "parent_request_id", "INTEGER DEFAULT NULL")
        _ensure_column(conn, "users", "role", "TEXT NOT NULL DEFAULT 'BUSINESS'")


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, col_def: str) -> None:
    cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}")


def _row_to_dict(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    return dict(row)


# ---------------- Projects ----------------

def _hydrate_project(d: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if d is None:
        return None
    try:
        d["bound_skills"] = json.loads(d.get("bound_skills_json") or "[]")
    except Exception:
        d["bound_skills"] = []
    d["has_custom_prompt"] = bool(
        (d.get("plan_prompt") or "").strip()
        or (d.get("refine_prompt") or "").strip()
        or (d.get("exec_prompt") or "").strip()
        or (d.get("release_prompt") or "").strip()
    )
    return d


def list_projects(enabled_only: bool = False) -> List[Dict[str, Any]]:
    sql = """
        SELECT p.*,
               (SELECT COUNT(*) FROM project_skills ps WHERE ps.project_id = p.id AND ps.enabled = 1) AS custom_skill_count
        FROM projects p
    """
    if enabled_only:
        sql += " WHERE p.enabled = 1"
    sql += " ORDER BY p.enabled DESC, p.name COLLATE NOCASE ASC"
    with get_conn() as conn:
        rows = conn.execute(sql).fetchall()
    out = []
    for r in rows:
        d = _hydrate_project(dict(r))
        assert d is not None
        d["skill_count"] = int(d.get("custom_skill_count") or 0) + len(d.get("bound_skills") or [])
        out.append(d)
    return out


def get_project(project_id: str) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT p.*,
                   (SELECT COUNT(*) FROM project_skills ps WHERE ps.project_id = p.id AND ps.enabled = 1) AS custom_skill_count
            FROM projects p
            WHERE p.id = ?
            """,
            (project_id,),
        ).fetchone()
    d = _hydrate_project(_row_to_dict(row))
    if d is not None:
        d["skill_count"] = int(d.get("custom_skill_count") or 0) + len(d.get("bound_skills") or [])
    return d


def get_project_by_path(local_path: str) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM projects WHERE LOWER(local_path) = LOWER(?)", (local_path,)
        ).fetchone()
    return _row_to_dict(row)


def upsert_project(
    name: str,
    local_path: str,
    antigravity_project_id: str = "",
    description: str = "",
    enabled: bool = False,
    project_id: Optional[str] = None,
) -> Dict[str, Any]:
    now = utc_now()
    with get_conn() as conn:
        if project_id:
            conn.execute(
                """
                UPDATE projects
                SET name = ?, local_path = ?, antigravity_project_id = ?, description = ?, enabled = ?, updated_at = ?
                WHERE id = ?
                """,
                (name, local_path, antigravity_project_id, description, 1 if enabled else 0, now, project_id),
            )
            row = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
            return dict(row)

        existing = conn.execute(
            "SELECT * FROM projects WHERE LOWER(local_path) = LOWER(?)", (local_path,)
        ).fetchone()
        if existing:
            pid = existing["id"]
            conn.execute(
                """
                UPDATE projects
                SET name = ?, antigravity_project_id = COALESCE(NULLIF(?, ''), antigravity_project_id),
                    description = COALESCE(NULLIF(?, ''), description), updated_at = ?
                WHERE id = ?
                """,
                (name, antigravity_project_id, description, now, pid),
            )
            row = conn.execute("SELECT * FROM projects WHERE id = ?", (pid,)).fetchone()
            return dict(row)

        pid = str(uuid.uuid4())
        conn.execute(
            """
            INSERT INTO projects (id, name, local_path, antigravity_project_id, description, enabled, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (pid, name, local_path, antigravity_project_id, description, 1 if enabled else 0, now, now),
        )
        row = conn.execute("SELECT * FROM projects WHERE id = ?", (pid,)).fetchone()
        return dict(row)


def update_project_fields(project_id: str, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    allowed = {
        "name",
        "local_path",
        "antigravity_project_id",
        "description",
        "enabled",
        "plan_prompt",
        "refine_prompt",
        "exec_prompt",
        "release_prompt",
        "bound_skills",
        "default_plan_model",
        "default_exec_model",
    }
    sets = []
    vals: List[Any] = []
    for k, v in fields.items():
        if k not in allowed:
            continue
        if k == "enabled":
            sets.append("enabled = ?")
            vals.append(1 if v else 0)
        elif k == "bound_skills":
            sets.append("bound_skills_json = ?")
            vals.append(json.dumps(v or [], ensure_ascii=False))
        else:
            sets.append(f"{k} = ?")
            vals.append(v)
    if not sets:
        return get_project(project_id)
    sets.append("updated_at = ?")
    vals.append(utc_now())
    vals.append(project_id)
    with get_conn() as conn:
        conn.execute(f"UPDATE projects SET {', '.join(sets)} WHERE id = ?", vals)
    return get_project(project_id)


def delete_project(project_id: str) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        return cur.rowcount > 0


# ---------------- Chat Sessions & Messages ----------------

def create_session(
    project_id: str,
    requester_name: str,
    title: str = "新需求讨论",
    folder_id: str = "",
    user_id: str = "",
) -> Dict[str, Any]:
    sid = str(uuid.uuid4())
    now = utc_now()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO chat_sessions (id, project_id, user_id, requester_name, title, status, folder_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'CHATTING', ?, ?, ?)
            """,
            (sid, project_id, (user_id or "").strip(), requester_name.strip(), title.strip() or "新需求讨论", (folder_id or "").strip(), now, now),
        )
    return get_session(sid)  # type: ignore


def get_session(session_id: str) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT s.*, p.name AS project_name, p.local_path AS project_path,
                   p.antigravity_project_id AS agy_project_id, p.description AS project_description,
                   COALESCE(f.name, '') AS folder_name,
                   COALESCE(u.role, 'BUSINESS') AS user_role
            FROM chat_sessions s
            JOIN projects p ON p.id = s.project_id
            LEFT JOIN requirement_folders f ON f.id = s.folder_id
            LEFT JOIN users u ON u.id = s.user_id
            WHERE s.id = ?
            """,
            (session_id,),
        ).fetchone()
    return _row_to_dict(row)


def list_sessions(
    requester_name: Optional[str] = None,
    project_id: Optional[str] = None,
    folder_id: Optional[str] = None,
    limit: int = 80,
) -> List[Dict[str, Any]]:
    sql = """
        SELECT s.*, p.name AS project_name,
               COALESCE(f.name, '') AS folder_name,
               (SELECT status FROM change_requests cr WHERE cr.session_id = s.id ORDER BY cr.id DESC LIMIT 1) AS latest_request_status,
               (SELECT id FROM change_requests cr WHERE cr.session_id = s.id ORDER BY cr.id DESC LIMIT 1) AS latest_request_id,
               (SELECT reject_reason FROM change_requests cr WHERE cr.session_id = s.id ORDER BY cr.id DESC LIMIT 1) AS latest_reject_reason
        FROM chat_sessions s
        JOIN projects p ON p.id = s.project_id
        LEFT JOIN requirement_folders f ON f.id = s.folder_id
        WHERE 1=1
    """
    params: List[Any] = []
    if requester_name:
        sql += " AND s.requester_name = ?"
        params.append(requester_name.strip())
    if project_id:
        sql += " AND s.project_id = ?"
        params.append(project_id)
    if folder_id is not None and folder_id != "ALL":
        if folder_id == "UNFILED":
            sql += " AND (s.folder_id IS NULL OR s.folder_id = '')"
        else:
            sql += " AND s.folder_id = ?"
            params.append(folder_id)
    sql += " ORDER BY s.updated_at DESC LIMIT ?"
    params.append(limit)
    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def update_session(session_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
    allowed = {
        "title",
        "status",
        "latest_plan",
        "active_task_id",
        "folder_id",
        "jira_key",
        "jira_url",
        "jira_type",
        "jira_priority",
        "response_role",
    }
    sets = []
    vals: List[Any] = []
    for k, v in fields.items():
        if k in allowed:
            sets.append(f"{k} = ?")
            vals.append(v)
    if not sets:
        return get_session(session_id)
    sets.append("updated_at = ?")
    vals.append(utc_now())
    vals.append(session_id)
    with get_conn() as conn:
        conn.execute(f"UPDATE chat_sessions SET {', '.join(sets)} WHERE id = ?", vals)
        # Keep linked change_requests folder_id in sync if session moves folder
        if "folder_id" in fields:
            conn.execute(
                "UPDATE change_requests SET folder_id = ? WHERE session_id = ?",
                (fields["folder_id"], session_id),
            )
    return get_session(session_id)


def delete_session(session_id: str) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM chat_sessions WHERE id = ?", (session_id,))
        return cur.rowcount > 0


def add_message(
    session_id: str,
    role: str,
    content: str,
    attachments: Optional[List[Dict[str, Any]]] = None,
    meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    mid = str(uuid.uuid4())
    now = utc_now()
    att_json = json.dumps(attachments or [], ensure_ascii=False)
    meta_json = json.dumps(meta or {}, ensure_ascii=False)
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO chat_messages (id, session_id, role, content, attachments_json, meta_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (mid, session_id, role, content, att_json, meta_json, now),
        )
        conn.execute("UPDATE chat_sessions SET updated_at = ? WHERE id = ?", (now, session_id))
        row = conn.execute("SELECT * FROM chat_messages WHERE id = ?", (mid,)).fetchone()
    return _hydrate_message(dict(row))


def _hydrate_message(d: Dict[str, Any]) -> Dict[str, Any]:
    d["attachments"] = json.loads(d.pop("attachments_json", "[]") or "[]")
    d["meta"] = json.loads(d.pop("meta_json", "{}") or "{}")
    return d


def list_messages(session_id: str) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM chat_messages WHERE session_id = ? ORDER BY created_at ASC",
            (session_id,),
        ).fetchall()
    return [_hydrate_message(dict(r)) for r in rows]


def remove_trailing_replies(session_id: str) -> int:
    """Remove assistant/system replies after the most recent user message (for clean retry)."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, role FROM chat_messages WHERE session_id = ? ORDER BY created_at ASC",
            (session_id,),
        ).fetchall()
        last_user_idx = -1
        for idx, r in enumerate(rows):
            if r["role"] == "user":
                last_user_idx = idx
        if last_user_idx < 0 or last_user_idx == len(rows) - 1:
            return 0
        to_delete = [r["id"] for r in rows[last_user_idx + 1 :]]
        placeholders = ",".join("?" for _ in to_delete)
        cur = conn.execute(f"DELETE FROM chat_messages WHERE id IN ({placeholders})", to_delete)
        return cur.rowcount


# ---------------- Attachments ----------------

def create_attachment(
    session_id: str,
    filename: str,
    stored_path: str,
    mime_type: str,
    size_bytes: int,
) -> Dict[str, Any]:
    aid = str(uuid.uuid4())
    now = utc_now()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO attachments (id, session_id, filename, stored_path, mime_type, size_bytes, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (aid, session_id, filename, stored_path, mime_type, size_bytes, now),
        )
        row = conn.execute("SELECT * FROM attachments WHERE id = ?", (aid,)).fetchone()
    return dict(row)


def get_attachment(attachment_id: str) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM attachments WHERE id = ?", (attachment_id,)).fetchone()
    return _row_to_dict(row)


def get_attachments_by_ids(attachment_ids: List[str]) -> List[Dict[str, Any]]:
    if not attachment_ids:
        return []
    placeholders = ",".join("?" for _ in attachment_ids)
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM attachments WHERE id IN ({placeholders})", attachment_ids
        ).fetchall()
    by_id = {r["id"]: dict(r) for r in rows}
    return [by_id[i] for i in attachment_ids if i in by_id]


def list_session_attachments(session_id: str) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM attachments WHERE session_id = ? ORDER BY created_at ASC",
            (session_id,),
        ).fetchall()
    return [dict(r) for r in rows]


# ---------------- Change Requests ----------------

def create_change_request(
    session_id: str,
    project_id: str,
    requester_name: str,
    title: str,
    req_type: str,
    priority: str,
    requester_note: str,
    plan_snapshot: str,
    attachments: List[Dict[str, Any]],
    refined_prompt: str,
    default_model: str = "pro",
    folder_id: str = "",
    jira_key: str = "",
    jira_url: str = "",
    jira_type: str = "",
    user_id: str = "",
    estimated_scope: str = "MEDIUM",
    parent_request_id: Optional[int] = None,
) -> Dict[str, Any]:
    now = utc_now()
    att_json = json.dumps(attachments, ensure_ascii=False)
    fid = (folder_id or "").strip()
    eff_scope = estimated_scope if estimated_scope in ("SMALL", "MEDIUM", "LARGE") else "MEDIUM"
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO change_requests (
                session_id, project_id, user_id, requester_name, title, req_type, priority,
                requester_note, plan_snapshot, attachments_json, refined_prompt,
                status, selected_model, folder_id, jira_key, jira_url, jira_type, estimated_scope,
                parent_request_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING_REVIEW', ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                project_id,
                (user_id or "").strip(),
                requester_name,
                title,
                req_type,
                priority,
                requester_note,
                plan_snapshot,
                att_json,
                refined_prompt,
                default_model,
                fid,
                (jira_key or "").strip(),
                (jira_url or "").strip(),
                (jira_type or "").strip(),
                eff_scope,
                parent_request_id,
                now,
                now,
            ),
        )
        req_id = cur.lastrowid
        conn.execute(
            "UPDATE chat_sessions SET status = 'PENDING_REVIEW', title = ?, folder_id = ?, updated_at = ? WHERE id = ?",
            (title, fid, now, session_id),
        )
    return get_change_request(req_id)  # type: ignore


def _hydrate_request(d: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if d is None:
        return None
    d["attachments"] = json.loads(d.pop("attachments_json", "[]") or "[]")
    return d


def get_change_request(req_id: int) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT cr.*, p.name AS project_name, p.local_path AS project_path,
                   p.antigravity_project_id AS agy_project_id,
                   p.description AS project_description,
                   COALESCE(f.name, '') AS folder_name,
                   COALESCE(rel.version, '') AS release_version
            FROM change_requests cr
            JOIN projects p ON p.id = cr.project_id
            LEFT JOIN requirement_folders f ON f.id = cr.folder_id
            LEFT JOIN releases rel ON rel.id = cr.release_id
            WHERE cr.id = ?
            """,
            (req_id,),
        ).fetchone()
    return _hydrate_request(_row_to_dict(row))


def list_change_requests(
    status: Optional[str] = None,
    folder_id: Optional[str] = None,
    project_id: Optional[str] = None,
    limit: int = 120,
) -> List[Dict[str, Any]]:
    sql = """
        SELECT cr.*, p.name AS project_name, p.local_path AS project_path,
               p.antigravity_project_id AS agy_project_id,
               COALESCE(f.name, '') AS folder_name,
               COALESCE(rel.version, '') AS release_version
        FROM change_requests cr
        JOIN projects p ON p.id = cr.project_id
        LEFT JOIN requirement_folders f ON f.id = cr.folder_id
        LEFT JOIN releases rel ON rel.id = cr.release_id
        WHERE 1=1
    """
    params: List[Any] = []
    if project_id:
        sql += " AND cr.project_id = ?"
        params.append(project_id)
    if status and status != "ALL":
        if status == "ACTIVE":
            sql += " AND cr.status IN ('DISPATCHED', 'RUNNING')"
        else:
            sql += " AND cr.status = ?"
            params.append(status)
    if folder_id is not None and folder_id != "ALL":
        if folder_id == "UNFILED":
            sql += " AND (cr.folder_id IS NULL OR cr.folder_id = '')"
        else:
            sql += " AND cr.folder_id = ?"
            params.append(folder_id)
    sql += " ORDER BY cr.id DESC LIMIT ?"
    params.append(limit)
    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [_hydrate_request(dict(r)) for r in rows]  # type: ignore


def _build_counts_dict(raw: Dict[str, int]) -> Dict[str, int]:
    return {
        "PENDING_REVIEW": raw.get("PENDING_REVIEW", 0),
        "ACTIVE": raw.get("DISPATCHED", 0) + raw.get("RUNNING", 0),
        "READY_FOR_ACCEPTANCE": raw.get("READY_FOR_ACCEPTANCE", 0),
        "COMPLETED": raw.get("COMPLETED", 0),
        "REJECTED": raw.get("REJECTED", 0),
        "TOTAL": sum(raw.values()),
    }


def get_request_counts(project_id: Optional[str] = None) -> Dict[str, int]:
    with get_conn() as conn:
        if project_id:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM change_requests WHERE project_id = ? GROUP BY status",
                (project_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM change_requests GROUP BY status"
            ).fetchall()
    counts = {r["status"]: r["cnt"] for r in rows}
    return _build_counts_dict(counts)


def get_project_request_counts_map() -> Dict[str, Dict[str, int]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT project_id, status, COUNT(*) AS cnt FROM change_requests GROUP BY project_id, status"
        ).fetchall()
    grouped: Dict[str, Dict[str, int]] = {}
    for r in rows:
        pid = r["project_id"]
        if pid not in grouped:
            grouped[pid] = {}
        grouped[pid][r["status"]] = r["cnt"]
    return {pid: _build_counts_dict(raw) for pid, raw in grouped.items()}


def update_change_request(req_id: int, **fields: Any) -> Optional[Dict[str, Any]]:
    allowed = {
        "title",
        "req_type",
        "priority",
        "requester_note",
        "plan_snapshot",
        "estimated_scope",
        "refined_prompt",
        "status",
        "reject_reason",
        "complete_note",
        "selected_model",
        "folder_id",
        "release_id",
        "active_refine_task_id",
        "agy_conversation_id",
        "agy_run_state",
        "agy_summary",
        "agy_update_time",
        "git_mode",
        "git_base_branch",
        "git_branch",
        "git_worktree_path",
        "git_stash_ref",
        "git_merge_status",
        "git_merge_commit",
        "parent_request_id",
    }
    sets = []
    vals: List[Any] = []
    for k, v in fields.items():
        if k == "attachments":
            sets.append("attachments_json = ?")
            vals.append(json.dumps(v or [], ensure_ascii=False))
        elif k in allowed:
            sets.append(f"{k} = ?")
            if k == "estimated_scope":
                vals.append(v if v in ("SMALL", "MEDIUM", "LARGE") else "MEDIUM")
            else:
                vals.append(v)
    if not sets:
        return get_change_request(req_id)
    now = utc_now()
    sets.append("updated_at = ?")
    vals.append(now)
    vals.append(req_id)
    with get_conn() as conn:
        conn.execute(f"UPDATE change_requests SET {', '.join(sets)} WHERE id = ?", vals)
        req = conn.execute("SELECT session_id, status, folder_id FROM change_requests WHERE id = ?", (req_id,)).fetchone()
        if req:
            if "status" in fields:
                conn.execute(
                    "UPDATE chat_sessions SET status = ?, updated_at = ? WHERE id = ?",
                    (req["status"], now, req["session_id"]),
                )
            if "folder_id" in fields:
                conn.execute(
                    "UPDATE chat_sessions SET folder_id = ?, updated_at = ? WHERE id = ?",
                    (req["folder_id"], now, req["session_id"]),
                )
    return get_change_request(req_id)


def list_session_requests(session_id: str, limit: int = 20) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, title, status, parent_request_id, created_at, updated_at
            FROM change_requests
            WHERE session_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (session_id, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def list_child_requests(parent_request_id: int) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, title, status, updated_at
            FROM change_requests
            WHERE parent_request_id = ?
            ORDER BY id DESC
            """,
            (parent_request_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def delete_change_request(req_id: int) -> bool:
    with get_conn() as conn:
        req = conn.execute("SELECT session_id FROM change_requests WHERE id = ?", (req_id,)).fetchone()
        cur = conn.execute("DELETE FROM change_requests WHERE id = ?", (req_id,))
        if cur.rowcount > 0 and req:
            # Update session status to latest remaining request or CHATTING
            latest = conn.execute(
                "SELECT status FROM change_requests WHERE session_id = ? ORDER BY id DESC LIMIT 1",
                (req["session_id"],),
            ).fetchone()
            next_status = latest["status"] if latest else "CHATTING"
            conn.execute(
                "UPDATE chat_sessions SET status = ?, updated_at = ? WHERE id = ?",
                (next_status, utc_now(), req["session_id"]),
            )
            return True
        return False


def list_active_dispatched_requests() -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT * FROM change_requests
            WHERE agy_conversation_id != '' AND status IN ('DISPATCHED', 'RUNNING')
            """
        ).fetchall()
    return [_hydrate_request(dict(r)) for r in rows]  # type: ignore


# ---------------- Admin Refinements (P1) ----------------

def add_admin_refinement(
    request_id: int,
    role: str,
    content: str,
    meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    rid = str(uuid.uuid4())
    now = utc_now()
    meta_json = json.dumps(meta or {}, ensure_ascii=False)
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO admin_refinements (id, request_id, role, content, meta_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (rid, request_id, role, content, meta_json, now),
        )
        conn.execute("UPDATE change_requests SET updated_at = ? WHERE id = ?", (now, request_id))
        row = conn.execute("SELECT * FROM admin_refinements WHERE id = ?", (rid,)).fetchone()
    d = dict(row)
    d["meta"] = json.loads(d.pop("meta_json", "{}") or "{}")
    return d


def list_admin_refinements(request_id: int) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM admin_refinements WHERE request_id = ? ORDER BY created_at ASC",
            (request_id,),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["meta"] = json.loads(d.pop("meta_json", "{}") or "{}")
        out.append(d)
    return out


# ---------------- Requirement Folders & Change Logs (P4) ----------------

def list_folders(project_id: Optional[str] = None) -> List[Dict[str, Any]]:
    sql = """
        SELECT f.*,
               COALESCE(p.name, '') AS project_name,
               (SELECT COUNT(*) FROM chat_sessions s WHERE s.folder_id = f.id) AS session_count,
               (SELECT COUNT(*) FROM change_requests cr WHERE cr.folder_id = f.id) AS request_count,
               (SELECT COUNT(*) FROM folder_change_logs l WHERE l.folder_id = f.id) AS log_count
        FROM requirement_folders f
        LEFT JOIN projects p ON p.id = f.project_id
        WHERE 1=1
    """
    params: List[Any] = []
    if project_id:
        sql += " AND (f.project_id = ? OR f.project_id = '')"
        params.append(project_id)
    sql += " ORDER BY f.updated_at DESC, f.name COLLATE NOCASE ASC"
    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def get_folder(folder_id: str) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT f.*,
                   COALESCE(p.name, '') AS project_name,
                   (SELECT COUNT(*) FROM chat_sessions s WHERE s.folder_id = f.id) AS session_count,
                   (SELECT COUNT(*) FROM change_requests cr WHERE cr.folder_id = f.id) AS request_count,
                   (SELECT COUNT(*) FROM folder_change_logs l WHERE l.folder_id = f.id) AS log_count
            FROM requirement_folders f
            LEFT JOIN projects p ON p.id = f.project_id
            WHERE f.id = ?
            """,
            (folder_id,),
        ).fetchone()
    return _row_to_dict(row)


def create_folder(
    name: str,
    project_id: str = "",
    description: str = "",
    created_by: str = "",
) -> Dict[str, Any]:
    fid = str(uuid.uuid4())
    now = utc_now()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO requirement_folders (id, name, project_id, description, created_by, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (fid, name.strip(), (project_id or "").strip(), description.strip(), created_by.strip(), now, now),
        )
    return get_folder(fid)  # type: ignore


def update_folder(folder_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
    allowed = {"name", "project_id", "description"}
    sets = []
    vals: List[Any] = []
    for k, v in fields.items():
        if k in allowed:
            sets.append(f"{k} = ?")
            vals.append(v.strip() if isinstance(v, str) else v)
    if not sets:
        return get_folder(folder_id)
    sets.append("updated_at = ?")
    vals.append(utc_now())
    vals.append(folder_id)
    with get_conn() as conn:
        conn.execute(f"UPDATE requirement_folders SET {', '.join(sets)} WHERE id = ?", vals)
    return get_folder(folder_id)


def delete_folder(folder_id: str) -> bool:
    with get_conn() as conn:
        # Ungroup sessions & requests instead of deleting them
        conn.execute("UPDATE chat_sessions SET folder_id = '' WHERE folder_id = ?", (folder_id,))
        conn.execute("UPDATE change_requests SET folder_id = '' WHERE folder_id = ?", (folder_id,))
        cur = conn.execute("DELETE FROM requirement_folders WHERE id = ?", (folder_id,))
        return cur.rowcount > 0


def add_folder_change_log(
    folder_id: str,
    title: str,
    change_summary: str,
    author: str = "",
    status: str = "RECORDED",
    request_id: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    fid = (folder_id or "").strip()
    if not fid:
        return None
    lid = str(uuid.uuid4())
    now = utc_now()
    with get_conn() as conn:
        exists = conn.execute("SELECT id FROM requirement_folders WHERE id = ?", (fid,)).fetchone()
        if not exists:
            return None
        conn.execute(
            """
            INSERT INTO folder_change_logs (id, folder_id, request_id, title, change_summary, author, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (lid, fid, request_id, title.strip(), change_summary.strip(), author.strip(), status.strip() or "RECORDED", now),
        )
        conn.execute("UPDATE requirement_folders SET updated_at = ? WHERE id = ?", (now, fid))
        row = conn.execute("SELECT * FROM folder_change_logs WHERE id = ?", (lid,)).fetchone()
    return _row_to_dict(row)


def list_folder_change_logs(folder_id: str) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT * FROM folder_change_logs
            WHERE folder_id = ?
            ORDER BY created_at DESC
            """,
            (folder_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def delete_folder_change_log(log_id: str) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM folder_change_logs WHERE id = ?", (log_id,))
        return cur.rowcount > 0


# ---------------- Users & Project Permissions ----------------

def _hash_user_password(password: str, salt: str) -> str:
    return hashlib.sha256(f"{salt}:{password}".encode("utf-8")).hexdigest()


def _public_user_dict(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    d = dict(row)
    d.pop("password_hash", None)
    d.pop("password_salt", None)
    return d


VALID_USER_ROLES = ("BUSINESS", "QA", "DEV", "ARCHITECT")


def normalize_user_role(role: Optional[str]) -> str:
    r = (role or "BUSINESS").strip().upper()
    return r if r in VALID_USER_ROLES else "BUSINESS"


def create_user(
    username: str,
    display_name: str = "",
    password: str = "",
    status: str = "ACTIVE",
    remark: str = "",
    role: str = "BUSINESS",
) -> Dict[str, Any]:
    uid = str(uuid.uuid4())
    now = utc_now()
    salt = secrets.token_hex(16) if password else ""
    pw_hash = _hash_user_password(password, salt) if password else ""
    uname = username.strip()
    dname = (display_name or "").strip() or uname
    eff_role = normalize_user_role(role)
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO users (id, username, display_name, password_hash, password_salt, status, remark, role, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (uid, uname, dname, pw_hash, salt, status, remark.strip(), eff_role, now, now),
        )
    return get_user(uid)  # type: ignore


def get_user(user_id: str) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return _public_user_dict(row)


def get_user_by_username(username: str) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username.strip(),)).fetchone()
    return _public_user_dict(row)


def find_user_for_login(identifier: str) -> Optional[Dict[str, Any]]:
    key = (identifier or "").strip()
    if not key:
        return None
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ? COLLATE NOCASE", (key,)).fetchone()
        if row is not None:
            return _public_user_dict(row)
        rows = conn.execute("SELECT * FROM users WHERE display_name = ? COLLATE NOCASE", (key,)).fetchall()
        if len(rows) == 1:
            return _public_user_dict(rows[0])
    return None


def verify_user_credentials(username: str, password: str) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username.strip(),)).fetchone()
    if row is None:
        return None
    expected = row["password_hash"]
    actual = _hash_user_password(password, row["password_salt"])
    if not secrets.compare_digest(actual, expected):
        return None
    return _public_user_dict(row)


def set_user_password(user_id: str, new_password: str) -> bool:
    salt = secrets.token_hex(16)
    pw_hash = _hash_user_password(new_password, salt)
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE users SET password_hash = ?, password_salt = ?, updated_at = ? WHERE id = ?",
            (pw_hash, salt, utc_now(), user_id),
        )
        return cur.rowcount > 0


def update_user(user_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
    allowed = {"display_name", "status", "reject_reason", "remark", "role"}
    sets = []
    vals: List[Any] = []
    for k, v in fields.items():
        if k in allowed:
            sets.append(f"{k} = ?")
            if k == "role":
                vals.append(normalize_user_role(v))
            else:
                vals.append(v.strip() if isinstance(v, str) else v)
    if not sets:
        return get_user(user_id)
    sets.append("updated_at = ?")
    vals.append(utc_now())
    vals.append(user_id)
    with get_conn() as conn:
        conn.execute(f"UPDATE users SET {', '.join(sets)} WHERE id = ?", vals)
    return get_user(user_id)


def delete_user(user_id: str) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        return cur.rowcount > 0


def get_user_counts() -> Dict[str, int]:
    with get_conn() as conn:
        rows = conn.execute("SELECT status, COUNT(*) AS cnt FROM users GROUP BY status").fetchall()
    counts = {r["status"]: r["cnt"] for r in rows}
    return {
        "PENDING": counts.get("PENDING", 0),
        "ACTIVE": counts.get("ACTIVE", 0),
        "REJECTED": counts.get("REJECTED", 0),
        "DISABLED": counts.get("DISABLED", 0),
        "TOTAL": sum(counts.values()),
    }


def list_users(status: Optional[str] = None) -> List[Dict[str, Any]]:
    sql = "SELECT * FROM users WHERE 1=1"
    params: List[Any] = []
    if status and status != "ALL":
        if status == "INACTIVE":
            sql += " AND status IN ('REJECTED', 'DISABLED')"
        else:
            sql += " AND status = ?"
            params.append(status)
    sql += " ORDER BY CASE status WHEN 'PENDING' THEN 0 WHEN 'ACTIVE' THEN 1 ELSE 2 END, created_at DESC"
    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
        perms_rows = conn.execute(
            """
            SELECT upp.user_id, upp.project_id, upp.is_project_admin, p.name AS project_name, p.enabled AS project_enabled
            FROM user_project_permissions upp
            JOIN projects p ON p.id = upp.project_id
            ORDER BY p.name COLLATE NOCASE ASC
            """
        ).fetchall()

    perms_by_user: Dict[str, List[Dict[str, Any]]] = {}
    for pr in perms_rows:
        perms_by_user.setdefault(pr["user_id"], []).append(
            {
                "project_id": pr["project_id"],
                "project_name": pr["project_name"],
                "project_enabled": bool(pr["project_enabled"]),
                "is_project_admin": bool(pr["is_project_admin"]),
            }
        )

    out = []
    for r in rows:
        u = _public_user_dict(r)
        assert u is not None
        u["projects"] = perms_by_user.get(u["id"], [])
        out.append(u)
    return out


def get_user_project_permissions(user_id: str) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT upp.project_id, upp.is_project_admin, p.name AS project_name,
                   p.description AS project_description, p.enabled AS project_enabled,
                   p.antigravity_project_id
            FROM user_project_permissions upp
            JOIN projects p ON p.id = upp.project_id
            WHERE upp.user_id = ?
            ORDER BY p.name COLLATE NOCASE ASC
            """,
            (user_id,),
        ).fetchall()
    return [
        {
            "id": r["project_id"],
            "project_id": r["project_id"],
            "name": r["project_name"],
            "description": r["project_description"] or "",
            "enabled": bool(r["project_enabled"]),
            "is_project_admin": bool(r["is_project_admin"]),
            "has_agy_binding": bool(r["antigravity_project_id"]),
        }
        for r in rows
    ]


def get_user_project_permission(user_id: str, project_id: str) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT upp.*, p.enabled AS project_enabled
            FROM user_project_permissions upp
            JOIN projects p ON p.id = upp.project_id
            WHERE upp.user_id = ? AND upp.project_id = ?
            """,
            (user_id, project_id),
        ).fetchone()
    return _row_to_dict(row)


def set_user_project_permissions(user_id: str, assignments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Replace a user's project assignments: [{project_id, is_project_admin}]."""
    now = utc_now()
    with get_conn() as conn:
        conn.execute("DELETE FROM user_project_permissions WHERE user_id = ?", (user_id,))
        seen: set[str] = set()
        for item in assignments:
            pid = (item.get("project_id") or "").strip()
            if not pid or pid in seen:
                continue
            seen.add(pid)
            exists = conn.execute("SELECT id FROM projects WHERE id = ?", (pid,)).fetchone()
            if not exists:
                continue
            is_admin = 1 if item.get("is_project_admin") else 0
            conn.execute(
                """
                INSERT INTO user_project_permissions (user_id, project_id, is_project_admin, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (user_id, pid, is_admin, now),
            )
    return get_user_project_permissions(user_id)


def list_projects_for_user(user_id: str) -> List[Dict[str, Any]]:
    """Return only enabled projects explicitly assigned to this user."""
    return [p for p in get_user_project_permissions(user_id) if p["enabled"]]


def list_sessions_for_user(
    user: Dict[str, Any],
    scope: str = "mine",  # "mine" | "managed_all"
    project_id: Optional[str] = None,
    folder_id: Optional[str] = None,
    limit: int = 100,
) -> List[Dict[str, Any]]:
    """ACL-enforced session listing:
    - Regular users only ever see their own sessions within their assigned projects.
    - Project admins can also see all users' sessions within projects where they are project admin.
    """
    uid = user["id"]
    dname = user["display_name"]
    perms = list_projects_for_user(uid)
    assigned_pids = [p["project_id"] for p in perms]
    admin_pids = [p["project_id"] for p in perms if p["is_project_admin"]]

    if not assigned_pids:
        return []

    if project_id:
        if project_id not in assigned_pids:
            return []
        target_assigned = [project_id]
        target_admin = [project_id] if project_id in admin_pids else []
    else:
        target_assigned = assigned_pids
        target_admin = admin_pids

    assigned_ph = ",".join("?" for _ in target_assigned)
    params: List[Any] = []

    if scope == "managed_all" and target_admin:
        admin_ph = ",".join("?" for _ in target_admin)
        visibility_sql = f"""
            (
                (s.project_id IN ({assigned_ph}) AND (s.user_id = ? OR (s.user_id = '' AND s.requester_name = ?)))
                OR
                (s.project_id IN ({admin_ph}))
            )
        """
        params.extend(target_assigned)
        params.extend([uid, dname])
        params.extend(target_admin)
    else:
        visibility_sql = f"""
            (s.project_id IN ({assigned_ph}) AND (s.user_id = ? OR (s.user_id = '' AND s.requester_name = ?)))
        """
        params.extend(target_assigned)
        params.extend([uid, dname])

    sql = f"""
        SELECT s.*, p.name AS project_name,
               COALESCE(f.name, '') AS folder_name,
               (SELECT status FROM change_requests cr WHERE cr.session_id = s.id ORDER BY cr.id DESC LIMIT 1) AS latest_request_status,
               (SELECT id FROM change_requests cr WHERE cr.session_id = s.id ORDER BY cr.id DESC LIMIT 1) AS latest_request_id,
               (SELECT reject_reason FROM change_requests cr WHERE cr.session_id = s.id ORDER BY cr.id DESC LIMIT 1) AS latest_reject_reason
        FROM chat_sessions s
        JOIN projects p ON p.id = s.project_id
        LEFT JOIN requirement_folders f ON f.id = s.folder_id
        WHERE {visibility_sql}
    """
    if folder_id is not None and folder_id != "ALL":
        if folder_id == "UNFILED":
            sql += " AND (s.folder_id IS NULL OR s.folder_id = '')"
        else:
            sql += " AND s.folder_id = ?"
            params.append(folder_id)

    sql += " ORDER BY s.updated_at DESC LIMIT ?"
    params.append(limit)

    admin_set = set(admin_pids)
    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()

    out = []
    for r in rows:
        d = dict(r)
        is_owner = (d.get("user_id") == uid) or (not d.get("user_id") and d.get("requester_name") == dname)
        d["is_owner"] = is_owner
        d["is_project_admin"] = d["project_id"] in admin_set
        out.append(d)
    return out


# ---------------- Project Custom Skills ----------------

def _slugify_skill_name(name: str, fallback: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", (name or "").strip()).strip("-").lower()
    return slug[:48] if slug else fallback[:16]


def _sync_project_skill_file(skill: Dict[str, Any]) -> str:
    proj_dir = SKILLS_DIR / skill["project_id"]
    slug = _slugify_skill_name(skill["name"], skill["id"])
    skill_dir = proj_dir / f"{slug}-{skill['id'][:8]}"
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_file = skill_dir / "SKILL.md"
    desc_safe = (skill.get("description") or skill["name"]).replace("\n", " ").strip()
    md = (
        f"---\n"
        f"name: {skill['name']}\n"
        f"description: {desc_safe}\n"
        f"---\n\n"
        f"{(skill.get('content') or '').strip()}\n"
    )
    skill_file.write_text(md, encoding="utf-8")
    return str(skill_file.resolve())


def list_project_skills(project_id: str, enabled_only: bool = False) -> List[Dict[str, Any]]:
    sql = "SELECT * FROM project_skills WHERE project_id = ?"
    params: List[Any] = [project_id]
    if enabled_only:
        sql += " AND enabled = 1"
    sql += " ORDER BY enabled DESC, updated_at DESC"
    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["enabled"] = bool(d.get("enabled"))
        out.append(d)
    return out


def get_project_skill(skill_id: str) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM project_skills WHERE id = ?", (skill_id,)).fetchone()
    if row is None:
        return None
    d = dict(row)
    d["enabled"] = bool(d.get("enabled"))
    return d


def create_project_skill(
    project_id: str,
    name: str,
    description: str = "",
    content: str = "",
    stages: str = "ALL",
    enabled: bool = True,
) -> Dict[str, Any]:
    sid = str(uuid.uuid4())
    now = utc_now()
    eff_stages = stages if stages in ("ALL", "PLAN", "EXEC", "RELEASE") else "ALL"
    draft = {
        "id": sid,
        "project_id": project_id,
        "name": name.strip(),
        "description": description.strip(),
        "content": content.strip(),
    }
    fpath = _sync_project_skill_file(draft)
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO project_skills (id, project_id, name, description, content, stages, enabled, file_path, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (sid, project_id, draft["name"], draft["description"], draft["content"], eff_stages, 1 if enabled else 0, fpath, now, now),
        )
    return get_project_skill(sid)  # type: ignore


def update_project_skill(skill_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
    existing = get_project_skill(skill_id)
    if not existing:
        return None
    allowed = {"name", "description", "content", "stages", "enabled"}
    updated_data = dict(existing)
    sets = []
    vals: List[Any] = []
    for k, v in fields.items():
        if k not in allowed:
            continue
        if k == "enabled":
            sets.append("enabled = ?")
            vals.append(1 if v else 0)
            updated_data[k] = bool(v)
        elif k == "stages":
            eff = v if v in ("ALL", "PLAN", "EXEC", "RELEASE") else "ALL"
            sets.append("stages = ?")
            vals.append(eff)
            updated_data[k] = eff
        else:
            sval = v.strip() if isinstance(v, str) else v
            sets.append(f"{k} = ?")
            vals.append(sval)
            updated_data[k] = sval
    if not sets:
        return existing
    # Re-sync SKILL.md on disk
    old_path = existing.get("file_path") or ""
    new_path = _sync_project_skill_file(updated_data)
    if old_path and old_path != new_path:
        try:
            old_dir = Path(old_path).parent
            if old_dir.exists() and SKILLS_DIR in old_dir.parents:
                shutil.rmtree(old_dir, ignore_errors=True)
        except Exception:
            pass
    sets.append("file_path = ?")
    vals.append(new_path)
    sets.append("updated_at = ?")
    vals.append(utc_now())
    vals.append(skill_id)
    with get_conn() as conn:
        conn.execute(f"UPDATE project_skills SET {', '.join(sets)} WHERE id = ?", vals)
    return get_project_skill(skill_id)


def delete_project_skill(skill_id: str) -> bool:
    existing = get_project_skill(skill_id)
    if not existing:
        return False
    fpath = existing.get("file_path") or ""
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM project_skills WHERE id = ?", (skill_id,))
    if fpath:
        try:
            sdir = Path(fpath).parent
            if sdir.exists() and SKILLS_DIR in sdir.parents:
                shutil.rmtree(sdir, ignore_errors=True)
        except Exception:
            pass
    return cur.rowcount > 0


# ---------------- Token Usage Telemetry & Analytics ----------------

def upsert_token_usage(
    stage: str,
    project_id: str = "",
    user_id: str = "",
    requester_name: str = "",
    session_id: str = "",
    request_id: Optional[int] = None,
    folder_id: str = "",
    source_key: str = "",
    conversation_id: str = "",
    model: str = "",
    input_tokens: int = 0,
    cache_read_tokens: int = 0,
    output_tokens: int = 0,
    thinking_tokens: int = 0,
    total_tokens: int = 0,
    turns: int = 1,
    duration_seconds: float = 0.0,
) -> Dict[str, Any]:
    now = utc_now()
    inp = max(0, int(input_tokens or 0))
    crd = max(0, int(cache_read_tokens or 0))
    outp = max(0, int(output_tokens or 0))
    thk = max(0, int(thinking_tokens or 0))
    tot = int(total_tokens or 0)
    if tot <= 0:
        tot = inp + crd + outp
    skey = (source_key or "").strip()

    with get_conn() as conn:
        existing = None
        if skey:
            existing = conn.execute("SELECT id FROM token_usage_logs WHERE source_key = ?", (skey,)).fetchone()
        if existing:
            tid = existing["id"]
            conn.execute(
                """
                UPDATE token_usage_logs
                SET project_id = COALESCE(NULLIF(?, ''), project_id),
                    user_id = COALESCE(NULLIF(?, ''), user_id),
                    requester_name = COALESCE(NULLIF(?, ''), requester_name),
                    session_id = COALESCE(NULLIF(?, ''), session_id),
                    request_id = COALESCE(?, request_id),
                    folder_id = COALESCE(NULLIF(?, ''), folder_id),
                    conversation_id = COALESCE(NULLIF(?, ''), conversation_id),
                    model = COALESCE(NULLIF(?, ''), model),
                    input_tokens = ?,
                    cache_read_tokens = ?,
                    output_tokens = ?,
                    thinking_tokens = ?,
                    total_tokens = ?,
                    turns = ?,
                    duration_seconds = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    project_id,
                    user_id,
                    requester_name,
                    session_id,
                    request_id,
                    folder_id,
                    conversation_id,
                    model,
                    inp,
                    crd,
                    outp,
                    thk,
                    tot,
                    max(1, int(turns or 1)),
                    float(duration_seconds or 0.0),
                    now,
                    tid,
                ),
            )
            row = conn.execute("SELECT * FROM token_usage_logs WHERE id = ?", (tid,)).fetchone()
            return dict(row)

        tid = str(uuid.uuid4())
        conn.execute(
            """
            INSERT INTO token_usage_logs (
                id, project_id, user_id, requester_name, session_id, request_id, folder_id,
                stage, source_key, conversation_id, model,
                input_tokens, cache_read_tokens, output_tokens, thinking_tokens, total_tokens,
                turns, duration_seconds, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tid,
                project_id or "",
                user_id or "",
                requester_name or "",
                session_id or "",
                request_id,
                folder_id or "",
                stage,
                skey,
                conversation_id or "",
                model or "",
                inp,
                crd,
                outp,
                thk,
                tot,
                max(1, int(turns or 1)),
                float(duration_seconds or 0.0),
                now,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM token_usage_logs WHERE id = ?", (tid,)).fetchone()
        return dict(row)


def link_session_tokens_to_request(session_id: str, request_id: int, folder_id: str = "") -> None:
    if not session_id or not request_id:
        return
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE token_usage_logs
            SET request_id = ?, folder_id = CASE WHEN ? != '' THEN ? ELSE folder_id END, updated_at = ?
            WHERE session_id = ? AND request_id IS NULL
            """,
            (request_id, folder_id or "", folder_id or "", utc_now(), session_id),
        )


def _calc_cache_rate(inp: int, crd: int) -> float:
    denom = inp + crd
    if denom <= 0:
        return 0.0
    return round((crd / denom) * 100.0, 1)


def get_request_token_summary(request_id: int, session_id: str = "") -> Dict[str, Any]:
    with get_conn() as conn:
        if session_id:
            rows = conn.execute(
                """
                SELECT * FROM token_usage_logs
                WHERE request_id = ? OR (session_id = ? AND stage = 'USER_PLAN')
                ORDER BY created_at ASC
                """,
                (request_id, session_id),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM token_usage_logs WHERE request_id = ? ORDER BY created_at ASC",
                (request_id,),
            ).fetchall()

    stages: Dict[str, Dict[str, Any]] = {}
    for st in ("USER_PLAN", "ADMIN_REFINE", "DESKTOP_EXEC"):
        stages[st] = {
            "input_tokens": 0,
            "cache_read_tokens": 0,
            "output_tokens": 0,
            "thinking_tokens": 0,
            "total_tokens": 0,
            "turns": 0,
            "duration_seconds": 0.0,
            "calls": 0,
            "models": [],
        }

    tot_in = tot_crd = tot_out = tot_thk = tot_all = tot_turns = 0
    tot_dur = 0.0
    all_models: List[str] = []

    for r in rows:
        st = r["stage"]
        if st not in stages:
            continue
        b = stages[st]
        b["input_tokens"] += int(r["input_tokens"] or 0)
        b["cache_read_tokens"] += int(r["cache_read_tokens"] or 0)
        b["output_tokens"] += int(r["output_tokens"] or 0)
        b["thinking_tokens"] += int(r["thinking_tokens"] or 0)
        b["total_tokens"] += int(r["total_tokens"] or 0)
        b["turns"] += int(r["turns"] or 0)
        b["duration_seconds"] = round(b["duration_seconds"] + float(r["duration_seconds"] or 0.0), 1)
        b["calls"] += 1
        m = (r["model"] or "").strip()
        if m and m not in b["models"]:
            b["models"].append(m)
        if m and m not in all_models:
            all_models.append(m)

        tot_in += int(r["input_tokens"] or 0)
        tot_crd += int(r["cache_read_tokens"] or 0)
        tot_out += int(r["output_tokens"] or 0)
        tot_thk += int(r["thinking_tokens"] or 0)
        tot_all += int(r["total_tokens"] or 0)
        tot_turns += int(r["turns"] or 0)
        tot_dur += float(r["duration_seconds"] or 0.0)

    for b in stages.values():
        b["cache_hit_rate"] = _calc_cache_rate(b["input_tokens"], b["cache_read_tokens"])

    return {
        "total_tokens": tot_all,
        "input_tokens": tot_in,
        "cache_read_tokens": tot_crd,
        "output_tokens": tot_out,
        "thinking_tokens": tot_thk,
        "turns": tot_turns,
        "duration_seconds": round(tot_dur, 1),
        "cache_hit_rate": _calc_cache_rate(tot_in, tot_crd),
        "models": all_models,
        "by_stage": stages,
        "records_count": len(rows),
    }


def get_token_analytics(days: int = 30, project_id: str = "") -> Dict[str, Any]:
    where = ["1=1"]
    params: List[Any] = []
    if days and days > 0:
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        where.append("t.created_at >= ?")
        params.append(since)
    if project_id:
        where.append("t.project_id = ?")
        params.append(project_id)
    where_sql = " AND ".join(where)

    with get_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT t.*,
                   COALESCE(p.name, '未绑定项目') AS project_name,
                   COALESCE(cr.title, cs.title, '') AS item_title,
                   COALESCE(cr.req_type, '仅方案探讨') AS req_type,
                   COALESCE(cr.status, cs.status, '') AS item_status
            FROM token_usage_logs t
            LEFT JOIN projects p ON p.id = t.project_id
            LEFT JOIN change_requests cr ON cr.id = t.request_id
            LEFT JOIN chat_sessions cs ON cs.id = t.session_id
            WHERE {where_sql}
            ORDER BY t.created_at DESC
            """,
            params,
        ).fetchall()

        projects_meta = {p["id"]: p for p in list_projects(enabled_only=False)}

    ov_in = ov_crd = ov_out = ov_thk = ov_tot = ov_turns = 0
    ov_dur = 0.0
    stage_totals = {
        "USER_PLAN": {"total_tokens": 0, "input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0, "calls": 0, "duration_seconds": 0.0},
        "ADMIN_REFINE": {"total_tokens": 0, "input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0, "calls": 0, "duration_seconds": 0.0},
        "DESKTOP_EXEC": {"total_tokens": 0, "input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0, "calls": 0, "duration_seconds": 0.0},
    }

    by_proj: Dict[str, Dict[str, Any]] = {}
    by_user: Dict[str, Dict[str, Any]] = {}
    by_model: Dict[str, Dict[str, Any]] = {}
    by_type: Dict[str, Dict[str, Any]] = {}
    by_item: Dict[str, Dict[str, Any]] = {}
    distinct_reqs: set[int] = set()

    for r in rows:
        inp = int(r["input_tokens"] or 0)
        crd = int(r["cache_read_tokens"] or 0)
        outp = int(r["output_tokens"] or 0)
        thk = int(r["thinking_tokens"] or 0)
        tot = int(r["total_tokens"] or 0)
        turns = int(r["turns"] or 0)
        dur = float(r["duration_seconds"] or 0.0)
        st = r["stage"]

        ov_in += inp
        ov_crd += crd
        ov_out += outp
        ov_thk += thk
        ov_tot += tot
        ov_turns += turns
        ov_dur += dur

        if st in stage_totals:
            sb = stage_totals[st]
            sb["total_tokens"] += tot
            sb["input_tokens"] += inp
            sb["cache_read_tokens"] += crd
            sb["output_tokens"] += outp
            sb["calls"] += 1
            sb["duration_seconds"] = round(sb["duration_seconds"] + dur, 1)

        if r["request_id"]:
            distinct_reqs.add(int(r["request_id"]))

        # By project
        pid = r["project_id"] or "_none"
        pm = projects_meta.get(pid)
        pb = by_proj.setdefault(
            pid,
            {
                "project_id": "" if pid == "_none" else pid,
                "project_name": r["project_name"] or "未绑定项目",
                "has_custom_prompt": bool(pm and pm.get("has_custom_prompt")),
                "skill_count": int(pm.get("skill_count") or 0) if pm else 0,
                "user_plan_tokens": 0,
                "admin_refine_tokens": 0,
                "desktop_exec_tokens": 0,
                "input_tokens": 0,
                "cache_read_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "calls": 0,
                "request_ids": set(),
            },
        )
        if st == "USER_PLAN":
            pb["user_plan_tokens"] += tot
        elif st == "ADMIN_REFINE":
            pb["admin_refine_tokens"] += tot
        elif st == "DESKTOP_EXEC":
            pb["desktop_exec_tokens"] += tot
        pb["input_tokens"] += inp
        pb["cache_read_tokens"] += crd
        pb["output_tokens"] += outp
        pb["total_tokens"] += tot
        pb["calls"] += 1
        if r["request_id"]:
            pb["request_ids"].add(int(r["request_id"]))

        # By user
        ukey = (r["requester_name"] or "未知用户").strip()
        ub = by_user.setdefault(
            ukey,
            {
                "requester_name": ukey,
                "user_plan_tokens": 0,
                "admin_refine_tokens": 0,
                "desktop_exec_tokens": 0,
                "input_tokens": 0,
                "cache_read_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "calls": 0,
            },
        )
        if st == "USER_PLAN":
            ub["user_plan_tokens"] += tot
        elif st == "ADMIN_REFINE":
            ub["admin_refine_tokens"] += tot
        elif st == "DESKTOP_EXEC":
            ub["desktop_exec_tokens"] += tot
        ub["input_tokens"] += inp
        ub["cache_read_tokens"] += crd
        ub["output_tokens"] += outp
        ub["total_tokens"] += tot
        ub["calls"] += 1

        # By model
        mkey = (r["model"] or "默认/未标注").strip()
        mb = by_model.setdefault(
            mkey,
            {
                "model": mkey,
                "input_tokens": 0,
                "cache_read_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "calls": 0,
                "turns": 0,
            },
        )
        mb["input_tokens"] += inp
        mb["cache_read_tokens"] += crd
        mb["output_tokens"] += outp
        mb["total_tokens"] += tot
        mb["calls"] += 1
        mb["turns"] += turns

        # By req_type
        tkey = r["req_type"] or "仅方案探讨"
        tb = by_type.setdefault(
            tkey,
            {
                "req_type": tkey,
                "total_tokens": 0,
                "input_tokens": 0,
                "cache_read_tokens": 0,
                "output_tokens": 0,
                "calls": 0,
            },
        )
        tb["total_tokens"] += tot
        tb["input_tokens"] += inp
        tb["cache_read_tokens"] += crd
        tb["output_tokens"] += outp
        tb["calls"] += 1

        # By request or session item
        ikey = f"req:{r['request_id']}" if r["request_id"] else f"sess:{r['session_id']}"
        ib = by_item.setdefault(
            ikey,
            {
                "request_id": r["request_id"],
                "session_id": r["session_id"],
                "project_id": r["project_id"],
                "project_name": r["project_name"],
                "requester_name": ukey,
                "title": r["item_title"] or "(未命名需求)",
                "req_type": tkey,
                "status": r["item_status"],
                "user_plan_tokens": 0,
                "admin_refine_tokens": 0,
                "desktop_exec_tokens": 0,
                "input_tokens": 0,
                "cache_read_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "turns": 0,
                "duration_seconds": 0.0,
                "models": [],
                "latest_at": r["created_at"],
            },
        )
        if st == "USER_PLAN":
            ib["user_plan_tokens"] += tot
        elif st == "ADMIN_REFINE":
            ib["admin_refine_tokens"] += tot
        elif st == "DESKTOP_EXEC":
            ib["desktop_exec_tokens"] += tot
        ib["input_tokens"] += inp
        ib["cache_read_tokens"] += crd
        ib["output_tokens"] += outp
        ib["total_tokens"] += tot
        ib["turns"] += turns
        ib["duration_seconds"] = round(ib["duration_seconds"] + dur, 1)
        if mkey and mkey not in ib["models"]:
            ib["models"].append(mkey)
        if r["created_at"] > ib["latest_at"]:
            ib["latest_at"] = r["created_at"]

    proj_list = []
    for p in by_proj.values():
        rcnt = len(p.pop("request_ids"))
        p["request_count"] = rcnt
        p["avg_per_request"] = round(p["total_tokens"] / rcnt) if rcnt else p["total_tokens"]
        p["cache_hit_rate"] = _calc_cache_rate(p["input_tokens"], p["cache_read_tokens"])
        proj_list.append(p)
    proj_list.sort(key=lambda x: x["total_tokens"], reverse=True)

    user_list = []
    for u in by_user.values():
        u["cache_hit_rate"] = _calc_cache_rate(u["input_tokens"], u["cache_read_tokens"])
        user_list.append(u)
    user_list.sort(key=lambda x: x["total_tokens"], reverse=True)

    model_list = []
    for m in by_model.values():
        m["cache_hit_rate"] = _calc_cache_rate(m["input_tokens"], m["cache_read_tokens"])
        model_list.append(m)
    model_list.sort(key=lambda x: x["total_tokens"], reverse=True)

    type_list = sorted(by_type.values(), key=lambda x: x["total_tokens"], reverse=True)

    item_list = []
    for it in by_item.values():
        it["cache_hit_rate"] = _calc_cache_rate(it["input_tokens"], it["cache_read_tokens"])
        item_list.append(it)
    item_list.sort(key=lambda x: x["total_tokens"], reverse=True)

    item_count = len(item_list)
    return {
        "overview": {
            "total_tokens": ov_tot,
            "input_tokens": ov_in,
            "cache_read_tokens": ov_crd,
            "output_tokens": ov_out,
            "thinking_tokens": ov_thk,
            "turns": ov_turns,
            "calls": len(rows),
            "duration_seconds": round(ov_dur, 1),
            "cache_hit_rate": _calc_cache_rate(ov_in, ov_crd),
            "item_count": item_count,
            "request_count": len(distinct_reqs),
            "avg_per_item": round(ov_tot / item_count) if item_count else 0,
            "by_stage": stage_totals,
        },
        "by_project": proj_list,
        "by_user": user_list,
        "by_model": model_list,
        "by_req_type": type_list,
        "top_items": item_list[:40],
    }


def export_token_usage_csv(days: int = 30, project_id: str = "") -> str:
    where = ["1=1"]
    params: List[Any] = []
    if days and days > 0:
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        where.append("t.created_at >= ?")
        params.append(since)
    if project_id:
        where.append("t.project_id = ?")
        params.append(project_id)
    where_sql = " AND ".join(where)

    with get_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT t.created_at, COALESCE(p.name, '') AS project_name, t.requester_name,
                   t.request_id, COALESCE(cr.title, cs.title, '') AS title,
                   COALESCE(cr.req_type, '仅方案探讨') AS req_type,
                   t.stage, t.model, t.turns, t.duration_seconds,
                   t.input_tokens, t.cache_read_tokens, t.output_tokens, t.thinking_tokens, t.total_tokens,
                   t.conversation_id
            FROM token_usage_logs t
            LEFT JOIN projects p ON p.id = t.project_id
            LEFT JOIN change_requests cr ON cr.id = t.request_id
            LEFT JOIN chat_sessions cs ON cs.id = t.session_id
            WHERE {where_sql}
            ORDER BY t.created_at DESC
            """,
            params,
        ).fetchall()

    buf = io.StringIO()
    buf.write("\ufeff")  # UTF-8 BOM for Excel
    writer = csv.writer(buf)
    writer.writerow([
        "时间(UTC)", "项目", "用户", "需求单ID", "需求标题", "需求类型",
        "阶段", "模型", "轮次", "耗时(秒)",
        "非缓存输入Tokens", "缓存读取Tokens", "输出Tokens", "思考Tokens", "总Tokens", "会话ID",
    ])
    stage_label = {
        "USER_PLAN": "阶段1A-用户方案探讨",
        "ADMIN_REFINE": "阶段1B-管理员技术深化",
        "DESKTOP_EXEC": "阶段2-桌面端代码实施",
    }
    for r in rows:
        writer.writerow([
            r["created_at"],
            r["project_name"],
            r["requester_name"],
            r["request_id"] or "",
            r["title"],
            r["req_type"],
            stage_label.get(r["stage"], r["stage"]),
            r["model"],
            r["turns"],
            round(float(r["duration_seconds"] or 0.0), 1),
            r["input_tokens"],
            r["cache_read_tokens"],
            r["output_tokens"],
            r["thinking_tokens"],
            r["total_tokens"],
            r["conversation_id"],
        ])
    return buf.getvalue()


def get_project_model_token_stats(project_id: str) -> List[Dict[str, Any]]:
    """Return historical average DESKTOP_EXEC tokens per model for a given project."""
    if not project_id:
        return []
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT model,
                   COUNT(*) AS cnt,
                   ROUND(AVG(total_tokens)) AS avg_tokens,
                   ROUND(AVG(turns), 1) AS avg_turns
            FROM token_usage_logs
            WHERE project_id = ? AND stage = 'DESKTOP_EXEC' AND model != ''
            GROUP BY model
            ORDER BY cnt DESC, avg_tokens ASC
            LIMIT 6
            """,
            (project_id,),
        ).fetchall()
    return [
        {
            "model": r["model"],
            "count": int(r["cnt"] or 0),
            "avg_tokens": int(r["avg_tokens"] or 0),
            "avg_turns": float(r["avg_turns"] or 0.0),
        }
        for r in rows
    ]


# ---------------- Version / Release Management ----------------

def list_releases(project_id: Optional[str] = None, status: Optional[str] = None) -> List[Dict[str, Any]]:
    sql = """
        SELECT r.*,
               p.name AS project_name,
               p.local_path AS project_path,
               p.antigravity_project_id AS agy_project_id,
               (SELECT COUNT(*) FROM change_requests cr WHERE cr.release_id = r.id) AS total_requests,
               (SELECT COUNT(*) FROM change_requests cr WHERE cr.release_id = r.id AND cr.status = 'COMPLETED') AS completed_requests
        FROM releases r
        JOIN projects p ON p.id = r.project_id
        WHERE 1=1
    """
    params: List[Any] = []
    if project_id:
        sql += " AND r.project_id = ?"
        params.append(project_id)
    if status and status != "ALL":
        sql += " AND r.status = ?"
        params.append(status)
    sql += " ORDER BY CASE r.status WHEN 'READY' THEN 0 WHEN 'PLANNING' THEN 1 ELSE 2 END, r.created_at DESC"
    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def get_release(release_id: str) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT r.*,
                   p.name AS project_name,
                   p.local_path AS project_path,
                   p.antigravity_project_id AS agy_project_id,
                   (SELECT COUNT(*) FROM change_requests cr WHERE cr.release_id = r.id) AS total_requests,
                   (SELECT COUNT(*) FROM change_requests cr WHERE cr.release_id = r.id AND cr.status = 'COMPLETED') AS completed_requests
            FROM releases r
            JOIN projects p ON p.id = r.project_id
            WHERE r.id = ?
            """,
            (release_id,),
        ).fetchone()
    return _row_to_dict(row)


def list_release_requests(release_id: str) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT cr.*, p.name AS project_name, p.local_path AS project_path,
                   COALESCE(f.name, '') AS folder_name
            FROM change_requests cr
            JOIN projects p ON p.id = cr.project_id
            LEFT JOIN requirement_folders f ON f.id = cr.folder_id
            WHERE cr.release_id = ?
            ORDER BY cr.id ASC
            """,
            (release_id,),
        ).fetchall()
    return [_hydrate_request(dict(r)) for r in rows]  # type: ignore


def list_candidate_requests_for_release(project_id: str, include_release_id: str = "") -> List[Dict[str, Any]]:
    """Return requests in project_id that are unassigned to any release (or belong to include_release_id)."""
    sql = """
        SELECT cr.*, p.name AS project_name, COALESCE(f.name, '') AS folder_name
        FROM change_requests cr
        JOIN projects p ON p.id = cr.project_id
        LEFT JOIN requirement_folders f ON f.id = cr.folder_id
        WHERE cr.project_id = ? AND cr.status != 'REJECTED'
    """
    params: List[Any] = [project_id]
    if include_release_id:
        sql += " AND (cr.release_id = '' OR cr.release_id IS NULL OR cr.release_id = ?)"
        params.append(include_release_id)
    else:
        sql += " AND (cr.release_id = '' OR cr.release_id IS NULL)"
    sql += " ORDER BY CASE cr.status WHEN 'COMPLETED' THEN 0 WHEN 'READY_FOR_ACCEPTANCE' THEN 1 ELSE 2 END, cr.id DESC"
    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [_hydrate_request(dict(r)) for r in rows]  # type: ignore


def create_release(
    project_id: str,
    version: str,
    title: str = "",
    description: str = "",
    status: str = "PLANNING",
    artifact_path: str = "",
    request_ids: Optional[List[int]] = None,
) -> Dict[str, Any]:
    rid = str(uuid.uuid4())
    now = utc_now()
    eff_status = status if status in ("PLANNING", "READY", "RELEASED") else "PLANNING"
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO releases (
                id, project_id, version, title, description, status, artifact_path,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (rid, project_id, version.strip(), title.strip(), description.strip(), eff_status, artifact_path.strip(), now, now),
        )
        if request_ids:
            for req_id in request_ids:
                conn.execute(
                    "UPDATE change_requests SET release_id = ?, updated_at = ? WHERE id = ? AND project_id = ?",
                    (rid, now, int(req_id), project_id),
                )
    return get_release(rid)  # type: ignore


def update_release(release_id: str, request_ids: Optional[List[int]] = None, **fields: Any) -> Optional[Dict[str, Any]]:
    existing = get_release(release_id)
    if not existing:
        return None
    allowed = {
        "version",
        "title",
        "description",
        "status",
        "artifact_path",
        "git_branch",
        "git_commit",
        "git_tag",
        "pack_prompt",
        "agy_conversation_id",
        "agy_run_state",
        "released_at",
    }
    sets = []
    vals: List[Any] = []
    for k, v in fields.items():
        if k in allowed:
            sets.append(f"{k} = ?")
            vals.append(v.strip() if isinstance(v, str) else v)
    now = utc_now()
    with get_conn() as conn:
        if sets:
            sets.append("updated_at = ?")
            vals.append(now)
            vals.append(release_id)
            conn.execute(f"UPDATE releases SET {', '.join(sets)} WHERE id = ?", vals)
        if request_ids is not None:
            conn.execute("UPDATE change_requests SET release_id = '' WHERE release_id = ?", (release_id,))
            for req_id in request_ids:
                conn.execute(
                    "UPDATE change_requests SET release_id = ?, updated_at = ? WHERE id = ? AND project_id = ?",
                    (release_id, now, int(req_id), existing["project_id"]),
                )
            conn.execute("UPDATE releases SET updated_at = ? WHERE id = ?", (now, release_id))
    return get_release(release_id)


def delete_release(release_id: str) -> bool:
    with get_conn() as conn:
        conn.execute("UPDATE change_requests SET release_id = '' WHERE release_id = ?", (release_id,))
        cur = conn.execute("DELETE FROM releases WHERE id = ?", (release_id,))
        return cur.rowcount > 0


def suggest_next_version(project_id: str, requests: List[Dict[str, Any]]) -> Dict[str, str]:
    """Suggest next semantic version based on latest release in project + request types (Bug-only -> Patch +1, Feature -> Minor +1)."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT version FROM releases WHERE project_id = ? ORDER BY created_at DESC LIMIT 1",
            (project_id,),
        ).fetchone()
    last_ver = (row["version"] or "").strip() if row else ""
    m = re.match(r"^(v?)(\d+)\.(\d+)\.(\d+)(.*)$", last_ver, re.IGNORECASE)
    types = {(r.get("req_type") or "").strip() for r in (requests or [])}
    has_feature = "新增功能" in types
    only_bug = bool(types) and types.issubset({"Bug修复"})

    if not m:
        return {
            "last_version": last_ver or "无",
            "suggested_version": "v1.0.1" if only_bug else "v1.0.0",
            "reason": "项目首个记录版本" if not last_ver else f"上一版本 {last_ver} 非标准 X.Y.Z 格式，已提供默认建议",
        }

    prefix, maj, mino, pat = m.group(1) or "v", int(m.group(2)), int(m.group(3)), int(m.group(4))
    if has_feature:
        nxt = f"{prefix}{maj}.{mino + 1}.0"
        reason = f"包含「新增功能」，建议基于 {last_ver} 次版本号 Minor +1 → {nxt}"
    elif only_bug:
        nxt = f"{prefix}{maj}.{mino}.{pat + 1}"
        reason = f"仅包含「Bug修复」，建议基于 {last_ver} 修订号 Patch +1 → {nxt}"
    else:
        nxt = f"{prefix}{maj}.{mino}.{pat + 1}"
        reason = f"常规优化/修改，建议基于 {last_ver} 修订号 Patch +1 → {nxt}"
    return {
        "last_version": last_ver,
        "suggested_version": nxt,
        "reason": reason,
    }


def get_release_token_total(requests: List[Dict[str, Any]]) -> int:
    total = 0
    for r in requests:
        ts = get_request_token_summary(r["id"], r.get("session_id") or "")
        total += int(ts.get("total_tokens") or 0)
    return total


def generate_release_notes(
    release: Dict[str, Any],
    requests: List[Dict[str, Any]],
    total_tokens: int = 0,
) -> Dict[str, str]:
    """Generate both User/QA-facing Release Notes and Developer Archive Release Notes in Markdown."""
    ver = release["version"]
    proj = release.get("project_name") or ""
    rel_date = (release.get("released_at") or utc_now())[:10]
    title = release.get("title") or f"{proj} {ver} 版本发布"

    groups_order = [
        ("新增功能", "✨ 新增功能"),
        ("Bug修复", "🐛 问题修复"),
        ("界面优化", "🎨 界面与体验优化"),
        ("功能修改", "🔧 功能调整"),
        ("性能/重构", "⚡ 性能与架构优化"),
    ]
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for r in requests:
        t = (r.get("req_type") or "功能修改").strip()
        grouped.setdefault(t, []).append(r)

    # 1. User/QA-facing notes
    u_lines = [
        f"# {proj} {ver} 更新说明",
        "",
        f"- **发布日期**：{rel_date}",
    ]
    if release.get("title"):
        u_lines.append(f"- **版本主题**：{release['title']}")
    if release.get("artifact_path"):
        u_lines.append(f"- **安装包/产物**：`{release['artifact_path']}`")
    if release.get("description"):
        u_lines.extend(["", release["description"].strip()])
    u_lines.append("")

    used_types: set[str] = set()
    for key, heading in groups_order:
        items = grouped.get(key) or []
        if not items:
            continue
        used_types.add(key)
        u_lines.append(f"## {heading}")
        for it in items:
            jira_tag = f" [`{it['jira_key']}`]" if it.get("jira_key") else ""
            note = f"（{it['complete_note']}）" if (it.get("complete_note") or "").strip() else ""
            u_lines.append(f"- {it['title']}{jira_tag}{note}")
        u_lines.append("")

    for key, items in grouped.items():
        if key in used_types:
            continue
        u_lines.append(f"## 📌 {key}")
        for it in items:
            jira_tag = f" [`{it['jira_key']}`]" if it.get("jira_key") else ""
            u_lines.append(f"- {it['title']}{jira_tag}")
        u_lines.append("")

    # 2. Developer Archive notes
    d_lines = [
        f"# {title}（研发归档版）",
        "",
        f"- **项目**：{proj}（`{release.get('project_path') or ''}`）",
        f"- **版本号**：`{ver}` | **状态**：{release.get('status')} | **日期**：{rel_date}",
        f"- **Git 信息**：分支 `{release.get('git_branch') or '-'}` | Commit `{release.get('git_commit') or '-'}` | Tag `{release.get('git_tag') or '-'}`",
        f"- **包含需求数**：{len(requests)} 条 | **累计 AI Token 消耗**：{total_tokens:,}",
    ]
    if release.get("artifact_path"):
        d_lines.append(f"- **产物路径**：`{release['artifact_path']}`")
    d_lines.extend([
        "",
        "## 需求变更明细表",
        "",
        "| 需求单 | 类型 | Jira | 提报人 | 状态 | 标题 | 验收/改动摘要 |",
        "|---|---|---|---|---|---|---|",
    ])
    for it in requests:
        jira_s = it.get("jira_key") or "-"
        summ = (it.get("complete_note") or it.get("agy_summary") or "-").replace("\n", " ").replace("|", "/")[:120]
        title_clean = (it.get("title") or "").replace("|", "/")
        d_lines.append(f"| #{it['id']} | {it.get('req_type') or '-'} | {jira_s} | {it.get('requester_name') or '-'} | {it.get('status') or '-'} | {title_clean} | {summ} |")
    d_lines.append("")

    return {
        "user_notes": "\n".join(u_lines).strip(),
        "dev_notes": "\n".join(d_lines).strip(),
    }


def list_running_requests_for_project(project_id: str, exclude_req_id: Optional[int] = None) -> List[Dict[str, Any]]:
    sql = """
        SELECT id, title, status, git_mode, git_branch, git_worktree_path
        FROM change_requests
        WHERE project_id = ? AND status IN ('DISPATCHED', 'RUNNING')
    """
    params: List[Any] = [project_id]
    if exclude_req_id is not None:
        sql += " AND id != ?"
        params.append(exclude_req_id)
    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]
