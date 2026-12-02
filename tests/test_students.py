import io
from datetime import date, timedelta

from app.core.database import SessionLocal
from app.models.comms import Notification
from app.models.students import PromotionRecord, Student
from tests.helpers import login, make_student

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 200


def student_body(section_id, **overrides):
    body = {
        "first_name": "Kwame",
        "last_name": "Boateng",
        "gender": "male",
        "date_of_birth": str(date.today() - timedelta(days=365 * 9)),
        "section_id": section_id,
        "previous_school": "Little Stars",
        "blood_group": "O+",
        "allergies": "Peanuts",
        "guardians": [
            {"full_name": "Yaw Boateng", "phone": "0244123456", "relationship": "Father"}
        ],
    }
    body.update(overrides)
    return body


def test_create_student_generates_index_number_and_parent_login(client, director, world):
    response = client.post(
        "/students", json=student_body(world["sections"]["Basic 3"]), headers=director["h"]
    )
    assert response.status_code == 201, response.text
    data = response.json()
    year = date.today().year % 100
    assert data["student"]["index_number"] == f"TST{year:02d}0001"
    assert data["student"]["section_name"] == "Basic 3 A"
    assert data["student"]["guardians"][0]["is_primary"] is True
    assert data["student"]["allergies"] == "Peanuts"
    creds = data["new_parent_logins"]
    assert creds[0]["phone"] == "+233244123456"
    parent_login = client.post(
        "/auth/login", json={"identifier": "0244123456", "password": creds[0]["temporary_password"]}
    )
    assert parent_login.status_code == 200
    assert parent_login.json()["must_change_password"] is True


def test_index_numbers_are_sequential_and_unique_under_concurrency(client, director, world):
    from concurrent.futures import ThreadPoolExecutor

    section_id = world["sections"]["Basic 1"]

    def create(i):
        body = student_body(
            section_id,
            first_name=f"Child{i}",
            guardians=[{"full_name": f"Parent {i}", "phone": f"02441000{i:02d}"}],
        )
        return client.post("/students", json=body, headers=director["h"])

    with ThreadPoolExecutor(max_workers=8) as pool:
        responses = list(pool.map(create, range(16)))
    assert all(r.status_code == 201 for r in responses), [
        r.text for r in responses if r.status_code != 201
    ]
    numbers = [r.json()["student"]["index_number"] for r in responses]
    assert len(set(numbers)) == 16
    suffixes = sorted(int(n[-4:]) for n in numbers)
    assert suffixes == list(range(1, 17))


def test_second_child_reuses_guardian_and_login(client, director, world):
    first = client.post(
        "/students", json=student_body(world["sections"]["Basic 3"]), headers=director["h"]
    ).json()
    second = client.post(
        "/students",
        json=student_body(world["sections"]["KG1"], first_name="Ama"),
        headers=director["h"],
    ).json()
    assert first["new_parent_logins"] and second["new_parent_logins"] == []
    with SessionLocal() as db:
        from app.models.students import Guardian

        assert db.query(Guardian).count() == 1


def test_student_validation(client, director, world):
    section = world["sections"]["Basic 3"]
    future = student_body(section, date_of_birth=str(date.today() + timedelta(days=5)))
    assert client.post("/students", json=future, headers=director["h"]).status_code == 422
    ancient = student_body(section, date_of_birth="1980-01-01")
    assert client.post("/students", json=ancient, headers=director["h"]).status_code == 422
    no_guardian = student_body(section, guardians=[])
    assert client.post("/students", json=no_guardian, headers=director["h"]).status_code == 422
    bad_phone = student_body(section, guardians=[{"full_name": "X Y", "phone": "123"}])
    assert client.post("/students", json=bad_phone, headers=director["h"]).status_code == 422
    missing_section = student_body(99999)
    assert client.post("/students", json=missing_section, headers=director["h"]).status_code == 404


