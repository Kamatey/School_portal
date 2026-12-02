from datetime import UTC, datetime, timedelta

from app.core.database import SessionLocal
from app.models.core import User
from tests.helpers import login, make_student
from tests.test_academics import assign


def setup_class(client, director, teacher, world, section_name="Basic 1"):
    section = world["sections"][section_name]
    for code in ("MATH", "ENG"):
        assign(client, director, teacher["staff_id"], section, world["subjects"][code])
    students = {}
    for first, last in (("Ama", "Asante"), ("Kofi", "Boateng"), ("Yaw", "Clarke")):
        sid, phone, creds = make_student(section, first, last)
        students[first] = {"id": sid, "phone": phone, "creds": creds}
    return section, students


def create_assessment(client, headers, world, section, code, kind, maximum, title=None):
    response = client.post(
        "/assessments",
        json={
            "title": title or f"{code} {kind}",
            "kind": kind,
            "section_id": section,
            "subject_id": world["subjects"][code],
            "max_score": maximum,
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def put_scores(client, headers, assessment_id, scores):
    return client.put(
        f"/assessments/{assessment_id}/scores",
        json={"entries": [{"student_id": s, "score": v} for s, v in scores.items()]},
        headers=headers,
    )


def enter_exam(client, headers, exam_id, subject_id, scores):
    return client.put(
        f"/exams/{exam_id}/scores",
        json={
            "entries": [
                {"student_id": s, "subject_id": subject_id, "score": v} for s, v in scores.items()
            ]
        },
        headers=headers,
    )


def open_exam(client, director, kind="end_term", name="End of Term 1"):
    exam = client.post("/exams", json={"name": name, "kind": kind}, headers=director["h"]).json()
    assert exam["status"] == "draft"
    client.post(f"/exams/{exam['id']}/status", json={"status": "open"}, headers=director["h"])
    return exam["id"]


def full_term(client, director, teacher, world):
    section, students = setup_class(client, director, teacher, world)
    ama, kofi, yaw = (students[n]["id"] for n in ("Ama", "Kofi", "Yaw"))
    classwork = create_assessment(client, teacher["h"], world, section, "MATH", "classwork", 20)
    test = create_assessment(client, teacher["h"], world, section, "MATH", "test", 30)
    put_scores(client, teacher["h"], classwork, {ama: 18, kofi: 10, yaw: 10})
    put_scores(client, teacher["h"], test, {ama: 27, kofi: 15, yaw: 15})
    exam_id = open_exam(client, director)
    enter_exam(
        client, teacher["h"], exam_id, world["subjects"]["MATH"], {ama: 90, kofi: 60, yaw: 60}
    )
    enter_exam(
        client, teacher["h"], exam_id, world["subjects"]["ENG"], {ama: 50, kofi: 80, yaw: 70}
    )
    return section, students


def test_score_entry_validation_and_teacher_scope(client, director, teacher, teacher2, world):
    section, students = setup_class(client, director, teacher, world)
    ama = students["Ama"]["id"]
    assessment = create_assessment(client, teacher["h"], world, section, "MATH", "quiz", 10)
    assert put_scores(client, teacher["h"], assessment, {ama: 11}).status_code == 422
    assert put_scores(client, teacher["h"], assessment, {ama: -1}).status_code == 422
    assert put_scores(client, teacher["h"], assessment, {99999: 5}).status_code == 422
    assert put_scores(client, teacher2["h"], assessment, {ama: 5}).status_code == 403
    ok = put_scores(client, teacher["h"], assessment, {ama: 7.5})
    assert ok.json() == {"created": 1, "updated": 0}
    redo = put_scores(client, teacher["h"], assessment, {ama: 8})
    assert redo.json() == {"created": 0, "updated": 1}
    sheet = client.get(f"/assessments/{assessment}", headers=teacher["h"]).json()
    assert sheet["students"][0]["score"] == 8
    assert (
        client.post(
            "/assessments",
            json={
                "title": "Science quiz",
                "kind": "quiz",
                "section_id": section,
                "subject_id": world["subjects"]["SCI"],
                "max_score": 10,
            },
            headers=teacher["h"],
        ).status_code
        == 403
    )


def test_assessment_creation_is_idempotent_with_client_id(client, director, teacher, world):
    section, _ = setup_class(client, director, teacher, world)
    body = {
        "title": "Offline quiz",
        "kind": "quiz",
        "section_id": section,
        "subject_id": world["subjects"]["MATH"],
        "max_score": 10,
        "client_id": "9b2b8c1e-1c5e-4f0b-9c55-0f5f5c1a7a11",
    }
    first = client.post("/assessments", json=body, headers=teacher["h"])
    second = client.post("/assessments", json=body, headers=teacher["h"])
    assert first.status_code == 201 and second.status_code == 200
    assert first.json()["id"] == second.json()["id"]


def test_exam_marks_need_open_exam(client, director, teacher, world):
    section, students = setup_class(client, director, teacher, world)
    exam = client.post(
        "/exams", json={"name": "Mid", "kind": "midterm"}, headers=director["h"]
    ).json()
    ama = students["Ama"]["id"]
    math = world["subjects"]["MATH"]
    draft = enter_exam(client, teacher["h"], exam["id"], math, {ama: 50})
    assert draft.status_code == 409 and draft.json()["error"]["code"] == "exam_not_open"
    client.post(f"/exams/{exam['id']}/status", json={"status": "open"}, headers=director["h"])
    assert enter_exam(client, teacher["h"], exam["id"], math, {ama: 101}).status_code == 422
    assert enter_exam(client, teacher["h"], exam["id"], math, {ama: 50}).status_code == 200
    client.post(f"/exams/{exam['id']}/status", json={"status": "closed"}, headers=director["h"])
    assert enter_exam(client, teacher["h"], exam["id"], math, {ama: 60}).status_code == 409
    assert (
        client.post(
            "/exams", json={"name": "x", "kind": "midterm"}, headers=teacher["h"]
        ).status_code
        == 403
    )


def test_results_compute_positions_grades_and_ties(client, director, teacher, world):
    section, students = full_term(client, director, teacher, world)
    computed = client.post(
        "/results/compute",
        json={"term_id": world["term_id"], "section_id": section},
        headers=teacher["h"],
    )
    assert computed.status_code == 200 and computed.json() == {"students_ranked": 3, "subjects": 2}
    ama, kofi, yaw = (students[n]["id"] for n in ("Ama", "Kofi", "Yaw"))
    card = client.get(
        f"/results/report-card/{ama}", params={"term_id": world["term_id"]}, headers=teacher["h"]
    ).json()
    math = next(s for s in card["subjects"] if s["subject"] == "Mathematics")
    english = next(s for s in card["subjects"] if s["subject"] == "English Language")
    assert math["class_score"] == 27.0 and math["exam_score"] == 63.0 and math["total"] == 90.0
    assert math["grade"] == "1" and math["position"] == 1
    assert english["class_score"] is None and english["exam_score"] == 35.0
    assert card["total_score"] == 125.0 and card["position"] == 1 and card["class_size"] == 3
    kofi_card = client.get(
        f"/results/report-card/{kofi}", params={"term_id": world["term_id"]}, headers=teacher["h"]
    ).json()
    yaw_card = client.get(
        f"/results/report-card/{yaw}", params={"term_id": world["term_id"]}, headers=teacher["h"]
    ).json()
    kofi_math = next(s for s in kofi_card["subjects"] if s["subject"] == "Mathematics")
    yaw_math = next(s for s in yaw_card["subjects"] if s["subject"] == "Mathematics")
    assert kofi_math["total"] == yaw_math["total"] == 57.0
    assert kofi_math["position"] == yaw_math["position"] == 2
    assert kofi_math["grade"] == "5"
    assert (kofi_card["position"], yaw_card["position"]) == (2, 3)


def test_recompute_replaces_results_and_keeps_remarks(client, director, teacher, world):
    section, students = full_term(client, director, teacher, world)
    ama = students["Ama"]["id"]
    body = {"term_id": world["term_id"], "section_id": section}
    client.post("/results/compute", json=body, headers=teacher["h"])
    remark = client.put(
        "/results/remarks",
        json={"term_id": world["term_id"], "student_id": ama, "class_teacher_remark": "Excellent"},
        headers=teacher["h"],
    )
    assert remark.status_code == 200
    head_denied = client.put(
        "/results/remarks",
        json={"term_id": world["term_id"], "student_id": ama, "headmaster_remark": "Keep it up"},
        headers=teacher["h"],
    )
    assert head_denied.status_code == 422
    client.put(
        "/results/remarks",
        json={"term_id": world["term_id"], "student_id": ama, "headmaster_remark": "Keep it up"},
        headers=director["h"],
    )
    client.post("/results/compute", json=body, headers=teacher["h"])
    client.post("/results/compute", json=body, headers=teacher["h"])
    card = client.get(
        f"/results/report-card/{ama}", params={"term_id": world["term_id"]}, headers=teacher["h"]
    ).json()
    assert card["class_teacher_remark"] == "Excellent" and card["headmaster_remark"] == "Keep it up"
    assert len(card["subjects"]) == 2


def test_publish_controls_parent_visibility_and_locks_editing(client, director, teacher, world):
    section, students = full_term(client, director, teacher, world)
    ama = students["Ama"]
    body = {"term_id": world["term_id"], "section_id": section}
    early = client.post("/results/publish", json=body, headers=director["h"])
    assert early.status_code == 409 and early.json()["error"]["code"] == "not_computed"
    client.post("/results/compute", json=body, headers=teacher["h"])
    with SessionLocal() as db:
        user = db.query(User).filter(User.phone == "+233" + ama["phone"][1:]).one()
        user.must_change_password = False
        db.commit()
    parent = login(client, ama["phone"], ama["creds"][0]["temporary_password"])
    assert client.get(f"/portal/children/{ama['id']}/results", headers=parent).json() == []
    hidden = client.get(
        f"/portal/children/{ama['id']}/report-card",
        params={"term_id": world["term_id"]},
        headers=parent,
    )
    assert hidden.status_code == 404
    assert client.post("/results/publish", json=body, headers=teacher["h"]).status_code == 403
    assert client.post("/results/publish", json=body, headers=director["h"]).status_code == 200
    assert client.post("/results/publish", json=body, headers=director["h"]).status_code == 409
    listing = client.get(f"/portal/children/{ama['id']}/results", headers=parent).json()
    assert listing[0]["position"] == 1
    card = client.get(
        f"/portal/children/{ama['id']}/report-card",
        params={"term_id": world["term_id"]},
        headers=parent,
    )
    assert card.status_code == 200 and card.json()["position"] == 1
    pdf = client.get(
        f"/portal/children/{ama['id']}/report-card/pdf",
        params={"term_id": world["term_id"]},
        headers=parent,
    )
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    other = students["Kofi"]["id"]
    assert (
        client.get(
            f"/portal/children/{other}/report-card",
            params={"term_id": world["term_id"]},
            headers=parent,
        ).status_code
        == 404
    )
    locked = put_scores(
        client,
        teacher["h"],
        client.get("/assessments", headers=teacher["h"]).json()[0]["id"],
        {ama["id"]: 5},
    )
    assert locked.status_code == 409 and locked.json()["error"]["code"] == "results_published"
    assert client.post("/results/compute", json=body, headers=teacher["h"]).status_code == 409
    assert client.post("/results/unpublish", json=body, headers=director["h"]).status_code == 200
    assert client.post("/results/compute", json=body, headers=teacher["h"]).status_code == 200


def test_report_card_pdf_for_staff_and_missing_results(client, director, teacher, world):
    section, students = full_term(client, director, teacher, world)
    ama = students["Ama"]["id"]
    missing = client.get(
        f"/results/report-card/{ama}", params={"term_id": world["term_id"]}, headers=teacher["h"]
    )
    assert missing.status_code == 404
    client.post(
        "/results/compute",
        json={"term_id": world["term_id"], "section_id": section},
        headers=teacher["h"],
    )
    pdf = client.get(
        f"/results/report-card/{ama}/pdf",
        params={"term_id": world["term_id"]},
        headers=teacher["h"],
    )
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")


def test_broadsheet_and_transcript(client, director, teacher, world):
    section, students = full_term(client, director, teacher, world)
    client.post(
        "/results/compute",
        json={"term_id": world["term_id"], "section_id": section},
        headers=teacher["h"],
    )
    sheet = client.get(
        "/results/broadsheet",
        params={"term_id": world["term_id"], "section_id": section},
        headers=teacher["h"],
    ).json()
    assert [s["name"] for s in sheet["subjects"]] == ["English Language", "Mathematics"]
    assert [r["name"] for r in sheet["rows"]][0] == "Asante Ama"
    assert sheet["rows"][0]["scores"] == [35.0, 90.0] and sheet["rows"][0]["total"] == 125.0
    transcript = client.get(
        f"/results/transcript/{students['Ama']['id']}", headers=teacher["h"]
    ).json()
    assert len(transcript["terms"]) == 1 and transcript["terms"][0]["position"] == 1
    pdf = client.get(f"/results/transcript/{students['Ama']['id']}/pdf", headers=teacher["h"])
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    excel = client.get(
        "/exports/broadsheet.xlsx",
        params={"term_id": world["term_id"], "section_id": section},
        headers=director["h"],
    )
    assert excel.status_code == 200 and excel.content[:2] == b"PK"


def test_bece_mock_tracking_and_analysis(client, director, world):
    section = world["sections"]["JHS 3"]
    ids = [make_student(section, f"Pupil{i}", "Jhs")[0] for i in range(3)]
    strong, middle, weak = ids
    exam1 = open_exam(client, director, kind="mock", name="Mock 1")
    exam2 = open_exam(client, director, kind="mock", name="Mock 2")
    plan = {
        exam1: {strong: 85, middle: 62, weak: 30},
        exam2: {strong: 90, middle: 75, weak: 52},
    }
    for exam_id, scores in plan.items():
        for code in ("ENG", "MATH", "SCI", "SOC", "RME", "ICT"):
            response = enter_exam(client, director["h"], exam_id, world["subjects"][code], scores)
            assert response.status_code == 200, response.text
    analysis = client.get(
        "/bece/mock-analysis", params={"academic_year_id": world["year_id"]}, headers=director["h"]
    )
    assert analysis.status_code == 200
    data = analysis.json()
    assert data["class"] == "JHS 3" and len(data["mock_exams"]) == 2
    first = {s["student_id"]: s for s in data["mock_exams"][0]["students"]}
    assert first[strong]["aggregate"] == 6
    assert first[middle]["aggregate"] == 6 * 4
    assert first[weak]["aggregate"] == 6 * 9
    assert first[strong]["position"] == 1 and first[weak]["position"] == 3
    assert data["mock_exams"][0]["at_risk"] == [weak]
    trend = data["trend"][str(middle)]
    assert [p["aggregate"] for p in trend] == [24, 12]
    maths = next(s for s in data["mock_exams"][0]["subject_stats"] if s["subject"] == "Mathematics")
    assert maths["average_percentage"] == 59.0
    assert abs(maths["credit_pass_rate"] - 66.7) < 0.1


def test_offline_sync_applies_duplicates_conflicts_and_rejections(
    client, director, teacher, teacher2, world
):
    section, students = setup_class(client, director, teacher, world)
    ama, kofi = students["Ama"]["id"], students["Kofi"]["id"]
    assessment = create_assessment(client, teacher["h"], world, section, "MATH", "test", 50)
    now = datetime.now(UTC)
    old = (now - timedelta(hours=3)).isoformat()
    recent = (now + timedelta(minutes=5)).isoformat()
    put_scores(client, teacher["h"], assessment, {kofi: 40})

    def entry(client_id, student, score, when, **extra):
        return {
            "client_id": client_id,
            "kind": "assessment",
            "assessment_id": assessment,
            "student_id": student,
            "score": score,
            "client_updated_at": when,
            **extra,
        }

    ids = [f"00000000-0000-4000-8000-00000000000{i}" for i in range(1, 6)]
    push = {
        "device_id": "phone-1",
        "entries": [
            entry(ids[0], ama, 33, old),
            entry(ids[1], kofi, 12, old),
            entry(ids[2], kofi, 45, recent),
            entry(ids[3], ama, 999, old),
            entry(ids[4], 424242, 5, old),
        ],
    }
    response = client.post("/sync/scores", json=push, headers=teacher["h"])
    assert response.status_code == 200, response.text
    results = {r["client_id"]: r for r in response.json()["results"]}
    assert results[ids[0]]["status"] == "applied"
    assert results[ids[1]]["status"] == "conflict" and results[ids[1]]["server_score"] == 40.0
    assert results[ids[2]]["status"] == "applied"
    assert results[ids[3]]["status"] == "rejected" and "invalid_score" in results[ids[3]]["detail"]
    assert results[ids[4]]["status"] == "rejected"
    sheet = client.get(f"/assessments/{assessment}", headers=teacher["h"]).json()
    scores = {s["student_id"]: s["score"] for s in sheet["students"]}
    assert scores[ama] == 33 and scores[kofi] == 45
    replay = client.post("/sync/scores", json=push, headers=teacher["h"])
    assert all(r["duplicate"] for r in replay.json()["results"])
    assert {r["client_id"]: r["status"] for r in replay.json()["results"]} == {
        k: v["status"] for k, v in results.items()
    }
    intruder = client.post(
        "/sync/scores",
        json={"entries": [entry("00000000-0000-4000-8000-0000000000aa", ama, 10, recent)]},
        headers=teacher2["h"],
    )
    assert intruder.json()["results"][0]["status"] == "rejected"


def test_sync_can_target_offline_created_assessment_and_exam(client, director, teacher, world):
    section, students = setup_class(client, director, teacher, world)
    ama = students["Ama"]["id"]
    offline_id = "11111111-1111-4111-8111-111111111111"
    client.post(
        "/assessments",
        json={
            "title": "Created offline",
            "kind": "classwork",
            "section_id": section,
            "subject_id": world["subjects"]["MATH"],
            "max_score": 20,
            "client_id": offline_id,
        },
        headers=teacher["h"],
    )
    exam_id = open_exam(client, director)
    when = datetime.now(UTC).isoformat()
    response = client.post(
        "/sync/scores",
        json={
            "entries": [
                {
                    "client_id": "22222222-2222-4222-8222-222222222222",
                    "kind": "assessment",
                    "assessment_client_id": offline_id,
                    "student_id": ama,
                    "score": 15,
                    "client_updated_at": when,
                },
                {
                    "client_id": "33333333-3333-4333-8333-333333333333",
                    "kind": "exam",
                    "exam_id": exam_id,
                    "subject_id": world["subjects"]["MATH"],
                    "student_id": ama,
                    "score": 77,
                    "client_updated_at": when,
                },
            ]
        },
        headers=teacher["h"],
    )
    assert [r["status"] for r in response.json()["results"]] == ["applied", "applied"]
    bad = client.post(
        "/sync/scores",
        json={
            "entries": [
                {
                    "client_id": "x",
                    "kind": "exam",
                    "student_id": 1,
                    "score": 1,
                    "client_updated_at": when,
                }
            ]
        },
        headers=teacher["h"],
    )
    assert bad.status_code == 422
    naive = client.post(
        "/sync/scores",
        json={
            "entries": [
                {
                    "client_id": "44444444-4444-4444-8444-444444444444",
                    "kind": "assessment",
                    "assessment_id": 1,
                    "student_id": ama,
                    "score": 1,
                    "client_updated_at": "2026-09-01T10:00:00",
                }
            ]
        },
        headers=teacher["h"],
    )
    assert naive.status_code == 422


def test_sync_bootstrap_gives_teacher_what_they_need_offline(
    client, director, teacher, teacher2, world
):
    section, students = setup_class(client, director, teacher, world)
    assessment = create_assessment(client, teacher["h"], world, section, "MATH", "quiz", 10)
    put_scores(client, teacher["h"], assessment, {students["Ama"]["id"]: 8})
    open_exam(client, director)
    data = client.get("/sync/bootstrap", headers=teacher["h"]).json()
    assert data["full_refresh"] is True
    assert [s["name"] for s in data["sections"]] == ["Basic 1 A"]
    assert len(data["students"]) == 3 and len(data["assessments"]) == 1 and len(data["scores"]) == 1
    assert len(data["open_exams"]) == 1 and data["grade_scales"]
    later = client.get(
        "/sync/bootstrap", params={"since": data["server_time"]}, headers=teacher["h"]
    ).json()
    assert later["full_refresh"] is False and later["students"] == [] and later["scores"] == []
    other = client.get("/sync/bootstrap", headers=teacher2["h"]).json()
    assert other["sections"] == [] and other["students"] == []


def test_top_students_weak_subjects_and_class_averages(client, director, teacher, world):
    section, students = full_term(client, director, teacher, world)
    client.post(
        "/results/compute",
        json={"term_id": world["term_id"], "section_id": section},
        headers=teacher["h"],
    )
    term = world["term_id"]
    top = client.get(
        "/analytics/performance/top-students",
        params={"term_id": term, "limit": 2},
        headers=director["h"],
    ).json()
    assert [t["name"] for t in top] == ["Ama Asante", "Kofi Boateng"]
    subjects = client.get(
        "/analytics/performance/subjects", params={"term_id": term}, headers=director["h"]
    ).json()
    assert subjects["weakest_first"][0]["subject"] == "English Language"
    averages = client.get(
        "/analytics/performance/class-averages", params={"term_id": term}, headers=director["h"]
    ).json()
    assert averages[0]["section"] == "Basic 1 A" and averages[0]["students"] == 3
