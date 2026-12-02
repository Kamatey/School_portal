from datetime import UTC, datetime, timedelta

from app.core.database import SessionLocal
from app.models.comms import Notification
from app.services import notifications
from tests.helpers import make_student
from tests.test_academics import assign, parent_headers


class FlakyProvider:
    def __init__(self, fail_for=()):
        self.fail_for = set(fail_for)
        self.sent = []

    def send(self, notification):
        if notification.recipient in self.fail_for:
            raise RuntimeError("gateway timeout")
        self.sent.append(notification.recipient)
        return f"ref-{len(self.sent)}"


def bulk(client, headers, **body):
    payload = {
        "channel": "sms",
        "audience": "all_parents",
        "body": "School reopens on Monday",
        **body,
    }
    return client.post("/communications/bulk", json=payload, headers=headers)


def test_bulk_sms_reaches_each_parent_once(client, director, world):
    section = world["sections"]["Basic 1"]
    make_student(section, "A", "One", guardian_phone="0244000001")
    make_student(world["sections"]["Basic 2"], "B", "One", guardian_phone="0244000001")
    make_student(section, "C", "Two", guardian_phone="0244000002")
    make_student(world["sections"]["KG1"], "D", "Three", guardian_phone="0244000003")
    everyone = bulk(client, director["h"])
    assert everyone.status_code == 201 and everyone.json()["queued"] == 3
    only_section = bulk(client, director["h"], audience="section", section_id=section)
    assert only_section.json()["queued"] == 2
    status = client.get(
        f"/communications/bulk/{everyone.json()['bulk_message_id']}", headers=director["h"]
    ).json()
    assert status["recipient_count"] == 3 and status["delivery"] == {"queued": 3}


def test_bulk_audience_rules(client, director, teacher, accountant, world):
    section = world["sections"]["Basic 1"]
    make_student(section, guardian_phone="0244000001")
    assert bulk(client, teacher["h"]).status_code == 403
    assert bulk(client, teacher["h"], audience="section", section_id=section).status_code == 403
    assign(client, director, teacher["staff_id"], section, world["subjects"]["MATH"])
    assert bulk(client, teacher["h"], audience="section", section_id=section).status_code == 201
    assert bulk(client, director["h"], audience="section").status_code == 422
    empty = bulk(client, director["h"], audience="section", section_id=world["sections"]["Basic 2"])
    assert empty.status_code == 422 and empty.json()["error"]["code"] == "no_recipients"
    custom = bulk(client, director["h"], audience="custom", recipients=["0244999999", "bad"])
    assert custom.status_code == 201
    assert custom.json()["queued"] == 1 and custom.json()["skipped_invalid"] == 1
    assert bulk(client, director["h"], channel="push").status_code == 422
    whatsapp = bulk(client, accountant["h"], channel="whatsapp")
    assert whatsapp.status_code == 201


def test_bulk_to_staff_and_defaulters(client, director, teacher, accountant, world):
    staff = bulk(client, director["h"], audience="all_staff")
    assert staff.json()["queued"] == 2
    from tests.test_fees import generate, setup_fees

    setup_fees(client, accountant["h"], world)
    make_student(world["sections"]["Basic 1"], "Owes", "Fees", guardian_phone="0244000009")
    make_student(world["sections"]["Basic 1"], "Fine", "Pupil", guardian_phone="0244000010")
    generate(client, accountant["h"], world)
    owing = bulk(client, accountant["h"], audience="defaulters")
    assert owing.json()["queued"] == 2


def test_dispatch_marks_sent_and_retries_then_fails(client, director, world):
    make_student(world["sections"]["Basic 1"], guardian_phone="0244000001")
    make_student(world["sections"]["Basic 1"], "X", "Y", guardian_phone="0244000002")
    provider = FlakyProvider(fail_for={"+233244000002"})
    notifications.set_provider_override(provider)
    bulk(client, director["h"])
    first = client.post("/communications/dispatch", headers=director["h"]).json()
    assert first == {"processed": 2, "sent": 1, "failed": 0, "retry_later": 1}
    client.post("/communications/dispatch", headers=director["h"])
    third = client.post("/communications/dispatch", headers=director["h"]).json()
    assert third["failed"] == 1
    assert provider.sent == ["+233244000001"]
    failed = client.get("/communications/outbox?status=failed", headers=director["h"]).json()
    assert failed["total"] == 1 and failed["items"][0]["error"] == "gateway timeout"
    provider.fail_for.clear()
    note_id = failed["items"][0]["id"]
    assert (
        client.post(f"/communications/outbox/{note_id}/retry", headers=director["h"]).status_code
        == 200
    )
    again = client.post("/communications/dispatch", headers=director["h"]).json()
    assert again["sent"] == 1
    assert (
        client.post(f"/communications/outbox/{note_id}/retry", headers=director["h"]).status_code
        == 422
    )


def test_dispatch_is_safe_with_nothing_queued(client, director):
    assert client.post("/communications/dispatch", headers=director["h"]).json()["processed"] == 0


