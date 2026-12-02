import io
from datetime import date, timedelta

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.models.core import User
from tests.helpers import login, make_student


def assign(client, director, staff_id, section_id, subject_id):
    response = client.post(
        "/hr/assignments",
        json={"staff_id": staff_id, "section_id": section_id, "subject_id": subject_id},
        headers=director["h"],
    )
    assert response.status_code == 201, response.text
    return response.json()


def slot(
    world, staff_id=None, day=1, start="08:00:00", end="08:40:00", section="Basic 1", subject="MATH"
):
    return {
        "term_id": world["term_id"],
        "section_id": world["sections"][section],
        "subject_id": world["subjects"][subject],
        "teacher_id": staff_id,
        "day_of_week": day,
        "start_time": start,
        "end_time": end,
        "room": "Room 1",
    }


def test_timetable_clash_detection(client, director, teacher, world):
    headers = director["h"]
    first = client.post("/timetable", json=slot(world, teacher["staff_id"]), headers=headers)
    assert first.status_code == 201
    class_clash = client.post(
        "/timetable",
        json=slot(world, None, start="08:30:00", end="09:10:00", subject="ENG"),
        headers=headers,
    )
    assert class_clash.status_code == 409 and class_clash.json()["error"]["code"] == "class_clash"
    teacher_clash = client.post(
        "/timetable",
        json=slot(
            world,
            teacher["staff_id"],
            section="Basic 2",
            subject="ENG",
            start="08:20:00",
            end="09:00:00",
        ),
        headers=headers,
    )
    assert (
        teacher_clash.status_code == 409
        and teacher_clash.json()["error"]["code"] == "teacher_clash"
    )
    adjacent = client.post(
        "/timetable",
        json=slot(world, teacher["staff_id"], start="08:40:00", end="09:20:00", subject="ENG"),
        headers=headers,
    )
    assert adjacent.status_code == 201
    other_day = client.post(
        "/timetable", json=slot(world, teacher["staff_id"], day=2), headers=headers
    )
    assert other_day.status_code == 201
    bad_times = client.post(
        "/timetable",
        json=slot(world, None, day=3, start="10:00:00", end="09:00:00"),
        headers=headers,
    )
    assert bad_times.status_code == 422


def test_class_teacher_and_my_timetables(client, director, teacher, world):
    client.post("/timetable", json=slot(world, teacher["staff_id"]), headers=director["h"])
    client.post(
        "/timetable",
        json=slot(world, teacher["staff_id"], day=2, section="Basic 2", subject="ENG"),
        headers=director["h"],
    )
    class_view = client.get(
        f"/timetable/class/{world['sections']['Basic 1']}", headers=teacher["h"]
    ).json()
    assert len(class_view) == 1
    mine = client.get("/timetable/me", headers=teacher["h"]).json()
    assert [e["day_of_week"] for e in mine] == [1, 2]
    by_staff = client.get(f"/timetable/teacher/{teacher['staff_id']}", headers=director["h"]).json()
    assert len(by_staff) == 2


def test_timetable_update_and_delete(client, director, world):
    created = client.post("/timetable", json=slot(world), headers=director["h"]).json()
    changed = client.put(
        f"/timetable/{created['id']}",
        json=slot(world, day=4, start="09:00:00", end="09:40:00"),
        headers=director["h"],
    )
    assert changed.status_code == 200 and changed.json()["day_of_week"] == 4
    assert client.delete(f"/timetable/{created['id']}", headers=director["h"]).status_code == 204
    assert client.delete(f"/timetable/{created['id']}", headers=director["h"]).status_code == 404


def test_parent_sees_only_own_childs_class_timetable(client, director, world):
    client.post("/timetable", json=slot(world), headers=director["h"])
    client.post(
        "/timetable", json=slot(world, section="Basic 2", subject="ENG"), headers=director["h"]
    )
    _, phone, creds = make_student(world["sections"]["Basic 1"])
    with SessionLocal() as db:
        user = db.query(User).filter(User.phone == "+233" + phone[1:]).one()
        user.must_change_password = False
        db.commit()
    headers = login(client, phone, creds[0]["temporary_password"])
    assert (
        client.get(f"/timetable/class/{world['sections']['Basic 1']}", headers=headers).status_code
        == 200
    )
    assert (
        client.get(f"/timetable/class/{world['sections']['Basic 2']}", headers=headers).status_code
        == 404
    )


