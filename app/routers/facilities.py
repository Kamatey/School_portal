from datetime import date, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import permissions as perm
from app.core.common import Num, ORMModel, audit, get_or_404, today
from app.core.config import get_settings
from app.core.database import get_db
from app.core.deps import require_permission
from app.core.errors import ConflictError, NotFoundError, ValidationFailed
from app.core.phone import normalize_phone
from app.models.core import User
from app.models.enums import BoardingStatus, BorrowerType, StockStore, StudentStatus
from app.models.facilities import (
    Asset,
    Book,
    BookLoan,
    CanteenLog,
    CanteenMenu,
    Driver,
    InventoryItem,
    Route,
    StockMovement,
    TransportEnrollment,
    Vehicle,
)
from app.models.hr import StaffProfile
from app.models.school import AcademicYear, Hostel, HostelAllocation, HostelRoom
from app.models.students import Student

library = APIRouter(prefix="/library", tags=["Library"])
stock = APIRouter(prefix="/inventory", tags=["Lab, stock & assets"])
hostel = APIRouter(prefix="/hostel", tags=["Hostel"])
transport = APIRouter(prefix="/transport", tags=["Transport"])
canteen = APIRouter(prefix="/canteen", tags=["Canteen & feeding"])

MANAGE = perm.INVENTORY_MANAGE


