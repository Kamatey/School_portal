from datetime import date, time, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.common import today
from app.core.errors import ConflictError
from app.core.security import hash_password
from app.models.academics import Assessment, Exam, TimetableEntry
from app.models.comms import Announcement, Event
from app.models.core import SchoolProfile, User
from app.models.enums import (
    AssessmentKind,
    AttendanceStatus,
    Audience,
    BillingUnit,
    BoardingStatus,
    EventType,
    ExamKind,
    ExamStatus,
    FeeCategory,
    Gender,
    PaymentMethod,
    Role,
    StockStore,
)
from app.models.facilities import Asset, Book, Driver, InventoryItem, Route, Vehicle
from app.models.finance import FeeItem, FeeStructure, StudentFeeSubscription
from app.models.hr import StaffProfile, TeachingAssignment
from app.models.school import (
    AcademicYear,
    ClassSection,
    Hostel,
    HostelRoom,
    SchoolClass,
    Subject,
    Term,
)
from app.models.students import Guardian, Student
from app.services import attendance as attendance_service
from app.services import auth as auth_service
from app.services import fees as fee_service
from app.services import scores as score_service
from app.services import seed
from app.services import students as student_service

DEMO_PASSWORD = "Demo1234"

STAFF = [
    ("Director", "Mrs Grace Owusu", "0200000001", "Proprietor", "4500"),
    ("Headmaster", "Mr Daniel Asare", "0200000002", "Headmaster", "3800"),
    ("Teacher", "Miss Ama Serwaa", "0200000003", "Class Teacher Basic 1", "2200"),
    ("Teacher", "Mr Kojo Antwi", "0200000004", "JHS Science and Maths Teacher", "2600"),
    ("Accountant", "Mrs Efua Quansah", "0200000005", "Bursar", "2400"),
]

BASIC_1_PUPILS = [
    ("Kofi", "Mensah", Gender.male, "0240000001", "Yaw Mensah", "Father"),
    ("Kwame", "Owusu", Gender.male, "0240000002", "Abena Owusu", "Mother"),
    ("Akosua", "Boateng", Gender.female, "0240000003", "Kwasi Boateng", "Father"),
    ("Yaw", "Darko", Gender.male, "0240000004", "Adwoa Darko", "Mother"),
    ("Adjoa", "Appiah", Gender.female, "0240000005", "Kofi Appiah", "Father"),
]

JHS_3_PUPILS = [
    ("Ama", "Mensah", Gender.female, "0240000001", "Yaw Mensah", "Father"),
    ("Esi", "Nyarko", Gender.female, "0240000006", "Kweku Nyarko", "Father"),
    ("Kojo", "Addo", Gender.male, "0240000007", "Akua Addo", "Mother"),
    ("Nana", "Agyei", Gender.male, "0240000008", "Ama Agyei", "Mother"),
]


def _weekdays_before(day: date, count: int) -> list[date]:
    days: list[date] = []
    cursor = day
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor -= timedelta(days=1)
    return sorted(days)


def _staff(db: Session) -> dict[str, tuple[User, StaffProfile]]:
    result = {}
    for number, (role_name, name, phone, position, salary) in enumerate(STAFF, start=1):
        role = Role(role_name.lower())
        user = auth_service.create_user(
            db, full_name=name, role=role, password=DEMO_PASSWORD, phone=phone
        )
        profile = StaffProfile(
            user_id=user.id,
            staff_number=f"STF{number:04d}",
            gender=Gender.female if name.startswith(("Mrs", "Miss")) else Gender.male,
            position=position,
            employment_date=date(2022, 9, 1),
            base_salary=Decimal(salary),
            allowances=Decimal("300"),
            ssnit_number=f"C0000000{number}",
        )
        db.add(profile)
        db.flush()
        result[phone] = (user, profile)
    return result


