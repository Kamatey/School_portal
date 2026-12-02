from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

from app.core.database import SessionLocal
from app.models.facilities import BookLoan
from app.models.school import HostelAllocation
from app.models.students import Student
from tests.helpers import make_student


def add_book(client, headers, title="Maths Made Easy", copies=2, **extra):
    response = client.post(
        "/library/books", json={"title": title, "copies": copies, **extra}, headers=headers
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def borrow(client, headers, book_id, student_id=None, staff_id=None):
    body = {"book_id": book_id}
    if student_id:
        body["student_id"] = student_id
    if staff_id:
        body["staff_id"] = staff_id
    return client.post("/library/loans", json=body, headers=headers)


def test_borrow_and_return_adjusts_stock_and_fines_late_returns(client, teacher, world):
    headers = teacher["h"]
    book = add_book(client, headers, isbn="9780000000001")
    student, _, _ = make_student(world["sections"]["Basic 1"])
    loan = borrow(client, headers, book, student)
    assert loan.status_code == 201
    assert client.get("/library/books", headers=headers).json()[0]["copies_available"] == 1
    again = borrow(client, headers, book, student)
    assert again.status_code == 409 and again.json()["error"]["code"] == "already_borrowed"
    with SessionLocal() as db:
        row = db.get(BookLoan, loan.json()["id"])
        row.due_on = date.today() - timedelta(days=4)
        db.commit()
    overdue = client.get("/library/loans?overdue_only=true", headers=headers).json()
    assert len(overdue) == 1 and overdue[0]["is_overdue"] is True
    returned = client.post(f"/library/loans/{loan.json()['id']}/return", headers=headers)
    assert returned.status_code == 200 and returned.json()["fine"] == 2.0
    assert client.get("/library/books", headers=headers).json()[0]["copies_available"] == 2
    twice = client.post(f"/library/loans/{loan.json()['id']}/return", headers=headers)
    assert twice.status_code == 409
    assert client.get("/library/loans", headers=headers).json() == []


def test_library_rules(client, teacher, world):
    headers = teacher["h"]
    book = add_book(client, headers, copies=1, isbn="9780000000002")
    dup = client.post(
        "/library/books", json={"title": "Other", "isbn": "9780000000002"}, headers=headers
    )
    assert dup.status_code == 409
    first, _, _ = make_student(world["sections"]["Basic 1"])
    second, _, _ = make_student(world["sections"]["Basic 1"])
    assert borrow(client, headers, book, first).status_code == 201
    none_left = borrow(client, headers, book, second)
    assert none_left.status_code == 409 and none_left.json()["error"]["code"] == "no_copies"
    assert borrow(client, headers, 9999, first).status_code == 404
    both = client.post(
        "/library/loans",
        json={"book_id": book, "student_id": first, "staff_id": 1},
        headers=headers,
    )
    assert both.status_code == 422
    neither = client.post("/library/loans", json={"book_id": book}, headers=headers)
    assert neither.status_code == 422
    for i in range(3):
        extra = add_book(client, headers, title=f"Book {i}", copies=1)
        response = borrow(client, headers, extra, second)
        assert response.status_code == 201
    fourth = add_book(client, headers, title="Book 4", copies=1)
    limit = borrow(client, headers, fourth, second)
    assert limit.status_code == 409 and limit.json()["error"]["code"] == "loan_limit"
    reduce = client.put(f"/library/books/{book}/copies", json={"copies_total": 0}, headers=headers)
    assert reduce.status_code == 409


def test_staff_can_borrow_and_withdrawn_students_cannot(client, teacher, director, world):
    headers = teacher["h"]
    book = add_book(client, headers, copies=2)
    assert borrow(client, headers, book, staff_id=teacher["staff_id"]).status_code == 201
    student, _, _ = make_student(world["sections"]["Basic 1"])
    client.post(f"/students/{student}/status", json={"status": "withdrawn"}, headers=director["h"])
    assert borrow(client, headers, book, student).status_code == 409


def test_last_copy_goes_to_only_one_borrower_under_concurrency(client, teacher, world):
    headers = teacher["h"]
    book = add_book(client, headers, copies=1)
    students = [make_student(world["sections"]["Basic 1"], f"S{i}", "Race")[0] for i in range(5)]

    def attempt(student_id):
        return borrow(client, headers, book, student_id).status_code

    with ThreadPoolExecutor(max_workers=5) as pool:
        codes = sorted(pool.map(attempt, students))
    assert codes == [201, 409, 409, 409, 409]
    assert client.get("/library/books", headers=headers).json()[0]["copies_available"] == 0


def test_lab_and_stock_inventory(client, director):
    headers = director["h"]
    item = client.post(
        "/inventory/items",
        json={
            "store": "lab",
            "name": "Beakers",
            "unit": "piece",
            "quantity": 20,
            "reorder_level": 5,
        },
        headers=headers,
    )
    assert item.status_code == 201 and item.json()["low_stock"] is False
    dup = client.post("/inventory/items", json={"store": "lab", "name": "Beakers"}, headers=headers)
    assert dup.status_code == 409
    same_name_other_store = client.post(
        "/inventory/items", json={"store": "stock", "name": "Beakers"}, headers=headers
    )
    assert same_name_other_store.status_code == 201
    used = client.post(
        f"/inventory/items/{item.json()['id']}/movements",
        json={"change": -16, "reason": "Class practical"},
        headers=headers,
    )
    assert used.json()["quantity"] == 4.0 and used.json()["low_stock"] is True
    too_many = client.post(
        f"/inventory/items/{item.json()['id']}/movements",
        json={"change": -5, "reason": "Breakages"},
        headers=headers,
    )
    assert too_many.status_code == 409 and too_many.json()["error"]["code"] == "insufficient_stock"
    zero = client.post(
        f"/inventory/items/{item.json()['id']}/movements",
        json={"change": 0, "reason": "Nothing"},
        headers=headers,
    )
    assert zero.status_code == 422
    low = client.get("/inventory/items?low_stock=true", headers=headers).json()
    assert [i["name"] for i in low] == ["Beakers"]
    history = client.get(f"/inventory/items/{item.json()['id']}/movements", headers=headers).json()
    assert [h["quantity_after"] for h in history] == [4.0, 20.0]


def test_stock_cannot_go_negative_under_concurrency(client, director):
    headers = director["h"]
    item = client.post(
        "/inventory/items",
        json={"store": "canteen", "name": "Rice", "unit": "bag", "quantity": 10},
        headers=headers,
    ).json()

    def take(_):
        return client.post(
            f"/inventory/items/{item['id']}/movements",
            json={"change": -3, "reason": "Cooking"},
            headers=headers,
        ).status_code

    with ThreadPoolExecutor(max_workers=6) as pool:
        codes = sorted(pool.map(take, range(6)))
    assert codes == [200, 200, 200, 409, 409, 409]
    final = client.get("/inventory/items?store=canteen", headers=headers).json()[0]
    assert final["quantity"] == 1.0


def test_asset_register(client, director):
    headers = director["h"]
    body = {
        "tag": "CH-001",
        "name": "Classroom chairs",
        "category": "Furniture",
        "quantity": 40,
        "cost": 1200,
    }
    assert client.post("/inventory/assets", json=body, headers=headers).status_code == 201
    assert client.post("/inventory/assets", json=body, headers=headers).status_code == 409
    bad = client.post(
        "/inventory/assets", json={**body, "tag": "X", "condition": "haunted"}, headers=headers
    )
    assert bad.status_code == 422
    found = client.get("/inventory/assets?q=chairs", headers=headers).json()
    assert found[0]["quantity"] == 40
    retired = client.post(f"/inventory/assets/{found[0]['id']}/retire", headers=headers)
    assert retired.json()["is_active"] is False
    assert client.get("/inventory/assets", headers=headers).json() == []


def hostel_setup(client, headers, gender="male", beds=2):
    hostel = client.post(
        "/admin/hostels", json={"name": "Boys House", "gender": gender}, headers=headers
    ).json()
    room = client.post(
        f"/admin/hostels/{hostel['id']}/rooms", json={"name": "R1", "beds": beds}, headers=headers
    ).json()
    return hostel, room


def test_hostel_allocation_rules_and_occupancy(client, director, world):
    headers = director["h"]
    _, room = hostel_setup(client, headers)
    boy, _, _ = make_student(world["sections"]["JHS 1"], "Boy", "One")
    boy2, _, _ = make_student(world["sections"]["JHS 1"], "Boy", "Two")
    boy3, _, _ = make_student(world["sections"]["JHS 1"], "Boy", "Three")
    girl, _, _ = make_student(world["sections"]["JHS 1"], "Girl", "One")
    with SessionLocal() as db:
        db.get(Student, girl).gender = "female"
        db.commit()
    first = client.post(
        "/hostel/allocations",
        json={"student_id": boy, "room_id": room["id"], "bed_number": 1},
        headers=headers,
    )
    assert first.status_code == 201
    assert client.get(f"/students/{boy}", headers=headers).json()["boarding_status"] == "boarder"
    taken = client.post(
        "/hostel/allocations",
        json={"student_id": boy2, "room_id": room["id"], "bed_number": 1},
        headers=headers,
    )
    assert taken.status_code == 409 and taken.json()["error"]["code"] == "bed_taken"
    already = client.post(
        "/hostel/allocations",
        json={"student_id": boy, "room_id": room["id"], "bed_number": 2},
        headers=headers,
    )
    assert already.status_code == 409 and already.json()["error"]["code"] == "already_allocated"
    wrong = client.post(
        "/hostel/allocations",
        json={"student_id": girl, "room_id": room["id"], "bed_number": 2},
        headers=headers,
    )
    assert wrong.status_code == 409 and wrong.json()["error"]["code"] == "gender_mismatch"
    no_bed = client.post(
        "/hostel/allocations",
        json={"student_id": boy3, "room_id": room["id"], "bed_number": 3},
        headers=headers,
    )
    assert no_bed.status_code == 422
    occupancy = client.get("/hostel/occupancy", headers=headers).json()
    assert occupancy[0]["beds"] == 2 and occupancy[0]["occupied"] == 1
    residents = client.get("/hostel/residents", headers=headers).json()
    assert residents[0]["name"] == "Boy One"
    vacate = client.post(f"/hostel/allocations/{first.json()['id']}/vacate", headers=headers)
    assert vacate.status_code == 200
    assert (
        client.post(f"/hostel/allocations/{first.json()['id']}/vacate", headers=headers).status_code
        == 409
    )
    again = client.post(
        "/hostel/allocations",
        json={"student_id": boy2, "room_id": room["id"], "bed_number": 1},
        headers=headers,
    )
    assert again.status_code == 201


def test_one_bed_cannot_be_double_booked_under_concurrency(client, director, world):
    headers = director["h"]
    _, room = hostel_setup(client, headers)
    students = [make_student(world["sections"]["JHS 1"], f"B{i}", "Race")[0] for i in range(4)]

    def attempt(student_id):
        return client.post(
            "/hostel/allocations",
            json={"student_id": student_id, "room_id": room["id"], "bed_number": 1},
            headers=headers,
        ).status_code

    with ThreadPoolExecutor(max_workers=4) as pool:
        codes = sorted(pool.map(attempt, students))
    assert codes.count(201) == 1 and all(code in (201, 409) for code in codes)
    with SessionLocal() as db:
        assert db.query(HostelAllocation).filter(HostelAllocation.vacated_on.is_(None)).count() == 1


def test_withdrawing_a_boarder_frees_their_bed(client, director, world):
    headers = director["h"]
    _, room = hostel_setup(client, headers)
    boy, _, _ = make_student(world["sections"]["JHS 1"])
    client.post(
        "/hostel/allocations",
        json={"student_id": boy, "room_id": room["id"], "bed_number": 1},
        headers=headers,
    )
    client.post(f"/students/{boy}/status", json={"status": "transferred"}, headers=headers)
    assert client.get("/hostel/occupancy", headers=headers).json()[0]["occupied"] == 0


def test_transport_routes_capacity_and_enrollment(client, director, world):
    headers = director["h"]
    driver = client.post(
        "/transport/drivers",
        json={"full_name": "Mr Driver", "phone": "0244555000", "license_number": "DL-1"},
        headers=headers,
    )
    assert driver.status_code == 201
    assert (
        client.post(
            "/transport/drivers",
            json={"full_name": "Other", "phone": "0244555001", "license_number": "DL-1"},
            headers=headers,
        ).status_code
        == 409
    )
    vehicle = client.post(
        "/transport/vehicles",
        json={"registration_number": "gr 123-24", "capacity": 2},
        headers=headers,
    ).json()
    assert vehicle["registration_number"] == "GR 123-24"
    route = client.post(
        "/transport/routes",
        json={
            "name": "North",
            "fee_per_term": 150,
            "vehicle_id": vehicle["id"],
            "driver_id": driver.json()["id"],
        },
        headers=headers,
    ).json()
    assert (
        client.post("/transport/routes", json={"name": "North"}, headers=headers).status_code == 409
    )
    assert (
        client.post(
            "/transport/routes", json={"name": "Bad", "vehicle_id": 999}, headers=headers
        ).status_code
        == 404
    )
    kids = [make_student(world["sections"]["Basic 1"], f"K{i}", "Bus")[0] for i in range(3)]
    for kid in kids[:2]:
        assert (
            client.post(
                "/transport/enrollments",
                json={"student_id": kid, "route_id": route["id"]},
                headers=headers,
            ).status_code
            == 201
        )
    full = client.post(
        "/transport/enrollments",
        json={"student_id": kids[2], "route_id": route["id"]},
        headers=headers,
    )
    assert full.status_code == 409 and full.json()["error"]["code"] == "route_full"
    already = client.post(
        "/transport/enrollments",
        json={"student_id": kids[0], "route_id": route["id"]},
        headers=headers,
    )
    assert already.status_code == 409
    routes = client.get("/transport/routes", headers=headers).json()
    assert (
        routes[0]["enrolled"] == 2
        and routes[0]["driver"] == "Mr Driver"
        and routes[0]["vehicle"] == "GR 123-24"
    )
    students = client.get(f"/transport/routes/{route['id']}/students", headers=headers).json()
    assert len(students) == 2
    removed = client.delete(
        f"/transport/enrollments/{students[0]['enrollment_id']}", headers=headers
    )
    assert removed.status_code == 204
    assert (
        client.post(
            "/transport/enrollments",
            json={"student_id": kids[2], "route_id": route["id"]},
            headers=headers,
        ).status_code
        == 201
    )


def test_canteen_menu_and_meal_logging(client, director, world):
    headers = director["h"]
    today = date.today()
    menu = client.put(
        "/canteen/menu",
        json={
            "menu_date": str(today),
            "meal": "Lunch",
            "description": "Jollof and chicken",
            "price": 8,
        },
        headers=headers,
    )
    assert menu.status_code == 200
    client.put(
        "/canteen/menu",
        json={"menu_date": str(today), "meal": "lunch", "description": "Waakye"},
        headers=headers,
    )
    listing = client.get("/canteen/menu", headers=headers).json()
    assert len(listing) == 1 and listing[0]["description"] == "Waakye"
    kids = [make_student(world["sections"]["Basic 1"], f"K{i}", "Eat")[0] for i in range(3)]
    first = client.post("/canteen/served", json={"student_ids": kids[:2]}, headers=headers)
    assert first.json() == {"recorded": 2, "already_recorded": 0}
    second = client.post("/canteen/served", json={"student_ids": kids}, headers=headers)
    assert second.json() == {"recorded": 1, "already_recorded": 2}
    report = client.get(
        "/canteen/report", params={"start": str(today), "end": str(today)}, headers=headers
    ).json()
    assert report == [{"date": str(today), "meal": "lunch", "served": 3}]
    assert (
        client.post("/canteen/served", json={"student_ids": [99999]}, headers=headers).status_code
        == 422
    )
    future = client.post(
        "/canteen/served",
        json={"student_ids": kids, "served_on": str(today + timedelta(days=1))},
        headers=headers,
    )
    assert future.status_code == 422