def test_section_capacity_enforced(client, director, world):
    section_id = world["sections"]["Basic 2"]
    client.patch(f"/admin/sections/{section_id}", json={"capacity": 1}, headers=director["h"])
    assert (
        client.post("/students", json=student_body(section_id), headers=director["h"]).status_code
        == 201
    )
    second = client.post(
        "/students",
        json=student_body(
            section_id, first_name="Ama", guardians=[{"full_name": "P Q", "phone": "0244999999"}]
        ),
        headers=director["h"],
    )
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "section_full"


def test_list_search_and_filters(client, director, world):
    make_student(world["sections"]["Basic 1"], "Kofi", "Asante")
    make_student(world["sections"]["Basic 1"], "Abena", "Owusu")
    make_student(world["sections"]["JHS 1"], "Yaa", "Asante")
    headers = director["h"]
    everything = client.get("/students", headers=headers).json()
    assert everything["total"] == 3
    by_name = client.get("/students?q=asante", headers=headers).json()
    assert by_name["total"] == 2
    by_section = client.get(
        f"/students?section_id={world['sections']['JHS 1']}", headers=headers
    ).json()
    assert [s["first_name"] for s in by_section["items"]] == ["Yaa"]
    paged = client.get("/students?limit=2&offset=2", headers=headers).json()
    assert len(paged["items"]) == 1 and paged["total"] == 3
    assert client.get("/students?limit=0", headers=headers).status_code == 422


def test_update_student_and_not_found(client, director, world):
    student_id, _, _ = make_student(world["sections"]["Basic 1"])
    response = client.patch(
        f"/students/{student_id}",
        json={"address": "Accra", "section_id": world["sections"]["Basic 2"], "blood_group": "A+"},
        headers=director["h"],
    )
    assert response.status_code == 200
    assert response.json()["section_name"] == "Basic 2 A"
    assert response.json()["address"] == "Accra"
    assert (
        client.patch("/students/9999", json={"address": "x"}, headers=director["h"]).status_code
        == 404
    )


def test_teacher_can_read_but_not_write_students(client, teacher, world):
    student_id, _, _ = make_student(world["sections"]["Basic 1"])
    assert client.get(f"/students/{student_id}", headers=teacher["h"]).status_code == 200
    assert (
        client.patch(
            f"/students/{student_id}", json={"address": "x"}, headers=teacher["h"]
        ).status_code
        == 403
    )


def test_withdraw_transfer_and_reinstate(client, director, world):
    student_id, _, _ = make_student(world["sections"]["Basic 1"])
    headers = director["h"]
    withdrawn = client.post(
        f"/students/{student_id}/status",
        json={"status": "withdrawn", "reason": "Relocated"},
        headers=headers,
    )
    assert withdrawn.status_code == 200
    assert withdrawn.json()["status"] == "withdrawn"
    assert withdrawn.json()["exit_reason"] == "Relocated"
    assert client.get("/students", headers=headers).json()["total"] == 0
    assert client.get("/students?status=withdrawn", headers=headers).json()["total"] == 1
    again = client.post(
        f"/students/{student_id}/status", json={"status": "withdrawn"}, headers=headers
    )
    assert again.status_code == 409
    transferred = client.post(
        f"/students/{student_id}/status",
        json={"status": "transferred", "destination_school": "Bright Academy"},
        headers=headers,
    )
    assert transferred.status_code == 200
    history = client.get(f"/students/{student_id}/status-history", headers=headers).json()
    assert [h["to"] for h in history] == ["withdrawn", "transferred"]
    back = client.post(f"/students/{student_id}/status", json={"status": "active"}, headers=headers)
    assert back.json()["status"] == "active" and back.json()["exit_date"] is None


