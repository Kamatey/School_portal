import csv
import io
from datetime import date, timedelta

from openpyxl import load_workbook

from app.core.database import SessionLocal
from app.models.students import Student
from tests.helpers import make_student
from tests.test_attendance import mark
from tests.test_fees import generate, pay, setup_fees


def weekdays_back(count):
    days = []
    day = date.today()
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    return sorted(days)


def test_ges_attendance_flags_pupils_below_95_percent(client, director, world):
    section = world["sections"]["Basic 1"]
    perfect, _, _ = make_student(section, "Perfect", "Pupil")
    weak, _, _ = make_student(section, "Often", "Away")
    days = weekdays_back(20)
    for index, day in enumerate(days):
        status = "absent" if index % 5 == 0 else "present"
        mark(
            client,
            director["h"],
            section,
            [{"student_id": perfect, "status": "present"}, {"student_id": weak, "status": status}],
            day,
        )
    report = client.get(
        "/analytics/ges/attendance",
        params={"start": str(days[0]), "end": str(days[-1])},
        headers=director["h"],
    ).json()
    row = next(s for s in report["sections"] if s["section"] == "Basic 1 A")
    assert row["school_days"] == 20 and row["students"] == 2
    assert row["average_attendance"] == 90.0 and row["meets_threshold"] is False
    assert row["students_below_threshold"] == 1
    assert row["below_threshold"][0]["name"] == "Often Away"
    assert row["below_threshold"][0]["attendance_percentage"] == 80.0
    empty = next(s for s in report["sections"] if s["section"] == "KG1 A")
    assert empty["school_days"] == 0 and empty["average_attendance"] is None
    lenient = client.get(
        "/analytics/ges/attendance",
        params={
            "start": str(days[0]),
            "end": str(days[-1]),
            "threshold": 80,
            "section_id": section,
        },
        headers=director["h"],
    ).json()
    assert lenient["sections"][0]["students_below_threshold"] == 0
    assert (
        client.get(
            "/analytics/ges/attendance",
            params={"start": "2026-02-01", "end": "2026-01-01"},
            headers=director["h"],
        ).status_code
        == 422
    )
    assert (
        client.get(
            "/analytics/ges/attendance",
            params={"start": "2024-01-01", "end": "2026-01-01"},
            headers=director["h"],
        ).status_code
        == 422
    )


def test_attendance_trend_series(client, director, world):
    section = world["sections"]["Basic 1"]
    student, _, _ = make_student(section)
    days = weekdays_back(3)
    for day, status in zip(days, ["present", "late", "absent"], strict=True):
        mark(client, director["h"], section, [{"student_id": student, "status": status}], day)
    series = client.get(
        "/analytics/attendance/trend",
        params={"start": str(days[0]), "end": str(days[-1])},
        headers=director["h"],
    ).json()["series"]
    assert [p["attendance_rate"] for p in series] == [100.0, 100.0, 0.0]


def test_ges_enrollment_and_staffing(client, director, teacher, world):
    make_student(world["sections"]["Basic 1"], "A", "One")
    make_student(world["sections"]["Basic 1"], "B", "Two")
    make_student(world["sections"]["JHS 2"], "C", "Three")
    with SessionLocal() as db:
        student = db.query(Student).filter(Student.first_name == "B").one()
        student.gender = "female"
        db.commit()
    enrollment = client.get("/analytics/ges/enrollment", headers=director["h"]).json()
    basic = next(c for c in enrollment["classes"] if c["class"] == "Basic 1")
    assert basic == {"class": "Basic 1", "rank": 4, "male": 1, "female": 1, "total": 2}
    assert enrollment["totals"]["total"] == 3 and enrollment["by_status"] == {"active": 3}
    staffing = client.get("/analytics/ges/staffing", headers=director["h"]).json()
    assert staffing["active_pupils"] == 3 and staffing["pupil_teacher_ratio"] == 3.0
    assert {r["role"] for r in staffing["by_role"]} == {"teacher"}