class BookIn(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    author: str | None = None
    isbn: str | None = Field(None, max_length=20)
    category: str | None = None
    shelf: str | None = None
    copies: int = Field(1, ge=1, le=1000)


class BookOut(ORMModel):
    id: int
    title: str
    author: str | None
    isbn: str | None
    category: str | None
    shelf: str | None
    copies_total: int
    copies_available: int


@library.post("/books", response_model=BookOut, status_code=201)
def add_book(
    body: BookIn,
    user: User = Depends(require_permission(perm.LIBRARY_MANAGE)),
    db: Session = Depends(get_db),
):
    if body.isbn and db.scalar(select(Book.id).where(Book.isbn == body.isbn)):
        raise ConflictError("A book with this ISBN already exists", code="duplicate_isbn")
    data = body.model_dump(exclude={"copies"})
    book = Book(copies_total=body.copies, copies_available=body.copies, **data)
    db.add(book)
    db.commit()
    return book


@library.get("/books", response_model=list[BookOut])
def search_books(
    q: str | None = None,
    available_only: bool = False,
    _: User = Depends(require_permission(perm.LIBRARY_MANAGE)),
    db: Session = Depends(get_db),
):
    stmt = select(Book).order_by(Book.title)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(Book.title.ilike(like) | Book.author.ilike(like) | Book.isbn.ilike(like))
    if available_only:
        stmt = stmt.where(Book.copies_available > 0)
    return db.scalars(stmt.limit(200)).all()


class CopiesIn(BaseModel):
    copies_total: int = Field(ge=0, le=1000)


@library.put("/books/{book_id}/copies", response_model=BookOut)
def set_copies(
    book_id: int,
    body: CopiesIn,
    user: User = Depends(require_permission(perm.LIBRARY_MANAGE)),
    db: Session = Depends(get_db),
):
    book = db.scalar(select(Book).where(Book.id == book_id).with_for_update())
    if book is None:
        raise NotFoundError("Book not found")
    on_loan = book.copies_total - book.copies_available
    if body.copies_total < on_loan:
        raise ConflictError(
            f"{on_loan} copies are on loan, so the total cannot go below that",
            code="copies_on_loan",
        )
    book.copies_total = body.copies_total
    book.copies_available = body.copies_total - on_loan
    db.commit()
    return book


class LoanIn(BaseModel):
    book_id: int
    student_id: int | None = None
    staff_id: int | None = None
    days: int | None = Field(None, ge=1, le=120)

    @model_validator(mode="after")
    def one_borrower(self):
        if bool(self.student_id) == bool(self.staff_id):
            raise ValueError("Provide exactly one of student_id or staff_id")
        return self


class LoanOut(ORMModel):
    id: int
    book_id: int
    borrower_type: BorrowerType
    student_id: int | None
    staff_id: int | None
    borrowed_on: date
    due_on: date
    returned_on: date | None
    fine: Num


MAX_OPEN_LOANS = 3


@library.post("/loans", response_model=LoanOut, status_code=201)
def borrow_book(
    body: LoanIn,
    user: User = Depends(require_permission(perm.LIBRARY_MANAGE)),
    db: Session = Depends(get_db),
):
    book = db.scalar(select(Book).where(Book.id == body.book_id).with_for_update())
    if book is None:
        raise NotFoundError("Book not found")
    if body.student_id:
        student = get_or_404(db, Student, body.student_id, "Student")
        if student.status != StudentStatus.active:
            raise ConflictError("Only active students can borrow books")
        borrower_filter = BookLoan.student_id == body.student_id
        borrower_type = BorrowerType.student
    else:
        get_or_404(db, StaffProfile, body.staff_id, "Staff member")
        borrower_filter = BookLoan.staff_id == body.staff_id
        borrower_type = BorrowerType.staff
    if book.copies_available < 1:
        raise ConflictError("No copies are available", code="no_copies")
    already = db.scalar(
        select(BookLoan.id).where(
            BookLoan.book_id == body.book_id, borrower_filter, BookLoan.returned_on.is_(None)
        )
    )
    if already:
        raise ConflictError(
            "This borrower already has a copy of this book", code="already_borrowed"
        )
    open_loans = db.scalar(
        select(func.count())
        .select_from(BookLoan)
        .where(borrower_filter, BookLoan.returned_on.is_(None))
    )
    if open_loans >= MAX_OPEN_LOANS:
        raise ConflictError(
            f"Borrowers can hold at most {MAX_OPEN_LOANS} books at a time", code="loan_limit"
        )
    days = body.days or get_settings().library_loan_days
    loan = BookLoan(
        book_id=body.book_id,
        borrower_type=borrower_type,
        student_id=body.student_id,
        staff_id=body.staff_id,
        borrowed_on=today(),
        due_on=today() + timedelta(days=days),
        issued_by=user.id,
    )
    book.copies_available -= 1
    db.add(loan)
    db.commit()
    return loan


@library.post("/loans/{loan_id}/return", response_model=LoanOut)
def return_book(
    loan_id: int,
    user: User = Depends(require_permission(perm.LIBRARY_MANAGE)),
    db: Session = Depends(get_db),
):
    loan = db.scalar(select(BookLoan).where(BookLoan.id == loan_id).with_for_update())
    if loan is None:
        raise NotFoundError("Loan not found")
    if loan.returned_on is not None:
        raise ConflictError("This book was already returned", code="already_returned")
    book = db.scalar(select(Book).where(Book.id == loan.book_id).with_for_update())
    loan.returned_on = today()
    late_days = max((loan.returned_on - loan.due_on).days, 0)
    loan.fine = (Decimal(get_settings().library_fine_per_day) * late_days).quantize(Decimal("0.01"))
    book.copies_available += 1
    db.commit()
    return loan


@library.get("/loans")
def list_loans(
    open_only: bool = True,
    overdue_only: bool = False,
    student_id: int | None = None,
    _: User = Depends(require_permission(perm.LIBRARY_MANAGE)),
    db: Session = Depends(get_db),
):
    stmt = (
        select(BookLoan, Book.title)
        .join(Book, Book.id == BookLoan.book_id)
        .order_by(BookLoan.due_on)
    )
    if open_only or overdue_only:
        stmt = stmt.where(BookLoan.returned_on.is_(None))
    if overdue_only:
        stmt = stmt.where(BookLoan.due_on < today())
    if student_id:
        stmt = stmt.where(BookLoan.student_id == student_id)
    return [
        {
            "id": loan.id,
            "book": title,
            "book_id": loan.book_id,
            "borrower_type": loan.borrower_type,
            "student_id": loan.student_id,
            "staff_id": loan.staff_id,
            "borrowed_on": loan.borrowed_on,
            "due_on": loan.due_on,
            "returned_on": loan.returned_on,
            "fine": loan.fine,
            "is_overdue": loan.returned_on is None and loan.due_on < today(),
        }
        for loan, title in db.execute(stmt.limit(500))
    ]


class ItemIn(BaseModel):
    store: StockStore
    name: str = Field(min_length=2, max_length=160)
    category: str | None = None
    unit: str = "piece"
    quantity: Num = Field(default=Decimal("0"), ge=0)
    reorder_level: Num = Field(default=Decimal("0"), ge=0)
    location: str | None = None
    notes: str | None = None


class ItemOut(ORMModel):
    id: int
    store: StockStore
    name: str
    category: str | None
    unit: str
    quantity: Num
    reorder_level: Num
    location: str | None
    notes: str | None
    low_stock: bool = False


def item_out(item: InventoryItem) -> dict:
    return {
        "id": item.id,
        "store": item.store,
        "name": item.name,
        "category": item.category,
        "unit": item.unit,
        "quantity": item.quantity,
        "reorder_level": item.reorder_level,
        "location": item.location,
        "notes": item.notes,
        "low_stock": item.quantity <= item.reorder_level and item.reorder_level > 0,
    }


@stock.post("/items", response_model=ItemOut, status_code=201)
def add_item(
    body: ItemIn, user: User = Depends(require_permission(MANAGE)), db: Session = Depends(get_db)
):
    if db.scalar(
        select(InventoryItem.id).where(
            InventoryItem.store == body.store, InventoryItem.name == body.name
        )
    ):
        raise ConflictError("This item already exists in the store")
    item = InventoryItem(**body.model_dump())
    db.add(item)
    db.flush()
    if item.quantity > 0:
        db.add(
            StockMovement(
                item_id=item.id,
                change=item.quantity,
                reason="Opening stock",
                quantity_after=item.quantity,
                recorded_by=user.id,
            )
        )
    db.commit()
    return item_out(item)


@stock.get("/items", response_model=list[ItemOut])
def list_items(
    store: StockStore | None = None,
    low_stock: bool = False,
    q: str | None = None,
    _: User = Depends(require_permission(MANAGE)),
    db: Session = Depends(get_db),
):
    stmt = select(InventoryItem).order_by(InventoryItem.store, InventoryItem.name)
    if store:
        stmt = stmt.where(InventoryItem.store == store)
    if q:
        stmt = stmt.where(InventoryItem.name.ilike(f"%{q}%"))
    if low_stock:
        stmt = stmt.where(
            InventoryItem.reorder_level > 0, InventoryItem.quantity <= InventoryItem.reorder_level
        )
    return [item_out(i) for i in db.scalars(stmt.limit(500))]


class MovementIn(BaseModel):
    change: Num
    reason: str = Field(min_length=3, max_length=200)

    @model_validator(mode="after")
    def non_zero(self):
        if self.change == 0:
            raise ValueError("change cannot be zero")
        return self


@stock.post("/items/{item_id}/movements", response_model=ItemOut)
def move_stock(
    item_id: int,
    body: MovementIn,
    user: User = Depends(require_permission(MANAGE)),
    db: Session = Depends(get_db),
):
    item = db.scalar(select(InventoryItem).where(InventoryItem.id == item_id).with_for_update())
    if item is None:
        raise NotFoundError("Item not found")
    new_quantity = item.quantity + body.change
    if new_quantity < 0:
        raise ConflictError(f"Only {item.quantity} {item.unit} in stock", code="insufficient_stock")
    item.quantity = new_quantity
    db.add(
        StockMovement(
            item_id=item.id,
            change=body.change,
            reason=body.reason,
            quantity_after=new_quantity,
            recorded_by=user.id,
        )
    )
    db.commit()
    return item_out(item)


@stock.get("/items/{item_id}/movements")
def stock_history(
    item_id: int,
    _: User = Depends(require_permission(MANAGE)),
    db: Session = Depends(get_db),
):
    get_or_404(db, InventoryItem, item_id, "Item")
    rows = db.scalars(
        select(StockMovement)
        .where(StockMovement.item_id == item_id)
        .order_by(StockMovement.id.desc())
        .limit(200)
    ).all()
    return [
        {
            "id": m.id,
            "change": m.change,
            "reason": m.reason,
            "quantity_after": m.quantity_after,
            "at": m.created_at,
        }
        for m in rows
    ]


class AssetIn(BaseModel):
    tag: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=2, max_length=160)
    category: str | None = None
    quantity: int = Field(1, ge=0)
    location: str | None = None
    condition: str = Field("good", pattern="^(new|good|fair|poor|broken)$")
    purchase_date: date | None = None
    cost: Num | None = Field(None, ge=0)
    assigned_to: str | None = None