def _calendar(db: Session) -> tuple[AcademicYear, list[Term]]:
    year = AcademicYear(
        name="2026/2027", start_date=date(2026, 9, 1), end_date=date(2027, 7, 31), is_current=True
    )
    db.add(year)
    db.flush()
    spans = [
        (1, date(2026, 9, 7), date(2026, 12, 18), date(2027, 1, 12)),
        (2, date(2027, 1, 12), date(2027, 4, 9), date(2027, 4, 27)),
        (3, date(2027, 4, 27), date(2027, 7, 23), None),
    ]
    terms = []
    for number, start, end, next_start in spans:
        term = Term(
            academic_year_id=year.id,
            number=number,
            name=f"Term {number}",
            start_date=start,
            end_date=end,
            next_term_begins=next_start,
            is_current=start <= today() <= end,
        )
        db.add(term)
        terms.append(term)
    db.flush()
    if not any(t.is_current for t in terms):
        terms[0].is_current = True
    return year, terms


def _pupils(db: Session, section: ClassSection, pupils: list, age: int) -> list[Student]:
    students = []
    for index, (first, last, gender, phone, parent, relation) in enumerate(pupils):
        data = {
            "first_name": first,
            "last_name": last,
            "gender": gender,
            "date_of_birth": date(today().year - age, 3 + index, 10 + index),
            "section_id": section.id,
            "admission_date": date(2026, 9, 7),
            "previous_school": "Little Angels Nursery" if age < 10 else None,
            "allergies": "Groundnuts" if first == "Akosua" else None,
            "blood_group": "O+",
        }
        student, _ = student_service.create_student_record(
            db, data, [{"full_name": parent, "phone": phone, "relationship": relation}]
        )
        students.append(student)
    return students


def _fees(db: Session, year: AcademicYear, basic: SchoolClass, jhs: SchoolClass) -> dict:
    items = {}
    for name, category, unit, optional in (
        ("Tuition", FeeCategory.tuition, BillingUnit.term, False),
        ("PTA Dues", FeeCategory.pta, BillingUnit.term, False),
        ("Feeding", FeeCategory.feeding, BillingUnit.day, True),
        ("BECE Registration", FeeCategory.bece, BillingUnit.term, False),
    ):
        item = FeeItem(name=name, category=category, billing_unit=unit, is_optional=optional)
        db.add(item)
        items[name] = item
    db.flush()
    plan = [
        (basic, "Tuition", "600"),
        (basic, "PTA Dues", "50"),
        (basic, "Feeding", "6"),
        (jhs, "Tuition", "900"),
        (jhs, "PTA Dues", "50"),
        (jhs, "BECE Registration", "200"),
    ]
    for school_class, item, amount in plan:
        db.add(
            FeeStructure(
                fee_item_id=items[item].id,
                class_id=school_class.id,
                academic_year_id=year.id,
                amount=Decimal(amount),
            )
        )
    db.flush()
    return items


