from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from india_global_news_api.db.models import AppSetting
from india_global_news_api.newsroom.audit import record_audit


@dataclass(frozen=True)
class SettingSpec:
    default: Any
    kind: type
    minimum: float | None = None
    maximum: float | None = None
    description: str = ""


SPECS: dict[str, SettingSpec] = {
    "min_independent_publishers": SettingSpec(
        3, int, 3, 10, "Minimum verified independent publisher organizations required for production multi-source generation."
    ),
    "require_verified_ownership": SettingSpec(
        True, bool, description="Only organizations with administrator-verified ownership count as independent."
    ),
    "poll_interval_minutes": SettingSpec(5, int, 5, 1440, "Default feed polling interval."),
    "candidate_window_hours": SettingSpec(72, int, 1, 720, "Observations older than this are not grouped into stories."),
    "match_threshold": SettingSpec(
        0.42, float, 0.2, 0.95, "Story-matching score needed to group two observations."
    ),
    "breaking_window_minutes": SettingSpec(
        90, int, 5, 1440, "A story is 'breaking' if 3+ organizations reported within this window."
    ),
    "max_generations_per_hour": SettingSpec(6, int, 1, 200, "Generation cap per hour across all sectors."),
    "max_queued_generation_jobs": SettingSpec(1, int, 1, 10, "Maximum queued or running article-generation jobs; workers process one at a time."),
    "auto_generate_eligible_stories": SettingSpec(True, bool, description="Automatically queue newly observed candidates only after the full production publisher and permission gates pass."),
    "max_poll_jobs_per_cycle": SettingSpec(40, int, 1, 500, "Poll jobs the scheduler enqueues per cycle."),
}


class SettingError(ValueError):
    pass


def _coerce(name: str, value: Any) -> Any:
    spec = SPECS.get(name)
    if spec is None:
        raise SettingError(f"Unknown setting: {name}")
    if spec.kind is bool:
        if isinstance(value, bool):
            return value
        raise SettingError(f"{name} must be true or false")
    try:
        number = spec.kind(value)
    except (TypeError, ValueError):
        raise SettingError(f"{name} must be a {spec.kind.__name__}") from None
    if isinstance(value, bool):
        raise SettingError(f"{name} must be a {spec.kind.__name__}")
    if spec.minimum is not None and number < spec.minimum:
        raise SettingError(f"{name} must be at least {spec.minimum}")
    if spec.maximum is not None and number > spec.maximum:
        raise SettingError(f"{name} must be at most {spec.maximum}")
    return number


async def all_settings(session: AsyncSession) -> dict[str, Any]:
    rows = {row.key: row.value for row in (await session.scalars(select(AppSetting))).all()}
    values: dict[str, Any] = {}
    for name, spec in SPECS.items():
        try:
            values[name] = _coerce(name, rows[name]) if name in rows else spec.default
        except SettingError:
            values[name] = spec.default
    return values


async def get_setting(session: AsyncSession, name: str) -> Any:
    return (await all_settings(session))[name]


async def set_setting(session: AsyncSession, name: str, value: Any, *, actor: str) -> Any:
    clean = _coerce(name, value)
    row = await session.get(AppSetting, name)
    before = row.value if row else SPECS[name].default
    if row is None:
        session.add(AppSetting(key=name, value=clean, updated_by=actor))
    else:
        row.value = clean
        row.updated_by = actor
    record_audit(
        session, actor=actor, action="setting.changed", entity_type="app_setting", entity_id=name,
        detail={"before": before, "after": clean},
    )
    return clean
