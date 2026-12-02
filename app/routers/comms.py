from datetime import date, datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from app.core import permissions as perm
from app.core.common import ORMModel, PageParams, audit, get_or_404, paginate, today
from app.core.database import get_db
from app.core.deps import current_user, require_permission
from app.core.errors import ForbiddenError, NotFoundError, ValidationFailed
from app.core.security import utcnow
from app.models.comms import (
    Announcement,
    BulkMessage,
    Complaint,
    Event,
    Message,
    Notification,
)
from app.models.core import User
from app.models.enums import (
    Audience,
    BoardingStatus,
    ComplaintKind,
    ComplaintStatus,
    EventType,
    NotificationChannel,
    NotificationStatus,
    Role,
    StudentStatus,
)
from app.models.hr import StaffProfile, TeachingAssignment
from app.models.school import ClassSection
from app.models.students import Guardian, Student, StudentGuardian
from app.services import fees as fee_service
from app.services.access import assert_can_manage_section, is_management, portal_student_ids
from app.services.notifications import (
    dispatch_queued,
    queue_notification,
    queue_push_for_user,
)

comms = APIRouter(prefix="/communications", tags=["Communication"])
messaging = APIRouter(prefix="/messages", tags=["Internal messaging"])
board = APIRouter(tags=["Announcements & events"])
public = APIRouter(prefix="/public", tags=["Public website"])


class BulkIn(BaseModel):
    channel: NotificationChannel
    audience: str = Field(
        pattern="^(all_parents|all_staff|section|class|defaulters|boarders|custom)$"
    )
    subject: str | None = Field(None, max_length=200)
    body: str = Field(min_length=3, max_length=1000)
    section_id: int | None = None
    class_id: int | None = None
    term_id: int | None = None
    recipients: list[str] = []

    @model_validator(mode="after")
    def audience_needs(self):
        if self.audience == "section" and not self.section_id:
            raise ValueError("section_id is required for the section audience")
        if self.audience == "class" and not self.class_id:
            raise ValueError("class_id is required for the class audience")
        if self.audience == "custom" and not self.recipients:
            raise ValueError("recipients is required for the custom audience")
        if self.channel == NotificationChannel.push:
            raise ValueError("Push notifications go through the announcement endpoint")
        return self


def _guardian_targets(db: Session, student_filter) -> list[tuple[str, str | None, int | None]]:
    rows = db.execute(
        select(Guardian.phone, Guardian.email, Guardian.user_id)
        .join(StudentGuardian, StudentGuardian.guardian_id == Guardian.id)
        .join(Student, Student.id == StudentGuardian.student_id)
        .where(Student.status == StudentStatus.active, *student_filter)
        .distinct()
    ).all()
    return [(r.phone, r.email, r.user_id) for r in rows]


def resolve_recipients(db: Session, body: BulkIn) -> list[tuple[str, int | None]]:
    use_email = body.channel == NotificationChannel.email
    targets: list[tuple[str, str | None, int | None]] = []
    if body.audience == "all_parents":
        targets = _guardian_targets(db, [])
    elif body.audience == "section":
        targets = _guardian_targets(db, [Student.section_id == body.section_id])
    elif body.audience == "class":
        targets = _guardian_targets(
            db,
            [
                Student.section_id.in_(
                    select(ClassSection.id).where(ClassSection.class_id == body.class_id)
                )
            ],
        )
    elif body.audience == "boarders":
        targets = _guardian_targets(db, [Student.boarding_status == BoardingStatus.boarder])
    elif body.audience == "defaulters":
        ids = [d["student_id"] for d in fee_service.defaulters(db, term_id=body.term_id)]
        targets = _guardian_targets(db, [Student.id.in_(ids)]) if ids else []
    elif body.audience == "all_staff":
        rows = db.execute(
            select(User.phone, User.email, User.id)
            .join(StaffProfile, StaffProfile.user_id == User.id)
            .where(User.is_active.is_(True))
        ).all()
        targets = [(r.phone, r.email, r.id) for r in rows]
    else:
        return [(r, None) for r in dict.fromkeys(body.recipients)]
    resolved = []
    for phone, email, user_id in targets:
        address = email if use_email else phone
        if address:
            resolved.append((address, user_id))
    return list(dict.fromkeys(resolved))


