from datetime import date

from app.core.database import SessionLocal
from app.models.core import User
from app.models.enums import Role
from tests.helpers import login, make_staff, make_user


def test_admin_module_is_only_for_proprietor_and_headmaster(client, director, headmaster, teacher):
    assert client.get("/admin/school-profile", headers=director["h"]).status_code == 200
    assert client.get("/admin/school-profile", headers=headmaster["h"]).status_code == 200
    assert client.get("/admin/school-profile", headers=teacher["h"]).status_code == 403
    assert client.get("/admin/school-profile").status_code == 401


def test_parent_cannot_use_staff_setup_reads(client, world):
    from tests.helpers import login, make_student

    _, phone, creds = make_student(world["sections"]["Basic 1"])
    with SessionLocal() as db:
        user = db.query(User).filter(User.phone == "+233" + phone[1:]).one()
        user.must_change_password = False
        db.commit()
    headers = login(client, phone, creds[0]["temporary_password"])
    assert client.get("/setup/classes", headers=headers).status_code == 403


def test_school_profile_update_and_public_view(client, director):
    body = {
        "name": "Joy Preparatory School",
        "motto": "Knowledge and Virtue",
        "location": "Kumasi",
        "class_score_weight": 40,
        "exam_score_weight": 60,
    }
    response = client.put("/admin/school-profile", json=body, headers=director["h"])
    assert response.status_code == 200
    assert response.json()["name"] == "Joy Preparatory School"
    public = client.get("/public/school")
    assert public.status_code == 200
    assert public.json()["motto"] == "Knowledge and Virtue"
    assert "class_score_weight" not in public.json()


def test_school_profile_weights_must_add_to_100(client, director):
    body = {"name": "Joy", "class_score_weight": 40, "exam_score_weight": 40}
    assert client.put("/admin/school-profile", json=body, headers=director["h"]).status_code == 422


def test_logo_upload_validates_type_and_size(client, director):
    ok = client.post(
        "/admin/school-profile/logo",
        files={"file": ("logo.png", b"\x89PNG\r\n\x1a\n" + b"0" * 100, "image/png")},
        headers=director["h"],
    )
    assert ok.status_code == 200
    assert ok.json()["logo_path"].startswith("logo/")
    assert client.get("/public/school/logo").status_code == 200
    bad_type = client.post(
        "/admin/school-profile/logo",
        files={"file": ("logo.exe", b"MZ" + b"0" * 100, "application/octet-stream")},
        headers=director["h"],
    )
    assert bad_type.status_code == 422
    too_big = client.post(
        "/admin/school-profile/logo",
        files={"file": ("big.png", b"0" * (1024 * 1024 + 10), "image/png")},
        headers=director["h"],
    )
    assert too_big.status_code == 422
    assert too_big.json()["error"]["code"] == "file_too_large"


def test_academic_year_and_terms(client, director):
    headers = director["h"]
    year = client.post(
        "/admin/academic-years",
        json={"name": "2026/2027", "start_date": "2026-09-01", "end_date": "2027-07-31"},
        headers=headers,
    )
    assert year.status_code == 201
    year_id = year.json()["id"]
    duplicate = client.post(
        "/admin/academic-years",
        json={"name": "2026/2027", "start_date": "2026-09-01", "end_date": "2027-07-31"},
        headers=headers,
    )
    assert duplicate.status_code == 409
    bad_name = client.post(
        "/admin/academic-years",
        json={"name": "2026-27", "start_date": "2026-09-01", "end_date": "2027-07-31"},
        headers=headers,
    )
    assert bad_name.status_code == 422
    term1 = client.post(
        f"/admin/academic-years/{year_id}/terms",
        json={"number": 1, "start_date": "2026-09-01", "end_date": "2026-12-18"},
        headers=headers,
    )
    assert term1.status_code == 201
    overlap = client.post(
        f"/admin/academic-years/{year_id}/terms",
        json={"number": 2, "start_date": "2026-12-01", "end_date": "2027-03-01"},
        headers=headers,
    )
    assert overlap.status_code == 409
    outside = client.post(
        f"/admin/academic-years/{year_id}/terms",
        json={"number": 2, "start_date": "2028-01-01", "end_date": "2028-03-01"},
        headers=headers,
    )
    assert outside.status_code == 422
    term2 = client.post(
        f"/admin/academic-years/{year_id}/terms",
        json={"number": 2, "start_date": "2027-01-10", "end_date": "2027-04-09"},
        headers=headers,
    )
    assert term2.status_code == 201