def test_parent_and_class_teacher_can_chat(client, director, teacher, teacher2, world):
    section = world["sections"]["Basic 1"]
    student, phone, creds = make_student(section)
    client.put(
        f"/hr/sections/{section}/class-teacher",
        json={"staff_id": teacher["staff_id"]},
        headers=director["h"],
    )
    parent = parent_headers(client, phone, creds)
    contacts = client.get("/messages/contacts", headers=parent).json()
    assert [c["name"] for c in contacts] == ["Ama Teacher"]
    sent = client.post(
        "/messages",
        json={"recipient_id": teacher["id"], "body": "Is Kofi struggling?", "student_id": student},
        headers=parent,
    )
    assert sent.status_code == 201
    blocked = client.post(
        "/messages", json={"recipient_id": teacher2["id"], "body": "hi"}, headers=parent
    )
    assert blocked.status_code == 403
    assert client.get("/messages/unread-count", headers=teacher["h"]).json() == {"unread": 1}
    convo = client.get("/messages/conversations", headers=teacher["h"]).json()
    assert convo[0]["unread"] == 1 and convo[0]["last_message"] == "Is Kofi struggling?"
    reply = client.post(
        "/messages",
        json={"recipient_id": convo[0]["user_id"], "body": "He is doing well"},
        headers=teacher["h"],
    )
    assert reply.status_code == 201
    thread = client.get(f"/messages/with/{convo[0]['user_id']}", headers=teacher["h"]).json()
    assert [m["body"] for m in thread] == ["Is Kofi struggling?", "He is doing well"]
    assert client.get("/messages/unread-count", headers=teacher["h"]).json() == {"unread": 0}
    assert client.get("/messages/unread-count", headers=parent).json() == {"unread": 1}


def test_messaging_rules_between_other_roles(client, director, teacher, teacher2, world):
    section = world["sections"]["Basic 1"]
    _, phone, creds = make_student(section)
    _, other_phone, other_creds = make_student(world["sections"]["Basic 2"])
    assign(client, director, teacher["staff_id"], section, world["subjects"]["MATH"])
    parent_user = client.get("/auth/me", headers=parent_headers(client, phone, creds)).json()["id"]
    other_parent = client.get(
        "/auth/me", headers=parent_headers(client, other_phone, other_creds)
    ).json()["id"]
    assert (
        client.post(
            "/messages", json={"recipient_id": parent_user, "body": "Hello"}, headers=teacher["h"]
        ).status_code
        == 201
    )
    stranger = client.post(
        "/messages", json={"recipient_id": other_parent, "body": "Hello"}, headers=teacher["h"]
    )
    assert stranger.status_code == 403
    assert (
        client.post(
            "/messages",
            json={"recipient_id": teacher2["id"], "body": "Staff chat"},
            headers=teacher["h"],
        ).status_code
        == 201
    )
    assert (
        client.post(
            "/messages", json={"recipient_id": teacher["id"], "body": "me"}, headers=teacher["h"]
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/messages", json={"recipient_id": 9999, "body": "x"}, headers=teacher["h"]
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/messages", json={"recipient_id": teacher["id"], "body": ""}, headers=teacher2["h"]
        ).status_code
        == 422
    )


def test_message_sends_push_to_registered_devices(client, director, teacher):
    device = client.post(
        "/auth/devices",
        json={"token": "fcm-token-abcdefghij", "platform": "android"},
        headers=teacher["h"],
    )
    assert device.status_code == 204
    again = client.post(
        "/auth/devices",
        json={"token": "fcm-token-abcdefghij", "platform": "ios"},
        headers=teacher["h"],
    )
    assert again.status_code == 204
    client.post(
        "/messages",
        json={"recipient_id": teacher["id"], "body": "Staff meeting at 2"},
        headers=director["h"],
    )
    with SessionLocal() as db:
        pushes = db.query(Notification).filter(Notification.channel == "push").all()
        assert len(pushes) == 1 and pushes[0].recipient == "fcm-token-abcdefghij"


