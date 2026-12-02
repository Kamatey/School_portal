from datetime import UTC, date, datetime, timedelta

from app.core.database import SessionLocal
from app.models.comms import Notification
from app.models.students import StudentAttendance
from tests.helpers import make_student


def mark(client, headers, section_id, records, day=None):
    return client.post(
        "/attendance/students",
        json={"section_id": section_id, "date": str(day or date.today()), "records": records},
        headers=headers,
    )


def sms_for(category):
    with SessionLocal() as db:
        return db.query(Notification).filter(Notification.category == category).all()


def test_mark_daily_attendance_and_sms_absent_parents(client, director, world):
    section = world["sections"]["Basic 1"]
    present, _, _ = make_student(section, "Here", "Child")
    absent, phone, _ = make_student(section, "Away", "Child")
    response = mark(
        client,
        director["h"],
        section,
        [
            {"student_id": present, "status": "present"},
            {"student_id": absent, "status": "absent", "note": "No word from parent"},
        ],
    )
    assert response.status_code == 200
    assert response.json() == {"created": 2, "updated": 0, "absence_notifications": 1}
    texts = sms_for("absence")
    assert len(texts) == 1
    assert texts[0].recipient == "+233" + phone[1:]
    assert "Away Child" in texts[0].body


def test_changing_absent_record_does_not_resend_sms(client, director, world):
    section = world["sections"]["Basic 1"]
    student, _, _ = make_student(section)
    mark(client, director["h"], section, [{"student_id": student, "status": "absent"}])
    mark(client, director["h"], section, [{"student_id": student, "status": "absent"}])
    mark(client, director["h"], section, [{"student_id": student, "status": "present"}])
    again = mark(client, director["h"], section, [{"student_id": student, "status": "absent"}])
    assert again.json()["absence_notifications"] == 0
    assert len(sms_for("absence")) == 1
    with SessionLocal() as db:
        assert db.query(StudentAttendance).count() == 1


def test_attendance_validation(client, director, world):
    section = world["sections"]["Basic 1"]
    other_section = world["sections"]["Basic 2"]
    student, _, _ = make_student(section)
    outsider, _, _ = make_student(other_section)
    headers = director["h"]
    future = mark(
        client,
        headers,
        section,
        [{"student_id": student, "status": "present"}],
        date.today() + timedelta(days=1),
    )
    assert future.status_code == 422
    wrong_class = mark(client, headers, section, [{"student_id": outsider, "status": "present"}])
    assert wrong_class.status_code == 422
    assert wrong_class.json()["error"]["code"] == "invalid_students"
    duplicate = mark(
        client,
        headers,
        section,
        [{"student_id": student, "status": "present"}, {"student_id": student, "status": "absent"}],
    )
    assert duplicate.status_code == 422
    bad_status = mark(client, headers, section, [{"student_id": student, "status": "sleeping"}])
    assert bad_status.status_code == 422
    empty = mark(client, headers, section, [])
    assert empty.status_code == 422


def test_teacher_can_only_mark_own_class(client, director, teacher, world):
    section = world["sections"]["Basic 1"]
    other = world["sections"]["Basic 2"]
    student, _, _ = make_student(section)
    denied = mark(client, teacher["h"], section, [{"student_id": student, "status": "present"}])
    assert denied.status_code == 403
    client.put(
        f"/hr/sections/{section}/class-teacher",
        json={"staff_id": teacher["staff_id"]},
        headers=director["h"],
    )
    allowed = mark(client, teacher["h"], section, [{"student_id": student, "status": "present"}])
    assert allowed.status_code == 200
    other_student, _, _ = make_student(other)
    assert (
        mark(
            client, teacher["h"], other, [{"student_id": other_student, "status": "present"}]
        ).status_code
        == 403
    )


def test_teacher_cannot_backdate_beyond_a_week(client, director, teacher, world):
    section = world["sections"]["Basic 1"]
    student, _, _ = make_student(section)
    client.put(
        f"/hr/sections/{section}/class-teacher",
        json={"staff_id": teacher["staff_id"]},
        headers=director["h"],
    )
    old = date.today() - timedelta(days=20)
    assert (
        mark(
            client, teacher["h"], section, [{"student_id": student, "status": "present"}], old
        ).status_code
        == 422
    )
    assert (
        mark(
            client, director["h"], section, [{"student_id": student, "status": "present"}], old
        ).status_code
        == 200
    )