def test_only_one_current_year_and_term(client, director):
    headers = director["h"]
    ids = []
    for name, start, end in (
        ("2025/2026", "2025-09-01", "2026-07-31"),
        ("2026/2027", "2026-09-01", "2027-07-31"),
    ):
        year = client.post(
            "/admin/academic-years",
            json={"name": name, "start_date": start, "end_date": end},
            headers=headers,
        ).json()
        term = client.post(
            f"/admin/academic-years/{year['id']}/terms",
            json={"number": 1, "start_date": start, "end_date": f"{start[:4]}-12-18"},
            headers=headers,
        ).json()
        ids.append((year["id"], term["id"]))
    for _year_id, term_id in ids:
        assert (
            client.post(f"/admin/terms/{term_id}/set-current", headers=headers).status_code == 200
        )
    current = client.get("/setup/current", headers=headers).json()
    assert current["term"]["id"] == ids[-1][1]
    assert current["academic_year"]["id"] == ids[-1][0]
    years = client.get("/setup/academic-years", headers=headers).json()
    assert sum(y["is_current"] for y in years) == 1


def test_seed_default_classes_houses_and_subjects(client, director):
    headers = director["h"]
    result = client.post("/admin/classes/seed-defaults", headers=headers).json()
    assert result["classes"] == 12 and result["houses"] == 4 and result["subjects"] >= 10
    again = client.post("/admin/classes/seed-defaults", headers=headers).json()
    assert again["houses"] == 0 and again["subjects"] == 0
    classes = client.get("/setup/classes", headers=headers).json()
    assert [c["name"] for c in classes][:4] == ["Creche", "KG1", "KG2", "Basic 1"]
    by_name = {c["name"]: c for c in classes}
    assert by_name["JHS 3"]["next_class_id"] is None
    assert by_name["Basic 6"]["next_class_id"] == by_name["JHS 1"]["id"]
    houses = client.get("/setup/houses", headers=headers).json()
    assert {h["name"] for h in houses} == {"Red", "Blue", "Green", "Yellow"}


def test_sections_crud_and_rules(client, director):
    headers = director["h"]
    client.post("/admin/classes/seed-defaults", headers=headers)
    class_id = client.get("/setup/classes", headers=headers).json()[3]["id"]
    created = client.post(
        "/admin/sections", json={"class_id": class_id, "name": "A", "capacity": 30}, headers=headers
    )
    assert created.status_code == 201
    assert created.json()["full_name"] == "Basic 1 A"
    assert (
        client.post(
            "/admin/sections", json={"class_id": class_id, "name": "A"}, headers=headers
        ).status_code
        == 409
    )
    section_id = created.json()["id"]
    patched = client.patch(f"/admin/sections/{section_id}", json={"capacity": 35}, headers=headers)
    assert patched.json()["capacity"] == 35
    assert client.delete(f"/admin/sections/{section_id}", headers=headers).status_code == 204


def test_cannot_delete_section_with_students(client, director, world):
    from tests.helpers import make_student

    make_student(world["sections"]["Basic 1"])
    response = client.delete(
        f"/admin/sections/{world['sections']['Basic 1']}", headers=director["h"]
    )
    assert response.status_code == 409


def test_subject_setup_rules(client, director):
    headers = director["h"]
    body = {"name": "Music", "code": "mus", "is_core": False, "levels": ["basic", "jhs"]}
    created = client.post("/admin/subjects", json=body, headers=headers)
    assert created.status_code == 201
    assert created.json()["code"] == "MUS"
    assert client.post("/admin/subjects", json=body, headers=headers).status_code == 409
    updated = client.put(
        f"/admin/subjects/{created.json()['id']}",
        json={**body, "name": "Music and Dance"},
        headers=headers,
    )
    assert updated.json()["name"] == "Music and Dance"


def test_subject_with_scores_cannot_be_deleted(client, director, world):
    from tests.helpers import login, make_staff

    subject_id = world["subjects"]["MATH"]
    _, staff_id = make_staff(Role.teacher, "0200000077")
    client.post(
        "/hr/assignments",
        json={
            "staff_id": staff_id,
            "section_id": world["sections"]["Basic 1"],
            "subject_id": subject_id,
        },
        headers=director["h"],
    )
    teacher_headers = login(client, "0200000077")
    created = client.post(
        "/assessments",
        json={
            "title": "Quiz",
            "kind": "quiz",
            "section_id": world["sections"]["Basic 1"],
            "subject_id": subject_id,
            "max_score": 10,
        },
        headers=teacher_headers,
    )
    assert created.status_code == 201
    response = client.delete(f"/admin/subjects/{subject_id}", headers=director["h"])
    assert response.status_code == 409


def test_house_and_hostel_setup(client, director):
    headers = director["h"]
    assert client.post("/admin/houses", json={"name": "Purple"}, headers=headers).status_code == 201
    assert client.post("/admin/houses", json={"name": "Purple"}, headers=headers).status_code == 409
    hostel = client.post(
        "/admin/hostels", json={"name": "Boys Hostel", "gender": "male"}, headers=headers
    )
    assert hostel.status_code == 201
    room = client.post(
        f"/admin/hostels/{hostel.json()['id']}/rooms",
        json={"name": "R1", "beds": 6},
        headers=headers,
    )
    assert room.status_code == 201
    assert (
        client.post(
            f"/admin/hostels/{hostel.json()['id']}/rooms",
            json={"name": "R1", "beds": 6},
            headers=headers,
        ).status_code
        == 409
    )
    listed = client.get("/setup/hostels", headers=headers).json()
    assert listed[0]["rooms"][0]["beds"] == 6


