"""Allow-list structured logging. Never logs document content, values, prompts or completions.

Only IDs, counts, durations, tokens and cost are allowed. Fields outside ``ALLOWED_KEYS`` are
dropped (only their count is kept), string values must look like identifiers, and any record
that did not come from ``SafeLogger`` (e.g. third-party libraries) is reduced to its level and
logger name so free-text messages and exception text can never reach the output.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any, Final

ROOT_LOGGER_NAME: Final = "tra"

ALLOWED_KEYS: Final = frozenset(
    {
        "job_id",
        "package_id",
        "file_id",
        "field_id",
        "step",
        "attempt",
        "count",
        "duration_ms",
        "status",
        "deployment",
        "prompt_version",
        "input_tokens",
        "output_tokens",
        "cost_estimate",
        "error_type",
        "http_status",
        "environment",
        "request_id",
    }
)

REDACTED: Final = "[redacted]"
_SAFE_TEXT = re.compile(r"^[A-Za-z0-9._:/\-]{1,128}$")
_EVENT = re.compile(r"^[a-z0-9_.]{1,64}$")


def sanitize_fields(fields: dict[str, Any]) -> dict[str, Any]:
    """Keep allow-listed keys with scalar, identifier-like values; count what was dropped."""
    clean: dict[str, Any] = {}
    dropped = 0
    for key, value in fields.items():
        if key not in ALLOWED_KEYS:
            dropped += 1
        elif isinstance(value, bool) or value is None or isinstance(value, int | float):
            clean[key] = value
        elif isinstance(value, str):
            clean[key] = value if _SAFE_TEXT.match(value) else REDACTED
        else:
            clean[key] = REDACTED
    if dropped:
        clean["dropped_fields"] = dropped
    return clean


_SAFE_CALL: ContextVar[bool] = ContextVar("tra_safe_log_call", default=False)
_UNSTRUCTURED = "unstructured_log_suppressed"


def install_safe_record_factory() -> None:
    """Sanitise every log record at creation so *all* sinks (existing handlers, exporters) see
    only the policy-compliant form. Records not created by ``SafeLogger`` lose their message,
    arguments, exception and stack information (those can carry document content or URLs).
    Idempotent.
    """
    current = logging.getLogRecordFactory()
    if getattr(current, "_tra_safe", False):
        return

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = current(*args, **kwargs)
        if not _SAFE_CALL.get():
            record.msg = _UNSTRUCTURED
            record.args = ()
            record.exc_info = None
            record.exc_text = None
            record.stack_info = None
        return record

    factory._tra_safe = True  # type: ignore[attr-defined]
    logging.setLogRecordFactory(factory)


class SafeLogger:
    """``log.info("extraction.completed", job_id=..., count=3)``. Events are static names."""

    def __init__(self, name: str) -> None:
        self._logger = logging.getLogger(f"{ROOT_LOGGER_NAME}.{name}")

    def _log(self, level: int, event: str, fields: dict[str, Any]) -> None:
        if not self._logger.isEnabledFor(level):
            return
        safe_event = event if _EVENT.match(event) else "invalid_event"
        fields = sanitize_fields(fields)
        # Flattened tra_* attributes let exporters (e.g. OpenTelemetry) emit the safe fields.
        extra: dict[str, Any] = {"safe_fields": fields}
        extra.update({f"tra_{k}": v for k, v in fields.items()})
        token = _SAFE_CALL.set(True)
        try:
            self._logger.log(level, safe_event, extra=extra)
        finally:
            _SAFE_CALL.reset(token)

    def debug(self, event: str, **fields: Any) -> None:
        self._log(logging.DEBUG, event, fields)

    def info(self, event: str, **fields: Any) -> None:
        self._log(logging.INFO, event, fields)

    def warning(self, event: str, **fields: Any) -> None:
        self._log(logging.WARNING, event, fields)

    def error(self, event: str, **fields: Any) -> None:
        self._log(logging.ERROR, event, fields)


def get_logger(name: str) -> SafeLogger:
    return SafeLogger(name)


class SafeJsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        fields = getattr(record, "safe_fields", None)
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
        }
        if isinstance(fields, dict):
            payload["event"] = record.msg
            payload.update(fields)
        else:
            payload["event"] = "unstructured_log_suppressed"
        return json.dumps(payload, sort_keys=True, default=str)


def configure_logging(level: int = logging.INFO, stream: Any = None) -> logging.Handler:
    """Install the safe JSON handler on the root logger (idempotent) and quiet SDK logging.

    Also installs the record factory, so handlers that already exist (or are added later) only
    ever receive sanitised records.
    """
    install_safe_record_factory()
    root = logging.getLogger()
    for existing in root.handlers:
        if getattr(existing, "_tra_safe", False):
            return existing
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(SafeJsonFormatter())
    handler._tra_safe = True  # type: ignore[attr-defined]
    root.addHandler(handler)
    root.setLevel(level)
    logging.getLogger("azure").setLevel(logging.WARNING)
    return handler
