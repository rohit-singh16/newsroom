"""Dependency-free request metrics.

Counters are per process; structured request logs remain the durable source for
path-level analysis. The snapshot is intentionally aggregate-only so it never
exposes request paths or client identifiers.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


@dataclass(slots=True)
class RequestMetrics:
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    total: int = 0
    errors: int = 0
    duration_total_ms: float = 0.0
    duration_max_ms: float = 0.0
    by_status: Counter[int] = field(default_factory=Counter)

    def observe(self, status_code: int, duration_ms: float) -> None:
        self.total += 1
        self.by_status[status_code] += 1
        if status_code >= 500:
            self.errors += 1
        self.duration_total_ms += duration_ms
        self.duration_max_ms = max(self.duration_max_ms, duration_ms)

    def snapshot(self) -> dict[str, Any]:
        average = self.duration_total_ms / self.total if self.total else 0.0
        return {
            "uptime_seconds": round((datetime.now(timezone.utc) - self.started_at).total_seconds(), 1),
            "requests_total": self.total,
            "errors_total": self.errors,
            "by_status": {str(status): count for status, count in sorted(self.by_status.items())},
            "duration_ms_avg": round(average, 2),
            "duration_ms_max": round(self.duration_max_ms, 2),
            "scope": "process",
        }
