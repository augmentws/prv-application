import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app import bootstrap
from app.config import Settings
from app.models import AuditRecord, PasswordCredential, utcnow


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def login(client, email, password):
    return client.post("/v1/auth/login", json={"email": email, "password": password})


@pytest.fixture
def child_admin(client, root_admin, root_token):
    response = client.post("/v1/tenants", headers=auth(root_token), json={
        "parent_tenant_id": str(root_admin.tenant_id), "name": "Child", "slug": "child",
        "initial_admin": {"display_name": "Child Admin", "email": "child@example.com", "password": "child-original-password"},
    })
    assert response.status_code == 201
    return response.json()["initial_admin"]


def assert_revoked(client, tokens):
    assert client.get("/v1/auth/me", headers=auth(tokens["access_token"])).status_code == 401
    assert client.post("/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code == 401


def test_admin_email_change_and_password_reset(client, db, root_admin, root_token, child_admin):
    user_id = uuid.UUID(child_admin["id"])
    path = f"/v1/tenants/{child_admin['tenant_id']}/users/{user_id}"
    sessions = [login(client, child_admin["email"], "child-original-password").json() for _ in range(2)]
    updated = client.patch(path + "/email", headers=auth(root_token), json={"email": "new-login@example.com"})
    assert updated.status_code == 200
    assert updated.json()["id"] == str(user_id)
    for tokens in sessions:
        assert_revoked(client, tokens)
    assert login(client, child_admin["email"], "child-original-password").status_code == 401
    tokens = login(client, "NEW-LOGIN@example.com", "child-original-password").json()

    credential = db.get(PasswordCredential, user_id)
    credential.locked_until = utcnow() + timedelta(hours=1)
    credential.failed_attempt_count = 3
    db.commit()
    reset = client.post(path + "/reset-password", headers=auth(root_token), json={"new_password": "replacement-password"})
    assert reset.status_code == 204
    assert_revoked(client, tokens)
    db.refresh(credential)
    assert credential.locked_until is None
    assert credential.failed_attempt_count == 0
    assert credential.password_hash != "replacement-password"
    assert login(client, "new-login@example.com", "child-original-password").status_code == 401
    assert login(client, "new-login@example.com", "replacement-password").status_code == 200
    audits = list(db.scalars(select(AuditRecord).where(AuditRecord.target_id == user_id)))
    assert {row.action for row in audits} == {"tenant.user.email_changed", "tenant.user.password_reset"}
    assert all(row.actor_user_id == root_admin.id and row.details is None for row in audits)
    assert client.get("/v1/auth/me", headers=auth(root_token)).status_code == 200


def test_credential_scope_and_validation(client, root_admin, root_token, child_admin):
    root_path = f"/v1/tenants/{root_admin.tenant_id}/users/{root_admin.id}"
    child_path = f"/v1/tenants/{child_admin['tenant_id']}/users/"
    child_session = login(client, child_admin["email"], "child-original-password").json()
    headers = auth(child_session["access_token"])
    for method, suffix, body in [
        (client.patch, "/email", {"email": "updated@example.com"}),
        (client.post, "/reset-password", {"new_password": "replacement-password"}),
    ]:
        assert method(root_path + suffix, headers=headers, json=body).status_code == 403
        assert method(child_path + str(root_admin.id) + suffix, headers=headers, json=body).status_code == 404
        assert method(root_path + suffix, json=body).status_code == 401
    target = child_path + child_admin["id"]
    assert client.patch(target + "/email", headers=headers, json={"email": "ROOT@example.com"}).status_code == 409
    assert client.patch(target + "/email", headers=headers, json={"email": "invalid"}).status_code == 422
    invalid = client.post(target + "/reset-password", headers=headers, json={"new_password": "too-short"})
    assert invalid.status_code == 422 and "too-short" not in invalid.text
    assert client.patch(target + "/email", headers=headers, json={"email": child_admin["email"]}).status_code == 200
    assert client.post(target + "/reset-password", headers=headers, json={"new_password": "self-selected-password"}).status_code == 204
    assert_revoked(client, child_session)


def test_bootstrap_preserves_changed_root_credentials(client, db, root_admin, root_token, monkeypatch):
    path = f"/v1/tenants/{root_admin.tenant_id}/users/{root_admin.id}"
    assert client.patch(path + "/email", headers=auth(root_token), json={"email": "new-root@example.com"}).status_code == 200
    session = login(client, "new-root@example.com", "correct-horse-battery-staple").json()
    assert client.post(path + "/reset-password", headers=auth(session["access_token"]),
                       json={"new_password": "new-root-password"}).status_code == 204
    monkeypatch.setattr(bootstrap, "SessionLocal", sessionmaker(db.get_bind(), expire_on_commit=False))
    monkeypatch.setattr(bootstrap, "get_settings", lambda: Settings(
        bootstrap_superuser_email="root@example.com", bootstrap_superuser_password="correct-horse-battery-staple",
    ))
    _, user, created = bootstrap.bootstrap_root()
    assert not created and user.id == root_admin.id and user.email == "new-root@example.com"
    assert login(client, user.email, "new-root-password").status_code == 200


def test_delegated_user_manager_permissions(client, root_admin, root_token):
    users = f"/v1/tenants/{root_admin.tenant_id}/users"
    created = client.post(users, headers=auth(root_token), json={
        "display_name": "Second admin", "email": "second@example.com", "password": "second-admin-password",
    })
    assert created.status_code == 201
    headers = auth(login(client, "second@example.com", "second-admin-password").json()["access_token"])
    own_email = f"{users}/{created.json()['id']}/email"
    assert client.patch(own_email, headers=headers, json={"email": "updated@example.com"}).status_code == 403
    tenant = f"/v1/tenants/{root_admin.tenant_id}"
    role = client.post(tenant + "/roles", headers=auth(root_token), json={
        "key": "USER_MANAGER", "display_name": "User manager", "permission_keys": ["tenant.manage_users"],
    })
    assert role.status_code == 201
    grant = client.post(tenant + "/authorization-grants", headers=auth(root_token), json={
        "subject": {"type": "USER", "id": created.json()["id"]}, "role_id": role.json()["id"],
        "scope": {"type": "TENANT", "id": str(root_admin.tenant_id)},
    })
    assert grant.status_code == 201
    target = f"{users}/{root_admin.id}"
    assert client.patch(target + "/email", headers=headers, json={"email": "changed@example.com"}).status_code == 403
    assert client.post(target + "/reset-password", headers=headers, json={"new_password": "replacement-password"}).status_code == 403
    assert client.patch(own_email, headers=headers, json={"email": "updated@example.com"}).status_code == 200
