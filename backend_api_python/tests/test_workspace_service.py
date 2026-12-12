"""Workspace owner resolution and fail-safe behavior."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.services import workspace


class _FakeCursor:
    def __init__(self, row=None):
        self._row = row
        self.queries: list[tuple[str, tuple | None]] = []

    def execute(self, sql, params=None):
        self.queries.append((sql, params))

    def fetchone(self):
        return self._row

    def close(self):
        pass


class _FakeConnection:
    def __init__(self, row=None):
        self.cur = _FakeCursor(row)

    def cursor(self):
        return self.cur

    def commit(self):
        pass

    def rollback(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


@pytest.fixture(autouse=True)
def _reset_workspace_state(monkeypatch):
    workspace.reset_cache()
    monkeypatch.setattr(workspace, "_schema_ready", True)
    monkeypatch.setattr(workspace, "ensure_workspace_schema", lambda: True)
    yield
    workspace.reset_cache()


def test_tenant_owner_id_returns_owner_from_membership(monkeypatch):
    conn = _FakeConnection({"owner_user_id": 1})
    monkeypatch.setattr(workspace, "get_db_connection", lambda: conn)

    assert workspace.tenant_owner_id(3) == 1
    sql, params = conn.cur.queries[-1]
    assert "qd_workspace_members" in sql
    assert params == (3,)


def test_tenant_owner_id_returns_caller_when_unmapped(monkeypatch):
    conn = _FakeConnection(None)
    monkeypatch.setattr(workspace, "get_db_connection", lambda: conn)

    assert workspace.tenant_owner_id(7) == 7


def test_tenant_owner_id_returns_caller_on_query_error(monkeypatch):
    def _boom():
        raise RuntimeError("database down")

    monkeypatch.setattr(workspace, "get_db_connection", _boom)
    assert workspace.tenant_owner_id(9) == 9


def test_tenant_owner_id_skips_lookup_when_schema_unavailable(monkeypatch):
    monkeypatch.setattr(workspace, "ensure_workspace_schema", lambda: False)

    def _unexpected():
        raise AssertionError("lookup must not run without schema")

    monkeypatch.setattr(workspace, "get_db_connection", _unexpected)
    assert workspace.tenant_owner_id(4) == 4


def test_tenant_owner_id_caches_within_ttl(monkeypatch):
    conn = _FakeConnection({"owner_user_id": 1})
    monkeypatch.setattr(workspace, "get_db_connection", lambda: conn)
    monkeypatch.setattr(workspace, "_cache_ttl_sec", lambda: 60.0)

    assert workspace.tenant_owner_id(3) == 1
    first_calls = len(conn.cur.queries)
    assert workspace.tenant_owner_id(3) == 1
    assert len(conn.cur.queries) == first_calls


def test_tenant_owner_id_invalid_input_returns_zero():
    assert workspace.tenant_owner_id("bad") == 0
    assert workspace.tenant_owner_id(0) == 0


def test_lookup_filters_disabled_owner(monkeypatch):
    conn = _FakeConnection({"owner_user_id": 1})
    monkeypatch.setattr(workspace, "get_db_connection", lambda: conn)

    workspace.tenant_owner_id(3)
    sql, _ = conn.cur.queries[-1]
    assert "u.status = 'active'" in sql


def test_add_member_rejects_invalid_role():
    with pytest.raises(ValueError):
        workspace.add_member(1, 2, "superuser")


def test_inline_ddl_matches_migration():
    migration = (
        Path(__file__).resolve().parents[1] / "migrations" / "20261205_workspaces.sql"
    ).read_text(encoding="utf-8")
    for token in ("qd_workspaces", "qd_workspace_members", "owner_user_id"):
        assert token in migration
        assert token in workspace._WORKSPACE_DDL
