from datetime import timedelta

from app.core.database import SessionLocal
from app.core.security import create_access_token, utcnow
from app.models.core import User
from app.models.enums import Role
from tests.helpers import PASSWORD, login, make_user


def test_login_with_phone_in_any_format(client):
    make_user(Role.director, "+233244000001")
    for identifier in ("0244000001", "+233244000001", "233244000001", "024 400 0001"):
        response = client.post("/auth/login", json={"identifier": identifier, "password": PASSWORD})
        assert response.status_code == 200, identifier
        body = response.json()
        assert body["user"]["role"] == "director"
        assert body["access_token"] and body["refresh_token"]


def test_login_with_email(client):
    with SessionLocal() as db:
        from app.services import auth as auth_service

        auth_service.create_user(
            db,
            full_name="Mr Head",
            role=Role.headmaster,
            password=PASSWORD,
            email="Head@School.com",
        )
        db.commit()
    response = client.post(
        "/auth/login", json={"identifier": "head@school.com", "password": PASSWORD}
    )
    assert response.status_code == 200


def test_wrong_password_and_unknown_user_look_the_same(client):
    make_user(Role.director, "0244000001")
    wrong = client.post("/auth/login", json={"identifier": "0244000001", "password": "nope"})
    unknown = client.post("/auth/login", json={"identifier": "0244999999", "password": "nope"})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json()["error"]["message"] == unknown.json()["error"]["message"]


def test_account_locks_after_repeated_failures(client):
    make_user(Role.director, "0244000001")
    for _ in range(5):
        r = client.post("/auth/login", json={"identifier": "0244000001", "password": "bad"})
        assert r.status_code == 401
    locked = client.post("/auth/login", json={"identifier": "0244000001", "password": PASSWORD})
    assert locked.status_code == 423
    with SessionLocal() as db:
        user = db.query(User).one()
        user.locked_until = utcnow() - timedelta(minutes=1)
        db.commit()
    ok = client.post("/auth/login", json={"identifier": "0244000001", "password": PASSWORD})
    assert ok.status_code == 200


def test_refresh_rotation_and_reuse_detection(client):
    make_user(Role.director, "0244000001")
    first = client.post(
        "/auth/login", json={"identifier": "0244000001", "password": PASSWORD}
    ).json()
    second = client.post("/auth/refresh", json={"refresh_token": first["refresh_token"]})
    assert second.status_code == 200
    reuse = client.post("/auth/refresh", json={"refresh_token": first["refresh_token"]})
    assert reuse.status_code == 401
    assert reuse.json()["error"]["code"] == "token_reuse"
    after = client.post("/auth/refresh", json={"refresh_token": second.json()["refresh_token"]})
    assert after.status_code == 401


def test_logout_revokes_refresh_token(client):
    make_user(Role.director, "0244000001")
    tokens = client.post(
        "/auth/login", json={"identifier": "0244000001", "password": PASSWORD}
    ).json()
    assert (
        client.post("/auth/logout", json={"refresh_token": tokens["refresh_token"]}).status_code
        == 204
    )
    assert (
        client.post("/auth/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code
        == 401
    )


def test_protected_endpoint_needs_valid_token(client):
    assert client.get("/auth/me").status_code == 401
    bad = client.get("/auth/me", headers={"Authorization": "Bearer garbage"})
    assert bad.status_code == 401
    user_id = make_user(Role.director, "0244000001")
    expired, _ = create_access_token(user_id, "director")
    import jwt

    from app.core.config import get_settings

    settings = get_settings()
    payload = jwt.decode(expired, settings.jwt_secret, algorithms=["HS256"])
    payload["exp"] = utcnow() - timedelta(minutes=1)
    stale = jwt.encode(payload, settings.jwt_secret, algorithm="HS256")
    response = client.get("/auth/me", headers={"Authorization": f"Bearer {stale}"})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "token_expired"


def test_change_password_rules(client):
    make_user(Role.teacher, "0244000002")
    headers = login(client, "0244000002")
    weak = client.post(
        "/auth/change-password",
        headers=headers,
        json={"current_password": PASSWORD, "new_password": "short"},
    )
    assert weak.status_code == 422
    nodigit = client.post(
        "/auth/change-password",
        headers=headers,
        json={"current_password": PASSWORD, "new_password": "onlyletters"},
    )
    assert nodigit.status_code == 422
    wrong = client.post(
        "/auth/change-password",
        headers=headers,
        json={"current_password": "wrong", "new_password": "BrandNew123"},
    )
    assert wrong.status_code == 401
    ok = client.post(
        "/auth/change-password",
        headers=headers,
        json={"current_password": PASSWORD, "new_password": "BrandNew123"},
    )
    assert ok.status_code == 200
    assert (
        client.post(
            "/auth/login", json={"identifier": "0244000002", "password": PASSWORD}
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/auth/login", json={"identifier": "0244000002", "password": "BrandNew123"}
        ).status_code
        == 200
    )


def test_must_change_password_blocks_other_endpoints(client):
    user_id = make_user(Role.parent, "0244000003")
    with SessionLocal() as db:
        db.get(User, user_id).must_change_password = True
        db.commit()
    headers = login(client, "0244000003")
    assert client.get("/auth/me", headers=headers).status_code == 200
    blocked = client.get("/portal/children", headers=headers)
    assert blocked.status_code == 403
    assert blocked.json()["error"]["code"] == "password_change_required"


def test_deactivated_user_cannot_login_or_use_token(client):
    user_id = make_user(Role.teacher, "0244000004")
    headers = login(client, "0244000004")
    with SessionLocal() as db:
        db.get(User, user_id).is_active = False
        db.commit()
    assert client.get("/auth/me", headers=headers).status_code == 401
    assert (
        client.post(
            "/auth/login", json={"identifier": "0244000004", "password": PASSWORD}
        ).status_code
        == 401
    )


def test_validation_errors_use_standard_shape(client):
    response = client.post("/auth/login", json={"identifier": "x"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_security_headers_present(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "x-request-id" in response.headers
