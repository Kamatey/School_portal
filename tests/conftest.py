import pytest
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import text

from alembic import command
from app.core.database import SessionLocal, engine
from app.core.ratelimit import limiter
from app.main import app
from app.models import Base
from app.models.enums import Role
from app.services import notifications, seed
from tests import ROOT, TEST_URL
from tests.helpers import login, make_staff, make_user, make_world


@pytest.fixture(scope="session", autouse=True)
def database():
    with engine.begin() as connection:
        connection.execute(text("DROP SCHEMA public CASCADE"))
        connection.execute(text("CREATE SCHEMA public"))
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    config.set_main_option("sqlalchemy.url", TEST_URL)
    command.upgrade(config, "head")
    yield
    engine.dispose()


@pytest.fixture(autouse=True)
def clean_state(database):
    tables = ", ".join(f'"{t.name}"' for t in Base.metadata.sorted_tables)
    with engine.begin() as connection:
        connection.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    with SessionLocal() as db:
        seed.seed_essentials(db)
        db.commit()
    limiter.reset()
    notifications.set_provider_override(None)
    yield


@pytest.fixture
def client():
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


@pytest.fixture
def db():
    with SessionLocal() as session:
        yield session


@pytest.fixture
def world():
    return make_world()


@pytest.fixture
def director(client):
    user_id = make_user(Role.director, "0200000001", "Director One")
    return {"id": user_id, "h": login(client, "0200000001")}


@pytest.fixture
def headmaster(client):
    user_id, staff_id = make_staff(Role.headmaster, "0200000002", "Head Master")
    return {"id": user_id, "staff_id": staff_id, "h": login(client, "0200000002")}


@pytest.fixture
def teacher(client):
    user_id, staff_id = make_staff(Role.teacher, "0200000003", "Ama Teacher")
    return {"id": user_id, "staff_id": staff_id, "h": login(client, "0200000003")}


@pytest.fixture
def teacher2(client):
    user_id, staff_id = make_staff(Role.teacher, "0200000013", "Kojo Other")
    return {"id": user_id, "staff_id": staff_id, "h": login(client, "0200000013")}


@pytest.fixture
def accountant(client):
    user_id, staff_id = make_staff(Role.accountant, "0200000004", "Efua Accountant")
    return {"id": user_id, "staff_id": staff_id, "h": login(client, "0200000004")}