def test_roster_shows_unmarked_students(client, director, world):
    section = world["sections"]["Basic 1"]
    marked, _, _ = make_student(section, "Marked", "A")
    make_student(section, "Unmarked", "B")
    mark(client, director["h"], section, [{"student_id": marked, "status": "late"}])
    roster = client.get(f"/attendance/students?section_id={section}", headers=director["h"]).json()
    statuses = {s["name"]: s["status"] for s in roster["students"]}
    assert statuses == {"Marked A": "late", "Unmarked B": None}


def test_student_summary_percentage(client, director, world):
    section = world["sections"]["Basic 1"]
    student, _, _ = make_student(section)
    today = date.today()
    for offset, status in enumerate(["present", "present", "late", "absent"]):
        mark(
            client,
            director["h"],
            section,
            [{"student_id": student, "status": status}],
            today - timedelta(days=offset),
        )
    summary = client.get(
        f"/attendance/students/{student}/summary",
        params={"start": str(today - timedelta(days=10)), "end": str(today)},
        headers=director["h"],
    ).json()
    assert summary["days_recorded"] == 4
    assert summary["attendance_percentage"] == 75.0
    bad = client.get(
        f"/attendance/students/{student}/summary",
        params={"start": str(today), "end": str(today - timedelta(days=1))},
        headers=director["h"],
    )
    assert bad.status_code == 422


def test_biometric_punches_mark_present_or_late(client, world):
    section = world["sections"]["Basic 1"]
    early, _, _ = make_student(section, "Early", "Bird")
    late, _, _ = make_student(section, "Late", "Comer")
    with SessionLocal() as db:
        from app.models.students import Student

        indexes = {sid: db.get(Student, sid).index_number for sid in (early, late)}
    today = date.today()
    headers = {"X-Device-Key": "device-key-1"}
    body = {
        "punches": [
            {
                "index_number": indexes[early],
                "timestamp": datetime(
                    today.year, today.month, today.day, 7, 40, tzinfo=UTC
                ).isoformat(),
            },
            {
                "index_number": indexes[late],
                "timestamp": datetime(
                    today.year, today.month, today.day, 8, 45, tzinfo=UTC
                ).isoformat(),
            },
            {
                "index_number": "NOPE0001",
                "timestamp": datetime(
                    today.year, today.month, today.day, 8, 0, tzinfo=UTC
                ).isoformat(),
            },
        ]
    }
    response = client.post("/attendance/biometric", json=body, headers=headers)
    assert response.status_code == 200
    results = {r["index_number"]: r["result"] for r in response.json()["results"]}
    assert results[indexes[early]] == "present"
    assert results[indexes[late]] == "late"
    assert results["NOPE0001"] == "unknown_student"
    repeat = client.post("/attendance/biometric", json=body, headers=headers)
    assert {
        r["result"] for r in repeat.json()["results"] if r["index_number"] == indexes[early]
    } == {"duplicate"}


def test_biometric_requires_device_key(client, world):
    body = {"punches": [{"index_number": "X", "timestamp": "2026-09-01T07:00:00+00:00"}]}
    assert client.post("/attendance/biometric", json=body).status_code == 403
    assert (
        client.post(
            "/attendance/biometric", json=body, headers={"X-Device-Key": "wrong"}
        ).status_code
        == 403
    )


def test_close_day_marks_unrecorded_pupils_absent_and_sends_sms(client, director, world):
    section = world["sections"]["Basic 1"]
    here, _, _ = make_student(section, "Here", "X")
    gone, phone, _ = make_student(section, "Gone", "Y")
    mark(client, director["h"], section, [{"student_id": here, "status": "present"}])
    response = client.post(
        "/attendance/close-day",
        json={"date": str(date.today()), "section_ids": [section]},
        headers=director["h"],
    )
    assert response.json() == {"marked_absent": 1, "absence_notifications": 1}
    texts = sms_for("absence")
    assert [t.recipient for t in texts] == ["+233" + phone[1:]]
    again = client.post(
        "/attendance/close-day",
        json={"date": str(date.today()), "section_ids": [section]},
        headers=director["h"],
    )
    assert again.json()["marked_absent"] == 0