@comms.post("/bulk", status_code=201)
def send_bulk(
    body: BulkIn,
    user: User = Depends(require_permission(perm.COMMS_SEND)),
    db: Session = Depends(get_db),
):
    if body.audience in ("all_parents", "all_staff", "defaulters", "boarders", "custom") and not (
        is_management(user) or user.role == Role.accountant
    ):
        raise ForbiddenError("You can only message your own class")
    if body.audience in ("section", "class") and user.role == Role.teacher:
        if body.section_id:
            assert_can_manage_section(db, user, body.section_id)
        else:
            raise ForbiddenError("Teachers can only message their own section")
    recipients = resolve_recipients(db, body)
    if not recipients:
        raise ValidationFailed("No recipients matched this audience", code="no_recipients")
    bulk = BulkMessage(
        channel=body.channel,
        audience=body.audience,
        subject=body.subject,
        body=body.body,
        recipient_count=len(recipients),
        filters=body.model_dump(include={"section_id", "class_id", "term_id"}),
        created_by=user.id,
    )
    db.add(bulk)
    db.flush()
    queued = skipped = 0
    for address, user_id in recipients:
        try:
            queue_notification(
                db,
                body.channel,
                address,
                body.body,
                subject=body.subject,
                user_id=user_id,
                category="bulk",
                bulk_message_id=bulk.id,
            )
            queued += 1
        except ValidationFailed:
            skipped += 1
    bulk.recipient_count = queued
    audit(db, user, "bulk.send", "bulk_message", bulk.id, {"queued": queued})
    db.commit()
    return {"bulk_message_id": bulk.id, "queued": queued, "skipped_invalid": skipped}


@comms.get("/bulk/{bulk_id}")
def bulk_status(
    bulk_id: int,
    _: User = Depends(require_permission(perm.COMMS_SEND)),
    db: Session = Depends(get_db),
):
    bulk = get_or_404(db, BulkMessage, bulk_id, "Bulk message")
    rows = db.execute(
        select(Notification.status, func.count())
        .where(Notification.bulk_message_id == bulk_id)
        .group_by(Notification.status)
    ).all()
    return {
        "id": bulk.id,
        "channel": bulk.channel,
        "audience": bulk.audience,
        "recipient_count": bulk.recipient_count,
        "delivery": {status.value: count for status, count in rows},
    }


@comms.get("/outbox")
def outbox(
    status: NotificationStatus | None = None,
    category: str | None = None,
    params: PageParams = Depends(),
    _: User = Depends(require_permission(perm.ADMIN)),
    db: Session = Depends(get_db),
):
    stmt = select(Notification).order_by(Notification.id.desc())
    if status:
        stmt = stmt.where(Notification.status == status)
    if category:
        stmt = stmt.where(Notification.category == category)
    rows, total = paginate(db, stmt, params)
    return {
        "items": [
            {
                "id": n.id,
                "channel": n.channel,
                "recipient": n.recipient,
                "category": n.category,
                "status": n.status,
                "attempts": n.attempts,
                "error": n.error,
                "body": n.body,
                "created_at": n.created_at,
            }
            for n in rows
        ],
        "total": total,
        "limit": params.limit,
        "offset": params.offset,
    }


@comms.post("/dispatch")
def dispatch_now(
    user: User = Depends(require_permission(perm.ADMIN)), db: Session = Depends(get_db)
):
    result = dispatch_queued(db)
    db.commit()
    return result