def test_one_click_promotion_moves_everyone_up_and_graduates_final_class(client, director, world):
    sections = world["sections"]
    kg1, _, _ = make_student(sections["KG1"], "Kg", "One")
    b6, _, _ = make_student(sections["Basic 6"], "Six", "Pupil")
    j3a, _, _ = make_student(sections["JHS 3"], "Final", "Year")
    headers = director["h"]
    preview = client.post(
        "/students/promotion",
        json={"academic_year_id": world["year_id"], "dry_run": True},
        headers=headers,
    ).json()
    assert preview["promoted"] == 2 and preview["graduated"] == 1
    with SessionLocal() as db:
        assert db.query(PromotionRecord).count() == 0
        assert db.get(Student, kg1).section.full_name == "KG1 A"
    result = client.post(
        "/students/promotion", json={"academic_year_id": world["year_id"]}, headers=headers
    ).json()
    assert result["promoted"] == 2 and result["graduated"] == 1
    with SessionLocal() as db:
        assert db.get(Student, kg1).section.full_name == "KG2 A"
        assert db.get(Student, b6).section.full_name == "JHS 1 A"
        final = db.get(Student, j3a)
        assert final.status.value == "alumni" and final.exit_date is not None
    again = client.post(
        "/students/promotion", json={"academic_year_id": world["year_id"]}, headers=headers
    ).json()
    assert again["promoted"] == 0 and again["graduated"] == 0
    with SessionLocal() as db:
        assert db.get(Student, kg1).section.full_name == "KG2 A"


def test_promotion_can_hold_back_students_and_creates_missing_sections(client, director, world):
    sections = world["sections"]
    stays, _, _ = make_student(sections["Basic 1"], "Stay", "Back")
    class_id = client.get("/setup/sections", headers=director["h"]).json()
    basic_1_class = next(s["class_id"] for s in class_id if s["id"] == sections["Basic 1"])
    section_b = client.post(
        "/admin/sections", json={"class_id": basic_1_class, "name": "B"}, headers=director["h"]
    ).json()["id"]
    moves, _, _ = make_student(section_b, "Move", "On")
    result = client.post(
        "/students/promotion",
        json={"academic_year_id": world["year_id"], "exclude_student_ids": [stays]},
        headers=director["h"],
    )
    assert result.status_code == 200
    body = result.json()
    assert body["repeated"] == 1 and body["promoted"] == 1
    assert body["created_sections"] == ["Basic 2 B"]
    with SessionLocal() as db:
        assert db.get(Student, stays).section.full_name == "Basic 1 A"
        assert db.get(Student, moves).section.full_name == "Basic 2 B"


def test_promotion_undo(client, director, world):
    student_id, _, _ = make_student(world["sections"]["Basic 1"])
    final_id, _, _ = make_student(world["sections"]["JHS 3"], "Last", "Year")
    headers = director["h"]
    body = {"academic_year_id": world["year_id"]}
    client.post("/students/promotion", json=body, headers=headers)
    undone = client.post("/students/promotion/undo", json=body, headers=headers)
    assert undone.json()["reverted"] == 2
    with SessionLocal() as db:
        assert db.get(Student, student_id).section.full_name == "Basic 1 A"
        assert db.get(Student, final_id).status.value == "active"


def test_promotion_requires_admin_permission(client, teacher, world):
    response = client.post(
        "/students/promotion", json={"academic_year_id": world["year_id"]}, headers=teacher["h"]
    )
    assert response.status_code == 403


def test_photo_upload_and_download(client, director, world):
    student_id, _, _ = make_student(world["sections"]["Basic 1"])
    upload = client.post(
        f"/students/{student_id}/photo",
        files={"file": ("me.png", io.BytesIO(PNG), "image/png")},
        headers=director["h"],
    )
    assert upload.status_code == 200 and upload.json()["has_photo"] is True
    download = client.get(f"/students/{student_id}/photo", headers=director["h"])
    assert download.status_code == 200 and download.content == PNG
    nofile = client.get(
        f"/students/{make_student(world['sections']['Basic 1'])[0]}/photo", headers=director["h"]
    )
    assert nofile.status_code == 404
    bad = client.post(
        f"/students/{student_id}/photo",
        files={"file": ("me.php", io.BytesIO(b"<?php"), "text/plain")},
        headers=director["h"],
    )
    assert bad.status_code == 422