def test_announcements_audience_expiry_and_public_board(client, director, teacher, world):
    headers = director["h"]
    public = client.post(
        "/announcements",
        json={
            "title": "Open day",
            "body": "Come and visit us",
            "is_public": True,
            "is_pinned": True,
        },
        headers=headers,
    )
    assert public.status_code == 201
    client.post(
        "/announcements",
        json={"title": "Staff meeting", "body": "Friday 2pm", "audience": "staff"},
        headers=headers,
    )
    client.post(
        "/announcements",
        json={"title": "PTA", "body": "PTA meeting", "audience": "parents"},
        headers=headers,
    )
    past = datetime.now(UTC) - timedelta(days=2)
    client.post(
        "/announcements",
        json={
            "title": "Old news",
            "body": "Expired",
            "publish_at": (past - timedelta(days=3)).isoformat(),
            "expires_at": past.isoformat(),
            "is_public": True,
        },
        headers=headers,
    )
    future = datetime.now(UTC) + timedelta(days=5)
    client.post(
        "/announcements",
        json={
            "title": "Coming soon",
            "body": "Later",
            "publish_at": future.isoformat(),
            "is_public": True,
        },
        headers=headers,
    )
    site = client.get("/public/announcements").json()
    assert [a["title"] for a in site] == ["Open day"]
    staff_view = client.get("/announcements", headers=teacher["h"]).json()
    assert [a["title"] for a in staff_view][0] == "Open day"
    assert "Staff meeting" in [a["title"] for a in staff_view]
    _, phone, creds = make_student(world["sections"]["Basic 1"])
    parent_view = client.get("/announcements", headers=parent_headers(client, phone, creds)).json()
    assert {a["title"] for a in parent_view} == {"Open day", "PTA"}
    assert (
        client.post(
            "/announcements", json={"title": "Hack", "body": "x"}, headers=teacher["h"]
        ).status_code
        == 403
    )
    bad = client.post(
        "/announcements",
        json={
            "title": "Bad",
            "body": "x",
            "publish_at": future.isoformat(),
            "expires_at": past.isoformat(),
        },
        headers=headers,
    )
    assert bad.status_code == 422


def test_announcement_can_also_go_out_by_sms(client, director, world):
    make_student(world["sections"]["Basic 1"], guardian_phone="0244000001")
    client.post(
        "/announcements",
        json={"title": "Closure", "body": "School closes early on Friday", "notify_by_sms": True},
        headers=director["h"],
    )
    with SessionLocal() as db:
        texts = db.query(Notification).filter(Notification.category == "announcement").all()
        assert len(texts) == 1 and "closes early" in texts[0].body


def test_school_calendar_and_public_events(client, director, teacher):
    headers = director["h"]
    today = datetime.now(UTC).date()
    for title, kind, offset, public in (
        ("PTA meeting", "pta", 5, True),
        ("Sports day", "sports", 20, True),
        ("Staff retreat", "other", 9, False),
    ):
        response = client.post(
            "/events",
            json={
                "title": title,
                "event_type": kind,
                "start_date": str(today + timedelta(days=offset)),
                "is_public": public,
            },
            headers=headers,
        )
        assert response.status_code == 201
    assert client.get("/events", headers=teacher["h"]).json()[0]["title"] == "PTA meeting"
    window = client.get(
        "/events",
        params={"start": str(today), "end": str(today + timedelta(days=10))},
        headers=headers,
    ).json()
    assert [e["title"] for e in window] == ["PTA meeting", "Staff retreat"]
    only_sports = client.get("/events?event_type=sports", headers=headers).json()
    assert len(only_sports) == 1
    public = client.get("/public/events").json()
    assert [e["title"] for e in public] == ["PTA meeting", "Sports day"]
    bad = client.post(
        "/events",
        json={
            "title": "Bad",
            "event_type": "pta",
            "start_date": "2026-10-10",
            "end_date": "2026-10-01",
        },
        headers=headers,
    )
    assert bad.status_code == 422
    event_id = only_sports[0]["id"]
    changed = client.put(
        f"/events/{event_id}",
        json={
            "title": "Inter-house sports",
            "event_type": "sports",
            "start_date": str(today + timedelta(days=21)),
        },
        headers=headers,
    )
    assert changed.json()["title"] == "Inter-house sports"
    assert client.delete(f"/events/{event_id}", headers=headers).status_code == 204


def test_complaint_box_flow(client, director, teacher, world):
    _, phone, creds = make_student(world["sections"]["Basic 1"])
    parent = parent_headers(client, phone, creds)
    sent = client.post(
        "/complaints",
        json={"kind": "complaint", "subject": "Bus delays", "body": "The bus was late all week"},
        headers=parent,
    )
    assert sent.status_code == 201 and sent.json()["status"] == "open"
    client.post(
        "/complaints",
        json={
            "kind": "suggestion",
            "subject": "Library",
            "body": "Please open the library after school",
        },
        headers=parent,
    )
    assert len(client.get("/complaints/mine", headers=parent).json()) == 2
    assert client.get("/complaints", headers=teacher["h"]).status_code == 403
    assert client.get("/complaints", headers=parent).status_code == 403
    listing = client.get("/complaints?kind=complaint", headers=director["h"]).json()
    assert listing["total"] == 1 and listing["items"][0]["from"]["phone"] == "+233" + phone[1:]
    responded = client.post(
        f"/complaints/{sent.json()['id']}/respond",
        json={"status": "resolved", "response": "We have added a second bus"},
        headers=director["h"],
    )
    assert responded.json()["status"] == "resolved"
    mine = client.get("/complaints/mine", headers=parent).json()
    assert (
        next(c for c in mine if c["id"] == sent.json()["id"])["response"]
        == "We have added a second bus"
    )
    short = client.post(
        "/complaints", json={"kind": "complaint", "subject": "x", "body": "y"}, headers=parent
    )
    assert short.status_code == 422