def test_exam_timetable(client, director, world):
    exam = client.post(
        "/exams",
        json={
            "name": "End of Term 1",
            "kind": "end_term",
            "start_date": "2026-12-01",
            "end_date": "2026-12-10",
        },
        headers=director["h"],
    ).json()
    class_id = client.get("/setup/classes", headers=director["h"]).json()[3]["id"]
    body = {
        "class_id": class_id,
        "subject_id": world["subjects"]["MATH"],
        "exam_date": "2026-12-02",
        "start_time": "09:00:00",
        "end_time": "11:00:00",
        "venue": "Hall",
    }
    assert (
        client.post(f"/exams/{exam['id']}/timetable", json=body, headers=director["h"]).status_code
        == 201
    )
    clash = {
        **body,
        "subject_id": world["subjects"]["ENG"],
        "start_time": "10:00:00",
        "end_time": "12:00:00",
    }
    assert (
        client.post(f"/exams/{exam['id']}/timetable", json=clash, headers=director["h"]).status_code
        == 409
    )
    duplicate = {**body, "exam_date": "2026-12-03"}
    assert (
        client.post(
            f"/exams/{exam['id']}/timetable", json=duplicate, headers=director["h"]
        ).status_code
        == 409
    )
    outside = {**body, "subject_id": world["subjects"]["ENG"], "exam_date": "2027-01-05"}
    assert (
        client.post(
            f"/exams/{exam['id']}/timetable", json=outside, headers=director["h"]
        ).status_code
        == 422
    )
    listing = client.get(f"/exams/{exam['id']}/timetable", headers=director["h"]).json()
    assert len(listing) == 1


def test_lesson_notes_upload_review_and_privacy(client, director, teacher, teacher2, world):
    data = {
        "term_id": world["term_id"],
        "subject_id": world["subjects"]["MATH"],
        "class_id": 4,
        "title": "Fractions week 1",
        "week": 1,
    }
    content = b"%PDF-1.4 lesson plan"
    uploaded = client.post(
        "/lesson-notes",
        data=data,
        files={"file": ("plan.pdf", io.BytesIO(content), "application/pdf")},
        headers=teacher["h"],
    )
    assert uploaded.status_code == 201, uploaded.text
    note_id = uploaded.json()["id"]
    assert client.get("/lesson-notes", headers=teacher["h"]).json()[0]["has_file"] is True
    assert client.get("/lesson-notes", headers=teacher2["h"]).json() == []
    assert client.get(f"/lesson-notes/{note_id}/file", headers=teacher2["h"]).status_code == 404
    download = client.get(f"/lesson-notes/{note_id}/file", headers=teacher["h"])
    assert download.status_code == 200 and download.content == content
    assert client.get("/lesson-notes", headers=director["h"]).json()[0]["id"] == note_id
    assert client.post(f"/lesson-notes/{note_id}/review", headers=teacher["h"]).status_code == 403
    reviewed = client.post(f"/lesson-notes/{note_id}/review", headers=director["h"])
    assert reviewed.json()["reviewed"] is True
    empty = client.post("/lesson-notes", data=data, headers=teacher["h"])
    assert empty.status_code == 422
    exe = client.post(
        "/lesson-notes",
        data=data,
        files={"file": ("virus.exe", io.BytesIO(b"MZ"), "application/octet-stream")},
        headers=teacher["h"],
    )
    assert exe.status_code == 422
    assert client.delete(f"/lesson-notes/{note_id}", headers=teacher2["h"]).status_code == 404
    assert client.delete(f"/lesson-notes/{note_id}", headers=teacher["h"]).status_code == 204


def parent_headers(client, phone, creds):
    with SessionLocal() as db:
        user = db.query(User).filter(User.phone == "+233" + phone[1:]).one()
        user.must_change_password = False
        db.commit()
    return login(client, phone, creds[0]["temporary_password"])