def test_id_cards_pdf(client, director, world):
    student_id, _, _ = make_student(world["sections"]["Basic 1"])
    make_student(world["sections"]["Basic 1"], "Second", "Child")
    single = client.get(f"/students/{student_id}/id-card.pdf", headers=director["h"])
    assert single.status_code == 200 and single.content.startswith(b"%PDF")
    batch = client.get(
        f"/students/id-cards/section/{world['sections']['Basic 1']}.pdf", headers=director["h"]
    )
    assert batch.status_code == 200 and batch.content.startswith(b"%PDF")
    empty = client.get(
        f"/students/id-cards/section/{world['sections']['JHS 2']}.pdf", headers=director["h"]
    )
    assert empty.status_code == 404


def test_behaviour_log_and_parent_notification(client, teacher, world):
    student_id, phone, _ = make_student(world["sections"]["Basic 1"])
    response = client.post(
        f"/students/{student_id}/behaviour",
        json={
            "kind": "negative",
            "category": "Lateness",
            "severity": "minor",
            "description": "Came late three days in a row",
            "notify_parent": True,
        },
        headers=teacher["h"],
    )
    assert response.status_code == 201 and response.json()["parent_notified"] is True
    with SessionLocal() as db:
        sms = db.query(Notification).filter(Notification.category == "behaviour").all()
        assert len(sms) == 1 and sms[0].recipient == "+233" + phone[1:]
    listing = client.get(f"/students/{student_id}/behaviour", headers=teacher["h"]).json()
    assert len(listing) == 1
    future = client.post(
        f"/students/{student_id}/behaviour",
        json={
            "kind": "positive",
            "category": "Helpful",
            "description": "Helped a classmate",
            "incident_date": str(date.today() + timedelta(days=2)),
        },
        headers=teacher["h"],
    )
    assert future.status_code == 422


def test_add_and_remove_guardians(client, director, world):
    student_id, _, _ = make_student(world["sections"]["Basic 1"], guardian_phone="0244000111")
    added = client.post(
        f"/students/{student_id}/guardians",
        json={
            "full_name": "Mama Esi",
            "phone": "0244000222",
            "relationship": "Mother",
            "is_primary": True,
        },
        headers=director["h"],
    )
    assert added.status_code == 201
    guardians = added.json()["student"]["guardians"]
    primary = [g for g in guardians if g["is_primary"]]
    assert len(guardians) == 2 and len(primary) == 1 and primary[0]["full_name"] == "Mama Esi"
    guardian_id = primary[0]["id"]
    removed = client.delete(
        f"/students/{student_id}/guardians/{guardian_id}", headers=director["h"]
    )
    assert removed.status_code == 204
    detail = client.get(f"/students/{student_id}", headers=director["h"]).json()
    assert len(detail["guardians"]) == 1 and detail["guardians"][0]["is_primary"] is True
    last = detail["guardians"][0]["id"]
    assert (
        client.delete(f"/students/{student_id}/guardians/{last}", headers=director["h"]).status_code
        == 409
    )


def test_student_login_creation(client, director, world):
    student_id, _, _ = make_student(world["sections"]["Basic 1"])
    created = client.post(
        f"/students/{student_id}/login", json={"phone": "0244777000"}, headers=director["h"]
    )
    assert created.status_code == 201
    again = client.post(
        f"/students/{student_id}/login", json={"phone": "0244777001"}, headers=director["h"]
    )
    assert again.status_code == 409
    token = client.post(
        "/auth/login",
        json={"identifier": "0244777000", "password": created.json()["temporary_password"]},
    )
    assert token.status_code == 200 and token.json()["user"]["role"] == "student"