class AssetOut(ORMModel):
    id: int
    tag: str
    name: str
    category: str | None
    quantity: int
    location: str | None
    condition: str
    purchase_date: date | None
    cost: Num | None
    assigned_to: str | None
    is_active: bool


@stock.post("/assets", response_model=AssetOut, status_code=201)
def add_asset(
    body: AssetIn, user: User = Depends(require_permission(MANAGE)), db: Session = Depends(get_db)
):
    if db.scalar(select(Asset.id).where(Asset.tag == body.tag)):
        raise ConflictError("An asset with this tag already exists", code="duplicate_tag")
    asset = Asset(**body.model_dump())
    db.add(asset)
    db.commit()
    return asset


@stock.get("/assets", response_model=list[AssetOut])
def list_assets(
    category: str | None = None,
    condition: str | None = None,
    q: str | None = None,
    _: User = Depends(require_permission(MANAGE)),
    db: Session = Depends(get_db),
):
    stmt = select(Asset).where(Asset.is_active.is_(True)).order_by(Asset.name)
    if category:
        stmt = stmt.where(Asset.category == category)
    if condition:
        stmt = stmt.where(Asset.condition == condition)
    if q:
        stmt = stmt.where(Asset.name.ilike(f"%{q}%") | Asset.tag.ilike(f"%{q}%"))
    return db.scalars(stmt.limit(500)).all()


