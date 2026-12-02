import hashlib
import hmac
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal

from app.core.database import SessionLocal
from app.models.comms import Notification
from app.models.core import User
from app.models.enums import BoardingStatus
from app.models.finance import Invoice, Payment
from app.models.school import SchoolClass
from tests.helpers import login, make_student

SECRET = b"webhook-test-secret"


def class_id(name):
    with SessionLocal() as db:
        return db.query(SchoolClass).filter(SchoolClass.name == name).one().id


def setup_fees(client, headers, world):
    items = {}
    for name, category, unit, optional in (
        ("Tuition", "tuition", "term", False),
        ("PTA Dues", "pta", "term", False),
        ("Feeding", "feeding", "day", True),
        ("Boarding", "boarding", "term", False),
        ("BECE Fee", "bece", "term", False),
    ):
        response = client.post(
            "/fees/items",
            json={
                "name": name,
                "category": category,
                "billing_unit": unit,
                "is_optional": optional,
            },
            headers=headers,
        )
        assert response.status_code == 201, response.text
        items[name] = response.json()["id"]
    basic_1, jhs_3 = class_id("Basic 1"), class_id("JHS 3")

    def structure(item, cls, amount, applies="all"):
        response = client.put(
            "/fees/structures",
            json={
                "fee_item_id": items[item],
                "class_id": cls,
                "academic_year_id": world["year_id"],
                "amount": amount,
                "applies_to": applies,
            },
            headers=headers,
        )
        assert response.status_code == 200, response.text

    structure("Tuition", basic_1, 500)
    structure("PTA Dues", basic_1, 50)
    structure("Feeding", basic_1, 5)
    structure("Boarding", basic_1, 300, "boarder")
    structure("Tuition", jhs_3, 700)
    structure("BECE Fee", jhs_3, 150)
    return items


