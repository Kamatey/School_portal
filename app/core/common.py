from datetime import date
from decimal import Decimal
from typing import Annotated, Generic, TypeVar

from fastapi import Query
from pydantic import BaseModel, ConfigDict, PlainSerializer
from sqlalchemy import Select, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.core.errors import NotFoundError
from app.core.security import utcnow
from app.models.core import AuditLog, Counter, User

T = TypeVar("T")

Num = Annotated[Decimal, PlainSerializer(lambda v: float(v), return_type=float, when_used="json")]


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class Page(BaseModel, Generic[T]):
    items: list[T]
    total: int
    limit: int
    offset: int


class PageParams:
    def __init__(
        self,
        limit: int = Query(50, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ):
        self.limit = limit
        self.offset = offset


def paginate(
    db: Session, stmt: Select, params: PageParams, unique: bool = False
) -> tuple[list, int]:
    total = db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0
    result = db.execute(stmt.limit(params.limit).offset(params.offset))
    rows = result.unique().scalars().all() if unique else result.scalars().all()
    return rows, total


def get_or_404(db: Session, model: type[T], object_id: int, label: str | None = None) -> T:
    obj = db.get(model, object_id)
    if obj is None:
        raise NotFoundError(f"{label or model.__name__} not found")
    return obj


def next_counter(db: Session, key: str) -> int:
    stmt = (
        pg_insert(Counter)
        .values(key=key, value=1)
        .on_conflict_do_update(index_elements=[Counter.key], set_={"value": Counter.value + 1})
        .returning(Counter.value)
    )
    return db.execute(stmt).scalar_one()


def audit(
    db: Session,
    user: User | None,
    action: str,
    entity: str,
    entity_id: int | str | None = None,
    detail: dict | None = None,
) -> None:
    db.add(
        AuditLog(
            user_id=user.id if user else None,
            action=action,
            entity=entity,
            entity_id=str(entity_id) if entity_id is not None else None,
            detail=detail,
        )
    )


def today() -> date:
    return utcnow().date()