def test_roles_and_permissions_matrix(client, director, headmaster, teacher):
    matrix = client.get("/admin/roles", headers=headmaster["h"]).json()
    assert "scores.write" in matrix["roles"]["teacher"]
    assert "fees.manage" not in matrix["roles"]["teacher"]
    assert set(matrix["roles"]["parent"]) == set()
    denied = client.put(
        "/admin/roles/teacher/permissions",
        json={"permissions": ["students.read"]},
        headers=headmaster["h"],
    )
    assert denied.status_code == 403
    ok = client.put(
        "/admin/roles/teacher/permissions",
        json={"permissions": ["students.read"]},
        headers=director["h"],
    )
    assert ok.status_code == 200
    blocked = client.post(
        "/attendance/students",
        json={
            "section_id": 1,
            "date": str(date.today()),
            "records": [{"student_id": 1, "status": "present"}],
        },
        headers=teacher["h"],
    )
    assert blocked.status_code == 403
    assert "Missing permission" in blocked.json()["error"]["message"]


def test_permission_edit_validation(client, director):
    headers = director["h"]
    assert (
        client.put(
            "/admin/roles/teacher/permissions",
            json={"permissions": ["fly.planes"]},
            headers=headers,
        ).status_code
        == 422
    )
    assert (
        client.put(
            "/admin/roles/director/permissions", json={"permissions": []}, headers=headers
        ).status_code
        == 403
    )
    assert (
        client.put(
            "/admin/roles/parent/permissions",
            json={"permissions": ["students.read"]},
            headers=headers,
        ).status_code
        == 422
    )


def test_user_management_protections(client, director, headmaster, teacher):
    users = client.get("/admin/users", headers=director["h"]).json()
    assert len(users) == 3
    own = client.patch(
        f"/admin/users/{director['id']}", json={"is_active": False}, headers=director["h"]
    )
    assert own.status_code == 422
    by_headmaster = client.patch(
        f"/admin/users/{director['id']}", json={"is_active": False}, headers=headmaster["h"]
    )
    assert by_headmaster.status_code == 403
    promote = client.patch(
        f"/admin/users/{teacher['id']}", json={"role": "headmaster"}, headers=headmaster["h"]
    )
    assert promote.status_code == 403
    deactivated = client.patch(
        f"/admin/users/{teacher['id']}", json={"is_active": False}, headers=headmaster["h"]
    )
    assert deactivated.status_code == 200
    assert client.get("/auth/me", headers=teacher["h"]).status_code == 401


def test_director_can_deactivate_another_director(client, director):
    other = make_user(Role.director, "0200000099", "Second Director")
    other_headers = login(client, "0200000099")
    response = client.patch(
        f"/admin/users/{other}", json={"is_active": False}, headers=director["h"]
    )
    assert response.status_code == 200
    assert client.get("/auth/me", headers=other_headers).status_code == 401


def test_reset_password_forces_change_and_unlocks(client, director, teacher):
    reset = client.post(f"/admin/users/{teacher['id']}/reset-password", headers=director["h"])
    assert reset.status_code == 200
    temporary = reset.json()["temporary_password"]
    login = client.post("/auth/login", json={"identifier": "0200000003", "password": temporary})
    assert login.status_code == 200
    assert login.json()["must_change_password"] is True
    assert client.get("/auth/me", headers=teacher["h"]).status_code == 401


def test_grade_scale_replacement_validation(client, director):
    headers = director["h"]
    gap = {
        "boundaries": [
            {"min_score": 0, "max_score": 49, "grade": "F", "remark": "Fail"},
            {"min_score": 51, "max_score": 100, "grade": "P", "remark": "Pass"},
        ]
    }
    assert client.put("/admin/grade-scales/basic", json=gap, headers=headers).status_code == 422
    good = {
        "boundaries": [
            {"min_score": 0, "max_score": 49, "grade": "F", "remark": "Fail"},
            {"min_score": 50, "max_score": 100, "grade": "P", "remark": "Pass"},
        ]
    }
    assert client.put("/admin/grade-scales/basic", json=good, headers=headers).status_code == 200
    scale = client.get("/setup/grade-scales", headers=headers).json()
    basic = [g for g in scale if g["scheme"] == "basic"]
    assert len(basic) == 2
    assert client.put("/admin/grade-scales/nope", json=good, headers=headers).status_code == 404


def test_staff_creation_makes_login(client, director):
    response = client.post(
        "/hr/staff",
        json={
            "full_name": "New Teacher",
            "phone": "0245550000",
            "role": "teacher",
            "position": "Class Teacher",
            "employment_date": "2025-01-01",
        },
        headers=director["h"],
    )
    assert response.status_code == 201
    temporary = response.json()["temporary_password"]
    login = client.post("/auth/login", json={"identifier": "0245550000", "password": temporary})
    assert login.status_code == 200
    assert login.json()["must_change_password"] is True
    _, staff_id = make_staff(Role.teacher, "0245550001")
    assert staff_id