def test_admission_workflow_end_to_end(client, director, world):
    application = {
        "first_name": "Efua",
        "last_name": "Mensah",
        "gender": "female",
        "date_of_birth": str(date.today() - timedelta(days=365 * 5)),
        "class_applied_id": 4,
        "guardian_name": "Kojo Mensah",
        "guardian_phone": "0551234567",
        "previous_school": "Tiny Tots",
    }
    submitted = client.post("/public/admissions", json=application)
    assert submitted.status_code == 201
    tracking = submitted.json()["tracking_number"]
    assert tracking.startswith("APP-")
    duplicate = client.post("/public/admissions", json=application)
    assert duplicate.status_code == 409
    status = client.get(
        "/public/admissions/track", params={"tracking_number": tracking, "phone": "0551234567"}
    )
    assert status.json()["status"] == "submitted"
    wrong_phone = client.get(
        "/public/admissions/track", params={"tracking_number": tracking, "phone": "0551111111"}
    )
    assert wrong_phone.status_code == 404
    headers = director["h"]
    listing = client.get("/admissions?status=submitted", headers=headers).json()
    application_id = listing["items"][0]["id"]
    enroll_early = client.post(
        f"/admissions/{application_id}/enroll",
        json={"section_id": world["sections"]["Basic 1"]},
        headers=headers,
    )
    assert enroll_early.status_code == 409
    jump = client.post(
        f"/admissions/{application_id}/status", json={"status": "accepted"}, headers=headers
    )
    assert jump.status_code == 409
    for step in ("under_review", "interview", "accepted"):
        moved = client.post(
            f"/admissions/{application_id}/status", json={"status": step}, headers=headers
        )
        assert moved.status_code == 200
    enrolled = client.post(
        f"/admissions/{application_id}/enroll",
        json={"section_id": world["sections"]["Basic 1"]},
        headers=headers,
    )
    assert enrolled.status_code == 200
    body = enrolled.json()
    assert body["index_number"].startswith("TST")
    assert body["new_parent_logins"][0]["phone"] == "+233551234567"
    twice = client.post(
        f"/admissions/{application_id}/enroll",
        json={"section_id": world["sections"]["Basic 1"]},
        headers=headers,
    )
    assert twice.status_code == 409
    final = client.get(
        "/public/admissions/track", params={"tracking_number": tracking, "phone": "0551234567"}
    ).json()
    assert final["status"] == "enrolled"
    with SessionLocal() as db:
        categories = {n.category for n in db.query(Notification)}
        assert "admission" in categories


def test_public_admission_validation_and_rate_limit(client, world, monkeypatch):
    body = {
        "first_name": "A",
        "last_name": "B",
        "gender": "male",
        "date_of_birth": str(date.today() + timedelta(days=1)),
        "class_applied_id": 4,
        "guardian_name": "Parent Name",
        "guardian_phone": "0551234567",
    }
    assert client.post("/public/admissions", json=body).status_code == 422
    body["date_of_birth"] = str(date.today() - timedelta(days=2000))
    body["class_applied_id"] = 9999
    assert client.post("/public/admissions", json=body).status_code == 422
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "public_rate_limit", 2)
    body["class_applied_id"] = 4
    codes = [
        client.post("/public/admissions", json={**body, "first_name": f"N{i}"}).status_code
        for i in range(4)
    ]
    assert 429 in codes


def test_parent_login_isolation_between_children(client, director, world):
    own, phone, creds = make_student(world["sections"]["Basic 1"], "Own", "Child")
    other, _, _ = make_student(world["sections"]["Basic 1"], "Other", "Child")
    with SessionLocal() as db:
        from app.models.core import User

        user = db.query(User).filter(User.phone == "+233" + phone[1:]).one()
        user.must_change_password = False
        db.commit()
    headers = login(client, phone, creds[0]["temporary_password"])
    assert client.get(f"/students/{own}", headers=headers).status_code == 200
    assert client.get(f"/students/{other}", headers=headers).status_code == 404
    assert client.get("/students", headers=headers).status_code == 403
