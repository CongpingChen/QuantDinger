"""login_required resolves workspace members to the shared data owner."""

from __future__ import annotations

from flask import g, jsonify

from app import create_app
from app.utils import auth as core_auth


def _probe_app(path: str, endpoint: str):
    app = create_app()
    app.config.update(TESTING=True)

    @core_auth.login_required
    def _probe():
        return jsonify(
            {
                "user_id": g.user_id,
                "actual_user_id": g.actual_user_id,
                "role": g.user_role,
                "user": g.user,
            }
        )

    app.add_url_rule(path, endpoint, view_func=_probe)
    return app


def test_login_required_maps_member_to_workspace_owner(monkeypatch):
    app = _probe_app("/_ws_probe_owner", "ws_probe_owner")
    monkeypatch.setattr(
        core_auth,
        "verify_token",
        lambda token: {
            "user_id": 3,
            "_verified_username": "admin1",
            "_verified_user_role": "admin",
        },
    )
    monkeypatch.setattr("app.services.workspace.tenant_owner_id", lambda uid: 1)

    resp = app.test_client().get(
        "/_ws_probe_owner", headers={"Authorization": "Bearer test-token"}
    )

    assert resp.status_code == 200
    assert resp.get_json() == {
        "user_id": 1,
        "actual_user_id": 3,
        "role": "admin",
        "user": "admin1",
    }


def test_login_required_falls_back_when_owner_lookup_raises(monkeypatch):
    app = _probe_app("/_ws_probe_fallback", "ws_probe_fallback")
    monkeypatch.setattr(
        core_auth,
        "verify_token",
        lambda token: {
            "user_id": 5,
            "_verified_username": "admin2",
            "_verified_user_role": "admin",
        },
    )

    def _boom(uid):
        raise RuntimeError("workspace store unavailable")

    monkeypatch.setattr("app.services.workspace.tenant_owner_id", _boom)

    resp = app.test_client().get(
        "/_ws_probe_fallback", headers={"Authorization": "Bearer test-token"}
    )

    assert resp.status_code == 200
    assert resp.get_json()["user_id"] == 5
    assert resp.get_json()["actual_user_id"] == 5


def test_get_actual_user_id_falls_back_to_user_id(app):
    with app.test_request_context("/"):
        g.user_id = 9
        assert core_auth.get_actual_user_id() == 9

        g.actual_user_id = 4
        assert core_auth.get_actual_user_id() == 4