@stock.put("/assets/{asset_id}", response_model=AssetOut)
def update_asset(
    asset_id: int,
    body: AssetIn,
    user: User = Depends(require_permission(MANAGE)),
    db: Session = Depends(get_db),
):
    asset = get_or_404(db, Asset, asset_id, "Asset")
    if db.scalar(select(Asset.id).where(Asset.tag == body.tag, Asset.id != asset_id)):
        raise ConflictError("An asset with this tag already exists", code="duplicate_tag")
    for key, value in body.model_dump().items():
        setattr(asset, key, value)
    db.commit()
    return asset


@stock.post("/assets/{asset_id}/retire", response_model=AssetOut)
def retire_asset(
    asset_id: int, user: User = Depends(require_permission(MANAGE)), db: Session = Depends(get_db)
):
    asset = get_or_404(db, Asset, asset_id, "Asset")
    asset.is_active = False
    audit(db, user, "asset.retire", "asset", asset_id)
    db.commit()
    return asset


class AllocateIn(BaseModel):
    student_id: int
    room_id: int
    bed_number: int = Field(ge=1)


@hostel.post("/allocations", status_code=201)
def allocate_bed(
    body: AllocateIn,
    user: User = Depends(require_permission(MANAGE)),
    db: Session = Depends(get_db),
):
    student = db.scalar(
        select(Student).where(Student.id == body.student_id).with_for_update(of=Student)
    )
    if student is None:
        raise NotFoundError("Student not found")
    if student.status != StudentStatus.active:
        raise ConflictError("Only active students can be given a bed")
    room = get_or_404(db, HostelRoom, body.room_id, "Room")
    hostel_row = db.get(Hostel, room.hostel_id)
    if hostel_row.gender and hostel_row.gender != student.gender:
        raise ConflictError(
            f"{hostel_row.name} is for {hostel_row.gender.value} students only",
            code="gender_mismatch",
        )
    if body.bed_number > room.beds:
        raise ValidationFailed(f"Room {room.name} only has {room.beds} beds")
    if db.scalar(
        select(HostelAllocation.id).where(
            HostelAllocation.student_id == body.student_id, HostelAllocation.vacated_on.is_(None)
        )
    ):
        raise ConflictError(
            "This student already has a bed. Vacate it first", code="already_allocated"
        )
    if db.scalar(
        select(HostelAllocation.id).where(
            HostelAllocation.room_id == body.room_id,
            HostelAllocation.bed_number == body.bed_number,
            HostelAllocation.vacated_on.is_(None),
        )
    ):
        raise ConflictError("That bed is taken", code="bed_taken")
    year = db.scalar(select(AcademicYear.id).where(AcademicYear.is_current))
    if year is None:
        raise ValidationFailed("No current academic year is set")
    allocation = HostelAllocation(
        student_id=body.student_id,
        room_id=body.room_id,
        bed_number=body.bed_number,
        academic_year_id=year,
        allocated_on=today(),
    )
    db.add(allocation)
    student.boarding_status = BoardingStatus.boarder
    audit(db, user, "hostel.allocate", "student", body.student_id)
    db.commit()
    return {
        "id": allocation.id,
        "room": room.name,
        "hostel": hostel_row.name,
        "bed": body.bed_number,
    }


