"""Canonical identities for multi-source generation workflows.

The newsroom pipeline (``newsroom.generation``) is the authoritative implementation.
Legacy rows written by ``ai.workflow.MultiSourceFinanceWorkflowService`` remain readable but
must never be counted as current newsroom generation runs.
"""
from __future__ import annotations

from typing import Any

CURRENT_WORKFLOW_NAME = "confirmed_cluster_multisource_article"
CURRENT_WORKFLOW_VERSION = "2.0.0"

# Historical records written before the newsroom pipeline became authoritative.
HISTORICAL_MULTISOURCE_NAME = "confirmed_cluster_multisource_article"
HISTORICAL_MULTISOURCE_VERSION = "1.0.0"


def is_current_generation_run(run: Any) -> bool:
    """True only for runs written by the authoritative newsroom workflow."""

    return bool(
        run is not None
        and getattr(run, "workflow_name", None) == CURRENT_WORKFLOW_NAME
        and getattr(run, "workflow_version", None) == CURRENT_WORKFLOW_VERSION
    )


def is_historical_multisource_run(run: Any) -> bool:
    """True only for the retired v1.0.0 multi-source workflow."""

    return bool(
        run is not None
        and getattr(run, "workflow_name", None) == HISTORICAL_MULTISOURCE_NAME
        and getattr(run, "workflow_version", None) == HISTORICAL_MULTISOURCE_VERSION
    )


def is_multisource_run(run: Any) -> bool:
    """True for current or historical multi-source runs; unknown versions are not trusted."""

    return is_current_generation_run(run) or is_historical_multisource_run(run)


def is_local_demo_run(run: Any) -> bool:
    """True only for a current newsroom run explicitly labelled as a local demonstration."""

    if not is_current_generation_run(run):
        return False
    snapshot = getattr(run, "source_snapshot", None)
    return bool(isinstance(snapshot, dict) and snapshot.get("local_demo"))
