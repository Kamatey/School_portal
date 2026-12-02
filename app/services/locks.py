from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import text

from app.core.database import engine

LOCK_DISPATCH = 7_300_201
LOCK_REMINDERS = 7_300_202
LOCK_BACKUP = 7_300_203
LOCK_CLEANUP = 7_300_204


@contextmanager
def exclusive(key: int) -> Iterator[bool]:
    connection = engine.connect()
    acquired = False
    try:
        acquired = bool(
            connection.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": key}).scalar()
        )
        yield acquired
    finally:
        try:
            if acquired:
                connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
        finally:
            connection.close()
