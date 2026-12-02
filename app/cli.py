import argparse
import getpass
import json
import sys
from pathlib import Path

from alembic.config import Config
from sqlalchemy import text

from alembic import command
from app.core.config import get_settings
from app.core.database import engine, session_scope
from app.core.errors import AppError
from app.models.enums import Role
from app.services import auth as auth_service
from app.services import backup as backup_service
from app.services import demo, seed
from app.services.notifications import dispatch_queued


def create_user(args: argparse.Namespace) -> int:
    password = args.password or getpass.getpass("Password: ")
    with session_scope() as db:
        seed.seed_essentials(db)
        user = auth_service.create_user(
            db,
            full_name=args.name,
            role=Role(args.role),
            password=password,
            phone=args.phone,
            email=args.email,
        )
    print(f"Created {args.role} account for {user.full_name} (id {user.id})")
    return 0


def seed_defaults(_: argparse.Namespace) -> int:
    with session_scope() as db:
        seed.seed_essentials(db)
        result = seed.seed_school_defaults(db)
    print(f"Seeded: {result}")
    return 0


def run_backup(_: argparse.Namespace) -> int:
    with session_scope() as db:
        record = backup_service.run_backup(db)
    print(f"Backup {record.filename}: {record.status}")
    return 0 if record.status in ("uploaded", "local_only") else 1


def dispatch(_: argparse.Namespace) -> int:
    with session_scope() as db:
        result = dispatch_queued(db)
    print(result)
    return 0


def load_demo(_: argparse.Namespace) -> int:
    with session_scope() as db:
        summary = demo.load_demo_data(db)
    print("Demo school loaded. Every demo account uses the password", demo.DEMO_PASSWORD)
    print(json.dumps(summary, indent=2))
    return 0


def reset_dev_db(args: argparse.Namespace) -> int:
    if get_settings().is_production:
        print("Refusing to reset a production database", file=sys.stderr)
        return 1
    if not args.yes:
        print("This deletes every row in the database. Add --yes to confirm.", file=sys.stderr)
        return 1
    with engine.begin() as connection:
        connection.execute(text("DROP SCHEMA public CASCADE"))
        connection.execute(text("CREATE SCHEMA public"))
    root = Path(__file__).resolve().parent.parent
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "alembic"))
    command.upgrade(config, "head")
    print("Database emptied and rebuilt from migrations")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    user = sub.add_parser("create-user", help="Create a user, for example the first director")
    user.add_argument("--name", required=True)
    user.add_argument("--role", required=True, choices=[r.value for r in Role])
    user.add_argument("--phone")
    user.add_argument("--email")
    user.add_argument("--password")
    user.set_defaults(func=create_user)
    sub.add_parser(
        "seed-defaults", help="Create default classes, houses and subjects"
    ).set_defaults(func=seed_defaults)
    sub.add_parser("backup", help="Run a database backup now").set_defaults(func=run_backup)
    sub.add_parser("dispatch", help="Send queued SMS and notifications").set_defaults(func=dispatch)
    sub.add_parser("demo-data", help="Fill an empty database with a demo school").set_defaults(
        func=load_demo
    )
    reset = sub.add_parser("reset-dev-db", help="Empty the development database and re-migrate")
    reset.add_argument("--yes", action="store_true")
    reset.set_defaults(func=reset_dev_db)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        return args.func(args)
    except AppError as exc:
        print(f"Error: {exc.message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
