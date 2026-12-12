"""Create a shared workspace and its admin members.

The workspace owner keeps the existing ``user_id`` on all domain tables.  Each
member logs in with an independent identity but resolves to the owner for data
access (see ``app.services.workspace``).

Usage (inside the backend container):

    python scripts/seed_workspace_members.py \
        --owner quant --members admin1 admin2 admin3 --password 12345

The password is intentionally a CLI argument rather than a source constant.
``UserService.create_user`` / ``reset_password`` enforce a 6-character minimum,
so the script creates the account with a temporary strong password and then
writes the requested bcrypt hash directly.  This bypasses only the length
validator, never the hashing.
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.services.user_service import get_user_service  # noqa: E402
from app.services.workspace import (  # noqa: E402
    add_member,
    create_workspace,
    invalidate_cache,
)
from app.utils.db import get_db_connection  # noqa: E402
from app.utils.logger import get_logger  # noqa: E402

logger = get_logger(__name__)


def _set_password_directly(user_id: int, password: str) -> None:
    service = get_user_service()
    password_hash = service.hash_password(password)
    with get_db_connection() as db:
        cur = db.cursor()
        try:
            cur.execute(
                """
                UPDATE qd_users
                SET password_hash = ?,
                    password_changed_at = NOW(),
                    token_version = COALESCE(token_version, 1) + 1,
                    role = 'admin',
                    status = 'active',
                    updated_at = NOW()
                WHERE id = ?
                """,
                (password_hash, int(user_id)),
            )
            db.commit()
        finally:
            cur.close()


def _ensure_member(username: str, password: str) -> int:
    service = get_user_service()
    existing = service.get_user_by_username(username)
    if existing:
        user_id = int(existing["id"])
    else:
        user_id = int(
            service.create_user(
                {
                    "username": username,
                    "password": secrets.token_urlsafe(18),
                    "nickname": username,
                    "role": "admin",
                    "status": "active",
                    "email_verified": True,
                }
            )
        )
    _set_password_directly(user_id, password)
    return user_id


def main() -> int:
    parser = argparse.ArgumentParser(description="Seed a workspace and its admin members.")
    parser.add_argument("--owner", default="quant", help="Workspace owner username")
    parser.add_argument(
        "--members",
        nargs="+",
        default=["admin1", "admin2", "admin3"],
        help="Member usernames",
    )
    parser.add_argument(
        "--password",
        default=os.getenv("WORKSPACE_MEMBER_PASSWORD", ""),
        help="Password for every member (or WORKSPACE_MEMBER_PASSWORD)",
    )
    parser.add_argument(
        "--workspace-name",
        default="QuantDinger Admins",
        help="Workspace display name",
    )
    args = parser.parse_args()

    if not args.password:
        print("ERROR: --password or WORKSPACE_MEMBER_PASSWORD is required", file=sys.stderr)
        return 2
    if len(args.password) < 1:
        print("ERROR: password must not be empty", file=sys.stderr)
        return 2

    service = get_user_service()
    owner = service.get_user_by_username(args.owner)
    if not owner:
        print(f"ERROR: owner {args.owner!r} does not exist", file=sys.stderr)
        return 2
    owner_id = int(owner["id"])

    workspace = create_workspace(owner_id, args.workspace_name)
    if not workspace:
        print("ERROR: failed to create workspace", file=sys.stderr)
        return 1
    workspace_id = int(workspace["id"])

    print(f"workspace id={workspace_id} owner={args.owner!r} user_id={owner_id}")
    for username in args.members:
        user_id = _ensure_member(username, args.password)
        add_member(workspace_id, user_id, "admin")
        print(f"member {username!r} user_id={user_id} role=admin")

    invalidate_cache()
    print(f"done: {len(args.members)} member(s) in workspace {workspace_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