@hostel.post("/allocations/{allocation_id}/vacate")
def vacate_bed(
    allocation_id: int,
    user: User = Depends(require_permission(MANAGE)),
    db: Session = Depends(get_db),
):
    allocation = get_or_404(db, HostelAllocation, allocation_id, "Allocation")
    if allocation.vacated_on is not None:
        raise ConflictError("This bed was already vacated")
    allocation.vacated_on = today()
    db.commit()
    return {"id": allocation.id, "vacated_on": allocation.vacated_on}


@hostel.get("/occupancy")
def occupancy(_: User = Depends(require_permission(MANAGE)), db: Session = Depends(get_db)):
    hostels = db.scalars(select(Hostel).order_by(Hostel.name)).unique().all()
    occupied = dict(
        db.execute(
            select(HostelAllocation.room_id, func.count())
            .where(HostelAllocation.vacated_on.is_(None))
            .group_by(HostelAllocation.room_id)
        ).all()
    )
    result = []
    for item in hostels:
        rooms = []
        for room in item.rooms:
            used = occupied.get(room.id, 0)
            rooms.append(
                {
                    "room_id": room.id,
                    "room": room.name,
                    "beds": room.beds,
                    "occupied": used,
                    "free": room.beds - used,
                }
            )
        result.append(
            {
                "hostel_id": item.id,
                "hostel": item.name,
                "gender": item.gender,
                "beds": sum(r["beds"] for r in rooms),
                "occupied": sum(r["occupied"] for r in rooms),
                "rooms": rooms,
            }
        )
    return result


@hostel.get("/residents")
def residents(
    hostel_id: int | None = None,
    _: User = Depends(require_permission(MANAGE)),
    db: Session = Depends(get_db),
):
    stmt = (
        select(HostelAllocation, Student, HostelRoom, Hostel)
        .join(Student, Student.id == HostelAllocation.student_id)
        .join(HostelRoom, HostelRoom.id == HostelAllocation.room_id)
        .join(Hostel, Hostel.id == HostelRoom.hostel_id)
        .where(HostelAllocation.vacated_on.is_(None))
        .order_by(Hostel.name, HostelRoom.name, HostelAllocation.bed_number)
    )
    if hostel_id:
        stmt = stmt.where(Hostel.id == hostel_id)
    return [
        {
            "allocation_id": a.id,
            "student_id": s.id,
            "name": f"{s.first_name} {s.last_name}",
            "index_number": s.index_number,
            "hostel": h.name,
            "room": r.name,
            "bed": a.bed_number,
        }
        for a, s, r, h in db.execute(stmt.limit(1000)).unique()
    ]


class DriverIn(BaseModel):
    full_name: str = Field(min_length=2, max_length=200)
    phone: str
    license_number: str | None = None


class VehicleIn(BaseModel):
    registration_number: str = Field(min_length=3, max_length=30)
    capacity: int = Field(ge=1, le=100)
    model: str | None = None


class RouteIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    description: str | None = None
    fee_per_term: Num = Field(default=Decimal("0"), ge=0)
    vehicle_id: int | None = None
    driver_id: int | None = None


@transport.post("/drivers", status_code=201)
def add_driver(
    body: DriverIn, user: User = Depends(require_permission(MANAGE)), db: Session = Depends(get_db)
):
    if body.license_number and db.scalar(
        select(Driver.id).where(Driver.license_number == body.license_number)
    ):
        raise ConflictError("A driver with this licence number exists")
    driver = Driver(
        full_name=body.full_name,
        phone=normalize_phone(body.phone),
        license_number=body.license_number,
    )
    db.add(driver)
    db.commit()
    return {"id": driver.id, "full_name": driver.full_name, "phone": driver.phone}


@transport.get("/drivers")
def list_drivers(_: User = Depends(require_permission(MANAGE)), db: Session = Depends(get_db)):
    return [
        {"id": d.id, "full_name": d.full_name, "phone": d.phone, "license_number": d.license_number}
        for d in db.scalars(
            select(Driver).where(Driver.is_active.is_(True)).order_by(Driver.full_name)
        )
    ]


@transport.post("/vehicles", status_code=201)
def add_vehicle(
    body: VehicleIn, user: User = Depends(require_permission(MANAGE)), db: Session = Depends(get_db)
):
    reg = body.registration_number.upper().strip()
    if db.scalar(select(Vehicle.id).where(Vehicle.registration_number == reg)):
        raise ConflictError("A vehicle with this registration exists")
    vehicle = Vehicle(registration_number=reg, capacity=body.capacity, model=body.model)
    db.add(vehicle)
    db.commit()
    return {"id": vehicle.id, "registration_number": reg, "capacity": vehicle.capacity}


