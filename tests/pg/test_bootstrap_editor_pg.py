import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import select

from india_global_news_api.api.routes.studio import _editor_password_matches
from india_global_news_api.core.config import Settings
from india_global_news_api.db.models import EditorialEditorProfile

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "bootstrap_local_editor.py"


def _bootstrap_module():
    spec = importlib.util.spec_from_file_location("bootstrap_local_editor", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.mark.asyncio
async def test_bootstrap_refuses_non_local_environment(pg_url):
    module = _bootstrap_module()
    settings = Settings(
        _env_file=None,
        app_env="test",
        database_url=pg_url,
        editorial_editor_identity="bootstrap-editor",
    )

    assert await module._provision("bootstrap-editor", "initial-password-123", False, settings) == 2


@pytest.mark.asyncio
async def test_bootstrap_creates_refuses_repeat_and_resets_password(pg_factory, pg_url):
    module = _bootstrap_module()
    settings = Settings(
        _env_file=None,
        app_env="local",
        database_url=pg_url,
        editorial_editor_identity="bootstrap-editor",
    )

    assert await module._provision("bootstrap-editor", "initial-password-123", False, settings) == 0
    async with pg_factory() as session:
        profile = await session.scalar(
            select(EditorialEditorProfile).where(EditorialEditorProfile.identity == "bootstrap-editor")
        )
        first_hash = profile.password_hash
        assert _editor_password_matches("initial-password-123", first_hash)
        assert profile.adult_eligibility_status == "not_declared"
        assert profile.adult_declaration_at is None

    assert await module._provision("bootstrap-editor", "different-password-456", False, settings) == 1
    async with pg_factory() as session:
        profile = await session.scalar(
            select(EditorialEditorProfile).where(EditorialEditorProfile.identity == "bootstrap-editor")
        )
        assert profile.password_hash == first_hash

    assert await module._provision("bootstrap-editor", "rotated-password-789", True, settings) == 0
    async with pg_factory() as session:
        profile = await session.scalar(
            select(EditorialEditorProfile).where(EditorialEditorProfile.identity == "bootstrap-editor")
        )
        assert _editor_password_matches("rotated-password-789", profile.password_hash)
        assert not _editor_password_matches("initial-password-123", profile.password_hash)
        assert profile.adult_declaration_at is None