@comms.post("/outbox/{notification_id}/retry")
def retry_notification(
    notification_id: int,
    _: User = Depends(require_permission(perm.ADMIN)),
    db: Session = Depends(get_db),
):
    notification = get_or_404(db, Notification, notification_id, "Notification")
    if notification.status != NotificationStatus.failed:
        raise ValidationFailed("Only failed notifications can be retried")
    notification.status = NotificationStatus.queued
    notification.attempts = 0
    db.commit()
    return {"id": notification.id, "status": notification.status}


class MessageIn(BaseModel):
    recipient_id: int
    body: str = Field(min_length=1, max_length=4000)
    student_id: int | None = None


class MessageOut(ORMModel):
    id: int
    sender_id: int
    recipient_id: int
    student_id: int | None
    body: str
    read_at: datetime | None
    created_at: datetime


def teachers_of_students(db: Session, student_ids: list[int]) -> set[int]:
    if not student_ids:
        return set()
    sections = set(db.scalars(select(Student.section_id).where(Student.id.in_(student_ids))))
    class_teachers = db.scalars(
        select(StaffProfile.user_id)
        .join(ClassSection, ClassSection.class_teacher_id == StaffProfile.id)
        .where(ClassSection.id.in_(sections))
    )
    subject_teachers = db.scalars(
        select(StaffProfile.user_id)
        .join(TeachingAssignment, TeachingAssignment.staff_id == StaffProfile.id)
        .where(TeachingAssignment.section_id.in_(sections))
    )
    return set(class_teachers) | set(subject_teachers)


def parent_users_of_section_teacher(db: Session, teacher: User) -> set[int]:
    profile = db.scalar(select(StaffProfile).where(StaffProfile.user_id == teacher.id))
    if profile is None:
        return set()
    sections = set(
        db.scalars(select(ClassSection.id).where(ClassSection.class_teacher_id == profile.id))
    ) | set(
        db.scalars(
            select(TeachingAssignment.section_id).where(TeachingAssignment.staff_id == profile.id)
        )
    )
    rows = db.scalars(
        select(Guardian.user_id)
        .join(StudentGuardian, StudentGuardian.guardian_id == Guardian.id)
        .join(Student, Student.id == StudentGuardian.student_id)
        .where(Student.section_id.in_(sections), Guardian.user_id.is_not(None))
    )
    return set(rows)


def assert_can_message(db: Session, sender: User, recipient: User, student_id: int | None) -> None:
    if sender.id == recipient.id:
        raise ValidationFailed("You cannot message yourself")
    if not recipient.is_active:
        raise NotFoundError("Recipient not found")
    if sender.role in (Role.parent, Role.student):
        children = portal_student_ids(db, sender)
        if student_id is not None and student_id not in children:
            raise NotFoundError("Student not found")
        if recipient.id not in teachers_of_students(db, children):
            raise ForbiddenError("You can only message your child's teachers", code="not_allowed")
        return
    if recipient.role in (Role.parent, Role.student):
        if sender.role == Role.teacher:
            if recipient.id not in parent_users_of_section_teacher(db, sender):
                raise ForbiddenError(
                    "You can only message parents of pupils you teach", code="not_allowed"
                )
        elif sender.role == Role.accountant:
            return
        return


