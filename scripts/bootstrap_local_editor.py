"""Provision or rotate the local Editorial Studio password.

The editor identity comes from EDITORIAL_EDITOR_IDENTITY. The password is read
from secure prompts, stored only as a salted PBKDF2 verifier, and never printed.
This command deliberately does not record the 18+ self-declaration; the editor
must make that declaration explicitly in the Studio.
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import sys
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from india_global_news_api.api.routes.studio import _editor_password_hash  # noqa: E402
from india_global_news_api.core.config import get_settings  # noqa: E402
from india_global_news_api.db.models import EditorialEditorProfile  # noqa: E402

MIN_PASSWORD_CHARACTERS = 12


def _read_password() -> str:
    password = getpass.getpass(f"Editor password (minimum {MIN_PASSWORD_CHARACTERS} characters): ")
    if len(password) < MIN_PASSWORD_CHARACTERS or not password.strip():
        raise ValueError(f"Password must contain at least {MIN_PASSWORD_CHARACTERS} non-blank characters")
    confirmation = getpass.getpass("Confirm editor password: ")
    if password != confirmation:
        raise ValueError("Passwords do not match")
    return password


async def _provision(identity: str, password: str, reset: bool, settings=None) -> int:
    settings = settings or get_settings()
    if settings.app_env != "local":
        print("Refusing: local editor bootstrap is only allowed when APP_ENV=local.", file=sys.stderr)
        return 2

    engine = create_async_engine(settings.database_url.get_secret_value(), pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            profile = await session.scalar(
                select(EditorialEditorProfile)
                .where(EditorialEditorProfile.identity == identity)
                .with_for_update()
            )
            if profile is None:
                profile = EditorialEditorProfile(identity=identity, role="editor")
                session.add(profile)
                action = "created"
            elif profile.role != "editor":
                print(
                    f"Refusing: identity {identity!r} exists with role {profile.role!r}, not 'editor'.",
                    file=sys.stderr,
                )
                return 2
            elif profile.password_hash and not reset:
                print(
                    f"Editor {identity!r} already has a password. Re-run with --reset to rotate it.",
                    file=sys.stderr,
                )
                return 1
            else:
                action = "rotated"

            profile.password_hash = _editor_password_hash(password)
            await session.commit()
    except (OperationalError, ProgrammingError) as error:
        print(
            "Could not provision the editor. Confirm PostgreSQL is running and "
            "`alembic -c alembic.ini upgrade head` has been applied.",
            file=sys.stderr,
        )
        print(f"Database error: {type(error).__name__}", file=sys.stderr)
        return 3
    finally:
        await engine.dispose()

    print(f"Local editor {identity!r} password {action}.")
    print("Open /studio and sign in. The 18+ declaration is still required in the browser.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--reset",
        action="store_true",
        help="rotate the password for an already provisioned editor",
    )
    args = parser.parse_args()

    identity = get_settings().editorial_editor_identity
    if not identity:
        print(
            "Set EDITORIAL_EDITOR_IDENTITY in .env before running this command.",
            file=sys.stderr,
        )
        return 2

    try:
        password = _read_password()
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled; no change was made.", file=sys.stderr)
        return 130
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 2

    return asyncio.run(_provision(identity, password, args.reset))


if __name__ == "__main__":
    sys.exit(main())