def test_homework_end_to_end(client, director, teacher, world):
    section = world["sections"]["Basic 1"]
    math = world["subjects"]["MATH"]
    student, phone, creds = make_student(section, "Kofi", "Mensah")
    other_student, _, _ = make_student(section, "Ama", "Owusu")
    due = date.today() + timedelta(days=3)
    denied = client.post(
        "/homework",
        data={
            "section_id": section,
            "subject_id": math,
            "title": "Fractions",
            "due_date": str(due),
        },
        headers=teacher["h"],
    )
    assert denied.status_code == 403
    assign(client, director, teacher["staff_id"], section, math)
    created = client.post(
        "/homework",
        data={
            "section_id": section,
            "subject_id": math,
            "title": "Fractions worksheet",
            "due_date": str(due),
            "max_score": 20,
            "description": "Page 12",
        },
        files={"file": ("sheet.pdf", io.BytesIO(b"%PDF-sheet"), "application/pdf")},
        headers=teacher["h"],
    )
    assert created.status_code == 201, created.text
    homework_id = created.json()["id"]
    parent = parent_headers(client, phone, creds)
    child = client.get("/portal/children", headers=parent).json()[0]
    assert child["id"] == student
    listing = client.get(f"/portal/children/{student}/homework", headers=parent).json()
    assert listing[0]["title"] == "Fractions worksheet" and listing[0]["submission"] is None
    assert client.get(f"/homework/{homework_id}/file", headers=parent).content == b"%PDF-sheet"
    forbidden = client.post(
        f"/portal/children/{other_student}/homework/{homework_id}/submit",
        data={"text": "hack"},
        headers=parent,
    )
    assert forbidden.status_code == 404
    empty = client.post(f"/portal/children/{student}/homework/{homework_id}/submit", headers=parent)
    assert empty.status_code == 422
    submitted = client.post(
        f"/portal/children/{student}/homework/{homework_id}/submit",
        data={"text": "My answers: 1/2, 3/4"},
        files={"file": ("answers.txt", io.BytesIO(b"answers"), "text/plain")},
        headers=parent,
    )
    assert submitted.status_code == 201 and submitted.json()["is_late"] is False
    sheet = client.get(f"/homework/{homework_id}/submissions", headers=teacher["h"]).json()
    by_name = {s["name"]: s for s in sheet["students"]}
    assert (
        by_name["Kofi Mensah"]["submitted"] is True and by_name["Ama Owusu"]["submitted"] is False
    )
    too_high = client.put(
        f"/homework/{homework_id}/submissions/{student}/mark",
        json={"score": 25},
        headers=teacher["h"],
    )
    assert too_high.status_code == 422
    marked = client.put(
        f"/homework/{homework_id}/submissions/{student}/mark",
        json={"score": 17, "feedback": "Good work"},
        headers=teacher["h"],
    )
    assert marked.status_code == 200
    after = client.get(f"/portal/children/{student}/homework", headers=parent).json()
    assert (
        after[0]["submission"]["score"] == 17 and after[0]["submission"]["feedback"] == "Good work"
    )
    resubmit = client.post(
        f"/portal/children/{student}/homework/{homework_id}/submit",
        data={"text": "changed my mind"},
        headers=parent,
    )
    assert resubmit.status_code == 409
    download = client.get(
        f"/homework/{homework_id}/submissions/{student}/file", headers=teacher["h"]
    )
    assert download.status_code == 200 and download.content == b"answers"
    assert (
        client.get(
            f"/homework/{homework_id}/submissions/{student}/file", headers=parent
        ).status_code
        == 200
    )
    assert (
        client.get(
            f"/homework/{homework_id}/submissions/{other_student}/file", headers=parent
        ).status_code
        == 404
    )


def test_late_homework_is_flagged(client, director, teacher, world):
    section = world["sections"]["Basic 1"]
    math = world["subjects"]["MATH"]
    student, phone, creds = make_student(section)
    assign(client, director, teacher["staff_id"], section, math)
    created = client.post(
        "/homework",
        data={
            "section_id": section,
            "subject_id": math,
            "title": "Soon",
            "due_date": str(date.today()),
        },
        headers=teacher["h"],
    ).json()
    with SessionLocal() as db:
        from app.models.academics import Homework

        db.get(Homework, created["id"]).due_date = date.today() - timedelta(days=2)
        db.commit()
    parent = parent_headers(client, phone, creds)
    response = client.post(
        f"/portal/children/{student}/homework/{created['id']}/submit",
        data={"text": "late answer"},
        headers=parent,
    )
    assert response.json()["is_late"] is True
    past = client.post(
        "/homework",
        data={
            "section_id": section,
            "subject_id": math,
            "title": "Old",
            "due_date": str(date.today() - timedelta(days=1)),
        },
        headers=teacher["h"],
    )
    assert past.status_code == 422


def test_upload_size_limit(client, director, teacher, world):
    section = world["sections"]["Basic 1"]
    math = world["subjects"]["MATH"]
    assign(client, director, teacher["staff_id"], section, math)
    limit = get_settings().max_upload_mb * 1024 * 1024
    response = client.post(
        "/homework",
        data={
            "section_id": section,
            "subject_id": math,
            "title": "Big",
            "due_date": str(date.today()),
        },
        files={"file": ("big.pdf", io.BytesIO(b"0" * (limit + 5)), "application/pdf")},
        headers=teacher["h"],
    )
    assert response.status_code == 422 and response.json()["error"]["code"] == "file_too_large"