@transport.get("/vehicles")
def list_vehicles(_: User = Depends(require_permission(MANAGE)), db: Session = Depends(get_db)):
    return [
        {
            "id": v.id,
            "registration_number": v.registration_number,
            "capacity": v.capacity,
            "model": v.model,
        }
        for v in db.scalars(select(Vehicle).where(Vehicle.is_active.is_(True)))
    ]


def _validate_route_refs(db: Session, body: RouteIn) -> None:
    if body.vehicle_id:
        get_or_404(db, Vehicle, body.vehicle_id, "Vehicle")
    if body.driver_id:
        get_or_404(db, Driver, body.driver_id, "Driver")


@transport.post("/routes", status_code=201)
def add_route(
    body: RouteIn, user: User = Depends(require_permission(MANAGE)), db: Session = Depends(get_db)
):
    if db.scalar(select(Route.id).where(Route.name == body.name)):
        raise ConflictError("A route with this name exists")
    _validate_route_refs(db, body)
    route = Route(**body.model_dump())
    db.add(route)
    db.commit()
    return {"id": route.id, "name": route.name}


@transport.put("/routes/{route_id}")
def update_route(
    route_id: int,
    body: RouteIn,
    user: User = Depends(require_permission(MANAGE)),
    db: Session = Depends(get_db),
):
    route = get_or_404(db, Route, route_id, "Route")
    if db.scalar(select(Route.id).where(Route.name == body.name, Route.id != route_id)):
        raise ConflictError("A route with this name exists")
    _validate_route_refs(db, body)
    for key, value in body.model_dump().items():
        setattr(route, key, value)
    db.commit()
    return {"id": route.id, "name": route.name}


@transport.get("/routes")
def list_routes(_: User = Depends(require_permission(MANAGE)), db: Session = Depends(get_db)):
    enrolled = dict(
        db.execute(
            select(TransportEnrollment.route_id, func.count())
            .where(TransportEnrollment.is_active.is_(True))
            .group_by(TransportEnrollment.route_id)
        ).all()
    )
    rows = db.execute(
        select(Route, Vehicle.capacity, Vehicle.registration_number, Driver.full_name)
        .outerjoin(Vehicle, Vehicle.id == Route.vehicle_id)
        .outerjoin(Driver, Driver.id == Route.driver_id)
        .where(Route.is_active.is_(True))
        .order_by(Route.name)
    ).all()
    return [
        {
            "id": r.id,
            "name": r.name,
            "description": r.description,
            "fee_per_term": r.fee_per_term,
            "vehicle": reg,
            "driver": driver,
            "capacity": capacity,
            "enrolled": enrolled.get(r.id, 0),
        }
        for r, capacity, reg, driver in rows
    ]


class EnrollIn(BaseModel):
    student_id: int
    route_id: int
    pickup_point: str | None = None


@transport.post("/enrollments", status_code=201)
def enroll_student(
    body: EnrollIn, user: User = Depends(require_permission(MANAGE)), db: Session = Depends(get_db)
):
    route = db.scalar(select(Route).where(Route.id == body.route_id).with_for_update())
    if route is None or not route.is_active:
        raise NotFoundError("Route not found")
    student = get_or_404(db, Student, body.student_id, "Student")
    if student.status != StudentStatus.active:
        raise ConflictError("Only active students can use transport")
    if db.scalar(
        select(TransportEnrollment.id).where(
            TransportEnrollment.student_id == body.student_id,
            TransportEnrollment.is_active.is_(True),
        )
    ):
        raise ConflictError(
            "Student is already on a route. Remove them first", code="already_enrolled"
        )
    if route.vehicle_id:
        capacity = db.scalar(select(Vehicle.capacity).where(Vehicle.id == route.vehicle_id))
        used = db.scalar(
            select(func.count())
            .select_from(TransportEnrollment)
            .where(
                TransportEnrollment.route_id == route.id, TransportEnrollment.is_active.is_(True)
            )
        )
        if used >= capacity:
            raise ConflictError("The vehicle on this route is full", code="route_full")
    enrollment = TransportEnrollment(
        student_id=body.student_id, route_id=body.route_id, pickup_point=body.pickup_point
    )
    db.add(enrollment)
    db.commit()
    return {"id": enrollment.id, "route": route.name, "fee_per_term": route.fee_per_term}