def test_finance_analytics_series(client, accountant, director, world):
    headers = accountant["h"]
    setup_fees(client, headers, world)
    student, _, _ = make_student(world["sections"]["Basic 1"])
    generate(client, headers, world)
    pay(client, headers, student, 200, "cash")
    pay(client, headers, student, 100, "momo_mtn")
    today = date.today()
    params = {"start": str(today - timedelta(days=30)), "end": str(today + timedelta(days=1))}
    collection = client.get("/analytics/finance/collection", params=params, headers=headers).json()
    assert (
        collection["monthly"][0]["collected"] == 300.0 and collection["monthly"][0]["payments"] == 2
    )
    assert [m["method"] for m in collection["by_method"]] == ["cash", "momo_mtn"]
    by_class = client.get(
        "/analytics/finance/by-class", params={"term_id": world["term_id"]}, headers=headers
    ).json()
    assert by_class[0]["class"] == "Basic 1" and by_class[0]["collection_rate"] == round(
        300 / 550 * 100, 1
    )
    assert by_class[0]["outstanding"] == 250.0


def test_analytics_requires_permission(client, teacher):
    assert client.get("/analytics/ges/enrollment", headers=teacher["h"]).status_code == 403
    assert client.get("/analytics/ges/enrollment").status_code == 401


def test_exports_in_all_formats(client, director, world):
    make_student(world["sections"]["Basic 1"], "Kofi", "Mensah")
    excel = client.get("/exports/students.xlsx", headers=director["h"])
    assert excel.status_code == 200 and "spreadsheetml" in excel.headers["content-type"]
    sheet = load_workbook(io.BytesIO(excel.content)).active
    rows = list(sheet.values)
    assert rows[0][0] == "Index number" and rows[1][2] == "Kofi" and rows[1][5] == "Basic 1 A"
    pdf = client.get("/exports/students.pdf", headers=director["h"])
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    text = client.get("/exports/students.csv", headers=director["h"])
    parsed = list(csv.reader(io.StringIO(text.content.decode("utf-8-sig"))))
    assert parsed[1][1] == "Mensah"
    assert "attachment" in excel.headers["content-disposition"]


def test_export_neutralises_spreadsheet_formulas(client, director, world):
    student, _, _ = make_student(world["sections"]["Basic 1"], "Evil", "Name")
    with SessionLocal() as db:
        db.get(Student, student).last_name = '=HYPERLINK("http://evil","x")'
        db.commit()
    excel = client.get("/exports/students.xlsx", headers=director["h"])
    sheet = load_workbook(io.BytesIO(excel.content)).active
    assert list(sheet.values)[1][1].startswith("'=")
    csv_text = client.get("/exports/students.csv", headers=director["h"]).content.decode(
        "utf-8-sig"
    )
    assert "'=HYPERLINK" in csv_text


def test_export_datasets_and_permissions(client, director, teacher, accountant, world):
    setup_fees(client, accountant["h"], world)
    student, _, _ = make_student(world["sections"]["Basic 1"])
    generate(client, accountant["h"], world, due_date=str(date.today() - timedelta(days=3)))
    pay(client, accountant["h"], student, 100)
    for dataset in ("payments", "defaulters", "staff", "enrollment"):
        response = client.get(f"/exports/{dataset}.xlsx", headers=director["h"])
        assert response.status_code == 200, dataset
    defaulters = list(
        load_workbook(
            io.BytesIO(client.get("/exports/defaulters.xlsx", headers=accountant["h"]).content)
        ).active.values
    )
    assert defaulters[1][3] == 450.0
    attendance = client.get(
        "/exports/attendance.pdf",
        params={"start": str(date.today() - timedelta(days=5)), "end": str(date.today())},
        headers=director["h"],
    )
    assert attendance.status_code == 200
    assert client.get("/exports/attendance.xlsx", headers=director["h"]).status_code == 422
    assert client.get("/exports/students.xlsx", headers=teacher["h"]).status_code == 403
    assert client.get("/exports/secrets.xlsx", headers=director["h"]).status_code == 404
    assert client.get("/exports/students.docx", headers=director["h"]).status_code == 404
    assert client.get("/exports/students.xlsx").status_code == 401
    client.put(
        "/admin/roles/accountant/permissions",
        json={"permissions": ["data.export", "fees.read"]},
        headers=director["h"],
    )
    assert client.get("/exports/payments.csv", headers=accountant["h"]).status_code == 200
    assert client.get("/exports/students.csv", headers=accountant["h"]).status_code == 403
