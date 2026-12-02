import pytest

from app.core.database import SessionLocal
from app.core.errors import ConflictError
from app.services import demo

LOGINS = {
    "0200000001": "director",
    "0200000002": "headmaster",
    "0200000003": "teacher",
    "0200000004": "teacher",
    "0200000005": "accountant",
    "0240000001": "parent",
    "0240000002": "parent",
    "0240000099": "student",
}


def load():
    with SessionLocal() as db:
        summary = demo.load_demo_data(db)
        db.commit()
    return summary


def token(client, phone):
    response = client.post(
        "/auth/login", json={"identifier": phone, "password": demo.DEMO_PASSWORD}
    )
    assert response.status_code == 200, (phone, response.text)
    return {"Authorization": f"Bearer {response.json()['access_token']}"}, response.json()


def test_demo_school_loads_and_every_role_can_log_in(client):
    summary = load()
    for phone, role in LOGINS.items():
        _, body = token(client, phone)
        assert body["user"]["role"] == role
        assert body["must_change_password"] is False
    assert len(summary["basic_1_student_ids"]) == 5 and len(summary["jhs_3_student_ids"]) == 4


def test_demo_data_supports_each_module(client):
    summary = load()
    head, _ = token(client, "0200000002")
    term = summary["current_term_id"]
    basic = summary["basic_1_section_id"]
    assert client.get("/students", headers=head).json()["total"] == 9
    defaulters = client.get("/fees/defaulters", headers=head).json()
    assert defaulters["count"] == 7
    computed = client.post(
        "/results/compute", json={"term_id": term, "section_id": basic}, headers=head
    )
    assert computed.json() == {"students_ranked": 5, "subjects": 2}
    analysis = client.get(
        "/bece/mock-analysis",
        params={"academic_year_id": summary["academic_year_id"]},
        headers=head,
    ).json()
    aggregates = [s["aggregate"] for s in analysis["mock_exams"][0]["students"]]
    assert sorted(a for a in aggregates if a is not None)[0] == 6
    parent, _ = token(client, "0240000001")
    children = client.get("/portal/children", headers=parent).json()
    assert {c["name"] for c in children} == {"Kofi Mensah", "Ama Mensah"}
    teacher, _ = token(client, "0200000003")
    assert len(client.get("/timetable/me", headers=teacher).json()) == 3
    outbox = client.get("/communications/outbox?category=absence", headers=head).json()
    assert outbox["total"] >= 1


def test_demo_data_refuses_to_load_twice(client):
    load()
    with SessionLocal() as db, pytest.raises(ConflictError):
        demo.load_demo_data(db)