@transport.delete("/enrollments/{enrollment_id}", status_code=204)
def remove_enrollment(
    enrollment_id: int,
    user: User = Depends(require_permission(MANAGE)),
    db: Session = Depends(get_db),
):
    enrollment = get_or_404(db, TransportEnrollment, enrollment_id, "Enrollment")
    enrollment.is_active = False
    db.commit()


@transport.get("/routes/{route_id}/students")
def route_students(
    route_id: int, _: User = Depends(require_permission(MANAGE)), db: Session = Depends(get_db)
):
    get_or_404(db, Route, route_id, "Route")
    rows = db.execute(
        select(TransportEnrollment, Student)
        .join(Student, Student.id == TransportEnrollment.student_id)
        .where(TransportEnrollment.route_id == route_id, TransportEnrollment.is_active.is_(True))
        .order_by(Student.last_name)
    ).unique()
    return [
        {
            "enrollment_id": e.id,
            "student_id": s.id,
            "name": f"{s.first_name} {s.last_name}",
            "pickup_point": e.pickup_point,
        }
        for e, s in rows
    ]


class MenuIn(BaseModel):
    menu_date: date
    meal: str = Field(min_length=3, max_length=30)
    description: str = Field(min_length=3, max_length=255)
    price: Num | None = Field(None, ge=0)


@canteen.put("/menu")
def set_menu(
    body: MenuIn, user: User = Depends(require_permission(MANAGE)), db: Session = Depends(get_db)
):
    row = db.scalar(
        select(CanteenMenu).where(
            CanteenMenu.menu_date == body.menu_date, CanteenMenu.meal == body.meal.lower()
        )
    )
    if row is None:
        row = CanteenMenu(
            menu_date=body.menu_date,
            meal=body.meal.lower(),
            description=body.description,
            price=body.price,
        )
        db.add(row)
    else:
        row.description = body.description
        row.price = body.price
    db.commit()
    return {
        "id": row.id,
        "menu_date": row.menu_date,
        "meal": row.meal,
        "description": row.description,
    }


@canteen.get("/menu")
def get_menu(
    start: date | None = None,
    end: date | None = None,
    _: User = Depends(require_permission(MANAGE)),
    db: Session = Depends(get_db),
):
    start = start or today()
    end = end or start + timedelta(days=6)
    rows = db.scalars(
        select(CanteenMenu)
        .where(CanteenMenu.menu_date.between(start, end))
        .order_by(CanteenMenu.menu_date, CanteenMenu.meal)
    ).all()
    return [
        {"menu_date": r.menu_date, "meal": r.meal, "description": r.description, "price": r.price}
        for r in rows
    ]


class ServeIn(BaseModel):
    student_ids: list[int] = Field(min_length=1, max_length=400)
    meal: str = Field("lunch", min_length=3, max_length=30)
    served_on: date | None = None


@canteen.post("/served")
def mark_served(
    body: ServeIn, user: User = Depends(require_permission(MANAGE)), db: Session = Depends(get_db)
):
    day = body.served_on or today()
    if day > today():
        raise ValidationFailed("Cannot record meals for a future date")
    meal = body.meal.lower()
    ids = set(body.student_ids)
    valid = set(
        db.scalars(
            select(Student.id).where(Student.id.in_(ids), Student.status == StudentStatus.active)
        )
    )
    if valid != ids:
        raise ValidationFailed(f"Unknown or inactive students: {sorted(ids - valid)}")
    already = set(
        db.scalars(
            select(CanteenLog.student_id).where(
                CanteenLog.served_on == day, CanteenLog.meal == meal, CanteenLog.student_id.in_(ids)
            )
        )
    )
    for student_id in ids - already:
        db.add(CanteenLog(student_id=student_id, served_on=day, meal=meal, recorded_by=user.id))
    db.commit()
    return {"recorded": len(ids - already), "already_recorded": len(already)}


@canteen.get("/report")
def canteen_report(
    start: date,
    end: date,
    _: User = Depends(require_permission(MANAGE)),
    db: Session = Depends(get_db),
):
    if end < start:
        raise ValidationFailed("end must not be before start")
    rows = db.execute(
        select(CanteenLog.served_on, CanteenLog.meal, func.count())
        .where(CanteenLog.served_on.between(start, end))
        .group_by(CanteenLog.served_on, CanteenLog.meal)
        .order_by(CanteenLog.served_on)
    ).all()
    return [{"date": d, "meal": m, "served": c} for d, m, c in rows]
