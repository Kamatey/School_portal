import enum


class Role(enum.StrEnum):
    director = "director"
    headmaster = "headmaster"
    teacher = "teacher"
    accountant = "accountant"
    parent = "parent"
    student = "student"


STAFF_ROLES = {Role.director, Role.headmaster, Role.teacher, Role.accountant}
MANAGEMENT_ROLES = {Role.director, Role.headmaster}


class Gender(enum.StrEnum):
    male = "male"
    female = "female"


class LevelGroup(enum.StrEnum):
    creche = "creche"
    kg = "kg"
    basic = "basic"
    jhs = "jhs"


class StudentStatus(enum.StrEnum):
    active = "active"
    withdrawn = "withdrawn"
    transferred = "transferred"
    alumni = "alumni"


class BoardingStatus(enum.StrEnum):
    day = "day"
    boarder = "boarder"


class ApplicationStatus(enum.StrEnum):
    submitted = "submitted"
    under_review = "under_review"
    interview = "interview"
    accepted = "accepted"
    rejected = "rejected"
    enrolled = "enrolled"


class AttendanceStatus(enum.StrEnum):
    present = "present"
    absent = "absent"
    late = "late"
    excused = "excused"


class AttendanceSource(enum.StrEnum):
    manual = "manual"
    biometric = "biometric"
    sync = "sync"


class BehaviourType(enum.StrEnum):
    positive = "positive"
    negative = "negative"


class Severity(enum.StrEnum):
    minor = "minor"
    moderate = "moderate"
    serious = "serious"


class PromotionOutcome(enum.StrEnum):
    promoted = "promoted"
    repeated = "repeated"
    graduated = "graduated"


class ExamKind(enum.StrEnum):
    midterm = "midterm"
    end_term = "end_term"
    mock = "mock"


class ExamStatus(enum.StrEnum):
    draft = "draft"
    open = "open"
    closed = "closed"


class AssessmentKind(enum.StrEnum):
    classwork = "classwork"
    test = "test"
    quiz = "quiz"
    project = "project"


class FeeCategory(enum.StrEnum):
    tuition = "tuition"
    feeding = "feeding"
    boarding = "boarding"
    transport = "transport"
    pta = "pta"
    bece = "bece"
    other = "other"


class BillingUnit(enum.StrEnum):
    term = "term"
    day = "day"


class AppliesTo(enum.StrEnum):
    all = "all"
    day = "day"
    boarder = "boarder"


class InvoiceStatus(enum.StrEnum):
    unpaid = "unpaid"
    partial = "partial"
    paid = "paid"
    void = "void"


class PaymentMethod(enum.StrEnum):
    cash = "cash"
    momo_mtn = "momo_mtn"
    momo_telecel = "momo_telecel"
    momo_at = "momo_at"
    bank = "bank"
    card = "card"
    cheque = "cheque"


ONLINE_METHODS = {
    PaymentMethod.momo_mtn,
    PaymentMethod.momo_telecel,
    PaymentMethod.momo_at,
    PaymentMethod.card,
    PaymentMethod.bank,
}


class PaymentStatus(enum.StrEnum):
    pending = "pending"
    successful = "successful"
    failed = "failed"
    reversed = "reversed"


class LedgerKind(enum.StrEnum):
    income = "income"
    expenditure = "expenditure"


class LeaveType(enum.StrEnum):
    annual = "annual"
    sick = "sick"
    maternity = "maternity"
    paternity = "paternity"
    study = "study"
    compassionate = "compassionate"
    unpaid = "unpaid"


class LeaveStatus(enum.StrEnum):
    pending = "pending"
    approved = "approved"
    rejected = "rejected"
    cancelled = "cancelled"


class StaffStatus(enum.StrEnum):
    active = "active"
    on_leave = "on_leave"
    terminated = "terminated"


class PayrollStatus(enum.StrEnum):
    draft = "draft"
    approved = "approved"
    paid = "paid"


class NotificationChannel(enum.StrEnum):
    sms = "sms"
    whatsapp = "whatsapp"
    email = "email"
    push = "push"


class NotificationStatus(enum.StrEnum):
    queued = "queued"
    sent = "sent"
    failed = "failed"


class Audience(enum.StrEnum):
    all = "all"
    parents = "parents"
    staff = "staff"
    students = "students"


class EventType(enum.StrEnum):
    pta = "pta"
    vacation = "vacation"
    sports = "sports"
    exam = "exam"
    holiday = "holiday"
    other = "other"


class ComplaintKind(enum.StrEnum):
    complaint = "complaint"
    suggestion = "suggestion"


class ComplaintStatus(enum.StrEnum):
    open = "open"
    reviewing = "reviewing"
    resolved = "resolved"


class StockStore(enum.StrEnum):
    lab = "lab"
    stock = "stock"
    canteen = "canteen"


class BorrowerType(enum.StrEnum):
    student = "student"
    staff = "staff"


class DevicePlatform(enum.StrEnum):
    android = "android"
    ios = "ios"
    web = "web"
