"""ASGI entry point: ``uvicorn src.webapp.main:create --factory``."""

from __future__ import annotations

import logging

from fastapi import FastAPI

from src.shared.config import get_settings
from src.shared.safe_logging import SafeJsonFormatter, configure_logging
from src.webapp.app import create_app
from src.webapp.auth import TokenVerifier

UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")


def _safe_uvicorn_formatters() -> None:
    """Uvicorn's access formatter unpacks ``record.args``, which the safe record factory
    clears (request paths can carry identifiers), so every request would fail to format."""
    for name in UVICORN_LOGGERS:
        for handler in logging.getLogger(name).handlers:
            handler.setFormatter(SafeJsonFormatter())


def create() -> FastAPI:
    # Before any SDK client exists: records from SDKs are reduced to level and logger name, so
    # debug logging that carries prompts or completions can never reach the output.
    configure_logging()
    _safe_uvicorn_formatters()
    settings = get_settings()
    return create_app(settings, TokenVerifier(settings))
