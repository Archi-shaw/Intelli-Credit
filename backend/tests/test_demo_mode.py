"""Public demo mode (DEMO_AUTO_LOGIN): password-less sign-in to the synthetic demo workspace only."""
from __future__ import annotations

import pytest

from tests.conftest import PASSWORD


def _demo_org(is_demo: bool = True) -> None:
    from app.core.database import system_session
    from app.core.security import hash_password
    from app.models import Membership, Organization, User

    db = system_session()
    try:
        org = Organization(name="Meridian Demo Bank (Synthetic)", slug="meridian-demo", is_demo=is_demo)
        db.add(org)
        db.flush()
        for email, role in (("admin@meridian.example", "admin"), ("analyst@meridian.example", "analyst"),
                            ("reviewer@meridian.example", "reviewer")):
            u = User(email=email, full_name=role.title(), hashed_password=hash_password(PASSWORD), is_active=True)
            db.add(u)
            db.flush()
            db.add(Membership(user_id=u.id, organization_id=org.id, role=role, is_default=True))
        db.commit()
    finally:
        db.close()


@pytest.fixture
def demo_enabled(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "DEMO_AUTO_LOGIN", True)


def test_demo_login_is_hidden_unless_enabled(client):
    _demo_org()
    assert client.post("/api/v1/auth/demo", json={}).status_code == 404


def test_demo_login_issues_a_normal_session_for_analyst_and_reviewer(client, demo_enabled):
    _demo_org()
    r = client.post("/api/v1/auth/demo", json={})
    assert r.status_code == 200, r.text
    assert r.json()["role"] == "analyst" and r.json()["organization"]["is_demo"] is True
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    me = client.get("/api/v1/auth/me").json()
    assert me["user"]["email"] == "analyst@meridian.example"
    assert "users:manage" not in me["permissions"] and "review:decide" not in me["permissions"]

    r = client.post("/api/v1/auth/demo", json={"role": "reviewer"})
    assert r.status_code == 200 and client.get("/api/v1/auth/me").json()["role"] == "reviewer"

    audit = client.get("/api/v1/audit-logs").json()
    assert any(row["action"] == "auth.demo_login" for row in audit.get("items", audit))


def test_demo_login_never_grants_admin(client, demo_enabled):
    _demo_org()
    r = client.post("/api/v1/auth/demo", json={"role": "admin"})
    assert r.status_code == 422


def test_demo_login_refuses_organisations_not_flagged_as_demo(client, demo_enabled):
    _demo_org(is_demo=False)
    r = client.post("/api/v1/auth/demo", json={})
    assert r.status_code == 403 and r.json()["error"]["code"] == "demo_unavailable"


def test_demo_login_without_seed_data_is_refused(client, demo_enabled):
    r = client.post("/api/v1/auth/demo", json={"role": "reviewer"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "demo_unavailable"