def generate(client, headers, world, **extra):
    body = {"term_id": world["term_id"], "school_days": 60, **extra}
    response = client.post("/fees/invoices/generate", json=body, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def invoices_of(client, headers, student_id):
    return client.get(f"/fees/invoices?student_id={student_id}", headers=headers).json()["items"]


def pay(client, headers, student_id, amount, method="cash", **extra):
    return client.post(
        "/fees/payments",
        json={"student_id": student_id, "amount": amount, "method": method, **extra},
        headers=headers,
    )


def test_bulk_invoice_generation_follows_class_structure(client, accountant, world):
    headers = accountant["h"]
    items = setup_fees(client, headers, world)
    plain, _, _ = make_student(world["sections"]["Basic 1"], "Plain", "Day")
    eater, _, _ = make_student(world["sections"]["Basic 1"], "Hungry", "Day")
    boarder, _, _ = make_student(
        world["sections"]["Basic 1"], "Night", "Owl", boarding=BoardingStatus.boarder
    )
    final_year, _, _ = make_student(world["sections"]["JHS 3"], "Exam", "Year")
    no_fees, _, _ = make_student(world["sections"]["KG1"], "Unbilled", "Kid")
    client.put(
        f"/fees/students/{eater}/subscriptions",
        json={"fee_item_ids": [items["Feeding"]]},
        headers=headers,
    )
    summary = generate(client, headers, world)
    assert summary["invoices_created"] == 4
    assert summary["skipped_no_fee_structure"] == 1 and summary["students_without_fees"] == [
        no_fees
    ]
    assert Decimal(str(summary["total_billed"])) == Decimal("550") + 850 + 850 + 850
    totals = {
        sid: invoices_of(client, headers, sid)[0]["total"]
        for sid in (plain, eater, boarder, final_year)
    }
    assert totals == {plain: 550.0, eater: 850.0, boarder: 850.0, final_year: 850.0}
    eater_lines = {
        line["description"]: line["amount"]
        for line in invoices_of(client, headers, eater)[0]["lines"]
    }
    assert eater_lines["Feeding (60 days)"] == 300.0
    again = generate(client, headers, world)
    assert again["invoices_created"] == 0 and again["skipped_already_invoiced"] == 4


def test_invoice_generation_by_section_and_unique_numbers(client, accountant, world):
    headers = accountant["h"]
    setup_fees(client, headers, world)
    for i in range(3):
        make_student(world["sections"]["Basic 1"], f"Kid{i}", "Same")
    generate(client, headers, world)
    numbers = [i["number"] for i in client.get("/fees/invoices", headers=headers).json()["items"]]
    assert len(set(numbers)) == 3 and all(n.startswith("INV-20262027-T1-") for n in numbers)


def test_partial_payments_track_balance_and_send_receipts(client, accountant, world):
    headers = accountant["h"]
    setup_fees(client, headers, world)
    student, phone, _ = make_student(world["sections"]["Basic 1"])
    generate(client, headers, world)
    first = pay(client, headers, student, 200, "momo_mtn", payer_name="Kojo")
    assert first.status_code == 201
    assert (
        first.json()["receipt_number"].startswith("RCT-") and first.json()["status"] == "successful"
    )
    invoice = invoices_of(client, headers, student)[0]
    assert (
        invoice["status"] == "partial"
        and invoice["amount_paid"] == 200.0
        and invoice["balance"] == 350.0
    )
    second = pay(client, headers, student, 350, "bank")
    assert second.status_code == 201
    invoice = invoices_of(client, headers, student)[0]
    assert invoice["status"] == "paid" and invoice["balance"] == 0
    with SessionLocal() as db:
        receipts = db.query(Notification).filter(Notification.category == "receipt").all()
        assert len(receipts) == 2 and receipts[0].recipient == "+233" + phone[1:]
        assert "Balance: GHS 350.00" in receipts[0].body
    balance = client.get(f"/fees/students/{student}/balance", headers=headers).json()
    assert balance["balance"] == 0 and balance["paid"] == 550.0
    receipt = client.get(f"/fees/payments/{first.json()['id']}/receipt", headers=headers)
    assert receipt.status_code == 200 and receipt.content.startswith(b"%PDF")
    bill = client.get(f"/fees/invoices/{invoice['id']}/pdf", headers=headers)
    assert bill.status_code == 200 and bill.content.startswith(b"%PDF")


def test_payment_validation_and_overpayment_protection(client, accountant, world):
    headers = accountant["h"]
    setup_fees(client, headers, world)
    student, _, _ = make_student(world["sections"]["Basic 1"])
    nothing = pay(client, headers, student, 10)
    assert nothing.status_code == 409 and nothing.json()["error"]["code"] == "nothing_owed"
    generate(client, headers, world)
    over = pay(client, headers, student, 551)
    assert over.status_code == 409 and over.json()["error"]["code"] == "overpayment"
    assert pay(client, headers, student, 0).status_code == 422
    assert pay(client, headers, student, -5).status_code == 422
    assert pay(client, headers, student, 10, "bitcoin").status_code == 422
    assert pay(client, headers, 99999, 10).status_code == 404
    assert pay(client, headers, student, 10, invoice_id=424242).status_code == 404
    assert invoices_of(client, headers, student)[0]["amount_paid"] == 0


def test_payment_reference_makes_retries_safe(client, accountant, world):
    headers = accountant["h"]
    setup_fees(client, headers, world)
    student, _, _ = make_student(world["sections"]["Basic 1"])
    generate(client, headers, world)
    first = pay(client, headers, student, 100, reference="MOMO-ABC-1")
    retry = pay(client, headers, student, 100, reference="MOMO-ABC-1")
    assert first.status_code == 201 and retry.status_code == 200
    assert first.json()["id"] == retry.json()["id"]
    assert invoices_of(client, headers, student)[0]["amount_paid"] == 100
    clash = pay(client, headers, student, 150, reference="MOMO-ABC-1")
    assert clash.status_code == 409 and clash.json()["error"]["code"] == "duplicate_reference"
    with SessionLocal() as db:
        assert db.query(Notification).filter(Notification.category == "receipt").count() == 1


def test_payments_clear_oldest_invoice_first(client, accountant, world):
    headers = accountant["h"]
    setup_fees(client, headers, world)
    student, _, _ = make_student(world["sections"]["Basic 1"])
    generate(client, headers, world)
    second_term = world["term_ids"][1]
    client.post(
        "/fees/invoices/generate",
        json={"term_id": second_term, "school_days": 60},
        headers=headers,
    )
    with SessionLocal() as db:
        first = db.query(Invoice).filter(Invoice.term_id == world["term_id"]).one()
        first.issue_date = date.today() - timedelta(days=100)
        db.commit()
    response = pay(client, headers, student, 700)
    assert response.status_code == 201
    by_term = {i["term_id"]: i for i in invoices_of(client, headers, student)}
    assert by_term[world["term_id"]]["status"] == "paid"
    assert (
        by_term[second_term]["amount_paid"] == 150.0 and by_term[second_term]["status"] == "partial"
    )
    targeted = pay(client, headers, student, 100, invoice_id=by_term[second_term]["id"])
    assert targeted.status_code == 201
    too_much = pay(client, headers, student, 500, invoice_id=by_term[second_term]["id"])
    assert too_much.status_code == 409


def test_concurrent_payments_never_overpay_an_invoice(client, accountant, world):
    headers = accountant["h"]
    setup_fees(client, headers, world)
    student, _, _ = make_student(world["sections"]["Basic 1"])
    generate(client, headers, world)

    def attempt(_):
        return pay(client, headers, student, 100).status_code

    with ThreadPoolExecutor(max_workers=6) as pool:
        codes = sorted(pool.map(attempt, range(6)))
    assert codes == [201, 201, 201, 201, 201, 409]
    invoice = invoices_of(client, headers, student)[0]
    assert invoice["amount_paid"] == 500.0 and invoice["balance"] == 50.0
    with SessionLocal() as db:
        total = sum(p.amount for p in db.query(Payment).filter(Payment.status == "successful"))
        assert total == Decimal("500")


def test_reverse_payment_restores_balance(client, accountant, teacher, world):
    headers = accountant["h"]
    setup_fees(client, headers, world)
    student, _, _ = make_student(world["sections"]["Basic 1"])
    generate(client, headers, world)
    payment = pay(client, headers, student, 550).json()
    assert invoices_of(client, headers, student)[0]["status"] == "paid"
    denied = client.post(
        f"/fees/payments/{payment['id']}/reverse",
        json={"reason": "Bounced cheque"},
        headers=teacher["h"],
    )
    assert denied.status_code == 403
    reversed_ = client.post(
        f"/fees/payments/{payment['id']}/reverse",
        json={"reason": "Bounced cheque"},
        headers=headers,
    )
    assert reversed_.status_code == 200 and reversed_.json()["status"] == "reversed"
    invoice = invoices_of(client, headers, student)[0]
    assert invoice["status"] == "unpaid" and invoice["amount_paid"] == 0
    again = client.post(
        f"/fees/payments/{payment['id']}/reverse", json={"reason": "again"}, headers=headers
    )
    assert again.status_code == 409
    assert client.get(f"/fees/payments/{payment['id']}/receipt", headers=headers).status_code == 409
    assert pay(client, headers, student, 550).status_code == 201


def test_discount_and_void_rules(client, accountant, world):
    headers = accountant["h"]
    setup_fees(client, headers, world)
    student, _, _ = make_student(world["sections"]["Basic 1"])
    generate(client, headers, world)
    invoice = invoices_of(client, headers, student)[0]
    discounted = client.put(
        f"/fees/invoices/{invoice['id']}/discount",
        json={"discount": 50, "reason": "Staff child"},
        headers=headers,
    )
    assert discounted.json()["total"] == 500.0
    pay(client, headers, student, 300)
    too_big = client.put(
        f"/fees/invoices/{invoice['id']}/discount",
        json={"discount": 400, "reason": "Too generous"},
        headers=headers,
    )
    assert too_big.status_code == 409
    assert (
        client.post(
            f"/fees/invoices/{invoice['id']}/void", json={"reason": "Mistake"}, headers=headers
        ).status_code
        == 409
    )
    full = client.put(
        f"/fees/invoices/{invoice['id']}/discount",
        json={"discount": 250, "reason": "Scholarship"},
        headers=headers,
    )
    assert full.json()["status"] == "paid"


def test_voided_invoice_can_be_regenerated(client, accountant, world):
    headers = accountant["h"]
    setup_fees(client, headers, world)
    student, _, _ = make_student(world["sections"]["Basic 1"])
    generate(client, headers, world)
    invoice = invoices_of(client, headers, student)[0]
    voided = client.post(
        f"/fees/invoices/{invoice['id']}/void", json={"reason": "Wrong class"}, headers=headers
    )
    assert voided.json()["status"] == "void" and voided.json()["balance"] == 0
    assert pay(client, headers, student, 10, invoice_id=invoice["id"]).status_code == 409
    again = generate(client, headers, world)
    assert again["invoices_created"] == 1
    assert len(invoices_of(client, headers, student)) == 2


def test_only_finance_staff_can_touch_money(client, teacher, headmaster, accountant, world):
    student, _, _ = make_student(world["sections"]["Basic 1"])
    assert client.get("/fees/items", headers=teacher["h"]).status_code == 403
    assert pay(client, teacher["h"], student, 10).status_code == 403
    assert client.get("/fees/defaulters", headers=teacher["h"]).status_code == 403
    assert client.get("/fees/items", headers=headmaster["h"]).status_code == 200
    assert client.get("/fees/items", headers=accountant["h"]).status_code == 200


def sign(payload: dict) -> tuple[bytes, dict]:
    body = json.dumps(payload).encode()
    return body, {
        "X-Signature": hmac.new(SECRET, body, hashlib.sha256).hexdigest(),
        "Content-Type": "application/json",
    }


def parent_login(client, phone, creds):
    with SessionLocal() as db:
        user = db.query(User).filter(User.phone == "+233" + phone[1:]).one()
        user.must_change_password = False
        db.commit()
    return login(client, phone, creds[0]["temporary_password"])


def test_online_payment_flow_with_signed_webhook(client, accountant, world):
    headers = accountant["h"]
    setup_fees(client, headers, world)
    student, phone, creds = make_student(world["sections"]["Basic 1"])
    generate(client, headers, world)
    parent = parent_login(client, phone, creds)
    started = client.post(
        f"/portal/children/{student}/pay",
        json={"amount": 300, "method": "momo_mtn", "phone": "0244000000"},
        headers=parent,
    )
    assert started.status_code == 201
    reference = started.json()["reference"]
    assert started.json()["status"] == "pending"
    assert invoices_of(client, headers, student)[0]["amount_paid"] == 0
    body, signed = sign(
        {"reference": reference, "status": "success", "amount": 300, "provider_reference": "MTN-1"}
    )
    forged = client.post(
        "/payments/webhook/mtn", content=body, headers={**signed, "X-Signature": "0" * 64}
    )
    assert forged.status_code == 403
    unsigned = client.post(
        "/payments/webhook/mtn", content=body, headers={"Content-Type": "application/json"}
    )
    assert unsigned.status_code == 403
    good = client.post("/payments/webhook/mtn", content=body, headers=signed)
    assert good.status_code == 200 and good.json()["already_processed"] is False
    replay = client.post("/payments/webhook/mtn", content=body, headers=signed)
    assert replay.status_code == 200 and replay.json()["already_processed"] is True
    invoice = invoices_of(client, headers, student)[0]
    assert invoice["amount_paid"] == 300.0
    status = client.get(f"/portal/payments/{reference}", headers=parent).json()
    assert status["status"] == "successful" and status["receipt_number"]
    with SessionLocal() as db:
        receipts = db.query(Notification).filter(Notification.category == "receipt").all()
        assert {n.recipient for n in receipts} == {"+233" + phone[1:], "+233244000000"}


def test_webhook_rejects_amount_mismatch_and_handles_failures(client, accountant, world):
    headers = accountant["h"]
    setup_fees(client, headers, world)
    student, phone, creds = make_student(world["sections"]["Basic 1"])
    generate(client, headers, world)
    parent = parent_login(client, phone, creds)
    ref = client.post(
        f"/portal/children/{student}/pay",
        json={"amount": 100, "method": "card"},
        headers=parent,
    ).json()["reference"]
    wrong, signed = sign({"reference": ref, "status": "success", "amount": 999})
    assert client.post("/payments/webhook/card", content=wrong, headers=signed).status_code == 409
    failed, signed = sign({"reference": ref, "status": "failed", "amount": 100})
    assert client.post("/payments/webhook/card", content=failed, headers=signed).status_code == 200
    late_success, signed = sign({"reference": ref, "status": "success", "amount": 100})
    assert (
        client.post("/payments/webhook/card", content=late_success, headers=signed).status_code
        == 409
    )
    unknown, signed = sign({"reference": "NOPE", "status": "success", "amount": 1})
    assert client.post("/payments/webhook/card", content=unknown, headers=signed).status_code == 404
    garbage = b"not json"
    sig = hmac.new(SECRET, garbage, hashlib.sha256).hexdigest()
    assert (
        client.post(
            "/payments/webhook/card", content=garbage, headers={"X-Signature": sig}
        ).status_code
        == 422
    )
    assert invoices_of(client, headers, student)[0]["amount_paid"] == 0


def test_online_overpayment_becomes_credit_and_is_applied_to_next_invoice(
    client, accountant, world
):
    headers = accountant["h"]
    setup_fees(client, headers, world)
    student, phone, creds = make_student(world["sections"]["Basic 1"])
    generate(client, headers, world)
    parent = parent_login(client, phone, creds)
    ref = client.post(
        f"/portal/children/{student}/pay", json={"amount": 700, "method": "card"}, headers=parent
    ).json()["reference"]
    body, signed = sign({"reference": ref, "status": "success", "amount": 700})
    assert client.post("/payments/webhook/card", content=body, headers=signed).status_code == 200
    balance = client.get(f"/fees/students/{student}/balance", headers=headers).json()
    assert balance["balance"] == 0 and balance["credit"] == 150.0
    nothing = client.post(
        f"/portal/children/{student}/pay", json={"amount": 10, "method": "card"}, headers=parent
    )
    assert nothing.status_code == 409
    client.post(
        "/fees/invoices/generate",
        json={"term_id": world["term_ids"][1], "school_days": 60},
        headers=headers,
    )
    after = client.get(f"/fees/students/{student}/balance", headers=headers).json()
    assert after["credit"] == 0 and after["balance"] == 400.0


def test_portal_payment_rules(client, accountant, world):
    headers = accountant["h"]
    setup_fees(client, headers, world)
    student, phone, creds = make_student(world["sections"]["Basic 1"])
    other, _, _ = make_student(world["sections"]["Basic 1"])
    generate(client, headers, world)
    parent = parent_login(client, phone, creds)
    assert (
        client.post(
            f"/portal/children/{student}/pay", json={"amount": 10, "method": "cash"}, headers=parent
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/portal/children/{student}/pay",
            json={"amount": 10, "method": "momo_mtn"},
            headers=parent,
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/portal/children/{other}/pay",
            json={"amount": 10, "method": "card"},
            headers=parent,
        ).status_code
        == 404
    )


def test_parent_views_fees_bills_and_receipts(client, accountant, world):
    headers = accountant["h"]
    setup_fees(client, headers, world)
    student, phone, creds = make_student(world["sections"]["Basic 1"])
    other, _, _ = make_student(world["sections"]["Basic 1"])
    generate(client, headers, world)
    payment = pay(client, headers, student, 200).json()
    parent = parent_login(client, phone, creds)
    fees = client.get(f"/portal/children/{student}/fees", headers=parent).json()
    assert fees["balance"] == 350.0 and fees["paid"] == 200.0
    assert fees["payments"][0]["receipt_number"] == payment["receipt_number"]
    invoice_id = fees["invoices"][0]["id"]
    assert (
        client.get(
            f"/portal/children/{student}/invoices/{invoice_id}/pdf", headers=parent
        ).status_code
        == 200
    )
    assert (
        client.get(
            f"/portal/children/{student}/payments/{payment['id']}/receipt", headers=parent
        ).status_code
        == 200
    )
    assert client.get(f"/portal/children/{other}/fees", headers=parent).status_code == 404
    other_invoice = invoices_of(client, headers, other)[0]["id"]
    assert (
        client.get(
            f"/portal/children/{student}/invoices/{other_invoice}/pdf", headers=parent
        ).status_code
        == 404
    )


def test_defaulters_and_reminders_with_cooldown(client, accountant, world):
    headers = accountant["h"]
    setup_fees(client, headers, world)
    owes, phone, _ = make_student(world["sections"]["Basic 1"], "Owes", "Money")
    paid, _, _ = make_student(world["sections"]["Basic 1"], "Paid", "Up")
    part, _, _ = make_student(world["sections"]["Basic 1"], "Part", "Payer")
    generate(client, headers, world, due_date=str(date.today() - timedelta(days=10)))
    pay(client, headers, paid, 550)
    pay(client, headers, part, 50)
    report = client.get("/fees/defaulters", headers=headers).json()
    assert report["count"] == 2 and report["total_owed"] == 550.0 + 500.0
    assert (
        report["students"][0]["name"] == "Owes Money"
        and report["students"][0]["days_overdue"] == 10
    )
    big = client.get("/fees/defaulters?min_balance=520", headers=headers).json()
    assert big["count"] == 1
    not_due = client.get("/fees/defaulters?overdue_only=true", headers=headers).json()
    assert not_due["count"] == 2
    first = client.post("/fees/reminders", json={"overdue_only": True}, headers=headers).json()
    assert first == {"students_reminded": 2, "skipped_recently_reminded": 0}
    second = client.post("/fees/reminders", json={"overdue_only": True}, headers=headers).json()
    assert second == {"students_reminded": 0, "skipped_recently_reminded": 2}
    with SessionLocal() as db:
        texts = db.query(Notification).filter(Notification.category == "fee_reminder").all()
        assert len(texts) == 2 and "+233" + phone[1:] in {t.recipient for t in texts}
        assert "GHS 550.00" in next(t.body for t in texts if t.recipient == "+233" + phone[1:])


def test_future_due_invoices_are_not_overdue(client, accountant, world):
    headers = accountant["h"]
    setup_fees(client, headers, world)
    make_student(world["sections"]["Basic 1"])
    generate(client, headers, world, due_date=str(date.today() + timedelta(days=20)))
    assert client.get("/fees/defaulters?overdue_only=true", headers=headers).json()["count"] == 0
    assert (
        client.post("/fees/reminders", json={"overdue_only": True}, headers=headers).json()[
            "students_reminded"
        ]
        == 0
    )


def test_transport_fee_added_from_route(client, accountant, director, world):
    headers = accountant["h"]
    setup_fees(client, headers, world)
    student, _, _ = make_student(world["sections"]["Basic 1"])
    route = client.post(
        "/transport/routes", json={"name": "East Route", "fee_per_term": 120}, headers=director["h"]
    ).json()
    enrolled = client.post(
        "/transport/enrollments",
        json={"student_id": student, "route_id": route["id"]},
        headers=director["h"],
    )
    assert enrolled.status_code == 201
    generate(client, headers, world)
    invoice = invoices_of(client, headers, student)[0]
    assert invoice["total"] == 670.0
    assert any(line["description"] == "Transport - East Route" for line in invoice["lines"])