@messaging.post("", response_model=MessageOut, status_code=201)
def send_message(
    body: MessageIn, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    recipient = get_or_404(db, User, body.recipient_id, "Recipient")
    assert_can_message(db, user, recipient, body.student_id)
    message = Message(
        sender_id=user.id, recipient_id=recipient.id, student_id=body.student_id, body=body.body
    )
    db.add(message)
    queue_push_for_user(
        db, recipient.id, f"New message from {user.full_name}", body.body[:140], "message"
    )
    db.commit()
    return message


@messaging.get("/conversations")
def conversations(user: User = Depends(current_user), db: Session = Depends(get_db)):
    other = case((Message.sender_id == user.id, Message.recipient_id), else_=Message.sender_id)
    latest = (
        select(other.label("other_id"), func.max(Message.id).label("last_id"))
        .where(or_(Message.sender_id == user.id, Message.recipient_id == user.id))
        .group_by(other)
        .subquery()
    )
    rows = db.execute(
        select(Message, User.full_name, User.role)
        .join(latest, latest.c.last_id == Message.id)
        .join(User, User.id == latest.c.other_id)
        .order_by(Message.id.desc())
    ).all()
    unread = dict(
        db.execute(
            select(Message.sender_id, func.count())
            .where(Message.recipient_id == user.id, Message.read_at.is_(None))
            .group_by(Message.sender_id)
        ).all()
    )
    result = []
    for message, name, role in rows:
        counterpart = message.recipient_id if message.sender_id == user.id else message.sender_id
        result.append(
            {
                "user_id": counterpart,
                "name": name,
                "role": role,
                "last_message": message.body,
                "last_at": message.created_at,
                "unread": unread.get(counterpart, 0),
            }
        )
    return result


@messaging.get("/with/{other_id}", response_model=list[MessageOut])
def thread(
    other_id: int,
    limit: int = 100,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    get_or_404(db, User, other_id, "User")
    rows = db.scalars(
        select(Message)
        .where(
            or_(
                (Message.sender_id == user.id) & (Message.recipient_id == other_id),
                (Message.sender_id == other_id) & (Message.recipient_id == user.id),
            )
        )
        .order_by(Message.id.desc())
        .limit(min(max(limit, 1), 500))
    ).all()
    now = utcnow()
    for message in rows:
        if message.recipient_id == user.id and message.read_at is None:
            message.read_at = now
    db.commit()
    return list(reversed(rows))


@messaging.get("/unread-count")
def unread_count(user: User = Depends(current_user), db: Session = Depends(get_db)):
    count = db.scalar(
        select(func.count())
        .select_from(Message)
        .where(Message.recipient_id == user.id, Message.read_at.is_(None))
    )
    return {"unread": count}


@messaging.get("/contacts")
def contacts(user: User = Depends(current_user), db: Session = Depends(get_db)):
    if user.role in (Role.parent, Role.student):
        ids = teachers_of_students(db, portal_student_ids(db, user))
    elif user.role == Role.teacher:
        staff_ids = db.scalars(
            select(User.id)
            .join(StaffProfile, StaffProfile.user_id == User.id)
            .where(User.is_active.is_(True), User.id != user.id)
        )
        ids = set(staff_ids) | parent_users_of_section_teacher(db, user)
    else:
        ids = set(db.scalars(select(User.id).where(User.is_active.is_(True), User.id != user.id)))
    users = (
        db.scalars(select(User).where(User.id.in_(ids)).order_by(User.full_name)).all()
        if ids
        else []
    )
    return [{"id": u.id, "name": u.full_name, "role": u.role} for u in users]


class AnnouncementIn(BaseModel):
    title: str = Field(min_length=2, max_length=200)
    body: str = Field(min_length=2)
    audience: Audience = Audience.all
    is_public: bool = False
    is_pinned: bool = False
    publish_at: datetime | None = None
    expires_at: datetime | None = None
    notify_by_sms: bool = False

    @model_validator(mode="after")
    def valid_window(self):
        if self.publish_at and self.expires_at and self.expires_at <= self.publish_at:
            raise ValueError("expires_at must be after publish_at")
        return self


class AnnouncementOut(ORMModel):
    id: int
    title: str
    body: str
    audience: Audience
    is_public: bool
    is_pinned: bool
    publish_at: datetime
    expires_at: datetime | None


def audience_filter(role: Role):
    if role == Role.parent:
        return [Audience.all, Audience.parents]
    if role == Role.student:
        return [Audience.all, Audience.students]
    return [Audience.all, Audience.staff, Audience.parents, Audience.students]


def live_filter(stmt):
    now = utcnow()
    return stmt.where(
        Announcement.publish_at <= now,
        or_(Announcement.expires_at.is_(None), Announcement.expires_at > now),
    )


@board.post("/announcements", response_model=AnnouncementOut, status_code=201)
def create_announcement(
    body: AnnouncementIn,
    user: User = Depends(require_permission(perm.COMMS_PUBLISH)),
    db: Session = Depends(get_db),
):
    data = body.model_dump(exclude={"notify_by_sms"})
    if data["publish_at"] is None:
        data.pop("publish_at")
    announcement = Announcement(created_by=user.id, **data)
    db.add(announcement)
    db.flush()
    if body.notify_by_sms:
        bulk = BulkIn(
            channel=NotificationChannel.sms,
            audience="all_staff" if body.audience == Audience.staff else "all_parents",
            body=f"{body.title}: {body.body}"[:300],
        )
        for address, user_id in resolve_recipients(db, bulk):
            queue_notification(
                db,
                NotificationChannel.sms,
                address,
                bulk.body,
                user_id=user_id,
                category="announcement",
            )
    audit(db, user, "announcement.create", "announcement", announcement.id)
    db.commit()
    return announcement


@board.get("/announcements", response_model=list[AnnouncementOut])
def list_announcements(
    include_expired: bool = False,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    stmt = select(Announcement).order_by(
        Announcement.is_pinned.desc(), Announcement.publish_at.desc(), Announcement.id.desc()
    )
    if user.role in (Role.parent, Role.student) or not include_expired:
        stmt = live_filter(stmt)
    stmt = stmt.where(Announcement.audience.in_(audience_filter(user.role)))
    return db.scalars(stmt.limit(100)).all()


@board.delete("/announcements/{announcement_id}", status_code=204)
def delete_announcement(
    announcement_id: int,
    user: User = Depends(require_permission(perm.COMMS_PUBLISH)),
    db: Session = Depends(get_db),
):
    row = get_or_404(db, Announcement, announcement_id, "Announcement")
    db.delete(row)
    audit(db, user, "announcement.delete", "announcement", announcement_id)
    db.commit()


@public.get("/announcements", response_model=list[AnnouncementOut])
def public_announcements(db: Session = Depends(get_db)):
    stmt = live_filter(select(Announcement)).where(Announcement.is_public.is_(True))
    return db.scalars(
        stmt.order_by(Announcement.is_pinned.desc(), Announcement.publish_at.desc()).limit(20)
    ).all()


class EventIn(BaseModel):
    title: str = Field(min_length=2, max_length=200)
    event_type: EventType
    start_date: date
    end_date: date | None = None
    location: str | None = None
    description: str | None = None
    audience: Audience = Audience.all
    is_public: bool = True

    @model_validator(mode="after")
    def valid_range(self):
        if self.end_date and self.end_date < self.start_date:
            raise ValueError("end_date cannot be before start_date")
        return self


class EventOut(ORMModel):
    id: int
    title: str
    event_type: EventType
    start_date: date
    end_date: date
    location: str | None
    description: str | None
    audience: Audience
    is_public: bool


@board.post("/events", response_model=EventOut, status_code=201)
def create_event(
    body: EventIn,
    user: User = Depends(require_permission(perm.COMMS_PUBLISH)),
    db: Session = Depends(get_db),
):
    data = body.model_dump()
    data["end_date"] = body.end_date or body.start_date
    event = Event(created_by=user.id, **data)
    db.add(event)
    audit(db, user, "event.create", "event", body.title)
    db.commit()
    return event


@board.get("/events", response_model=list[EventOut])
def list_events(
    start: date | None = None,
    end: date | None = None,
    event_type: EventType | None = None,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    stmt = select(Event).order_by(Event.start_date, Event.id)
    stmt = stmt.where(Event.audience.in_(audience_filter(user.role)))
    if start:
        stmt = stmt.where(Event.end_date >= start)
    if end:
        stmt = stmt.where(Event.start_date <= end)
    if event_type:
        stmt = stmt.where(Event.event_type == event_type)
    return db.scalars(stmt.limit(500)).all()


@board.put("/events/{event_id}", response_model=EventOut)
def update_event(
    event_id: int,
    body: EventIn,
    user: User = Depends(require_permission(perm.COMMS_PUBLISH)),
    db: Session = Depends(get_db),
):
    event = get_or_404(db, Event, event_id, "Event")
    data = body.model_dump()
    data["end_date"] = body.end_date or body.start_date
    for key, value in data.items():
        setattr(event, key, value)
    db.commit()
    return event


@board.delete("/events/{event_id}", status_code=204)
def delete_event(
    event_id: int,
    user: User = Depends(require_permission(perm.COMMS_PUBLISH)),
    db: Session = Depends(get_db),
):
    event = get_or_404(db, Event, event_id, "Event")
    db.delete(event)
    db.commit()


@public.get("/events", response_model=list[EventOut])
def public_events(db: Session = Depends(get_db)):
    stmt = (
        select(Event)
        .where(Event.is_public.is_(True), Event.end_date >= today())
        .order_by(Event.start_date)
        .limit(50)
    )
    return db.scalars(stmt).all()


class ComplaintIn(BaseModel):
    kind: ComplaintKind
    subject: str = Field(min_length=3, max_length=200)
    body: str = Field(min_length=5, max_length=4000)


class ComplaintOut(ORMModel):
    id: int
    kind: ComplaintKind
    subject: str
    body: str
    status: ComplaintStatus
    response: str | None
    created_at: datetime


class ComplaintResponseIn(BaseModel):
    status: ComplaintStatus
    response: str | None = Field(None, max_length=4000)


complaints = APIRouter(prefix="/complaints", tags=["Complaints & suggestions"])


@complaints.post("", response_model=ComplaintOut, status_code=201)
def submit_complaint(
    body: ComplaintIn, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    complaint = Complaint(user_id=user.id, **body.model_dump())
    db.add(complaint)
    db.commit()
    return complaint


@complaints.get("/mine", response_model=list[ComplaintOut])
def my_complaints(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return db.scalars(
        select(Complaint).where(Complaint.user_id == user.id).order_by(Complaint.id.desc())
    ).all()


@complaints.get("")
def all_complaints(
    status: ComplaintStatus | None = None,
    kind: ComplaintKind | None = None,
    params: PageParams = Depends(),
    _: User = Depends(require_permission(perm.COMPLAINTS_MANAGE)),
    db: Session = Depends(get_db),
):
    stmt = (
        select(Complaint, User.full_name, User.phone)
        .join(User, User.id == Complaint.user_id)
        .order_by(Complaint.id.desc())
    )
    if status:
        stmt = stmt.where(Complaint.status == status)
    if kind:
        stmt = stmt.where(Complaint.kind == kind)
    total = db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery()))
    rows = db.execute(stmt.limit(params.limit).offset(params.offset)).all()
    return {
        "items": [
            {
                "id": c.id,
                "kind": c.kind,
                "subject": c.subject,
                "body": c.body,
                "status": c.status,
                "response": c.response,
                "from": {"name": name, "phone": phone},
                "created_at": c.created_at,
            }
            for c, name, phone in rows
        ],
        "total": total,
        "limit": params.limit,
        "offset": params.offset,
    }


@complaints.post("/{complaint_id}/respond", response_model=ComplaintOut)
def respond_to_complaint(
    complaint_id: int,
    body: ComplaintResponseIn,
    user: User = Depends(require_permission(perm.COMPLAINTS_MANAGE)),
    db: Session = Depends(get_db),
):
    complaint = get_or_404(db, Complaint, complaint_id, "Complaint")
    complaint.status = body.status
    if body.response:
        complaint.response = body.response
    complaint.responded_by = user.id
    complaint.responded_at = utcnow()
    if body.response:
        queue_push_for_user(
            db, complaint.user_id, "Response to your feedback", body.response[:140], "complaint"
        )
    audit(db, user, "complaint.respond", "complaint", complaint_id)
    db.commit()
    return complaint
