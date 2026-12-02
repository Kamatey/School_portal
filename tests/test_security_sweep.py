import re

from app.core.database import SessionLocal
from app.main import app
from app.models.core import User
from tests.helpers import login, make_student

PUBLIC_PREFIXES = ("/public/",)
PUBLIC_EXACT = {
    "/health",
    "/auth/login",
    "/auth/refresh",
    "/auth/logout",
    "/openapi.json",
    "/docs",
    "/redoc",
}
SELF_AUTHENTICATED = ("/payments/webhook/", "/attendance/biometric")
ANY_LOGGED_IN_USER = (
    "/auth/",
    "/portal/",
    "/messages",
    "/complaints",
    "/announcements",
    "/events",
    "/timetable/class/",
    "/homework/",
    "/exams/{exam_id}/timetable",
    "/students/{student_id}",
    "/students/{student_id}/photo",
)
METHODS = {"get", "post", "put", "patch", "delete"}


def all_operations():
    schema = app.openapi()
    for path, operations in schema["paths"].items():
        for method in operations:
            if method in METHODS:
                yield path, method


def fill(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "1", path)


def is_public(path: str) -> bool:
    return path in PUBLIC_EXACT or path.startswith(PUBLIC_PREFIXES)


def test_every_private_endpoint_rejects_anonymous_requests(client):
    checked = 0
    leaks = []
    for path, method in all_operations():
        if is_public(path) or path.startswith(SELF_AUTHENTICATED):
            continue
        response = client.request(method.upper(), fill(path), json={})
        checked += 1
        if response.status_code != 401:
            leaks.append((method.upper(), path, response.status_code))
    assert checked > 150
    assert leaks == []


def test_self_authenticated_endpoints_reject_unsigned_calls(client):
    assert client.post("/payments/webhook/mtn", json={}).status_code == 403
    assert client.post("/attendance/biometric", json={"punches": []}).status_code == 403


def test_parents_cannot_reach_any_staff_endpoint(client, world):
    _, phone, creds = make_student(world["sections"]["Basic 1"])
    with SessionLocal() as db:
        user = db.query(User).filter(User.phone == "+233" + phone[1:]).one()
        user.must_change_password = False
        db.commit()
    headers = login(client, phone, creds[0]["temporary_password"])
    leaks = []
    for path, method in all_operations():
        if is_public(path) or path.startswith(SELF_AUTHENTICATED):
            continue
        if any(path.startswith(prefix) for prefix in ANY_LOGGED_IN_USER):
            continue
        response = client.request(method.upper(), fill(path), json={}, headers=headers)
        if response.status_code != 403:
            leaks.append((method.upper(), path, response.status_code))
    assert leaks == []


def test_unknown_routes_and_methods_do_not_leak_details(client, director):
    missing = client.get("/no/such/route", headers=director["h"])
    assert missing.status_code == 404 and "error" in missing.json()
    wrong_method = client.delete("/auth/me", headers=director["h"])
    assert wrong_method.status_code == 405


def test_internal_errors_do_not_leak_stack_traces(client, director, monkeypatch):
    from app.routers import setup

    def explode(*args, **kwargs):
        raise RuntimeError("secret database password is hunter2")

    monkeypatch.setattr(setup.seed, "seed_school_profile", explode)
    response = client.get("/admin/school-profile", headers=director["h"])
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"
    assert "hunter2" not in response.text


def test_sql_injection_attempts_are_treated_as_plain_text(client, director, world):
    make_student(world["sections"]["Basic 1"], "Safe", "Child")
    for payload in ("' OR 1=1 --", "'; DROP TABLE students; --", "%' UNION SELECT * FROM users --"):
        response = client.get("/students", params={"q": payload}, headers=director["h"])
        assert response.status_code == 200 and response.json()["total"] == 0
    assert client.get("/students", headers=director["h"]).json()["total"] == 1
    attempt = client.post(
        "/auth/login", json={"identifier": "' OR '1'='1", "password": "' OR '1'='1"}
    )
    assert attempt.status_code == 401


def test_login_rate_limit_blocks_floods(client, monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "login_rate_limit", 3)
    codes = [
        client.post(
            "/auth/login", json={"identifier": "0244000000", "password": "wrong"}
        ).status_code
        for _ in range(5)
    ]
    assert codes[:3] == [401, 401, 401] and codes[3:] == [429, 429]