def load_demo_data(db: Session) -> dict:
    if db.scalar(select(func.count()).select_from(Student)):
        raise ConflictError(
            "The database already has students. Run reset-dev-db first to load demo data."
        )
    seed.seed_essentials(db)
    seed.seed_school_defaults(db)
    profile = db.get(SchoolProfile, 1)
    profile.name = "Joy Preparatory School"
    profile.motto = "Knowledge, Discipline, Service"
    profile.location = "Kumasi, Ashanti Region"
    profile.phone = "+233322000000"
    db.flush()

    staff = _staff(db)
    director = staff["0200000001"][0]
    ama_user, ama = staff["0200000003"]
    kojo_user, kojo = staff["0200000004"]
    accountant = staff["0200000005"][0]
    year, terms = _calendar(db)
    term = next(t for t in terms if t.is_current)

    classes = {c.name: c for c in db.scalars(select(SchoolClass).order_by(SchoolClass.rank))}
    sections = {}
    for name, school_class in classes.items():
        section = ClassSection(class_id=school_class.id, name="A", capacity=35)
        db.add(section)
        sections[name] = section
    db.flush()
    sections["Basic 1"].class_teacher_id = ama.id
    sections["JHS 3"].class_teacher_id = kojo.id
    subjects = {s.code: s for s in db.scalars(select(Subject))}
    for staff_id, section_name, codes in (
        (ama.id, "Basic 1", ["MATH", "ENG", "SCI"]),
        (kojo.id, "JHS 3", ["MATH", "SCI"]),
    ):
        for code in codes:
            db.add(
                TeachingAssignment(
                    staff_id=staff_id,
                    section_id=sections[section_name].id,
                    subject_id=subjects[code].id,
                    academic_year_id=year.id,
                )
            )
    db.flush()

    basic_pupils = _pupils(db, sections["Basic 1"], BASIC_1_PUPILS, 6)
    jhs_pupils = _pupils(db, sections["JHS 3"], JHS_3_PUPILS, 15)
    for guardian_user in db.scalars(select(User).where(User.role == Role.parent)):
        guardian_user.password_hash = hash_password(DEMO_PASSWORD)
        guardian_user.must_change_password = False
    esi = next(s for s in jhs_pupils if s.first_name == "Esi")
    esi_user = auth_service.create_user(
        db, full_name="Esi Nyarko", role=Role.student, password=DEMO_PASSWORD, phone="0240000099"
    )
    esi.user_id = esi_user.id
    esi.boarding_status = BoardingStatus.boarder

    items = _fees(db, year, classes["Basic 1"], classes["JHS 3"])
    db.add(StudentFeeSubscription(student_id=basic_pupils[0].id, fee_item_id=items["Feeding"].id))
    db.flush()
    fee_service.generate_invoices(
        db, term.id, accountant, due_date=term.start_date + timedelta(days=30), school_days=60
    )
    for student, amount, method in (
        (basic_pupils[0], "500", PaymentMethod.momo_mtn),
        (basic_pupils[1], "650", PaymentMethod.cash),
        (basic_pupils[2], "300", PaymentMethod.bank),
        (jhs_pupils[0], "1150", PaymentMethod.momo_telecel),
        (jhs_pupils[1], "600", PaymentMethod.cash),
    ):
        fee_service.record_payment(
            db,
            accountant,
            student_id=student.id,
            amount=Decimal(amount),
            method=method,
            payer_name="Parent",
        )

    for offset, day in enumerate(_weekdays_before(today(), 10)):
        records = []
        for index, pupil in enumerate(basic_pupils):
            absent = (index == 3 and offset % 3 == 0) or (index == 4 and offset == 9)
            status = AttendanceStatus.absent if absent else AttendanceStatus.present
            if index == 2 and offset == 5:
                status = AttendanceStatus.late
            records.append({"student_id": pupil.id, "status": status})
        attendance_service.mark_attendance(db, ama_user, sections["Basic 1"].id, day, records)

    classwork_scores = [18, 14, 16, 9, 12]
    test_scores = [27, 20, 24, 12, 18]
    exam_scores = {"MATH": [88, 70, 79, 45, 62], "ENG": [75, 81, 68, 50, 58]}
    for code, title, kind, maximum, scores in (
        ("MATH", "Maths classwork 1", AssessmentKind.classwork, 20, classwork_scores),
        ("MATH", "Maths mid-term test", AssessmentKind.test, 30, test_scores),
        ("ENG", "English classwork 1", AssessmentKind.classwork, 20, [15, 17, 13, 10, 12]),
    ):
        assessment = Assessment(
            title=title,
            kind=kind,
            term_id=term.id,
            section_id=sections["Basic 1"].id,
            subject_id=subjects[code].id,
            max_score=Decimal(maximum),
            assessed_on=today() - timedelta(days=20),
            created_by=ama_user.id,
        )
        db.add(assessment)
        db.flush()
        for pupil, score in zip(basic_pupils, scores, strict=True):
            score_service.upsert_assessment_score(
                db, assessment, pupil.id, Decimal(score), ama_user
            )

    end_of_term = Exam(
        name="Term 1 Examination", term_id=term.id, kind=ExamKind.end_term, status=ExamStatus.open
    )
    mock = Exam(
        name="BECE Mock 1",
        term_id=term.id,
        kind=ExamKind.mock,
        class_id=classes["JHS 3"].id,
        status=ExamStatus.open,
    )
    db.add_all([end_of_term, mock])
    db.flush()
    for code, values in exam_scores.items():
        for pupil, score in zip(basic_pupils, values, strict=True):
            score_service.upsert_exam_score(
                db, end_of_term, pupil.id, subjects[code].id, Decimal(score), ama_user
            )
    mock_scores = [92, 67, 48, 33]
    for code in ("ENG", "MATH", "SCI", "SOC", "RME", "ICT"):
        for pupil, score in zip(jhs_pupils, mock_scores, strict=True):
            adjusted = max(min(score + (3 if code in ("RME", "ICT") else 0), 100), 0)
            score_service.upsert_exam_score(
                db, mock, pupil.id, subjects[code].id, Decimal(adjusted), kojo_user
            )

    for day, start, end, code in (
        (1, time(8, 0), time(8, 40), "MATH"),
        (1, time(8, 40), time(9, 20), "ENG"),
        (2, time(8, 0), time(8, 40), "SCI"),
    ):
        db.add(
            TimetableEntry(
                term_id=term.id,
                section_id=sections["Basic 1"].id,
                subject_id=subjects[code].id,
                teacher_id=ama.id,
                day_of_week=day,
                start_time=start,
                end_time=end,
                room="Basic 1 classroom",
            )
        )

    db.add_all(
        [
            Book(
                title="Mathematics for Basic 1",
                author="GES",
                isbn="9789988000011",
                copies_total=5,
                copies_available=5,
            ),
            Book(
                title="Ananse Stories",
                author="Peggy Appiah",
                isbn="9789988000028",
                copies_total=2,
                copies_available=2,
            ),
            Book(
                title="Integrated Science JHS 3",
                author="Aki-Ola",
                isbn="9789988000035",
                copies_total=1,
                copies_available=1,
            ),
            InventoryItem(
                store=StockStore.lab,
                name="Test tubes",
                quantity=Decimal(40),
                reorder_level=Decimal(10),
            ),
            InventoryItem(
                store=StockStore.canteen,
                name="Rice (50kg bag)",
                unit="bag",
                quantity=Decimal(6),
                reorder_level=Decimal(2),
            ),
            Asset(
                tag="DESK-001",
                name="Pupil desks",
                category="Furniture",
                quantity=120,
                location="Classrooms",
                cost=Decimal("18000"),
            ),
            Asset(
                tag="PC-001",
                name="Desktop computers",
                category="ICT",
                quantity=10,
                location="ICT lab",
                cost=Decimal("35000"),
            ),
        ]
    )
    hostel = Hostel(name="Girls Hostel", gender=Gender.female)
    db.add(hostel)
    db.flush()
    db.add_all(
        [
            HostelRoom(hostel_id=hostel.id, name="Room 1", beds=4),
            HostelRoom(hostel_id=hostel.id, name="Room 2", beds=4),
        ]
    )
    driver = Driver(full_name="Mr Kwabena Ofori", phone="+233240000050", license_number="GH-DL-001")
    vehicle = Vehicle(registration_number="AS 1234-24", capacity=20, model="Toyota Coaster")
    db.add_all([driver, vehicle])
    db.flush()
    db.add(
        Route(
            name="Ahodwo route",
            description="Ahodwo - Kejetia - School",
            fee_per_term=Decimal("250"),
            vehicle_id=vehicle.id,
            driver_id=driver.id,
        )
    )
    db.add_all(
        [
            Announcement(
                title="Welcome back",
                body="Term 1 has started. Welcome to all pupils.",
                audience=Audience.all,
                is_public=True,
                is_pinned=True,
                created_by=director.id,
            ),
            Announcement(
                title="Staff briefing",
                body="Staff briefing every Monday at 7:30am.",
                audience=Audience.staff,
                created_by=director.id,
            ),
            Event(
                title="PTA meeting",
                event_type=EventType.pta,
                start_date=today() + timedelta(days=7),
                end_date=today() + timedelta(days=7),
                location="School hall",
                is_public=True,
            ),
            Event(
                title="Sports day",
                event_type=EventType.sports,
                start_date=today() + timedelta(days=14),
                end_date=today() + timedelta(days=14),
                location="School park",
                is_public=True,
            ),
        ]
    )
    db.flush()
    guardians = db.scalar(select(func.count()).select_from(Guardian))
    return {
        "password_for_every_demo_account": DEMO_PASSWORD,
        "current_term_id": term.id,
        "academic_year_id": year.id,
        "basic_1_section_id": sections["Basic 1"].id,
        "jhs_3_section_id": sections["JHS 3"].id,
        "basic_1_student_ids": [s.id for s in basic_pupils],
        "jhs_3_student_ids": [s.id for s in jhs_pupils],
        "end_of_term_exam_id": end_of_term.id,
        "bece_mock_exam_id": mock.id,
        "guardians": guardians,
    }
