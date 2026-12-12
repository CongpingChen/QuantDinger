"""Workspace tenancy indirection.

Multiple login identities (users) can belong to one workspace.  Domain data
stays keyed by the workspace owner's ``user_id``; this module resolves a login
identity to that owner so the existing per-user queries become workspace-wide
without adding a ``workspace_id`` column to every table.

Resolution is deliberately fail-safe: a missing table, a query error, a
disabled/deleted owner, or any unexpected mapping problem returns the caller's
own id so authentication never fails because of workspace bookkeeping.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Dict, List, Optional

from app.utils.db import get_db_connection
from app.utils.logger import get_logger

logger = get_logger(__name__)

WORKSPACE_ROLES = frozenset({"owner", "admin", "member"})

_WORKSPACE_DDL = """
CREATE TABLE IF NOT EXISTS qd_workspaces (
    id SERIAL PRIMARY KEY,
    owner_user_id INTEGER NOT NULL UNIQUE REFERENCES qd_users(id) ON DELETE CASCADE,
    name VARCHAR(120) NOT NULL DEFAULT '',
    created_at TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS qd_workspace_members (
    id SERIAL PRIMARY KEY,
    workspace_id INTEGER NOT NULL REFERENCES qd_workspaces(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL UNIQUE REFERENCES qd_users(id) ON DELETE CASCADE,
    role VARCHAR(20) NOT NULL DEFAULT 'member'
        CHECK (role IN ('owner', 'admin', 'member')),
    created_at TIMESTAMP NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_workspace_members_workspace
    ON qd_workspace_members(workspace_id);
"""

_schema_ready = False
_schema_failed_until = 0.0
_schema_lock = threading.Lock()

_cache: Dict[int, tuple[float, int]] = {}
_cache_lock = threading.Lock()


def _cache_ttl_sec() -> float:
    try:
        return max(0.0, float(os.getenv("WORKSPACE_OWNER_CACHE_TTL_SEC", "60")))
    except (TypeError, ValueError):
        return 60.0


def _schema_retry_sec() -> float:
    try:
        return max(1.0, float(os.getenv("WORKSPACE_SCHEMA_RETRY_SEC", "30")))
    except (TypeError, ValueError):
        return 30.0


def ensure_workspace_schema() -> bool:
    """Create the workspace tables on demand for in-place installations.

    The canonical DDL also lives in ``migrations/20261205_workspaces.sql`` and
    is applied by the bootstrap runner; this guard only covers deployments that
    started before the migration landed.
    """
    global _schema_ready, _schema_failed_until
    if _schema_ready:
        return True
    with _schema_lock:
        if _schema_ready:
            return True
        if time.monotonic() < _schema_failed_until:
            return False
        try:
            with get_db_connection() as db:
                cur = db.cursor()
                try:
                    for statement in _WORKSPACE_DDL.split(";"):
                        if statement.strip():
                            cur.execute(statement)
                    db.commit()
                finally:
                    cur.close()
            _schema_ready = True
            _schema_failed_until = 0.0
            return True
        except Exception as exc:
            _schema_failed_until = time.monotonic() + _schema_retry_sec()
            logger.warning("workspace schema guard failed: %s", exc)
            return False


def reset_cache() -> None:
    """Clear the owner-resolution cache (tests / membership changes)."""
    with _cache_lock:
        _cache.clear()


def invalidate_cache(user_id: Optional[int] = None) -> None:
    with _cache_lock:
        if user_id is None:
            _cache.clear()
        else:
            _cache.pop(int(user_id), None)


def _lookup_owner(user_id: int) -> int:
    """Return the workspace owner for a member, or the caller when unmapped."""
    with get_db_connection() as db:
        cur = db.cursor()
        try:
            cur.execute(
                """
                SELECT w.owner_user_id
                FROM qd_workspace_members m
                JOIN qd_workspaces w ON w.id = m.workspace_id
                JOIN qd_users u ON u.id = w.owner_user_id
                WHERE m.user_id = ? AND u.status = 'active'
                LIMIT 1
                """,
                (int(user_id),),
            )
            row = cur.fetchone() or {}
        finally:
            cur.close()
    owner_id = int(row.get("owner_user_id") or 0)
    return owner_id if owner_id > 0 else int(user_id)


def tenant_owner_id(user_id: int) -> int:
    """Resolve a login identity to its workspace owner (fail-safe)."""
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return 0
    if uid <= 0:
        return uid

    ttl = _cache_ttl_sec()
    now = time.monotonic()
    if ttl > 0:
        with _cache_lock:
            cached = _cache.get(uid)
        if cached and cached[0] > now:
            return cached[1]

    try:
        if not ensure_workspace_schema():
            return uid
        owner_id = _lookup_owner(uid)
    except Exception as exc:
        logger.warning("workspace owner lookup failed for user %s: %s", uid, exc)
        return uid

    if owner_id <= 0:
        owner_id = uid
    if ttl > 0:
        with _cache_lock:
            _cache[uid] = (now + ttl, owner_id)
    return owner_id


def get_workspace_for_user(user_id: int) -> Optional[Dict[str, Any]]:
    """Return the workspace row a login identity belongs to."""
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return None
    if uid <= 0 or not ensure_workspace_schema():
        return None
    with get_db_connection() as db:
        cur = db.cursor()
        try:
            cur.execute(
                """
                SELECT w.id, w.owner_user_id, w.name, w.created_at, w.updated_at,
                       m.role AS member_role
                FROM qd_workspace_members m
                JOIN qd_workspaces w ON w.id = m.workspace_id
                WHERE m.user_id = ?
                LIMIT 1
                """,
                (uid,),
            )
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            cur.close()


def create_workspace(owner_user_id: int, name: str = "") -> Optional[Dict[str, Any]]:
    """Create or update the workspace owned by ``owner_user_id``."""
    owner_id = int(owner_user_id)
    if owner_id <= 0 or not ensure_workspace_schema():
        return None
    with get_db_connection() as db:
        cur = db.cursor()
        try:
            cur.execute(
                """
                INSERT INTO qd_workspaces (owner_user_id, name)
                VALUES (?, ?)
                ON CONFLICT (owner_user_id)
                DO UPDATE SET name = EXCLUDED.name, updated_at = NOW()
                RETURNING id, owner_user_id, name, created_at, updated_at
                """,
                (owner_id, str(name or "").strip()),
            )
            workspace = dict(cur.fetchone() or {})
            workspace_id = int(workspace.get("id") or 0)
            if workspace_id <= 0:
                db.rollback()
                return None
            cur.execute(
                """
                INSERT INTO qd_workspace_members (workspace_id, user_id, role)
                VALUES (?, ?, 'owner')
                ON CONFLICT (user_id)
                DO UPDATE SET workspace_id = EXCLUDED.workspace_id, role = 'owner'
                """,
                (workspace_id, owner_id),
            )
            db.commit()
            invalidate_cache(owner_id)
            return workspace
        except Exception:
            db.rollback()
            raise
        finally:
            cur.close()


def add_member(workspace_id: int, user_id: int, role: str = "member") -> Optional[Dict[str, Any]]:
    """Add or update a workspace member (idempotent)."""
    normalized_role = str(role or "member").strip().lower()
    if normalized_role not in WORKSPACE_ROLES:
        raise ValueError(f"invalid workspace role: {role}")
    wid = int(workspace_id)
    uid = int(user_id)
    if wid <= 0 or uid <= 0 or not ensure_workspace_schema():
        return None
    with get_db_connection() as db:
        cur = db.cursor()
        try:
            cur.execute(
                """
                INSERT INTO qd_workspace_members (workspace_id, user_id, role)
                VALUES (?, ?, ?)
                ON CONFLICT (user_id)
                DO UPDATE SET workspace_id = EXCLUDED.workspace_id, role = EXCLUDED.role
                RETURNING id, workspace_id, user_id, role, created_at
                """,
                (wid, uid, normalized_role),
            )
            member = dict(cur.fetchone() or {})
            db.commit()
            invalidate_cache(uid)
            return member
        except Exception:
            db.rollback()
            raise
        finally:
            cur.close()


def list_members(workspace_id: int) -> List[Dict[str, Any]]:
    """List workspace members with their login identity."""
    wid = int(workspace_id)
    if wid <= 0 or not ensure_workspace_schema():
        return []
    with get_db_connection() as db:
        cur = db.cursor()
        try:
            cur.execute(
                """
                SELECT m.id, m.workspace_id, m.user_id, m.role, m.created_at,
                       u.username, u.email, u.nickname, u.role AS user_role,
                       u.status
                FROM qd_workspace_members m
                JOIN qd_users u ON u.id = m.user_id
                WHERE m.workspace_id = ?
                ORDER BY m.id
                """,
                (wid,),
            )
            return [dict(row) for row in (cur.fetchall() or [])]
        finally:
            cur.close()
