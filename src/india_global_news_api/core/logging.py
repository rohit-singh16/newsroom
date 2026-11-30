from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any


class JsonLogFormatter(logging.Formatter):
    """Emit one structured JSON object per application log record."""

    _standard_fields = set(logging.makeLogRecord({}).__dict__) | {
        "message",
        "asctime",
    }

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in self._standard_fields and key not in payload:
                if isinstance(value, (str, int, float, bool)) or value is None:
                    payload[key] = value
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def configure_logging(level: str) -> None:
    """Configure structured console logging without duplicating handlers."""

    root_logger = logging.getLogger()
    root_logger.setLevel(level)

    handler = next(
        (h for h in root_logger.handlers if getattr(h, "_newsops_json_handler", False)),
        None,
    )
    if handler is None:
        handler = logging.StreamHandler()
        handler._newsops_json_handler = True  # type: ignore[attr-defined]
        root_logger.addHandler(handler)
    handler.setFormatter(JsonLogFormatter())

